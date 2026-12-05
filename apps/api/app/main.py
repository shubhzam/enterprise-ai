import json
import logging
import os
from contextlib import AsyncExitStack, asynccontextmanager
from functools import partial
from time import monotonic
from typing import Literal
from uuid import uuid4

import anyio
import httpx
from fastapi import APIRouter, FastAPI, Request, Response
from pydantic import BaseModel
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.access_log import configure_access_log
from app.database import check_database
from app.document_storage import DocumentStorage, S3DocumentStorage
from app.documents import router as document_router
from app.gemini_answers import GeminiAnswers, GeminiUnavailable
from app.identity import Identity, router as identity_router
from app.identity_store import IdentityStore
from app.metrics import configure_metrics
from app.oidc import IdentitySettings, OidcClient
from app.semantic_providers import SemanticProviders, SemanticUnavailable
from app.settings import DatabaseSettings

logger = logging.getLogger(__name__)


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"


class DatabaseChecks(BaseModel):
    postgresql: Literal["available", "unavailable"]


class ReadinessResponse(BaseModel):
    status: Literal["ready", "not_ready"]
    checks: DatabaseChecks


@asynccontextmanager
async def lifespan(
    application: FastAPI, *, document_storage: DocumentStorage | None = None,
    identity_settings: IdentitySettings | None = None,
    oidc_transport: httpx.AsyncBaseTransport | None = None,
):
    settings = DatabaseSettings.from_environment()
    identity_settings = identity_settings or IdentitySettings.from_environment()
    async with AsyncExitStack() as stack:
        engine = create_async_engine(settings.url(), poolclass=NullPool, hide_parameters=True)
        stack.push_async_callback(engine.dispose)
        application.state.database = engine
        application.state.document_storage = (
            S3DocumentStorage.from_environment() if document_storage is None else document_storage
        )
        application.state.document_source_limit = anyio.CapacityLimiter(8)
        application.state.identity = None
        application.state.semantic = None
        application.state.gemini = None
        try:
            application.state.semantic = SemanticProviders.from_environment()
        except SemanticUnavailable:
            logger.warning("Semantic search configuration unavailable.")
        if application.state.semantic is not None:
            stack.push_async_callback(application.state.semantic.close)
            try:
                application.state.gemini = GeminiAnswers.from_environment()
            except GeminiUnavailable:
                logger.warning("Gemini configuration unavailable.")
            if application.state.gemini is not None:
                stack.push_async_callback(application.state.gemini.close)
        if identity_settings is not None:
            client = await stack.enter_async_context(httpx.AsyncClient(
                transport=oidc_transport, trust_env=False, follow_redirects=False, timeout=5,
            ))
            application.state.identity = Identity(IdentityStore(engine), OidcClient(identity_settings, client))
        yield


probes = APIRouter()


def set_probe_headers(response: Response) -> str:
    request_id = str(uuid4())
    response.headers["X-Request-ID"] = request_id
    response.headers["Cache-Control"] = "no-store"
    return request_id


@probes.get("/health")
async def health(response: Response) -> HealthResponse:
    set_probe_headers(response)
    return HealthResponse()


@probes.get("/ready", responses={503: {"model": ReadinessResponse}})
async def ready(request: Request, response: Response) -> ReadinessResponse:
    request_id = set_probe_headers(response)
    started_at = monotonic()
    try:
        await check_database(request.app.state.database)
    except TimeoutError:
        reason = "timeout"
    except DBAPIError:
        reason = "database_error"
    else:
        return ReadinessResponse(status="ready", checks=DatabaseChecks(postgresql="available"))

    logger.warning(
        "%s",
        json.dumps(
            {
                "event": "readiness_failed",
                "dependency": "postgresql",
                "reason": reason,
                "duration_ms": int((monotonic() - started_at) * 1000),
                "request_id": request_id,
            }
        ),
    )
    response.status_code = 503
    return ReadinessResponse(status="not_ready", checks=DatabaseChecks(postgresql="unavailable"))


def create_app(
    *, document_storage: DocumentStorage | None = None,
    identity_settings: IdentitySettings | None = None,
    oidc_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    configure_access_log()
    application = FastAPI(
        title="Enterprise AI API",
        lifespan=partial(
            lifespan, document_storage=document_storage, identity_settings=identity_settings,
            oidc_transport=oidc_transport,
        ),
    )
    application.include_router(probes)
    application.include_router(identity_router)
    application.include_router(document_router)
    if os.environ.get("ENTERPRISE_METRICS_ENABLED") == "1":
        configure_metrics(application)
    return application


app = create_app()
