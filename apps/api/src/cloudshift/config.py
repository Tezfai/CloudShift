"""Validated configuration for the API. No external services are contacted here."""

import psycopg
from psycopg.conninfo import conninfo_to_dict
from pydantic import SecretStr, field_validator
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
