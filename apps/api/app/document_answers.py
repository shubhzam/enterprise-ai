import asyncio
import re
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from typing import Annotated, Literal, TypedDict
from uuid import UUID, uuid4

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langsmith import tracing_context
from pydantic import AwareDatetime, BaseModel, ConfigDict, StringConstraints, TypeAdapter, field_validator
from sqlalchemy import Column, DateTime, MetaData, String, Table, Uuid, func, select, text, tuple_, update
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from sqlalchemy.sql.selectable import ScalarSelect

from app.answer_passages import (
    MAX_EXCERPT, MAX_PASSAGES, PassageSelection, QuestionIntent, contains_answer_directive, is_factual_passage,
    page_passages, question_intent, select_passages, subject_words, supported_passages,
)
from app.document_search import SearchRequest
from app.document_semantic import semantic_search
from app.document_store import documents
from app.extraction_schema import document_pages, extractions
from app.identity import DocumentAccess
from app.gemini_answers import GeminiAnswers, GeminiUnavailable
from app.semantic_providers import SemanticProviders, SemanticUnavailable

ANSWER_TIMEOUT_SECONDS = 4
MODEL_ANSWER_TIMEOUT_SECONDS = 14
MAX_CANDIDATES = 12
HISTORY_PAGE_SIZE = 10
_FOLLOW_UP = re.compile(r"^(?:and|what about|how about)\b", re.IGNORECASE)

answers = Table(
    "document_answers", MetaData(),
    Column("tenant_id", Uuid, primary_key=True),
    Column("actor_id", Uuid, primary_key=True),
    Column("question", String(400), nullable=False),
    Column("status", String(21), nullable=False),
    Column("passages", JSONB, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("history_id", Uuid, nullable=False),
)
history = Table(
    "document_answer_history", answers.metadata,
    Column("id", Uuid, primary_key=True),
    Column("tenant_id", Uuid, nullable=False),
    Column("actor_id", Uuid, nullable=False),
    Column("question", String(400), nullable=False),
    Column("status", String(21), nullable=False),
    Column("passages", JSONB, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("feedback", String(9)),
)

_CANDIDATE_COLUMNS = """
    p.document_id, d.filename, p.page_number, p.text,
    e.finished_at AS extraction_finished_at, d.object_key, d.expected_sha256,
    d.expected_size_bytes, d.expected_content_type
"""
_PAGE_JOINS = """
    FROM document_pages AS p
    JOIN document_extractions AS e ON e.tenant_id = p.tenant_id AND e.document_id = p.document_id
    JOIN documents AS d ON d.tenant_id = p.tenant_id AND d.id = p.document_id
"""
_PAGE_SCOPE = """
    p.tenant_id = :tenant_id AND d.status = 'verified' AND e.status = 'complete'
    AND p.page_number BETWEEN 1 AND e.page_count
"""

# Ordering strict matches first fills the remaining slots with wider lexical matches.
RETRIEVE = text(f"""
    WITH q AS MATERIALIZED (
        SELECT plainto_tsquery('pg_catalog.english'::regconfig, :strict_terms) AS strict,
               websearch_to_tsquery('pg_catalog.english'::regconfig, :wide_terms) AS wide,
               tsvector_to_array(to_tsvector('pg_catalog.english'::regconfig, :strict_terms)) AS lexemes
    )
    SELECT {_CANDIDATE_COLUMNS}
    {_PAGE_JOINS}
    CROSS JOIN q
    CROSS JOIN LATERAL (SELECT to_tsvector('pg_catalog.english'::regconfig, p.text) AS vector) AS v
    WHERE {_PAGE_SCOPE} AND numnode(q.wide) > 0 AND v.vector @@ q.wide
    ORDER BY (v.vector @@ q.strict) DESC,
             (SELECT count(*) FROM unnest(q.lexemes) AS lexeme
              WHERE lexeme = ANY(tsvector_to_array(v.vector))) DESC,
             ts_rank_cd(v.vector, q.wide, 2) DESC, d.verified_at DESC, p.document_id, p.page_number
    LIMIT :candidate_limit
""")
_ACCESS_REVIEW_PAGES = f"""
    {_PAGE_JOINS}
    WHERE {_PAGE_SCOPE}
      AND EXISTS (
          SELECT 1 FROM unnest(CAST(:labels AS text[])) AS approved(label)
          WHERE strpos(lower(p.text COLLATE "C"), approved.label) > 0
      )
    ORDER BY d.verified_at DESC, p.document_id, p.page_number
    LIMIT :candidate_limit
"""
RETRIEVE_ACCESS_REVIEW = text(f"SELECT {_CANDIDATE_COLUMNS} {_ACCESS_REVIEW_PAGES}")
ACCESS_REVIEW_KEYS = text(f"SELECT p.document_id, p.page_number {_ACCESS_REVIEW_PAGES}")


class AnswerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    question: Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=400)]

    @field_validator("question")
    @classmethod
    def valid_question(cls, value: str) -> str:
        return SearchRequest.valid_text(value)


class AnswerCitation(BaseModel):
    document_id: UUID
    filename: str
    page_number: int
    extraction_finished_at: AwareDatetime


class AnswerPassage(BaseModel):
    text: str
    citation: AnswerCitation


class Evidence(BaseModel):
    citation: AnswerCitation
    object_key: str
    object_sha256: str
    object_size: int
    object_content_type: str
    page_sha256: str


class SavedPassage(BaseModel):
    text: str
    evidence: Evidence


AnswerStatus = Literal["answered", "insufficient_evidence", "stale"]
AnswerFeedback = Literal["helpful", "unhelpful"]


class AnswerResult(BaseModel):
    id: UUID
    question: str
    status: AnswerStatus
    passages: list[AnswerPassage]
    updated_at: AwareDatetime
    feedback: AnswerFeedback | None = None


class AnswerView(BaseModel):
    result: AnswerResult | None


class HistoryItem(BaseModel):
    id: UUID
    question: str
    updated_at: AwareDatetime


class AnswerHistory(BaseModel):
    items: list[HistoryItem]
    next_cursor: UUID | None


class FeedbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    feedback: AnswerFeedback


class AnswerEvidenceChanged(Exception):
    pass


class InvalidSelection(Exception):
    pass


@dataclass(frozen=True)
class Candidate:
    evidence: Evidence
    text: str


class AnswerState(TypedDict, total=False):
    question: str
    intent: QuestionIntent | None
    candidates: dict[UUID, Candidate]
    passages: list[SavedPassage]
    allow_model: bool


@dataclass(frozen=True)
class AnswerContext:
    engine: AsyncEngine
    access: DocumentAccess
    semantic: SemanticProviders | None
    gemini: GeminiAnswers | None


def page_digest(value: str) -> str:
    return sha256(value.encode()).hexdigest()


async def retrieve(
    engine: AsyncEngine, access: DocumentAccess, intent: QuestionIntent,
) -> dict[UUID, Candidate]:
    if intent.access_review_labels:
        statement = RETRIEVE_ACCESS_REVIEW
        parameters = access_review_parameters(access.tenant_id, intent)
    else:
        terms = [word for word in dict.fromkeys(subject_words(intent.subject)) if word != "or"]
        statement = RETRIEVE
        parameters = {
            "strict_terms": " ".join(terms), "wide_terms": " OR ".join(terms),
            "tenant_id": access.tenant_id, "candidate_limit": MAX_CANDIDATES,
        }
    async with access.transaction(engine) as connection:
        rows = (await connection.execute(statement, parameters)).mappings().all()

    return {
        uuid4(): Candidate(Evidence(
            citation=AnswerCitation.model_validate(row),
            object_key=row.object_key, object_sha256=row.expected_sha256.hex(),
            object_size=row.expected_size_bytes, object_content_type=row.expected_content_type,
            page_sha256=page_digest(row.text),
        ), row.text)
        for row in rows
    }


def access_review_parameters(tenant_id: UUID, intent: QuestionIntent) -> dict:
    return {
        "tenant_id": tenant_id, "labels": list(intent.access_review_labels),
        "candidate_limit": MAX_CANDIDATES + 1,
    }


def validate_selections(
    intent: QuestionIntent, candidates: dict[UUID, Candidate], selections: tuple[PassageSelection, ...],
) -> list[SavedPassage]:
    if not isinstance(selections, tuple) or len(selections) > MAX_PASSAGES:
        raise InvalidSelection
    passages = []
    handles = set()
    remaining = MAX_EXCERPT
    selected_value = None
    for selection in selections:
        if not isinstance(selection, PassageSelection) or not isinstance(selection.handle, UUID):
            raise InvalidSelection
        candidate = candidates.get(selection.handle)
        if (
            candidate is None or selection.handle in handles
            or type(selection.start) is not int or type(selection.end) is not int
            or not 0 <= selection.start < selection.end <= len(candidate.text)
            or selection.end - selection.start > remaining
        ):
            raise InvalidSelection
        excerpt = candidate.text[selection.start:selection.end]
        value = next((
            match for start, passage, match in supported_passages(intent, candidate.text)
            if start == selection.start and passage == excerpt
        ), None)
        if value is None:
            raise InvalidSelection
        selected_value = value
        passages.append(SavedPassage(text=excerpt, evidence=candidate.evidence))
        handles.add(selection.handle)
        remaining -= len(excerpt)
    if passages and intent.access_review_labels and any(
        value != selected_value
        for candidate in candidates.values()
        for _, _, value in supported_passages(intent, candidate.text)
    ):
        raise InvalidSelection
    return passages


async def evidence_is_current(connection: AsyncConnection, tenant_id: UUID, evidence: list[Evidence]) -> bool:
    if not evidence:
        return True
    doc_ids = {item.citation.document_id for item in evidence}
    doc_rows = (await connection.execute(
        select(
            documents.c.id, documents.c.filename, documents.c.object_key, documents.c.expected_sha256,
            documents.c.expected_size_bytes, documents.c.expected_content_type,
        )
        .where(documents.c.tenant_id == tenant_id, documents.c.id.in_(doc_ids), documents.c.status == "verified")
        .order_by(documents.c.id).with_for_update(read=True)
    )).mappings()
    docs = {row.id: row for row in doc_rows}

    # Completion and requeue hold the extraction row before changing its pages.
    job_rows = (await connection.execute(
        select(extractions.c.document_id, extractions.c.finished_at, extractions.c.page_count)
        .where(extractions.c.tenant_id == tenant_id, extractions.c.document_id.in_(doc_ids),
               extractions.c.status == "complete")
        .order_by(extractions.c.document_id).with_for_update(read=True)
    )).mappings()
    jobs = {row.document_id: row for row in job_rows}

    keys = [(item.citation.document_id, item.citation.page_number) for item in evidence]
    page_key = tuple_(document_pages.c.document_id, document_pages.c.page_number)
    page_rows = (await connection.execute(
        select(document_pages.c.document_id, document_pages.c.page_number, document_pages.c.text)
        .where(document_pages.c.tenant_id == tenant_id, page_key.in_(keys))
        .order_by(document_pages.c.document_id, document_pages.c.page_number).with_for_update(read=True)
    )).mappings()
    digests = {(row.document_id, row.page_number): page_digest(row.text) for row in page_rows}

    for item in evidence:
        citation = item.citation
        doc = docs.get(citation.document_id)
        job = jobs.get(citation.document_id)
        if (
            doc is None or job is None or doc.filename != citation.filename
            or doc.object_key != item.object_key or doc.expected_sha256.hex() != item.object_sha256
            or doc.expected_size_bytes != item.object_size or doc.expected_content_type != item.object_content_type
            or job.finished_at != citation.extraction_finished_at or not 1 <= citation.page_number <= job.page_count
            or digests.get((citation.document_id, citation.page_number)) != item.page_sha256
        ):
            return False
    return True


def answer_view(
    answer_id: UUID, question: str, status: AnswerStatus, passages: list[SavedPassage], updated_at: datetime,
    feedback: AnswerFeedback | None = None,
) -> AnswerView:
    return AnswerView(result=AnswerResult(
        id=answer_id, question=question, status=status, updated_at=updated_at, feedback=feedback,
        passages=[AnswerPassage(text=item.text, citation=item.evidence.citation) for item in passages],
    ))


def parse_answer_intent(state: AnswerState) -> AnswerState:
    return {"intent": question_intent(state["question"])}


async def retrieve_answer_evidence(state: AnswerState, runtime: Runtime[AnswerContext]) -> AnswerState:
    context = runtime.context
    intent = state["intent"]
    assert context is not None and intent is not None
    return {"candidates": await retrieve(context.engine, context.access, intent)}


async def select_answer_evidence(state: AnswerState) -> AnswerState:
    intent = state["intent"]
    candidates = state["candidates"]
    assert intent is not None
    selected = await asyncio.to_thread(
        select_passages, intent, {key: candidate.text for key, candidate in candidates.items()},
    )
    passages = (
        await asyncio.to_thread(validate_selections, intent, candidates, selected)
        if intent.access_review_labels else validate_selections(intent, candidates, selected)
    )
    return {"passages": passages}


async def select_model_evidence(state: AnswerState, runtime: Runtime[AnswerContext]) -> AnswerState:
    context = runtime.context
    assert context is not None and context.semantic is not None and context.gemini is not None
    question = state["question"]
    if contains_answer_directive(question):
        return {}
    try:
        async with asyncio.timeout(MODEL_ANSWER_TIMEOUT_SECONDS - 3):
            previous_question = None
            if _FOLLOW_UP.match(question):
                previous = (await latest_answer(context.engine, context.access)).result
                if previous is not None and previous.status == "answered" and not contains_answer_directive(previous.question):
                    previous_question = previous.question
            query = f"{previous_question}\n{question}" if previous_question is not None else question
            matches = await semantic_search(context.engine, context.access, context.semantic, query)
            choices = []
            candidates = {}
            for match in matches:
                if contains_answer_directive(match.page_text):
                    continue
                evidence = Evidence(
                    citation=AnswerCitation.model_validate(match.hit.model_dump()),
                    object_key=match.object_key, object_sha256=match.object_sha256, object_size=match.object_size,
                    object_content_type=match.object_content_type, page_sha256=page_digest(match.page_text),
                )
                excerpts = [
                    (excerpt, evidence) for start, excerpt in page_passages(match.page_text)
                    if match.start <= start and start + len(excerpt) <= match.end and is_factual_passage(excerpt)
                ][:3]
                if excerpts:
                    candidates[uuid4()] = Candidate(evidence, match.page_text)
                    choices.extend(excerpts)
            if not choices:
                return {}
            await context.access.before_response()
            selected = await context.gemini.choose_excerpt(
                question, [excerpt for excerpt, _ in choices], previous_question=previous_question,
            )
    except (SemanticUnavailable, GeminiUnavailable, TimeoutError):
        return {}
    if type(selected) is not int or not 0 <= selected < len(choices):
        return {}
    excerpt, evidence = choices[selected]
    return {"candidates": candidates, "passages": [SavedPassage(text=excerpt, evidence=evidence)]}


def route_question(state: AnswerState) -> str:
    if state["intent"] is not None:
        return "retrieve"
    return "model" if state["allow_model"] else "abstain"


_answer_builder = StateGraph(AnswerState, context_schema=AnswerContext)
_answer_builder.add_node("parse_question", parse_answer_intent)
_answer_builder.add_node("retrieve_evidence", retrieve_answer_evidence)
_answer_builder.add_node("select_and_validate", select_answer_evidence)
_answer_builder.add_node("model_evidence", select_model_evidence)
_answer_builder.add_edge(START, "parse_question")
_answer_builder.add_conditional_edges(
    "parse_question", route_question,
    {"retrieve": "retrieve_evidence", "model": "model_evidence", "abstain": END},
)
_answer_builder.add_conditional_edges(
    "retrieve_evidence", lambda state: "select" if 0 < len(state["candidates"]) <= MAX_CANDIDATES else "abstain",
    {"select": "select_and_validate", "abstain": END},
)
_answer_builder.add_edge("select_and_validate", END)
_answer_builder.add_edge("model_evidence", END)
_answer_graph = _answer_builder.compile()


async def ask_answer(
    engine: AsyncEngine, access: DocumentAccess, question: str, *,
    semantic: SemanticProviders | None = None, gemini: GeminiAnswers | None = None,
) -> AnswerView:
    # Document contents and questions stay in this request, even when tracing is configured elsewhere.
    with tracing_context(enabled=False):
        answer = await _answer_graph.ainvoke(
            {"question": question, "allow_model": semantic is not None and gemini is not None},
            context=AnswerContext(engine, access, semantic, gemini),
        )
    intent = answer["intent"]
    candidates = answer.get("candidates", {})
    passages = answer.get("passages", [])
    status = "answered" if passages else "insufficient_evidence"
    values = {
        "question": question, "status": status,
        "passages": [passage.model_dump(mode="json") for passage in passages],
        "updated_at": func.clock_timestamp(),
    }
    answer_id = uuid4()
    latest_values = values | {"history_id": answer_id}
    statement = insert(answers).values(**latest_values, tenant_id=access.tenant_id, actor_id=access.session.actor_id)
    evidence = [page.evidence for page in candidates.values()]
    async with access.transaction(engine) as connection:
        if intent is not None and intent.access_review_labels:
            current = await connection.execute(ACCESS_REVIEW_KEYS, access_review_parameters(access.tenant_id, intent))
            if {(row.document_id, row.page_number) for row in current} != {
                (item.citation.document_id, item.citation.page_number) for item in evidence
            }:
                raise AnswerEvidenceChanged
        if not await evidence_is_current(connection, access.tenant_id, evidence):
            raise AnswerEvidenceChanged
        updated_at = await connection.scalar(
            statement.on_conflict_do_update(index_elements=[answers.c.tenant_id, answers.c.actor_id], set_=latest_values)
            .returning(answers.c.updated_at)
        )
        await connection.execute(history.insert().values(values | {
            "id": answer_id,
            "tenant_id": access.tenant_id,
            "actor_id": access.session.actor_id,
            "updated_at": updated_at,
        }))
    return answer_view(answer_id, question, status, passages, updated_at)


saved_passages = TypeAdapter(list[SavedPassage])


async def latest_answer(engine: AsyncEngine, access: DocumentAccess) -> AnswerView:
    answer_id = select(answers.c.history_id).where(
        answers.c.tenant_id == access.tenant_id, answers.c.actor_id == access.session.actor_id,
    ).scalar_subquery()
    return await read_saved_answer(engine, access, answer_id)


async def read_saved_answer(
    engine: AsyncEngine, access: DocumentAccess, answer_id: UUID | ScalarSelect[UUID],
) -> AnswerView:
    statement = select(history).where(
        history.c.tenant_id == access.tenant_id, history.c.actor_id == access.session.actor_id,
        history.c.id == answer_id,
    )
    async with access.transaction(engine) as connection:
        row = (await connection.execute(statement)).mappings().one_or_none()
        if row is None:
            return AnswerView(result=None)
        passages = saved_passages.validate_python(row.passages)
        if not await evidence_is_current(connection, access.tenant_id, [passage.evidence for passage in passages]):
            return answer_view(row.id, row.question, "stale", [], row.updated_at, row.feedback)
        return answer_view(row.id, row.question, row.status, passages, row.updated_at, row.feedback)


async def historical_answer(engine: AsyncEngine, access: DocumentAccess, answer_id: UUID) -> AnswerView:
    return await read_saved_answer(engine, access, answer_id)


async def save_answer_feedback(
    engine: AsyncEngine, access: DocumentAccess, answer_id: UUID, feedback: AnswerFeedback,
) -> FeedbackRequest | None:
    async with access.transaction(engine) as connection:
        value = await connection.scalar(update(history).where(
            history.c.tenant_id == access.tenant_id, history.c.actor_id == access.session.actor_id,
            history.c.id == answer_id,
        ).values(feedback=feedback).returning(history.c.feedback))
    return FeedbackRequest(feedback=value) if value is not None else None


async def list_answer_history(
    engine: AsyncEngine, access: DocumentAccess, before: UUID | None,
) -> AnswerHistory:
    scope = (history.c.tenant_id == access.tenant_id, history.c.actor_id == access.session.actor_id)
    statement = (
        select(history.c.id, history.c.question, history.c.updated_at)
        .where(*scope)
        .order_by(history.c.updated_at.desc(), history.c.id.desc())
        .limit(HISTORY_PAGE_SIZE + 1)
    )
    if before is not None:
        cursor = select(history.c.updated_at, history.c.id).where(*scope, history.c.id == before).scalar_subquery()
        statement = statement.where(tuple_(history.c.updated_at, history.c.id) < cursor)
    async with access.transaction(engine) as connection:
        rows = (await connection.execute(statement)).mappings().all()
    items = [HistoryItem.model_validate(row) for row in rows[:HISTORY_PAGE_SIZE]]
    return AnswerHistory(items=items, next_cursor=items[-1].id if len(rows) > HISTORY_PAGE_SIZE else None)
