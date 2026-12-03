from sqlalchemy import Column, DateTime, Integer, MetaData, String, Table, Text, Uuid

metadata = MetaData()
extractions = Table(
    "document_extractions", metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("document_id", Uuid, primary_key=True),
    Column("status", String, nullable=False),
    Column("attempt_count", Integer, nullable=False),
    Column("available_at", DateTime(timezone=True)),
    Column("lease_token", Uuid),
    Column("lease_expires_at", DateTime(timezone=True)),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("finished_at", DateTime(timezone=True)),
    Column("error_code", String),
    Column("page_count", Integer),
    Column("text_page_count", Integer),
)
document_pages = Table(
    "document_pages", metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("document_id", Uuid, primary_key=True),
    Column("page_number", Integer, primary_key=True),
    Column("text", Text, nullable=False),
)
