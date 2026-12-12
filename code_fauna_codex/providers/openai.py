"""OpenAI Embeddings API — POST /v1/embeddings."""
from __future__ import annotations

from .base import (EmbeddingError, EmbedRequest, InvalidApiKey, QuotaExhausted, default_http_post,
                   error_detail, parse_vectors)

DEFAULT_MODEL = "text-embedding-3-small"
DEFAULT_DIMENSIONS = 768
BASE_URL = "https://api.openai.com/v1"


# Module-level name kept as the injection point tests monkeypatch.
_default_http_post = default_http_post


def post_and_parse_openai_embeddings(post, url: str, headers: dict[str, str], body: dict,
                                     timeout_s: float, provider_label: str = "OpenAI") -> list[list[float]]:
    resp = post(url, headers, body, timeout_s)

    if resp.status_code == 200:
        # Sorted on `index`: the API does not promise response order matches input order.
        return parse_vectors(
            resp, lambda body: [row["embedding"] for row in
                                sorted(body["data"], key=lambda row: row.get("index", 0))],
            provider_label)
    if resp.status_code == 429:
        raise QuotaExhausted(f"{provider_label} quota exceeded (HTTP 429).")
    if resp.status_code in (400, 401, 403):
        raise InvalidApiKey(error_detail(resp))
    raise EmbeddingError(f"Unexpected {provider_label} response (HTTP {resp.status_code}): {resp.text[:300]}")


class OpenAIProvider:
    name = "openai"
    default_model = DEFAULT_MODEL
    default_dimensions = DEFAULT_DIMENSIONS
    env_var = "OPENAI_API_KEY"
    requires_api_key = True

    def embed(self, request: EmbedRequest, http_post=None) -> list[list[float]]:
        post = http_post or _default_http_post
        url = f"{BASE_URL}/embeddings"
        body = {"model": request.model, "input": request.texts, "dimensions": request.dimensions}
        headers = {"Authorization": f"Bearer {request.api_key}",
                   "Content-Type": "application/json"}
        return post_and_parse_openai_embeddings(post, url, headers, body, request.timeout_s, provider_label="OpenAI")
