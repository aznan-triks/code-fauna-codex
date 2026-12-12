"""Mechanical mode: walk a repository and index its code symbols. No network, no API key.

Python files are parsed precisely via `ast`. Every other supported extension is
dispatched through `code_fauna_codex.parsers` (regex fallback, or tree-sitter where
available) — see that package for the per-language backends.

Call/import/reference edges live in `code_fauna_codex.edges` and cover Python only; this
module just wires them into the codex, under the same incremental-hash cache as symbols.
"""
from __future__ import annotations

import ast
import fnmatch
import hashlib
import os
from dataclasses import asdict
from pathlib import Path

from code_fauna_codex.edges import assemble_edges, previous_edges_by_file, python_edges_from_tree
from code_fauna_codex.index_store import CODEX_SCHEMA_VERSION
from code_fauna_codex.parsers import PARSER_MODES, resolve_parser
from code_fauna_codex.parsers.regex_parser import parse_generic_file  # noqa: F401 — re-exported
from code_fauna_codex.symbol import Symbol

IGNORE_FILE = ".codefaunacodexignore"

DEFAULT_IGNORE_DIRS = {
    ".git", "node_modules", "__pycache__", ".venv", "venv", "env",
    "dist", "build", ".mypy_cache", ".pytest_cache", ".ruff_cache",
    "target", ".next", ".idea", ".vscode", "vendor", ".claude",
}

SUPPORTED_EXTENSIONS = {".py", ".js", ".jsx", ".ts", ".tsx", ".go", ".rs"}


def should_ignore(rel_posix: str, ignore_globs: list[str]) -> bool:
    parts = rel_posix.split("/")
    if any(part in DEFAULT_IGNORE_DIRS for part in parts[:-1]):
        return True
    return any(fnmatch.fnmatch(rel_posix, glob) for glob in ignore_globs)


def read_ignore_file(root: Path) -> list[str]:
    """Globs declared in `<root>/.codefaunacodexignore` — one per line, `#` comments and blank
    lines skipped, each matched exactly like an `--ignore` glob.

    Always a UNION with `--ignore`, never a replacement: a repo-wide file must not be able
    to silently re-include what a caller explicitly excluded on the command line.
    A missing file is a no-op, not an error — most repos will not have one.
    """
    path = root / IGNORE_FILE
    if not path.exists():
        return []
    globs = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            globs.append(line)
    return globs


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _iter_files(root: Path, ignore_globs: list[str]):
    """Supported files under `root`, in a deterministic (sorted) order.

    `os.walk` with in-place pruning, NOT `rglob("*")`: an ignored directory
    (node_modules, .git, .venv...) is never descended into at all. `rglob` enumerated
    every file inside them and filtered afterwards — on a real JS repo, hundreds of
    thousands of paths sorted in memory to keep a few hundred. Symlinked directories are
    not followed (os.walk default), so a link cycle cannot hang the scan.
    """
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in DEFAULT_IGNORE_DIRS)
        base = Path(dirpath)
        for filename in sorted(filenames):
            path = base / filename
            if path.suffix not in SUPPORTED_EXTENSIONS or not path.is_file():
                continue
            rel = path.relative_to(root).as_posix()
            if should_ignore(rel, ignore_globs):
                continue
            yield path, rel


def _function_signature(node, qualname: str) -> str:
    """Full parameter list as written — annotations, defaults, `*args`, keyword-only,
    `**kwargs`, the `/` marker — plus the return annotation. Bare names (the old output)
    hid exactly what a caller needs to call the function correctly."""
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    returns = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
    return f"{prefix} {qualname}({ast.unparse(node.args)}){returns}"


def _class_signature(node: ast.ClassDef) -> str:
    bases = [ast.unparse(b) for b in node.bases] + [ast.unparse(k) for k in node.keywords]
    return f"class {node.name}({', '.join(bases)})" if bases else f"class {node.name}"


def parse_python_tree(path: Path) -> ast.Module:
    """Parse one Python file from its BYTES, so the interpreter's own rules pick the
    encoding: a UTF-8 BOM (common on Windows) and a `# -*- coding: ... -*-` cookie both
    work. Decoding to str first made every BOM file a SyntaxError — silently 0 symbols.

    Raises SyntaxError / ValueError / OSError; the caller decides how loud to be.
    """
    return ast.parse(path.read_bytes(), filename=str(path))


PYTHON_PARSE_ERRORS = (SyntaxError, ValueError, OSError)


def parse_python_file(path: Path, rel: str) -> list[Symbol]:
    """Symbols of one Python file; [] if it cannot be parsed. `build_codex` does not use
    this wrapper — it records WHY a file failed instead of dropping it silently."""
    try:
        tree = parse_python_tree(path)
    except PYTHON_PARSE_ERRORS:
        return []
    return python_symbols_from_tree(tree, rel)


def python_symbols_from_tree(tree: ast.Module, rel: str) -> list[Symbol]:
    out: list[Symbol] = []
    class_stack: list[str] = []

    class Visitor(ast.NodeVisitor):
        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            out.append(Symbol(
                section="python_classes", name=".".join([*class_stack, node.name]),
                file=rel, line=node.lineno, signature=_class_signature(node),
                docstring=ast.get_docstring(node) or "", language="python", parser="ast",
            ))
            class_stack.append(node.name)
            self.generic_visit(node)
            class_stack.pop()

        def _visit_func(self, node) -> None:
            qualname = ".".join([*class_stack, node.name])
            out.append(Symbol(
                section="python_methods" if class_stack else "python_functions",
                name=qualname, file=rel, line=node.lineno,
                signature=_function_signature(node, qualname),
                docstring=ast.get_docstring(node) or "", language="python", parser="ast",
            ))
            self.generic_visit(node)

        visit_FunctionDef = _visit_func
        visit_AsyncFunctionDef = _visit_func

    Visitor().visit(tree)
    return out


def _describe_parse_error(exc: Exception) -> str:
    if isinstance(exc, SyntaxError):
        return f"SyntaxError: {exc.msg} (line {exc.lineno})"
    return f"{type(exc).__name__}: {exc}"


def build_codex(root: Path, ignore_globs: list[str] | None = None,
                previous: dict | None = None, parser_mode: str = "auto") -> dict:
    if parser_mode not in PARSER_MODES:
        raise ValueError(f"Unknown parser mode '{parser_mode}'. Available: {', '.join(PARSER_MODES)}")

    # The incremental cache is trusted only if written under THIS schema: rows reused
    # verbatim from an older codex lack every field added since (e.g. schema 2's
    # `parser`), while the file being written would claim the new schema.
    if (previous or {}).get("schema_version") != CODEX_SCHEMA_VERSION:
        previous = None

    ignore_globs = [*(ignore_globs or []), *read_ignore_file(root)]
    prev_files: dict = (previous or {}).get("files", {})
    prev_errors: dict = (previous or {}).get("parse_errors", {})
    prev_symbols_by_file: dict[str, list[dict]] = {}
    for section, rows in (previous or {}).get("symbols", {}).items():
        for row in rows:
            prev_symbols_by_file.setdefault(row["file"], []).append({**row, "section": section})
    prev_edges = previous_edges_by_file(previous)

    files: dict[str, str] = {}
    parse_errors: dict[str, str] = {}
    symbols_by_section: dict[str, list[dict]] = {}
    imports_by_file: dict[str, list[str]] = {}
    calls_by_file: dict[str, list[dict]] = {}
    refs_by_file: dict[str, list[str]] = {}

    for path, rel in _iter_files(root, ignore_globs):
        digest = file_hash(path)
        files[rel] = digest
        is_python = path.suffix == ".py"
        imports: list[str] = []
        calls: list[dict] = []
        refs: list[str] = []

        if prev_files.get(rel) == digest:
            # Unchanged file: never re-parsed. Its stored rows/edges are already deduped
            # and sorted, so reusing them verbatim keeps codex.json byte-stable.
            rows = prev_symbols_by_file.get(rel, [])
            if rel in prev_errors:
                parse_errors[rel] = prev_errors[rel]
            if is_python:
                imports = prev_edges.imports.get(rel, [])
                calls = prev_edges.calls.get(rel, [])
                refs = prev_edges.references.get(rel, [])
        elif is_python:
            try:
                tree = parse_python_tree(path)  # one parse, shared by symbols and edges
            except PYTHON_PARSE_ERRORS as exc:
                parse_errors[rel] = _describe_parse_error(exc)
                rows = []
            else:
                rows = [asdict(s) for s in python_symbols_from_tree(tree, rel)]
                imports, calls, refs = python_edges_from_tree(tree, rel)
        else:
            parser = resolve_parser(path.suffix, parser_mode)
            rows = [asdict(s) for s in parser.parse(path, rel)] if parser else []

        if imports:
            imports_by_file[rel] = imports
        if calls:
            calls_by_file[rel] = calls
        if refs:
            refs_by_file[rel] = refs

        for row in rows:
            symbols_by_section.setdefault(row["section"], []).append(
                {k: v for k, v in row.items() if k != "section"}
            )

    return {"root": str(root), "schema_version": CODEX_SCHEMA_VERSION, "files": files,
            "parse_errors": parse_errors,
            "symbols": symbols_by_section,
            "edges": assemble_edges(imports_by_file, calls_by_file, refs_by_file)}
