"""Google Generative Language API — batchEmbedContents."""
from __future__ import annotations

from .base import (EmbeddingError, EmbedRequest, InvalidApiKey, QuotaExhausted, default_http_post,
                   error_detail, parse_vectors)

DEFAULT_MODEL = "gemini-embedding-001"
DEFAULT_DIMENSIONS = 768
BASE_URL = "https://generativelanguage.googleapis.com/v1beta"

_TASK_TYPE = {"document": "RETRIEVAL_DOCUMENT", "query": "RETRIEVAL_QUERY"}


# Module-level name kept as the injection point tests monkeypatch.
_default_http_post = default_http_post


class GeminiProvider:
    name = "gemini"
    default_model = DEFAULT_MODEL
    default_dimensions = DEFAULT_DIMENSIONS
    env_var = "GEMINI_API_KEY"
    requires_api_key = True

    def embed(self, request: EmbedRequest, http_post=None) -> list[list[float]]:
        post = http_post or _default_http_post
        url = f"{BASE_URL}/models/{request.model}:batchEmbedContents"
        body = {
            "requests": [
                {
                    "model": f"models/{request.model}",
                    "content": {"parts": [{"text": t}]},
                    "taskType": _TASK_TYPE[request.task_type],
                    "outputDimensionality": request.dimensions,
                }
                for t in request.texts
            ]
        }
        resp = post(url, {"x-goog-api-key": request.api_key, "content-type": "application/json"},
                    body, request.timeout_s)

        if resp.status_code == 200:
            return parse_vectors(resp, lambda body: [e["values"] for e in body["embeddings"]], "Gemini")
        if resp.status_code == 429:
            raise QuotaExhausted("Gemini quota exceeded (HTTP 429).")
        if resp.status_code in (400, 401, 403):
            # Gemini answers an invalid key with 400, hence the grouping.
            raise InvalidApiKey(error_detail(resp))
        raise EmbeddingError(f"Unexpected Gemini response (HTTP {resp.status_code}): {resp.text[:300]}")
