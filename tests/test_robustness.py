"""Tests — failure modes that used to lose data or answer silently wrong.

Corrupt files, interrupted/partial embeds, network errors, mismatched vector spaces,
and CLI queries that returned "nothing" for code that exists. Network is faked.
"""
from __future__ import annotations

import json
import statistics

import pytest
from conftest import write

from code_fauna_codex.cli import find_symbols, main
from code_fauna_codex.index_store import CorruptFileError, load_json, save_json
from code_fauna_codex.providers.base import EmbeddingError, EmbedRequest, default_http_post
from code_fauna_codex.semantic import _pair_scores, recentred_entries, similar_pairs


class _Resp:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


@pytest.fixture
def codex_path(tmp_path):
    write(tmp_path, "jobs.py", 'def cancel_job(job_id):\n    """Cancel a running job."""\n'
                               '    pass\n\n\ndef start_job():\n    pass\n\n\ndef stop():\n    pass\n')
    path = tmp_path / "codex.json"
    main(["scan", str(tmp_path), "--out", str(path)])
    return path


def _gemini(monkeypatch, handler):
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    import code_fauna_codex.providers.gemini as gemini_mod
    monkeypatch.setattr(gemini_mod, "_default_http_post", handler)


def _ok(n, vec=(1.0, 0.0)):
    return _Resp(200, {"embeddings": [{"values": list(vec)}] * n})


# --- storage -----------------------------------------------------------------------

def test_load_json_missing_file_returns_default(tmp_path):
    assert load_json(tmp_path / "nope.json", {"x": 1}) == {"x": 1}


@pytest.mark.parametrize("content", ["{truncated", "[1, 2]"])
def test_load_json_corrupt_file_raises(tmp_path, content):
    path = tmp_path / "bad.json"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(CorruptFileError):
        load_json(path, {})


def test_save_json_is_atomic_and_leaves_no_temp_file(tmp_path):
    path = tmp_path / "out.json"
    save_json(path, {"a": 1})
    save_json(path, {"a": 2}, compact=True)
    assert json.loads(path.read_text(encoding="utf-8")) == {"a": 2}
    assert path.read_text(encoding="utf-8") == '{"a":2}'
    assert [p.name for p in tmp_path.iterdir()] == ["out.json"]


def test_reader_on_corrupt_codex_fails_loud(tmp_path, capsys):
    path = tmp_path / "codex.json"
    path.write_text("{oops", encoding="utf-8")
    assert main(["find", "x", "--codex", str(path), "--json"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False and "Cannot read" in payload["error"]


def test_scan_over_corrupt_previous_codex_rebuilds_it(tmp_path, capsys):
    write(tmp_path, "src/mod.py", "def f():\n    pass\n")
    out = tmp_path / "codex.json"
    out.write_text("{oops", encoding="utf-8")
    assert main(["scan", str(tmp_path / "src"), "--out", str(out)]) == 0
    assert "Ignoring unreadable previous codex" in capsys.readouterr().err
    assert load_json(out, {})["symbols"]["python_functions"][0]["name"] == "f"


# --- embed / search ----------------------------------------------------------------

def test_network_error_becomes_embedding_error(monkeypatch):
    import requests

    def boom(*args, **kwargs):
        raise requests.ConnectionError("refused")

    monkeypatch.setattr(requests, "post", boom)
    with pytest.raises(EmbeddingError, match="Network error"):
        default_http_post("http://localhost:1/x", {}, {}, 1.0)


def test_short_batch_is_an_error_not_a_silent_drop(codex_path, tmp_path, monkeypatch, capsys):
    _gemini(monkeypatch, lambda url, h, body, t: _ok(len(body["requests"]) - 1))
    code = main(["embed", "--codex", str(codex_path), "--index", str(tmp_path / "i.json"),
                 "--dimensions", "2"])
    assert code == 2
    assert "vector(s) for" in capsys.readouterr().err


def test_ctrl_c_mid_embed_keeps_finished_batches(codex_path, tmp_path, monkeypatch, capsys):
    calls = []

    def handler(url, headers, body, timeout):
        calls.append(1)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return _ok(len(body["requests"]))

    _gemini(monkeypatch, handler)
    index_path = tmp_path / "i.json"
    code = main(["embed", "--codex", str(codex_path), "--index", str(index_path),
                 "--dimensions", "2", "--batch-size", "1"])
    assert code == 130
    assert "Interrupted" in capsys.readouterr().err
    assert len(load_json(index_path, {})["entries"]) == 1


def test_bare_embed_and_search_reuse_the_index_provider(codex_path, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    import code_fauna_codex.providers.openai as openai_mod
    monkeypatch.setattr(openai_mod, "_default_http_post", lambda url, h, body, t: _Resp(
        200, {"data": [{"embedding": [1.0, 0.0], "index": i} for i in range(len(body["input"]))]}))
    index_path = tmp_path / "i.json"
    assert main(["embed", "--codex", str(codex_path), "--index", str(index_path),
                 "--provider", "openai", "--dimensions", "2"]) == 0
    capsys.readouterr()

    # No --provider/--dimensions: must NOT fall back to Gemini and wipe the index.
    assert main(["embed", "--codex", str(codex_path), "--index", str(index_path)]) == 0
    assert "discarded" not in capsys.readouterr().err
    assert load_json(index_path, {})["provider"] == "openai"
    assert main(["search", "cancel job", "--index", str(index_path)]) == 0


def test_search_refuses_a_different_vector_space(codex_path, tmp_path, monkeypatch, capsys):
    _gemini(monkeypatch, lambda url, h, body, t: _ok(len(body["requests"])))
    index_path = tmp_path / "i.json"
    main(["embed", "--codex", str(codex_path), "--index", str(index_path), "--dimensions", "2"])
    capsys.readouterr()
    code = main(["search", "job", "--index", str(index_path), "--dimensions", "3"])
    assert code == 2
    assert "was built with" in capsys.readouterr().err


def test_openai_response_is_reordered_by_index():
    from code_fauna_codex.providers.openai import OpenAIProvider

    resp = _Resp(200, {"data": [{"embedding": [0.0, 1.0], "index": 1},
                                {"embedding": [1.0, 0.0], "index": 0}]})
    request = EmbedRequest(texts=["a", "b"], task_type="document", model="m", dimensions=2,
                           api_key="k", timeout_s=1.0)
    assert OpenAIProvider().embed(request, http_post=lambda *a: resp) == [[1.0, 0.0], [0.0, 1.0]]


def test_malformed_200_body_is_an_embedding_error():
    from code_fauna_codex.providers.gemini import GeminiProvider

    request = EmbedRequest(texts=["a"], task_type="document", model="m", dimensions=2,
                           api_key="k", timeout_s=1.0)
    with pytest.raises(EmbeddingError, match="Malformed"):
        GeminiProvider().embed(request, http_post=lambda *a: _Resp(200, {"unexpected": 1}))


# --- similar: streaming gate matches the reference computation ----------------------

def test_streaming_similar_matches_reference_statistics():
    vectors = [[1.0, 0.1 * i, (i % 3) * 0.2, 0.05 * i * i] for i in range(9)]
    index = {"centroid": [sum(col) / len(vectors) for col in zip(*vectors)],
             "entries": {f"k{i}": {"name": f"f{i}", "file": "m.py", "section": "s", "line": i,
                                   "vector": v} for i, v in enumerate(vectors)}}
    scores = [score for _, _, score in _pair_scores(recentred_entries(index))]
    cutoff = statistics.mean(scores) + 1.0 * statistics.pstdev(scores)
    expected = sorted((s for s in scores if s >= cutoff), reverse=True)
    assert [p["score"] for p in similar_pairs(index, 1.0)] == pytest.approx(expected)


# --- find / section ---------------------------------------------------------------

def test_find_matches_all_terms_across_identifier_separators(codex_path):
    codex = load_json(codex_path, {})
    assert [row["name"] for _, row in find_symbols(codex, "cancel job")] == ["cancel_job"]
    assert [row["name"] for _, row in find_symbols(codex, "running cancel")] == ["cancel_job"]


def test_find_ranks_name_hits_before_docstring_hits(tmp_path):
    codex = {"symbols": {"s": [
        {"name": "helper", "docstring": "parse the config", "file": "a.py"},
        {"name": "parse_config", "docstring": "", "file": "b.py"},
    ]}}
    assert [row["name"] for _, row in find_symbols(codex, "parse config")] == ["parse_config", "helper"]


def test_unknown_section_names_the_real_ones(codex_path, capsys):
    assert main(["section", "python_fonctions", "--codex", str(codex_path)]) == 1
    assert "python_functions" in capsys.readouterr().err


def test_numpy_and_python_similar_paths_agree(monkeypatch):
    np = pytest.importorskip("numpy")
    import code_fauna_codex.semantic as semantic

    rng = np.random.default_rng(7)
    vectors = rng.normal(size=(40, 8)).tolist()
    index = {"centroid": np.mean(vectors, axis=0).tolist(),
             "entries": {f"k{i}": {"name": f"f{i}", "file": "m.py", "section": "s", "line": i,
                                   "vector": v} for i, v in enumerate(vectors)}}
    entries_r = recentred_entries(index)
    monkeypatch.setattr(semantic, "_SIMILAR_BLOCK_ROWS", 7)  # force several blocks
    fast = semantic._gated_pairs_numpy(entries_r, 1.5)
    slow = semantic._gated_pairs_python(entries_r, 1.5)
    assert [(i, j) for i, j, _ in fast] == [(i, j) for i, j, _ in slow]
    assert [s for *_, s in fast] == pytest.approx([s for *_, s in slow])
