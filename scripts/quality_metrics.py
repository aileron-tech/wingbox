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

import hashlib
import json
import os
import re
from dataclasses import dataclass
from typing import Any, Optional, Sequence

if __package__:
    from . import code_graph_search as _cgs
    from . import dead_code as _dead_code
    from . import dispatch_roots as _dispatch_roots
    from . import static_calls as _static_calls
else:
    import code_graph_search as _cgs  # type: ignore[no-redef]
    import dead_code as _dead_code  # type: ignore[no-redef]
    import dispatch_roots as _dispatch_roots  # type: ignore[no-redef]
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

    def to_dict(self) -> dict[str, Any]:
        return {
            "root": self.root,
            "checked_files": list(self.checked_files),
            "boolean_hazards": [h.to_dict() for h in self.boolean_hazards],
            "complexity_hotspots": [c.to_dict() for c in self.complexity_hotspots],
            "duplicate_blocks": [d.to_dict() for d in self.duplicate_blocks],
            "dead_symbols": [s.to_dict() for s in self.dead_symbols],
            "summary": {
                "checked_files": len(self.checked_files),
                "boolean_hazards": len(self.boolean_hazards),
                "complexity_hotspots": len(self.complexity_hotspots),
                "duplicate_blocks": len(self.duplicate_blocks),
                "dead_symbols": len(self.dead_symbols),
            },
        }


def _strip_all_comments_and_strings(content: str, lang: str) -> str:
    """Replace comments and string literals with spaces/STR placeholders while preserving lines."""
    lang_l = lang.lower()
    use_hash = (not lang_l) or (lang_l in ("py", "python", "rb", "ruby", "php"))
    use_slash = (not lang_l) or (lang_l not in ("py", "python", "rb", "ruby"))

    def _replace(match: re.Match[str]) -> str:
        tok = match.group(0)
        if tok.startswith("#"):
            return "".join("\n" if ch == "\n" else " " for ch in tok) if use_hash else tok
        if tok.startswith("//") or tok.startswith("/*"):
            return "".join("\n" if ch == "\n" else " " for ch in tok) if use_slash else tok
        # Preserve newlines inside multiline strings, mark literal cleanly as `""`
        newlines = tok.count("\n")
        return '""' + ("\n" * newlines)

    return _dispatch_roots._COMMENT_OR_STRING_RE.sub(_replace, content)


def detect_boolean_hazards(
    rel_file: str,
    content: str,
    lang: str,
    max_mixed_ops: int = DEFAULT_MAX_MIXED_BOOL_OPS,
) -> tuple[BooleanHazard, ...]:
    """Detect mixed `&&`/`||` (or Python `and`/`or`) expressions exceeding `max_mixed_ops`."""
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


def compute_function_metrics(body_lines: Sequence[str], lang: str) -> tuple[int, int]:
    """Return `(cyclomatic_complexity, max_nesting_depth)` for a function body."""
    if not body_lines:
        return 1, 0
    lang_l = lang.lower()
    joined = "\n".join(body_lines)
    stripped = _strip_all_comments_and_strings(joined, lang_l)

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

    hotspots.sort(key=lambda h: (-h.complexity, -h.max_nesting, h.file, h.line))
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


def _tokenize_file_for_clones(rel_file: str, content: str, lang: str) -> list[tuple[int, str, int]]:
    """Return list of `(1_based_line, normalized_line_sig, token_count)` for meaningful code lines."""
    stripped = _strip_all_comments_and_strings(content, lang)
    rows: list[tuple[int, str, int]] = []
    for line_no, raw in enumerate(stripped.splitlines(), start=1):
        toks = _normalize_line_tokens(raw)
        if not toks:
            continue
        rows.append((line_no, " ".join(toks), len(toks)))
    return rows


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

    # Index windows of length `min_lines`
    buckets: dict[str, list[tuple[str, int, int]]] = {}  # hash -> [(file, row_idx, token_count)]
    for rel_file, rows in per_file.items():
        limit = len(rows) - min_lines + 1
        for i in range(limit):
            window = rows[i : i + min_lines]
            tok_total = sum(r[2] for r in window)
            if tok_total < min_tokens:
                continue
            sig = "\n".join(r[1] for r in window)
            digest = hashlib.sha256(sig.encode("utf-8")).hexdigest()[:20]
            bucket = buckets.setdefault(digest, [])
            if len(bucket) < 12:  # cap pathological repetitive boilerplate tables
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
) -> QualityReport:
    """Run unified complexity, boolean-precedence, duplicate-block, and dead-export analysis."""
    norm_filter: Optional[tuple[str, ...]] = (
        tuple(p.replace("\\", "/").lstrip("./").rstrip("/") for p in files if p.strip())
        if files
        else None
    )

    all_modules = sorted(g.nodes.keys())
    focus_modules: list[str] = []
    focus_rel_set: set[str] = set()
    focus_dirs: set[str] = set()
    neighbor_mods: set[str] = set()
    mod_paths: list[tuple[str, str, str, str]] = []  # (mod_id, abs_path, rel_path, lang)

    for mod_id in all_modules:
        abs_path = _static_calls._abs_file(g, root, mod_id)
        rel_path = _static_calls._rel_file(abs_path, root)
        if not rel_path or not os.path.isfile(abs_path):
            continue
        lang = g.module_lang(mod_id)
        mod_paths.append((mod_id, abs_path, rel_path, lang))
        in_focus = (
            norm_filter is None
            or any(rel_path == p or rel_path.startswith(p + "/") for p in norm_filter)
        )
        if in_focus:
            focus_modules.append(mod_id)
            focus_rel_set.add(rel_path)
            focus_dirs.add(os.path.dirname(rel_path))
            for e in g.edges_from.get(mod_id, ()):
                neighbor_mods.add(e.target.split("::")[0])
            for e in g.edges_to.get(mod_id, ()):
                neighbor_mods.add(e.source.split("::")[0])

    # When scoped to a diff/subset on a large repository, bound clone corpus to focused files +
    # same-directory siblings + 1-hop graph neighbors (fast O(K) instead of reading 5,000+ files).
    bounded_clone_scope = norm_filter is not None and len(mod_paths) > 300
    all_file_blobs: list[tuple[str, str, str]] = []
    for mod_id, abs_path, rel_path, lang in mod_paths:
        if bounded_clone_scope:
            if (
                rel_path not in focus_rel_set
                and mod_id not in neighbor_mods
                and os.path.dirname(rel_path) not in focus_dirs
            ):
                continue
        try:
            with open(abs_path, "r", encoding="utf-8", errors="replace") as handle:
                content = handle.read()
        except OSError:
            continue
        all_file_blobs.append((rel_path, content, lang))

    # 1. COMP001 boolean hazards on focused non-test files
    hazards: list[BooleanHazard] = []
    for rel_path, content, lang in all_file_blobs:
        if rel_path not in focus_rel_set or _dead_code.is_test_path(rel_path):
            continue
        hazards.extend(detect_boolean_hazards(rel_path, content, lang, max_mixed_ops=max_mixed_bool_ops))

    # 2. COMP002 cyclomatic complexity & deep nesting on focused modules
    hotspots = detect_complexity_hotspots(
        g, root, focus_modules, max_complexity=max_complexity, max_nesting=max_nesting
    )

    # 3. DUP001 structural duplicates across repo touching at least one focused file
    dups = detect_duplicate_blocks(
        all_file_blobs,
        focus_files=focus_rel_set if norm_filter is not None else None,
        min_lines=min_dup_lines,
        min_tokens=min_dup_tokens,
    )

    # 4. Dead exports (optional)
    dead_symbols: tuple[_dead_code.DeadSymbol, ...] = ()
    if include_dead:
        dead_res = _dead_code.find_dead_code(g, root, paths=norm_filter)
        dead_symbols = dead_res.dead_symbols

    return QualityReport(
        root=root,
        checked_files=tuple(sorted(focus_rel_set)),
        boolean_hazards=tuple(hazards),
        complexity_hotspots=hotspots,
        duplicate_blocks=dups,
        dead_symbols=dead_symbols,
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
            f"{len(report.dead_symbols)} dead exports"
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
        return "\n".join(lines)

    lines = [
        f"(quality :files {len(report.checked_files)} "
        f":complexity {len(report.complexity_hotspots)} "
        f":boolean-hazards {len(report.boolean_hazards)} "
        f":duplicates {len(report.duplicate_blocks)} "
        f":dead {len(report.dead_symbols)}"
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
    lines[-1] = lines[-1] + ")"
    return "\n".join(lines)
