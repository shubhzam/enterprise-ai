"""Create tenant-owned document upload intents."""

import sqlalchemy as sa
from alembic import op

revision = "0001_documents"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "documents",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=False),
        sa.Column("idempotency_key", sa.Uuid(), nullable=False),
        sa.Column("object_key", sa.String(), nullable=False),
        sa.Column("filename", sa.String(), nullable=False),
        sa.Column("expected_content_type", sa.String(), nullable=False),
        sa.Column("expected_size_bytes", sa.Integer(), nullable=False),
        sa.Column("expected_sha256", sa.LargeBinary(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("upload_deadline", sa.DateTime(timezone=True), nullable=False),
        sa.Column("verified_at", sa.DateTime(timezone=True)),
        sa.Column("rejection_reason", sa.String()),
        sa.UniqueConstraint("object_key", name="uq_documents_object_key"),
        sa.UniqueConstraint(
            "tenant_id", "created_by", "idempotency_key", name="uq_documents_actor_intent"
        ),
        sa.CheckConstraint("expected_content_type = 'application/pdf'", name="ck_documents_pdf"),
        sa.CheckConstraint(
            "expected_size_bytes BETWEEN 5 AND 10485760", name="ck_documents_size"
        ),
        sa.CheckConstraint("octet_length(expected_sha256) = 32", name="ck_documents_sha256"),
        sa.CheckConstraint("upload_deadline > created_at", name="ck_documents_deadline"),
        sa.CheckConstraint(
            "(status = 'pending' AND verified_at IS NULL AND rejection_reason IS NULL) OR "
            "(status = 'verified' AND verified_at IS NOT NULL AND rejection_reason IS NULL) OR "
            "(status = 'rejected' AND verified_at IS NULL AND rejection_reason IS NOT NULL "
            "AND rejection_reason IN ('object_mismatch', 'invalid_pdf_header'))",
            name="ck_documents_result",
        ),
    )


def downgrade() -> None:
    op.drop_table("documents")
