"""Exercise Uvicorn, FastAPI and the disposable Compose database together."""

import asyncio
import secrets
import socket

import httpx2
import psycopg
import pytest
import uvicorn
from fastapi.testclient import TestClient
from psycopg.conninfo import conninfo_to_dict
from pydantic import SecretStr

from cloudshift.config import Settings
from cloudshift.main import create_app

pytestmark = pytest.mark.integration


@pytest.fixture
def local_url() -> SecretStr:
    url = Settings().database_url
    if url is not None:
        params = conninfo_to_dict(url.get_secret_value())
        if params.get("host") == "127.0.0.1" and params.get("user") == "cloudshift_api":
            return url
    pytest.fail("Run with scripts/with_postgres.py pytest -m integration")


def test_probe_role_has_no_administrative_privileges(local_url: SecretStr) -> None:
    with psycopg.connect(local_url.get_secret_value(), connect_timeout=3) as connection:
        row = connection.execute(
            """
            SELECT current_database(), current_user, rolsuper, rolcreatedb, rolcreaterole,
                   has_database_privilege(current_database(), 'CREATE'),
                   has_schema_privilege('public', 'CREATE')
            FROM pg_roles WHERE rolname = current_user
            """
        ).fetchone()
    assert row == ("cloudshift", "cloudshift_api", False, False, False, False, False)


def test_rejected_login_is_not_ready(local_url: SecretStr) -> None:
    port = conninfo_to_dict(local_url.get_secret_value())["port"]
    invalid = SecretStr(
        f"postgresql://cloudshift_api:{secrets.token_urlsafe(24)}@127.0.0.1:{port}/cloudshift"
    )
    with TestClient(create_app(Settings(database_url=invalid))) as client:
        response = client.get("/health/ready")
        assert response.status_code == 503
        assert response.json() == {"status": "not_ready", "database": "unavailable"}
        assert client.get("/health/live").status_code == 200


@pytest.mark.usefixtures("local_url")
def test_uvicorn_serves_health_over_http() -> None:
    asyncio.run(probe_running_api())


async def probe_running_api() -> None:
    config = uvicorn.Config("cloudshift.main:create_app", factory=True, log_level="warning")
    server = uvicorn.Server(config)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(10):
                while not server.started and not task.done():
                    await asyncio.sleep(0.02)
                assert server.started
            async with httpx2.AsyncClient(
                base_url=f"http://127.0.0.1:{port}", trust_env=False
            ) as client:
                live = await client.get("/health/live")
                assert live.status_code == 200
                assert live.json() == {"status": "alive"}
                ready = await client.get("/health/ready")
                assert ready.status_code == 200
                assert ready.json() == {"status": "ready", "database": "ok"}
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, timeout=10)
