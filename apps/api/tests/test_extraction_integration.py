import asyncio
import base64
import hashlib
import os
import ssl
import subprocess
import sys
from dataclasses import dataclass
from datetime import timedelta
from io import BytesIO
from uuid import UUID, uuid4

import httpx
import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject, NumberObject
from sqlalchemy import delete, event, func, insert, select, update
from sqlalchemy.exc import OperationalError

from app.document_storage import S3DocumentStorage
from app.document_store import documents
from app.extraction_download import storage_environment
from app.extraction_ocr import ocr_environment
from app.extraction_schema import document_pages, extractions
from app.extraction_store import Claim, ExtractionStore
from app.extraction_worker import process_claim
from test_document_upload_integration import INITIATE, assert_error, completion
from test_workspace_identity_integration import choose, protected, run_identity, signing_keys

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_POSTGRES_INTEGRATION") != "1" or os.getenv("RUN_MINIO_INTEGRATION") != "1",
    reason="Requires an isolated migrated local PostgreSQL database and TLS MinIO bucket",
)
STATUSES = "/api/documents/extractions"
FIRST = "Acme ingestion test, page one"
SECOND = "Acme ingestion test, page two"
SCAN_TEXT = "Synthetic document scan"


@dataclass(frozen=True)
class RasterPage:
    width: int
    height: int
    pixels: bytes


def synthetic_scan(tmp_path, text=SCAN_TEXT):
    source = tmp_path / "synthetic-scan-source.pdf"
    source.write_bytes(synthetic_pdf(text))
    prefix = tmp_path / "synthetic-scan"
    subprocess.run(
        [ocr_environment()["PDFTOPPM"], "-singlefile", "-gray", "-scale-to", "1200", str(source), str(prefix)],
        check=True, timeout=10,
    )
    magic, dimensions, maximum, pixels = prefix.with_suffix(".pgm").read_bytes().split(b"\n", 3)
    width, height = map(int, dimensions.split())
    assert magic == b"P5" and maximum == b"255" and len(pixels) == width * height
    return RasterPage(width, height, pixels)


def synthetic_pdf(*pages, password=None):
    writer = PdfWriter()
    for text in pages:
        page = writer.add_blank_page(300, 300)
        operators = DecodedStreamObject()
        if not isinstance(text, str):
            raster = text or RasterPage(1, 1, b"\xff")
            image = DecodedStreamObject()
            image.set_data(raster.pixels)
            image.update({
                NameObject("/Type"): NameObject("/XObject"), NameObject("/Subtype"): NameObject("/Image"),
                NameObject("/Width"): NumberObject(raster.width), NameObject("/Height"): NumberObject(raster.height),
                NameObject("/ColorSpace"): NameObject("/DeviceGray"), NameObject("/BitsPerComponent"): NumberObject(8),
            })
            page[NameObject("/Resources")] = DictionaryObject({
                NameObject("/XObject"): DictionaryObject({NameObject("/Image"): writer._add_object(image.flate_encode())}),
            })
            operators.set_data(b"q 300 0 0 300 0 0 cm /Image Do Q")
        else:
            page[NameObject("/Resources")] = DictionaryObject({
                NameObject("/Font"): DictionaryObject({NameObject("/F1"): DictionaryObject({
                    NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                    NameObject("/BaseFont"): NameObject("/Helvetica"),
                })}),
            })
            operators.set_data(f"BT /F1 12 Tf 20 250 Td ({text}) Tj ET".encode("ascii"))
        page[NameObject("/Contents")] = writer._add_object(operators)
    if password:
        writer.encrypt(password, algorithm="AES-256")
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def use_minio(scenario):
    assert storage_environment()["DOCUMENT_EXTRACTION_STORAGE"] == "minio"
    scenario.app.state.document_storage = S3DocumentStorage.from_environment()


def context(view):
    return {"X-Workspace-Context": view["context_version"]}


async def put_pdf(browser, view, body, filename="synthetic.pdf"):
    auth = protected(view)
    response = await browser.post(INITIATE, headers={**auth, "Idempotency-Key": str(uuid4())}, json={
        "filename": filename, "size_bytes": len(body),
        "sha256": base64.b64encode(hashlib.sha256(body).digest()).decode("ascii"),
    })
    assert response.status_code == 201, response.text
    result = response.json()
    storage = result["upload"]
    tls = ssl.create_default_context(cafile=os.environ["DOCUMENT_UPLOAD_LOCAL_CA_FILE"])
    async with httpx.AsyncClient(verify=tls, trust_env=False) as client:
        put = await client.put(storage["url"], headers=storage["headers"], content=body)
        assert put.status_code == 200, put.text
        replay = await client.put(storage["url"], headers=storage["headers"], content=body)
        assert replay.status_code in (409, 412), replay.text
    return UUID(result["document_id"])


async def confirm(browser, view, document_id):
    response = await browser.post(completion(document_id), headers=protected(view))
    assert response.status_code == 200, response.text
    return response.json()


async def retry_extraction(browser, view, document_id, finished_at, *, headers=None):
    return await browser.post(
        f"/api/documents/{document_id}/extraction/retry", headers=protected(view) if headers is None else headers,
        json={"finished_at": finished_at.isoformat()},
    )


async def page_rows(engine, document_id):
    async with engine.connect() as connection:
        result = await connection.execute(
            select(document_pages.c.page_number, document_pages.c.text)
            .where(document_pages.c.document_id == document_id)
            .order_by(document_pages.c.page_number)
        )
        return result.all()


async def job_row(engine, document_id):
    async with engine.connect() as connection:
        return (await connection.execute(
            select(extractions).where(extractions.c.document_id == document_id)
        )).mappings().one()


async def cleanup_documents(engine, *tenants):
    async with engine.begin() as connection:
        await connection.execute(delete(documents).where(documents.c.tenant_id.in_(tenants)))


def test_backend_enqueues_atomically_and_scopes_status_to_live_admin(run_identity):
    async def exercise(scenario):
        use_minio(scenario)
        engine = scenario.app.state.database
        try:
            async with (
                scenario.browser() as browser, scenario.browser() as colleague, scenario.browser() as other,
                scenario.browser() as member,
            ):
                assert_error(await browser.get(STATUSES), 401, "authentication_required")
                owner = await scenario.provider.sign_in(browser, str(scenario.actor))
                owner = await choose(browser, owner, scenario.alpha)
                peer = await scenario.provider.sign_in(colleague, str(scenario.local_admin))
                foreign = await scenario.provider.sign_in(other, str(scenario.foreign_admin))
                member_view = await scenario.provider.sign_in(member, str(scenario.member))
                assert_error(await member.get(STATUSES, headers=context(member_view)), 403, "workspace_admin_required")
                assert_error(await browser.get(STATUSES), 409, "workspace_context_changed")
                assert_error(await browser.get(STATUSES, headers=context(owner), params={"cursor": "!"}), 422, "invalid_request")
                document_id = await put_pdf(browser, owner, synthetic_pdf(FIRST, SECOND))
                assert (await browser.get(STATUSES, headers=context(owner))).json()["items"] == []
                assert_error(await other.post(completion(document_id), headers=protected(foreign)), 404, "document_not_found")

                def reject_insert(connection, clause, *args):
                    if getattr(clause, "table", None) is extractions and clause.is_insert:
                        raise OperationalError(None, None, RuntimeError("synthetic enqueue failure"))

                event.listen(engine.sync_engine, "before_execute", reject_insert)
                try:
                    failed = await browser.post(completion(document_id), headers=protected(owner))
                    assert_error(failed, 503, "database_unavailable")
                finally:
                    event.remove(engine.sync_engine, "before_execute", reject_insert)
                async with engine.connect() as connection:
                    assert await connection.scalar(select(documents.c.status).where(documents.c.id == document_id)) == "pending"
                    assert await connection.scalar(select(func.count()).select_from(extractions).where(
                        extractions.c.document_id == document_id,
                    )) == 0

                first, second = await asyncio.gather(confirm(browser, owner, document_id), confirm(colleague, peer, document_id))
                assert first == second == await confirm(browser, owner, document_id)
                assert first["status"] == "verified" and "extraction_status" not in first
                assert (await job_row(engine, document_id)).attempt_count == 0
                response = await colleague.get(STATUSES, headers=context(peer))
                assert response.headers["Cache-Control"] == "no-store"
                assert response.json() == {"items": [{
                    "document_id": str(document_id), "filename": "synthetic.pdf", "verified_at": first["verified_at"],
                    "extraction_status": "queued", "page_count": None, "text_page_count": None, "error_code": None,
                    "finished_at": None,
                }], "next_cursor": None}

                async with engine.begin() as connection:
                    seed = (await connection.execute(select(documents).where(documents.c.id == document_id))).mappings().one()
                    for _ in range(25):
                        new_id = uuid4()
                        await connection.execute(insert(documents).values(
                            dict(seed) | {"id": new_id, "idempotency_key": uuid4(), "object_key": str(new_id)},
                        ))
                        await connection.execute(insert(extractions).values(
                            tenant_id=scenario.alpha, document_id=new_id, status="queued", attempt_count=0,
                            available_at=func.statement_timestamp(),
                        ))
                first_page = (await browser.get(STATUSES, headers=context(owner))).json()
                assert len(first_page["items"]) == 25 and first_page["next_cursor"]
                params = {"cursor": first_page["next_cursor"]}
                second_page = (await browser.get(STATUSES, headers=context(owner), params=params)).json()
                assert len(second_page["items"]) == 1 and second_page["next_cursor"] is None
                assert second_page["items"][0]["document_id"] not in {item["document_id"] for item in first_page["items"]}
                assert (await other.get(STATUSES, headers=context(foreign), params=params)).json()["items"] == []

                beta = await choose(browser, owner, scenario.beta)
                assert_error(await browser.get(STATUSES, headers=context(owner)), 409, "workspace_context_changed")
                assert_error(await browser.get(STATUSES, headers=context(beta)), 403, "workspace_admin_required")
                owner = await choose(browser, beta, scenario.alpha)
                await scenario.edit_membership(revoked_at=func.statement_timestamp())
                assert_error(await browser.get(STATUSES, headers=context(owner)), 403, "workspace_admin_required")
        finally:
            await cleanup_documents(engine, scenario.alpha, scenario.beta)

    run_identity(exercise)


def test_backend_manual_reprocessing_checks_access_and_terminal_version(run_identity):
    async def exercise(scenario):
        use_minio(scenario)
        engine = scenario.app.state.database
        store = ExtractionStore(engine)
        try:
            async with scenario.browser() as browser, scenario.browser() as other, scenario.browser() as member:
                view = await scenario.provider.sign_in(browser, str(scenario.local_admin))
                foreign = await scenario.provider.sign_in(other, str(scenario.foreign_admin))
                limited = await scenario.provider.sign_in(member, str(scenario.member))
                document_id = await put_pdf(browser, view, synthetic_pdf(FIRST))
                verified = await confirm(browser, view, document_id)
                claim = await store.claim()
                assert claim.document.id == document_id
                assert await store.fail(claim, "storage_unavailable", False)
                failed = await job_row(engine, document_id)
                assert failed.status == "failed"
                assert_error(await retry_extraction(other, foreign, document_id, failed.finished_at), 404, "document_not_found")
                assert_error(await retry_extraction(member, limited, document_id, failed.finished_at), 403, "workspace_admin_required")
                assert_error(await retry_extraction(browser, view, document_id, failed.finished_at, headers=context(view)), 403, "csrf_invalid")

                results = await asyncio.gather(*(retry_extraction(browser, view, document_id, failed.finished_at) for _ in range(2)))
                assert sorted(item.status_code for item in results) == [200, 409]
                queued = await job_row(engine, document_id)
                assert queued.status == "queued" and queued.attempt_count == 0 and queued.finished_at is None
                assert queued.created_at == failed.created_at
                assert await confirm(browser, view, document_id) == verified
                next_claim = await store.claim()
                assert next_claim.document.id == document_id and next_claim.token != claim.token
                assert not await store.complete(claim, ["Stale text"])
                assert await store.fail(next_claim, "storage_unavailable", False)
                assert_error(await retry_extraction(browser, view, document_id, failed.finished_at), 409, "extraction_changed")
                assert (await job_row(engine, document_id)).status == "failed"
        finally:
            await cleanup_documents(engine, scenario.alpha)

    run_identity(exercise)


def test_worker_extracts_and_classifies_real_minio_objects(run_identity, tmp_path):
    async def exercise(scenario):
        use_minio(scenario)
        engine = scenario.app.state.database
        store = ExtractionStore(engine)
        storage = storage_environment()
        ocr = ocr_environment()
        scan = synthetic_scan(tmp_path)
        fixtures = [
            (synthetic_pdf(FIRST, SECOND), [FIRST, SECOND], None),
            (synthetic_pdf(None, SECOND), ["", SECOND], None),
            (synthetic_pdf(None), [""], None),
            (synthetic_pdf(scan, SECOND), [SCAN_TEXT, SECOND], None),
            (b"%PDF-1.7\none malformed synthetic PDF", [], "invalid_pdf"),
            (synthetic_pdf(FIRST, password="synthetic-test-password"), [], "encrypted_pdf"),
            (synthetic_pdf(*([""] * 501)), [], "extraction_limit_exceeded"),
            (synthetic_pdf(*([None] * 9)), [], "extraction_limit_exceeded"),
        ]
        try:
            async with scenario.browser() as browser, scenario.browser() as other:
                view = await scenario.provider.sign_in(browser, str(scenario.local_admin))
                foreign = await scenario.provider.sign_in(other, str(scenario.foreign_admin))
                for body, expected, error in fixtures:
                    document_id = await put_pdf(browser, view, body)
                    verified = await confirm(browser, view, document_id)
                    claim, second = await asyncio.gather(store.claim(), store.claim())
                    assert second is None or claim is None
                    claim = claim or second
                    assert claim.document.id == document_id
                    assert (await job_row(engine, document_id)).status == "running"
                    assert await page_rows(engine, document_id) == []
                    await process_claim(store, claim, tmp_path, storage, ocr)
                    job = await job_row(engine, document_id)
                    assert job.status == ("failed" if error else "complete")
                    assert job.error_code == error and job.attempt_count == 1
                    rows = await page_rows(engine, document_id)
                    assert [row.page_number for row in rows] == list(range(1, len(expected) + 1))
                    for row, text in zip(rows, expected, strict=True):
                        if text == SCAN_TEXT:
                            assert row.text.casefold() == text.casefold()
                        else:
                            assert row.text == text
                    if not error:
                        assert job.page_count == len(expected) and job.text_page_count == sum(bool(text) for text in expected)
                    assert await confirm(browser, view, document_id) == verified
                    assert await store.claim() is None

                previous_empty = await put_pdf(browser, view, synthetic_pdf(scan))
                await confirm(browser, view, previous_empty)
                empty_claim = await store.claim()
                assert empty_claim.document.id == previous_empty
                assert await store.complete(empty_claim, [""])
                empty = await job_row(engine, previous_empty)
                assert len(await page_rows(engine, previous_empty)) == 1
                assert (await retry_extraction(browser, view, previous_empty, empty.finished_at)).status_code == 200
                assert await page_rows(engine, previous_empty) == []
                await process_claim(store, await store.claim(), tmp_path, storage, ocr)
                recovered = await job_row(engine, previous_empty)
                assert recovered.status == "complete" and recovered.text_page_count == 1
                recognized = [row.text for row in await page_rows(engine, previous_empty)]
                assert [text.casefold() for text in recognized] == [SCAN_TEXT.casefold()]
                assert_error(await retry_extraction(browser, view, previous_empty, recovered.finished_at), 409, "extraction_changed")
                assert [row.text for row in await page_rows(engine, previous_empty)] == recognized

                body = synthetic_pdf(FIRST)
                changed = await put_pdf(other, foreign, body)
                await confirm(other, foreign, changed)
                claim = await store.claim()
                assert claim.document.id == changed and claim.document.tenant_id == scenario.beta
                # An operator overwrite with equal length makes the full-body digest check decisive.
                client = scenario.app.state.document_storage._s3()
                await asyncio.to_thread(
                    client.put_object, Bucket=storage["DOCUMENT_UPLOAD_BUCKET"], Key=claim.document.object_key,
                    Body=body.replace(FIRST.encode(), b"Z" * len(FIRST)), ContentType="application/pdf",
                )
                await process_claim(store, claim, tmp_path, storage, ocr)
                job = await job_row(engine, changed)
                assert job.status == "failed" and job.error_code == "source_mismatch" and job.attempt_count == 1
                assert await page_rows(engine, changed) == []
                assert all(item["document_id"] != str(changed) for item in (
                    await browser.get(STATUSES, headers=context(view))
                ).json()["items"])
        finally:
            await cleanup_documents(engine, scenario.alpha, scenario.beta)

    run_identity(exercise)


def test_worker_retry_and_crash_recovery(run_identity, tmp_path):
    async def exercise(scenario):
        use_minio(scenario)
        engine = scenario.app.state.database
        store = ExtractionStore(engine)
        storage = storage_environment()
        ocr = ocr_environment()
        unreachable = storage | {"DOCUMENT_UPLOAD_LOCAL_ENDPOINT": "https://127.0.0.1:1"}

        async def make_due(document_id):
            async with engine.begin() as connection:
                await connection.execute(update(extractions).where(extractions.c.document_id == document_id).values(
                    available_at=func.statement_timestamp(),
                ))

        try:
            async with scenario.browser() as browser:
                view = await scenario.provider.sign_in(browser, str(scenario.local_admin))
                document_id = await put_pdf(browser, view, synthetic_pdf(FIRST, SECOND))
                await confirm(browser, view, document_id)
                claim = await store.claim()
                assert claim.document.id == document_id
                await process_claim(store, claim, tmp_path, unreachable, ocr)
                retry = await job_row(engine, document_id)
                assert retry.status == "queued" and retry.available_at - retry.updated_at == timedelta(seconds=5)
                assert await page_rows(engine, document_id) == []
                await make_due(document_id)

                # Kill a separate process after it commits a claim and before it can publish.
                code = '''
import asyncio
from sqlalchemy.ext.asyncio import create_async_engine
from app.extraction_store import ExtractionStore
from app.settings import DatabaseSettings

async def main():
    engine = create_async_engine(DatabaseSettings.from_environment().url())
    claim = await ExtractionStore(engine).claim()
    print(claim.token, flush=True)
    await asyncio.sleep(60)

asyncio.run(main())
'''
                child = await asyncio.create_subprocess_exec(
                    sys.executable, "-c", code, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                )
                try:
                    token = UUID((await asyncio.wait_for(child.stdout.readline(), 6)).decode().strip())
                finally:
                    if child.returncode is None:
                        child.kill()
                    await child.wait()
                stale = Claim(claim.document, token, 2)
                crashed = await job_row(engine, document_id)
                assert crashed.status == "running" and crashed.lease_token == token
                assert await page_rows(engine, document_id) == []
                async with engine.begin() as connection:
                    await connection.execute(update(extractions).where(extractions.c.document_id == document_id).values(
                        lease_expires_at=func.statement_timestamp() - timedelta(seconds=1),
                    ))
                assert not await store.complete(stale, ["stale text"])
                assert await store.reap() == 1
                queued = await job_row(engine, document_id)
                assert queued.status == "queued" and queued.available_at - queued.updated_at == timedelta(seconds=30)
                await make_due(document_id)
                fresh = await store.claim()
                assert fresh.attempt == 3 and fresh.token != token
                assert not await store.complete(stale, ["stale text"])
                await process_claim(store, fresh, tmp_path, storage, ocr)
                assert (await job_row(engine, document_id)).status == "complete"
                assert [row.text for row in await page_rows(engine, document_id)] == [FIRST, SECOND]

                failing_id = await put_pdf(browser, view, synthetic_pdf(FIRST))
                await confirm(browser, view, failing_id)
                for expected_attempt in range(1, 4):
                    claim = await store.claim()
                    assert claim.document.id == failing_id and claim.attempt == expected_attempt
                    await process_claim(store, claim, tmp_path, unreachable, ocr)
                    if expected_attempt < 3:
                        await make_due(failing_id)
                terminal = await job_row(engine, failing_id)
                assert terminal.status == "failed" and terminal.error_code == "storage_unavailable"
                assert terminal.attempt_count == 3 and await page_rows(engine, failing_id) == []
                assert await store.claim() is None
        finally:
            await cleanup_documents(engine, scenario.alpha)

    run_identity(exercise)
