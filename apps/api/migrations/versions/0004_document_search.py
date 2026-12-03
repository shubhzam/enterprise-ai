"""Index extracted PDF page text for full-text search."""

import sqlalchemy as sa
from alembic import op

revision = "0004_document_search"
down_revision = "0003_document_ingestion"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_document_pages_search", "document_pages",
        [sa.text("to_tsvector('pg_catalog.english'::regconfig, text)")],
        postgresql_using="gin",
    )


def downgrade() -> None:
    op.drop_index("ix_document_pages_search", table_name="document_pages")
