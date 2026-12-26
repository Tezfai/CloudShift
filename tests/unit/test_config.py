import secrets
from pathlib import Path

import pytest
from pydantic import ValidationError

from cloudshift.config import Settings


def test_blank_template_allows_liveness_without_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    template = Path(__file__).resolve().parents[2] / ".env.example"
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    (tmp_path / ".env").write_bytes(template.read_bytes())
    assert Settings().database_url is None


def test_environment_overrides_dotenv_and_secrets_are_hidden(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    (tmp_path / ".env").write_text("DATABASE_URL=postgresql://localhost/local\n")
    file_url = Settings().database_url
    assert file_url is not None
    assert file_url.get_secret_value().endswith("/local")

    password = secrets.token_urlsafe(18)
    monkeypatch.setenv("DATABASE_URL", f"postgres://api:{password}@localhost/override")
    configured = Settings()
    assert configured.database_url is not None
    assert configured.database_url.get_secret_value().endswith("/override")
    assert password not in repr(configured)
    assert password not in configured.model_dump_json()


@pytest.mark.parametrize(
    "invalid",
    ["sqlite:///db", "postgres://localhost", "postgresql:///db", "postgresql://[broken/db"],
)
def test_invalid_dsn_does_not_echo_input(monkeypatch: pytest.MonkeyPatch, invalid: str) -> None:
    marker = secrets.token_hex(12)
    monkeypatch.setenv("DATABASE_URL", f"{invalid}?application_name={marker}")
    with pytest.raises(ValidationError, match="DATABASE_URL") as error:
        Settings()
    assert marker not in str(error.value)
