"""Store the latest document answer per workspace admin."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0005_document_answers"
down_revision = "0004_document_search"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "document_answers",
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("actor_id", sa.Uuid(), sa.ForeignKey("actors.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("question", sa.String(400), nullable=False),
        sa.Column("status", sa.String(21), nullable=False),
        sa.Column("passages", JSONB, nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "(status = 'answered' AND jsonb_array_length(passages) BETWEEN 1 AND 2) OR "
            "(status = 'insufficient_evidence' AND jsonb_array_length(passages) = 0)",
            name="ck_document_answer_passages",
        ),
    )


def downgrade() -> None:
    op.drop_table("document_answers")
