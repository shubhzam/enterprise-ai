import asyncio
import os
from datetime import timedelta
from threading import Event
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import delete, func, update
from starlette.requests import ClientDisconnect

from app.extraction_download import storage_environment
from app.extraction_ocr import ocr_environment
from app.extraction_schema import document_pages, extractions
from app.extraction_store import ExtractionStore
from app.extraction_worker import process_claim
from app.identity_store import memberships, sessions
from test_document_search_integration import search
from test_document_upload_integration import assert_error
from test_extraction_integration import cleanup_documents, confirm, put_pdf, synthetic_pdf, use_minio
from test_workspace_identity_integration import ORIGIN, choose, protected, run_identity, signing_keys

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_POSTGRES_INTEGRATION") != "1" or os.getenv("RUN_MINIO_INTEGRATION") != "1",
    reason="Requires isolated PostgreSQL and TLS MinIO",
)


def source_path(hit, page_number=None):
    page = hit["page_number"] if page_number is None else page_number
    return f'/api/documents/{hit["document_id"]}/source/{page}'


def source_headers(view, hit):
    return {
        "X-Workspace-Context": view["context_version"],
        "X-Extraction-Finished-At": hit["extraction_finished_at"],
    }


async def extract(store, document_id, scratch):
    claim = await store.claim()
    assert claim.document.id == document_id
    await process_claim(store, claim, scratch, storage_environment(), ocr_environment())
    return claim.document.object_key


async def upload(browser, view, store, scratch, pages, term):
    pdf = synthetic_pdf(*pages)
    document_id = await put_pdf(browser, view, pdf, f"{term}.pdf")
    await confirm(browser, view, document_id)
    key = await extract(store, document_id, scratch)
    hit, = (await search(browser, view, term))["items"]
    return pdf, document_id, key, hit


async def remove_object(storage, key):
    await asyncio.to_thread(
        storage._s3().delete_object, Bucket=os.environ["DOCUMENT_UPLOAD_BUCKET"], Key=key,
    )


def assert_pdf(response, pdf):
    assert response.status_code == 200, response.text
    assert response.content == pdf
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["content-disposition"] == "inline"
    assert response.headers["content-length"] == str(len(pdf))
    assert response.headers["accept-ranges"] == "none"
    assert "content-range" not in response.headers
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"


def test_source_checks_live_workspace_and_revocation_before_releasing_bytes(run_identity, monkeypatch, tmp_path):
    async def exercise(scenario):
        use_minio(scenario)
        storage = scenario.app.state.document_storage
        engine = scenario.app.state.database
        store = ExtractionStore(engine)
        object_keys = []
        try:
            async with scenario.browser() as acme, scenario.browser() as beta:
                owner = await scenario.provider.sign_in(acme, str(scenario.actor))
                owner = await choose(acme, owner, scenario.alpha)
                other = await scenario.provider.sign_in(beta, str(scenario.foreign_admin))
                pdf, _, key, hit = await upload(acme, owner, store, tmp_path, ["Cover", "Acme heliotrope"], "heliotrope")
                object_keys.append(key)
                assert hit["page_number"] == 2
                beta_pdf, _, beta_key, beta_hit = await upload(beta, other, store, tmp_path, ["Beta cinnabar"], "cinnabar")
                object_keys.append(beta_key)
                path = source_path(hit)
                assert_pdf(await acme.get(path, headers=source_headers(owner, hit)), pdf)
                assert_pdf(await beta.get(source_path(beta_hit), headers=source_headers(other, beta_hit)), beta_pdf)
                async with engine.begin() as db:
                    await db.execute(update(memberships).where(
                        memberships.c.actor_id == scenario.actor, memberships.c.workspace_id == scenario.beta,
                    ).values(role="admin"))

                download = storage.download_verified
                downloaded, resume = Event(), Event()
                spools = []

                def pause(source, destination):
                    download(source, destination)
                    spools.append(destination)
                    downloaded.set()
                    assert resume.wait(5)

                monkeypatch.setattr(storage, "download_verified", pause)
                foreign = await beta.get(path, headers=source_headers(other, hit))
                unknown = await beta.get(source_path({**hit, "document_id": uuid4()}), headers=source_headers(other, hit))
                assert_error(foreign, 404, "document_not_found")
                assert foreign.json() == unknown.json() and foreign.status_code == unknown.status_code
                switched = await choose(acme, owner, scenario.beta)
                assert_error(await acme.get(path, headers=source_headers(owner, hit)), 409, "workspace_context_changed")
                assert_error(await acme.get(path, headers=source_headers(switched, hit)), 404, "document_not_found")
                back = await choose(acme, switched, scenario.alpha)
                assert_error(await acme.get(path, headers=source_headers(owner, hit)), 409, "workspace_context_changed")
                assert not downloaded.is_set()

                opening = asyncio.create_task(acme.get(path, headers=source_headers(back, hit)))
                try:
                    assert await asyncio.to_thread(downloaded.wait, 4)
                    await scenario.edit_membership(role="member")
                finally:
                    resume.set()
                assert_error(await opening, 403, "workspace_admin_required")
                assert len(spools) == 1 and not spools[0].parent.exists()
                await scenario.edit_membership(role="admin", revoked_at=func.now())
                assert_error(await acme.get(path, headers=source_headers(back, hit)), 403, "workspace_admin_required")
                await scenario.edit_membership(revoked_at=None)

                async def disconnected_client(scope, receive, send):
                    scope["asgi"]["spec_version"] = "2.4"

                    async def interrupt_body(message):
                        if message["type"] == "http.response.body":
                            raise OSError("synthetic browser disconnect")
                        await send(message)

                    await scenario.app(scope, receive, interrupt_body)

                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=disconnected_client), base_url=ORIGIN, cookies=acme.cookies,
                ) as interrupted:
                    with pytest.raises(ClientDisconnect):
                        await interrupted.get(path, headers=source_headers(back, hit))
                assert len(spools) == 2 and not spools[1].parent.exists()

                async with engine.begin() as db:
                    await db.execute(update(sessions).where(sessions.c.actor_id == scenario.actor).values(
                        created_at=func.now() - timedelta(hours=9), expires_at=func.now() - timedelta(hours=1),
                    ))
                assert_error(await acme.get(path, headers=source_headers(back, hit)), 401, "authentication_required")
                view = await scenario.provider.sign_in(acme, str(scenario.actor))
                view = await choose(acme, view, scenario.alpha)
                assert (await acme.post("/api/auth/logout", headers=protected(view))).status_code == 204
                assert_error(await acme.get(path, headers=source_headers(view, hit)), 401, "authentication_required")
        finally:
            for key in object_keys:
                await remove_object(storage, key)
            await cleanup_documents(engine, scenario.alpha, scenario.beta)

    run_identity(exercise)


def test_source_checks_pages_generation_ranges_and_object_integrity(run_identity, tmp_path):
    async def exercise(scenario):
        use_minio(scenario)
        storage = scenario.app.state.document_storage
        engine = scenario.app.state.database
        store = ExtractionStore(engine)
        key = None
        try:
            async with scenario.browser() as browser:
                view = await scenario.provider.sign_in(browser, str(scenario.local_admin))
                pdf, document_id, key, hit = await upload(
                    browser, view, store, tmp_path, ["Cover", "Amber azimuth"], "azimuth",
                )
                headers = source_headers(view, hit)
                path = source_path(hit)
                for range_header in ("bytes=0-4", "bytes=999999-", "bytes=0-4,10-15"):
                    assert_pdf(await browser.get(path, headers={
                        **headers, "Range": range_header, "If-Range": '"old"',
                    }), pdf)
                for page in ("0", "-1", "1.0", "abc", "501"):
                    assert_error(await browser.get(source_path(hit, page), headers=headers), 422, "invalid_request")
                assert_error(await browser.get(source_path(hit, 3), headers=headers), 404, "page_not_found")
                assert_error(await browser.get(path, headers={"X-Workspace-Context": view["context_version"]}),
                             422, "invalid_request")
                for stamp in ("invalid", "2026-12-03T12:30:04"):
                    assert_error(await browser.get(path, headers={**headers, "X-Extraction-Finished-At": stamp}),
                                 422, "invalid_request")
                assert_error(await browser.get(path, headers=[
                    *headers.items(), ("X-Extraction-Finished-At", hit["extraction_finished_at"]),
                ]), 422, "invalid_request")

                async with engine.begin() as db:
                    await db.execute(delete(document_pages).where(
                        document_pages.c.document_id == document_id, document_pages.c.page_number == 1,
                    ))
                assert_error(await browser.get(source_path(hit, 1), headers=headers), 404, "page_not_found")

                # The public retry route accepts failed or complete-empty jobs. Reset this hit-bearing fixture
                # to Queued in one transaction to exercise old citations across the real worker lifecycle.
                async with engine.begin() as db:
                    await db.execute(delete(document_pages).where(document_pages.c.document_id == document_id))
                    await db.execute(update(extractions).where(extractions.c.document_id == document_id).values(
                        status="queued", attempt_count=0, finished_at=None, available_at=func.now(),
                        page_count=None, text_page_count=None,
                    ))
                assert_error(await browser.get(path, headers=headers), 409, "search_result_stale")
                await extract(store, document_id, tmp_path)
                assert_error(await browser.get(path, headers=headers), 409, "search_result_stale")
                latest, = (await search(browser, view, "azimuth"))["items"]
                fresh_headers = source_headers(view, latest)
                assert_pdf(await browser.get(path, headers=fresh_headers), pdf)

                await asyncio.to_thread(
                    storage._s3().put_object, Bucket=os.environ["DOCUMENT_UPLOAD_BUCKET"], Key=key,
                    Body=pdf.replace(b"Amber", b"Beige"), ContentType="application/pdf",
                )
                assert_error(await browser.get(path, headers=fresh_headers), 503, "storage_unavailable")
                await remove_object(storage, key)
                assert_error(await browser.get(path, headers=fresh_headers), 404, "source_not_found")
        finally:
            if key is not None:
                await remove_object(storage, key)
            await cleanup_documents(engine, scenario.alpha, scenario.beta)

    run_identity(exercise)
