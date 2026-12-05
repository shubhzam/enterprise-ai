"""Track successfully indexed PDF extraction generations."""

import sqlalchemy as sa
from alembic import op

revision = "0008_document_semantic_index"
down_revision = "0007_document_approvals"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "document_semantic_index",
        sa.Column("tenant_id", sa.Uuid(), primary_key=True),
        sa.Column("document_id", sa.Uuid(), primary_key=True),
        sa.Column("extraction_finished_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id", "document_id"], ["documents.tenant_id", "documents.id"], ondelete="CASCADE",
        ),
    )


def downgrade() -> None:
    op.drop_table("document_semantic_index")
