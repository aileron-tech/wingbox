"""Offline deterministic UI/Canvas performance anti-pattern checks (`PERF001`, `PERF002`).

Detects high-signal frontend rendering bottlenecks in JavaScript, TypeScript, JSX/TSX,
and inline `<script>` blocks inside HTML templates without executing code:

  - `PERF001`: Forced synchronous layout / DOM thrashing inside high-frequency pointer or
    scroll handlers (`mousemove`, `pointermove`, `scroll`, `wheel`, `touchmove`) or loops
    (combining unguarded DOM mutations with synchronous layout reads such as
    `getBoundingClientRect()`, `offsetWidth`, or `getComputedStyle()`).
  - `PERF002`: Expensive unbatched Canvas 2D operations inside collection loops
    (`beginPath()` + `stroke()`/`fill()` per item without batching, uncached
    `measureText()`, or per-node `createRadialGradient()`/`createLinearGradient()`).
"""
from __future__ import annotations

from dataclasses import dataclass
import os
import re
from typing import Any, Optional, Sequence


PERF_SUPPORTED_EXTS = frozenset({".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx", ".html", ".htm"})
PERF_SCRIPT_LANGS = frozenset({"js", "javascript", "jsx", "ts", "typescript", "tsx", "html"})

_HTML_SCRIPT_RE = re.compile(
    r"<script(?P<attrs>[^>]*)>(?P<body>[\s\S]*?)</script>",
    re.IGNORECASE,
)
_SCRIPT_SRC_RE = re.compile(r"\bsrc\s*=", re.IGNORECASE)
_SCRIPT_NON_JS_TYPE_RE = re.compile(
    r'\btype\s*=\s*["\']\s*(?!text/javascript|application/javascript|module\b)[^"\']+["\']',
    re.IGNORECASE,
)

# Strip JS/TS comments and string/template literals while preserving line count and string quotes
# so event names ("mousemove") remain inspectable on raw text while brace matching is safe.
_JS_COMMENT_OR_STRING_RE = re.compile(
    r"//[^\n]*"
    r"|/\*[\s\S]*?\*/"
    r"|`(?:\\[\s\S]|[^`\\])*`"
    r'|"(?:\\.|[^"\\\n])*"'
    r"|'(?:\\.|[^'\\\n])*'"
)

_HOT_EVENT_LISTENER_RE = re.compile(
    r"""\.\s*addEventListener\s*\(\s*["'](mousemove|pointermove|scroll|wheel|touchmove)["']\s*,""",
)
_HOT_JSX_HANDLER_RE = re.compile(
    r"""\b(onMouseMove|onPointerMove|onScroll|onWheel|onTouchMove)\s*=\s*\{""",
)

_FUNC_DECL_RE = re.compile(
    r"""\b(?:async\s+)?function\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*\([^)]*\)\s*\{"""
)
_ARROW_DECL_RE = re.compile(
    r"""\b(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][A-Za-z0-9_$]*)\s*=>\s*\{"""
)

# Synchronous layout reads that force browser reflow when paired with DOM writes.
_LAYOUT_READ_RE = re.compile(
    r"""\.(?:getBoundingClientRect|getClientRects)\s*\("""
    r"""|\.(?:offsetWidth|offsetHeight|offsetTop|offsetLeft|clientWidth|clientHeight|scrollWidth|scrollHeight)\b"""
    r"""|\bgetComputedStyle\s*\("""
)

# DOM writes that invalidate layout/style when executed repeatedly on every pointer/scroll tick or loop item.
_DOM_WRITE_RE = re.compile(
    r"""\.(?:replaceChildren|appendChild|removeChild|insertBefore|insertAdjacentHTML|insertAdjacentElement|setAttribute)\s*\("""
    r"""|\.(?:innerHTML|outerHTML)\s*="""
    r"""|\.\s*style\.(?:left|top|right|bottom|width|height|display|margin\w*|padding\w*|fontSize)\s*="""
    r"""|\.\s*classList\.(?:add|remove|toggle)\s*\("""
)

# Hot-handler-specific DOM rebuild / layout-triggering writes (excludes pure classList toggles
# when no layout read is performed; paired with _LAYOUT_READ_RE for forced reflow detection).
_DOM_REBUILD_WRITE_RE = re.compile(
    r"""\.(?:replaceChildren|append|appendChild|removeChild|insertBefore|insertAdjacentHTML)\s*\("""
    r"""|\.(?:innerHTML|outerHTML)\s*="""
    r"""|\.\s*style\.(?:left|top|right|bottom|width|height|display)\s*="""
)

# Loop headers: for (...) {, while (...) {, .forEach((...) => {
_FOR_LOOP_RE = re.compile(r"\bfor\s*\(")
_WHILE_LOOP_RE = re.compile(r"\bwhile\s*\(")
_FOREACH_LOOP_RE = re.compile(r"\.\s*forEach\s*\(")

_COLLECTION_FOR_RE = re.compile(
    r"\b(?:of|in)\b|\.length\b|\.size\b"
)
_SMALL_CONST_BOUND_RE = re.compile(
    r"[<]=?\s*(?:1[01]|[0-9])\b"
)
_BATCH_STEP_RE = re.compile(
    r"\+=\s*[A-Za-z_$][A-Za-z0-9_$]*"
)
_SMALL_CAP_RE = re.compile(
    r"\bMath\.min\s*\([^)]*,\s*(?:[1-9]|[12][0-9]|3[0-9]|4[0-9]|5[0-9]|6[0-4])\s*\)"
)

# Canvas 2D detection & expensive per-item calls.
_CANVAS_SIGNAL_RE = re.compile(
    r"""getContext\s*\(\s*["']2d["']|CanvasRenderingContext2D|\.\s*beginPath\s*\("""
)
_BEGIN_PATH_RE = re.compile(r"\.\s*beginPath\s*\(")
_STROKE_OR_FILL_RE = re.compile(r"\.\s*(?:stroke|fill)\s*\(")
_DRAW_LINE_PRIMITIVE_RE = re.compile(
    r"\.\s*(?:quadraticCurveTo|bezierCurveTo|lineTo)\s*\("
)
_MEASURE_TEXT_RE = re.compile(r"\.\s*measureText\s*\(")
_GRADIENT_CREATE_RE = re.compile(r"\.\s*create(?:Radial|Linear)Gradient\s*\(")
_CIRCLE_PRIMITIVE_RE = re.compile(r"\.\s*(?:arc|ellipse)\s*\(")

_GUARD_IF_RE = re.compile(r"\bif\s*\(")
_MEMO_OR_CHANGE_GUARD_RE = re.compile(
    r"!==|!=|===\s*undefined|==\s*null|\b(?:cache|cached|memo|prev|last|target)\b|\.has\s*\(|!\s*[A-Za-z_$]"
)
_CHUNK_FLUSH_GUARD_RE = re.compile(
    r">=|%|===?\s*0\b|\b(?:chunk|batch)\b",
    re.IGNORECASE,
)
_NAMED_CALLBACK_RE = re.compile(r"^\s*([A-Za-z_$][A-Za-z0-9_$]*)\s*(?:,|\))")
_CALL_IDENT_RE = re.compile(r"\b([A-Za-z_$][A-Za-z0-9_$]*)\s*\(")
_RESERVED_CALLS = frozenset({
    "if", "for", "while", "switch", "catch", "function", "return", "typeof", "new",
    "Array", "Object", "Map", "Set", "Math", "Number", "String", "Boolean", "Date",
    "Promise", "Error", "RegExp", "JSON", "console", "requestAnimationFrame",
    "cancelAnimationFrame", "setTimeout", "clearTimeout", "parseInt", "parseFloat",
})


@dataclass(frozen=True)
class PerfHotspot:
    """One `PERF001` or `PERF002` performance anti-pattern finding."""

    rule_id: str
    file: str
    line: int
    end_line: int
    kind: str
    symbol: str
    message: str
    hint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "file": self.file,
            "line": self.line,
            "end_line": self.end_line,
            "kind": self.kind,
            "symbol": self.symbol,
            "message": self.message,
            "hint": self.hint,
        }


def _blank_keep_newlines(text: str) -> str:
    return "".join("\n" if ch == "\n" else " " for ch in text)


def _strip_js_for_scan(code: str) -> str:
    """Replace comments and string contents with spaces, preserving exact length and newlines."""

    def _repl(match: re.Match[str]) -> str:
        tok = match.group(0)
        if tok.startswith("//") or tok.startswith("/*"):
            return _blank_keep_newlines(tok)
        # Keep outer quotes so `addEventListener("mousemove", ...)` structure stays visible?
        # No: replace interior only when short single-line quotes, blank multiline templates.
        if len(tok) >= 2 and tok[0] in ("'", '"') and "\n" not in tok and len(tok) <= 32:
            # Keep literal event names and "2d", blank braces/parens inside strings.
            inner = tok[1:-1]
            if inner in (
                "mousemove", "pointermove", "scroll", "wheel", "touchmove", "2d",
            ):
                return tok
            return tok[0] + (" " * len(inner)) + tok[-1]
        return _blank_keep_newlines(tok)

    return _JS_COMMENT_OR_STRING_RE.sub(_repl, code)


def _find_matching(text: str, open_pos: int, open_ch: str, close_ch: str) -> int:
    """Return index of matching `close_ch` for `text[open_pos] == open_ch`, or -1."""
    if open_pos < 0 or open_pos >= len(text) or text[open_pos] != open_ch:
        return -1
    depth = 0
    n = len(text)
    i = open_pos
    while i < n:
        ch = text[i]
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _line_of_offset(text: str, offset: int, base_line: int) -> int:
    return base_line + text.count("\n", 0, max(0, offset))


def _guarded_ranges(body: str, pattern: re.Pattern[str] = _MEMO_OR_CHANGE_GUARD_RE) -> list[tuple[int, int]]:
    """Return `(start, end)` character spans inside `body` guarded by `if (...)` matching `pattern`."""
    ranges: list[tuple[int, int]] = []
    for m in _GUARD_IF_RE.finditer(body):
        open_p = m.end() - 1
        close_p = _find_matching(body, open_p, "(", ")")
        if close_p < 0:
            continue
        cond = body[open_p + 1 : close_p]
        if not pattern.search(cond):
            continue
        pos = close_p + 1
        n = len(body)
        while pos < n and body[pos].isspace():
            pos += 1
        if pos < n and body[pos] == "{":
            close_b = _find_matching(body, pos, "{", "}")
            if close_b > pos:
                ranges.append((pos, close_b + 1))
        else:
            # Single-statement `if (...) stmt;`
            semi = body.find(";", pos)
            nl = body.find("\n", pos)
            end = semi + 1 if semi >= 0 and (nl < 0 or semi < nl) else (nl if nl >= 0 else n)
            ranges.append((pos, end))
    return ranges


def _in_ranges(pos: int, ranges: Sequence[tuple[int, int]]) -> bool:
    for s, e in ranges:
        if s <= pos < e:
            return True
    return False


def _has_unguarded(pattern: re.Pattern[str], body: str, guarded: Sequence[tuple[int, int]]) -> Optional[int]:
    """Return offset of first match of `pattern` in `body` outside `guarded` spans, or None."""
    for m in pattern.finditer(body):
        if not _in_ranges(m.start(), guarded):
            return m.start()
    return None


def _has_nested_loop(body: str) -> bool:
    """Return True if `body` contains an inner `for`/`while`/`.forEach` loop."""
    return bool(
        _FOR_LOOP_RE.search(body)
        or _WHILE_LOOP_RE.search(body)
        or _FOREACH_LOOP_RE.search(body)
    )


def _extract_script_blocks(content: str, ext: str) -> list[tuple[str, int]]:
    """Return list of `(script_text, start_line_1based)` blocks to analyze."""
    if ext in (".html", ".htm"):
        blocks: list[tuple[str, int]] = []
        for m in _HTML_SCRIPT_RE.finditer(content):
            attrs = m.group("attrs") or ""
            if _SCRIPT_SRC_RE.search(attrs) or _SCRIPT_NON_JS_TYPE_RE.search(attrs):
                continue
            body = m.group("body")
            if not body or not body.strip():
                continue
            start_line = 1 + content.count("\n", 0, m.start("body"))
            blocks.append((body, start_line))
        return blocks
    return [(content, 1)]


@dataclass(frozen=True)
class _LocalFnSummary:
    name: str
    start: int
    end: int
    body: str
    unguarded_layout_read: bool
    unguarded_dom_write: bool
    unguarded_measure_text: bool


def _index_local_functions(clean: str) -> dict[str, _LocalFnSummary]:
    """Index local named functions and arrow functions in `clean` (single pass)."""
    out: dict[str, _LocalFnSummary] = {}
    for pat in (_FUNC_DECL_RE, _ARROW_DECL_RE):
        for m in pat.finditer(clean):
            name = m.group(1)
            brace_open = m.end() - 1
            brace_close = _find_matching(clean, brace_open, "{", "}")
            if brace_close <= brace_open:
                continue
            body = clean[brace_open + 1 : brace_close]
            guarded = _guarded_ranges(body)
            # Only keep the first definition or prefer one with layout/measure calls
            summary = _LocalFnSummary(
                name=name,
                start=brace_open,
                end=brace_close,
                body=body,
                unguarded_layout_read=_has_unguarded(_LAYOUT_READ_RE, body, guarded) is not None,
                unguarded_dom_write=_has_unguarded(_DOM_REBUILD_WRITE_RE, body, guarded) is not None,
                unguarded_measure_text=_has_unguarded(_MEASURE_TEXT_RE, body, guarded) is not None,
            )
            prev = out.get(name)
            if prev is None or (
                (summary.unguarded_layout_read or summary.unguarded_measure_text)
                and not (prev.unguarded_layout_read or prev.unguarded_measure_text)
            ):
                out[name] = summary
    return out


def _enclosing_fn_name(pos: int, fns: dict[str, _LocalFnSummary]) -> str:
    best_name = ""
    best_span = 10**12
    for fn in fns.values():
        if fn.start <= pos <= fn.end:
            span = fn.end - fn.start
            if span < best_span:
                best_span = span
                best_name = fn.name
    return best_name


def _iter_loops(clean: str) -> list[tuple[str, int, int, str, str]]:
    """Return `(kind, header_start, body_end, header_text, body_text)` for loops in `clean`."""
    loops: list[tuple[str, int, int, str, str]] = []
    n = len(clean)

    for m in _FOR_LOOP_RE.finditer(clean):
        open_p = m.end() - 1
        close_p = _find_matching(clean, open_p, "(", ")")
        if close_p < 0:
            continue
        pos = close_p + 1
        while pos < n and clean[pos].isspace():
            pos += 1
        if pos >= n or clean[pos] != "{":
            continue
        close_b = _find_matching(clean, pos, "{", "}")
        if close_b <= pos:
            continue
        loops.append(("for", m.start(), close_b, clean[open_p + 1 : close_p], clean[pos + 1 : close_b]))

    for m in _WHILE_LOOP_RE.finditer(clean):
        open_p = m.end() - 1
        close_p = _find_matching(clean, open_p, "(", ")")
        if close_p < 0:
            continue
        pos = close_p + 1
        while pos < n and clean[pos].isspace():
            pos += 1
        if pos >= n or clean[pos] != "{":
            continue
        close_b = _find_matching(clean, pos, "{", "}")
        if close_b <= pos:
            continue
        loops.append(("while", m.start(), close_b, clean[open_p + 1 : close_p], clean[pos + 1 : close_b]))

    for m in _FOREACH_LOOP_RE.finditer(clean):
        open_p = m.end() - 1
        close_p = _find_matching(clean, open_p, "(", ")")
        if close_p < 0:
            continue
        inner = clean[open_p + 1 : close_p]
        brace_rel = inner.find("{")
        if brace_rel < 0:
            continue
        brace_abs = open_p + 1 + brace_rel
        close_b = _find_matching(clean, brace_abs, "{", "}")
        if close_b <= brace_abs:
            continue
        loops.append(("forEach", m.start(), close_b, "forEach", clean[brace_abs + 1 : close_b]))

    loops.sort(key=lambda item: (item[1], item[2]))
    return loops


def _extract_callback_body(clean: str, search_from: int, search_limit: int) -> Optional[tuple[int, int, str]]:
    """Find the `{ ... }` callback body inside `clean[search_from:search_limit]`."""
    brace = clean.find("{", search_from, search_limit)
    if brace < 0:
        return None
    close_b = _find_matching(clean, brace, "{", "}")
    if close_b <= brace:
        return None
    return brace, close_b, clean[brace + 1 : close_b]


def _scan_script_block(
    rel_file: str,
    script: str,
    base_line: int,
) -> list[PerfHotspot]:
    """Scan one JS/TS/JSX/TSX script block for `PERF001` and `PERF002` hotspots."""
    clean = _strip_js_for_scan(script)
    local_fns = _index_local_functions(clean)
    findings: list[PerfHotspot] = []
    seen_keys: set[tuple[str, int, str]] = set()

    def _emit(
        rule_id: str,
        start_off: int,
        end_off: int,
        kind: str,
        symbol: str,
        message: str,
        hint: str,
    ) -> None:
        line = _line_of_offset(clean, start_off, base_line)
        end_line = _line_of_offset(clean, end_off, base_line)
        key = (rule_id, line, kind)
        if key in seen_keys:
            return
        seen_keys.add(key)
        findings.append(
            PerfHotspot(
                rule_id=rule_id,
                file=rel_file,
                line=line,
                end_line=max(line, end_line),
                kind=kind,
                symbol=symbol,
                message=message,
                hint=hint,
            )
        )

    # ------------------------------------------------------------------
    # PERF001-a: Forced synchronous layout / DOM thrashing in hot handlers
    # ------------------------------------------------------------------
    hot_handlers: list[tuple[str, int, int, str]] = []  # (event, start_off, end_off, body)
    for m in _HOT_EVENT_LISTENER_RE.finditer(clean):
        ev_name = m.group(1)
        open_p = clean.find("(", m.start())
        close_p = _find_matching(clean, open_p, "(", ")") if open_p >= 0 else -1
        limit = close_p if close_p > m.end() else min(len(clean), m.end() + 4000)
        cb = _extract_callback_body(clean, m.end(), limit)
        if cb is not None:
            hot_handlers.append((ev_name, m.start(), cb[1], cb[2]))
        else:
            nm = _NAMED_CALLBACK_RE.match(clean[m.end() : limit])
            if nm is not None:
                fn = local_fns.get(nm.group(1))
                if fn is not None:
                    hot_handlers.append((ev_name, m.start(), max(m.end(), limit), fn.body))

    for m in _HOT_JSX_HANDLER_RE.finditer(clean):
        ev_name = m.group(1)
        open_jsx = m.end() - 1
        close_jsx = _find_matching(clean, open_jsx, "{", "}")
        if close_jsx <= open_jsx:
            continue
        inner = clean[open_jsx + 1 : close_jsx]
        if "=>" in inner or "function" in inner:
            cb = _extract_callback_body(clean, open_jsx + 1, close_jsx)
            if cb is not None:
                hot_handlers.append((ev_name, m.start(), cb[1], cb[2]))

    for ev_name, h_start, h_end, body in hot_handlers:
        guarded = _guarded_ranges(body)
        direct_write = _has_unguarded(_DOM_REBUILD_WRITE_RE, body, guarded) is not None
        direct_read = _has_unguarded(_LAYOUT_READ_RE, body, guarded) is not None
        helper_read_name = ""
        helper_write_name = ""
        if not (direct_write and direct_read):
            for cm in _CALL_IDENT_RE.finditer(body):
                if _in_ranges(cm.start(), guarded):
                    continue
                cname = cm.group(1)
                if cname in _RESERVED_CALLS:
                    continue
                fn = local_fns.get(cname)
                if fn is None:
                    continue
                if not direct_read and fn.unguarded_layout_read:
                    helper_read_name = cname
                if not direct_write and fn.unguarded_dom_write:
                    helper_write_name = cname

        has_write = direct_write or bool(helper_write_name)
        has_read = direct_read or bool(helper_read_name)
        if has_write and has_read:
            via = f" (via '{helper_read_name}()')" if (not direct_read and helper_read_name) else ""
            _emit(
                rule_id="PERF001",
                start_off=h_start,
                end_off=h_end,
                kind="hot-handler-reflow",
                symbol=ev_name,
                message=(
                    f"Hot '{ev_name}' handler in '{rel_file}' performs unguarded DOM writes "
                    f"paired with synchronous layout reads{via}, triggering forced reflows at pointer/scroll rate."
                ),
                hint=(
                    "Skip work during active drag/pan, guard DOM updates and layout reads behind a target-change check "
                    "(e.g. `if (target !== prevTarget)`), cache measured box dimensions, and reposition with CSS `transform: translate3d(...)`."
                ),
            )

    # ------------------------------------------------------------------
    # PERF001-b & PERF002: Loop-scoped layout thrashing & Canvas 2D hotspots
    # ------------------------------------------------------------------
    loops = _iter_loops(clean)
    has_canvas = bool(_CANVAS_SIGNAL_RE.search(clean))

    # Track spans already reported for PERF002 so nested helpers don't duplicate.
    for loop_kind, l_start, l_end, header, body in loops:
        guarded = _guarded_ranges(body)
        enclosing = _enclosing_fn_name(l_start, local_fns) or loop_kind

        # PERF001-b: Forced layout thrashing inside a loop (DOM write + layout read in same loop)
        if (
            _has_unguarded(_DOM_WRITE_RE, body, guarded) is not None
            and _has_unguarded(_LAYOUT_READ_RE, body, guarded) is not None
        ):
            _emit(
                rule_id="PERF001",
                start_off=l_start,
                end_off=l_end,
                kind="loop-layout-thrash",
                symbol=enclosing,
                message=(
                    f"Loop in '{enclosing}' ({rel_file}) interleaves DOM mutations with synchronous layout reads "
                    "(getBoundingClientRect/offset*/client*/scroll*/getComputedStyle), causing O(N) forced reflows."
                ),
                hint=(
                    "Separate DOM reads and DOM writes into two passes (read all layout metrics first, "
                    "then apply mutations/transforms in a second pass or inside requestAnimationFrame)."
                ),
            )

        if not has_canvas:
            continue

        is_collection_loop = (
            loop_kind == "forEach"
            or bool(_COLLECTION_FOR_RE.search(header))
        )
        is_small_fixed = loop_kind == "for" and bool(_SMALL_CONST_BOUND_RE.search(header)) and not _COLLECTION_FOR_RE.search(header)
        is_chunked_batch = (
            (loop_kind == "for" and bool(_BATCH_STEP_RE.search(header)))
            or _has_nested_loop(body)
        )

        # Look slightly before the loop for an explicit small cap (e.g. `const cap = Math.min(arr.length, 32)`).
        pre_ctx = clean[max(0, l_start - 180) : l_start]
        has_small_cap = bool(_SMALL_CAP_RE.search(pre_ctx)) or bool(_SMALL_CAP_RE.search(header))

        # PERF002-a: Giant multi-contour Canvas 2D path accumulated inside a collection loop.
        # Combining many disjoint arc()/ellipse() or moveTo()+lineTo()/curve subpaths into a single
        # beginPath()...stroke()/fill() defeats Skia's hardware drawLine / GrOvalOp fast-paths and
        # forces full-viewport MSAA path tessellation (4-15x GPU FPS drop on Retina/integrated GPUs).
        # Single-polygon loops (e.g. convex hull / quad corners without moveTo per item) are excluded.
        has_disjoint_subpaths = bool(
            _CIRCLE_PRIMITIVE_RE.search(body)
            or (
                re.search(r"\.\s*moveTo\s*\(", body)
                and _DRAW_LINE_PRIMITIVE_RE.search(body)
            )
        )
        if (
            not is_small_fixed
            and not has_small_cap
            and has_disjoint_subpaths
            and not _BEGIN_PATH_RE.search(body)
        ):
            pre_path_ctx = clean[max(0, l_start - 260) : l_start]
            post_path_ctx = clean[l_end : min(len(clean), l_end + 180)]
            if _BEGIN_PATH_RE.search(pre_path_ctx) and _STROKE_OR_FILL_RE.search(post_path_ctx):
                is_oval = bool(_CIRCLE_PRIMITIVE_RE.search(body))
                _emit(
                    rule_id="PERF002",
                    start_off=l_start,
                    end_off=l_end,
                    kind="canvas-multipath-loop",
                    symbol=enclosing,
                    message=(
                        f"Multi-contour Canvas 2D {'arc/ellipse' if is_oval else 'disjoint-line'} path in '{enclosing}' ({rel_file}): "
                        "accumulating many disjoint primitives into one beginPath() defeats Skia hardware drawLine/GrOvalOp shaders."
                    ),
                    hint=(
                        "Set strokeStyle/fillStyle/lineWidth once per style bucket, then draw each primitive with "
                        "its own single-contour `ctx.beginPath(); ...; ctx.stroke()/fill();` (or blit a pre-rendered sprite)."
                    ),
                )

        # PERF002-b: Uncached ctx.measureText() inside a loop (direct or via local helper)
        direct_measure = _has_unguarded(_MEASURE_TEXT_RE, body, guarded) is not None
        helper_measure_name = ""
        if not direct_measure and not is_small_fixed:
            for cm in _CALL_IDENT_RE.finditer(body):
                if _in_ranges(cm.start(), guarded):
                    continue
                cname = cm.group(1)
                if cname in _RESERVED_CALLS:
                    continue
                fn = local_fns.get(cname)
                if fn is not None and fn.unguarded_measure_text:
                    helper_measure_name = cname
                    break

        if (direct_measure or helper_measure_name) and not is_small_fixed:
            via = f" (via '{helper_measure_name}()')" if (not direct_measure and helper_measure_name) else ""
            _emit(
                rule_id="PERF002",
                start_off=l_start,
                end_off=l_end,
                kind="canvas-measure-text-loop",
                symbol=enclosing,
                message=(
                    f"Uncached Canvas 2D `measureText()` inside loop in '{enclosing}' ({rel_file}){via} "
                    "forces repeated font shaping/measurement on every frame."
                ),
                hint=(
                    "Memoize `ctx.measureText(text).width` in a `Map` keyed by `font + text` "
                    "(invalidate on theme/font change) so labels do not re-measure every frame."
                ),
            )

        # PERF002-c: Per-item createRadialGradient/createLinearGradient inside collection loop with circles
        if (
            is_collection_loop
            and not is_small_fixed
            and not is_chunked_batch
            and not has_small_cap
            and _GRADIENT_CREATE_RE.search(body)
            and _CIRCLE_PRIMITIVE_RE.search(body)
        ):
            _emit(
                rule_id="PERF002",
                start_off=l_start,
                end_off=l_end,
                kind="canvas-gradient-loop",
                symbol=enclosing,
                message=(
                    f"Per-item Canvas gradient allocation (`createRadialGradient`/`createLinearGradient`) "
                    f"inside loop in '{enclosing}' ({rel_file}) causes GPU/CPU churn on every frame."
                ),
                hint=(
                    "Reuse cached gradients/sprites, cap halos to active/selected nodes, or skip "
                    "per-node gradients during active orbit/pan interaction."
                ),
            )

    findings.sort(key=lambda f: (f.file, f.line, f.rule_id, f.kind))
    return findings


def detect_perf_hotspots(
    rel_file: str,
    content: str,
    lang: str = "",
) -> tuple[PerfHotspot, ...]:
    """Detect layout, canvas and database query hotspots in one source file."""
    ext = os.path.splitext(rel_file)[1].lower()
    if __package__:
        from .sql_checks import query_lines
    else:
        from sql_checks import query_lines
    candidates = tuple(PerfHotspot("PERF003", rel_file, line, line, "query-in-loop", "query",
                                   "Possible N+1 query. This loop may access the database once per item.",
                                   "Check query counts and consider one set-based query or a batch.")
                       for line in query_lines(ext, content))
    lang_l = lang.lower()
    if ext not in PERF_SUPPORTED_EXTS and lang_l not in PERF_SCRIPT_LANGS:
        return candidates

    # Fast pre-filter: skip files that have none of the hot event, layout-read, or Canvas 2D signals.
    if (
        "getBoundingClientRect" not in content
        and "offsetWidth" not in content
        and "offsetHeight" not in content
        and "clientWidth" not in content
        and "clientHeight" not in content
        and "scrollWidth" not in content
        and "scrollHeight" not in content
        and "getComputedStyle" not in content
        and "beginPath" not in content
        and "measureText" not in content
        and "createRadialGradient" not in content
        and "createLinearGradient" not in content
    ):
        return candidates

    out: list[PerfHotspot] = list(candidates)
    for block_text, base_line in _extract_script_blocks(content, ext):
        out.extend(_scan_script_block(rel_file, block_text, base_line))
    out.sort(key=lambda f: (f.file, f.line, f.rule_id, f.kind))
    return tuple(out)
