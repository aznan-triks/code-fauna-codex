"""Shared contract every embedding provider implements. Zero provider-specific code here."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Protocol


class EmbeddingError(RuntimeError):
    """A provider call failed in a way the caller must react to."""


class QuotaExhausted(EmbeddingError):
    pass


class InvalidApiKey(EmbeddingError):
    pass


@dataclass
class EmbedRequest:
    texts: list[str]
    task_type: str  # "document" | "query" — normalized across providers
    model: str
    dimensions: int
    api_key: str
    timeout_s: float


HttpPost = Callable[[str, dict, dict, float], Any]


def default_http_post(url: str, headers: dict, json_body: dict, timeout: float) -> Any:
    """The real transport, shared by every HTTP provider. A connection error, DNS
    failure or timeout becomes an EmbeddingError: `embed` then saves the progress made
    so far and exits with a message, instead of dying on a raw `requests` traceback
    that threw away every vector computed in this run."""
    import requests  # local: `requests` stays off the import path of offline commands

    try:
        return requests.post(url, headers=headers, json=json_body, timeout=timeout)
    except requests.RequestException as exc:
        raise EmbeddingError(f"Network error calling {url}: {exc}") from exc


class EmbeddingProvider(Protocol):
    name: str
    default_model: str
    default_dimensions: int
    env_var: str
    requires_api_key: bool

    def embed(self, request: EmbedRequest, http_post: HttpPost | None = None) -> list[list[float]]: ...


def error_detail(resp) -> str:
    """Best human-readable reason from an error response — the provider's own
    `error.message` when the body is the usual JSON, else the raw status code (a proxy
    or gateway error page is HTML, and must not turn into a JSON-decode traceback)."""
    try:
        return (resp.json().get("error") or {}).get("message") or f"HTTP {resp.status_code}"
    except (ValueError, AttributeError):
        return f"HTTP {resp.status_code}"


def parse_vectors(resp, extract: Callable[[Any], list[list[float]]], label: str) -> list[list[float]]:
    """Apply `extract` to a 200 response body; a body missing the expected keys is an
    EmbeddingError naming the provider, never a bare KeyError."""
    try:
        return [l2_normalize(vec) for vec in extract(resp.json())]
    except (ValueError, KeyError, TypeError) as exc:
        raise EmbeddingError(f"Malformed {label} response body: {exc!r}") from exc


def l2_normalize(vec: list[float]) -> list[float]:
    norm = sum(v * v for v in vec) ** 0.5
    if norm == 0.0:
        return list(vec)
    return [v / norm for v in vec]
