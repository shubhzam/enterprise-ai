import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    Column,
    DateTime,
    Integer,
    LargeBinary,
    MetaData,
    String,
    Table,
    Uuid,
    func,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.extraction_schema import extractions

PDF_CONTENT_TYPE = "application/pdf"
MIN_UPLOAD_BYTES = 5
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
DATABASE_TIMEOUT_SECONDS = 3

documents = Table(
    "documents",
    MetaData(),
    Column("id", Uuid, primary_key=True),
    Column("tenant_id", Uuid, nullable=False),
    Column("created_by", Uuid, nullable=False),
    Column("idempotency_key", Uuid, nullable=False),
    Column("object_key", String, nullable=False),
    Column("filename", String, nullable=False),
    Column("expected_content_type", String, nullable=False),
    Column("expected_size_bytes", Integer, nullable=False),
    Column("expected_sha256", LargeBinary, nullable=False),
    Column("status", String, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("upload_deadline", DateTime(timezone=True), nullable=False),
    Column("verified_at", DateTime(timezone=True)),
    Column("rejection_reason", String),
)


@dataclass(frozen=True)
class Document:
    id: UUID
    tenant_id: UUID
    created_by: UUID
    idempotency_key: UUID
    object_key: str
    filename: str
    expected_content_type: str
    expected_size_bytes: int
    expected_sha256: bytes
    status: str
    created_at: datetime
    upload_deadline: datetime
    verified_at: datetime | None = None
    rejection_reason: str | None = None


class DocumentStore:
    def __init__(
        self, engine: AsyncEngine, authorize: Callable[[AsyncConnection], Awaitable[None]] | None = None,
    ):
        self.engine = engine
        self.authorize = authorize

    async def create_or_read(self, document: Document) -> tuple[Document, bool]:
        statement = (
            insert(documents)
            .values(vars(document))
            .on_conflict_do_nothing(index_elements=["tenant_id", "created_by", "idempotency_key"])
            .returning(documents)
        )
        async with asyncio.timeout(DATABASE_TIMEOUT_SECONDS), self.engine.begin() as connection:
            if self.authorize is not None:
                await self.authorize(connection)
            row = (await connection.execute(statement)).mappings().one_or_none()
            if row is not None:
                return Document(**row), True

            existing = select(documents).where(
                documents.c.tenant_id == document.tenant_id,
                documents.c.created_by == document.created_by,
                documents.c.idempotency_key == document.idempotency_key,
            )
            row = (await connection.execute(existing)).mappings().one()
            return Document(**row), False

    async def find(self, tenant_id: UUID, document_id: UUID) -> Document | None:
        statement = select(documents).where(
            documents.c.tenant_id == tenant_id, documents.c.id == document_id
        )
        async with asyncio.timeout(DATABASE_TIMEOUT_SECONDS), self.engine.connect() as connection:
            if self.authorize is not None:
                await self.authorize(connection)
            row = (await connection.execute(statement)).mappings().one_or_none()
            return Document(**row) if row is not None else None

    async def finish(self, document: Document, rejection_reason: str | None) -> Document:
        values = (
            {"status": "rejected", "rejection_reason": rejection_reason}
            if rejection_reason is not None
            else {"status": "verified", "verified_at": func.statement_timestamp()}
        )
        scoped = (documents.c.tenant_id == document.tenant_id, documents.c.id == document.id)
        statement = (
            update(documents)
            .where(*scoped, documents.c.status == "pending")
            .values(**values)
            .returning(documents)
        )
        async with asyncio.timeout(DATABASE_TIMEOUT_SECONDS), self.engine.begin() as connection:
            if self.authorize is not None:
                await self.authorize(connection)
            row = (await connection.execute(statement)).mappings().one_or_none()
            if row is None:
                row = (await connection.execute(select(documents).where(*scoped))).mappings().one()
            elif rejection_reason is None:
                await connection.execute(
                    insert(extractions).values(
                        tenant_id=document.tenant_id, document_id=document.id, status="queued",
                        attempt_count=0, available_at=func.statement_timestamp(),
                    ).on_conflict_do_nothing(index_elements=[extractions.c.tenant_id, extractions.c.document_id])
                )
            return Document(**row)
