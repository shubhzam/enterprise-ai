import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Annotated
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.document_store import DATABASE_TIMEOUT_SECONDS

PAGE_SIZE = 20
MAX_PAGE = 10
MAX_SNIPPET = 320

# Rank the scoped matches first. The extra row establishes whether more matches exist.
SEARCH = text("""
    WITH search_query AS MATERIALIZED (
        SELECT plainto_tsquery('pg_catalog.english'::regconfig, :query) AS terms
    ), ranked AS (
        SELECT p.document_id, d.filename, p.page_number, p.text, d.verified_at, q.terms,
               e.finished_at AS extraction_finished_at,
               ts_rank_cd(to_tsvector('pg_catalog.english'::regconfig, p.text), q.terms, 2) AS score
        FROM document_pages AS p
        JOIN document_extractions AS e
          ON e.tenant_id = p.tenant_id AND e.document_id = p.document_id
        JOIN documents AS d ON d.tenant_id = p.tenant_id AND d.id = p.document_id
        CROSS JOIN search_query AS q
        WHERE p.tenant_id = :tenant_id AND d.status = 'verified' AND e.status = 'complete'
          AND numnode(q.terms) > 0
          AND to_tsvector('pg_catalog.english'::regconfig, p.text) @@ q.terms
        ORDER BY score DESC, d.verified_at DESC, p.document_id, p.page_number
        LIMIT :lookahead OFFSET :offset
    ), headlines AS MATERIALIZED (
        SELECT *, row_number() OVER (
            ORDER BY score DESC, verified_at DESC, document_id, page_number
        ) AS position,
        CASE WHEN row_number() OVER (
            ORDER BY score DESC, verified_at DESC, document_id, page_number
        ) <= :page_size THEN
            ts_headline('pg_catalog.english'::regconfig, text, terms, :compact_options)
        END AS compact
        FROM ranked
    )
    SELECT document_id, filename, page_number, extraction_finished_at,
           CASE WHEN compact IS NULL OR strpos(compact, :start_marker) > 0 THEN compact
                ELSE ts_headline('pg_catalog.english'::regconfig, text, terms, :full_options)
           END AS snippet
    FROM headlines
    ORDER BY position
""")


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    query: Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=200)]
    page: Annotated[int, Field(strict=True, ge=1, le=MAX_PAGE)] = 1

    @field_validator("query")
    @classmethod
    def valid_text(cls, value: str) -> str:
        if "\x00" in value or any("\ud800" <= character <= "\udfff" for character in value):
            raise ValueError("Invalid query text")
        return value


class SearchHit(BaseModel):
    document_id: UUID
    filename: str
    page_number: int
    extraction_finished_at: datetime
    snippet: str


class SearchPage(BaseModel):
    items: list[SearchHit]
    next_page: int | None
    limit_reached: bool


def plain_snippet(marked: str, start_marker: str, stop_marker: str) -> str:
    marked = " ".join(marked.split())
    anchor = max(0, marked.find(start_marker))
    snippet = marked.replace(start_marker, "").replace(stop_marker, "")
    if len(snippet) <= MAX_SNIPPET:
        return snippet
    # Keep the first match in view even when a large preceding token fills the fragment.
    start = min(max(0, anchor - MAX_SNIPPET // 3), len(snippet) - MAX_SNIPPET + 1)
    end = min(start + MAX_SNIPPET - bool(start), len(snippet))
    if end < len(snippet):
        return ("…" if start else "") + snippet[start:end - 1].rstrip() + "…"
    return ("…" if start else "") + snippet[start:end].lstrip()


async def search_pages(
    engine: AsyncEngine, tenant_id: UUID, payload: SearchRequest,
    authorize: Callable[[AsyncConnection], Awaitable[None]] | None,
) -> SearchPage:
    marker = uuid4().hex
    start_marker, stop_marker = f"_{marker}_start_", f"_{marker}_stop_"
    markers = f"StartSel={start_marker},StopSel={stop_marker}"
    async with asyncio.timeout(DATABASE_TIMEOUT_SECONDS), engine.begin() as connection:
        await connection.execute(text("SET LOCAL statement_timeout = '2s'"))
        if authorize is not None:
            await authorize(connection)
        rows = (await connection.execute(SEARCH, {
            "tenant_id": tenant_id, "query": payload.query,
            "page_size": PAGE_SIZE, "lookahead": PAGE_SIZE + 1, "offset": PAGE_SIZE * (payload.page - 1),
            "start_marker": start_marker, "compact_options": f"{markers},MinWords=6,MaxWords=18,MaxFragments=2",
            "full_options": f"{markers},HighlightAll=true",
        })).mappings().all()

    more = len(rows) > PAGE_SIZE
    return SearchPage(
        items=[SearchHit(
            document_id=row.document_id, filename=row.filename, page_number=row.page_number,
            extraction_finished_at=row.extraction_finished_at,
            snippet=plain_snippet(row.snippet, start_marker, stop_marker),
        ) for row in rows[:PAGE_SIZE]],
        next_page=payload.page + 1 if more and payload.page < MAX_PAGE else None,
        limit_reached=more and payload.page == MAX_PAGE,
    )
