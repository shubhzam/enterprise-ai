"""Store document approval requests and their terminal decisions."""

import sqlalchemy as sa
from alembic import op

revision = "0007_document_approvals"
down_revision = "0006_document_answer_history"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "document_approvals",
        sa.Column("tenant_id", sa.Uuid(), primary_key=True),
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.Column("requested_by", sa.Uuid(), sa.ForeignKey("actors.id"), nullable=False),
        sa.Column("action", sa.String(16), nullable=False),
        sa.Column("reason", sa.String(500), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(8), nullable=False),
        sa.Column("decided_by", sa.Uuid(), sa.ForeignKey("actors.id")),
        sa.Column("decided_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(
            ["tenant_id", "document_id"], ["documents.tenant_id", "documents.id"], ondelete="CASCADE",
        ),
        sa.CheckConstraint("action IN ('delete_document', 'modify_policy')", name="ck_document_approval_action"),
        sa.CheckConstraint(
            "(status = 'pending' AND decided_by IS NULL AND decided_at IS NULL) OR "
            "(status IN ('approved', 'rejected') AND decided_by IS NOT NULL AND decided_at IS NOT NULL)",
            name="ck_document_approval_decision",
        ),
    )
    op.create_index(
        "ix_document_approval_queue", "document_approvals", ["tenant_id", "status", "created_at", "id"],
    )


def downgrade() -> None:
    op.drop_table("document_approvals")
