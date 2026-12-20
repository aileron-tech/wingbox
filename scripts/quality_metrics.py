"""Offline polyglot code complexity and structural duplicate detector (`COMP001`, `COMP002`, `DUP001`).

Provides:
  - `COMP001`: Mixed `&&`/`||` (or Python `and`/`or`) boolean precedence hazard
    (`>= 4` mixed boolean operators in one expression without explicit grouping).
  - `COMP002`: High cyclomatic complexity (`>= 15`) or deep nesting (`>= 5`)
    per function/method across all Wingbox languages.
  - `DUP001`: Token-normalized structural duplicate code block detector
    (identifiers -> `ID`, numbers -> `NUM`, strings -> `STR`; sliding window
    with SHA-256 hashing and maximal-interval merging to catch renamed clones
    without duplicate spam).
  - `analyze_quality(...)`: Unified report powering both `wingbox quality`
    (JSON/S-expr/human) and the `quality` family of `wingbox gate`.
"""
from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
import hashlib
import json
import os
import re
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Sequence

if __package__:
    from . import code_graph_search as _cgs
    from . import dead_code as _dead_code
    from . import dispatch_roots as _dispatch_roots
    from . import gate_cache as _gate_cache
    from . import perf_checks as _perf_checks
    from . import static_calls as _static_calls
else:
    import code_graph_search as _cgs  # type: ignore[no-redef]
    import dead_code as _dead_code  # type: ignore[no-redef]
    import dispatch_roots as _dispatch_roots  # type: ignore[no-redef]
    import gate_cache as _gate_cache  # type: ignore[no-redef]
    import perf_checks as _perf_checks  # type: ignore[no-redef]
    import static_calls as _static_calls  # type: ignore[no-redef]


DEFAULT_MAX_MIXED_BOOL_OPS = 3
DEFAULT_MAX_COMPLEXITY = 15
DEFAULT_MAX_NESTING = 5
DEFAULT_MIN_DUP_LINES = 10
DEFAULT_MIN_DUP_TOKENS = 45

_PYTHON_LANGS = frozenset({"py", "python"})
_INDENT_LANGS = frozenset({"py", "python", "rb", "ruby"})
_CALLABLE_KINDS = frozenset({"fn", "func", "function", "method"})

# Branching tokens for cyclomatic complexity across C-family, TS/JS, Python, Rust, Go, Ruby, PHP, Java, C#.
_BRANCH_RE_CFAMILY = re.compile(
    r"\b(?:if|else\s+if|for|foreach|while|case|catch)\b|&&|\|\||\?\?|\?(?![.?:\w])"
)
_BRANCH_RE_PYTHON = re.compile(
    r"\b(?:if|elif|for|while|except|and|or|case)\b"
)
_BRANCH_RE_RUBY = re.compile(
    r"\b(?:if|elsif|unless|for|while|until|when|rescue|and|or)\b|&&|\|\|"
)

# Keywords preserved during structural clone normalization (identifiers become `ID`).
_CLONE_KEYWORDS = frozenset(
    {
        "if", "else", "elif", "elsif", "unless", "for", "foreach", "while", "do",
        "switch", "case", "default", "match", "when", "try", "catch", "except",
        "finally", "rescue", "return", "throw", "raise", "yield", "await", "async",
        "break", "continue", "function", "fn", "def", "func", "class", "struct",
        "interface", "enum", "trait", "impl", "const", "let", "var", "val", "mut",
        "pub", "public", "private", "protected", "static", "readonly", "export",
        "new", "null", "nil", "none", "None", "true", "false", "True", "False",
        "and", "or", "not", "in", "of", "is", "as", "typeof", "instanceof",
    }
)

_TOKEN_RE = re.compile(
    r"&&|\|\||\?\?|===|!==|==|!=|<=|>=|=>|->|::|\+=|-=|\*=|/=|"
    r"[A-Za-z_$][A-Za-z0-9_$]*|"
    r"\d+(?:\.\d+)?|"
    r"[{}()\[\].,;:+\-*/%<>!?=&|^~]"
)

_IMPORT_OR_BOILERPLATE_RE = re.compile(
    r"^\s*(?:import\b|export\s+(?:type\s+)?\{|export\s+\*\s+from\b|from\s+\S+\s+import\b|"
    r"use\s+[A-Za-z0-9_:]+|using\s+[A-Za-z0-9_.]+|#include\b|package\s+\S+|require\s*\(|"
    r"module\.exports\b|interface\s+\w|type\s+\w+\s*=)"
)

_C_BOOL_OP_RE = re.compile(r"&&|\|\|")
_PY_BOOL_OP_RE = re.compile(r"\band\b|\bor\b")


@dataclass(frozen=True)
class BooleanHazard:
    """One COMP001 mixed boolean precedence finding."""

    file: str
    line: int
    end_line: int
    operator_count: int
    snippet: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": "COMP001",
            "file": self.file,
            "line": self.line,
            "end_line": self.end_line,
            "operator_count": self.operator_count,
            "snippet": self.snippet,
        }


@dataclass(frozen=True)
class ComplexityHotspot:
    """One COMP002 high cyclomatic complexity / deep nesting function finding."""

    file: str
    module: str
    symbol: str
    line: int
    end_line: int
    loc: int
    complexity: int
    max_nesting: int
    lang: str

    @property
    def qualified(self) -> str:
        return f"{self.module}::{self.symbol}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": "COMP002",
            "qualified": self.qualified,
            "file": self.file,
            "module": self.module,
            "symbol": self.symbol,
            "line": self.line,
            "end_line": self.end_line,
            "loc": self.loc,
            "complexity": self.complexity,
            "max_nesting": self.max_nesting,
            "lang": self.lang,
        }


@dataclass(frozen=True)
class DuplicateBlock:
    """One DUP001 structural duplicate code pair."""

    file_a: str
    start_a: int
    end_a: int
    file_b: str
    start_b: int
    end_b: int
    lines: int
    tokens: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": "DUP001",
            "file_a": self.file_a,
            "start_a": self.start_a,
            "end_a": self.end_a,
            "file_b": self.file_b,
            "start_b": self.start_b,
            "end_b": self.end_b,
            "lines": self.lines,
            "tokens": self.tokens,
        }


@dataclass(frozen=True)
class QualityReport:
    """Unified quality analysis report (`wingbox quality`)."""

    root: str
    checked_files: tuple[str, ...]
    boolean_hazards: tuple[BooleanHazard, ...]
    complexity_hotspots: tuple[ComplexityHotspot, ...]
    duplicate_blocks: tuple[DuplicateBlock, ...]
    dead_symbols: tuple[_dead_code.DeadSymbol, ...]
    perf_hotspots: tuple[_perf_checks.PerfHotspot, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "root": self.root,
            "checked_files": list(self.checked_files),
            "boolean_hazards": [h.to_dict() for h in self.boolean_hazards],
            "complexity_hotspots": [c.to_dict() for c in self.complexity_hotspots],
            "duplicate_blocks": [d.to_dict() for d in self.duplicate_blocks],
            "dead_symbols": [s.to_dict() for s in self.dead_symbols],
            "perf_hotspots": [p.to_dict() for p in self.perf_hotspots],
            "summary": {
                "checked_files": len(self.checked_files),
                "boolean_hazards": len(self.boolean_hazards),
                "complexity_hotspots": len(self.complexity_hotspots),
                "duplicate_blocks": len(self.duplicate_blocks),
                "dead_symbols": len(self.dead_symbols),
                "perf_hotspots": len(self.perf_hotspots),
            },
        }


_PY_STRIP_RE = re.compile(
    r"#[^\n]*"
    r'|"""(?:\\[\s\S]|[^\\])*?"""'
    r"|'''(?:\\[\s\S]|[^\\])*?'''"
    r'|"(?:\\.|[^"\\\n])*"'
    r"|'(?:\\.|[^'\\\n])*'"
)


def _strip_all_comments_and_strings(content: str, lang: str) -> str:
    """Replace comments and string literals with spaces/STR placeholders while preserving lines."""
    lang_l = lang.lower()
    if lang_l in _PYTHON_LANGS:
        pattern = _PY_STRIP_RE
        use_hash, use_slash = True, False
    else:
        pattern = _dispatch_roots._COMMENT_OR_STRING_RE
        use_hash = (not lang_l) or (lang_l in ("py", "python", "rb", "ruby", "php"))
        use_slash = (not lang_l) or (lang_l not in ("py", "python", "rb", "ruby"))

    def _replace(match: re.Match[str]) -> str:
        tok = match.group(0)
        if tok.startswith("#"):
            return _dispatch_roots._blank_preserving_newlines(tok) if use_hash else tok
        if tok.startswith("//") or tok.startswith("/*"):
            return _dispatch_roots._blank_preserving_newlines(tok) if use_slash else tok
        # Preserve newlines inside multiline strings, mark literal cleanly as `""`
        newlines = tok.count("\n")
        return '""' + ("\n" * newlines)

    return pattern.sub(_replace, content)


def detect_boolean_hazards(
    rel_file: str,
    content: str,
    lang: str,
    max_mixed_ops: int = DEFAULT_MAX_MIXED_BOOL_OPS,
    *,
    stripped: Optional[str] = None,
) -> tuple[BooleanHazard, ...]:
    """Detect mixed `&&`/`||` (or Python `and`/`or`) expressions exceeding `max_mixed_ops`."""
    if stripped is None:
        stripped = _strip_all_comments_and_strings(content, lang)
    raw_lines = content.splitlines()
    clean_lines = stripped.splitlines()
    op_re = _PY_BOOL_OP_RE if lang.lower() in _PYTHON_LANGS else _C_BOOL_OP_RE

    hazards: list[BooleanHazard] = []
    idx = 0
    total = len(clean_lines)
    while idx < total:
        line_text = clean_lines[idx]
        if not op_re.search(line_text):
            idx += 1
            continue

        # Accumulate multi-line boolean expression continuation lines
        start_idx = idx
        end_idx = idx
        combined = line_text
        while end_idx + 1 < total:
            tail = clean_lines[end_idx].rstrip()
            nxt = clean_lines[end_idx + 1].lstrip()
            continues = (
                tail.endswith(("&&", "||", "and", "or", "(", "\\"))
                or nxt.startswith(("&&", "||", "and ", "or "))
            )
            if not continues:
                break
            end_idx += 1
            combined += " " + clean_lines[end_idx]

        ops = op_re.findall(combined)
        distinct = set(ops)
        if len(ops) > max_mixed_ops and len(distinct) >= 2:
            snippet = " ".join(raw_lines[start_idx : end_idx + 1]).strip()[:160]
            hazards.append(
                BooleanHazard(
                    file=rel_file,
                    line=start_idx + 1,
                    end_line=end_idx + 1,
                    operator_count=len(ops),
                    snippet=snippet,
                )
            )
        idx = end_idx + 1

    return tuple(hazards)


def compute_function_metrics(
    body_lines: Sequence[str],
    lang: str,
    *,
    already_stripped: bool = False,
) -> tuple[int, int]:
    """Return `(cyclomatic_complexity, max_nesting_depth)` for a function body."""
    if not body_lines:
        return 1, 0
    lang_l = lang.lower()
    joined = "\n".join(body_lines)
    stripped = joined if already_stripped else _strip_all_comments_and_strings(joined, lang_l)

    if lang_l in _PYTHON_LANGS:
        branch_count = len(_BRANCH_RE_PYTHON.findall(stripped))
        base_indent: Optional[int] = None
        indent_stack: list[int] = []
        max_nesting = 0
        for raw_line in stripped.splitlines():
            s = raw_line.strip()
            if not s or s.startswith("#"):
                continue
            indent = len(raw_line) - len(raw_line.lstrip(" \t"))
            if base_indent is None:
                base_indent = indent
                continue
            rel = max(0, indent - base_indent)
            while indent_stack and indent_stack[-1] >= rel:
                indent_stack.pop()
            if rel > 0:
                indent_stack.append(rel)
                if len(indent_stack) > max_nesting:
                    max_nesting = len(indent_stack)
        # Subtract 1 for the function body's own top-level indentation
        return 1 + branch_count, max(0, max_nesting - 1)

    if lang_l in ("rb", "ruby"):
        branch_count = len(_BRANCH_RE_RUBY.findall(stripped))
        depth = 0
        max_depth = 0
        open_re = re.compile(r"\b(?:if|unless|case|while|until|for|begin|do)\b")
        close_re = re.compile(r"\bend\b")
        for line in stripped.splitlines()[1:]:
            opens = len(open_re.findall(line))
            closes = len(close_re.findall(line))
            depth = max(0, depth + opens - closes)
            if depth > max_depth:
                max_depth = depth
        return 1 + branch_count, max_depth

    branch_count = len(_BRANCH_RE_CFAMILY.findall(stripped))
    depth = 0
    max_depth = 0
    for ch in stripped:
        if ch == "{":
            depth += 1
            if depth > max_depth:
                max_depth = depth
        elif ch == "}":
            depth = max(0, depth - 1)
    # Subtract 1 for the function's outer `{ ... }` block
    return 1 + branch_count, max(0, max_depth - 1)


def detect_complexity_hotspots(
    g: _cgs.CodeGraph,
    root: str,
    target_modules: Sequence[str],
    max_complexity: int = DEFAULT_MAX_COMPLEXITY,
    max_nesting: int = DEFAULT_MAX_NESTING,
) -> tuple[ComplexityHotspot, ...]:
    """Compute per-function cyclomatic complexity and max nesting depth for `target_modules`."""
    file_cache: dict[str, Optional[list[str]]] = {}
    span_cache: dict[str, tuple[_static_calls.EntitySpan, ...]] = {}
    hotspots: list[ComplexityHotspot] = []

    for mod_id in target_modules:
        abs_path = _static_calls._abs_file(g, root, mod_id)
        rel_path = _static_calls._rel_file(abs_path, root)
        if not rel_path or _dead_code.is_test_path(rel_path):
            continue
        lines = _static_calls._read_lines_cached(abs_path, file_cache)
        if not lines:
            continue
        spans = _static_calls.compute_module_spans(g, root, mod_id, file_cache, span_cache)
        for sp in spans:
            if sp.kind not in _CALLABLE_KINDS:
                continue
            body = lines[sp.start_line - 1 : sp.end_line]
            complexity, nesting = compute_function_metrics(body, sp.lang)
            if complexity >= max_complexity or nesting >= max_nesting:
                hotspots.append(
                    ComplexityHotspot(
                        file=rel_path,
                        module=mod_id,
                        symbol=sp.name,
                        line=sp.start_line,
                        end_line=sp.end_line,
                        loc=max(1, sp.end_line - sp.start_line + 1),
                        complexity=complexity,
                        max_nesting=nesting,
                        lang=sp.lang,
                    )
                )

    hotspots.sort(key=lambda h: (-h.complexity, -h.max_nesting, h.file, h.line, h.symbol))
    return tuple(hotspots)


def _normalize_line_tokens(stripped_line: str) -> tuple[str, ...]:
    """Normalize a comment/string-stripped code line into structural tokens."""
    if _IMPORT_OR_BOILERPLATE_RE.match(stripped_line):
        return ()
    raw_tokens = _TOKEN_RE.findall(stripped_line)
    if not raw_tokens:
        return ()
    # Ignore pure punctuation / closing brace lines (`}`, `});`, `],`, `pass`)
    if all(t in "{}()[];,." for t in raw_tokens):
        return ()
    norm: list[str] = []
    for tok in raw_tokens:
        if tok == '""':
            norm.append("STR")
        elif tok[0].isdigit():
            norm.append("NUM")
        elif tok in _CLONE_KEYWORDS:
            norm.append(tok)
        elif tok[0].isalpha() or tok[0] in "_$":
            norm.append("ID")
        else:
            norm.append(tok)
    return tuple(norm)


def _tokenize_file_for_clones(
    rel_file: str,
    content: str,
    lang: str,
    *,
    stripped: Optional[str] = None,
) -> list[tuple[int, str, int]]:
    """Return list of `(1_based_line, normalized_line_sig, token_count)` for meaningful code lines."""
    if stripped is None:
        stripped = _strip_all_comments_and_strings(content, lang)
    rows: list[tuple[int, str, int]] = []
    for line_no, raw in enumerate(stripped.splitlines(), start=1):
        toks = _normalize_line_tokens(raw)
        if not toks:
            continue
        rows.append((line_no, " ".join(toks), len(toks)))
    return rows


def _detect_duplicates_from_rows(
    per_file: Mapping[str, Sequence[tuple[int, str, int]]],
    focus_files: Optional[set[str]] = None,
    min_lines: int = DEFAULT_MIN_DUP_LINES,
    min_tokens: int = DEFAULT_MIN_DUP_TOKENS,
    max_results: int = 50,
) -> tuple[DuplicateBlock, ...]:
    """Detect token-normalized structural code clones from pre-tokenized per-file rows."""
    # Index windows of length `min_lines` in deterministic sorted file order
    # Use the normalized window string directly as dict key (collision-free and ~10x faster than sha256 per window).
    buckets: dict[str, list[tuple[str, int, int]]] = {}  # sig -> [(file, row_idx, token_count)]
    for rel_file in sorted(per_file.keys()):
        rows = per_file[rel_file]
        n_rows = len(rows)
        if n_rows < min_lines:
            continue
        sigs = [r[1] for r in rows]
        toks = [r[2] for r in rows]
        # Rolling window token sum in O(1) per step
        tok_total = sum(toks[:min_lines])
        limit = n_rows - min_lines + 1
        for i in range(limit):
            if i > 0:
                tok_total += toks[i + min_lines - 1] - toks[i - 1]
            if tok_total >= min_tokens:
                sig = "\n".join(sigs[i : i + min_lines])
                bucket = buckets.get(sig)
                if bucket is None:
                    buckets[sig] = [(rel_file, i, tok_total)]
                elif len(bucket) < 12:  # cap pathological repetitive boilerplate tables
                    bucket.append((rel_file, i, tok_total))

    # Collect maximal matching pairs by extending matches greedily forward
    seen_pairs: set[tuple[str, int, str, int]] = set()
    raw_clones: list[DuplicateBlock] = []

    for occurrences in buckets.values():
        if len(occurrences) < 2:
            continue
        for idx_a in range(len(occurrences)):
            file_a, row_a, _ = occurrences[idx_a]
            rows_a = per_file[file_a]
            for idx_b in range(idx_a + 1, len(occurrences)):
                file_b, row_b, _ = occurrences[idx_b]
                if focus_files is not None and (file_a not in focus_files and file_b not in focus_files):
                    continue
                if file_a == file_b and abs(row_a - row_b) < min_lines:
                    continue
                # Canonical order
                if (file_a, row_a) > (file_b, row_b):
                    file_a, row_a, file_b, row_b = file_b, row_b, file_a, row_a
                    rows_a = per_file[file_a]
                rows_b = per_file[file_b]

                # Skip if already part of a match starting 1 line earlier (maximal left extension)
                if row_a > 0 and row_b > 0 and rows_a[row_a - 1][1] == rows_b[row_b - 1][1]:
                    continue

                # Extend forward as far as normalized lines match
                length = min_lines
                while (
                    row_a + length < len(rows_a)
                    and row_b + length < len(rows_b)
                    and rows_a[row_a + length][1] == rows_b[row_b + length][1]
                ):
                    if file_a == file_b and row_a + length >= row_b:
                        break
                    length += 1

                start_a = rows_a[row_a][0]
                end_a = rows_a[row_a + length - 1][0]
                start_b = rows_b[row_b][0]
                end_b = rows_b[row_b + length - 1][0]
                tok_sum = sum(rows_a[row_a + k][2] for k in range(length))
                pair_key = (file_a, start_a, file_b, start_b)
                if pair_key in seen_pairs:
                    continue
                seen_pairs.add(pair_key)
                raw_clones.append(
                    DuplicateBlock(
                        file_a=file_a,
                        start_a=start_a,
                        end_a=end_a,
                        file_b=file_b,
                        start_b=start_b,
                        end_b=end_b,
                        lines=length,
                        tokens=tok_sum,
                    )
                )

    raw_clones.sort(key=lambda d: (-d.lines, -d.tokens, d.file_a, d.start_a, d.file_b, d.start_b))
    # Suppress clones fully subsumed by a larger clone between the same file pair
    deduped: list[DuplicateBlock] = []
    for cand in raw_clones:
        subsumed = False
        for kept in deduped:
            if (
                kept.file_a == cand.file_a
                and kept.file_b == cand.file_b
                and kept.start_a <= cand.start_a
                and kept.end_a >= cand.end_a
                and kept.start_b <= cand.start_b
                and kept.end_b >= cand.end_b
            ):
                subsumed = True
                break
        if not subsumed:
            deduped.append(cand)
            if len(deduped) >= max_results:
                break
    return tuple(deduped)


def detect_duplicate_blocks(
    files_content: Sequence[tuple[str, str, str]],  # (rel_file, content, lang)
    focus_files: Optional[set[str]] = None,
    min_lines: int = DEFAULT_MIN_DUP_LINES,
    min_tokens: int = DEFAULT_MIN_DUP_TOKENS,
    max_results: int = 50,
) -> tuple[DuplicateBlock, ...]:
    """Detect token-normalized structural code clones using sliding-window hashing."""
    per_file: dict[str, list[tuple[int, str, int]]] = {}
    for rel_file, content, lang in files_content:
        if _dead_code.is_test_path(rel_file):
            continue
        rows = _tokenize_file_for_clones(rel_file, content, lang)
        if len(rows) >= min_lines:
            per_file[rel_file] = rows
    return _detect_duplicates_from_rows(
        per_file,
        focus_files=focus_files,
        min_lines=min_lines,
        min_tokens=min_tokens,
        max_results=max_results,
    )


def _analyze_quality_file_item(
    mod_id: str,
    abs_path: str,
    rel_path: str,
    lang: str,
    entities: list[tuple[str, str, int]],
    exports_list: list[str],
    max_complexity: int,
    max_nesting: int,
    max_mixed_bool_ops: int,
    content: Optional[str] = None,
) -> Optional[tuple[str, list[list[Any]], list[list[Any]], list[list[Any]], list[list[Any]]]]:
    """Compute `(rel_path, hazards_raw, hotspots_raw, clone_rows_raw, perf_raw)` in one pass for a non-test file."""
    if content is None:
        try:
            with open(abs_path, "r", encoding="utf-8", errors="replace") as handle:
                content = handle.read()
        except OSError:
            return None

    stripped = _strip_all_comments_and_strings(content, lang)
    raw_lines = content.splitlines()

    # 1. COMP001 boolean hazards
    hazards_objs = detect_boolean_hazards(
        rel_path, content, lang, max_mixed_ops=max_mixed_bool_ops, stripped=stripped
    )
    hazards_raw = [
        [h.file, h.line, h.end_line, h.operator_count, h.snippet]
        for h in hazards_objs
    ]

    # 2. COMP002 cyclomatic complexity & deep nesting (per-callable body strip for exact v0.26.2 parity)
    hotspots_raw: list[list[Any]] = []
    if raw_lines:
        spans = _static_calls.compute_module_spans_from_data(
            mod_id,
            rel_path,
            lang,
            raw_lines,
            entities,
            set(exports_list),
            stripped_lines=None,
        )
        for sp in spans:
            if sp.kind not in _CALLABLE_KINDS:
                continue
            body_raw = raw_lines[sp.start_line - 1 : sp.end_line]
            complexity, nesting = compute_function_metrics(
                body_raw, sp.lang, already_stripped=False
            )
            if complexity >= max_complexity or nesting >= max_nesting:
                hotspots_raw.append(
                    [
                        rel_path,
                        mod_id,
                        sp.name,
                        sp.start_line,
                        sp.end_line,
                        max(1, sp.end_line - sp.start_line + 1),
                        complexity,
                        nesting,
                        sp.lang,
                    ]
                )

    # 3. DUP001 normalized clone rows (reuses stripped!)
    clone_rows_raw = [
        [ln, sig, tok_n]
        for ln, sig, tok_n in _tokenize_file_for_clones(rel_path, content, lang, stripped=stripped)
    ]

    # 4. PERF001/PERF002 frontend layout-thrashing & Canvas 2D hotspots (JS/TS/JSX/TSX/HTML)
    perf_objs = _perf_checks.detect_perf_hotspots(rel_path, content, lang)
    perf_raw = [
        [p.rule_id, p.file, p.line, p.end_line, p.kind, p.symbol, p.message, p.hint]
        for p in perf_objs
    ]
    return rel_path, hazards_raw, hotspots_raw, clone_rows_raw, perf_raw


def _analyze_quality_batch_worker(
    args: tuple[
        list[tuple[str, str, str, str, list[tuple[str, str, int]], list[str]]],
        int,
        int,
        int,
    ],
) -> list[tuple[str, list[list[Any]], list[list[Any]], list[list[Any]], list[list[Any]]]]:
    """Top-level picklable worker batch for parallel COMP001/COMP002/DUP001/PERF001/PERF002 analysis."""
    items, max_complexity, max_nesting, max_mixed_bool_ops = args
    results: list[tuple[str, list[list[Any]], list[list[Any]], list[list[Any]], list[list[Any]]]] = []
    for mod_id, abs_path, rel_path, lang, entities, exports_list in items:
        res = _analyze_quality_file_item(
            mod_id,
            abs_path,
            rel_path,
            lang,
            entities,
            exports_list,
            max_complexity,
            max_nesting,
            max_mixed_bool_ops,
        )
        if res is not None:
            results.append(res)
    return results


def _matches_path_filter(rel_path: str, exact_filter_set: frozenset[str]) -> bool:
    """Return True if `rel_path` matches a file or any ancestor directory in `exact_filter_set`."""
    if rel_path in exact_filter_set:
        return True
    idx = rel_path.find("/")
    while idx != -1:
        if rel_path[:idx] in exact_filter_set:
            return True
        idx = rel_path.find("/", idx + 1)
    return False


def analyze_quality(
    g: _cgs.CodeGraph,
    root: str,
    files: Optional[Sequence[str]] = None,
    max_complexity: int = DEFAULT_MAX_COMPLEXITY,
    max_nesting: int = DEFAULT_MAX_NESTING,
    max_mixed_bool_ops: int = DEFAULT_MAX_MIXED_BOOL_OPS,
    min_dup_lines: int = DEFAULT_MIN_DUP_LINES,
    min_dup_tokens: int = DEFAULT_MIN_DUP_TOKENS,
    include_dead: bool = True,
    *,
    jobs: Optional[int] = None,
    gate_cache: Optional[Any] = None,
    text_cache: Optional[dict[str, Optional[str]]] = None,
    is_full_repo: bool = False,
) -> QualityReport:
    """Run unified complexity, boolean-precedence, duplicate-block, and dead-export analysis."""
    effective_jobs = _gate_cache.resolve_jobs(jobs) if jobs is not None else 1
    cache_active = gate_cache is not None and bool(getattr(gate_cache, "enabled", True))
    norm_filter: Optional[tuple[str, ...]] = (
        tuple(p.replace("\\", "/").lstrip("./").rstrip("/") for p in files if p.strip())
        if files
        else None
    )
    exact_filter_set: frozenset[str] = frozenset(norm_filter) if norm_filter else frozenset()

    all_modules = sorted(g.nodes.keys())
    focus_rel_set: set[str] = set()
    focus_dirs: set[str] = set()
    neighbor_mods: set[str] = set()
    mod_paths: list[tuple[str, str, str, str]] = []  # (mod_id, abs_path, rel_path, lang)

    for mod_id in all_modules:
        abs_path = _static_calls._abs_file(g, root, mod_id)
        rel_path = _static_calls._rel_file(abs_path, root)
        if not rel_path:
            continue
        if not cache_active and not os.path.isfile(abs_path):
            continue
        lang = g.module_lang(mod_id)
        mod_paths.append((mod_id, abs_path, rel_path, lang))
        if norm_filter is None:
            in_focus = True
        else:
            in_focus = _matches_path_filter(rel_path, exact_filter_set)
        if in_focus:
            focus_rel_set.add(rel_path)
            focus_dirs.add(os.path.dirname(rel_path))
            for e in g.edges_from.get(mod_id, ()):
                neighbor_mods.add(e.target.split("::")[0])
            for e in g.edges_to.get(mod_id, ()):
                neighbor_mods.add(e.source.split("::")[0])

    # When scoped to a diff/subset on a large repository, bound clone corpus to focused files +
    # same-directory siblings + 1-hop graph neighbors (fast O(K) instead of reading 5,000+ files).
    bounded_clone_scope = (not is_full_repo and norm_filter is not None and len(mod_paths) > 300)
    selected_mods: list[tuple[str, str, str, str]] = []
    for mod_id, abs_path, rel_path, lang in mod_paths:
        if _dead_code.is_test_path(rel_path):
            continue
        if bounded_clone_scope:
            if (
                rel_path not in focus_rel_set
                and mod_id not in neighbor_mods
                and os.path.dirname(rel_path) not in focus_dirs
            ):
                continue
        selected_mods.append((mod_id, abs_path, rel_path, lang))

    # Build deterministic config key for SHA-256 per-file cache
    q_cfg_sig = _gate_cache.config_digest(
        [max_complexity, max_nesting, max_mixed_bool_ops]
    )
    section_key = f"quality:{q_cfg_sig}"

    per_file_results: dict[
        str, tuple[list[list[Any]], list[list[Any]], list[list[Any]], list[list[Any]]]
    ] = {}
    uncached_items: list[tuple[str, str, str, str, list[tuple[str, str, int]], list[str]]] = []
    sha_by_rel: dict[str, Optional[str]] = {}
    ent_sig_by_rel: dict[str, str] = {}

    for mod_id, abs_path, rel_path, lang in selected_mods:
        entities = [(e.name, e.kind, e.line) for e in g.entities.get(mod_id, ())]
        if cache_active:
            sha = gate_cache.file_sha256(rel_path)
            if sha is None:
                continue
            sha_by_rel[rel_path] = sha
            ent_sig = _gate_cache.config_digest([lang, [[e[0], e[1], e[2]] for e in entities]])
            ent_sig_by_rel[rel_path] = ent_sig
            cached = gate_cache.get_section(rel_path, sha, section_key)
            if (
                isinstance(cached, dict)
                and cached.get("e") == ent_sig
                and "h" in cached
                and "c" in cached
                and "r" in cached
                and "p" in cached
            ):
                per_file_results[rel_path] = (cached["h"], cached["c"], cached["r"], cached["p"])
                continue
        exports_list = list(g.exports.get(mod_id, ()))
        uncached_items.append((mod_id, abs_path, rel_path, lang, entities, exports_list))

    # Evaluate uncached files (parallel via ProcessPoolExecutor when jobs > 1 and batch is large enough)
    if uncached_items:
        ran_parallel = False
        if effective_jobs > 1 and len(uncached_items) >= 48:
            chunk_count = min(len(uncached_items), effective_jobs * 2)
            chunk_size = max(1, (len(uncached_items) + chunk_count - 1) // chunk_count)
            batches = [
                (uncached_items[i : i + chunk_size], max_complexity, max_nesting, max_mixed_bool_ops)
                for i in range(0, len(uncached_items), chunk_size)
            ]
            try:
                mapped_q = (
                    gate_cache.map_batches(_analyze_quality_batch_worker, batches, effective_jobs)
                    if gate_cache is not None and hasattr(gate_cache, "map_batches")
                    else None
                )
                if mapped_q is None:
                    with _gate_cache.make_process_pool(effective_jobs) as pool:
                        mapped_q = list(pool.map(_analyze_quality_batch_worker, batches))
                for batch_res in mapped_q:
                    for rel_path, hz_raw, hs_raw, rows_raw, perf_raw in batch_res:
                        per_file_results[rel_path] = (hz_raw, hs_raw, rows_raw, perf_raw)
                        if cache_active:
                            gate_cache.put_section(
                                rel_path,
                                sha_by_rel.get(rel_path),
                                section_key,
                                {
                                    "e": ent_sig_by_rel.get(rel_path, ""),
                                    "h": hz_raw,
                                    "c": hs_raw,
                                    "r": rows_raw,
                                    "p": perf_raw,
                                },
                            )
                ran_parallel = True
            except (OSError, RuntimeError, PermissionError):
                ran_parallel = False

        if not ran_parallel:
            for mod_id, abs_path, rel_path, lang, entities, exports_list in uncached_items:
                pre_content = text_cache.get(rel_path) if text_cache is not None else None
                res = _analyze_quality_file_item(
                    mod_id,
                    abs_path,
                    rel_path,
                    lang,
                    entities,
                    exports_list,
                    max_complexity,
                    max_nesting,
                    max_mixed_bool_ops,
                    content=pre_content,
                )
                if res is not None:
                    r_rel, hz_raw, hs_raw, rows_raw, perf_raw = res
                    per_file_results[r_rel] = (hz_raw, hs_raw, rows_raw, perf_raw)
                    if cache_active:
                        gate_cache.put_section(
                            r_rel,
                            sha_by_rel.get(r_rel),
                            section_key,
                            {
                                "e": ent_sig_by_rel.get(r_rel, ""),
                                "h": hz_raw,
                                "c": hs_raw,
                                "r": rows_raw,
                                "p": perf_raw,
                            },
                        )

    # Assemble deterministic results in sorted file order
    hazards: list[BooleanHazard] = []
    hotspots: list[ComplexityHotspot] = []
    perf_hotspots: list[_perf_checks.PerfHotspot] = []
    clone_rows_by_file: dict[str, list[tuple[int, str, int]]] = {}

    for rel_path in sorted(per_file_results.keys()):
        hz_raw, hs_raw, rows_raw, perf_raw = per_file_results[rel_path]
        if rel_path in focus_rel_set:
            for item in hz_raw:
                hazards.append(
                    BooleanHazard(
                        file=item[0],
                        line=int(item[1]),
                        end_line=int(item[2]),
                        operator_count=int(item[3]),
                        snippet=str(item[4]),
                    )
                )
            for item in hs_raw:
                hotspots.append(
                    ComplexityHotspot(
                        file=item[0],
                        module=item[1],
                        symbol=item[2],
                        line=int(item[3]),
                        end_line=int(item[4]),
                        loc=int(item[5]),
                        complexity=int(item[6]),
                        max_nesting=int(item[7]),
                        lang=item[8],
                    )
                )
            for item in perf_raw:
                perf_hotspots.append(
                    _perf_checks.PerfHotspot(
                        rule_id=str(item[0]),
                        file=str(item[1]),
                        line=int(item[2]),
                        end_line=int(item[3]),
                        kind=str(item[4]),
                        symbol=str(item[5]),
                        message=str(item[6]),
                        hint=str(item[7]),
                    )
                )
        if len(rows_raw) >= min_dup_lines:
            clone_rows_by_file[rel_path] = [(int(r[0]), str(r[1]), int(r[2])) for r in rows_raw]

    # Also scan standalone HTML templates with inline <script> blocks for PERF001/PERF002
    # (HTML files are not code-graph modules, so they would otherwise bypass JS/TS perf checks).
    html_candidates: list[tuple[str, str]] = []
    if norm_filter is not None and not is_full_repo:
        for rel_f in sorted(norm_filter):
            ext = os.path.splitext(rel_f)[1].lower()
            if ext not in (".html", ".htm") or _dead_code.is_test_path(rel_f):
                continue
            abs_f = os.path.join(root, rel_f)
            if os.path.isfile(abs_f):
                html_candidates.append((rel_f, abs_f))
    else:
        skip_dirs = _gate_cache._MERKLE_SKIP_DIRS | _gate_cache._MERKLE_ROOT_ONLY_SKIP_DIRS
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d not in skip_dirs)
            for fname in sorted(filenames):
                ext = os.path.splitext(fname)[1].lower()
                if ext not in (".html", ".htm"):
                    continue
                abs_f = os.path.join(dirpath, fname)
                rel_f = os.path.relpath(abs_f, root).replace("\\", "/")
                if _dead_code.is_test_path(rel_f) or "/fixtures/" in ("/" + rel_f):
                    continue
                html_candidates.append((rel_f, abs_f))

    for rel_f, abs_f in html_candidates:
        if rel_f in per_file_results:
            continue
        html_perf_raw: Optional[list[list[Any]]] = None
        html_sha: Optional[str] = None
        if cache_active:
            html_sha = gate_cache.file_sha256(rel_f)
            if html_sha is not None:
                cached_p = gate_cache.get_section(rel_f, html_sha, "perf_html")
                if isinstance(cached_p, list):
                    html_perf_raw = cached_p
        if html_perf_raw is None:
            try:
                with open(abs_f, "r", encoding="utf-8", errors="replace") as fh:
                    html_txt = fh.read()
            except OSError:
                continue
            if "<script" not in html_txt.lower():
                html_perf_raw = []
            else:
                html_perf_raw = [
                    [p.rule_id, p.file, p.line, p.end_line, p.kind, p.symbol, p.message, p.hint]
                    for p in _perf_checks.detect_perf_hotspots(rel_f, html_txt, "html")
                ]
            if cache_active and html_sha is not None:
                gate_cache.put_section(rel_f, html_sha, "perf_html", html_perf_raw)
        for item in html_perf_raw:
            perf_hotspots.append(
                _perf_checks.PerfHotspot(
                    rule_id=str(item[0]),
                    file=str(item[1]),
                    line=int(item[2]),
                    end_line=int(item[3]),
                    kind=str(item[4]),
                    symbol=str(item[5]),
                    message=str(item[6]),
                    hint=str(item[7]),
                )
            )

    hazards.sort(key=lambda h: (h.file, h.line, h.end_line))
    hotspots.sort(key=lambda h: (-h.complexity, -h.max_nesting, h.file, h.line, h.symbol))
    perf_hotspots.sort(key=lambda p: (p.file, p.line, p.rule_id, p.kind))

    # 3. DUP001 structural duplicates across repo touching at least one focused file
    dups: Optional[tuple[DuplicateBlock, ...]] = None
    dup_cache_key: Optional[str] = None
    if cache_active and (is_full_repo or norm_filter is None):
        tree_sig_parts = [
            f"{rel}:{sha_by_rel.get(rel, '')}" for rel in sorted(per_file_results.keys())
        ]
        if norm_filter is not None:
            tree_sig_parts.append("\x01FOCUS\x01")
            tree_sig_parts.extend(sorted(focus_rel_set))
        tree_sig_src = "\0".join(tree_sig_parts)
        dup_cache_key = (
            f"dup001:{min_dup_lines}:{min_dup_tokens}:"
            f"{hashlib.sha256(tree_sig_src.encode('utf-8', errors='surrogatepass')).hexdigest()[:16]}"
        )
        cached_dups = gate_cache.get_meta(dup_cache_key)
        if isinstance(cached_dups, list):
            dups = tuple(
                DuplicateBlock(
                    file_a=r[0], start_a=int(r[1]), end_a=int(r[2]),
                    file_b=r[3], start_b=int(r[4]), end_b=int(r[5]),
                    lines=int(r[6]), tokens=int(r[7]),
                )
                for r in cached_dups
            )
    if dups is None:
        dups = _detect_duplicates_from_rows(
            clone_rows_by_file,
            focus_files=focus_rel_set if norm_filter is not None else None,
            min_lines=min_dup_lines,
            min_tokens=min_dup_tokens,
        )
        if cache_active and dup_cache_key is not None:
            if hasattr(gate_cache, "evict_meta_prefix"):
                gate_cache.evict_meta_prefix("dup001:", keep=1)
            gate_cache.put_meta(
                dup_cache_key,
                [
                    [d.file_a, d.start_a, d.end_a, d.file_b, d.start_b, d.end_b, d.lines, d.tokens]
                    for d in dups
                ],
            )

    # 4. Dead exports (optional)
    dead_symbols: tuple[_dead_code.DeadSymbol, ...] = ()
    if include_dead:
        dead_res = _dead_code.find_dead_code(
            g, root, paths=norm_filter, gate_cache=gate_cache, jobs=effective_jobs, text_cache=text_cache
        )
        dead_symbols = dead_res.dead_symbols

    return QualityReport(
        root=root,
        checked_files=tuple(sorted(focus_rel_set)),
        boolean_hazards=tuple(hazards),
        complexity_hotspots=tuple(hotspots),
        duplicate_blocks=dups,
        dead_symbols=dead_symbols,
        perf_hotspots=tuple(perf_hotspots),
    )


def _sexp_str(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{escaped}"'


def format_quality(report: QualityReport, fmt: str = "sexp") -> str:
    if fmt == "json":
        return json.dumps(report.to_dict(), indent=2)
    if fmt == "human":
        lines = [
            f"Quality report ({len(report.checked_files)} files): "
            f"{len(report.complexity_hotspots)} complexity hotspots, "
            f"{len(report.boolean_hazards)} boolean hazards, "
            f"{len(report.duplicate_blocks)} duplicate blocks, "
            f"{len(report.dead_symbols)} dead exports, "
            f"{len(report.perf_hotspots)} perf hotspots"
        ]
        if report.complexity_hotspots:
            lines.append("\nComplexity hotspots (COMP002):")
            for h in report.complexity_hotspots:
                lines.append(
                    f"  {h.file}:{h.line}-{h.end_line}  {h.symbol}  cc={h.complexity} nesting={h.max_nesting} loc={h.loc}"
                )
        if report.boolean_hazards:
            lines.append("\nMixed boolean precedence hazards (COMP001):")
            for b in report.boolean_hazards:
                lines.append(f"  {b.file}:{b.line}  ({b.operator_count} mixed ops)  {b.snippet}")
        if report.duplicate_blocks:
            lines.append("\nStructural duplicate blocks (DUP001):")
            for d in report.duplicate_blocks:
                lines.append(
                    f"  {d.file_a}:{d.start_a}-{d.end_a} <-> {d.file_b}:{d.start_b}-{d.end_b}  "
                    f"({d.lines} lines, {d.tokens} tokens)"
                )
        if report.dead_symbols:
            lines.append("\nDead / unused exports (DEAD001):")
            for s in report.dead_symbols:
                lines.append(f"  [{s.reason}] {s.file}:{s.line}  {s.kind} {s.symbol}")
        if report.perf_hotspots:
            lines.append("\nUI/Canvas performance hotspots (PERF001/PERF002):")
            for p in report.perf_hotspots:
                lines.append(f"  [{p.rule_id}:{p.kind}] {p.file}:{p.line}-{p.end_line}  {p.symbol}  {p.message}")
        return "\n".join(lines)

    lines = [
        f"(quality :files {len(report.checked_files)} "
        f":complexity {len(report.complexity_hotspots)} "
        f":boolean-hazards {len(report.boolean_hazards)} "
        f":duplicates {len(report.duplicate_blocks)} "
        f":dead {len(report.dead_symbols)} "
        f":perf {len(report.perf_hotspots)}"
    ]
    for h in report.complexity_hotspots:
        lines.append(
            f" (complexity {_sexp_str(h.qualified)} :file {_sexp_str(h.file)} :line {h.line} "
            f":end-line {h.end_line} :cc {h.complexity} :nesting {h.max_nesting} :loc {h.loc})"
        )
    for b in report.boolean_hazards:
        lines.append(
            f" (boolean-hazard {_sexp_str(b.file)} :line {b.line} :end-line {b.end_line} :ops {b.operator_count})"
        )
    for d in report.duplicate_blocks:
        lines.append(
            f" (duplicate {_sexp_str(d.file_a)} :lines {d.start_a} {d.end_a} "
            f":match {_sexp_str(d.file_b)} :match-lines {d.start_b} {d.end_b} "
            f":size {d.lines} :tokens {d.tokens})"
        )
    for s in report.dead_symbols:
        lines.append(
            f" (dead-symbol {_sexp_str(s.qualified)} :file {_sexp_str(s.file)} "
            f":line {s.line} :kind {s.kind} :reason {s.reason})"
        )
    for p in report.perf_hotspots:
        lines.append(
            f" (perf-hotspot {p.rule_id} :kind {p.kind} :file {_sexp_str(p.file)} "
            f":line {p.line} :end-line {p.end_line} :symbol {_sexp_str(p.symbol)})"
        )
    lines[-1] = lines[-1] + ")"
    return "\n".join(lines)
