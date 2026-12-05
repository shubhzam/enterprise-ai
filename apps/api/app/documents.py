import asyncio
import base64
import json
import logging
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Annotated, Literal
from unicodedata import category
from uuid import UUID, uuid4

import anyio
from fastapi import APIRouter, Depends, Header, Path as PathParameter, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.routing import APIRoute
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.exc import DBAPIError

from app.document_answers import (
    ANSWER_TIMEOUT_SECONDS, MODEL_ANSWER_TIMEOUT_SECONDS, AnswerEvidenceChanged, AnswerHistory, AnswerRequest,
    AnswerView, FeedbackRequest, InvalidSelection,
    ask_answer, historical_answer, latest_answer, list_answer_history, save_answer_feedback,
)
from app.document_approvals import (
    Approval, ApprovalConflict, ApprovalDecision, ApprovalRequest, ApprovalStatus,
    decide_approval, list_approvals, submit_approval,
)
from app.document_search import SearchPage, SearchRequest, search_pages
from app.document_semantic import semantic_search
from app.document_source import resolve_source
from app.document_storage import (
    DocumentSourceStorage, DocumentStorage, SourceMismatch, SourceMissing, StorageUnavailable, upload_headers,
)
from app.document_store import (
    MAX_UPLOAD_BYTES,
    MIN_UPLOAD_BYTES,
    PDF_CONTENT_TYPE,
    Document,
    DocumentStore,
)
from app.extraction_limits import MAX_PAGES
from app.extraction_store import STATUS_PAGE_SIZE, ExtractionStore
from app.identity import DocumentAccess, IdentityError, document_access
from app.semantic_providers import SemanticUnavailable
from app.workspace_audit import AuditEvent, list_audit_events

logger = logging.getLogger(__name__)
UPLOAD_WINDOW = timedelta(minutes=5)
DOCUMENT_EVENTS = {
    "answer_documents": "document_answers",
    "read_latest_answer": "document_answers",
    "read_answer_history": "document_answers",
    "read_historical_answer": "document_answers",
    "record_answer_feedback": "document_answers",
    "create_approval": "document_approvals",
    "read_approvals": "document_approvals",
    "resolve_approval": "document_approvals",
    "read_approval_audit": "document_approvals",
    "search_documents": "document_search",
    "search_semantic_documents": "document_search",
    "open_document_source": "document_source",
    "list_extractions": "document_extraction",
    "retry_extraction": "document_extraction",
}


@dataclass(frozen=True)
class Principal:
    actor_id: UUID
    tenant_id: UUID
    is_workspace_admin: bool
    access: DocumentAccess | None = None


async def get_principal(request: Request) -> Principal | None:
    access = await document_access(request, read_only=request.method == "GET")
    if access is None:
        return None
    return Principal(access.session.actor_id, access.tenant_id, access.is_admin, access)


class UploadError(Exception):
    def __init__(self, status: int, code: str, document_id: UUID | None = None):
        self.status = status
        self.code = code
        self.document_id = document_id
        super().__init__(code)


async def require_admin(principal: Annotated[Principal | None, Depends(get_principal)]) -> Principal:
    if principal is None:
        raise UploadError(401, "authentication_required")
    if not principal.is_workspace_admin:
        raise UploadError(403, "workspace_admin_required")
    return principal


class UploadRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            request_id = str(uuid4())
            start = monotonic()
            error = None
            failure = {}
            try:
                response = await handler(request)
                outcome = "ok"
            except UploadError as exc:
                error = exc
            except IdentityError as exc:
                error = UploadError(exc.status, exc.code)
            except RequestValidationError:
                error = UploadError(422, "invalid_request")
            except (DBAPIError, TimeoutError) as exc:
                error = UploadError(503, "database_unavailable")
                failure = {
                    "dependency": "postgresql",
                    "reason": "timeout" if isinstance(exc, TimeoutError) else "database_error",
                }
            except StorageUnavailable as exc:
                error = UploadError(503, "storage_unavailable")
                failure = {"dependency": "s3", "reason": exc.reason}

            document_id = getattr(request.state, "document_id", None)
            if error is not None:
                outcome = error.code
                body = {"code": outcome}
                if error.document_id is not None:
                    body["document_id"] = str(error.document_id)
                response = JSONResponse(body, status_code=error.status)

            response.headers["Cache-Control"] = "no-store"
            response.headers["X-Request-ID"] = request_id
            logger.log(
                logging.WARNING if failure else logging.INFO,
                "%s",
                json.dumps(
                    {
                        "event": DOCUMENT_EVENTS.get(self.name, "document_upload"),
                        "operation": self.name,
                        "request_id": request_id,
                        "outcome": outcome,
                        "http_status": response.status_code,
                        "duration_ms": int((monotonic() - start) * 1000),
                        **({"document_id": str(document_id)} if document_id is not None else {}),
                        **failure,
                    }
                ),
            )
            return response

        return handle


class InitiateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    filename: str
    size_bytes: Annotated[int, Field(strict=True, ge=MIN_UPLOAD_BYTES, le=MAX_UPLOAD_BYTES)]
    sha256: Annotated[str, Field(min_length=44, max_length=44)]

    @field_validator("filename")
    @classmethod
    def validate_filename(cls, filename: str) -> str:
        if (
            not filename.lower().endswith(".pdf")
            or not filename[:-4].strip()
            or any(char in "/\\" or category(char) in {"Cc", "Cs"} for char in filename)
            or len(filename.encode("utf-8")) > 255
        ):
            raise ValueError("Expected a PDF basename of at most 255 UTF-8 bytes")
        return filename

    @field_validator("sha256")
    @classmethod
    def validate_sha256(cls, sha256: str) -> str:
        try:
            digest = base64.b64decode(sha256, validate=True)
        except ValueError:
            raise ValueError("Expected a Base64 SHA-256 digest") from None
        if len(digest) != 32 or base64.b64encode(digest).decode("ascii") != sha256:
            raise ValueError("Expected a canonical Base64 SHA-256 digest")
        return sha256


class UploadInstructions(BaseModel):
    url: str
    method: Literal["PUT"] = "PUT"
    expires_at: datetime
    headers: dict[str, str]


class PendingUpload(BaseModel):
    document_id: UUID
    status: Literal["pending"] = "pending"
    upload_deadline: datetime
    upload: UploadInstructions


class VerifiedUpload(BaseModel):
    document_id: UUID
    status: Literal["verified"] = "verified"
    verified_at: datetime


class ErrorResponse(BaseModel):
    code: str
    document_id: UUID | None = None


class ExtractionStatus(BaseModel):
    document_id: UUID
    filename: str
    verified_at: datetime
    extraction_status: Literal["queued", "running", "complete", "failed"]
    page_count: int | None
    text_page_count: int | None
    error_code: str | None
    finished_at: datetime | None


class ExtractionStatusPage(BaseModel):
    items: list[ExtractionStatus]
    next_cursor: str | None


class RetryExtractionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    finished_at: AwareDatetime


class QueuedExtraction(BaseModel):
    document_id: UUID
    extraction_status: Literal["queued"] = "queued"


def decode_status_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        value = base64.b64decode(cursor, altchars=b"-_", validate=True).decode("ascii")
        timestamp, document_id = value.split("/")
        verified_at = datetime.fromisoformat(timestamp)
        if verified_at.utcoffset() != timedelta(0):
            raise ValueError
        return verified_at, UUID(document_id)
    except ValueError:
        raise UploadError(422, "invalid_request") from None


def upload_storage(request: Request) -> DocumentStorage:
    storage = request.app.state.document_storage
    if storage is None:
        raise StorageUnavailable("storage_unconfigured")
    return storage


def recorded_result(document: Document) -> VerifiedUpload | None:
    if document.status == "rejected":
        raise UploadError(409, "upload_rejected", document.id)
    if document.verified_at is not None:
        return VerifiedUpload(document_id=document.id, verified_at=document.verified_at)
    return None


router = APIRouter(prefix="/api/documents", tags=["documents"], route_class=UploadRoute)
error_responses = {
    401: {"model": ErrorResponse},
    403: {"model": ErrorResponse},
    409: {"model": ErrorResponse},
    410: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
    503: {"model": ErrorResponse},
}
Admin = Annotated[Principal, Depends(require_admin)]


def document_store(request: Request, admin: Principal) -> DocumentStore:
    return DocumentStore(request.app.state.database, admin.access.recheck if admin.access else None)


@router.post("/search", responses=error_responses, max_body_size=4096)
async def search_documents(admin: Admin, payload: SearchRequest, request: Request) -> SearchPage:
    return await search_pages(
        request.app.state.database, admin.tenant_id, payload, admin.access.recheck if admin.access else None,
    )


@router.post("/search/semantic", responses=error_responses, max_body_size=4096)
async def search_semantic_documents(admin: Admin, payload: SearchRequest, request: Request) -> SearchPage:
    if admin.access is None:
        raise UploadError(401, "authentication_required")
    providers = request.app.state.semantic
    if providers is None:
        raise UploadError(503, "semantic_search_unavailable")
    if payload.page != 1:
        raise UploadError(422, "invalid_request")
    try:
        async with asyncio.timeout(8):
            hits = await semantic_search(request.app.state.database, admin.access, providers, payload.query)
    except (SemanticUnavailable, TimeoutError):
        raise UploadError(503, "semantic_search_unavailable") from None
    return SearchPage(items=[match.hit for match in hits], next_page=None, limit_reached=False)


@router.post("/answers", responses=error_responses, max_body_size=4096)
async def answer_documents(admin: Admin, payload: AnswerRequest, request: Request) -> AnswerView:
    if admin.access is None:
        raise UploadError(401, "authentication_required")
    semantic, gemini = request.app.state.semantic, request.app.state.gemini
    try:
        async with asyncio.timeout(MODEL_ANSWER_TIMEOUT_SECONDS if gemini is not None else ANSWER_TIMEOUT_SECONDS):
            return await ask_answer(
                request.app.state.database, admin.access, payload.question, semantic=semantic, gemini=gemini,
            )
    except AnswerEvidenceChanged:
        raise UploadError(409, "answer_evidence_changed") from None
    except (InvalidSelection, TimeoutError):
        raise UploadError(503, "document_answers_unavailable") from None


@router.get("/answers/latest", responses=error_responses)
async def read_latest_answer(admin: Admin, request: Request) -> AnswerView:
    if admin.access is None:
        raise UploadError(401, "authentication_required")
    return await latest_answer(request.app.state.database, admin.access)


@router.get("/answers/history", responses=error_responses)
async def read_answer_history(admin: Admin, request: Request, before: UUID | None = None) -> AnswerHistory:
    if admin.access is None:
        raise UploadError(401, "authentication_required")
    return await list_answer_history(request.app.state.database, admin.access, before)


@router.get("/answers/history/{answer_id}", responses=error_responses)
async def read_historical_answer(admin: Admin, request: Request, answer_id: UUID) -> AnswerView:
    if admin.access is None:
        raise UploadError(401, "authentication_required")
    answer = await historical_answer(request.app.state.database, admin.access, answer_id)
    if answer.result is None:
        raise UploadError(404, "answer_not_found")
    return answer


@router.post("/answers/history/{answer_id}/feedback", responses=error_responses, max_body_size=4096)
async def record_answer_feedback(
    admin: Admin, request: Request, answer_id: UUID, payload: FeedbackRequest,
) -> FeedbackRequest:
    if admin.access is None:
        raise UploadError(401, "authentication_required")
    saved = await save_answer_feedback(request.app.state.database, admin.access, answer_id, payload.feedback)
    if saved is None:
        raise UploadError(404, "answer_not_found")
    return saved


@router.post("/approvals", status_code=201, responses=error_responses, max_body_size=4096)
async def create_approval(admin: Admin, request: Request, payload: ApprovalRequest) -> Approval:
    if admin.access is None:
        raise UploadError(401, "authentication_required")
    try:
        approval = await submit_approval(request.app.state.database, admin.access, payload)
    except ApprovalConflict:
        raise UploadError(409, "approval_changed") from None
    if approval is None:
        raise UploadError(404, "document_not_found")
    return approval


@router.get("/approvals", responses=error_responses)
async def read_approvals(admin: Admin, request: Request, status: ApprovalStatus = "pending") -> list[Approval]:
    if admin.access is None:
        raise UploadError(401, "authentication_required")
    return await list_approvals(request.app.state.database, admin.access, status)


@router.get("/approvals/audit", responses=error_responses)
async def read_approval_audit(admin: Admin, request: Request) -> list[AuditEvent]:
    if admin.access is None:
        raise UploadError(401, "authentication_required")
    return await list_audit_events(request.app.state.database, admin.access)


@router.post("/approvals/{request_id}/decision", responses=error_responses, max_body_size=4096)
async def resolve_approval(
    admin: Admin, request: Request, request_id: UUID, payload: ApprovalDecision,
) -> Approval:
    if admin.access is None:
        raise UploadError(401, "authentication_required")
    try:
        approval = await decide_approval(request.app.state.database, admin.access, request_id, payload.decision)
    except ApprovalConflict:
        raise UploadError(409, "approval_changed") from None
    if approval is None:
        raise UploadError(404, "approval_not_found")
    return approval


async def source_resources():
    async with AsyncExitStack() as resources:
        yield resources


def citation_timestamp(request: Request) -> datetime:
    values = request.headers.getlist("x-extraction-finished-at")
    if len(values) == 1 and len(values[0]) <= 32:
        try:
            timestamp = datetime.fromisoformat(values[0])
        except ValueError:
            pass
        else:
            if timestamp.utcoffset() is not None:
                return timestamp
    raise UploadError(422, "invalid_request")


@router.get(
    "/{document_id}/source/{page_number}", response_class=StreamingResponse,
    responses={200: {"content": {PDF_CONTENT_TYPE: {}}}, 404: {"model": ErrorResponse}, **error_responses},
)
async def open_document_source(
    admin: Admin, document_id: UUID, page_number: Annotated[str, PathParameter(pattern=r"^[0-9]{1,3}$")],
    request: Request, resources: Annotated[AsyncExitStack, Depends(source_resources)],
) -> StreamingResponse:
    access = admin.access
    if access is None:
        raise UploadError(401, "authentication_required")
    page = int(page_number)
    if not 1 <= page <= MAX_PAGES:
        raise UploadError(422, "invalid_request")
    finished_at = citation_timestamp(request)
    lookup = partial(resolve_source, request.app.state.database, access, document_id, page, finished_at)
    source = await lookup()
    if isinstance(source, str):
        raise UploadError(409 if source == "search_result_stale" else 404, source)

    storage = request.app.state.document_storage
    failure = None
    try:
        if not isinstance(storage, DocumentSourceStorage):
            raise StorageUnavailable("source_storage_unconfigured")
        if source.key != f"tenants/{access.tenant_id}/documents/{document_id}.pdf":
            raise SourceMismatch
        await resources.enter_async_context(request.app.state.document_source_limit)
        directory = resources.enter_context(TemporaryDirectory(prefix="document-source-"))
        path = Path(directory) / "source.pdf"
        await anyio.to_thread.run_sync(storage.download_verified, source, path)
        stream = resources.enter_context(path.open("rb"))
    except SourceMissing:
        failure = UploadError(404, "source_not_found")
    except SourceMismatch:
        failure = StorageUnavailable("source_mismatch")
    except StorageUnavailable as error:
        failure = error
    except OSError:
        failure = StorageUnavailable("source_io_failed")

    current = await lookup()
    if isinstance(current, str):
        raise UploadError(409 if current == "search_result_stale" else 404, current)
    if current != source:
        raise UploadError(409, "search_result_stale")
    if failure is not None:
        raise failure
    return StreamingResponse(
        iter(partial(stream.read, 64 * 1024), b""), media_type=PDF_CONTENT_TYPE,
        headers={
            "Content-Length": str(source.size_bytes),
            "Content-Disposition": "inline",
            "Accept-Ranges": "none",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/extractions", responses=error_responses)
async def list_extractions(
    admin: Admin, request: Request, cursor: Annotated[str | None, Query(max_length=120)] = None,
) -> ExtractionStatusPage:
    store = ExtractionStore(request.app.state.database)
    rows = await store.status_page(
        admin.tenant_id, decode_status_cursor(cursor) if cursor is not None else None,
        admin.access.recheck if admin.access else None,
    )
    items = [ExtractionStatus(**row) for row in rows[:STATUS_PAGE_SIZE]]
    next_cursor = None
    if len(rows) > STATUS_PAGE_SIZE:
        last = items[-1]
        position = f"{last.verified_at.astimezone(UTC).isoformat()}/{last.document_id}"
        next_cursor = base64.urlsafe_b64encode(position.encode("ascii")).decode("ascii")
    return ExtractionStatusPage(items=items, next_cursor=next_cursor)


@router.post("/{document_id}/extraction/retry", responses={404: {"model": ErrorResponse}, **error_responses})
async def retry_extraction(
    admin: Admin, document_id: UUID, payload: RetryExtractionRequest, request: Request,
) -> QueuedExtraction:
    outcome = await ExtractionStore(request.app.state.database).requeue(
        admin.tenant_id, document_id, payload.finished_at,
        admin.access.recheck if admin.access else None,
    )
    if outcome == "missing":
        raise UploadError(404, "document_not_found")
    request.state.document_id = document_id
    if outcome == "changed":
        raise UploadError(409, "extraction_changed", document_id)
    return QueuedExtraction(document_id=document_id)


@router.post("/uploads", responses={201: {"model": PendingUpload}, **error_responses})
async def initiate_upload(
    admin: Admin,
    payload: InitiateRequest,
    idempotency_key: Annotated[UUID, Header()],
    request: Request,
    response: Response,
) -> PendingUpload | VerifiedUpload:
    document_id = uuid4()
    now = datetime.now(UTC)
    candidate = Document(
        id=document_id,
        tenant_id=admin.tenant_id,
        created_by=admin.actor_id,
        idempotency_key=idempotency_key,
        object_key=f"tenants/{admin.tenant_id}/documents/{document_id}.pdf",
        filename=payload.filename,
        expected_content_type=PDF_CONTENT_TYPE,
        expected_size_bytes=payload.size_bytes,
        expected_sha256=base64.b64decode(payload.sha256),
        status="pending",
        created_at=now,
        upload_deadline=now + UPLOAD_WINDOW,
    )
    store = document_store(request, admin)
    document, created = await store.create_or_read(candidate)
    request.state.document_id = document.id
    if (
        candidate.filename != document.filename
        or candidate.expected_size_bytes != document.expected_size_bytes
        or candidate.expected_sha256 != document.expected_sha256
    ):
        raise UploadError(409, "idempotency_conflict")

    result = recorded_result(document)
    if result is not None:
        return result
    if datetime.now(UTC) >= document.upload_deadline:
        raise UploadError(410, "upload_window_expired", document.id)
    signed = await upload_storage(request).sign(document)
    if admin.access is not None:
        await admin.access.before_response()
    if signed is None:
        raise UploadError(410, "upload_window_expired", document.id)
    response.status_code = 201 if created else 200
    return PendingUpload(
        document_id=document.id,
        upload_deadline=document.upload_deadline,
        upload=UploadInstructions(
            url=signed.url, expires_at=signed.expires_at, headers=upload_headers(document)
        ),
    )


@router.post("/{document_id}/complete", responses={404: {"model": ErrorResponse}, **error_responses})
async def complete_upload(admin: Admin, document_id: UUID, request: Request) -> VerifiedUpload:
    async for chunk in request.stream():
        if chunk:
            raise UploadError(422, "invalid_request")

    store = document_store(request, admin)
    document = await store.find(admin.tenant_id, document_id)
    if document is None:
        raise UploadError(404, "document_not_found")
    request.state.document_id = document.id
    result = recorded_result(document)
    if result is not None:
        return result
    verification = await upload_storage(request).verify(document)
    if verification == "missing":
        if admin.access is not None:
            await admin.access.before_response()
        if datetime.now(UTC) >= document.upload_deadline:
            raise UploadError(410, "upload_window_expired", document.id)
        raise UploadError(409, "upload_not_found", document.id)
    document = await store.finish(document, None if verification == "verified" else verification)
    result = recorded_result(document)
    if result is None:
        raise RuntimeError("Document verification did not produce a terminal state")
    return result
