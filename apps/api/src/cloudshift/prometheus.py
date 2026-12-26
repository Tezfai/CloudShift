"""Read-only Prometheus HTTP adapter. Evaluate related queries at one instant."""

from typing import Literal

import httpx2
from pydantic import BaseModel, ConfigDict, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict

from cloudshift.services import QueryError as QueryError
from cloudshift.services import ServiceUrl, read


class PrometheusSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_ignore_empty=True, extra="ignore", hide_input_in_errors=True
    )
    prometheus_url: ServiceUrl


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


def query(
    client: httpx2.Client, expression: str, end: float, *, matrix: bool = False
) -> list[Series]:
    body = read(client, "Prometheus", "api/v1/query", {"query": expression, "time": str(end)})
    try:
        payload = Envelope.model_validate_json(body)
    except ValidationError:
        raise QueryError("Invalid Prometheus response") from None
    if payload.warnings or payload.data.resultType != ("matrix" if matrix else "vector"):
        raise QueryError("Prometheus returned incomplete or unexpected data")
    return payload.data.result
