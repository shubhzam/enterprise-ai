"""Keep a private history of answered document questions."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0006_document_answer_history"
down_revision = "0005_document_answers"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "document_answer_history",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("actor_id", sa.Uuid(), sa.ForeignKey("actors.id", ondelete="CASCADE"), nullable=False),
        sa.Column("question", sa.String(400), nullable=False),
        sa.Column("status", sa.String(21), nullable=False),
        sa.Column("passages", JSONB, nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "(status = 'answered' AND jsonb_array_length(passages) BETWEEN 1 AND 2) OR "
            "(status = 'insufficient_evidence' AND jsonb_array_length(passages) = 0)",
            name="ck_document_answer_history_passages",
        ),
    )
    op.create_index(
        "ix_document_answer_history_scope",
        "document_answer_history", ["tenant_id", "actor_id", "updated_at", "id"],
    )
    op.execute("""
        INSERT INTO document_answer_history (id, tenant_id, actor_id, question, status, passages, updated_at)
        SELECT gen_random_uuid(), tenant_id, actor_id, question, status, passages, updated_at FROM document_answers
    """)


def downgrade() -> None:
    op.drop_table("document_answer_history")
