import asyncio

import httpx

from app.main import create_app


def test_metrics_uses_route_templates_and_keeps_user_data_out(monkeypatch):
    monkeypatch.setenv("ENTERPRISE_METRICS_ENABLED", "1")
    application = create_app()

    @application.get("/fixture/{document_id}")
    async def fixture(document_id: str):
        return {"id": document_id}

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://test") as client:
            assert (await client.get("/fixture/synthetic-document?question=synthetic-question")).status_code == 200
            assert (await client.get("/missing-synthetic-path")).status_code == 404
            response = await client.get("/metrics")
            assert response.status_code == 200
            assert response.headers["cache-control"] == "no-store"
            assert 'route="/fixture/{document_id}",status_class="2xx"} 1.0' in response.text
            assert 'route="unmatched",status_class="4xx"} 1.0' in response.text
            assert "synthetic-document" not in response.text
            assert "synthetic-question" not in response.text
            assert "missing-synthetic-path" not in response.text
            assert 'route="/metrics"' not in response.text

    asyncio.run(exercise())


def test_metrics_disabled_by_default(monkeypatch):
    monkeypatch.delenv("ENTERPRISE_METRICS_ENABLED", raising=False)

    async def exercise():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app()), base_url="http://test",
        ) as client:
            assert (await client.get("/metrics")).status_code == 404

    asyncio.run(exercise())
