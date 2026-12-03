"""Queue verified documents and store extracted text by page."""

import sqlalchemy as sa
from alembic import op

revision = "0003_document_ingestion"
down_revision = "0002_workspace_identity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_unique_constraint("uq_documents_tenant_id", "documents", ["tenant_id", "id"])
    op.create_index(
        "ix_documents_verified_list", "documents", ["tenant_id", "verified_at", "id"],
        postgresql_where=sa.text("status = 'verified'"),
    )
    op.create_table(
        "document_extractions",
        sa.Column("tenant_id", sa.Uuid(), primary_key=True),
        sa.Column("document_id", sa.Uuid(), primary_key=True),
        sa.Column("status", sa.String(8), nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True)),
        sa.Column("lease_token", sa.Uuid()),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("error_code", sa.String(32)),
        sa.Column("page_count", sa.Integer()),
        sa.Column("text_page_count", sa.Integer()),
        sa.ForeignKeyConstraint(
            ["tenant_id", "document_id"], ["documents.tenant_id", "documents.id"],
            name="fk_extraction_document", ondelete="CASCADE",
        ),
        sa.CheckConstraint("attempt_count BETWEEN 0 AND 3", name="ck_extraction_attempt_count"),
        sa.CheckConstraint(
            "(status = 'queued' AND available_at IS NOT NULL AND attempt_count < 3 "
            " AND lease_token IS NULL AND lease_expires_at IS NULL AND finished_at IS NULL) OR "
            "(status = 'running' AND available_at IS NULL AND attempt_count > 0 "
            " AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL AND finished_at IS NULL) OR "
            "(status IN ('complete', 'failed') AND available_at IS NULL AND attempt_count > 0 "
            " AND lease_token IS NULL AND lease_expires_at IS NULL AND finished_at IS NOT NULL)",
            name="ck_extraction_lifecycle",
        ),
        sa.CheckConstraint(
            "(status = 'complete' AND page_count IS NOT NULL AND page_count BETWEEN 1 AND 500 "
            " AND text_page_count IS NOT NULL AND text_page_count BETWEEN 0 AND page_count) OR "
            "(status <> 'complete' AND page_count IS NULL AND text_page_count IS NULL)",
            name="ck_extraction_counts",
        ),
        sa.CheckConstraint(
            "(status = 'failed' AND error_code IS NOT NULL AND error_code IN "
            " ('encrypted_pdf', 'invalid_pdf', 'extraction_limit_exceeded', 'source_missing', "
            " 'source_mismatch', 'storage_unavailable', 'worker_error', 'worker_interrupted')) OR "
            "(status <> 'failed' AND error_code IS NULL)", name="ck_extraction_error",
        ),
    )
    op.create_index(
        "ix_extractions_due", "document_extractions", ["available_at", "tenant_id", "document_id"],
        postgresql_where=sa.text("status = 'queued'"),
    )
    op.create_index(
        "ix_extractions_expired", "document_extractions", ["lease_expires_at", "tenant_id", "document_id"],
        postgresql_where=sa.text("status = 'running'"),
    )
    op.create_table(
        "document_pages",
        sa.Column("tenant_id", sa.Uuid(), primary_key=True),
        sa.Column("document_id", sa.Uuid(), primary_key=True),
        sa.Column("page_number", sa.Integer(), primary_key=True),
        sa.Column("text", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id", "document_id"],
            ["document_extractions.tenant_id", "document_extractions.document_id"],
            name="fk_page_extraction", ondelete="CASCADE",
        ),
        sa.CheckConstraint("page_number BETWEEN 1 AND 500", name="ck_document_page_number"),
        sa.CheckConstraint("octet_length(text) <= 262144", name="ck_document_page_size"),
    )
    op.execute(
        "INSERT INTO document_extractions (tenant_id, document_id, status, attempt_count, available_at) "
        "SELECT tenant_id, id, 'queued', 0, statement_timestamp() FROM documents WHERE status = 'verified'"
    )


def downgrade() -> None:
    op.drop_table("document_pages")
    op.drop_table("document_extractions")
    op.drop_index("ix_documents_verified_list", table_name="documents")
    op.drop_constraint("uq_documents_tenant_id", "documents", type_="unique")
