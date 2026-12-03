import asyncio
import base64
from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncEngine

from app.document_storage import VerifiedSource
from app.document_store import DATABASE_TIMEOUT_SECONDS, documents
from app.extraction_schema import document_pages, extractions
from app.extraction_store import owning_document
from app.identity import DocumentAccess

SourceDenial = Literal["document_not_found", "page_not_found", "search_result_stale"]


async def resolve_source(
    engine: AsyncEngine, access: DocumentAccess, document_id: UUID,
    page_number: int, finished_at: datetime,
) -> VerifiedSource | SourceDenial:
    cited_page = and_(
        document_pages.c.tenant_id == extractions.c.tenant_id,
        document_pages.c.document_id == extractions.c.document_id,
        document_pages.c.page_number == page_number,
    )
    statement = (
        select(
            documents.c.object_key, documents.c.expected_size_bytes,
            documents.c.expected_content_type, documents.c.expected_sha256,
            extractions.c.status, extractions.c.finished_at, extractions.c.page_count,
            document_pages.c.page_number,
        )
        .select_from(documents.outerjoin(extractions, owning_document).outerjoin(document_pages, cited_page))
        .where(
            documents.c.tenant_id == access.tenant_id, documents.c.id == document_id,
            documents.c.status == "verified",
        )
    )
    async with asyncio.timeout(DATABASE_TIMEOUT_SECONDS), engine.begin() as connection:
        await access.recheck(connection)
        row = (await connection.execute(statement)).mappings().one_or_none()
    if row is None:
        return "document_not_found"
    if row.status != "complete" or row.finished_at != finished_at:
        return "search_result_stale"
    if page_number > row.page_count or row.page_number is None:
        return "page_not_found"
    return VerifiedSource(
        row.object_key, row.expected_size_bytes, row.expected_content_type,
        base64.b64encode(row.expected_sha256).decode("ascii"),
    )
