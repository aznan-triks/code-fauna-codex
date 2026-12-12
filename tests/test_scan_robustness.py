"""Tests — scan robustness: encodings, parse-error reporting, stale caches, signatures."""
from __future__ import annotations

from conftest import write

from code_fauna_codex.index_store import CODEX_SCHEMA_VERSION
from code_fauna_codex.scan import build_codex, parse_python_file


def _names(codex: dict) -> set[str]:
    return {row["name"] for rows in codex["symbols"].values() for row in rows}


def test_utf8_bom_file_is_indexed(tmp_path):
    # Windows editors commonly write a BOM; decoding to str first made this a SyntaxError.
    (tmp_path / "bom.py").write_bytes(b"\xef\xbb\xbfdef hello():\n    pass\n")
    assert _names(build_codex(tmp_path)) == {"hello"}


def test_coding_cookie_file_is_indexed(tmp_path):
    source = "# -*- coding: latin-1 -*-\ndef caf\xe9():\n    return '\xe9'\n"
    (tmp_path / "legacy.py").write_bytes(source.encode("latin-1"))
    assert _names(build_codex(tmp_path)) == {"caf\xe9"}


def test_unparseable_file_is_reported_not_silently_dropped(tmp_path):
    write(tmp_path, "broken.py", "def bad(:\n")
    write(tmp_path, "ok.py", "def good():\n    pass\n")
    codex = build_codex(tmp_path)
    assert list(codex["parse_errors"]) == ["broken.py"]
    assert codex["parse_errors"]["broken.py"].startswith("SyntaxError")
    assert "broken.py" in codex["files"]


def test_parse_errors_survive_the_incremental_cache(tmp_path):
    write(tmp_path, "broken.py", "def bad(:\n")
    cold = build_codex(tmp_path)
    assert build_codex(tmp_path, previous=cold)["parse_errors"] == cold["parse_errors"]


def test_fixed_file_leaves_parse_errors(tmp_path):
    write(tmp_path, "mod.py", "def bad(:\n")
    cold = build_codex(tmp_path)
    write(tmp_path, "mod.py", "def good():\n    pass\n")
    warm = build_codex(tmp_path, previous=cold)
    assert warm["parse_errors"] == {}
    assert _names(warm) == {"good"}


def test_previous_codex_from_other_schema_is_not_reused(tmp_path):
    write(tmp_path, "mod.py", "def fresh():\n    pass\n")
    cold = build_codex(tmp_path)
    # Same file hashes, but written by an older schema: its rows must not leak through.
    stale = {**cold, "schema_version": CODEX_SCHEMA_VERSION - 1,
             "symbols": {"python_functions": [{"name": "ghost", "file": "mod.py", "line": 1}]}}
    assert _names(build_codex(tmp_path, previous=stale)) == {"fresh"}


def test_ignored_directories_are_pruned(tmp_path):
    write(tmp_path, "node_modules/pkg/index.js", "function dep() {}\n")
    write(tmp_path, "src/.venv/lib.py", "def vendored():\n    pass\n")
    write(tmp_path, "src/app.py", "def mine():\n    pass\n")
    codex = build_codex(tmp_path)
    assert list(codex["files"]) == ["src/app.py"]


def test_python_signature_keeps_annotations_defaults_and_return(tmp_path):
    path = write(tmp_path, "mod.py",
                 "async def fetch(url: str, /, retries: int = 3, *args, timeout=None, **kw) -> bytes:\n"
                 "    pass\n")
    (symbol,) = parse_python_file(path, "mod.py")
    assert symbol.signature == ("async def fetch(url: str, /, retries: int=3, *args, "
                                "timeout=None, **kw) -> bytes")


def test_class_signature_lists_bases(tmp_path):
    path = write(tmp_path, "mod.py", "class Repo(Base, metaclass=Meta):\n    pass\n")
    (symbol,) = parse_python_file(path, "mod.py")
    assert symbol.signature == "class Repo(Base, metaclass=Meta)"


def test_nested_class_gets_qualified_name(tmp_path):
    path = write(tmp_path, "mod.py", "class Outer:\n    class Inner:\n        def m(self):\n            pass\n")
    names = {s.name for s in parse_python_file(path, "mod.py")}
    assert names == {"Outer", "Outer.Inner", "Outer.Inner.m"}
