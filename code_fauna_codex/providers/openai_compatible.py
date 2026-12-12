"""OpenAI-compatible Embeddings API provider (Mistral, Jina, Together, Ollama, OpenRouter...)."""
from __future__ import annotations

import os

from .base import EmbeddingError, EmbedRequest
from . import openai


class OpenAICompatibleProvider:
    name = "openai-compatible"
    default_model = ""
    default_dimensions = 0
    env_var = "OPENAI_COMPATIBLE_API_KEY"
    requires_api_key = False

    def embed(self, request: EmbedRequest, http_post=None) -> list[list[float]]:
        base_url = os.environ.get("OPENAI_COMPATIBLE_BASE_URL", "").strip()
        if not base_url:
            raise EmbeddingError("Missing OPENAI_COMPATIBLE_BASE_URL environment variable.")

        url = f"{base_url.rstrip('/')}/embeddings"
        body = {"model": request.model, "input": request.texts}
        headers = {"Content-Type": "application/json"}
        if request.api_key:
            headers["Authorization"] = f"Bearer {request.api_key}"

        post = http_post or openai._default_http_post
        # No `dimensions` is sent (most compatible servers reject it): the returned size
        # is validated centrally, for every provider, by semantic._check_vectors.
        return openai.post_and_parse_openai_embeddings(
            post, url, headers, body, request.timeout_s, provider_label="openai-compatible"
        )
