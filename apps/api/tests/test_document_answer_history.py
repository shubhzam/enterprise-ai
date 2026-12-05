import asyncio
import os

import pytest
from sqlalchemy import update

from app.extraction_schema import document_pages
from test_document_answers_integration import ANSWER, LATEST, allow_both, ask, result, seed_pages
from test_document_upload_integration import assert_error
from test_extraction_integration import cleanup_documents, context
from test_workspace_identity_integration import choose, protected, run_identity, signing_keys

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_POSTGRES_INTEGRATION") != "1", reason="Requires migrated local PostgreSQL",
)
HISTORY = "/api/documents/answers/history"
PARAPHRASE = "How often do we reassess Orion permissions?"


def history(response):
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    return response.json()


def test_history_preserves_answers_and_paginates_concurrent_submissions(run_identity):
    async def exercise(scenario):
        engine = scenario.app.state.database
        try:
            async with scenario.browser() as browser:
                view = await scenario.provider.sign_in(browser, str(scenario.local_admin))
                headers = context(view)
                assert history(await browser.get(HISTORY, headers=headers)) == {"items": [], "next_cursor": None}
                document_id = await seed_pages(scenario, browser, view, ANSWER)
                first = result(await ask(browser, view, PARAPHRASE))
                assert first["status"] == "answered"
                first_item, = history(await browser.get(HISTORY, headers=headers))["items"]
                assert first_item["question"] == PARAPHRASE
                assert first_item["id"] == first["id"]
                previous_url = f'{HISTORY}/{first_item["id"]}'
                feedback = await browser.post(
                    previous_url + "/feedback", headers=protected(view), json={"feedback": "helpful"},
                )
                assert feedback.status_code == 200 and feedback.json() == {"feedback": "helpful"}
                first["feedback"] = "helpful"
                assert result(await browser.get(LATEST, headers=headers)) == first

                prompts = [f"Unsupported question {number}" for number in range(11)]
                submitted = await asyncio.gather(*(ask(browser, view, prompt) for prompt in prompts))
                assert all(result(response)["status"] == "insufficient_evidence" for response in submitted)
                page = history(await browser.get(HISTORY, headers=headers))
                more = history(await browser.get(HISTORY, headers=headers, params={"before": page["next_cursor"]}))
                assert len(page["items"]) == 10
                assert len(more["items"]) == 2 and more["next_cursor"] is None
                assert more["items"][-1] == first_item
                assert {item["question"] for item in page["items"] + more["items"]} == set(prompts) | {PARAPHRASE}
                newest = result(await browser.get(LATEST, headers=headers))
                assert newest["question"] == page["items"][0]["question"]
                assert result(await browser.get(previous_url, headers=headers)) == first
                assert result(await browser.get(LATEST, headers=headers)) == newest

                async with engine.begin() as connection:
                    await connection.execute(update(document_pages).where(
                        document_pages.c.document_id == document_id,
                    ).values(text="The Orion access review window is 15 days."))
                assert result(await browser.get(previous_url, headers=headers)) == {
                    **first, "status": "stale", "passages": [],
                }
        finally:
            await cleanup_documents(engine, scenario.alpha)

    run_identity(exercise)


def test_history_is_private_to_actor_and_workspace_with_live_admin_checks(run_identity):
    async def exercise(scenario):
        await allow_both(scenario)
        async with scenario.browser() as browser, scenario.browser() as peer:
            view = await scenario.provider.sign_in(browser, str(scenario.actor))
            left = await choose(browser, view, scenario.alpha)
            first = result(await ask(browser, left, "Unknown Acme policy"))
            item, = history(await browser.get(HISTORY, headers=context(left)))["items"]
            previous_url = f'{HISTORY}/{item["id"]}'
            assert result(await browser.get(previous_url, headers=context(left))) == first

            other = await scenario.provider.sign_in(peer, str(scenario.local_admin))
            assert history(await peer.get(HISTORY, headers=context(other)))["items"] == []
            assert_error(await peer.get(previous_url, headers=context(other)), 404, "answer_not_found")
            assert_error(await peer.post(
                previous_url + "/feedback", headers=protected(other), json={"feedback": "unhelpful"},
            ), 404, "answer_not_found")

            right = await choose(browser, left, scenario.beta)
            assert_error(await browser.get(HISTORY, headers=context(left)), 409, "workspace_context_changed")
            assert_error(await browser.get(previous_url, headers=context(right)), 404, "answer_not_found")
            result(await ask(browser, right, "Unknown Beta policy"))
            assert len(history(await browser.get(HISTORY, headers=context(right)))["items"]) == 1
            assert history(await browser.get(HISTORY, headers=context(right), params={"before": item["id"]}))["items"] == []
            left = await choose(browser, right, scenario.alpha)
            await scenario.edit_membership(role="member")
            assert_error(await browser.get(HISTORY, headers=context(left)), 403, "workspace_admin_required")
            assert_error(await browser.get(previous_url, headers=context(left)), 403, "workspace_admin_required")

    run_identity(exercise)
