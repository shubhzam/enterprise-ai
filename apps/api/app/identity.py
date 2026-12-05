import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from secrets import compare_digest
from time import monotonic
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.identity_store import LOGIN_TTL, SESSION_TTL, IdentityStore, Session, secret_hash
from app.document_store import DATABASE_TIMEOUT_SECONDS
from app.oidc import InvalidIdentity, OidcClient, ProviderUnavailable

logger = logging.getLogger(__name__)


class IdentityError(Exception):
    def __init__(self, status: int, code: str):
        self.status = status
        self.code = code
        super().__init__(code)


class Workspace(BaseModel):
    id: UUID
    name: str
    role: Literal["admin", "member"]


class SessionView(BaseModel):
    actor_id: UUID
    expires_at: datetime
    active_workspace: Workspace | None
    workspaces: list[Workspace]
    context_version: UUID
    csrf_token: str


class WorkspaceSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    workspace_id: UUID


class Identity:
    def __init__(self, store: IdentityStore, provider: OidcClient):
        self.store = store
        self.provider = provider
        self.settings = provider.settings

    def origin(self, request: Request) -> None:
        if request.headers.getlist("origin") != [self.settings.web_origin]:
            raise IdentityError(403, "csrf_invalid")

    def csrf(self, request: Request, session: Session) -> None:
        self.origin(request)
        tokens = request.headers.getlist("x-csrf-token")
        if len(tokens) != 1 or not compare_digest(tokens[0].encode(), session.csrf_token.encode()):
            raise IdentityError(403, "csrf_invalid")

    @staticmethod
    def context(request: Request, session: Session) -> None:
        if request.headers.getlist("x-workspace-context") != [str(session.context_version)]:
            raise IdentityError(409, "workspace_context_changed")

    def session_hash(self, request: Request) -> bytes | None:
        return secret_hash(request.cookies.get(self.settings.session_cookie))

    async def session(
        self, connection: AsyncConnection, handle: bytes | None, *, for_update: bool = False,
    ) -> Session:
        session = await self.store.session(connection, handle, for_update=for_update) if handle else None
        if session is None:
            raise IdentityError(401, "authentication_required")
        return session

    @staticmethod
    async def check_expiry(connection: AsyncConnection, session: Session) -> None:
        if session.expires_at <= await connection.scalar(select(func.clock_timestamp())):
            raise IdentityError(401, "authentication_required")

    async def view(self, connection: AsyncConnection, session: Session) -> SessionView:
        workspaces = [
            Workspace(**row) for row in await self.store.workspace_list(connection, session.actor_id)
        ]
        return SessionView(
            actor_id=session.actor_id,
            expires_at=session.expires_at,
            active_workspace=next((item for item in workspaces if item.id == session.workspace_id), None),
            workspaces=workspaces,
            context_version=session.context_version,
            csrf_token=session.csrf_token,
        )

    def set_cookie(self, response: Response, name: str, value: str, max_age: int) -> None:
        response.set_cookie(
            name, value, max_age=max_age, path="/", httponly=True,
            secure=not self.settings.loopback, samesite="lax",
        )

    def clear_cookie(self, response: Response, name: str) -> None:
        self.set_cookie(response, name, "", 0)


@dataclass(frozen=True)
class DocumentAccess:
    identity: Identity
    session: Session
    tenant_id: UUID
    is_admin: bool

    @asynccontextmanager
    async def transaction(self, engine: AsyncEngine) -> AsyncIterator[AsyncConnection]:
        async with asyncio.timeout(DATABASE_TIMEOUT_SECONDS), engine.begin() as connection:
            await connection.execute(text("SET LOCAL statement_timeout = '2s'"))
            await self.recheck(connection)
            yield connection
            await self.identity.check_expiry(connection, self.session)

    async def recheck(self, connection: AsyncConnection) -> None:
        current = await self.identity.session(connection, self.session.handle_hash)
        if current.context_version != self.session.context_version:
            raise IdentityError(409, "workspace_context_changed")
        role = await self.identity.store.role(connection, current.actor_id, current.workspace_id)
        await self.identity.check_expiry(connection, current)
        if role != "admin":
            raise IdentityError(403, "workspace_admin_required")

    async def before_response(self) -> None:
        async with self.identity.store.transaction() as connection:
            await self.recheck(connection)


async def document_access(request: Request, *, read_only: bool = False) -> DocumentAccess | None:
    identity: Identity | None = getattr(request.app.state, "identity", None)
    if identity is None:
        return None
    handle = identity.session_hash(request)
    if handle is None:
        return None
    async with identity.store.transaction() as connection:
        session = await identity.session(connection, handle)
        if not read_only:
            identity.csrf(request, session)
        elif "origin" in request.headers:
            identity.origin(request)
        identity.context(request, session)
        if session.workspace_id is None:
            raise IdentityError(403, "workspace_admin_required")
        role = await identity.store.role(connection, session.actor_id, session.workspace_id)
        await identity.check_expiry(connection, session)
    return DocumentAccess(identity, session, session.workspace_id, role == "admin")


def configured_identity(request: Request, *, signing_in: bool = False) -> Identity:
    identity: Identity | None = getattr(request.app.state, "identity", None)
    if identity is not None:
        return identity
    if signing_in:
        raise IdentityError(503, "sign_in_unavailable")
    raise IdentityError(401, "authentication_required")


class IdentityRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            started = monotonic()
            request_id = str(uuid4())
            error = None
            try:
                response = await handler(request)
            except IdentityError as exc:
                error = exc
            except RequestValidationError:
                error = IdentityError(422, "invalid_request")
            except (DBAPIError, TimeoutError):
                error = IdentityError(503, "database_unavailable")
            except ProviderUnavailable:
                error = IdentityError(503, "sign_in_unavailable")
            if error is not None:
                response = JSONResponse({"code": error.code}, status_code=error.status)
            response.headers["Cache-Control"] = "no-store"
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers["X-Request-ID"] = request_id
            outcome = error.code if error is not None else getattr(request.state, "auth_outcome", "ok")
            logger.log(
                logging.WARNING if response.status_code >= 500 or outcome == "sign_in_unavailable" else logging.INFO,
                "%s",
                json.dumps({
                    "event": "workspace_identity",
                    "operation": self.name,
                    "outcome": outcome,
                    "http_status": response.status_code,
                    "duration_ms": int((monotonic() - started) * 1000),
                    "request_id": request_id,
                }),
            )
            return response

        return handle


router = APIRouter(prefix="/api/auth", tags=["identity"], route_class=IdentityRoute)


@router.post("/login", status_code=303)
async def start_login(request: Request) -> Response:
    identity = configured_identity(request, signing_in=True)
    identity.origin(request)
    login = await identity.store.start_login(request.cookies.get(identity.settings.login_cookie))
    response = RedirectResponse(await identity.provider.authorization_url(login), status_code=303)
    identity.set_cookie(response, identity.settings.login_cookie, login.binding, int(LOGIN_TTL.total_seconds()))
    return response


@router.get("/callback", status_code=303)
async def callback(request: Request) -> Response:
    identity = configured_identity(request, signing_in=True)
    params = {name: request.query_params.getlist(name) for name in ("code", "state", "error", "iss")}
    state = params["state"][0] if len(params["state"]) == 1 else None
    login = await identity.store.consume_login(state, request.cookies.get(identity.settings.login_cookie))
    outcome = "sign_in_failed"
    handle = None
    if (
        login is not None and not params["error"] and len(params["iss"]) <= 1
        and len(params["code"]) == 1 and 0 < len(params["code"][0]) <= 2048
    ):
        try:
            subject = await identity.provider.verified_subject(
                params["code"][0], login, params["iss"][0] if params["iss"] else None,
            )
        except InvalidIdentity:
            pass
        except ProviderUnavailable:
            outcome = "sign_in_unavailable"
        else:
            handle = await identity.store.open_session(
                identity.settings.issuer, subject, request.cookies.get(identity.settings.session_cookie),
            )
            outcome = "ok" if handle is not None else "access_unavailable"
    request.state.auth_outcome = outcome
    response = RedirectResponse("/" if handle is not None else f"/?signin={outcome}", status_code=303)
    if login is not None:
        identity.clear_cookie(response, identity.settings.login_cookie)
    if handle is not None:
        identity.set_cookie(
            response, identity.settings.session_cookie, handle, int(SESSION_TTL.total_seconds()),
        )
    return response


@router.get("/session")
async def get_session(request: Request) -> SessionView:
    identity = configured_identity(request)
    handle = identity.session_hash(request)
    if handle is None:
        raise IdentityError(401, "authentication_required")
    async with identity.store.transaction() as connection:
        session = await identity.session(connection, handle)
        return await identity.view(connection, session)


@router.post("/workspace")
async def set_workspace(payload: WorkspaceSelection, request: Request) -> SessionView:
    identity = configured_identity(request)
    handle = identity.session_hash(request)
    if handle is None:
        raise IdentityError(401, "authentication_required")
    async with identity.store.transaction() as connection:
        session = await identity.session(connection, handle, for_update=True)
        identity.csrf(request, session)
        identity.context(request, session)
        role = await identity.store.role(connection, session.actor_id, payload.workspace_id)
        await identity.check_expiry(connection, session)
        if role is None:
            raise IdentityError(404, "workspace_not_found")
        selected = await identity.store.select_workspace(connection, session, payload.workspace_id)
        return await identity.view(connection, selected)


@router.post("/logout", status_code=204)
async def logout(request: Request) -> Response:
    identity = configured_identity(request)
    identity.origin(request)
    handle = identity.session_hash(request)
    binding = request.cookies.get(identity.settings.login_cookie)
    if handle is not None or binding is not None:
        async with identity.store.transaction() as connection:
            if handle is not None:
                session = await identity.store.session(connection, handle, for_update=True)
                if session is not None:
                    identity.csrf(request, session)
                    await identity.store.revoke(connection, handle)
            await identity.store.clear_login(connection, binding)
    response = Response(status_code=204)
    identity.clear_cookie(response, identity.settings.session_cookie)
    identity.clear_cookie(response, identity.settings.login_cookie)
    return response
