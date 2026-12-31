"""Read-only Prometheus HTTP adapter. Evaluate related queries at one instant."""

import json
from typing import Annotated, Literal

import httpx2
from pydantic import BaseModel, BeforeValidator, ConfigDict, StrictFloat
from pydantic_settings import BaseSettings, SettingsConfigDict

from cloudshift.services import QueryError as QueryError
from cloudshift.services import ServiceUrl, read, unique_fields


class PrometheusSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_ignore_empty=True, extra="ignore", hide_input_in_errors=True
    )
    prometheus_url: ServiceUrl


def _sample(value: object) -> object:
    # Prometheus encodes samples as numeric strings. A JSON Boolean is never
    # a measurement and must not be coerced to 1 (healthy) or 0 (no errors).
    if isinstance(value, bool):
        raise ValueError("Invalid Prometheus value")
    return value


Point = tuple[StrictFloat, Annotated[float, BeforeValidator(_sample)]]


class Series(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    metric: dict[str, str]
    value: Point | None = None
    values: list[Point] | None = None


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
        payload = Envelope.model_validate(json.loads(body, object_pairs_hook=unique_fields))
    except (ValueError, RecursionError, OverflowError):
        raise QueryError("Invalid Prometheus response") from None
    if (
        payload.warnings
        or payload.data.resultType != ("matrix" if matrix else "vector")
        or any(
            (series.values is not None) != matrix or (series.value is not None) == matrix
            for series in payload.data.result
        )
    ):
        raise QueryError("Prometheus returned incomplete or unexpected data")
    return payload.data.result
