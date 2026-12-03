import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import and_, delete, func, insert, or_, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.document_store import DATABASE_TIMEOUT_SECONDS, Document, documents
from app.extraction_schema import document_pages, extractions

MAX_ATTEMPTS = 3
LEASE_DURATION = timedelta(seconds=90)
RETRY_DELAYS = (timedelta(seconds=5), timedelta(seconds=30))
STATUS_PAGE_SIZE = 25

owning_document = and_(
    documents.c.tenant_id == extractions.c.tenant_id,
    documents.c.id == extractions.c.document_id,
)


@dataclass(frozen=True)
class Claim:
    document: Document
    token: UUID
    attempt: int


def job_scope(tenant_id: UUID, document_id: UUID):
    return and_(extractions.c.tenant_id == tenant_id, extractions.c.document_id == document_id)


def failure_values(now: datetime, attempt: int, code: str, retryable: bool) -> dict:
    retry = retryable and attempt < MAX_ATTEMPTS
    return {
        "status": "queued" if retry else "failed",
        "available_at": now + RETRY_DELAYS[attempt - 1] if retry else None,
        "lease_token": None,
        "lease_expires_at": None,
        "updated_at": now,
        "finished_at": None if retry else now,
        "error_code": None if retry else code,
    }


class ExtractionStore:
    def __init__(self, engine: AsyncEngine):
        self.engine = engine

    async def claim(self) -> Claim | None:
        due = (
            select(documents, extractions.c.attempt_count)
            .join_from(extractions, documents, owning_document)
            .where(
                documents.c.status == "verified", extractions.c.status == "queued",
                extractions.c.available_at <= func.statement_timestamp(),
            )
            .order_by(extractions.c.available_at, extractions.c.tenant_id, extractions.c.document_id)
            .limit(1)
            .with_for_update(of=extractions, skip_locked=True)
        )
        async with asyncio.timeout(DATABASE_TIMEOUT_SECONDS), self.engine.begin() as connection:
            row = (await connection.execute(due)).mappings().one_or_none()
            if row is None:
                return None
            fields = dict(row)
            attempt = fields.pop("attempt_count") + 1
            document = Document(**fields)
            token = uuid4()
            await connection.execute(
                update(extractions).where(job_scope(document.tenant_id, document.id)).values(
                    status="running", attempt_count=attempt, available_at=None, lease_token=token,
                    lease_expires_at=func.statement_timestamp() + LEASE_DURATION,
                    updated_at=func.statement_timestamp(),
                )
            )
            return Claim(document, token, attempt)

    async def reap(self) -> int:
        expired = (
            select(extractions.c.tenant_id, extractions.c.document_id, extractions.c.attempt_count)
            .where(
                extractions.c.status == "running",
                extractions.c.lease_expires_at <= func.statement_timestamp(),
            )
            .order_by(extractions.c.lease_expires_at, extractions.c.tenant_id, extractions.c.document_id)
            .limit(25)
            .with_for_update(skip_locked=True)
        )
        async with asyncio.timeout(DATABASE_TIMEOUT_SECONDS), self.engine.begin() as connection:
            rows = (await connection.execute(expired)).mappings().all()
            if rows:
                now = await connection.scalar(select(func.clock_timestamp()))
                for row in rows:
                    await connection.execute(
                        update(extractions)
                        .where(job_scope(row.tenant_id, row.document_id), extractions.c.lease_expires_at <= now)
                        .values(**failure_values(now, row.attempt_count, "worker_interrupted", True))
                    )
            return len(rows)

    async def _lock_live_claim(self, connection: AsyncConnection, claim: Claim) -> datetime | None:
        deadline = await connection.scalar(
            select(extractions.c.lease_expires_at)
            .where(
                job_scope(claim.document.tenant_id, claim.document.id),
                extractions.c.status == "running", extractions.c.lease_token == claim.token,
            )
            .with_for_update()
        )
        if deadline is None:
            return None
        now = await connection.scalar(select(func.clock_timestamp()))
        return now if now < deadline else None

    async def complete(self, claim: Claim, texts: list[str]) -> bool:
        document = claim.document
        async with asyncio.timeout(DATABASE_TIMEOUT_SECONDS), self.engine.begin() as connection:
            now = await self._lock_live_claim(connection, claim)
            if now is None:
                return False
            await connection.execute(insert(document_pages), [
                {"tenant_id": document.tenant_id, "document_id": document.id, "page_number": number, "text": text}
                for number, text in enumerate(texts, 1)
            ])
            await connection.execute(
                update(extractions).where(job_scope(document.tenant_id, document.id)).values(
                    status="complete", lease_token=None, lease_expires_at=None,
                    updated_at=now, finished_at=now, page_count=len(texts),
                    text_page_count=sum(bool(text.strip()) for text in texts),
                )
            )
            return True

    async def fail(self, claim: Claim, code: str, retryable: bool) -> bool:
        async with asyncio.timeout(DATABASE_TIMEOUT_SECONDS), self.engine.begin() as connection:
            now = await self._lock_live_claim(connection, claim)
            if now is None:
                return False
            await connection.execute(
                update(extractions)
                .where(job_scope(claim.document.tenant_id, claim.document.id))
                .values(**failure_values(now, claim.attempt, code, retryable))
            )
            return True

    async def requeue(
        self, tenant_id: UUID, document_id: UUID, finished_at: datetime,
        authorize: Callable[[AsyncConnection], Awaitable[None]] | None,
    ) -> Literal["queued", "changed", "missing"]:
        scoped = job_scope(tenant_id, document_id)
        verified = select(documents.c.id).where(owning_document, documents.c.status == "verified").exists()
        now = func.statement_timestamp()
        retry = (
            update(extractions)
            .where(
                scoped, verified, extractions.c.finished_at == finished_at,
                or_(
                    extractions.c.status == "failed",
                    and_(extractions.c.status == "complete", extractions.c.text_page_count == 0),
                ),
            )
            .values(
                status="queued", attempt_count=0, available_at=now, updated_at=now, finished_at=None,
                error_code=None, page_count=None, text_page_count=None,
            )
            .returning(extractions.c.document_id)
        )
        async with asyncio.timeout(DATABASE_TIMEOUT_SECONDS), self.engine.begin() as connection:
            if authorize is not None:
                await authorize(connection)
            if await connection.scalar(retry) is None:
                found = await connection.scalar(select(extractions.c.document_id).where(scoped, verified))
                return "missing" if found is None else "changed"
            await connection.execute(delete(document_pages).where(
                document_pages.c.tenant_id == tenant_id, document_pages.c.document_id == document_id,
            ))
            return "queued"

    async def status_page(
        self, tenant_id: UUID, cursor: tuple[datetime, UUID] | None,
        authorize: Callable[[AsyncConnection], Awaitable[None]] | None,
    ):
        statement = (
            select(
                documents.c.id.label("document_id"), documents.c.filename, documents.c.verified_at,
                extractions.c.status.label("extraction_status"), extractions.c.error_code,
                extractions.c.page_count, extractions.c.text_page_count, extractions.c.finished_at,
            )
            .select_from(documents.join(extractions, owning_document))
            .where(documents.c.tenant_id == tenant_id, documents.c.status == "verified")
            .order_by(documents.c.verified_at.desc(), documents.c.id.desc())
            .limit(STATUS_PAGE_SIZE + 1)
        )
        if cursor is not None:
            statement = statement.where(tuple_(documents.c.verified_at, documents.c.id) < cursor)
        async with asyncio.timeout(DATABASE_TIMEOUT_SECONDS), self.engine.begin() as connection:
            if authorize is not None:
                await authorize(connection)
            return (await connection.execute(statement)).mappings().all()
