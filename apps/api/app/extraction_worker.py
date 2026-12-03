import asyncio
import json
import logging
import os
import shutil
import signal
import stat
import sys
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir
from time import monotonic, time

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.document_storage import VerifiedSource, checksum_header
from app.extraction_download import storage_environment
from app.extraction_limits import (
    DOWNLOAD_SECONDS, MAX_PAGE_BYTES, MAX_PAGES, MAX_RESULT_BYTES, MAX_TEXT_BYTES, PARSE_SECONDS, ChildExit,
)
from app.extraction_ocr import ocr_environment
from app.extraction_store import MAX_ATTEMPTS, Claim, ExtractionStore
from app.settings import DatabaseSettings

logger = logging.getLogger(__name__)

DOWNLOAD_FAILURES = {
    ChildExit.SOURCE_MISSING: ("source_missing", True),
    ChildExit.SOURCE_MISMATCH: ("source_mismatch", False),
    ChildExit.STORAGE_UNAVAILABLE: ("storage_unavailable", True),
    -signal.SIGALRM: ("storage_unavailable", True),
}
PARSER_FAILURES = {
    ChildExit.ENCRYPTED: ("encrypted_pdf", False),
    ChildExit.INVALID_PDF: ("invalid_pdf", False),
    ChildExit.LIMIT: ("extraction_limit_exceeded", False),
    -signal.SIGALRM: ("extraction_limit_exceeded", False),
    -signal.SIGXCPU: ("extraction_limit_exceeded", False),
    -signal.SIGXFSZ: ("extraction_limit_exceeded", False),
}


class AttemptFailure(Exception):
    def __init__(self, code: str, retryable: bool):
        self.code = code
        self.retryable = retryable
        super().__init__(code)


def scratch_directory() -> Path:
    directory = Path(gettempdir()) / f"enterprise-ai-extraction-{os.getuid()}"
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise RuntimeError("Extraction scratch directory must be private and owned by the worker")
    discard_before = time() - 300
    for attempt in directory.glob("attempt-*"):
        try:
            info = attempt.lstat()
            if stat.S_ISDIR(info.st_mode) and info.st_mtime < discard_before:
                shutil.rmtree(attempt)
        except FileNotFoundError:
            continue
    return directory


async def run_helper(
    module: str, source: Path, destination: Path, *, seconds: int, environment: dict[str, str],
    failures: dict[int, tuple[str, bool]],
) -> None:
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", module, str(source), str(destination), env=environment, umask=0o077,
        start_new_session=True,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    code = None
    try:
        code = await asyncio.wait_for(process.wait(), seconds)
    except TimeoutError:
        code = -signal.SIGALRM
    finally:
        # The parser can have an active renderer or OCR child when it is interrupted.
        if code != ChildExit.OK:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        await process.wait()
    if code != ChildExit.OK:
        raise AttemptFailure(*failures.get(code, ("worker_error", True)))


def read_page_text(path: Path) -> list[str]:
    with path.open("rb") as source:
        data = source.read(MAX_RESULT_BYTES + 1)
    if len(data) > MAX_RESULT_BYTES:
        raise AttemptFailure("extraction_limit_exceeded", False)
    pages = json.loads(data)
    if not isinstance(pages, list) or not 1 <= len(pages) <= MAX_PAGES:
        raise AttemptFailure("worker_error", True)
    total_bytes = 0
    for text in pages:
        if not isinstance(text, str) or "\x00" in text:
            raise AttemptFailure("worker_error", True)
        size = len(text.encode("utf-8"))
        total_bytes += size
        if size > MAX_PAGE_BYTES or total_bytes > MAX_TEXT_BYTES:
            raise AttemptFailure("extraction_limit_exceeded", False)
    return pages


async def extract_claim(
    claim: Claim, scratch: Path, storage_env: dict[str, str], ocr_env: dict[str, str],
) -> list[str]:
    document = claim.document
    if document.object_key != f"tenants/{document.tenant_id}/documents/{document.id}.pdf":
        raise AttemptFailure("source_mismatch", False)
    source = VerifiedSource(
        document.object_key, document.expected_size_bytes, document.expected_content_type, checksum_header(document),
    )
    with TemporaryDirectory(prefix="attempt-", dir=scratch) as directory:
        root = Path(directory)
        manifest = root / "source.json"
        pdf = root / "source.pdf"
        result = root / "pages.json"
        manifest.write_text(json.dumps(asdict(source)), encoding="utf-8")
        await run_helper(
            "app.extraction_download", manifest, pdf, seconds=DOWNLOAD_SECONDS,
            environment=storage_env, failures=DOWNLOAD_FAILURES,
        )
        await run_helper(
            "app.extraction_parser", pdf, result, seconds=PARSE_SECONDS,
            environment=ocr_env, failures=PARSER_FAILURES,
        )
        return read_page_text(result)


async def process_claim(
    store: ExtractionStore, claim: Claim, scratch: Path, storage_env: dict[str, str], ocr_env: dict[str, str],
) -> None:
    started = monotonic()
    failure = None
    try:
        async with asyncio.timeout(42):
            texts = await extract_claim(claim, scratch, storage_env, ocr_env)
    except AttemptFailure as error:
        failure = error
    except (OSError, ValueError, TimeoutError):
        failure = AttemptFailure("worker_error", True)

    if failure is None:
        saved = await store.complete(claim, texts)
        outcome = "complete"
    else:
        saved = await store.fail(claim, failure.code, failure.retryable)
        outcome = "queued" if failure.retryable and claim.attempt < MAX_ATTEMPTS else "failed"
    logger.info(
        "extraction document_id=%s attempt=%d outcome=%s reason=%s duration_ms=%d",
        claim.document.id, claim.attempt, outcome if saved else "lease_lost",
        failure.code if failure else "none", int((monotonic() - started) * 1000),
    )


async def run_worker() -> None:
    storage_env = storage_environment()
    ocr_env = ocr_environment()
    scratch = scratch_directory()
    engine = create_async_engine(DatabaseSettings.from_environment().url(), poolclass=NullPool, hide_parameters=True)
    store = ExtractionStore(engine)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    reconnect_delay = 1
    try:
        while not stop.is_set():
            delay = 1
            try:
                recovered = await store.reap()
                if recovered:
                    logger.info("extraction expired_leases=%d", recovered)
                claim = await store.claim()
                reconnect_delay = 1
                if claim is not None:
                    await process_claim(store, claim, scratch, storage_env, ocr_env)
                    continue
            except (DBAPIError, TimeoutError):
                logger.warning("extraction database_unavailable")
                delay = reconnect_delay
                reconnect_delay = min(reconnect_delay * 2, 15)
            try:
                await asyncio.wait_for(stop.wait(), delay)
            except TimeoutError:
                continue
    finally:
        await engine.dispose()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run_worker())
