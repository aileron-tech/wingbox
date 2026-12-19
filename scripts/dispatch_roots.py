"""Configurable service-locator / context-object dispatch resolution (`dispatch_roots`).

Many TypeScript, JavaScript, Python, Ruby, Go, and PHP codebases route calls through
a shared context or service-locator object rather than direct module imports, e.g.:

    ctx.fns.appendMessage(chatId, msg)
    this.services.billing.charge(invoice)
    ctx.fns["appendMessage"](chatId, msg)

Because static import graphs only see the wiring point (or dynamic registry), queries like
`wingbox impact`, `wingbox rdeps`, `wingbox usages`, and `wingbox gate` would otherwise
report zero callers for the dispatched function.

When `.wingbox/config.yaml` declares `dispatch_roots` (for example `dispatch_roots: ["ctx.fns"]`),
this module performs a fast, offline, language-agnostic scan over the parsed source files,
strips comments and unrelated string literals while preserving exact line/column offsets,
matches `<root>.<symbol>` and `<root>["<symbol>"]` call/reference sites against exported
definitions, and emits:
  - `CALLS` edges (`:registry` + `:lines`) for `impact`, `rdeps`, `flow`, `analyze`, `gate`
  - `(line, col, def_module_id, symbol_name, kind)` use tuples for `usages` with exact `file:line:col`

Zero overhead when `dispatch_roots` is omitted (default).
"""
from __future__ import annotations

import hashlib
import os
import re
from typing import Any, Mapping, Optional, Sequence

try:
    import yaml  # type: ignore
except ImportError:  # pragma: no cover
    yaml = None  # type: ignore

CONFIG_RELATIVE_PATH = os.path.join(".wingbox", "config.yaml")

# A valid dispatch root is one or more dot-separated identifiers (e.g. `ctx.fns`, `this.services`).
_DISPATCH_ROOT_RE = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*(?:\.[A-Za-z_$][A-Za-z0-9_$]*)*$")

# Skip ultra-ambiguous names defined in too many unrelated modules to prevent false edges.
MAX_AMBIGUOUS_DEFS = 3

# Single-pass tokenizer to blank comments and strings while preserving newlines & column offsets.
_COMMENT_OR_STRING_RE = re.compile(
    r"//[^\n]*"
    r"|/\*[\s\S]*?\*/"
    r"|#[^\n]*"
    r"|\"(?:\\.|[^\"\\\n])*\""
    r"|'(?:\\.|[^'\\\n])*'"
    r"|`(?:\\.|[^`\\])*`"
)

_HASH_COMMENT_LANGS = frozenset({"python", "ruby", "php"})
_SLASH_COMMENT_LANGS = frozenset(
    {"typescript", "javascript", "tsx", "jsx", "ts", "js", "java", "go", "rust", "csharp", "cpp", "c", "php", "dart"}
)


def validate_dispatch_roots(raw: Any) -> tuple[Optional[tuple[str, ...]], Optional[str]]:
    """Validate `dispatch_roots` from `.wingbox/config.yaml`.

    Returns `(roots, None)` on success or `(None, error_message)` on invalid input.
    """
    if raw is None:
        return (), None
    if not isinstance(raw, list):
        return None, "`dispatch_roots` must be a list of dotted identifier strings (e.g. `['ctx.fns']`)"
    cleaned: list[str] = []
    seen: set[str] = set()
    for idx, item in enumerate(raw):
        if not isinstance(item, str) or not item.strip():
            return None, f"`dispatch_roots[{idx}]` must be a non-empty dotted identifier string"
        text = item.strip()
        if not _DISPATCH_ROOT_RE.match(text):
            return (
                None,
                f"`dispatch_roots[{idx}]` ({text!r}) must be a dotted identifier path like `ctx.fns` or `this.services`",
            )
        if text not in seen:
            seen.add(text)
            cleaned.append(text)
    return tuple(cleaned), None


def load_dispatch_roots(root: str) -> tuple[str, ...]:
    """Read `dispatch_roots` from `<root>/.wingbox/config.yaml`; returns `()` if absent or unreadable."""
    config_path = os.path.join(root, CONFIG_RELATIVE_PATH)
    if not os.path.isfile(config_path) or yaml is None:
        return ()
    try:
        with open(config_path, "r", encoding="utf-8") as handle:
            data = yaml.safe_load(handle)
    except (OSError, Exception):
        return ()
    if not isinstance(data, dict):
        return ()
    raw = data.get("dispatch_roots")
    if raw is None:
        return ()
    roots, err = validate_dispatch_roots(raw)
    return () if err is not None or roots is None else roots


def dispatch_roots_digest(roots: Sequence[str]) -> str:
    """Stable short digest of configured `dispatch_roots` (empty string when unconfigured)."""
    if not roots:
        return ""
    payload = "dispatch_roots:" + "\0".join(sorted(roots))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _blank_preserving_newlines(text: str) -> str:
    return "".join("\n" if ch == "\n" else " " for ch in text)


def _strip_comments_and_strings(content: str, language: str = "") -> str:
    """Replace comments and non-bracket string literals with spaces while preserving exact line/col offsets.

    Bracketed property strings directly after `[` (like `ctx.fns["appendMessage"]`) are kept intact
    so bracket dispatch calls remain matchable, while standalone strings and comments are blanked.
    """
    lang = language.lower()
    use_hash = (not lang) or (lang in _HASH_COMMENT_LANGS)
    use_slash = (not lang) or (lang in _SLASH_COMMENT_LANGS)

    def _replace(match: re.Match[str]) -> str:
        tok = match.group(0)
        if tok.startswith("#"):
            return _blank_preserving_newlines(tok) if use_hash else tok
        if tok.startswith("//") or tok.startswith("/*"):
            return _blank_preserving_newlines(tok) if use_slash else tok
        # String literal: keep if immediately preceded by `[` (optional spaces) so `root["sym"]` matches.
        start = match.start()
        idx = start - 1
        while idx >= 0 and content[idx] in " \t":
            idx -= 1
        if idx >= 0 and content[idx] == "[":
            return tok
        return _blank_preserving_newlines(tok)

    return _COMMENT_OR_STRING_RE.sub(_replace, content)


def _compile_dispatch_pattern(roots: Sequence[str]) -> re.Pattern[str]:
    """Compile a combined dot + bracket dispatch matcher for the given roots."""
    # Sort longest-first so `ctx.fns.extra` matches before `ctx.fns`.
    escaped_roots = "|".join(
        r"\s*\.\s*".join(re.escape(seg) for seg in root.split("."))
        for root in sorted(set(roots), key=len, reverse=True)
    )
    pattern = (
        r"(?<![A-Za-z0-9_$.])"
        rf"(?:{escaped_roots})"
        r"(?:"
        r"\s*(?:\?\.|\.)\s*(?P<dot_sym>[A-Za-z_$][A-Za-z0-9_$]*)"
        r"|"
        r"\s*(?:\?\.)?\[\s*(?P<quote>['\"])(?P<br_sym>[A-Za-z_$][A-Za-z0-9_$]*)(?P=quote)\s*\]"
        r")"
        r"\s*(?P<paren>\(?)?"
    )
    return re.compile(pattern)


def _line_starts(content: str) -> list[int]:
    starts = [0]
    pos = content.find("\n")
    while pos != -1:
        starts.append(pos + 1)
        pos = content.find("\n", pos + 1)
    return starts


def _offset_to_line_col(starts: Sequence[int], offset: int) -> tuple[int, int]:
    """Convert 0-based char offset to 1-based (line, column)."""
    lo, hi = 0, len(starts) - 1
    while lo <= hi:
        mid = (lo + hi) // 2
        if starts[mid] <= offset:
            lo = mid + 1
        else:
            hi = mid - 1
    line_idx = max(0, hi)
    return line_idx + 1, (offset - starts[line_idx]) + 1


def scan_dispatch_sites(
    content: str,
    roots: Sequence[str],
    language: str = "",
    pattern: Optional[re.Pattern[str]] = None,
) -> list[tuple[int, int, str, str]]:
    """Return `(line, col, symbol_name, kind)` for every `<root>.<sym>` / `<root>['<sym>']` site.

    `line` and `col` are 1-based pointing at the start of `<sym>`. `kind` is `"call"` when followed
    by `(` and `"reference"` otherwise.
    """
    if not roots or not content:
        return []
    # Fast substring pre-filter on the last segment of each root (avoids regex work on files with no root).
    last_segments = tuple({r.rsplit(".", 1)[-1] for r in roots})
    if not any(seg in content for seg in last_segments):
        return []

    scrubbed = _strip_comments_and_strings(content, language)
    compiled = pattern if pattern is not None else _compile_dispatch_pattern(roots)
    starts = _line_starts(scrubbed)
    sites: list[tuple[int, int, str, str]] = []
    for match in compiled.finditer(scrubbed):
        sym = match.group("dot_sym") or match.group("br_sym")
        if not sym:
            continue
        sym_start = match.start("dot_sym") if match.group("dot_sym") else match.start("br_sym")
        line, col = _offset_to_line_col(starts, sym_start)
        kind = "call" if match.group("paren") == "(" else "reference"
        sites.append((line, col, sym, kind))
    return sites


def build_symbol_index(
    id_to_result: Mapping[str, Any],
    max_ambiguous_defs: int = MAX_AMBIGUOUS_DEFS,
) -> dict[str, tuple[str, ...]]:
    """Map exported/top-level symbol name -> defining module IDs (filtered by ambiguity cap)."""
    exported_defs: dict[str, set[str]] = {}
    fallback_defs: dict[str, set[str]] = {}

    for node_id, result in id_to_result.items():
        exp_names = getattr(result, "exported_names", None) or ()
        entities = getattr(result, "entities", None) or ()
        entity_names = {
            str(ent["name"])
            for ent in entities
            if isinstance(ent, Mapping)
            and ent.get("name")
            and ent.get("kind") in ("function", "class", "variable", "method")
            and "." not in str(ent["name"])
        }
        if exp_names:
            for name in exp_names:
                if name and isinstance(name, str) and "." not in name:
                    exported_defs.setdefault(name, set()).add(node_id)
        for name in entity_names:
            if not name.startswith("_"):
                fallback_defs.setdefault(name, set()).add(node_id)

    index: dict[str, tuple[str, ...]] = {}
    all_names = set(exported_defs) | set(fallback_defs)
    for name in all_names:
        # Prefer explicit exports when available; fall back to top-level entities (e.g. Python/Go).
        defs = exported_defs.get(name) or fallback_defs.get(name) or set()
        if 1 <= len(defs) <= max_ambiguous_defs:
            index[name] = tuple(sorted(defs))
    return index


def dispatch_uses_for_modules(
    root: str,
    id_to_result: Mapping[str, Any],
    target_node_ids: Optional[Sequence[str]] = None,
    dispatch_roots: Optional[Sequence[str]] = None,
) -> dict[str, list[tuple[int, int, str, str, str]]]:
    """Compute `(line, col, def_module_id, symbol_name, kind)` uses for selected modules."""
    roots = tuple(dispatch_roots) if dispatch_roots is not None else load_dispatch_roots(root)
    if not roots:
        return {}
    sym_index = build_symbol_index(id_to_result)
    if not sym_index:
        return {}
    pattern = _compile_dispatch_pattern(roots)
    chosen = list(target_node_ids) if target_node_ids is not None else list(id_to_result.keys())
    out: dict[str, list[tuple[int, int, str, str, str]]] = {}

    for caller_id in chosen:
        result = id_to_result.get(caller_id)
        if result is None:
            continue
        try:
            with open(result.path, "r", encoding="utf-8", errors="replace") as handle:
                content = handle.read()
        except OSError:
            continue
        sites = scan_dispatch_sites(content, roots, getattr(result, "language", ""), pattern)
        if not sites:
            continue
        caller_uses: list[tuple[int, int, str, str, str]] = []
        for line, col, sym, kind in sites:
            targets = sym_index.get(sym)
            if not targets:
                continue
            for def_id in targets:
                if def_id == caller_id:
                    continue
                caller_uses.append((line, col, def_id, sym, kind))
        if caller_uses:
            out[caller_id] = caller_uses
    return out


def enrich_with_dispatch_roots(
    root: str,
    results: Sequence[Any],
    nodes: list[dict],
    edges: list[dict],
    dispatch_roots: Optional[Sequence[str]] = None,
    path_to_id: Optional[Mapping[str, str]] = None,
) -> tuple[list[dict], list[dict], int]:
    """Enrich built `nodes` (uses) and `edges` (CALLS) with resolved `dispatch_roots` call sites.

    Returns `(nodes, edges, added_edge_count)`. Fast no-op when `dispatch_roots` is empty.
    """
    roots = tuple(dispatch_roots) if dispatch_roots is not None else load_dispatch_roots(root)
    if not roots:
        return nodes, edges, 0

    node_by_id = {n["id"]: n for n in nodes}
    known_path_map: dict[str, str] = dict(path_to_id) if path_to_id else {}
    for n in nodes:
        if n.get("path"):
            known_path_map.setdefault(n["path"], n["id"])
    id_to_result: dict[str, Any] = {}
    for res in results:
        nid = known_path_map.get(res.path)
        if nid is None:
            rel = os.path.relpath(res.path, root).replace(os.sep, "/")
            if rel in node_by_id:
                nid = rel
            else:
                stem = os.path.splitext(rel)[0]
                if stem in node_by_id:
                    nid = stem
        if nid is not None and nid in node_by_id:
            id_to_result[nid] = res

    if not id_to_result:
        return nodes, edges, 0

    uses_by_caller = dispatch_uses_for_modules(root, id_to_result, None, roots)
    if not uses_by_caller:
        return nodes, edges, 0

    existing_calls: dict[tuple[str, str], dict] = {}
    for edge in edges:
        if edge.get("type") == "CALLS":
            existing_calls[(edge["source"], edge["target"])] = edge

    new_edges: list[dict] = []
    for caller_id, sites in uses_by_caller.items():
        node = node_by_id.get(caller_id)
        if node is not None:
            existing_uses = list(node.get("uses", []))
            seen_uses = {(u[0], u[1], u[2], u[3]) for u in existing_uses}
            for item in sites:
                key4 = (item[0], item[1], item[2], item[3])
                if key4 not in seen_uses:
                    seen_uses.add(key4)
                    existing_uses.append(item)
            node["uses"] = existing_uses

        lines_by_target: dict[str, set[int]] = {}
        for line, _col, def_id, sym, _kind in sites:
            target = f"{def_id}::{sym}"
            lines_by_target.setdefault(target, set()).add(line)

        for target, line_nums in sorted(lines_by_target.items()):
            sorted_lines = sorted(line_nums)
            edge_key = (caller_id, target)
            if edge_key in existing_calls:
                prev = set(existing_calls[edge_key].get("from_lines", []))
                existing_calls[edge_key]["from_lines"] = sorted(prev | line_nums)
                existing_calls[edge_key]["registry"] = True
            else:
                edge_dict: dict[str, Any] = {
                    "source": caller_id,
                    "target": target,
                    "type": "CALLS",
                    "from_lines": sorted_lines,
                    "registry": True,
                }
                existing_calls[edge_key] = edge_dict
                new_edges.append(edge_dict)

    if new_edges:
        edges = edges + new_edges
    return nodes, edges, len(new_edges)
