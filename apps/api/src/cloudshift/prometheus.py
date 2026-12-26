"""Read-only Prometheus HTTP adapter. Evaluate related queries at one instant."""

import time
from typing import Literal

import httpx2
from pydantic import BaseModel, ConfigDict, HttpUrl, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class PrometheusSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_ignore_empty=True, extra="ignore", hide_input_in_errors=True
    )
    prometheus_url: HttpUrl

    @field_validator("prometheus_url")
    @classmethod
    def validate_url(cls, url: HttpUrl) -> HttpUrl:
        if url.username or url.password or url.query or url.fragment:
            raise ValueError("Use a base URL without credentials, query or fragment")
        return url


class Series(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    metric: dict[str, str]
    value: tuple[float, float] | None = None
    values: list[tuple[float, float]] | None = None


class Data(BaseModel):
    resultType: Literal["vector", "matrix"]
    result: list[Series]


class Envelope(BaseModel):
    status: Literal["success"]
    data: Data
    warnings: list[str] = []


class QueryError(RuntimeError):
    """Unavailable, partial or invalid Prometheus response."""


def query(
    client: httpx2.Client, expression: str, end: float, *, matrix: bool = False
) -> list[Series]:
    for attempt in range(4):
        try:
            response = client.get("api/v1/query", params={"query": expression, "time": end})
        except httpx2.TransportError:
            pass
        else:
            if response.status_code < 500:
                if response.status_code != 200:
                    raise QueryError(f"Prometheus returned HTTP {response.status_code}")
                try:
                    payload = Envelope.model_validate_json(response.content)
                except ValidationError:
                    raise QueryError("Invalid Prometheus response") from None
                if payload.warnings or payload.data.resultType != (
                    "matrix" if matrix else "vector"
                ):
                    raise QueryError("Prometheus returned incomplete or unexpected data")
                return payload.data.result
        if attempt < 3:
            time.sleep(0.25 * 2**attempt)
    raise QueryError("Prometheus unavailable after three retries")
