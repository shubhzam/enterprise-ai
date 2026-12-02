import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from sqlalchemy.exc import OperationalError

from app import database, main


@pytest.fixture
def get(monkeypatch, request_api):
    monkeypatch.setenv("POSTGRES_USER", "test-user")
    monkeypatch.setenv("POSTGRES_PASSWORD", "test-password")
    monkeypatch.setenv("POSTGRES_DB", "test-db")
    return request_api


def assert_headers(response):
    assert response.headers["content-type"] == "application/json"
    assert response.headers["cache-control"] == "no-store"
    assert UUID(response.headers["x-request-id"]).version == 4


def test_health_is_independent_of_postgres(get, monkeypatch):
    check = AsyncMock(side_effect=AssertionError("Health touched PostgreSQL"))
    monkeypatch.setattr(main, "check_database", check)

    first, second = get("/health", "/health")

    assert first.status_code == second.status_code == 200
    assert first.json() == second.json() == {"status": "ok"}
    assert_headers(first)
    assert_headers(second)
    assert first.headers["x-request-id"] != second.headers["x-request-id"]
    check.assert_not_awaited()


def test_ready_success(get, monkeypatch):
    check = AsyncMock()
    monkeypatch.setattr(main, "check_database", check)

    (response,) = get("/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ready", "checks": {"postgresql": "available"}}
    assert_headers(response)
    check.assert_awaited_once_with(main.app.state.database)


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (TimeoutError("internal-details"), "timeout"),
        (OperationalError(None, None, Exception("internal-details")), "database_error"),
    ],
)
def test_readiness_failure_returns_503_and_a_sanitized_log(get, monkeypatch, caplog, error, reason):
    check = AsyncMock(side_effect=error)
    monkeypatch.setattr(main, "check_database", check)

    (response,) = get("/ready")

    assert response.status_code == 503
    assert response.json() == {"status": "not_ready", "checks": {"postgresql": "unavailable"}}
    assert_headers(response)
    check.assert_awaited_once()
    assert len(caplog.records) == 1
    warning = json.loads(caplog.records[0].getMessage())
    duration = warning.pop("duration_ms")
    assert isinstance(duration, int) and duration >= 0
    assert warning == {
        "event": "readiness_failed",
        "dependency": "postgresql",
        "reason": reason,
        "request_id": response.headers["x-request-id"],
    }
    assert "internal-details" not in response.text


@pytest.mark.parametrize("slow_stage", ["connect", "query"])
def test_database_deadline_cancels_the_operation_and_cleans_up(monkeypatch, slow_stage):
    monkeypatch.setattr(database, "READINESS_TIMEOUT_SECONDS", 0.01)
    released = False

    async def scalar(statement):
        assert str(statement) == "SELECT 1"
        await asyncio.Event().wait()

    @asynccontextmanager
    async def connect():
        nonlocal released
        try:
            if slow_stage == "connect":
                await asyncio.Event().wait()
            yield SimpleNamespace(scalar=scalar)
        finally:
            released = True

    with pytest.raises(TimeoutError):
        asyncio.run(database.check_database(SimpleNamespace(connect=connect)))
    assert released
