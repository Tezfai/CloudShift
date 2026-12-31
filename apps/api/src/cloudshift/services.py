"""Shared validation and bounded retries for read-only monitoring APIs."""

import time
from typing import Annotated

import httpx2
from pydantic import AfterValidator, HttpUrl


def _base_url(url: HttpUrl) -> HttpUrl:
    if any(part is not None for part in (url.username, url.password, url.query, url.fragment)):
        raise ValueError("Use a base URL without credentials, query or fragment")
    return url


ServiceUrl = Annotated[HttpUrl, AfterValidator(_base_url)]


class QueryError(RuntimeError):
    """Unavailable, partial or invalid service response."""


def unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Reject ambiguous JSON before a later field can replace an earlier observation."""
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate observation field")
    return result


def read(client: httpx2.Client, service: str, path: str, params: dict[str, str]) -> bytes:
    for attempt in range(4):
        try:
            response = client.get(path, params=params)
        except httpx2.TransportError:
            pass
        else:
            if response.status_code == 200:
                return response.content
            if not 500 <= response.status_code < 600:
                raise QueryError(f"{service} returned HTTP {response.status_code}")
        if attempt < 3:
            time.sleep(0.25 * 2**attempt)
    raise QueryError(f"{service} unavailable after three retries")
