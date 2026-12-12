"""Tests — `unused` counts non-call references, so callback-style code is not dead code."""
from __future__ import annotations

from conftest import write

from code_fauna_codex.edges import unreferenced_symbols
from code_fauna_codex.scan import build_codex


def _unused(tmp_path, source: str, rel: str = "mod.py") -> set[str]:
    write(tmp_path, rel, source)
    return {row["name"] for row in unreferenced_symbols(build_codex(tmp_path))}


def test_function_passed_as_callback_is_referenced(tmp_path):
    assert _unused(tmp_path, '''
def handler():
    pass


def orphan():
    pass


register(func=handler)
''') == {"orphan"}


def test_function_stored_in_table_or_alias_is_referenced(tmp_path):
    assert _unused(tmp_path, '''
def a():
    pass


def b():
    pass


TABLE = {"a": a}
alias = b
''') == set()


def test_registering_decorator_marks_function_referenced(tmp_path):
    assert _unused(tmp_path, '''
@app.route("/")
def index():
    pass


@pytest.fixture
def repo():
    pass
''') == set()


def test_non_registering_decorator_does_not_hide_dead_code(tmp_path):
    assert _unused(tmp_path, '''
class Box:
    @staticmethod
    def dead():
        pass

    @functools.lru_cache(maxsize=None)
    def also_dead(self):
        pass
''') == {"Box", "Box.dead", "Box.also_dead"}


def test_type_annotation_is_a_reference(tmp_path):
    assert _unused(tmp_path, '''
class Config:
    pass


def load(path) -> Config:
    return path
''') == {"load"}


def test_dunder_all_exports_are_referenced(tmp_path):
    assert _unused(tmp_path, '''
__all__ = ["public"]


def public():
    pass
''') == set()


def test_visitor_methods_are_excluded(tmp_path):
    assert _unused(tmp_path, '''
class V(ast.NodeVisitor):
    def visit_Name(self, node):
        pass
''') == {"V"}


def test_reference_edges_survive_incremental_rescan(tmp_path):
    write(tmp_path, "mod.py", "def cb():\n    pass\n\n\nrun(cb)\n")
    cold = build_codex(tmp_path)
    warm = build_codex(tmp_path, previous=cold)
    assert warm["edges"]["references"] == cold["edges"]["references"]
    assert unreferenced_symbols(warm) == []
