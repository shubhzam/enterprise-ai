"""Create workspace memberships and server-side browser sessions."""

import sqlalchemy as sa
from alembic import op

revision = "0002_workspace_identity"
down_revision = "0001_documents"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "actors",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("issuer", sa.Text(), nullable=False),
        sa.Column("subject", sa.String(255), nullable=False),
        sa.UniqueConstraint("issuer", "subject", name="uq_actors_identity"),
    )
    op.create_table(
        "workspaces",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("name", sa.String(255), nullable=False),
    )
    op.create_table(
        "workspace_memberships",
        sa.Column("actor_id", sa.Uuid(), sa.ForeignKey("actors.id"), primary_key=True),
        sa.Column("workspace_id", sa.Uuid(), sa.ForeignKey("workspaces.id"), primary_key=True),
        sa.Column("role", sa.String(6), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("role IN ('admin', 'member')", name="ck_workspace_membership_role"),
    )
    op.create_table(
        "browser_sessions",
        sa.Column("handle_hash", sa.LargeBinary(), primary_key=True),
        sa.Column("actor_id", sa.Uuid(), sa.ForeignKey("actors.id"), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), sa.ForeignKey("workspaces.id")),
        sa.Column("context_version", sa.Uuid(), nullable=False),
        sa.Column("csrf_token", sa.String(43), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("expires_at > created_at", name="ck_browser_session_expiry"),
    )
    op.create_index("ix_browser_sessions_expiry", "browser_sessions", ["expires_at"])
    op.create_index("ix_browser_sessions_actor", "browser_sessions", ["actor_id"])
    op.create_table(
        "oidc_login_transactions",
        sa.Column("state_hash", sa.LargeBinary(), primary_key=True),
        sa.Column("binding_hash", sa.LargeBinary(), nullable=False, unique=True),
        sa.Column("verifier", sa.String(43), nullable=False),
        sa.Column("nonce", sa.String(43), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_oidc_login_transactions_expiry", "oidc_login_transactions", ["expires_at"])


def downgrade() -> None:
    op.drop_table("oidc_login_transactions")
    op.drop_table("browser_sessions")
    op.drop_table("workspace_memberships")
    op.drop_table("workspaces")
    op.drop_table("actors")
