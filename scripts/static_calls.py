"""Zero-LSP static function-to-function call graph and minimal dependency slice.

Computes function-level callers (`caller_mod::caller_fn @ file:line:col -> target`),
outgoing callees, and self-contained dependency slices directly from the Wingbox
code graph (`uses`, `entities`, `calls`, `imports`, and `dispatch_roots`) without
requiring a language server.

Supports all Wingbox languages (TypeScript/JavaScript, Python, Rust, Go, Java,
C#, C/C++, Ruby, PHP, Dart, Pascal, etc.) in milliseconds offline.
"""
from __future__ import annotations

import json
import os
import re
from collections import deque
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Sequence

if __package__:
    from . import code_graph_search as _cgs
    from . import dispatch_roots as _dispatch_roots
else:
    import code_graph_search as _cgs  # type: ignore[no-redef]
    import dispatch_roots as _dispatch_roots  # type: ignore[no-redef]


_INDENT_LANGS = frozenset({"py", "python", "rb", "ruby"})
_CALLABLE_KINDS = frozenset({"fn", "func", "function", "method"})
_IDENT_RE = re.compile(r"\b([A-Za-z_$][A-Za-z0-9_$]*)\s*\(")
_DEFAULT_EXPORT_FN_RE = re.compile(
    r"^\s*export\s+default\s+(?:async\s+)?(?:function\b|(?:\([^)]*\)|[A-Za-z_$][A-Za-z0-9_$]*)\s*=>)"
)


@dataclass(frozen=True)
class EntitySpan:
    """Resolved 1-based line span of a graph entity inside its source file."""

    module: str
    name: str
    kind: str
    start_line: int
    end_line: int
    file: str
    lang: str
    exported: bool

    @property
    def qualified(self) -> str:
        return f"{self.module}::{self.name}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "qualified": self.qualified,
            "module": self.module,
            "name": self.name,
            "kind": self.kind,
            "file": self.file,
            "line": self.start_line,
            "end_line": self.end_line,
            "lang": self.lang,
            "exported": self.exported,
        }


@dataclass(frozen=True)
class CallSite:
    """One resolved function-level call/use site with exact file:line:col."""

    caller_qualified: str
    caller_module: str
    caller_fn: str
    target_qualified: str
    file: str
    line: int
    col: int
    depth: int
    via: str  # "static" | "registry" | "lsp" | "same-file"
    kind: str  # "call" | "reference" | "construct" | ...
    snippet: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "caller_qualified": self.caller_qualified,
            "caller_module": self.caller_module,
            "caller_fn": self.caller_fn,
            "target_qualified": self.target_qualified,
            "file": self.file,
            "line": self.line,
            "col": self.col,
            "depth": self.depth,
            "via": self.via,
            "kind": self.kind,
            "snippet": self.snippet,
        }


@dataclass(frozen=True)
class CallersResult:
    """Result of `wingbox callers <target>`."""

    query: str
    max_depth: int
    targets: tuple[EntitySpan, ...]
    callers: tuple[CallSite, ...]

    def to_dict(self) -> dict[str, Any]:
        direct = sum(1 for c in self.callers if c.depth == 1)
        unique_files = len({c.file for c in self.callers if c.file})
        unique_fns = len({c.caller_qualified for c in self.callers})
        return {
            "query": self.query,
            "max_depth": self.max_depth,
            "targets": [t.to_dict() for t in self.targets],
            "callers": [c.to_dict() for c in self.callers],
            "summary": {
                "target_count": len(self.targets),
                "total_callers": len(self.callers),
                "direct_callers": direct,
                "unique_files": unique_files,
                "unique_functions": unique_fns,
            },
        }


@dataclass(frozen=True)
class SliceResult:
    """Minimal self-contained dependency slice for a symbol (`wingbox slice`)."""

    query: str
    targets: tuple[EntitySpan, ...]
    source_blocks: tuple[dict[str, Any], ...]
    callers: tuple[CallSite, ...]
    callees: tuple[CallSite, ...]
    dependencies: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "query": self.query,
            "targets": [t.to_dict() for t in self.targets],
            "source_blocks": list(self.source_blocks),
            "callers": [c.to_dict() for c in self.callers],
            "callees": [c.to_dict() for c in self.callees],
            "dependencies": list(self.dependencies),
            "summary": {
                "target_count": len(self.targets),
                "caller_count": len(self.callers),
                "callee_count": len(self.callees),
                "dependency_count": len(self.dependencies),
            },
        }


def _read_lines_cached(path: str, cache: dict[str, Optional[list[str]]]) -> Optional[list[str]]:
    if path in cache:
        return cache[path]
    if not path or not os.path.isfile(path):
        cache[path] = None
        return None
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            lines = handle.read().splitlines()
    except OSError:
        cache[path] = None
        return None
    cache[path] = lines
    return lines


def _rel_file(abs_or_rel: str, root: str) -> str:
    if not abs_or_rel:
        return ""
    if os.path.isabs(abs_or_rel):
        try:
            rel = os.path.relpath(abs_or_rel, root)
        except ValueError:
            rel = abs_or_rel
    else:
        rel = abs_or_rel
    return rel.replace(os.sep, "/")


def _abs_file(g: _cgs.CodeGraph, root: str, module_id: str) -> str:
    raw = g.module_to_file(module_id)
    if not raw:
        return ""
    if os.path.isabs(raw):
        return raw
    return os.path.normpath(os.path.join(root, raw))


def infer_entity_end_line(
    lines: Sequence[str],
    start_line: int,
    lang: str,
    next_sibling_line: int,
    stripped_lines: Optional[Sequence[str]] = None,
) -> int:
    """Infer 1-based inclusive end line of an entity starting at `start_line`."""
    total = len(lines)
    if total == 0 or start_line < 1 or start_line > total:
        return max(start_line, 1)

    lang_l = lang.lower()
    if lang_l in _INDENT_LANGS:
        header = lines[start_line - 1]
        base_indent = len(header) - len(header.lstrip(" \t"))
        end = start_line
        saw_body = False
        idx = start_line
        while idx < total:
            raw = lines[idx]
            stripped = raw.strip()
            if not stripped or stripped.startswith("#"):
                idx += 1
                continue
            indent = len(raw) - len(raw.lstrip(" \t"))
            if indent > base_indent:
                saw_body = True
                end = idx + 1
                idx += 1
                continue
            # Ruby `end` at same indent closes block
            if lang_l in ("rb", "ruby") and stripped == "end":
                return idx + 1
            if saw_body or idx + 1 >= next_sibling_line:
                break
            # Multi-line signature continuation before `:`
            if stripped.endswith(":") or stripped.startswith(")") or stripped.startswith("->"):
                end = idx + 1
                idx += 1
                continue
            break
        return end

    # Brace-delimited languages (TS/JS/Rust/Go/Java/C#/C/C++/PHP/Dart)
    # Wait until parameter list `(...)` and any TypeScript return-type object `Promise<{...}>`
    # finish before counting `{ ... }` as the function body.
    body_depth = 0
    opened = False
    paren_depth = 0
    angle_depth = 0
    type_brace_depth = 0
    saw_paren_close = False
    limit = min(total, max(start_line + 1500, next_sibling_line + 1))
    if stripped_lines is not None:
        chunk_lines = stripped_lines[start_line - 1 : limit]
    else:
        stripped_text = _dispatch_roots._strip_comments_and_strings(
            "\n".join(lines[start_line - 1 : limit]), language=lang_l
        )
        chunk_lines = stripped_text.splitlines()
    prev_non_ws = ""
    for offset, line_text in enumerate(chunk_lines):
        for ch in line_text:
            if not opened:
                if ch == "(":
                    paren_depth += 1
                elif ch == ")":
                    if paren_depth > 0:
                        paren_depth -= 1
                        if paren_depth == 0:
                            saw_paren_close = True
                elif ch == "<" and paren_depth == 0 and saw_paren_close:
                    angle_depth += 1
                elif ch == ">" and angle_depth > 0:
                    angle_depth -= 1
                elif ch == "{":
                    if paren_depth > 0 or angle_depth > 0 or prev_non_ws in (":", "|", "&", ","):
                        type_brace_depth += 1
                    elif type_brace_depth > 0:
                        type_brace_depth += 1
                    else:
                        body_depth = 1
                        opened = True
                elif ch == "}":
                    if type_brace_depth > 0:
                        type_brace_depth -= 1
            else:
                if ch == "{":
                    body_depth += 1
                elif ch == "}":
                    body_depth -= 1
                    if body_depth <= 0:
                        return start_line + offset
            if not ch.isspace():
                prev_non_ws = ch
        if (
            not opened
            and paren_depth == 0
            and type_brace_depth == 0
            and offset >= 3
            and (";" in line_text or (next_sibling_line > start_line and start_line + offset + 1 >= next_sibling_line))
        ):
            return start_line + offset

    if next_sibling_line > start_line:
        return min(total, next_sibling_line - 1)
    return start_line


def compute_module_spans_from_data(
    module_id: str,
    rel_path: str,
    lang: str,
    lines: Sequence[str],
    entities: Sequence[tuple[str, str, int]],
    exports_set: frozenset[str] | set[str],
    stripped_lines: Optional[Sequence[str]] = None,
    ends: Optional[Mapping[tuple[str, int], int]] = None,
) -> tuple[EntitySpan, ...]:
    """Pure entity span computation from already-loaded lines and `(name, kind, line)` tuples."""
    sorted_entities = sorted(entities, key=lambda e: (e[2], e[0]))
    stem = module_id.rsplit("/", 1)[-1]
    spans: list[EntitySpan] = []
    entity_lines = {e[2] for e in sorted_entities}
    if stripped_lines is None and lines and lang.lower() not in _INDENT_LANGS:
        stripped_lines = _dispatch_roots._strip_comments_and_strings(
            "\n".join(lines), language=lang
        ).splitlines()
    for idx, (ename, ekind, eline) in enumerate(sorted_entities):
        next_line = sorted_entities[idx + 1][2] if idx + 1 < len(sorted_entities) else (len(lines) + 1)
        end_line = (ends and ends.get((ename, eline))) or (
            infer_entity_end_line(lines, eline, lang, next_line, stripped_lines=stripped_lines)
            if lines
            else eline
        )
        spans.append(
            EntitySpan(
                module=module_id,
                name=ename,
                kind=ekind,
                start_line=eline,
                end_line=max(eline, end_line),
                file=rel_path,
                lang=lang,
                exported=(ename in exports_set),
            )
        )

    # Synthesize a callable span for anonymous `export default [async] function (...)` handlers
    if lines and stem and not any(s.name == stem for s in spans):
        for line_no, raw_line in enumerate(lines, start=1):
            if line_no in entity_lines:
                continue
            if _DEFAULT_EXPORT_FN_RE.match(raw_line):
                next_line = min((e[2] for e in sorted_entities if e[2] > line_no), default=len(lines) + 1)
                end_line = infer_entity_end_line(
                    lines, line_no, lang, next_line, stripped_lines=stripped_lines
                )
                spans.append(
                    EntitySpan(
                        module=module_id,
                        name=stem,
                        kind="fn",
                        start_line=line_no,
                        end_line=max(line_no, end_line),
                        file=rel_path,
                        lang=lang,
                        exported=True,
                    )
                )
                break

    spans.sort(key=lambda s: (s.start_line, s.name))
    return tuple(spans)


def compute_module_spans(
    g: _cgs.CodeGraph,
    root: str,
    module_id: str,
    file_cache: dict[str, Optional[list[str]]],
    span_cache: dict[str, tuple[EntitySpan, ...]],
) -> tuple[EntitySpan, ...]:
    """Compute sorted entity line spans for one module (including anonymous default-export functions)."""
    if module_id in span_cache:
        return span_cache[module_id]
    entities = [(e.name, e.kind, e.line) for e in g.entities.get(module_id, ())]
    abs_path = _abs_file(g, root, module_id)
    rel_path = _rel_file(abs_path, root)
    lang = g.module_lang(module_id)
    lines = _read_lines_cached(abs_path, file_cache) or []
    exports_set = set(g.exports.get(module_id, ()))
    ends = {(e.name, e.line): e.end_line for e in g.entities.get(module_id, ()) if e.end_line}
    result = compute_module_spans_from_data(module_id, rel_path, lang, lines, entities, exports_set, ends=ends)
    span_cache[module_id] = result
    return result


def enclosing_entity_at_line(spans: Sequence[EntitySpan], line: int) -> Optional[EntitySpan]:
    """Return the narrowest callable/class entity enclosing `line`, or None for module scope."""
    candidates = [s for s in spans if s.start_line <= line <= s.end_line]
    if not candidates:
        return None
    # Prefer narrowest span, breaking ties in favor of functions over classes.
    candidates.sort(key=lambda s: (s.end_line - s.start_line, 0 if s.kind in _CALLABLE_KINDS else 1, -s.start_line))
    return candidates[0]


def resolve_target_spans(
    g: _cgs.CodeGraph,
    root: str,
    target: str,
    file_cache: dict[str, Optional[list[str]]],
    span_cache: dict[str, tuple[EntitySpan, ...]],
) -> tuple[EntitySpan, ...]:
    """Resolve `<symbol>`, `<module>::<symbol>`, or `<file>::<symbol>` into EntitySpans."""
    raw = target.strip()
    if not raw:
        return ()

    if "::" in raw:
        mod_part, _, sym_name = raw.partition("::")
        mod_norm = mod_part.replace("\\", "/").lstrip("./")
        matched_mods: list[str] = []
        if mod_norm in g.nodes:
            matched_mods.append(mod_norm)
        else:
            for nid in g.nodes:
                fpath = _rel_file(_abs_file(g, root, nid), root)
                if fpath == mod_norm or fpath.endswith("/" + mod_norm) or nid == mod_norm:
                    matched_mods.append(nid)
        out: list[EntitySpan] = []
        for nid in matched_mods:
            for sp in compute_module_spans(g, root, nid, file_cache, span_cache):
                if sp.name == sym_name:
                    out.append(sp)
        return tuple(out)

    # Bare symbol name (entities first, then module-stem default-export handlers like `session/appendMessage.ts`)
    out = []
    seen_q: set[str] = set()
    for ent in g.entity_by_name.get(raw, ()):
        for sp in compute_module_spans(g, root, ent.module, file_cache, span_cache):
            if sp.name == raw and sp.start_line == ent.line and sp.qualified not in seen_q:
                seen_q.add(sp.qualified)
                out.append(sp)
                break

    # Support `ns.symbol` (e.g. `session.appendMessage`) and bare default-export stems (`appendMessage`)
    ns_hint, _, leaf_name = raw.rpartition(".")
    for nid in g.nodes:
        stem = nid.rsplit("/", 1)[-1]
        if stem != leaf_name:
            continue
        if ns_hint:
            parts = [p.lower() for p in nid.split("/")[:-1]]
            if ns_hint.lower() not in parts:
                continue
        for sp in compute_module_spans(g, root, nid, file_cache, span_cache):
            if sp.name == leaf_name and sp.qualified not in seen_q:
                seen_q.add(sp.qualified)
                out.append(sp)
    return tuple(sorted(out, key=lambda s: (s.file, s.start_line, s.name)))


_IMPORT_LINE_RE = re.compile(r"^(?:import\b|from\s+\S+\s+import\b|export\s+\{[^}]*\}\s+from\b|use\s+\S+|using\s+\S+)")


def _snippet_at(lines: Optional[Sequence[str]], line: int) -> str:
    if not lines or line < 1 or line > len(lines):
        return ""
    text = lines[line - 1].strip()
    return text[:140]


def _same_file_callers(
    g: _cgs.CodeGraph,
    root: str,
    target: EntitySpan,
    file_cache: dict[str, Optional[list[str]]],
    span_cache: dict[str, tuple[EntitySpan, ...]],
    depth: int,
) -> list[CallSite]:
    """Find calls to `target.name(...)` from other functions in the same module."""
    abs_path = _abs_file(g, root, target.module)
    lines = _read_lines_cached(abs_path, file_cache)
    if not lines:
        return []
    stripped = _dispatch_roots._strip_comments_and_strings("\n".join(lines), language=target.lang)
    stripped_lines = stripped.splitlines()
    spans = compute_module_spans(g, root, target.module, file_cache, span_cache)
    call_re = re.compile(rf"(?<![A-Za-z0-9_$.]){re.escape(target.name)}\s*\(")
    found: list[CallSite] = []
    for line_no, text in enumerate(stripped_lines, start=1):
        if line_no == target.start_line:
            continue
        for match in call_re.finditer(text):
            col = match.start() + 1
            enclosing = enclosing_entity_at_line(spans, line_no)
            if enclosing is not None and enclosing.name == target.name and enclosing.start_line == target.start_line:
                continue
            caller_fn = enclosing.name if enclosing is not None else "<module>"
            caller_q = f"{target.module}::{caller_fn}"
            found.append(
                CallSite(
                    caller_qualified=caller_q,
                    caller_module=target.module,
                    caller_fn=caller_fn,
                    target_qualified=target.qualified,
                    file=target.file,
                    line=line_no,
                    col=col,
                    depth=depth,
                    via="same-file",
                    kind="call",
                    snippet=_snippet_at(lines, line_no),
                )
            )
    return found


def _direct_callers_for_target(
    g: _cgs.CodeGraph,
    root: str,
    target: EntitySpan,
    file_cache: dict[str, Optional[list[str]]],
    span_cache: dict[str, tuple[EntitySpan, ...]],
    depth: int,
) -> list[CallSite]:
    """Collect direct function-level callers from uses, CALLS edges, and same-file calls."""
    results: list[CallSite] = []
    seen: set[tuple[str, int, int, str]] = set()

    # Track registry CALLS edges (module -> target_module) so we tag dispatch_roots uses accurately.
    registry_pairs: set[tuple[str, str]] = set()
    for edge in g.all_edges:
        if edge.etype == "calls" and ":registry" in edge.flags:
            registry_pairs.add((edge.source.split("::")[0], edge.target.split("::")[0]))

    # 1. Resolved symbol uses (`uses_by_target`) — includes both static AST resolution & dispatch_roots!
    for caller_mod, line, col, kind in g.uses_by_target.get(target.qualified, ()):
        if kind in ("import", "export", "reexport"):
            continue
        abs_path = _abs_file(g, root, caller_mod)
        lines = _read_lines_cached(abs_path, file_cache)
        rel_path = _rel_file(abs_path, root)
        spans = compute_module_spans(g, root, caller_mod, file_cache, span_cache)
        enclosing = enclosing_entity_at_line(spans, line)
        # Skip self-definition line
        if caller_mod == target.module and line == target.start_line:
            continue
        snippet = _snippet_at(lines, line)
        if _IMPORT_LINE_RE.match(snippet):
            continue
        caller_fn = enclosing.name if enclosing is not None else "<module>"
        caller_q = f"{caller_mod}::{caller_fn}"
        via = "registry" if (caller_mod, target.module) in registry_pairs else "static"
        key = (caller_mod, line, col, target.qualified)
        if key in seen:
            continue
        seen.add(key)
        results.append(
            CallSite(
                caller_qualified=caller_q,
                caller_module=caller_mod,
                caller_fn=caller_fn,
                target_qualified=target.qualified,
                file=rel_path,
                line=line,
                col=col,
                depth=depth,
                via=via,
                kind=kind,
                snippet=snippet,
            )
        )

    # 2. Explicit `calls` edges (e.g. from `--lsp` or `:registry`)
    for edge in g.all_edges:
        if edge.etype != "calls":
            continue
        if edge.target != target.qualified:
            continue
        src_mod, _, src_fn_part = edge.source.partition("::")
        abs_path = _abs_file(g, root, src_mod)
        lines = _read_lines_cached(abs_path, file_cache)
        rel_path = _rel_file(abs_path, root)
        spans = compute_module_spans(g, root, src_mod, file_cache, span_cache)
        via = "lsp" if ":lsp" in edge.flags else ("registry" if ":registry" in edge.flags else "static")
        edge_lines = edge.lines if edge.lines else (1,)
        if not edge.lines and any(k[0] == src_mod and k[3] == target.qualified for k in seen):
            continue
        for line_no in edge_lines:
            if any(k[0] == src_mod and k[1] == line_no and k[3] == target.qualified for k in seen):
                continue
            enclosing = enclosing_entity_at_line(spans, line_no)
            caller_fn = src_fn_part or (enclosing.name if enclosing is not None else "<module>")
            caller_q = f"{src_mod}::{caller_fn}"
            key = (src_mod, line_no, 1, target.qualified)
            seen.add(key)
            results.append(
                CallSite(
                    caller_qualified=caller_q,
                    caller_module=src_mod,
                    caller_fn=caller_fn,
                    target_qualified=target.qualified,
                    file=rel_path,
                    line=line_no,
                    col=1,
                    depth=depth,
                    via=via,
                    kind="call",
                    snippet=_snippet_at(lines, line_no),
                )
            )

    # 3. Same-file calls (functions calling sibling functions in the same module)
    for site in _same_file_callers(g, root, target, file_cache, span_cache, depth):
        key = (site.caller_module, site.line, site.col, site.target_qualified)
        if key not in seen:
            seen.add(key)
            results.append(site)

    results.sort(key=lambda c: (c.depth, c.file, c.line, c.col, c.caller_qualified))
    return results


def find_static_callers(
    g: _cgs.CodeGraph,
    root: str,
    target: str,
    max_depth: int = 1,
) -> CallersResult:
    """Resolve function-level callers up to `max_depth` hops without requiring LSP."""
    depth_cap = max(1, min(int(max_depth), 6))
    file_cache: dict[str, Optional[list[str]]] = {}
    span_cache: dict[str, tuple[EntitySpan, ...]] = {}
    targets = resolve_target_spans(g, root, target, file_cache, span_cache)
    if not targets:
        return CallersResult(query=target, max_depth=depth_cap, targets=(), callers=())

    all_callers: list[CallSite] = []
    seen_sites: set[tuple[str, int, int, str]] = set()
    visited_targets: set[str] = {t.qualified for t in targets}
    queue: deque[tuple[EntitySpan, int]] = deque((t, 1) for t in targets)

    while queue:
        current, cur_depth = queue.popleft()
        direct = _direct_callers_for_target(g, root, current, file_cache, span_cache, cur_depth)
        for site in direct:
            key = (site.caller_module, site.line, site.col, site.target_qualified)
            if key in seen_sites:
                continue
            seen_sites.add(key)
            all_callers.append(site)
            if cur_depth < depth_cap and site.caller_fn != "<module>" and site.caller_qualified not in visited_targets:
                visited_targets.add(site.caller_qualified)
                for next_span in resolve_target_spans(g, root, site.caller_qualified, file_cache, span_cache):
                    queue.append((next_span, cur_depth + 1))

    all_callers.sort(key=lambda c: (c.depth, c.file, c.line, c.col, c.caller_qualified))
    return CallersResult(query=target, max_depth=depth_cap, targets=targets, callers=tuple(all_callers))


def find_static_callees_for_span(
    g: _cgs.CodeGraph,
    root: str,
    source: EntitySpan,
    file_cache: dict[str, Optional[list[str]]],
    span_cache: dict[str, tuple[EntitySpan, ...]],
) -> tuple[CallSite, ...]:
    """Find outgoing calls/references originating inside `source.start_line..source.end_line`."""
    abs_path = _abs_file(g, root, source.module)
    lines = _read_lines_cached(abs_path, file_cache)
    found: list[CallSite] = []
    seen: set[tuple[str, int, int]] = set()

    # Cross-module & dispatch-root uses originating inside this function's span
    for target_q, sites in g.uses_by_target.items():
        for use_mod, line, col, kind in sites:
            if use_mod != source.module:
                continue
            if not (source.start_line <= line <= source.end_line):
                continue
            if target_q == source.qualified:
                continue
            key = (target_q, line, col)
            if key in seen:
                continue
            seen.add(key)
            found.append(
                CallSite(
                    caller_qualified=source.qualified,
                    caller_module=source.module,
                    caller_fn=source.name,
                    target_qualified=target_q,
                    file=source.file,
                    line=line,
                    col=col,
                    depth=1,
                    via="static",
                    kind=kind,
                    snippet=_snippet_at(lines, line),
                )
            )

    # Same-file sibling function calls inside `source`
    if lines:
        spans = compute_module_spans(g, root, source.module, file_cache, span_cache)
        sibling_names = {s.name: s for s in spans if s.name != source.name and s.kind in _CALLABLE_KINDS}
        if sibling_names:
            body_text = "\n".join(lines[source.start_line - 1 : source.end_line])
            stripped = _dispatch_roots._strip_comments_and_strings(body_text, language=source.lang)
            for offset, text in enumerate(stripped.splitlines()):
                line_no = source.start_line + offset
                if line_no == source.start_line:
                    continue
                for match in _IDENT_RE.finditer(text):
                    sym = match.group(1)
                    if sym in sibling_names:
                        tgt_q = sibling_names[sym].qualified
                        col = match.start(1) + 1
                        key = (tgt_q, line_no, col)
                        if key in seen:
                            continue
                        seen.add(key)
                        found.append(
                            CallSite(
                                caller_qualified=source.qualified,
                                caller_module=source.module,
                                caller_fn=source.name,
                                target_qualified=tgt_q,
                                file=source.file,
                                line=line_no,
                                col=col,
                                depth=1,
                                via="same-file",
                                kind="call",
                                snippet=_snippet_at(lines, line_no),
                            )
                        )

    found.sort(key=lambda c: (c.line, c.col, c.target_qualified))
    return tuple(found)


def extract_symbol_slice(
    g: _cgs.CodeGraph,
    root: str,
    target: str,
    depth: int = 1,
    with_source: bool = True,
) -> SliceResult:
    """Extract the minimal context slice for a symbol: source span, callers, callees, and deps."""
    file_cache: dict[str, Optional[list[str]]] = {}
    span_cache: dict[str, tuple[EntitySpan, ...]] = {}
    callers_res = find_static_callers(g, root, target, max_depth=depth)
    if not callers_res.targets:
        return SliceResult(
            query=target,
            targets=(),
            source_blocks=(),
            callers=(),
            callees=(),
            dependencies=(),
        )

    source_blocks: list[dict[str, Any]] = []
    callees: list[CallSite] = []
    dep_modules: dict[str, dict[str, Any]] = {}

    for sp in callers_res.targets:
        if with_source:
            abs_path = _abs_file(g, root, sp.module)
            lines = _read_lines_cached(abs_path, file_cache) or []
            chunk = lines[sp.start_line - 1 : sp.end_line] if lines else []
            source_blocks.append(
                {
                    "qualified": sp.qualified,
                    "file": sp.file,
                    "start_line": sp.start_line,
                    "end_line": sp.end_line,
                    "code": "\n".join(chunk),
                }
            )
        for callee in find_static_callees_for_span(g, root, sp, file_cache, span_cache):
            callees.append(callee)
            tgt_mod = callee.target_qualified.split("::")[0]
            if tgt_mod != sp.module and tgt_mod in g.nodes:
                dep_modules.setdefault(
                    tgt_mod,
                    {
                        "module": tgt_mod,
                        "file": _rel_file(_abs_file(g, root, tgt_mod), root),
                        "lang": g.module_lang(tgt_mod),
                        "via": callee.via,
                    },
                )
        for edge in g.edges_from.get(sp.module, ()):
            if edge.etype in ("imports", "calls-api"):
                tgt_mod = edge.target.split("::")[0]
                if tgt_mod in g.nodes:
                    dep_modules.setdefault(
                        tgt_mod,
                        {
                            "module": tgt_mod,
                            "file": _rel_file(_abs_file(g, root, tgt_mod), root),
                            "lang": g.module_lang(tgt_mod),
                            "via": edge.etype,
                        },
                    )

    deps = tuple(sorted(dep_modules.values(), key=lambda d: d["file"] or d["module"]))
    return SliceResult(
        query=target,
        targets=callers_res.targets,
        source_blocks=tuple(source_blocks),
        callers=callers_res.callers,
        callees=tuple(callees),
        dependencies=deps,
    )


def _sexp_str(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{escaped}"'


def format_callers(result: CallersResult, fmt: str = "sexp") -> str:
    if fmt == "json":
        return json.dumps(result.to_dict(), indent=2)
    if fmt == "human":
        if not result.targets:
            return f"No symbol matched {result.query!r}."
        lines: list[str] = []
        for t in result.targets:
            lines.append(f"Target: {t.qualified} ({t.file}:{t.start_line}-{t.end_line}, {t.kind})")
        if not result.callers:
            lines.append("  Callers: 0")
        else:
            lines.append(f"  Callers ({len(result.callers)} sites):")
            for c in result.callers:
                lines.append(
                    f"    [d={c.depth}] {c.caller_qualified} @ {c.file}:{c.line}:{c.col} ({c.via})  {c.snippet}"
                )
        return "\n".join(lines)

    # Compact S-expression default
    if not result.targets:
        return f"(callers :query {_sexp_str(result.query)} :targets 0 :callers 0)"
    lines = [
        f"(callers :query {_sexp_str(result.query)} :depth {result.max_depth} "
        f":targets {len(result.targets)} :sites {len(result.callers)}"
    ]
    for t in result.targets:
        lines.append(
            f" (target {_sexp_str(t.qualified)} :file {_sexp_str(t.file)} :line {t.start_line} "
            f":end-line {t.end_line} :kind {t.kind} :lang {t.lang})"
        )
    for c in result.callers:
        lines.append(
            f" (caller {_sexp_str(c.caller_qualified)} -> {_sexp_str(c.target_qualified)} "
            f":file {_sexp_str(c.file)} :line {c.line} :col {c.col} :depth {c.depth} :via {c.via})"
        )
    lines[-1] = lines[-1] + ")"
    return "\n".join(lines)


def format_slice(result: SliceResult, fmt: str = "sexp") -> str:
    if fmt == "json":
        return json.dumps(result.to_dict(), indent=2)
    if fmt == "human":
        if not result.targets:
            return f"No symbol matched {result.query!r}."
        lines: list[str] = []
        for t in result.targets:
            lines.append(f"Slice: {t.qualified} ({t.file}:{t.start_line}-{t.end_line})")
        lines.append(f"Callers: {len(result.callers)} | Callees: {len(result.callees)} | Dependencies: {len(result.dependencies)}")
        for c in result.callers:
            lines.append(f"  <- {c.caller_qualified} @ {c.file}:{c.line}:{c.col} ({c.via})")
        for c in result.callees:
            lines.append(f"  -> {c.target_qualified} @ {c.file}:{c.line}:{c.col} ({c.via})")
        for block in result.source_blocks:
            lines.append(f"\n--- {block['file']}:{block['start_line']}-{block['end_line']} ---")
            lines.append(block["code"])
        return "\n".join(lines)

    if not result.targets:
        return f"(slice :query {_sexp_str(result.query)} :targets 0)"
    lines = [
        f"(slice :query {_sexp_str(result.query)} :targets {len(result.targets)} "
        f":callers {len(result.callers)} :callees {len(result.callees)} :deps {len(result.dependencies)}"
    ]
    for t in result.targets:
        lines.append(
            f" (target {_sexp_str(t.qualified)} :file {_sexp_str(t.file)} :line {t.start_line} :end-line {t.end_line})"
        )
    for c in result.callers:
        lines.append(
            f" (caller {_sexp_str(c.caller_qualified)} :file {_sexp_str(c.file)} :line {c.line} :col {c.col} :via {c.via})"
        )
    for c in result.callees:
        lines.append(
            f" (callee {_sexp_str(c.target_qualified)} :file {_sexp_str(c.file)} :line {c.line} :col {c.col} :via {c.via})"
        )
    for d in result.dependencies:
        lines.append(f" (dep {_sexp_str(d['module'])} :file {_sexp_str(d['file'])} :via {d['via']})")
    lines[-1] = lines[-1] + ")"
    return "\n".join(lines)
