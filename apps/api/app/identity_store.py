import asyncio
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from secrets import token_urlsafe
from uuid import UUID, uuid4

from sqlalchemy import (
    Column, DateTime, LargeBinary, MetaData, String, Table, Text, Uuid, delete, func, insert,
    select, update,
)
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.document_store import DATABASE_TIMEOUT_SECONDS

LOGIN_TTL = timedelta(minutes=5)
SESSION_TTL = timedelta(hours=8)
SECRET_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")

metadata = MetaData()
actors = Table(
    "actors", metadata,
    Column("id", Uuid, primary_key=True),
    Column("issuer", Text, nullable=False),
    Column("subject", String(255), nullable=False),
)
workspaces = Table(
    "workspaces", metadata,
    Column("id", Uuid, primary_key=True),
    Column("name", String(255), nullable=False),
)
memberships = Table(
    "workspace_memberships", metadata,
    Column("actor_id", Uuid, primary_key=True),
    Column("workspace_id", Uuid, primary_key=True),
    Column("role", String(6), nullable=False),
    Column("revoked_at", DateTime(timezone=True)),
)
sessions = Table(
    "browser_sessions", metadata,
    Column("handle_hash", LargeBinary, primary_key=True),
    Column("actor_id", Uuid, nullable=False),
    Column("workspace_id", Uuid),
    Column("context_version", Uuid, nullable=False),
    Column("csrf_token", String(43), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Column("revoked_at", DateTime(timezone=True)),
)
login_transactions = Table(
    "oidc_login_transactions", metadata,
    Column("state_hash", LargeBinary, primary_key=True),
    Column("binding_hash", LargeBinary, nullable=False),
    Column("verifier", String(43), nullable=False),
    Column("nonce", String(43), nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False),
)


@dataclass(frozen=True)
class Login:
    state: str
    binding: str
    verifier: str
    nonce: str


@dataclass(frozen=True)
class Session:
    handle_hash: bytes
    actor_id: UUID
    workspace_id: UUID | None
    context_version: UUID
    csrf_token: str
    created_at: datetime
    expires_at: datetime
    revoked_at: datetime | None = None


def secret() -> str:
    return token_urlsafe(32)


def secret_hash(value: str | None) -> bytes | None:
    return sha256(value.encode("ascii")).digest() if value and SECRET_PATTERN.fullmatch(value) else None


class IdentityStore:
    def __init__(self, engine: AsyncEngine):
        self.engine = engine

    @asynccontextmanager
    async def transaction(self):
        async with asyncio.timeout(DATABASE_TIMEOUT_SECONDS), self.engine.begin() as connection:
            yield connection

    async def start_login(self, previous_binding: str | None) -> Login:
        login = Login(secret(), secret(), secret(), secret())
        async with self.transaction() as connection:
            await self.clear_login(connection, previous_binding)
            await self.remove_expired(connection, login_transactions, login_transactions.c.state_hash)
            await connection.execute(
                insert(login_transactions).values(
                    state_hash=secret_hash(login.state),
                    binding_hash=secret_hash(login.binding),
                    verifier=login.verifier,
                    nonce=login.nonce,
                    expires_at=func.clock_timestamp() + LOGIN_TTL,
                )
            )
        return login

    async def consume_login(self, state: str | None, binding: str | None) -> Login | None:
        state_hash, binding_hash = secret_hash(state), secret_hash(binding)
        if state_hash is None or binding_hash is None:
            return None
        statement = delete(login_transactions).where(
            login_transactions.c.state_hash == state_hash,
            login_transactions.c.binding_hash == binding_hash,
            login_transactions.c.expires_at > func.clock_timestamp(),
        ).returning(login_transactions.c.verifier, login_transactions.c.nonce)
        async with self.transaction() as connection:
            row = (await connection.execute(statement)).one_or_none()
        return Login(state, binding, row.verifier, row.nonce) if row is not None else None

    @staticmethod
    async def clear_login(connection: AsyncConnection, binding: str | None) -> None:
        digest = secret_hash(binding)
        if digest is not None:
            await connection.execute(
                delete(login_transactions).where(login_transactions.c.binding_hash == digest)
            )

    @staticmethod
    async def remove_expired(connection: AsyncConnection, table, key) -> None:
        expired = (
            select(key)
            .where(table.c.expires_at <= func.clock_timestamp())
            .order_by(table.c.expires_at)
            .limit(50)
            .with_for_update(skip_locked=True)
        )
        await connection.execute(delete(table).where(key.in_(expired)))

    async def open_session(self, issuer: str, subject: str, previous: str | None) -> str | None:
        async with self.transaction() as connection:
            actor_id = await connection.scalar(
                select(actors.c.id).where(actors.c.issuer == issuer, actors.c.subject == subject)
            )
            if actor_id is None:
                return None
            previous_hash = secret_hash(previous)
            if previous_hash is not None:
                await self.revoke(connection, previous_hash)
            choices = await self.workspace_list(connection, actor_id)
            handle = secret()
            now = await connection.scalar(select(func.clock_timestamp()))
            await connection.execute(
                insert(sessions).values(
                    handle_hash=secret_hash(handle),
                    actor_id=actor_id,
                    workspace_id=choices[0]["id"] if len(choices) == 1 else None,
                    context_version=uuid4(),
                    csrf_token=secret(),
                    created_at=now,
                    expires_at=now + SESSION_TTL,
                )
            )
            await self.remove_expired(connection, sessions, sessions.c.handle_hash)
        return handle

    @staticmethod
    async def session(
        connection: AsyncConnection, handle_hash: bytes, *, for_update: bool = False,
    ) -> Session | None:
        query = select(sessions).where(sessions.c.handle_hash == handle_hash)
        row = (await connection.execute(query.with_for_update(read=not for_update))).mappings().one_or_none()
        if row is None or row["revoked_at"] is not None:
            return None
        now = await connection.scalar(select(func.clock_timestamp()))
        return Session(**row) if row["expires_at"] > now else None

    @staticmethod
    async def workspace_list(connection: AsyncConnection, actor_id: UUID):
        query = (
            select(workspaces.c.id, workspaces.c.name, memberships.c.role)
            .join(memberships, memberships.c.workspace_id == workspaces.c.id)
            .where(memberships.c.actor_id == actor_id, memberships.c.revoked_at.is_(None))
            .order_by(workspaces.c.name, workspaces.c.id)
        )
        return (await connection.execute(query)).mappings().all()

    @staticmethod
    async def role(connection: AsyncConnection, actor_id: UUID, workspace_id: UUID | None):
        if workspace_id is None:
            return None
        query = (
            select(memberships.c.role)
            .where(
                memberships.c.actor_id == actor_id,
                memberships.c.workspace_id == workspace_id,
                memberships.c.revoked_at.is_(None),
            )
            .with_for_update(read=True)
        )
        return await connection.scalar(query)

    @staticmethod
    async def select_workspace(connection: AsyncConnection, session: Session, workspace_id: UUID) -> Session:
        if session.workspace_id == workspace_id:
            return session
        query = (
            update(sessions)
            .where(sessions.c.handle_hash == session.handle_hash)
            .values(workspace_id=workspace_id, context_version=uuid4())
            .returning(sessions)
        )
        return Session(**(await connection.execute(query)).mappings().one())

    @staticmethod
    async def revoke(connection: AsyncConnection, handle_hash: bytes) -> None:
        await connection.execute(
            update(sessions)
            .where(sessions.c.handle_hash == handle_hash, sessions.c.revoked_at.is_(None))
            .values(revoked_at=func.clock_timestamp())
        )
