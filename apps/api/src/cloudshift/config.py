"""Validated configuration for the API. No external services are contacted here."""

import psycopg
from psycopg.conninfo import conninfo_to_dict
from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from cloudshift.services import ServiceUrl


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
        frozen=True,
        hide_input_in_errors=True,
    )

    database_url: SecretStr | None = None
    opencost_url: ServiceUrl | None = None
    prometheus_url: ServiceUrl | None = None

    @field_validator("database_url")
    @classmethod
    def validate_database_url(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        url = value.get_secret_value()
        message = "DATABASE_URL must be a PostgreSQL URL with a host and database name"
        if not url.startswith(("postgresql://", "postgres://")):
            raise ValueError(message)
        try:
            params = conninfo_to_dict(url)
        except psycopg.Error:
            # libpq diagnostics can include parts of the submitted connection string.
            raise ValueError(message) from None
        if not params.get("host") or not params.get("dbname"):
            raise ValueError(message)
        return value


class InventorySettings(Settings):
    """Only the operator CLI loads the dedicated inventory writer URL."""

    inventory_database_url: SecretStr

    @field_validator("inventory_database_url")
    @classmethod
    def validate_writer(cls, value: SecretStr) -> SecretStr:
        cls.validate_database_url(value)
        return value


class ReviewSettings(Settings):
    """Configuration for the isolated approval process only."""

    approval_database_url: SecretStr
    approval_reviewer: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
    approval_token: SecretStr

    @field_validator("approval_database_url")
    @classmethod
    def validate_review_url(cls, value: SecretStr) -> SecretStr:
        cls.validate_database_url(value)
        return value

    @field_validator("approval_token")
    @classmethod
    def validate_review_token(cls, value: SecretStr) -> SecretStr:
        token = value.get_secret_value()
        if (
            not 32 <= len(token) <= 256
            or not token.isascii()
            or not token.isprintable()
            or " " in token
        ):
            raise ValueError("Use a private random bearer token of 32 to 256 ASCII characters")
        return value
