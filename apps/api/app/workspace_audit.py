"""Persist and list a workspace's approval audit events."""

from datetime import datetime
from typing import Literal
from uuid import UUID, uuid4

from pydantic import AwareDatetime, BaseModel
from sqlalchemy import Column, DateTime, MetaData, String, Table, Uuid, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.identity import DocumentAccess

AuditKind = Literal["approval_requested", "approval_approved", "approval_rejected"]
audit_events = Table(
    "workspace_audit_events", MetaData(),
    Column("id", Uuid, primary_key=True),
    Column("tenant_id", Uuid, nullable=False),
    Column("actor_id", Uuid, nullable=False),
    Column("subject_id", Uuid, nullable=False),
    Column("event", String(24), nullable=False),
    Column("occurred_at", DateTime(timezone=True), nullable=False),
)


class AuditEvent(BaseModel):
    id: UUID
    actor_id: UUID
    subject_id: UUID
    event: AuditKind
    occurred_at: AwareDatetime


async def record_event(
    connection: AsyncConnection, access: DocumentAccess, subject_id: UUID, event: AuditKind, occurred_at: datetime,
) -> None:
    await connection.execute(audit_events.insert().values(
        id=uuid4(), tenant_id=access.tenant_id, actor_id=access.session.actor_id,
        subject_id=subject_id, event=event, occurred_at=occurred_at,
    ))


async def list_audit_events(engine: AsyncEngine, access: DocumentAccess) -> list[AuditEvent]:
    async with access.transaction(engine) as connection:
        rows = (await connection.execute(select(audit_events).where(
            audit_events.c.tenant_id == access.tenant_id,
        ).order_by(audit_events.c.occurred_at.desc(), audit_events.c.id.desc()).limit(50))).mappings().all()
    return [AuditEvent.model_validate(row) for row in rows]
