import pytest
from pydantic import ValidationError

from app.settings import DatabaseSettings


def test_database_url_preserves_credentials_and_hides_password(monkeypatch):
    monkeypatch.setenv("POSTGRES_USER", "dev-user")
    monkeypatch.setenv("POSTGRES_PASSWORD", "literal%password@with:/symbols")
    monkeypatch.setenv("POSTGRES_DB", "dev-db")
    monkeypatch.delenv("POSTGRES_HOST", raising=False)
    monkeypatch.delenv("POSTGRES_PORT", raising=False)

    url = DatabaseSettings.from_environment().url()

    assert url.drivername == "postgresql+psycopg"
    assert (url.host, url.port, url.username, url.database) == ("127.0.0.1", 5432, "dev-user", "dev-db")
    assert url.password == "literal%password@with:/symbols"
    assert url.password not in str(url)


def test_bad_configuration_fails_api_startup_without_showing_password(monkeypatch, request_api):
    monkeypatch.setenv("POSTGRES_USER", "dev-user")
    monkeypatch.setenv("POSTGRES_PASSWORD", "do-not-display-this")
    monkeypatch.delenv("POSTGRES_DB", raising=False)
    monkeypatch.setenv("POSTGRES_PORT", "invalid")

    with pytest.raises(ValidationError) as error:
        request_api("/health")

    assert {entry["loc"] for entry in error.value.errors()} == {("POSTGRES_DB",), ("POSTGRES_PORT",)}
    assert "do-not-display-this" not in str(error.value)
