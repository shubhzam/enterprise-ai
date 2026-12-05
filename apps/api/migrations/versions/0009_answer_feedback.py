"""Attach feedback to saved answers and link the latest entry."""

import sqlalchemy as sa
from alembic import op

revision = "0009_answer_feedback"
down_revision = "0008_document_semantic_index"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("document_answer_history", sa.Column("feedback", sa.String(9)))
    op.create_check_constraint(
        "ck_document_answer_history_feedback", "document_answer_history",
        "feedback IN ('helpful', 'unhelpful')",
    )
    op.add_column("document_answers", sa.Column("history_id", sa.Uuid()))
    op.execute("""
        UPDATE document_answers AS latest SET history_id = (
            SELECT h.id FROM document_answer_history AS h
            WHERE h.tenant_id = latest.tenant_id AND h.actor_id = latest.actor_id
              AND h.updated_at = latest.updated_at AND h.question = latest.question
            ORDER BY h.id DESC LIMIT 1
        )
    """)
    op.alter_column("document_answers", "history_id", nullable=False)
    op.create_foreign_key(
        "fk_document_answers_history", "document_answers", "document_answer_history",
        ["history_id"], ["id"], deferrable=True, initially="DEFERRED",
    )


def downgrade() -> None:
    op.drop_constraint("fk_document_answers_history", "document_answers", type_="foreignkey")
    op.drop_column("document_answers", "history_id")
    op.drop_constraint("ck_document_answer_history_feedback", "document_answer_history", type_="check")
    op.drop_column("document_answer_history", "feedback")
