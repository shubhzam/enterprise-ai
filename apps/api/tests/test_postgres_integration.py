import os
from uuid import uuid4

import pytest

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_POSTGRES_INTEGRATION") != "1", reason="Requires a running local PostgreSQL instance"
)


def test_readiness_runs_a_query_against_postgres(request_api):
    (response,) = request_api("/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ready", "checks": {"postgresql": "available"}}


def test_liveness_survives_postgres_rejecting_the_login(monkeypatch, request_api):
    monkeypatch.setenv("POSTGRES_PASSWORD", f"intentionally-wrong-{uuid4()}")
    health, readiness = request_api("/health", "/ready")

    assert health.status_code == 200
    assert readiness.status_code == 503
    assert readiness.json() == {"status": "not_ready", "checks": {"postgresql": "unavailable"}}
