"""Review requests without executing document or policy changes."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, StringConstraints, field_validator
from sqlalchemy import Column, DateTime, MetaData, String, Table, Uuid, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine

from app.document_search import SearchRequest
from app.document_store import documents
from app.identity import DocumentAccess
from app.workspace_audit import record_event

approvals = Table(
    "document_approvals", MetaData(),
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("document_id", Uuid, nullable=False),
    Column("requested_by", Uuid, nullable=False),
    Column("action", String(16), nullable=False),
    Column("reason", String(500), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("status", String(8), nullable=False),
    Column("decided_by", Uuid),
    Column("decided_at", DateTime(timezone=True)),
)

Action = Literal["delete_document", "modify_policy"]
Decision = Literal["approved", "rejected"]
ApprovalStatus = Literal["pending", "approved", "rejected"]


class ApprovalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    id: UUID
    document_id: UUID
    action: Action
    reason: Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=500)]

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, value: str) -> str:
        return SearchRequest.valid_text(value)


class ApprovalDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    decision: Decision


class Approval(BaseModel):
    id: UUID
    document_id: UUID
    action: Action
    reason: str
    requested_by: UUID
    created_at: AwareDatetime
    status: ApprovalStatus
    decided_by: UUID | None
    decided_at: AwareDatetime | None


class ApprovalConflict(Exception):
    pass


async def submit_approval(
    engine: AsyncEngine, access: DocumentAccess, payload: ApprovalRequest,
) -> Approval | None:
    actor = access.session.actor_id
    scope = (approvals.c.tenant_id == access.tenant_id, approvals.c.id == payload.id)
    async with access.transaction(engine) as connection:
        target = await connection.scalar(select(documents.c.id).where(
            documents.c.tenant_id == access.tenant_id, documents.c.id == payload.document_id,
            documents.c.status == "verified",
        ).with_for_update(read=True))
        if target is None:
            return None
        statement = insert(approvals).values(
            **payload.model_dump(), tenant_id=access.tenant_id, requested_by=actor,
            status="pending", created_at=func.clock_timestamp(),
        ).on_conflict_do_nothing().returning(approvals)
        row = (await connection.execute(statement)).mappings().one_or_none()
        if row is None:
            row = (await connection.execute(select(approvals).where(*scope))).mappings().one()
            if (
                row.requested_by != actor or row.document_id != payload.document_id
                or row.action != payload.action or row.reason != payload.reason
            ):
                raise ApprovalConflict
        else:
            await record_event(connection, access, payload.id, "approval_requested", row.created_at)
        return Approval.model_validate(row)


async def decide_approval(
    engine: AsyncEngine, access: DocumentAccess, request_id: UUID, decision: Decision,
) -> Approval | None:
    scope = (approvals.c.tenant_id == access.tenant_id, approvals.c.id == request_id)
    actor = access.session.actor_id
    async with access.transaction(engine) as connection:
        statement = update(approvals).where(*scope, approvals.c.status == "pending").values(
            status=decision, decided_at=func.clock_timestamp(), decided_by=actor,
        ).returning(approvals)
        row = (await connection.execute(statement)).mappings().one_or_none()
        if row is None:
            row = (await connection.execute(select(approvals).where(*scope))).mappings().one_or_none()
            if row is None:
                return None
            if row.status != decision or row.decided_by != actor:
                raise ApprovalConflict
        else:
            event = "approval_approved" if decision == "approved" else "approval_rejected"
            await record_event(connection, access, request_id, event, row.decided_at)
        return Approval.model_validate(row)


async def list_approvals(
    engine: AsyncEngine, access: DocumentAccess, status: ApprovalStatus,
) -> list[Approval]:
    statement = select(approvals).where(
        approvals.c.tenant_id == access.tenant_id, approvals.c.status == status,
    ).order_by(approvals.c.created_at.desc(), approvals.c.id.desc()).limit(50)
    async with access.transaction(engine) as connection:
        rows = (await connection.execute(statement)).mappings().all()
    return [Approval.model_validate(row) for row in rows]
