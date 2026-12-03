import asyncio
import logging
import os
from datetime import datetime
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, insert, text, update

from app.document_store import documents
from app.extraction_download import storage_environment
from app.extraction_ocr import ocr_environment
from app.extraction_schema import document_pages, extractions
from app.extraction_store import ExtractionStore
from app.extraction_worker import process_claim
from app.identity import DocumentAccess
from test_document_upload_integration import INITIATE, PAYLOAD, assert_error
from test_extraction_integration import (
    cleanup_documents, confirm, job_row, page_rows, put_pdf, retry_extraction, synthetic_pdf, synthetic_scan, use_minio,
)
from test_workspace_identity_integration import choose, protected, run_identity, signing_keys

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_POSTGRES_INTEGRATION") != "1", reason="Requires migrated local PostgreSQL",
)
SEARCH = "/api/documents/search"
EMPTY = {"items": [], "next_page": None, "limit_reached": False}


async def intent(browser, view, filename):
    response = await browser.post(
        INITIATE, headers={**protected(view), "Idempotency-Key": str(uuid4())},
        json={**PAYLOAD, "filename": filename},
    )
    assert response.status_code == 201, response.text
    return UUID(response.json()["document_id"])


async def search(browser, view, query, page=1):
    response = await browser.post(SEARCH, headers=protected(view), json={"query": query, "page": page})
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    UUID(response.headers["X-Request-ID"])
    return response.json()


def test_search_uses_current_workspace_admin_and_completed_verified_pages(run_identity, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="app.documents")

    async def exercise(scenario):
        engine = scenario.app.state.database
        store = ExtractionStore(engine)
        try:
            async with scenario.browser() as acme, scenario.browser() as beta, scenario.browser() as member:
                assert_error(await acme.post(SEARCH, json={"query": "harbor"}), 401, "authentication_required")
                owner = await scenario.provider.sign_in(acme, str(scenario.actor))
                assert_error(await acme.post(SEARCH, headers=protected(owner), json={"query": "harbor"}),
                             403, "workspace_admin_required")
                owner = await choose(acme, owner, scenario.alpha)
                other = await scenario.provider.sign_in(beta, str(scenario.foreign_admin))
                limited = await scenario.provider.sign_in(member, str(scenario.member))
                assert_error(await member.post(SEARCH, headers=protected(limited), json={"query": "harbor"}),
                             403, "workspace_admin_required")
                for headers in ({**protected(owner), "Origin": "https://wrong.invalid"},
                                {**protected(owner), "X-CSRF-Token": ""}):
                    assert_error(await acme.post(SEARCH, headers=headers, json={"query": "harbor"}),
                                 403, "csrf_invalid")

                acme_id = await intent(acme, owner, "acme-harbor & <ledger>.pdf")
                await confirm(acme, owner, acme_id)
                claim = await store.claim()
                assert claim.document.id == acme_id
                assert await store.complete(claim, ["", "The Harbor ledgers & notes were signed."])
                beta_id = await intent(beta, other, "beta-harbor.pdf")
                await confirm(beta, other, beta_id)
                claim = await store.claim()
                assert claim.document.id == beta_id
                assert await store.complete(claim, ["Harbor Beacon Schedule"])

                failed_id = await intent(acme, owner, "failed.pdf")
                await confirm(acme, owner, failed_id)
                claim = await store.claim()
                assert claim.document.id == failed_id
                assert await store.fail(claim, "invalid_pdf", False)
                running_id = await intent(acme, owner, "running.pdf")
                await confirm(acme, owner, running_id)
                assert (await store.claim()).document.id == running_id
                queued_id = await intent(acme, owner, "queued.pdf")
                await confirm(acme, owner, queued_id)
                pending_id = await intent(acme, owner, "pending.pdf")
                rejected_id = await intent(acme, owner, "rejected.pdf")
                await confirm(acme, owner, pending_id)
                await confirm(acme, owner, rejected_id)
                async with engine.begin() as connection:
                    # Synthetic stale rows exercise each state predicate independently of normal publication.
                    await connection.execute(insert(document_pages), [
                        {"tenant_id": scenario.alpha, "document_id": document_id, "page_number": 1, "text": "harbor"}
                        for document_id in (failed_id, running_id, queued_id, pending_id, rejected_id)
                    ])
                    for document_id in (pending_id, rejected_id):
                        await connection.execute(update(extractions).where(extractions.c.document_id == document_id).values(
                            status="complete", attempt_count=1, available_at=None,
                            finished_at=func.statement_timestamp(), page_count=1, text_page_count=1,
                        ))
                        rejection = "invalid_pdf_header" if document_id == rejected_id else None
                        await connection.execute(update(documents).where(documents.c.id == document_id).values(
                            status="rejected" if rejection else "pending", verified_at=None, rejection_reason=rejection,
                        ))

                scenario.app.state.document_storage = None
                acme_items = (await search(acme, owner, "  HARBOR ledger "))["items"]
                assert [(item["filename"], item["page_number"]) for item in acme_items] == [
                    ("acme-harbor & <ledger>.pdf", 2),
                ]
                assert "Harbor ledgers & notes" in acme_items[0]["snippet"]
                hit, = (await search(acme, owner, "harbor"))["items"]
                assert hit["document_id"] == str(acme_id) and hit["page_number"] == 2
                beta_hit, = (await search(beta, other, "harbor"))["items"]
                assert datetime.fromisoformat(beta_hit.pop("extraction_finished_at")) == (
                    await job_row(engine, beta_id)
                )["finished_at"]
                assert beta_hit == {
                    "document_id": str(beta_id), "filename": "beta-harbor.pdf", "page_number": 1,
                    "snippet": "Harbor Beacon Schedule",
                }
                for term in ("beacon", "the and", "!!!", "unloggedfixtureword"):
                    assert await search(acme, owner, term) == EMPTY
                assert await search(beta, other, "ledger") == EMPTY
                assert '"event": "document_search"' in caplog.text
                assert "unloggedfixtureword" not in caplog.text and "Harbor Beacon Schedule" not in caplog.text

                switched = await choose(acme, owner, scenario.beta)
                assert_error(await acme.post(SEARCH, headers=protected(owner), json={"query": "harbor"}),
                             409, "workspace_context_changed")
                owner = await choose(acme, switched, scenario.alpha)
                started, resume = asyncio.Event(), asyncio.Event()
                recheck = DocumentAccess.recheck

                async def pause_for_downgrade(access, connection):
                    started.set()
                    await resume.wait()
                    await recheck(access, connection)

                monkeypatch.setattr(DocumentAccess, "recheck", pause_for_downgrade)
                request = asyncio.create_task(acme.post(SEARCH, headers=protected(owner), json={"query": "harbor"}))
                await asyncio.wait_for(started.wait(), 2)
                try:
                    await scenario.edit_membership(role="member")
                finally:
                    resume.set()
                assert_error(await request, 403, "workspace_admin_required")
        finally:
            await cleanup_documents(engine, scenario.alpha, scenario.beta)

    run_identity(exercise)


def test_search_paginates_ranked_pages_and_bounds_input_and_snippets(run_identity):
    async def exercise(scenario):
        engine = scenario.app.state.database
        store = ExtractionStore(engine)
        try:
            async with scenario.browser() as browser:
                view = await scenario.provider.sign_in(browser, str(scenario.local_admin))
                document_id = await intent(browser, view, "paging.pdf")
                await confirm(browser, view, document_id)
                claim = await store.claim()
                assert claim.document.id == document_id
                pages = ["A copper harbor marker."] * 200 + [
                    "harbor", f"Harbor {'x' * 700} lantern", f"{'drift ' * 400}harbor {'filler ' * 400}beacon",
                    "The <em>page</em> contains a special & anchor phrase.",
                ]
                assert await store.complete(claim, pages)
                positions = []
                for page in range(1, 11):
                    result = await search(browser, view, "harbor", page)
                    assert len(result["items"]) == 20
                    assert result["next_page"] == (page + 1 if page < 10 else None)
                    assert result["limit_reached"] == (page == 10)
                    positions.extend(item["page_number"] for item in result["items"])
                assert positions == [201, *range(1, 200)]
                for term, page_number in (("lantern", 202), ("harbor beacon", 203)):
                    item, = (await search(browser, view, term))["items"]
                    assert item["page_number"] == page_number
                    assert any(word in item["snippet"].casefold() for word in term.split())
                    assert len(item["snippet"]) <= 320
                assert "special & anchor" in (await search(browser, view, "special anchor"))["items"][0]["snippet"]
                assert await search(browser, view, "lantern", 2) == EMPTY

                for invalid in (
                    {"query": " "}, {"query": "x" * 201}, {"query": "bad\x00query"}, {"query": 17},
                    {"query": "harbor", "tenant_id": str(scenario.beta)}, {"query": "harbor", "page": True},
                    {"query": "harbor", "page": "2"}, {"query": "harbor", "page": 0}, {"query": "harbor", "page": 11},
                ):
                    assert_error(await browser.post(SEARCH, headers=protected(view), json=invalid), 422, "invalid_request")
                for invalid_body in (b'{"query":"\\ud800"}', b'{"query":'):
                    assert_error(await browser.post(
                        SEARCH, headers={**protected(view), "Content-Type": "application/json"}, content=invalid_body,
                    ), 422, "invalid_request")
                oversized = await browser.post(SEARCH, headers=protected(view), json={"query": "q" * 4096})
                assert oversized.status_code == 413

                async with engine.begin() as connection:
                    await connection.execute(text("LOCK TABLE document_pages IN ACCESS EXCLUSIVE MODE"))
                    assert_error(await browser.post(SEARCH, headers=protected(view), json={"query": "harbor"}),
                                 503, "database_unavailable")
                assert (await search(browser, view, "harbor"))["items"]
        finally:
            await cleanup_documents(engine, scenario.alpha)

    run_identity(exercise)


@pytest.mark.skipif(os.getenv("RUN_MINIO_INTEGRATION") != "1", reason="Requires local TLS MinIO and OCR")
def test_search_finds_real_embedded_and_ocr_pages_after_reprocessing(run_identity, tmp_path):
    async def exercise(scenario):
        use_minio(scenario)
        engine = scenario.app.state.database
        store = ExtractionStore(engine)
        storage, ocr = storage_environment(), ocr_environment()
        lantern = synthetic_scan(tmp_path, "Harbor Lantern Inspection")
        salvage = synthetic_scan(tmp_path, "Harbor Salvage Checklist")
        try:
            async with scenario.browser() as acme, scenario.browser() as beta:
                owner = await scenario.provider.sign_in(acme, str(scenario.local_admin))
                other = await scenario.provider.sign_in(beta, str(scenario.foreign_admin))
                acme_id = await put_pdf(acme, owner, synthetic_pdf("", "The harbor ledger was signed.", lantern),
                                        "acme-harbor.pdf")
                verified = await confirm(acme, owner, acme_id)
                assert await search(acme, owner, "harbor") == EMPTY
                claim = await store.claim()
                assert claim.document.id == acme_id
                assert await search(acme, owner, "harbor") == EMPTY
                await process_claim(store, claim, tmp_path, storage, ocr)
                beta_id = await put_pdf(beta, other, synthetic_pdf("Harbor Beacon Schedule"), "beta-harbor.pdf")
                await confirm(beta, other, beta_id)
                failed_claim = await store.claim()
                assert failed_claim.document.id == beta_id
                assert await store.fail(failed_claim, "storage_unavailable", False)
                assert await search(beta, other, "harbor") == EMPTY
                failed_at = (await job_row(engine, beta_id)).finished_at
                assert (await retry_extraction(beta, other, beta_id, failed_at)).status_code == 200
                await process_claim(store, await store.claim(), tmp_path, storage, ocr)

                assert {(item["filename"], item["page_number"]) for item in (await search(acme, owner, "harbor"))["items"]} == {
                    ("acme-harbor.pdf", 2), ("acme-harbor.pdf", 3),
                }
                for term, page in (("ledger", 2), ("lantern", 3)):
                    hit, = (await search(acme, owner, term))["items"]
                    assert hit["page_number"] == page and term in hit["snippet"].casefold()
                    assert await search(beta, other, term) == EMPTY
                hit, = (await search(beta, other, "harbor"))["items"]
                assert hit["filename"] == "beta-harbor.pdf" and hit["page_number"] == 1
                assert "beacon" in hit["snippet"].casefold()
                assert await search(acme, owner, "beacon") == EMPTY
                assert await confirm(acme, owner, acme_id) == verified

                legacy_id = await put_pdf(acme, owner, synthetic_pdf("", salvage), "acme-legacy-scan.pdf")
                legacy_verified = await confirm(acme, owner, legacy_id)
                stale = await store.claim()
                assert stale.document.id == legacy_id and await store.complete(stale, ["", ""])
                assert await search(acme, owner, "salvage") == EMPTY
                finished_at = (await job_row(engine, legacy_id)).finished_at
                assert (await retry_extraction(acme, owner, legacy_id, finished_at)).status_code == 200
                assert await page_rows(engine, legacy_id) == []
                assert await search(acme, owner, "salvage") == EMPTY
                replacement = await store.claim()
                assert await search(acme, owner, "salvage") == EMPTY
                assert not await store.complete(stale, ["Stale publication"])
                await process_claim(store, replacement, tmp_path, storage, ocr)
                hit, = (await search(acme, owner, "salvage"))["items"]
                assert (hit["filename"], hit["page_number"]) == ("acme-legacy-scan.pdf", 2)
                assert "salvage" in hit["snippet"].casefold()
                assert await confirm(acme, owner, legacy_id) == legacy_verified
        finally:
            await cleanup_documents(engine, scenario.alpha, scenario.beta)

    run_identity(exercise)
