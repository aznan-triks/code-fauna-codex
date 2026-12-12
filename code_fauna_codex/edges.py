"""Call/import/reference edges between symbols — Python only, stdlib `ast`, no network.

Only `.py` files get edges. Every other language stays symbols-only: a regex backend
cannot tell a call from a mention, and shipping wrong edges is worse than shipping none.
That is a documented limitation, not a bug.

Shape stored under `codex["edges"]`:

    {"language": "python",
     "imports": {"<rel/posix.py>": ["os", "code_fauna_codex.scan", ...]},
     "calls": [{"file": ..., "caller": ..., "callee": ..., "line": ...}, ...],
     "references": {"<rel/posix.py>": ["name", ...]}}

`references` are bare names USED without being called — a function passed as a
callback, stored in a table, used as a type annotation, listed in `__all__`, or wrapped
by a registering decorator. Only `unused` reads them: without them every callback-style
function (argparse `set_defaults(func=...)`, pytest fixtures, `visit_X = handler`) was
reported as dead code.
"""
from __future__ import annotations

import ast
from pathlib import Path
from typing import NamedTuple

EDGES_LANGUAGE = "python"

# Excluded from `unreferenced_symbols` because their call sites are structurally invisible
# to a static scan: dunders are invoked by the interpreter, `test_*` by the test runner,
# `visit_*`/`generic_visit` by name-based visitor dispatch (`ast.NodeVisitor` and the
# visitor pattern at large), `main` by an entry point.
_UNREFERENCED_EXCLUDED_EXACT = {"main", "generic_visit"}
_UNREFERENCED_EXCLUDED_PREFIXES = ("test_", "visit_")

# Decorators that only reshape a function (descriptor, cache, typing marker) and do NOT
# register it anywhere. Any OTHER decorator (`@app.route`, `@pytest.fixture`,
# `@click.command`, `@register`) is presumed to keep a reference to the function, so the
# function counts as referenced. Compared on the decorator's last dotted segment.
_NON_REGISTERING_DECORATORS = {
    "property", "setter", "getter", "deleter", "staticmethod", "classmethod",
    "cached_property", "abstractmethod", "override", "overload", "wraps", "cache",
    "lru_cache", "total_ordering", "final", "dataclass",
}


class PythonEdges(NamedTuple):
    imports: list[str]
    calls: list[dict]
    references: list[str]


class PythonEdgesByFile(NamedTuple):
    imports: dict[str, list[str]]
    calls: dict[str, list[dict]]
    references: dict[str, list[str]]


def _last_segment(dotted: str) -> str:
    return dotted.rsplit(".", 1)[-1]


def _callee_name(func: ast.expr) -> str | None:
    """Last name of a call target: `foo()` -> "foo", `a.b.foo()` -> "foo".

    Only the last segment is stored, deliberately. Codex symbol names are qualnames
    (`Class.method`, `func`) whose last segment is the bare name, so comparing last
    segments is what makes a call match a symbol WITHOUT full name resolution — which
    would need import graphs, aliases and type inference we refuse to build here.
    Anything with no static name (`f()()`, `d["k"]()`) yields None and is dropped.
    """
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _import_names(node: ast.Import | ast.ImportFrom) -> list[str]:
    """Dotted module names an import statement refers to.

    `import a.b` and `from a.b import c` both record "a.b" — the module, not the member,
    because that is the file-to-file dependency. Relative imports keep their leading dots
    (`from .mod import y` -> ".mod"); `from . import x` has no module part, so the member
    name completes it (-> ".x") rather than degenerating to a bare ".".
    """
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    prefix = "." * node.level
    if node.module:
        return [prefix + node.module]
    return [prefix + alias.name for alias in node.names]


def _decorator_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Call):
        node = node.func
    return _callee_name(node)


def _string_list(node: ast.expr) -> list[str]:
    if isinstance(node, (ast.List, ast.Tuple)):
        return [elt.value for elt in node.elts
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)]
    return []


def parse_python_edges(path: Path, rel: str) -> tuple[list[str], list[dict]]:
    """Imports and calls of one Python file, as (imports, calls).

    Same tolerance as `parse_python_file`: an unparseable file yields no edges instead
    of aborting. `build_codex` does not use this wrapper — it parses each file once and
    hands the tree to `python_edges_from_tree`.
    """
    try:
        tree = ast.parse(path.read_bytes(), filename=str(path))
    except (SyntaxError, ValueError, OSError):
        return [], []
    edges = python_edges_from_tree(tree, rel)
    return edges.imports, edges.calls


def python_edges_from_tree(tree: ast.Module, rel: str) -> PythonEdges:
    """Imports, calls and non-call references of one parsed Python file."""
    imports: set[str] = set()
    # Keyed on the dedup key so the FIRST line seen wins: a name called in a loop or on
    # several branches is one edge, and the codex stays small and byte-stable across rescans.
    calls: dict[tuple[str, str], int] = {}
    references: set[str] = set()
    call_targets: set[int] = set()  # id() of the Name/Attribute node that IS a call's func
    class_stack: list[str] = []
    func_stack: list[str] = []

    class Visitor(ast.NodeVisitor):
        def visit_Import(self, node: ast.Import) -> None:
            imports.update(_import_names(node))
            self.generic_visit(node)

        def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
            imports.update(_import_names(node))
            self.generic_visit(node)

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            class_stack.append(node.name)
            self.generic_visit(node)
            class_stack.pop()

        def _visit_func(self, node) -> None:
            if any(_decorator_name(d) not in _NON_REGISTERING_DECORATORS
                   for d in node.decorator_list):
                references.add(node.name)
            # Qualname built exactly like `parse_python_file` does (class stack only, no
            # enclosing-function prefix), so a `caller` is always literally a codex symbol name.
            func_stack.append(".".join([*class_stack, node.name]))
            self.generic_visit(node)
            func_stack.pop()

        visit_FunctionDef = _visit_func
        visit_AsyncFunctionDef = _visit_func

        def visit_Call(self, node: ast.Call) -> None:
            callee = _callee_name(node.func)
            if callee is not None:
                call_targets.add(id(node.func))
                caller = func_stack[-1] if func_stack else "<module>"
                calls.setdefault((caller, callee), node.lineno)
            self.generic_visit(node)

        def visit_Name(self, node: ast.Name) -> None:
            if isinstance(node.ctx, ast.Load) and id(node) not in call_targets:
                references.add(node.id)

        def visit_Attribute(self, node: ast.Attribute) -> None:
            if isinstance(node.ctx, ast.Load) and id(node) not in call_targets:
                references.add(node.attr)
            self.generic_visit(node)

        def visit_Assign(self, node: ast.Assign) -> None:
            if any(isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets):
                references.update(_string_list(node.value))
            self.generic_visit(node)

    Visitor().visit(tree)

    rows = [{"file": rel, "caller": caller, "callee": callee, "line": line}
            for (caller, callee), line in calls.items()]
    rows.sort(key=lambda row: (row["caller"], row["callee"]))
    return PythonEdges(sorted(imports), rows, sorted(references))


def assemble_edges(imports_by_file: dict[str, list[str]],
                   calls_by_file: dict[str, list[dict]],
                   refs_by_file: dict[str, list[str]] | None = None) -> dict:
    """Merge per-file results into the `codex["edges"]` block, deterministically sorted.

    Sorting on the dedup key (file, caller, callee) — a total order — is what makes two
    scans of an unchanged tree produce byte-identical JSON, which agent loops rely on to
    diff codexes.
    """
    refs_by_file = refs_by_file or {}
    calls: list[dict] = [row for _, rows in sorted(calls_by_file.items()) for row in rows]
    calls.sort(key=lambda row: (row["file"], row["caller"], row["callee"]))
    return {
        "language": EDGES_LANGUAGE,
        "imports": {rel: imports_by_file[rel] for rel in sorted(imports_by_file)},
        "calls": calls,
        "references": {rel: refs_by_file[rel] for rel in sorted(refs_by_file)},
    }


def previous_edges_by_file(previous: dict | None) -> PythonEdgesByFile:
    """Regroup a previous codex's edges per file, so an unchanged file can be reused
    verbatim instead of re-parsed. Mirrors how `build_codex` reuses symbols."""
    edges = (previous or {}).get("edges", {})
    calls_by_file: dict[str, list[dict]] = {}
    for row in edges.get("calls", []):
        calls_by_file.setdefault(row["file"], []).append(row)
    return PythonEdgesByFile(dict(edges.get("imports", {})), calls_by_file,
                             dict(edges.get("references", {})))


def callers_of(codex: dict, name: str) -> list[dict]:
    """Edges whose callee matches `name` (compared against the last dotted segment of `name`)."""
    target = _last_segment(name)
    return [row for row in codex.get("edges", {}).get("calls", []) if row["callee"] == target]


def callees_of(codex: dict, name: str) -> list[dict]:
    """Edges whose caller matches `name` (exact qualname match, or last-segment match)."""
    target = _last_segment(name)
    return [row for row in codex.get("edges", {}).get("calls", [])
            if row["caller"] == name or _last_segment(row["caller"]) == target]


def unreferenced_symbols(codex: dict) -> list[dict]:
    """Python symbols whose name is never called NOR otherwise referenced anywhere.

    A HINT, not a verdict. Static analysis cannot see `getattr`, string-based plugin
    loading, entry points declared in packaging metadata, or any use from a non-Python
    file — so a symbol listed here may well be live. Treat it as a place to look, never
    as proof of dead code.

    Matching is by bare name across the whole codex, so a common name used anywhere
    (`run`, `get`) shields every symbol of that name — false negatives are accepted to
    keep false positives, the costly kind for a deletion hint, low.
    """
    edges = codex.get("edges", {})
    referenced = {row["callee"] for row in edges.get("calls", [])}
    for names in (edges.get("references") or {}).values():
        referenced.update(names)

    out: list[dict] = []
    for section, rows in codex.get("symbols", {}).items():
        for row in rows:
            if row.get("language") != EDGES_LANGUAGE:
                continue
            bare = _last_segment(row["name"])
            if bare.startswith("__") and bare.endswith("__"):
                continue
            if bare.startswith(_UNREFERENCED_EXCLUDED_PREFIXES) or bare in _UNREFERENCED_EXCLUDED_EXACT:
                continue
            if bare in referenced:
                continue
            out.append({"section": section, "name": row["name"],
                        "file": row["file"], "line": row["line"]})

    out.sort(key=lambda row: (row["file"], row["line"]))
    return out
