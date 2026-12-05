import asyncio
import json
import os
from io import BytesIO

import httpx
import pytest
from sqlalchemy import select, update

from app.document_semantic import index_verified_document, semantic_index, watch_index
from app.extraction_schema import document_pages
from app.gemini_answers import GeminiAnswers
from app.semantic_providers import EMBEDDING_DIMENSIONS, SemanticProviders, TITAN_MODEL
from test_document_answers_integration import ANSWER, allow_both, ask, result, seed_pages
from test_document_upload_integration import assert_error
from test_extraction_integration import cleanup_documents
from test_workspace_identity_integration import choose, protected, run_identity, signing_keys

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_POSTGRES_INTEGRATION") != "1", reason="Requires migrated local PostgreSQL",
)
PATH = "/api/documents/search/semantic"


def test_semantic_index_and_search_resolve_workspace_and_current_page(run_identity):
    def invoke_model(**request):
        assert request["modelId"] == TITAN_MODEL
        assert json.loads(request["body"])["dimensions"] == EMBEDDING_DIMENSIONS
        return {"body": BytesIO(json.dumps({"embedding": [0.125] * EMBEDDING_DIMENSIONS}).encode())}

    class Bedrock:
        def invoke_model(self, **request):
            return invoke_model(**request)

    async def exercise(scenario):
        namespaces = {}
        engine = scenario.app.state.database
        await allow_both(scenario)

        def pinecone(request):
            data = json.loads(request.content)
            assert request.headers["X-Pinecone-Api-Version"] == "2025-10"
            tenant = data["namespace"]
            if request.url.path == "/vectors/upsert":
                bucket = namespaces.setdefault(tenant, {})
                for item in data["vectors"]:
                    assert set(item) == {"id", "values"}
                    bucket[item["id"]] = item
                return httpx.Response(200, json={"upsertedCount": len(data["vectors"])})
            assert request.url.path == "/query"
            # Include a result from another namespace to exercise the PostgreSQL ownership check.
            ids = list(namespaces.get(tenant, {})) + list(namespaces[scenario.alpha.hex])
            return httpx.Response(200, json={"matches": [{"id": item} for item in ids]})

        reviews = []

        def gemini(request):
            data = json.loads(request.content)
            assert request.url.path == "/v1beta/models/gemini-synthetic:generateContent"
            assert "tools" not in data
            prompt = json.loads(data["contents"][0]["parts"][0]["text"])
            assert prompt["excerpts"] == [ANSWER]
            if prompt["question"].startswith("And "):
                assert prompt["previous_question"] == "When should we reconsider Orion permissions?"
            if "candidate" in prompt:
                assert prompt["candidate"] == 1
                answer = {"supported": prompt["question"] != "Who needs access to another system?"}
                reviews.append(answer)
            else:
                answer = {"choice": 1}
            return httpx.Response(200, json={"candidates": [{
                "finishReason": "STOP", "content": {"parts": [{"text": json.dumps(answer)}]},
            }]})

        async with (
            httpx.AsyncClient(
                base_url="https://test-index.svc.pinecone.io", transport=httpx.MockTransport(pinecone),
                headers={"X-Pinecone-Api-Version": "2025-10"},
            ) as client,
            httpx.AsyncClient(
                base_url="https://generativelanguage.googleapis.com", transport=httpx.MockTransport(gemini),
            ) as model,
            scenario.browser() as a,
            scenario.browser() as b,
        ):
            try:
                user = await scenario.provider.sign_in(a, str(scenario.actor))
                left = await choose(a, user, scenario.alpha)
                user = await scenario.provider.sign_in(b, str(scenario.actor))
                right = await choose(b, user, scenario.beta)
                query = {"query": "When should we reconsider Orion permissions?"}
                assert_error(await a.post(PATH, headers=protected(left), json=query),
                             503, "semantic_search_unavailable")
                providers = SemanticProviders(Bedrock(), client)
                scenario.app.state.semantic = providers
                alpha_doc = await seed_pages(scenario, a, left, "", ANSWER)
                beta_answer = "The Orion access review window is 30 days."
                beta_doc = await seed_pages(scenario, b, right, beta_answer)
                assert await index_verified_document(engine, providers, scenario.alpha, alpha_doc) == 1
                assert await index_verified_document(engine, providers, scenario.alpha, alpha_doc) == 1
                assert len(namespaces[scenario.alpha.hex]) == 1
                assert await index_verified_document(engine, providers, scenario.beta, alpha_doc) is None
                worker = asyncio.create_task(watch_index(engine, providers, scenario.beta))
                try:
                    async with asyncio.timeout(3):
                        while True:
                            async with engine.connect() as connection:
                                indexed = await connection.scalar(select(semantic_index.c.document_id).where(
                                    semantic_index.c.tenant_id == scenario.beta,
                                    semantic_index.c.document_id == beta_doc,
                                ))
                            if indexed is not None:
                                break
                            await asyncio.sleep(0.01)
                finally:
                    worker.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await worker

                for browser, view, expected, page in ((a, left, ANSWER, 2), (b, right, beta_answer, 1)):
                    response = await browser.post(PATH, headers=protected(view), json=query)
                    assert response.status_code == 200, response.text
                    hit, = response.json()["items"]
                    assert (hit["page_number"], hit["snippet"]) == (page, expected)
                scenario.app.state.gemini = GeminiAnswers("gemini-synthetic", model)
                first = result(await ask(a, left, query["query"]))
                assert first["status"] == "answered"
                excerpt, = first["passages"]
                assert (excerpt["text"], excerpt["citation"]["page_number"]) == (ANSWER, 2)
                followup = result(await ask(a, left, "And what is the review window?"))
                assert followup["status"] == "answered"
                second = result(await ask(a, left, "Who needs access to another system?"))
                assert second["status"] == "insufficient_evidence" and second["passages"] == []
                assert len(reviews) == 3
                scenario.app.state.gemini = None
                assert result(await ask(a, left, query["query"]))["status"] == "insufficient_evidence"
                async with engine.begin() as connection:
                    await connection.execute(update(document_pages).where(
                        document_pages.c.document_id == alpha_doc, document_pages.c.page_number == 2,
                    ).values(text="The Orion access review window is 15 days."))
                changed = await a.post(PATH, headers=protected(left), json=query)
                assert changed.status_code == 200 and changed.json()["items"] == []
            finally:
                await cleanup_documents(engine, scenario.alpha, scenario.beta)

    run_identity(exercise)
