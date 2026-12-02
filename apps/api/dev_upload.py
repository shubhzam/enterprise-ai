"""Run the upload workflow with a synthetic admin and loopback-only storage."""

import base64
import hashlib
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from secrets import token_urlsafe
from threading import Lock, Thread
from uuid import UUID

import uvicorn
from fastapi import Request

from app.document_storage import SignedUpload, Verification, upload_headers
from app.document_store import Document
from app.documents import Principal, get_principal
from app.main import create_app

HOST = "127.0.0.1"
API_PORT = 8000
STORAGE_PORT = 8001
WEB_ORIGIN = "http://127.0.0.1:5173"
ADMIN = Principal(
    actor_id=UUID("d716829f-6681-4b69-b847-a59848db913d"),
    tenant_id=UUID("b6a22500-fbb3-4263-9101-47f1187c616d"),
    is_workspace_admin=True,
)


class LocalStorage:
    def __init__(self):
        self.lock = Lock()
        self.active: dict[str, Document] = {}
        self.results: dict[UUID, Verification] = {}

    async def sign(self, document: Document) -> SignedUpload | None:
        now = datetime.now(UTC)
        if document.upload_deadline <= now:
            return None
        with self.lock:
            self.active = {
                token: item for token, item in self.active.items() if item.upload_deadline > now
            }
            token = token_urlsafe(24)
            self.active[token] = document
        return SignedUpload(f"http://{HOST}:{STORAGE_PORT}/{token}", document.upload_deadline)

    async def verify(self, document: Document) -> Verification:
        with self.lock:
            return self.results.get(document.id, "missing")

    def put(self, handler: BaseHTTPRequestHandler) -> int:
        with self.lock:
            document = self.active.get(handler.path.removeprefix("/"))
        if document is None or document.upload_deadline <= datetime.now(UTC):
            return 403
        if handler.headers.get("Content-Length") != str(document.expected_size_bytes):
            return 400
        if any(handler.headers.get(name) != value for name, value in upload_headers(document).items()):
            return 400
        data = handler.rfile.read(document.expected_size_bytes)
        digest = base64.b64encode(hashlib.sha256(data).digest()).decode()
        if len(data) != document.expected_size_bytes or digest != handler.headers["x-amz-checksum-sha256"]:
            return 400
        with self.lock:
            if document.id in self.results:
                return 412
            self.results[document.id] = (
                "verified" if data.startswith(b"%PDF-") else "invalid_pdf_header"
            )
        return 200


def run() -> None:
    storage = LocalStorage()
    application = create_app(document_storage=storage)

    async def local_principal(request: Request) -> Principal | None:
        if request.client and request.client.host == HOST and request.headers.get("origin") in (
            None, WEB_ORIGIN, f"http://{HOST}:{API_PORT}"
        ):
            return ADMIN
        return None

    application.dependency_overrides[get_principal] = local_principal

    class StorageHandler(BaseHTTPRequestHandler):
        timeout = 10

        def do_OPTIONS(self):
            self.respond(204)

        def do_PUT(self):
            self.respond(storage.put(self) if self.headers.get("Origin") == WEB_ORIGIN else 403)

        def respond(self, status: int) -> None:
            self.send_response(status)
            if self.headers.get("Origin") == WEB_ORIGIN:
                self.send_header("Access-Control-Allow-Origin", WEB_ORIGIN)
                self.send_header("Access-Control-Allow-Methods", "PUT")
                self.send_header(
                    "Access-Control-Allow-Headers", "content-type, if-none-match, x-amz-checksum-sha256"
                )
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer((HOST, STORAGE_PORT), StorageHandler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            uvicorn.run(application, host=HOST, port=API_PORT, proxy_headers=False)
        finally:
            server.shutdown()
            thread.join()


if __name__ == "__main__":
    run()
