import asyncio
import os
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.document_store import documents
from test_document_answers_integration import ANSWER, allow_both, seed_pages
from test_document_upload_integration import assert_error
from test_extraction_integration import cleanup_documents, context
from test_workspace_identity_integration import choose, protected, run_identity, signing_keys

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_POSTGRES_INTEGRATION") != "1", reason="Requires migrated local PostgreSQL",
)
APPROVALS = "/api/documents/approvals"


def test_approval_is_workspace_scoped_idempotent_and_does_not_change_document(run_identity):
    async def exercise(scenario):
        engine = scenario.app.state.database
        await allow_both(scenario)
        try:
            async with scenario.browser() as requester, scenario.browser() as reviewer, scenario.browser() as member:
                view = await scenario.provider.sign_in(requester, str(scenario.actor))
                left = await choose(requester, view, scenario.alpha)
                peer = await scenario.provider.sign_in(reviewer, str(scenario.local_admin))
                limited = await scenario.provider.sign_in(member, str(scenario.member))
                await assert_empty(requester, left)
                assert_error(await member.get(APPROVALS, headers=context(limited)), 403, "workspace_admin_required")
                document_id = await seed_pages(scenario, requester, left, ANSWER)
                request_id = str(uuid4())
                payload = {"id": request_id, "document_id": str(document_id),
                           "action": "delete_document", "reason": "Retire the synthetic policy"}
                first, replay = await asyncio.gather(*(
                    requester.post(APPROVALS, headers=protected(left), json=payload) for _ in range(2)
                ))
                assert first.status_code == replay.status_code == 201
                assert first.json() == replay.json()
                assert first.json()["status"] == "pending"
                assert_error(await requester.post(
                    APPROVALS, headers=protected(left), json={**payload, "reason": "Different request"},
                ), 409, "approval_changed")

                right = await choose(requester, left, scenario.beta)
                decision_url = f"{APPROVALS}/{request_id}/decision"
                await assert_empty(requester, right)
                assert_error(await requester.post(APPROVALS, headers=protected(right), json=payload),
                             404, "document_not_found")
                assert_error(await requester.post(decision_url, headers=protected(right), json={"decision": "approved"}),
                             404, "approval_not_found")
                assert_error(await requester.get(APPROVALS, headers=context(left)), 409, "workspace_context_changed")
                queue = await reviewer.get(APPROVALS, headers=context(peer))
                assert queue.status_code == 200 and queue.json() == [first.json()]
                results = await asyncio.gather(*(
                    reviewer.post(decision_url, headers=protected(peer), json={"decision": decision})
                    for decision in ("approved", "rejected")
                ))
                assert sorted(response.status_code for response in results) == [200, 409]
                decided = next(response.json() for response in results if response.status_code == 200)
                assert decided["decided_by"] == str(scenario.local_admin) and decided["decided_at"]
                assert decided["requested_by"] == str(scenario.actor)
                after = await reviewer.post(
                    decision_url, headers=protected(peer), json={"decision": decided["status"]},
                )
                assert after.json() == decided
                await assert_empty(reviewer, peer)
                terminal = await reviewer.get(APPROVALS, headers=context(peer), params={"status": decided["status"]})
                assert terminal.json() == [decided]
                audited = (await reviewer.get(APPROVALS + "/audit", headers=context(peer))).json()
                assert [(entry["event"], entry["actor_id"], entry["subject_id"]) for entry in audited] == [
                    (f'approval_{decided["status"]}', str(scenario.local_admin), request_id),
                    ("approval_requested", str(scenario.actor), request_id),
                ]
                assert (await requester.get(APPROVALS + "/audit", headers=context(right))).json() == []
                async with engine.connect() as connection:
                    status = await connection.scalar(select(documents.c.status).where(documents.c.id == document_id))
                assert status == "verified"
        finally:
            await cleanup_documents(engine, scenario.alpha, scenario.beta)

    run_identity(exercise)


async def assert_empty(client, view):
    response = await client.get(APPROVALS, headers=context(view))
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json() == []
