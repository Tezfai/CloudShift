from unittest.mock import patch

import psycopg
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from cloudshift.config import Settings
from cloudshift.main import create_app


def test_unconfigured_database_never_attempts_a_connection() -> None:
    with (
        patch("cloudshift.database.psycopg.connect") as connect,
        TestClient(create_app(Settings(database_url=None))) as client,
    ):
        assert client.get("/health/live").json() == {"status": "alive"}
        response = client.get("/health/ready")
        assert response.status_code == 503
        assert response.json() == {"status": "not_ready", "database": "unconfigured"}
        connect.assert_not_called()


def test_failed_probe_is_redacted_and_next_probe_can_recover(
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = Settings(database_url=SecretStr("postgresql://localhost/test"))
    with (
        patch("cloudshift.database.psycopg.connect") as connect,
        TestClient(create_app(settings)) as client,
    ):
        connect.side_effect = psycopg.OperationalError("private driver diagnostic")
        response = client.get("/health/ready")
        assert response.status_code == 503
        assert response.json() == {"status": "not_ready", "database": "unavailable"}
        assert "private driver diagnostic" not in response.text + caplog.text
        assert "OperationalError" in caplog.text
        assert client.get("/health/live").status_code == 200
        connect.assert_called_once()

        connect.side_effect = None
        connection = connect.return_value.__enter__.return_value
        connection.execute.return_value.fetchone.return_value = (1,)
        response = client.get("/health/ready")
        assert response.status_code == 200
        assert response.json() == {"status": "ready", "database": "ok"}
        assert response.headers["cache-control"] == "no-store"
        connection.execute.assert_called_once_with("SELECT 1")
        connect.return_value.__exit__.assert_called_once()


def test_unexpected_query_result_is_not_ready() -> None:
    settings = Settings(database_url=SecretStr("postgresql://localhost/test"))
    with (
        patch("cloudshift.database.psycopg.connect") as connect,
        TestClient(create_app(settings)) as client,
    ):
        connection = connect.return_value.__enter__.return_value
        connection.execute.return_value.fetchone.return_value = None
        assert client.get("/health/ready").status_code == 503


def test_openapi_documents_both_readiness_outcomes() -> None:
    schema = create_app(Settings(database_url=None)).openapi()
    responses = schema["paths"]["/health/ready"]["get"]["responses"]
    assert {"200", "503"} <= responses.keys()
    assert "DATABASE_URL" not in str(schema)
