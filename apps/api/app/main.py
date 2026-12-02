import json
import logging
from contextlib import asynccontextmanager
from functools import partial
from time import monotonic
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, FastAPI, Request, Response
from pydantic import BaseModel
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.database import check_database
from app.document_storage import DocumentStorage, S3DocumentStorage
from app.documents import router as document_router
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
async def lifespan(application: FastAPI, *, document_storage: DocumentStorage | None = None):
    settings = DatabaseSettings.from_environment()
    engine = create_async_engine(settings.url(), poolclass=NullPool)
    application.state.database = engine
    application.state.document_storage = (
        S3DocumentStorage.from_environment() if document_storage is None else document_storage
    )
    try:
        yield
    finally:
        await engine.dispose()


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


def create_app(*, document_storage: DocumentStorage | None = None) -> FastAPI:
    application = FastAPI(
        title="Enterprise AI API", lifespan=partial(lifespan, document_storage=document_storage)
    )
    application.include_router(probes)
    application.include_router(document_router)
    return application


app = create_app()
