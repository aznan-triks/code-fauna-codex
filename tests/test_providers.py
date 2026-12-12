"""Tests — code_fauna_codex.providers. No test touches the network: http_post is a fake."""
from __future__ import annotations

import math

import pytest

from code_fauna_codex.providers import PROVIDERS, get_provider
from code_fauna_codex.providers.base import (
    EmbeddingError,
    EmbedRequest,
    InvalidApiKey,
    QuotaExhausted,
)
from code_fauna_codex.providers.gemini import GeminiProvider
from code_fauna_codex.providers.openai import OpenAIProvider
from code_fauna_codex.providers.openai_compatible import OpenAICompatibleProvider


class FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = str(payload)

    def json(self):
        return self._payload


def _request(**overrides):
    base = dict(texts=["hello"], task_type="document", model="m", dimensions=4,
               api_key="secret", timeout_s=5.0)
    base.update(overrides)
    return EmbedRequest(**base)


def test_registry_exposes_gemini_openai_local_and_openai_compatible():
    assert set(PROVIDERS) == {"gemini", "openai", "local", "openai-compatible"}
    assert isinstance(PROVIDERS["gemini"], GeminiProvider)
    assert isinstance(PROVIDERS["openai"], OpenAIProvider)
    assert isinstance(PROVIDERS["openai-compatible"], OpenAICompatibleProvider)


def test_get_provider_unknown_name_raises():
    with pytest.raises(ValueError, match="Unknown provider"):
        get_provider("does-not-exist")


def test_gemini_embed_success_and_l2_normalized():
    def fake_post(url, headers, json_body, timeout):
        assert "batchEmbedContents" in url
        assert headers["x-goog-api-key"] == "secret"
        return FakeResponse(200, {"embeddings": [{"values": [3.0, 4.0, 0.0, 0.0]}]})

    vectors = GeminiProvider().embed(_request(), http_post=fake_post)
    assert len(vectors) == 1
    assert math.isclose(sum(v * v for v in vectors[0]), 1.0, rel_tol=1e-6)


def test_gemini_embed_quota_raises():
    def fake_post(url, headers, json_body, timeout):
        return FakeResponse(429, {})

    with pytest.raises(QuotaExhausted):
        GeminiProvider().embed(_request(), http_post=fake_post)


def test_gemini_embed_invalid_key_raises():
    def fake_post(url, headers, json_body, timeout):
        return FakeResponse(401, {"error": {"message": "bad key"}})

    with pytest.raises(InvalidApiKey, match="bad key"):
        GeminiProvider().embed(_request(), http_post=fake_post)


def test_openai_embed_success_and_l2_normalized():
    def fake_post(url, headers, json_body, timeout):
        assert url.endswith("/embeddings")
        assert headers["Authorization"] == "Bearer secret"
        assert json_body["dimensions"] == 4
        return FakeResponse(200, {"data": [{"embedding": [1.0, 0.0, 0.0, 0.0]}]})

    vectors = OpenAIProvider().embed(_request(), http_post=fake_post)
    assert len(vectors) == 1
    assert math.isclose(sum(v * v for v in vectors[0]), 1.0, rel_tol=1e-6)


def test_openai_embed_quota_raises():
    def fake_post(url, headers, json_body, timeout):
        return FakeResponse(429, {})

    with pytest.raises(QuotaExhausted):
        OpenAIProvider().embed(_request(), http_post=fake_post)


def test_openai_embed_invalid_key_raises():
    def fake_post(url, headers, json_body, timeout):
        return FakeResponse(401, {"error": {"message": "invalid key"}})

    with pytest.raises(InvalidApiKey, match="invalid key"):
        OpenAIProvider().embed(_request(), http_post=fake_post)


def test_openai_compatible_missing_base_url_raises(monkeypatch):
    monkeypatch.delenv("OPENAI_COMPATIBLE_BASE_URL", raising=False)
    with pytest.raises(EmbeddingError, match="OPENAI_COMPATIBLE_BASE_URL"):
        OpenAICompatibleProvider().embed(_request())


def test_openai_compatible_embed_success_without_api_key(monkeypatch):
    monkeypatch.setenv("OPENAI_COMPATIBLE_BASE_URL", "http://localhost:11434/v1/")

    def fake_post(url, headers, json_body, timeout):
        assert url == "http://localhost:11434/v1/embeddings"
        assert "Authorization" not in headers
        assert "dimensions" not in json_body
        assert json_body["model"] == "m"
        assert json_body["input"] == ["hello"]
        return FakeResponse(200, {"data": [{"embedding": [3.0, 4.0, 0.0, 0.0]}]})

    req = _request(api_key="")
    vectors = OpenAICompatibleProvider().embed(req, http_post=fake_post)
    assert len(vectors) == 1
    assert math.isclose(sum(v * v for v in vectors[0]), 1.0, rel_tol=1e-6)


def test_openai_compatible_embed_success_with_api_key(monkeypatch):
    monkeypatch.setenv("OPENAI_COMPATIBLE_BASE_URL", "https://api.mistral.ai/v1")

    def fake_post(url, headers, json_body, timeout):
        assert url == "https://api.mistral.ai/v1/embeddings"
        assert headers["Authorization"] == "Bearer secret"
        assert "dimensions" not in json_body
        return FakeResponse(200, {"data": [{"embedding": [1.0, 0.0, 0.0, 0.0]}]})

    req = _request(api_key="secret")
    vectors = OpenAICompatibleProvider().embed(req, http_post=fake_post)
    assert len(vectors) == 1
    assert math.isclose(sum(v * v for v in vectors[0]), 1.0, rel_tol=1e-6)


def test_openai_compatible_embed_dimension_mismatch_raises(monkeypatch):
    """The size check lives in semantic._check_vectors (every provider), not in the
    provider: go through the same rotation entry point `embed`/`search` use."""
    from code_fauna_codex.semantic import _embed_with_rotation

    monkeypatch.setenv("OPENAI_COMPATIBLE_BASE_URL", "http://localhost:11434/v1")
    import code_fauna_codex.providers.openai as openai_mod
    monkeypatch.setattr(openai_mod, "_default_http_post",
                        lambda *a: FakeResponse(200, {"data": [{"embedding": [1.0, 2.0]}]}))

    req = _request(dimensions=4)
    with pytest.raises(EmbeddingError, match=r"2-dim.*--dimensions 2"):
        _embed_with_rotation(OpenAICompatibleProvider(), [""], req)


def test_openai_compatible_quota_raises(monkeypatch):
    monkeypatch.setenv("OPENAI_COMPATIBLE_BASE_URL", "https://api.mistral.ai/v1")

    def fake_post(url, headers, json_body, timeout):
        return FakeResponse(429, {})

    with pytest.raises(QuotaExhausted):
        OpenAICompatibleProvider().embed(_request(), http_post=fake_post)


def test_openai_compatible_invalid_key_raises(monkeypatch):
    monkeypatch.setenv("OPENAI_COMPATIBLE_BASE_URL", "https://api.mistral.ai/v1")

    def fake_post(url, headers, json_body, timeout):
        return FakeResponse(401, {"error": {"message": "invalid api key"}})

    with pytest.raises(InvalidApiKey, match="invalid api key"):
        OpenAICompatibleProvider().embed(_request(), http_post=fake_post)
