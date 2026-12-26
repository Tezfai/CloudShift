"""Small, read-only readiness check for the PostgreSQL dependency."""

import logging

import psycopg
from pydantic import SecretStr

logger = logging.getLogger(__name__)


def check_postgres(database_url: SecretStr) -> bool:
    try:
        with psycopg.connect(
            database_url.get_secret_value(),
            connect_timeout=3,
            options="-c statement_timeout=2000",
            autocommit=True,
        ) as connection:
            return connection.execute("SELECT 1").fetchone() == (1,)
    except psycopg.Error as exc:
        logger.warning("PostgreSQL readiness check failed (%s)", type(exc).__name__)
        return False
