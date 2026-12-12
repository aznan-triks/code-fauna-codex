"""JSON read/write helpers shared by the mechanical codex and the semantic index.

Also owns `CODEX_SCHEMA_VERSION` — the format contract of `codex.json`. Every reader
(`find`, `section`, `deps`, `embed`, `status`, `diff`) checks it before trusting the
file, so a future format change fails loud instead of being silently misread.
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Final

# Bumped only when the on-disk codex layout changes in a way an older/newer reader
# would misread. Codexes written before this field existed report version 0.
# 2 (2026-09-22): every symbol row gained a required "parser" field (ast/treesitter/
# regex provenance) — an older reader would not know to expect it, and a codex from
# before this bump has no value to put there, so re-scanning is required rather than
# defaulting it silently.
# 3 (2026-09-26): `edges.references` (non-call name uses, read by `unused`) and top-level
# `parse_errors` added; Python signatures now carry annotations/defaults. A schema-2
# codex has no references, so `unused` would silently regress to its old false positives.
CODEX_SCHEMA_VERSION: Final = 3


class CorruptFileError(ValueError):
    """A codex/index file exists but cannot be read as a JSON object."""


def load_json(path: Path, default: dict) -> dict:
    """`default` for a MISSING file only. A file that exists but is unreadable or not a
    JSON object raises CorruptFileError — Fail Fast: it used to come back as `default`,
    so a truncated semantic index read as "empty" and the next `embed` silently re-paid
    for every vector, and a truncated codex read as "schema 0, re-run scan"."""
    if not path.exists():
        return default
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError, OSError) as exc:
        raise CorruptFileError(f"Cannot read {path}: {exc} — delete it and rebuild it "
                               f"(`code-fauna-codex scan` / `embed`).") from exc
    if not isinstance(data, dict):
        raise CorruptFileError(f"Cannot read {path}: top-level {type(data).__name__}, "
                               f"expected a JSON object.")
    return data


def save_json(path: Path, data: dict, compact: bool = False) -> None:
    """Atomic write: serialize to a sibling temp file, then `os.replace` it over `path`.
    An interrupted write (Ctrl-C, crash, full disk) leaves the previous file intact
    instead of a truncated one.

    `compact` drops indentation — for the semantic index, whose vectors made the
    indented file several times larger for no human benefit. The codex stays indented:
    people read and diff it.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    text = (json.dumps(data, ensure_ascii=False, separators=(",", ":")) if compact
            else json.dumps(data, indent=2, ensure_ascii=False))
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def codex_schema_error(codex: dict, path: Path) -> str | None:
    """Return an actionable message if `codex` was written by an incompatible version,
    else None. Fail Fast: a reader calls this before using the codex, never after.

    A missing `schema_version` (version 0) means a codex written before the field
    existed — readable in principle, but it predates every field added since, so it
    is refused with a `scan` instruction rather than half-trusted.
    """
    found = int(codex.get("schema_version") or 0)
    if found == CODEX_SCHEMA_VERSION:
        return None
    if found > CODEX_SCHEMA_VERSION:
        return (f"Codex {path} was written by a newer code-fauna-codex (schema {found} > "
                f"{CODEX_SCHEMA_VERSION}) — upgrade code-fauna-codex, or re-run `code-fauna-codex scan`.")
    return (f"Codex {path} uses schema {found}, this code-fauna-codex expects "
            f"{CODEX_SCHEMA_VERSION} — re-run `code-fauna-codex scan` to rebuild it.")
