"""Index verified PDFs and resolve vector results against current page text."""

import argparse
import asyncio
import logging
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID

from sqlalchemy import Column, DateTime, MetaData, Table, Uuid, and_, select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from app.document_search import SearchHit
from app.document_store import DATABASE_TIMEOUT_SECONDS, documents
from app.extraction_schema import document_pages, extractions
from app.identity import DocumentAccess
from app.semantic_providers import SemanticProviders, SemanticUnavailable
from app.settings import DatabaseSettings

CHUNK_LENGTH = 1200
VECTOR_BATCH_SIZE = 24
SEARCH_RESULTS = 8
INDEX_POLL_SECONDS = 15
logger = logging.getLogger(__name__)
_VECTOR_ID = re.compile(r"([0-9a-f]{32}):([1-9][0-9]{0,2}):([0-9]{1,6}):([0-9]{1,6}):([0-9a-f]{64})")

semantic_index = Table(
    "document_semantic_index", MetaData(),
    Column("tenant_id", Uuid, primary_key=True),
    Column("document_id", Uuid, primary_key=True),
    Column("extraction_finished_at", DateTime(timezone=True), nullable=False),
)
_pages = (
    document_pages.join(documents, and_(
        documents.c.tenant_id == document_pages.c.tenant_id,
        documents.c.id == document_pages.c.document_id,
    )).join(extractions, and_(
        extractions.c.tenant_id == document_pages.c.tenant_id,
        extractions.c.document_id == document_pages.c.document_id,
    ))
)
_current_pages = (
    select(
        document_pages.c.document_id, document_pages.c.page_number, document_pages.c.text,
        documents.c.filename, extractions.c.finished_at.label("extraction_finished_at"),
        documents.c.object_key, documents.c.expected_sha256, documents.c.expected_size_bytes,
        documents.c.expected_content_type,
    )
    .select_from(_pages)
    .where(documents.c.status == "verified", extractions.c.status == "complete",
           document_pages.c.page_number.between(1, extractions.c.page_count))
)


@dataclass(frozen=True)
class SemanticMatch:
    hit: SearchHit
    page_text: str
    start: int
    end: int
    object_key: str
    object_sha256: str
    object_size: int
    object_content_type: str


class SemanticIndexChanged(Exception):
    pass


def page_signature(finished_at: datetime, text: str) -> str:
    return sha256(f"{finished_at.astimezone(UTC).isoformat()}\x1f{text}".encode()).hexdigest()


def chunk_ranges(value: str) -> Iterator[tuple[int, int]]:
    start = 0
    while start < len(value):
        end = min(len(value), start + CHUNK_LENGTH)
        if end < len(value):
            split = value.rfind(" ", start + CHUNK_LENGTH // 2, end)
            if split >= 0:
                end = split + 1
        fragment = value[start:end]
        if fragment.strip():
            yield start + len(fragment) - len(fragment.lstrip()), start + len(fragment.rstrip())
        start = end


async def index_verified_document(
    engine: AsyncEngine, providers: SemanticProviders, tenant_id: UUID, document_id: UUID,
) -> int | None:
    scoped = (
        _current_pages.where(document_pages.c.tenant_id == tenant_id, document_pages.c.document_id == document_id)
        .order_by(document_pages.c.page_number)
    )
    async with asyncio.timeout(DATABASE_TIMEOUT_SECONDS), engine.connect() as connection:
        rows = (await connection.execute(scoped)).mappings().all()
    if not rows:
        return None

    vectors = []
    count = 0
    for row in rows:
        signature = page_signature(row.extraction_finished_at, row.text)
        for start, end in chunk_ranges(row.text):
            vectors.append({
                "id": f"{document_id.hex}:{row.page_number}:{start}:{end}:{signature}",
                "values": await providers.embed(row.text[start:end]),
            })
            if len(vectors) == VECTOR_BATCH_SIZE:
                await providers.upsert(tenant_id, vectors)
                count += len(vectors)
                vectors = []
    if vectors:
        await providers.upsert(tenant_id, vectors)
        count += len(vectors)

    published = insert(semantic_index).values(
        tenant_id=tenant_id, document_id=document_id, extraction_finished_at=rows[0].extraction_finished_at,
    )
    async with asyncio.timeout(DATABASE_TIMEOUT_SECONDS), engine.begin() as connection:
        current = (await connection.execute(scoped.with_for_update(read=True))).mappings().all()
        if current != rows:
            raise SemanticIndexChanged
        await connection.execute(published.on_conflict_do_update(
            index_elements=[semantic_index.c.tenant_id, semantic_index.c.document_id],
            set_={"extraction_finished_at": published.excluded.extraction_finished_at},
        ))
    return count


async def semantic_search(
    engine: AsyncEngine, access: DocumentAccess, providers: SemanticProviders, query: str,
) -> list[SemanticMatch]:
    await access.before_response()
    vector_ids = await providers.search(access.tenant_id, query, 32)
    positions = []
    for vector_id in dict.fromkeys(vector_ids):
        match = _VECTOR_ID.fullmatch(vector_id)
        if match:
            positions.append((UUID(hex=match[1]), int(match[2]), int(match[3]), int(match[4]), match[5]))
    page_keys = {(document_id, page_number) for document_id, page_number, *_ in positions}
    async with access.transaction(engine) as connection:
        if not page_keys:
            return []
        rows = (await connection.execute(_current_pages.join(semantic_index, and_(
            semantic_index.c.tenant_id == document_pages.c.tenant_id,
            semantic_index.c.document_id == document_pages.c.document_id,
            semantic_index.c.extraction_finished_at == extractions.c.finished_at,
        )).where(
            document_pages.c.tenant_id == access.tenant_id,
            tuple_(document_pages.c.document_id, document_pages.c.page_number).in_(page_keys),
        ))).mappings()
        pages = {(row.document_id, row.page_number): row for row in rows}
    hits = []
    seen = set()
    for document_id, page_number, start, end, signature in positions:
        key = (document_id, page_number)
        row = pages.get(key)
        if (
            row is None or key in seen or signature != page_signature(row.extraction_finished_at, row.text)
            or (start, end) not in chunk_ranges(row.text)
        ):
            continue
        seen.add(key)
        hit = SearchHit(document_id=document_id, page_number=page_number, filename=row.filename,
                        extraction_finished_at=row.extraction_finished_at, snippet=row.text[start:end])
        hits.append(SemanticMatch(
            hit, row.text, start, end, row.object_key, row.expected_sha256.hex(),
            row.expected_size_bytes, row.expected_content_type,
        ))
        if len(hits) == SEARCH_RESULTS:
            break
    return hits


async def watch_index(engine: AsyncEngine, providers: SemanticProviders, tenant_id: UUID) -> None:
    statement = (
        select(extractions.c.document_id)
        .select_from(extractions.join(documents, and_(
            extractions.c.tenant_id == documents.c.tenant_id, extractions.c.document_id == documents.c.id,
        )).outerjoin(semantic_index, and_(
            semantic_index.c.tenant_id == extractions.c.tenant_id,
            semantic_index.c.document_id == extractions.c.document_id,
            semantic_index.c.extraction_finished_at == extractions.c.finished_at,
        )))
        .where(extractions.c.tenant_id == tenant_id, extractions.c.status == "complete",
               documents.c.status == "verified", semantic_index.c.document_id.is_(None))
        .order_by(extractions.c.document_id)
        .limit(100)
    )
    position: UUID | None = None
    while True:
        batch = statement if position is None else statement.where(extractions.c.document_id > position)
        async with asyncio.timeout(DATABASE_TIMEOUT_SECONDS), engine.connect() as connection:
            document_ids = (await connection.scalars(batch)).all()
        for document_id in document_ids:
            try:
                await index_verified_document(engine, providers, tenant_id, document_id)
            except SemanticIndexChanged:
                continue
            except SemanticUnavailable:
                logger.warning("Semantic index provider unavailable. The document will be retried.")
        if document_ids:
            position = document_ids[-1]
        else:
            position = None
            await asyncio.sleep(INDEX_POLL_SECONDS)


async def run_index(tenant_id: UUID, document_id: UUID | None) -> None:
    providers = SemanticProviders.from_environment()
    if providers is None:
        raise SemanticUnavailable
    engine = create_async_engine(DatabaseSettings.from_environment().url(), poolclass=NullPool, hide_parameters=True)
    try:
        if document_id is None:
            await watch_index(engine, providers, tenant_id)
            return
        indexed = await index_verified_document(engine, providers, tenant_id, document_id)
        if indexed is None:
            raise SystemExit("No complete verified document found in that workspace.")
        print(f"Indexed {indexed} excerpts.")
    finally:
        await engine.dispose()
        await providers.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Index verified PDFs with Titan and Pinecone.")
    parser.add_argument("--workspace", type=UUID, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--document", type=UUID)
    mode.add_argument("--watch", action="store_true")
    args = parser.parse_args()
    try:
        asyncio.run(run_index(args.workspace, args.document))
    except SemanticIndexChanged:
        raise SystemExit("The extraction changed. Retry with the current document.") from None
    except SemanticUnavailable:
        raise SystemExit("Semantic indexing is disabled or a provider is unavailable.") from None
    except KeyboardInterrupt:
        pass
