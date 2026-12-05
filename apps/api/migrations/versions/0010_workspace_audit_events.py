"""Retain workspace approval audit events independently of the documents."""

import sqlalchemy as sa
from alembic import op

revision = "0010_workspace_audit_events"
down_revision = "0009_answer_feedback"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "workspace_audit_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=False),
        sa.Column("subject_id", sa.Uuid(), nullable=False),
        sa.Column("event", sa.String(24), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "event IN ('approval_requested', 'approval_approved', 'approval_rejected')",
            name="ck_workspace_audit_event",
        ),
    )
    op.create_index(
        "ix_workspace_audit_recent", "workspace_audit_events", ["tenant_id", "occurred_at", "id"],
    )
    op.execute("""
        INSERT INTO workspace_audit_events (id, tenant_id, actor_id, subject_id, event, occurred_at)
        SELECT gen_random_uuid(), tenant_id, requested_by, id, 'approval_requested', created_at
        FROM document_approvals
        UNION ALL
        SELECT gen_random_uuid(), tenant_id, decided_by, id, 'approval_' || status, decided_at
        FROM document_approvals WHERE status IN ('approved', 'rejected')
    """)


def downgrade() -> None:
    op.drop_table("workspace_audit_events")
