import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, StringConstraints, TypeAdapter, field_validator
from sqlalchemy import Column, DateTime, MetaData, String, Table, Uuid, func, select, text, tuple_
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.answer_passages import (
    MAX_EXCERPT, MAX_PASSAGES, PassageSelection, QuestionIntent, question_intent, select_passages, subject_words,
    supported_passages,
)
from app.document_search import SearchRequest
from app.document_store import DATABASE_TIMEOUT_SECONDS, documents
from app.extraction_schema import document_pages, extractions
from app.identity import DocumentAccess

ANSWER_TIMEOUT_SECONDS = 4
MAX_CANDIDATES = 12

answers = Table(
    "document_answers", MetaData(),
    Column("tenant_id", Uuid, primary_key=True),
    Column("actor_id", Uuid, primary_key=True),
    Column("question", String(400), nullable=False),
    Column("status", String(21), nullable=False),
    Column("passages", JSONB, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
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


class AnswerResult(BaseModel):
    question: str
    status: AnswerStatus
    passages: list[AnswerPassage]
    updated_at: AwareDatetime


class AnswerView(BaseModel):
    result: AnswerResult | None


class AnswerEvidenceChanged(Exception):
    pass


class InvalidSelection(Exception):
    pass


@dataclass(frozen=True)
class Candidate:
    evidence: Evidence
    text: str


def page_digest(value: str) -> str:
    return sha256(value.encode()).hexdigest()


@asynccontextmanager
async def answer_transaction(engine: AsyncEngine, access: DocumentAccess) -> AsyncIterator[AsyncConnection]:
    async with asyncio.timeout(DATABASE_TIMEOUT_SECONDS), engine.begin() as connection:
        await connection.execute(text("SET LOCAL statement_timeout = '2s'"))
        await access.recheck(connection)
        yield connection
        await access.identity.check_expiry(connection, access.session)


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
    async with answer_transaction(engine, access) as connection:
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
    question: str, status: AnswerStatus, passages: list[SavedPassage], updated_at: datetime,
) -> AnswerView:
    return AnswerView(result=AnswerResult(
        question=question, status=status, updated_at=updated_at,
        passages=[AnswerPassage(text=item.text, citation=item.evidence.citation) for item in passages],
    ))


async def ask_answer(engine: AsyncEngine, access: DocumentAccess, question: str) -> AnswerView:
    intent = question_intent(question)
    candidates = {}
    passages = []
    if intent is not None:
        candidates = await retrieve(engine, access, intent)
        if len(candidates) <= MAX_CANDIDATES:
            selected = await asyncio.to_thread(
                select_passages, intent, {key: candidate.text for key, candidate in candidates.items()},
            )
            if intent.access_review_labels:
                passages = await asyncio.to_thread(validate_selections, intent, candidates, selected)
            else:
                passages = validate_selections(intent, candidates, selected)
    status = "answered" if passages else "insufficient_evidence"
    values = {
        "question": question, "status": status,
        "passages": [passage.model_dump(mode="json") for passage in passages],
        "updated_at": func.clock_timestamp(),
    }
    statement = insert(answers).values(**values, tenant_id=access.tenant_id, actor_id=access.session.actor_id)
    evidence = [page.evidence for page in candidates.values()]
    async with answer_transaction(engine, access) as connection:
        if intent is not None and intent.access_review_labels:
            current = await connection.execute(ACCESS_REVIEW_KEYS, access_review_parameters(access.tenant_id, intent))
            if {(row.document_id, row.page_number) for row in current} != {
                (item.citation.document_id, item.citation.page_number) for item in evidence
            }:
                raise AnswerEvidenceChanged
        if not await evidence_is_current(connection, access.tenant_id, evidence):
            raise AnswerEvidenceChanged
        updated_at = await connection.scalar(
            statement.on_conflict_do_update(index_elements=[answers.c.tenant_id, answers.c.actor_id], set_=values)
            .returning(answers.c.updated_at)
        )
    return answer_view(question, status, passages, updated_at)


saved_passages = TypeAdapter(list[SavedPassage])


async def latest_answer(engine: AsyncEngine, access: DocumentAccess) -> AnswerView:
    async with answer_transaction(engine, access) as connection:
        row = (await connection.execute(select(answers).where(
            answers.c.tenant_id == access.tenant_id, answers.c.actor_id == access.session.actor_id,
        ))).mappings().one_or_none()
        if row is None:
            return AnswerView(result=None)
        passages = saved_passages.validate_python(row.passages)
        if not await evidence_is_current(connection, access.tenant_id, [passage.evidence for passage in passages]):
            return answer_view(row.question, "stale", [], row.updated_at)
        return answer_view(row.question, row.status, passages, row.updated_at)
