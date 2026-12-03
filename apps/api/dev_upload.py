"""Run sign-in and document upload with loopback-only simulators."""

import asyncio
import base64
import hashlib
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from secrets import token_urlsafe
from threading import Lock, Thread
from uuid import UUID

import uvicorn

from app.document_storage import SignedUpload, Verification, upload_headers
from app.document_store import Document
from app.main import create_app
from dev_identity import IDP_PORT, SETTINGS, WEB_ORIGIN, mock_identity_handler, seed

HOST = "127.0.0.1"
API_PORT = 8000
STORAGE_PORT = 8001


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
    asyncio.run(seed())
    storage = LocalStorage()
    application = create_app(document_storage=storage, identity_settings=SETTINGS)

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

    with (
        ThreadingHTTPServer((HOST, STORAGE_PORT), StorageHandler) as storage_server,
        ThreadingHTTPServer((HOST, IDP_PORT), mock_identity_handler()) as identity_server,
    ):
        servers = (storage_server, identity_server)
        threads = [Thread(target=server.serve_forever, daemon=True) for server in servers]
        for thread in threads:
            thread.start()
        try:
            uvicorn.run(application, host=HOST, port=API_PORT, proxy_headers=False)
        finally:
            for server in servers:
                server.shutdown()
            for thread in threads:
                thread.join()


if __name__ == "__main__":
    run()
