"""Bidirectional static + dynamic test coverage analysis (`wingbox coverage`).

100% read-only: reads only the Wingbox code graph, repository source files, git diff
metadata, and user-supplied coverage report files. Never executes user code and never
opens network connections (REQ-SEC-001).

Subcommands:
  wingbox coverage for <file | file::symbol | symbol> [--from <path>]
  wingbox coverage of <test_file> [--from <path>]
  wingbox coverage gaps [<file | file::symbol | symbol>] [--diff [REF]] [--from <path>]

Supported dynamic coverage report formats for `--from`:
  - LCOV (`lcov.info`, `.lcov`, `.info`)
  - Cobertura XML (`coverage.xml`, `.xml`)
  - Go `cover.out` (`mode: set|count|atomic`)
  - Jest / Vitest / Istanbul (`coverage-final.json`)
  - Python `coverage.py` JSON (`coverage.json`, including per-test `contexts`)
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Sequence

if __package__:
    from . import code_graph_search as _cgs
    from . import fact_json
    from .architecture import inspections as _inspections
else:
    _SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
    if _SCRIPTS_DIR not in sys.path:
        sys.path.insert(0, _SCRIPTS_DIR)
    import code_graph_search as _cgs  # type: ignore[no-redef]
    import fact_json  # type: ignore[no-redef]
    from architecture import inspections as _inspections  # type: ignore[no-redef]


# ---------------------------------------------------------------------------
# Immutable data structures
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class DynamicFileCoverage:
    """Line execution counts and optional per-line test contexts for one file."""

    file: str
    lines: Mapping[int, int]
    contexts: Mapping[int, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class DynamicReport:
    """Parsed dynamic coverage report normalized to repo-relative POSIX paths."""

    format: str
    path: str
    files: Mapping[str, DynamicFileCoverage]


@dataclass(frozen=True)
class SpanCoverage:
    """Line coverage stats mapped onto one file or symbol span."""

    name: str
    qualified: str
    kind: str
    file: str
    line: int
    end_line: int
    executable_lines: int
    hit_lines: int
    missed_lines: tuple[int, ...]
    missed_ranges: tuple[str, ...]
    covered_ranges: tuple[str, ...]
    line_rate: Optional[float]
    dynamic_contexts: tuple[str, ...] = ()


@dataclass(frozen=True)
class CoveringTest:
    """One test file covering a target source file or symbol."""

    file: str
    kind: str  # "direct", "transitive", "dynamic"
    distance: int
    via: str
    production_count: int
    specificity: float
    symbol_refs: tuple[str, ...] = ()
    contexts: tuple[str, ...] = ()
    basis: str = "static-graph"


@dataclass(frozen=True)
class CoverageForResult:
    """Result of `wingbox coverage for <target>`."""

    status: str  # "ok" or "error"
    target: str
    target_kind: str  # "file" or "symbol" or ""
    file: str
    symbol: str
    line: int
    end_line: int
    basis: str
    tests: tuple[CoveringTest, ...]
    dynamic: Optional[SpanCoverage] = None
    report_format: str = ""
    candidates: tuple[str, ...] = ()
    suggestions: tuple[str, ...] = ()
    error: str = ""
    exit_code: int = 0


@dataclass(frozen=True)
class CoveredSource:
    """One production source file covered by a test file."""

    file: str
    kind: str  # "direct", "transitive", "dynamic"
    distance: int
    symbols: tuple[str, ...]
    hit_lines: int = 0
    basis: str = "static-graph"


@dataclass(frozen=True)
class CoverageOfResult:
    """Result of `wingbox coverage of <test_file>`."""

    status: str  # "ok" or "error"
    test_file: str
    basis: str
    sources: tuple[CoveredSource, ...]
    direct_files: int
    transitive_files: int
    total_files: int
    total_symbols: int
    specificity: float
    report_format: str = ""
    suggestions: tuple[str, ...] = ()
    error: str = ""
    exit_code: int = 0


@dataclass(frozen=True)
class GapItem:
    """One coverage gap (or single-symbol status entry in symbol mode)."""

    scope: str  # "file" or "symbol"
    file: str
    symbol: str
    qualified: str
    kind: str
    line: int
    end_line: int
    covering_tests: int
    static_tests: tuple[str, ...]
    executable_lines: int
    hit_lines: int
    missed_lines: tuple[int, ...]
    missed_ranges: tuple[str, ...]
    covered_ranges: tuple[str, ...]
    line_rate: Optional[float]
    reason: str  # "no-covering-tests", "uncovered-lines", "no-tests-and-uncovered-lines", "covered"
    basis: str
    has_gap: bool = True
    dynamic_contexts: tuple[str, ...] = ()


@dataclass(frozen=True)
class CoverageGapsResult:
    """Result of `wingbox coverage gaps [...]`."""

    status: str  # "ok" or "error"
    mode: str  # "repo", "diff", "file", "symbol"
    target: str
    diff_ref: str
    basis: str
    total_checked: int
    gap_count: int
    items: tuple[GapItem, ...]
    report_format: str = ""
    candidates: tuple[str, ...] = ()
    suggestions: tuple[str, ...] = ()
    error: str = ""
    exit_code: int = 0


# ---------------------------------------------------------------------------
# Pure line-range and path helpers
# ---------------------------------------------------------------------------

def _norm_rel(path: str) -> str:
    cleaned = path.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.rstrip("/") if cleaned != "/" else cleaned


def compress_line_ranges(lines: Sequence[int]) -> tuple[str, ...]:
    """Compress sorted 1-based line numbers into compact ranges like ('3-5', '9')."""
    unique = sorted({ln for ln in lines if ln > 0})
    if not unique:
        return ()
    ranges: list[str] = []
    start = prev = unique[0]
    for ln in unique[1:]:
        if ln == prev + 1:
            prev = ln
        else:
            ranges.append(f"{start}" if start == prev else f"{start}-{prev}")
            start = prev = ln
    ranges.append(f"{start}" if start == prev else f"{start}-{prev}")
    return tuple(ranges)


def _is_test_node(graph: _cgs.CodeGraph, nid: str, rel_file: str) -> bool:
    """True when either the file path or graph node purpose marks a test file."""
    if _inspections.is_affected_test_file(rel_file):
        return True
    node = graph.nodes.get(nid)
    if node is not None and "test" in (node.purpose or "").lower():
        return True
    return False


def _resolve_report_path(
    raw_path: str,
    abs_root: str,
    graph_files: frozenset[str],
    go_module: str = "",
) -> str:
    """Map a path inside a coverage report to a repo-relative POSIX path in graph_files when possible."""
    text = raw_path.strip()
    if not text:
        return ""
    norm = _norm_rel(text)
    if norm in graph_files:
        return norm
    # Absolute path under repository root
    if os.path.isabs(text):
        real_root = os.path.realpath(abs_root)
        for base in (abs_root, real_root):
            try:
                rel = _norm_rel(os.path.relpath(text, base))
                if not rel.startswith("..") and rel in graph_files:
                    return rel
                if not rel.startswith(".."):
                    norm = rel
                    break
            except ValueError:
                pass
    # Strip Go module prefix (e.g. example.com/demo/pkg/calc.go -> pkg/calc.go)
    if go_module and norm.startswith(go_module + "/"):
        candidate = norm[len(go_module) + 1 :]
        if candidate in graph_files:
            return candidate
        norm = candidate
    # Longest unique suffix match against known graph files
    parts = [p for p in norm.split("/") if p]
    for i in range(len(parts)):
        suffix = "/".join(parts[i:])
        if suffix in graph_files:
            return suffix
    # Try matching a graph file ending with '/' + norm (e.g. Cobertura package-relative path)
    suffix_slash = "/" + norm
    matches = sorted(gf for gf in graph_files if gf.endswith(suffix_slash))
    if len(matches) == 1:
        return matches[0]
    return norm


def _read_go_module(abs_root: str) -> str:
    go_mod = os.path.join(abs_root, "go.mod")
    try:
        with open(go_mod, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                stripped = line.strip()
                if stripped.startswith("module "):
                    return stripped.split(None, 1)[1].strip().strip('"')
    except OSError:
        pass
    return ""


# ---------------------------------------------------------------------------
# Dynamic coverage parsers (LCOV, Cobertura XML, Go cover.out, Jest JSON, coverage.py JSON)
# ---------------------------------------------------------------------------

_GO_COVER_LINE = re.compile(r"^(.+):(\d+)\.\d+,(\d+)\.\d+\s+\d+\s+(\d+)\s*$")


def _parse_lcov(
    text: str,
    abs_root: str,
    graph_files: frozenset[str],
    go_module: str,
) -> dict[str, DynamicFileCoverage]:
    lines_map: dict[str, dict[int, int]] = defaultdict(dict)
    ctx_map: dict[str, dict[int, set[str]]] = defaultdict(lambda: defaultdict(set))
    current_test = ""
    current_file = ""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("TN:"):
            current_test = line[3:].strip()
        elif line.startswith("SF:"):
            current_file = _resolve_report_path(line[3:].strip(), abs_root, graph_files, go_module)
        elif line.startswith("DA:") and current_file:
            parts = line[3:].split(",")
            if len(parts) >= 2 and parts[0].strip().isdecimal() and parts[1].strip().isdecimal():
                ln = int(parts[0].strip())
                hits = int(parts[1].strip())
                lines_map[current_file][ln] = lines_map[current_file].get(ln, 0) + hits
                if hits > 0 and current_test:
                    ctx_map[current_file][ln].add(current_test)
        elif line == "end_of_record":
            current_file = ""
    return {
        fpath: DynamicFileCoverage(
            file=fpath,
            lines=dict(sorted(lmap.items())),
            contexts={ln: tuple(sorted(ctxs)) for ln, ctxs in ctx_map.get(fpath, {}).items()},
        )
        for fpath, lmap in sorted(lines_map.items())
    }


def _parse_cobertura(
    text: str,
    abs_root: str,
    graph_files: frozenset[str],
    go_module: str,
) -> dict[str, DynamicFileCoverage]:
    if "<!DOCTYPE" in text or "<!ENTITY" in text:
        raise ValueError("XML DOCTYPE/ENTITY declarations are not allowed in coverage reports")
    root_el = ET.fromstring(text)
    sources = [
        (src.text or "").strip()
        for src in root_el.findall("./sources/source")
        if (src.text or "").strip()
    ]
    lines_map: dict[str, dict[int, int]] = defaultdict(dict)
    for cls_el in root_el.iter("class"):
        filename = (cls_el.attrib.get("filename") or "").strip()
        if not filename:
            continue
        resolved = _resolve_report_path(filename, abs_root, graph_files, go_module)
        if resolved not in graph_files and sources:
            for src_prefix in sources:
                candidate = _resolve_report_path(
                    os.path.join(src_prefix, filename), abs_root, graph_files, go_module
                )
                if candidate in graph_files:
                    resolved = candidate
                    break
        for line_el in cls_el.findall("./lines/line"):
            num_s = (line_el.attrib.get("number") or "").strip()
            hits_s = (line_el.attrib.get("hits") or "").strip()
            if num_s.isdecimal() and hits_s.isdecimal():
                ln = int(num_s)
                hits = int(hits_s)
                lines_map[resolved][ln] = lines_map[resolved].get(ln, 0) + hits
    return {
        fpath: DynamicFileCoverage(file=fpath, lines=dict(sorted(lmap.items())))
        for fpath, lmap in sorted(lines_map.items())
    }


def _parse_go_cover(
    text: str,
    abs_root: str,
    graph_files: frozenset[str],
    go_module: str,
) -> dict[str, DynamicFileCoverage]:
    lines_map: dict[str, dict[int, int]] = defaultdict(dict)
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("mode:"):
            continue
        match = _GO_COVER_LINE.match(line)
        if match is None:
            continue
        fpath = _resolve_report_path(match.group(1), abs_root, graph_files, go_module)
        start_ln = int(match.group(2))
        end_ln = int(match.group(3))
        count = int(match.group(4))
        for ln in range(start_ln, max(start_ln, end_ln) + 1):
            lines_map[fpath][ln] = lines_map[fpath].get(ln, 0) + count
    return {
        fpath: DynamicFileCoverage(file=fpath, lines=dict(sorted(lmap.items())))
        for fpath, lmap in sorted(lines_map.items())
    }


def _parse_coverage_py_json(
    data: dict[str, Any],
    abs_root: str,
    graph_files: frozenset[str],
    go_module: str,
) -> dict[str, DynamicFileCoverage]:
    files_obj = data.get("files")
    if not isinstance(files_obj, dict):
        return {}
    result: dict[str, DynamicFileCoverage] = {}
    for raw_path, entry in files_obj.items():
        if not isinstance(entry, dict):
            continue
        fpath = _resolve_report_path(str(raw_path), abs_root, graph_files, go_module)
        lmap: dict[int, int] = {}
        for ln in entry.get("missing_lines", ()):
            if isinstance(ln, int) and ln > 0:
                lmap[ln] = 0
        for ln in entry.get("executed_lines", ()):
            if isinstance(ln, int) and ln > 0:
                lmap[ln] = max(1, lmap.get(ln, 0))
        ctx_out: dict[int, tuple[str, ...]] = {}
        raw_ctxs = entry.get("contexts")
        if isinstance(raw_ctxs, dict):
            for ln_str, ctx_list in raw_ctxs.items():
                if not str(ln_str).isdecimal() or not isinstance(ctx_list, list):
                    continue
                ln = int(ln_str)
                cleaned = tuple(sorted({str(c).strip() for c in ctx_list if str(c).strip()}))
                if cleaned:
                    ctx_out[ln] = cleaned
                    lmap[ln] = max(1, lmap.get(ln, 0))
        # Merge if duplicate normalized file keys appear
        if fpath in result:
            prev = result[fpath]
            merged_lines = dict(prev.lines)
            for ln, hits in lmap.items():
                merged_lines[ln] = merged_lines.get(ln, 0) + hits
            merged_ctxs: dict[int, set[str]] = defaultdict(set)
            for ln, tup in prev.contexts.items():
                merged_ctxs[ln].update(tup)
            for ln, tup in ctx_out.items():
                merged_ctxs[ln].update(tup)
            result[fpath] = DynamicFileCoverage(
                file=fpath,
                lines=dict(sorted(merged_lines.items())),
                contexts={ln: tuple(sorted(s)) for ln, s in merged_ctxs.items()},
            )
        else:
            result[fpath] = DynamicFileCoverage(
                file=fpath,
                lines=dict(sorted(lmap.items())),
                contexts=ctx_out,
            )
    return dict(sorted(result.items()))


def _parse_jest_json(
    data: dict[str, Any],
    abs_root: str,
    graph_files: frozenset[str],
    go_module: str,
) -> dict[str, DynamicFileCoverage]:
    lines_map: dict[str, dict[int, int]] = defaultdict(dict)
    for raw_key, entry in data.items():
        if not isinstance(entry, dict):
            continue
        raw_path = str(entry.get("path") or raw_key)
        fpath = _resolve_report_path(raw_path, abs_root, graph_files, go_module)
        stmt_map = entry.get("statementMap")
        stmt_hits = entry.get("s")
        if isinstance(stmt_map, dict) and isinstance(stmt_hits, dict) and stmt_map:
            for sid, loc in stmt_map.items():
                if not isinstance(loc, dict):
                    continue
                start_ln = loc.get("start", {}).get("line") if isinstance(loc.get("start"), dict) else None
                end_ln = loc.get("end", {}).get("line") if isinstance(loc.get("end"), dict) else start_ln
                hits = stmt_hits.get(sid, 0)
                if isinstance(start_ln, int) and start_ln > 0 and isinstance(hits, int):
                    stop_ln = end_ln if isinstance(end_ln, int) and end_ln >= start_ln else start_ln
                    for ln in range(start_ln, stop_ln + 1):
                        prev = lines_map[fpath].get(ln)
                        lines_map[fpath][ln] = hits if prev is None else max(prev, hits)
        else:
            fn_map = entry.get("fnMap")
            fn_hits = entry.get("f")
            if isinstance(fn_map, dict) and isinstance(fn_hits, dict):
                for fid, fdesc in fn_map.items():
                    if not isinstance(fdesc, dict):
                        continue
                    loc = fdesc.get("loc") or fdesc.get("decl") or {}
                    start_ln = loc.get("start", {}).get("line") if isinstance(loc.get("start"), dict) else None
                    end_ln = loc.get("end", {}).get("line") if isinstance(loc.get("end"), dict) else start_ln
                    hits = fn_hits.get(fid, 0)
                    if isinstance(start_ln, int) and start_ln > 0 and isinstance(hits, int):
                        stop_ln = end_ln if isinstance(end_ln, int) and end_ln >= start_ln else start_ln
                        for ln in range(start_ln, stop_ln + 1):
                            prev = lines_map[fpath].get(ln)
                            lines_map[fpath][ln] = hits if prev is None else max(prev, hits)
    return {
        fpath: DynamicFileCoverage(file=fpath, lines=dict(sorted(lmap.items())))
        for fpath, lmap in sorted(lines_map.items())
    }


def parse_coverage_report(
    report_path: str,
    abs_root: str,
    graph_files: frozenset[str],
) -> tuple[Optional[DynamicReport], str]:
    """Auto-detect and parse a dynamic coverage artifact. Returns (report, error_message)."""
    try:
        with open(report_path, "r", encoding="utf-8", errors="replace") as handle:
            text = handle.read()
    except OSError as exc:
        return None, f"cannot read coverage report {report_path}: {exc}"

    stripped = text.lstrip()
    go_module = _read_go_module(abs_root)

    # 1. JSON formats (Python coverage.py JSON vs Jest/Vitest/Istanbul coverage-final.json)
    if stripped.startswith("{"):
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            return None, f"invalid JSON in coverage report {report_path}: {exc}"
        if not isinstance(data, dict):
            return None, f"unsupported JSON coverage report root in {report_path}"
        if "files" in data and isinstance(data["files"], dict) and (
            "meta" in data
            or any(
                isinstance(v, dict) and ("executed_lines" in v or "missing_lines" in v)
                for v in data["files"].values()
            )
        ):
            parsed = _parse_coverage_py_json(data, abs_root, graph_files, go_module)
            return DynamicReport("coverage-py", report_path, parsed), ""
        if any(
            isinstance(v, dict) and ("statementMap" in v or "fnMap" in v or "s" in v)
            for v in data.values()
        ):
            parsed = _parse_jest_json(data, abs_root, graph_files, go_module)
            return DynamicReport("jest-json", report_path, parsed), ""
        return None, f"unrecognized JSON coverage schema in {report_path}"

    # 2. Cobertura XML
    if stripped.startswith("<"):
        try:
            parsed = _parse_cobertura(text, abs_root, graph_files, go_module)
        except (ET.ParseError, ValueError) as exc:
            return None, f"invalid XML coverage report {report_path}: {exc}"
        return DynamicReport("cobertura", report_path, parsed), ""

    # 3. Go cover.out
    first_line = stripped.splitlines()[0].strip() if stripped else ""
    if first_line.startswith("mode:"):
        parsed = _parse_go_cover(text, abs_root, graph_files, go_module)
        return DynamicReport("go-cover", report_path, parsed), ""

    # 4. LCOV
    if any(
        ln.startswith(("SF:", "DA:", "TN:", "end_of_record"))
        for ln in stripped.splitlines()[:40]
    ):
        parsed = _parse_lcov(text, abs_root, graph_files, go_module)
        return DynamicReport("lcov", report_path, parsed), ""

    return None, f"unrecognized coverage report format: {report_path}"


# ---------------------------------------------------------------------------
# Graph indexing & span helpers
# ---------------------------------------------------------------------------

def _graph_maps(
    graph: _cgs.CodeGraph,
) -> tuple[
    dict[str, str],
    dict[str, str],
    dict[str, set[str]],
    dict[str, set[str]],
    dict[str, list[str]],
    frozenset[str],
    frozenset[str],
]:
    """Build (nid_to_file, file_to_nid, rev_adj, fwd_adj, paired, test_files, prod_files)."""
    nid_to_file, rev_adj, paired = _inspections._reverse_adjacency_from_graph(graph)
    file_to_nid = {fpath: nid for nid, fpath in nid_to_file.items()}
    fwd_adj: dict[str, set[str]] = defaultdict(set)
    for target, dependents in rev_adj.items():
        for dep in dependents:
            fwd_adj[dep].add(target)
    # Include paired headers -> implementation files in forward direction as well:
    # if a test includes header.h, it also reaches paired source.c / source.cpp.
    header_to_impl: dict[str, set[str]] = defaultdict(set)
    for impl_file, headers in paired.items():
        for hdr in headers:
            header_to_impl[hdr].add(impl_file)
    for dep, targets in list(fwd_adj.items()):
        extra: set[str] = set()
        for tgt in targets:
            extra.update(header_to_impl.get(tgt, ()))
        targets.update(extra)
    test_files = frozenset(
        fpath for nid, fpath in nid_to_file.items() if _is_test_node(graph, nid, fpath)
    )
    prod_files = frozenset(fpath for fpath in file_to_nid if fpath not in test_files)
    return nid_to_file, file_to_nid, rev_adj, fwd_adj, paired, test_files, prod_files


def _test_production_counts(
    fwd_adj: Mapping[str, set[str]],
    test_files: frozenset[str],
    prod_files: frozenset[str],
) -> dict[str, int]:
    """For each test file, count distinct production files reachable via forward imports."""
    counts: dict[str, int] = {}
    for tf in test_files:
        visited: set[str] = {tf}
        queue: deque[str] = deque([tf])
        reached_prod: set[str] = set()
        while queue:
            cur = queue.popleft()
            for nxt in fwd_adj.get(cur, ()):
                if nxt in visited:
                    continue
                visited.add(nxt)
                if nxt in prod_files:
                    reached_prod.add(nxt)
                queue.append(nxt)
        counts[tf] = len(reached_prod)
    return counts


def _context_to_test_file(
    context: str,
    abs_root: str,
    test_files: frozenset[str],
    all_files: frozenset[str],
) -> str:
    """Extract a repo-relative test file path from a dynamic context string like 'tests/test_a.py::test_x|run'."""
    head = context.split("|", 1)[0].strip()
    if "::" in head:
        file_part = head.split("::", 1)[0].strip()
    else:
        file_part = head
    resolved = _resolve_report_path(file_part, abs_root, all_files)
    if resolved in test_files or resolved in all_files:
        return resolved
    # Dotted Python test path fallback: tests.test_calc.TestCalc.test_add -> tests/test_calc.py
    dotted = file_part.split(".")
    for end in range(len(dotted), 0, -1):
        cand = "/".join(dotted[:end]) + ".py"
        if cand in test_files or cand in all_files:
            return cand
    return ""


def _span_coverage(
    name: str,
    qualified: str,
    kind: str,
    file: str,
    start_line: int,
    end_line: int,
    report: Optional[DynamicReport],
) -> SpanCoverage:
    """Compute hit/missed line stats for [start_line, end_line] (or whole file if start_line <= 0)."""
    if report is None or file not in report.files:
        return SpanCoverage(
            name=name,
            qualified=qualified,
            kind=kind,
            file=file,
            line=start_line,
            end_line=end_line,
            executable_lines=0,
            hit_lines=0,
            missed_lines=(),
            missed_ranges=(),
            covered_ranges=(),
            line_rate=None,
            dynamic_contexts=(),
        )
    fcov = report.files[file]
    if start_line > 0 and end_line >= start_line:
        in_span = {ln: hits for ln, hits in fcov.lines.items() if start_line <= ln <= end_line}
        ctxs = sorted({
            ctx
            for ln, clist in fcov.contexts.items()
            if start_line <= ln <= end_line
            for ctx in clist
        })
    else:
        in_span = dict(fcov.lines)
        ctxs = sorted({ctx for clist in fcov.contexts.values() for ctx in clist})
    hit = sorted(ln for ln, c in in_span.items() if c > 0)
    missed = sorted(ln for ln, c in in_span.items() if c == 0)
    total = len(in_span)
    rate = round(len(hit) / total, 4) if total > 0 else None
    return SpanCoverage(
        name=name,
        qualified=qualified,
        kind=kind,
        file=file,
        line=start_line,
        end_line=end_line,
        executable_lines=total,
        hit_lines=len(hit),
        missed_lines=tuple(missed),
        missed_ranges=compress_line_ranges(missed),
        covered_ranges=compress_line_ranges(hit),
        line_rate=rate,
        dynamic_contexts=tuple(ctxs),
    )


def _file_symbols(
    graph: _cgs.CodeGraph,
    nid: str,
    fpath: str,
    lines_cache: dict[str, Optional[list[str]]],
) -> list[tuple[str, str, str, int, int]]:
    """All indexed symbols in `nid` as (name, qualified, kind, line, end_line), sorted by line.

    Includes standalone functions/classes/interfaces/enums/types plus class methods that are
    listed on a class entity when not already indexed as standalone `fn` entities.
    """
    entities = sorted(graph.entities.get(nid, []), key=lambda e: (e.line, e.name))
    source_lines = _cgs._cached_source_lines(graph, nid, lines_cache)
    out: list[tuple[str, str, str, int, int]] = []
    seen_names: set[str] = set()
    for ent in entities:
        end_ln = _cgs.entity_end_line(graph, ent, lines_cache)
        out.append((ent.name, f"{nid}::{ent.name}", ent.kind, ent.line, end_ln))
        seen_names.add(ent.name)
    # Also surface class/interface methods not already indexed as separate fn entities
    for ent in entities:
        if ent.kind not in ("cls", "ifc", "mod") or not ent.methods:
            continue
        cls_end = _cgs.entity_end_line(graph, ent, lines_cache)
        for method in ent.methods:
            qname = f"{ent.name}.{method}"
            if qname in seen_names:
                continue
            seen_names.add(qname)
            m_line, m_end = _locate_method_span(graph, nid, ent, cls_end, method, source_lines)
            out.append((qname, f"{nid}::{qname}", "method", m_line, m_end))
    out.sort(key=lambda item: (item[3], item[0]))
    return out


def _locate_method_span(
    graph: _cgs.CodeGraph,
    nid: str,
    owner: _cgs.EntityFact,
    owner_end: int,
    method: str,
    source_lines: Optional[list[str]],
) -> tuple[int, int]:
    """Find 1-based (start_line, end_line) of `method` inside `owner`, falling back to owner's span."""
    if source_lines is None or owner.line <= 0 or owner.line > len(source_lines):
        return owner.line, owner_end
    pat = re.compile(rf"(?<![\w$]){re.escape(method)}(?![\w$])")
    lang = graph.module_lang(nid)
    limit = min(owner_end, len(source_lines))
    for idx in range(owner.line, limit):
        text = source_lines[idx]
        if not text.strip():
            continue
        if pat.search(text):
            start_ln = idx + 1
            fake = _cgs.EntityFact(nid, f"{owner.name}.{method}", "fn", start_ln, [], [], [])
            end_ln = _cgs.entity_end_line(graph, fake, {nid: source_lines})
            return start_ln, min(max(start_ln, end_ln), owner_end)
    return owner.line, owner_end


def _resolve_target(
    graph: _cgs.CodeGraph,
    abs_root: str,
    target: str,
    nid_to_file: Mapping[str, str],
    file_to_nid: Mapping[str, str],
    lines_cache: dict[str, Optional[list[str]]],
    cwd: Optional[str] = None,
) -> tuple[str, str, str, str, int, int, tuple[str, ...], tuple[str, ...], str]:
    """Resolve `<file | file::symbol | symbol>`.

    Returns:
      (kind, nid, fpath, symbol, start_line, end_line, candidates, suggestions, error)
    where kind is 'file', 'symbol', or '' on error/ambiguous.
    """
    if "::" in target:
        file_part, _, sym_part = target.rpartition("::")
        rel = _inspections._to_repo_relative(abs_root, file_part, cwd=cwd)
        nid = file_to_nid.get(rel) or _cgs._exact_module(graph, file_part) or _cgs._exact_module(graph, rel)
        if nid is None or nid not in nid_to_file:
            sug = tuple(_cgs.CodeGraph._suggest_similar(file_part, graph.nodes))
            return "", "", "", sym_part, 0, 0, (), sug, f"no file matched {file_part!r}"
        fpath = nid_to_file[nid]
        symbols = _file_symbols(graph, nid, fpath, lines_cache)
        for name, _qual, _skind, s_ln, e_ln in symbols:
            if name == sym_part or (name.endswith("." + sym_part) and "." not in sym_part):
                return "symbol", nid, fpath, name, s_ln, e_ln, (), (), ""
        return "", nid, fpath, sym_part, 0, 0, (), (), f"symbol {sym_part!r} not found in {fpath}"

    # Check if target matches a file path or module ID first
    rel = _inspections._to_repo_relative(abs_root, target, cwd=cwd)
    nid = file_to_nid.get(rel) or _cgs._exact_module(graph, target) or _cgs._exact_module(graph, rel)
    if nid is not None and nid in nid_to_file:
        fpath = nid_to_file[nid]
        source_lines = _cgs._cached_source_lines(graph, nid, lines_cache)
        total = len(source_lines) if source_lines is not None else 0
        return "file", nid, fpath, "", 1 if total else 0, total, (), (), ""

    # Otherwise resolve as a bare symbol (`Name` or `Class.method`)
    matches: list[tuple[str, str, str, int, int]] = []
    for mod_nid, fpath in sorted(nid_to_file.items(), key=lambda kv: kv[1]):
        for name, _qual, _skind, s_ln, e_ln in _file_symbols(graph, mod_nid, fpath, lines_cache):
            if name == target or ("." not in target and name.endswith("." + target)):
                matches.append((mod_nid, fpath, name, s_ln, e_ln))
    if len(matches) == 1:
        mod_nid, fpath, name, s_ln, e_ln = matches[0]
        return "symbol", mod_nid, fpath, name, s_ln, e_ln, (), (), ""
    if len(matches) > 1:
        cands = tuple(f"{fpath}::{name}" for _m, fpath, name, _s, _e in matches)
        return "", "", "", target, 0, 0, cands, (), f"ambiguous symbol {target!r}: {len(cands)} definitions"
    sug = tuple(_cgs.CodeGraph._suggest_similar(target, graph.nodes))
    return "", "", "", target, 0, 0, (), sug, f"no file or symbol matched {target!r}"


def _symbol_referencing_tests(
    graph: _cgs.CodeGraph,
    nid: str,
    symbol: str,
    nid_to_file: Mapping[str, str],
    test_files: frozenset[str],
) -> set[str]:
    """Test files that explicitly reference `nid::symbol` in the graph or use index."""
    found: set[str] = set()
    target_key = f"{nid}::{symbol}"
    # 1. Graph refs/calls edges
    short = symbol.rsplit(".", 1)[-1]
    for candidate_name in (symbol, short):
        for edge in graph.edges_by_entity_name.get(candidate_name, ()):
            if edge.target == target_key or edge.target == f"{nid}::{short}":
                src_mod = edge.source.split("::", 1)[0]
                src_file = nid_to_file.get(src_mod)
                if src_file in test_files:
                    found.add(src_file)
    # 2. Use-pairs (lazy use file, no full position walk needed)
    for key in (target_key, f"{nid}::{short}"):
        for src_mod in graph.use_pairs.get(key, ()):
            src_file = nid_to_file.get(src_mod)
            if src_file in test_files:
                found.add(src_file)
    # 3. Direct import name routes on import edges from tests
    for edge in graph.edges_to.get(nid, ()):
        if edge.etype != "imports":
            continue
        src_mod = edge.source.split("::", 1)[0]
        src_file = nid_to_file.get(src_mod)
        if src_file not in test_files:
            continue
        for route in edge.names:
            if symbol in route.names or short in route.names:
                found.add(src_file)
                break
    return found


def _file_has_symbol_level_test_info(
    graph: _cgs.CodeGraph,
    nid: str,
    file_tests: Sequence[str],
    file_to_nid: Mapping[str, str],
) -> bool:
    """True when at least one covering test has explicit symbol-level refs/routes into `nid`."""
    for tf in file_tests:
        tnid = file_to_nid.get(tf)
        if not tnid:
            continue
        if graph.names_used(nid, tnid):
            return True
        for edge in graph.edges_from.get(tnid, ()):
            tgt_mod = edge.target.split("::", 1)[0]
            if tgt_mod != nid:
                continue
            if "::" in edge.target or any(route.names for route in edge.names):
                return True
    return False


def _effective_symbol_tests(
    graph: _cgs.CodeGraph,
    nid: str,
    symbol: str,
    file_tests: tuple[str, ...],
    nid_to_file: Mapping[str, str],
    file_to_nid: Mapping[str, str],
    test_files: frozenset[str],
    has_symbol_info: bool,
) -> tuple[str, ...]:
    """Covering test files for one symbol inside `nid`.

    Uses symbol-level references when available; if the test files for `nid` carry explicit
    symbol-level references for other symbols in `nid` (e.g. `from m import add` without `sub`),
    a top-level symbol with zero references is treated as uncovered (0 tests) rather than
    inheriting file-level coverage. For a class method `Class.m` when use positions are not
    indexed, falls back to tests referencing `Class`.
    """
    sym_refs = sorted(_symbol_referencing_tests(graph, nid, symbol, nid_to_file, test_files))
    if sym_refs:
        return tuple(sym_refs)
    if "." in symbol:
        owner = symbol.split(".", 1)[0]
        owner_refs = sorted(_symbol_referencing_tests(graph, nid, owner, nid_to_file, test_files))
        if owner_refs:
            return tuple(owner_refs)
    if has_symbol_info:
        return ()
    return file_tests


def _git_diff_hunks(abs_root: str, diff_ref: str) -> tuple[dict[str, set[int]], str]:
    """Parse `git diff -U0 <ref>` to map repo-relative changed files -> set of added/modified 1-based lines."""
    cmd = ["git", "-C", abs_root, "diff", "-U0", "--no-color", diff_ref]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=15)
    except (OSError, subprocess.SubprocessError) as exc:
        return {}, f"git diff failed: {exc}"
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip() or f"git diff exited {proc.returncode}"
        return {}, f"git diff failed: {err}"
    changed: dict[str, set[int]] = defaultdict(set)
    current_file = ""
    hunk_re = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
    for line in proc.stdout.splitlines():
        if line.startswith("+++ b/"):
            current_file = _norm_rel(line[6:])
            changed.setdefault(current_file, set())
        elif line.startswith("+++ /dev/null"):
            current_file = ""
        elif current_file and line.startswith("@@ "):
            m = hunk_re.match(line)
            if m is not None:
                start = int(m.group(1))
                count = int(m.group(2)) if m.group(2) is not None else 1
                if count == 0:
                    changed[current_file].add(max(1, start))
                else:
                    for ln in range(start, start + count):
                        changed[current_file].add(ln)
    return dict(changed), ""


# ---------------------------------------------------------------------------
# Subcommand 1: `wingbox coverage for <file | file::symbol | symbol>`
# ---------------------------------------------------------------------------

def run_coverage_for(
    root: str,
    target: str,
    *,
    from_path: Optional[str] = None,
    cwd: Optional[str] = None,
) -> CoverageForResult:
    abs_root = os.path.abspath(root)
    graph, graph_err = _inspections._load_code_graph(abs_root)
    if graph is None:
        return CoverageForResult(
            status="error", target=target, target_kind="", file="", symbol="",
            line=0, end_line=0, basis="static-graph", tests=(),
            error=graph_err, exit_code=3,
        )

    nid_to_file, file_to_nid, rev_adj, fwd_adj, paired, test_files, prod_files = _graph_maps(graph)
    all_files = frozenset(file_to_nid)
    lines_cache: dict[str, Optional[list[str]]] = {}

    report: Optional[DynamicReport] = None
    if from_path is not None:
        report, rep_err = parse_coverage_report(from_path, abs_root, all_files)
        if rep_err:
            return CoverageForResult(
                status="error", target=target, target_kind="", file="", symbol="",
                line=0, end_line=0, basis="dynamic-coverage", tests=(),
                error=rep_err, exit_code=2,
            )

    kind, nid, fpath, symbol, start_ln, end_ln, candidates, suggestions, err = _resolve_target(
        graph, abs_root, target, nid_to_file, file_to_nid, lines_cache, cwd=cwd
    )
    if not kind:
        return CoverageForResult(
            status="error", target=target, target_kind="", file=fpath, symbol=symbol,
            line=0, end_line=0, basis="static-graph", tests=(),
            candidates=candidates, suggestions=suggestions, error=err, exit_code=1,
        )

    # Static covering tests via reverse BFS
    affected = _inspections.compute_affected_tests(
        [fpath],
        rev_adj,
        max_depth=0,
        paired_starts=paired,
        test_predicate=lambda p: p in test_files,
    )
    prod_counts = _test_production_counts(fwd_adj, test_files, prod_files)
    sym_ref_tests = (
        _symbol_referencing_tests(graph, nid, symbol, nid_to_file, test_files)
        if kind == "symbol"
        else set()
    )

    # Dynamic coverage on the target file or symbol span
    span_cov: Optional[SpanCoverage] = None
    dynamic_test_contexts: dict[str, list[str]] = defaultdict(list)
    if report is not None:
        span_cov = _span_coverage(
            symbol or fpath,
            f"{nid}::{symbol}" if symbol else nid,
            kind,
            fpath,
            start_ln if kind == "symbol" else 0,
            end_ln if kind == "symbol" else 0,
            report,
        )
        for ctx in span_cov.dynamic_contexts:
            tfile = _context_to_test_file(ctx, abs_root, test_files, all_files)
            if tfile:
                dynamic_test_contexts[tfile].append(ctx)

    merged: dict[str, CoveringTest] = {}
    for entry in affected:
        pcount = prod_counts.get(entry.file, 0)
        spec = round(1.0 / max(1, pcount), 4)
        ctxs = tuple(sorted(set(dynamic_test_contexts.get(entry.file, ()))))
        basis = "static-graph+dynamic-coverage" if ctxs else "static-graph"
        sym_refs = (symbol,) if entry.file in sym_ref_tests else ()
        merged[entry.file] = CoveringTest(
            file=entry.file,
            kind=entry.kind,
            distance=entry.distance,
            via=entry.via,
            production_count=pcount,
            specificity=spec,
            symbol_refs=sym_refs,
            contexts=ctxs,
            basis=basis,
        )

    # Include any dynamic-context tests that weren't found via static imports
    for tfile, ctx_list in dynamic_test_contexts.items():
        if tfile in merged:
            continue
        pcount = prod_counts.get(tfile, 0)
        spec = round(1.0 / max(1, pcount), 4)
        merged[tfile] = CoveringTest(
            file=tfile,
            kind="dynamic",
            distance=0,
            via="",
            production_count=pcount,
            specificity=spec,
            symbol_refs=(symbol,) if tfile in sym_ref_tests else (),
            contexts=tuple(sorted(set(ctx_list))),
            basis="dynamic-coverage",
        )

    # Rank by: dynamic context match -> direct symbol ref -> direct before transitive -> higher specificity -> distance -> file
    ranked = tuple(
        sorted(
            merged.values(),
            key=lambda item: (
                0 if item.contexts else 1,
                0 if item.symbol_refs else 1,
                0 if item.kind in ("direct", "dynamic") else 1,
                -item.specificity,
                item.distance,
                item.file,
            ),
        )
    )

    if report is not None:
        basis = "static-graph+dynamic-coverage" if affected else "dynamic-coverage"
    else:
        basis = "static-graph"

    return CoverageForResult(
        status="ok",
        target=target,
        target_kind=kind,
        file=fpath,
        symbol=symbol,
        line=start_ln,
        end_line=end_ln,
        basis=basis,
        tests=ranked,
        dynamic=span_cov,
        report_format=report.format if report is not None else "",
        exit_code=0,
    )


# ---------------------------------------------------------------------------
# Subcommand 2: `wingbox coverage of <test_file>`
# ---------------------------------------------------------------------------

def run_coverage_of(
    root: str,
    test_file: str,
    *,
    from_path: Optional[str] = None,
    cwd: Optional[str] = None,
) -> CoverageOfResult:
    abs_root = os.path.abspath(root)
    graph, graph_err = _inspections._load_code_graph(abs_root)
    if graph is None:
        return CoverageOfResult(
            status="error", test_file=test_file, basis="static-graph", sources=(),
            direct_files=0, transitive_files=0, total_files=0, total_symbols=0,
            specificity=0.0, error=graph_err, exit_code=3,
        )

    nid_to_file, file_to_nid, _rev_adj, fwd_adj, _paired, test_files, prod_files = _graph_maps(graph)
    all_files = frozenset(file_to_nid)

    report: Optional[DynamicReport] = None
    if from_path is not None:
        report, rep_err = parse_coverage_report(from_path, abs_root, all_files)
        if rep_err:
            return CoverageOfResult(
                status="error", test_file=test_file, basis="dynamic-coverage", sources=(),
                direct_files=0, transitive_files=0, total_files=0, total_symbols=0,
                specificity=0.0, error=rep_err, exit_code=2,
            )

    rel = _inspections._to_repo_relative(abs_root, test_file, cwd=cwd)
    test_nid = file_to_nid.get(rel) or _cgs._exact_module(graph, test_file) or _cgs._exact_module(graph, rel)
    if test_nid is None or test_nid not in nid_to_file:
        sug = tuple(_cgs.CodeGraph._suggest_similar(test_file, graph.nodes))
        return CoverageOfResult(
            status="error", test_file=test_file, basis="static-graph", sources=(),
            direct_files=0, transitive_files=0, total_files=0, total_symbols=0,
            specificity=0.0, suggestions=sug, error=f"no test file matched {test_file!r}",
            exit_code=1,
        )
    resolved_test = nid_to_file[test_nid]

    # Forward BFS from test file to all reachable production files
    visited: dict[str, int] = {resolved_test: 0}
    queue: deque[str] = deque([resolved_test])
    while queue:
        cur = queue.popleft()
        dist = visited[cur]
        for nxt in sorted(fwd_adj.get(cur, ())):
            if nxt in visited:
                continue
            visited[nxt] = dist + 1
            queue.append(nxt)

    # Collect referenced symbols per target module from static graph
    static_syms: dict[str, set[str]] = defaultdict(set)
    for edge in graph.edges_from.get(test_nid, ()):
        tgt_mod = edge.target.split("::", 1)[0]
        tgt_file = nid_to_file.get(tgt_mod)
        if not tgt_file or tgt_file not in prod_files:
            continue
        if "::" in edge.target:
            static_syms[tgt_file].add(edge.target.split("::", 1)[1])
        for route in edge.names:
            static_syms[tgt_file].update(route.names)
    for prod_file, dist in visited.items():
        if dist == 0 or prod_file not in prod_files:
            continue
        prod_nid = file_to_nid[prod_file]
        static_syms[prod_file].update(graph.names_used(prod_nid, test_nid))

    # Dynamic per-test context hits (when --from provides contexts)
    dyn_hits: dict[str, set[int]] = defaultdict(set)
    dyn_syms: dict[str, set[str]] = defaultdict(set)
    lines_cache: dict[str, Optional[list[str]]] = {}
    if report is not None:
        for fpath, fcov in report.files.items():
            if fpath not in prod_files:
                continue
            hit_lns = {
                ln
                for ln, clist in fcov.contexts.items()
                if any(_context_to_test_file(c, abs_root, test_files, all_files) == resolved_test for c in clist)
            }
            if hit_lns:
                dyn_hits[fpath].update(hit_lns)
                prod_nid = file_to_nid[fpath]
                for sname, _qual, _skind, s_ln, e_ln in _file_symbols(graph, prod_nid, fpath, lines_cache):
                    if any(s_ln <= ln <= e_ln for ln in hit_lns):
                        dyn_syms[fpath].add(sname)

    covered_prod_files = sorted(
        {f for f, d in visited.items() if d > 0 and f in prod_files} | set(dyn_hits)
    )
    sources: list[CoveredSource] = []
    for pf in covered_prod_files:
        dist = visited.get(pf, 0)
        hits = len(dyn_hits.get(pf, ()))
        syms = tuple(sorted(static_syms.get(pf, set()) | dyn_syms.get(pf, set())))
        if dist > 0 and hits > 0:
            kind = "direct" if dist == 1 else "transitive"
            basis = "static-graph+dynamic-coverage"
        elif dist > 0:
            kind = "direct" if dist == 1 else "transitive"
            basis = "static-graph"
        else:
            kind = "dynamic"
            basis = "dynamic-coverage"
        sources.append(CoveredSource(
            file=pf,
            kind=kind,
            distance=dist,
            symbols=syms,
            hit_lines=hits,
            basis=basis,
        ))

    sources.sort(key=lambda s: (0 if s.kind in ("direct", "dynamic") else 1, s.distance, s.file))
    direct_n = sum(1 for s in sources if s.kind == "direct")
    trans_n = sum(1 for s in sources if s.kind == "transitive")
    total_n = len(sources)
    total_syms = sum(len(s.symbols) for s in sources)
    spec = round(1.0 / max(1, total_n), 4) if total_n > 0 else 0.0
    if report is not None and dyn_hits:
        overall_basis = "static-graph+dynamic-coverage" if (direct_n + trans_n) else "dynamic-coverage"
    else:
        overall_basis = "static-graph"

    return CoverageOfResult(
        status="ok",
        test_file=resolved_test,
        basis=overall_basis,
        sources=tuple(sources),
        direct_files=direct_n,
        transitive_files=trans_n,
        total_files=total_n,
        total_symbols=total_syms,
        specificity=spec,
        report_format=report.format if report is not None else "",
        exit_code=0,
    )


# ---------------------------------------------------------------------------
# Subcommand 3: `wingbox coverage gaps [<file | file::symbol | symbol>] [--diff [REF]] [--from <path>]`
# ---------------------------------------------------------------------------

def _gap_reason(covering_tests: int, span: SpanCoverage, has_report: bool) -> tuple[bool, str, str]:
    """Return (has_gap, reason, basis) for one file or symbol."""
    no_tests = covering_tests == 0
    if not has_report:
        return (True, "no-covering-tests", "static-graph") if no_tests else (False, "covered", "static-graph")
    has_uncovered = len(span.missed_lines) > 0
    if span.executable_lines == 0:
        if no_tests:
            return True, "no-covering-tests", "static-graph+dynamic-coverage"
        return False, "covered", "static-graph+dynamic-coverage"
    if no_tests and has_uncovered:
        return True, "no-tests-and-uncovered-lines", "static-graph+dynamic-coverage"
    if has_uncovered:
        return True, "uncovered-lines", "dynamic-coverage"
    if no_tests and span.hit_lines == 0:
        return True, "no-tests-and-uncovered-lines", "static-graph+dynamic-coverage"
    if no_tests:
        return True, "no-covering-tests", "static-graph+dynamic-coverage"
    return False, "covered", "static-graph+dynamic-coverage"


def run_coverage_gaps(
    root: str,
    *,
    target: Optional[str] = None,
    diff_ref: Optional[str] = None,
    from_path: Optional[str] = None,
    cwd: Optional[str] = None,
) -> CoverageGapsResult:
    abs_root = os.path.abspath(root)
    graph, graph_err = _inspections._load_code_graph(abs_root)
    if graph is None:
        return CoverageGapsResult(
            status="error", mode="repo", target=target or "", diff_ref=diff_ref or "",
            basis="static-graph", total_checked=0, gap_count=0, items=(),
            error=graph_err, exit_code=3,
        )

    nid_to_file, file_to_nid, rev_adj, _fwd_adj, paired, test_files, prod_files = _graph_maps(graph)
    all_files = frozenset(file_to_nid)
    lines_cache: dict[str, Optional[list[str]]] = {}

    report: Optional[DynamicReport] = None
    if from_path is not None:
        report, rep_err = parse_coverage_report(from_path, abs_root, all_files)
        if rep_err:
            return CoverageGapsResult(
                status="error", mode="repo", target=target or "", diff_ref=diff_ref or "",
                basis="dynamic-coverage", total_checked=0, gap_count=0, items=(),
                error=rep_err, exit_code=2,
            )

    def tests_for_file(fpath: str) -> tuple[str, ...]:
        entries = _inspections.compute_affected_tests(
            [fpath], rev_adj, max_depth=0, paired_starts=paired,
            test_predicate=lambda p: p in test_files,
        )
        return tuple(e.file for e in entries)

    has_report = report is not None
    basis_default = "static-graph+dynamic-coverage" if has_report else "static-graph"

    # Mode 1 & 2: Target specified -> File mode OR Symbol mode
    if target is not None:
        kind, nid, fpath, symbol, start_ln, end_ln, candidates, suggestions, err = _resolve_target(
            graph, abs_root, target, nid_to_file, file_to_nid, lines_cache, cwd=cwd
        )
        if not kind:
            return CoverageGapsResult(
                status="error", mode="symbol" if "::" in target else "file",
                target=target, diff_ref=diff_ref or "", basis=basis_default,
                total_checked=0, gap_count=0, items=(),
                candidates=candidates, suggestions=suggestions, error=err, exit_code=1,
            )
        file_tests = tests_for_file(fpath)
        has_sym_info = _file_has_symbol_level_test_info(graph, nid, file_tests, file_to_nid)

        # Symbol mode: exact coverage status & gap details for that symbol
        if kind == "symbol":
            covering = _effective_symbol_tests(
                graph, nid, symbol, file_tests, nid_to_file, file_to_nid, test_files, has_sym_info
            )
            span = _span_coverage(symbol, f"{nid}::{symbol}", "symbol", fpath, start_ln, end_ln, report)
            has_gap, reason, basis = _gap_reason(len(covering), span, has_report)
            item = GapItem(
                scope="symbol",
                file=fpath,
                symbol=symbol,
                qualified=f"{nid}::{symbol}",
                kind="symbol",
                line=start_ln,
                end_line=end_ln,
                covering_tests=len(covering),
                static_tests=covering,
                executable_lines=span.executable_lines,
                hit_lines=span.hit_lines,
                missed_lines=span.missed_lines,
                missed_ranges=span.missed_ranges,
                covered_ranges=span.covered_ranges,
                line_rate=span.line_rate,
                reason=reason,
                basis=basis,
                has_gap=has_gap,
                dynamic_contexts=span.dynamic_contexts,
            )
            return CoverageGapsResult(
                status="ok", mode="symbol", target=f"{fpath}::{symbol}",
                diff_ref=diff_ref or "", basis=basis,
                total_checked=1, gap_count=1 if has_gap else 0,
                items=(item,), report_format=report.format if report else "", exit_code=0,
            )

        # File mode: inspect every function/method/class symbol inside <file>
        symbols = _file_symbols(graph, nid, fpath, lines_cache)
        gap_items: list[GapItem] = []
        for sname, qual, skind, s_ln, e_ln in symbols:
            covering = _effective_symbol_tests(
                graph, nid, sname, file_tests, nid_to_file, file_to_nid, test_files, has_sym_info
            )
            span = _span_coverage(sname, qual, skind, fpath, s_ln, e_ln, report)
            has_gap, reason, basis = _gap_reason(len(covering), span, has_report)
            if has_gap:
                gap_items.append(GapItem(
                    scope="symbol",
                    file=fpath,
                    symbol=sname,
                    qualified=qual,
                    kind=skind,
                    line=s_ln,
                    end_line=e_ln,
                    covering_tests=len(covering),
                    static_tests=covering,
                    executable_lines=span.executable_lines,
                    hit_lines=span.hit_lines,
                    missed_lines=span.missed_lines,
                    missed_ranges=span.missed_ranges,
                    covered_ranges=span.covered_ranges,
                    line_rate=span.line_rate,
                    reason=reason,
                    basis=basis,
                    has_gap=True,
                    dynamic_contexts=span.dynamic_contexts,
                ))
        return CoverageGapsResult(
            status="ok", mode="file", target=fpath, diff_ref=diff_ref or "",
            basis=basis_default, total_checked=len(symbols), gap_count=len(gap_items),
            items=tuple(gap_items), report_format=report.format if report else "", exit_code=0,
        )

    # Mode 3: Diff mode (`--diff [REF]`)
    if diff_ref is not None:
        hunks, diff_err = _git_diff_hunks(abs_root, diff_ref)
        if diff_err:
            return CoverageGapsResult(
                status="error", mode="diff", target="", diff_ref=diff_ref,
                basis=basis_default, total_checked=0, gap_count=0, items=(),
                error=diff_err, exit_code=2,
            )
        changed_prod = sorted(f for f in hunks if f in prod_files)
        gap_items = []
        total_checked = 0
        for fpath in changed_prod:
            nid = file_to_nid[fpath]
            ftests = tests_for_file(fpath)
            fspan = _span_coverage(fpath, nid, "file", fpath, 0, 0, report)
            total_checked += 1
            has_gap, reason, basis = _gap_reason(len(ftests), fspan, has_report)
            if has_gap:
                gap_items.append(GapItem(
                    scope="file", file=fpath, symbol="", qualified=nid, kind="file",
                    line=0, end_line=0, covering_tests=len(ftests), static_tests=ftests,
                    executable_lines=fspan.executable_lines, hit_lines=fspan.hit_lines,
                    missed_lines=fspan.missed_lines, missed_ranges=fspan.missed_ranges,
                    covered_ranges=fspan.covered_ranges, line_rate=fspan.line_rate,
                    reason=reason, basis=basis, has_gap=True,
                    dynamic_contexts=fspan.dynamic_contexts,
                ))
            changed_lines = hunks.get(fpath, set())
            has_sym_info = _file_has_symbol_level_test_info(graph, nid, ftests, file_to_nid)
            for sname, qual, skind, s_ln, e_ln in _file_symbols(graph, nid, fpath, lines_cache):
                if not any(s_ln <= ln <= e_ln for ln in changed_lines):
                    continue
                total_checked += 1
                covering = _effective_symbol_tests(
                    graph, nid, sname, ftests, nid_to_file, file_to_nid, test_files, has_sym_info
                )
                sspan = _span_coverage(sname, qual, skind, fpath, s_ln, e_ln, report)
                shas_gap, sreason, sbasis = _gap_reason(len(covering), sspan, has_report)
                if shas_gap:
                    gap_items.append(GapItem(
                        scope="symbol", file=fpath, symbol=sname, qualified=qual, kind=skind,
                        line=s_ln, end_line=e_ln, covering_tests=len(covering), static_tests=covering,
                        executable_lines=sspan.executable_lines, hit_lines=sspan.hit_lines,
                        missed_lines=sspan.missed_lines, missed_ranges=sspan.missed_ranges,
                        covered_ranges=sspan.covered_ranges, line_rate=sspan.line_rate,
                        reason=sreason, basis=sbasis, has_gap=True,
                        dynamic_contexts=sspan.dynamic_contexts,
                    ))
        return CoverageGapsResult(
            status="ok", mode="diff", target="", diff_ref=diff_ref,
            basis=basis_default, total_checked=total_checked, gap_count=len(gap_items),
            items=tuple(gap_items), report_format=report.format if report else "", exit_code=0,
        )

    # Mode 4: Repo mode (`wingbox coverage gaps`)
    gap_items = []
    checked_prod = 0
    for fpath in sorted(prod_files):
        nid = file_to_nid[fpath]
        # Skip empty package marker files (e.g. empty __init__.py with no entities and no dynamic lines)
        if os.path.basename(fpath) == "__init__.py" and not graph.entities.get(nid):
            fspan_check = _span_coverage(fpath, nid, "file", fpath, 0, 0, report)
            if fspan_check.executable_lines == 0:
                continue
        checked_prod += 1
        ftests = tests_for_file(fpath)
        fspan = _span_coverage(fpath, nid, "file", fpath, 0, 0, report)
        has_gap, reason, basis = _gap_reason(len(ftests), fspan, has_report)
        if has_gap:
            gap_items.append(GapItem(
                scope="file", file=fpath, symbol="", qualified=nid, kind="file",
                line=0, end_line=0, covering_tests=len(ftests), static_tests=ftests,
                executable_lines=fspan.executable_lines, hit_lines=fspan.hit_lines,
                missed_lines=fspan.missed_lines, missed_ranges=fspan.missed_ranges,
                covered_ranges=fspan.covered_ranges, line_rate=fspan.line_rate,
                reason=reason, basis=basis, has_gap=True,
                dynamic_contexts=fspan.dynamic_contexts,
            ))
    return CoverageGapsResult(
        status="ok", mode="repo", target="", diff_ref="",
        basis=basis_default, total_checked=checked_prod, gap_count=len(gap_items),
        items=tuple(gap_items), report_format=report.format if report else "", exit_code=0,
    )


# ---------------------------------------------------------------------------
# Formatters: S-expression (default), JSON, Human
# ---------------------------------------------------------------------------

def _atom(value: str) -> str:
    return fact_json.atom(value)


def _span_to_json(span: SpanCoverage) -> dict[str, Any]:
    return {
        "name": span.name,
        "qualified": span.qualified,
        "kind": span.kind,
        "file": span.file,
        "line": span.line,
        "end_line": span.end_line,
        "executable_lines": span.executable_lines,
        "hit_lines": span.hit_lines,
        "missed_lines": list(span.missed_lines),
        "missed_ranges": list(span.missed_ranges),
        "covered_ranges": list(span.covered_ranges),
        "line_rate": span.line_rate,
        "contexts": list(span.dynamic_contexts),
    }


def format_coverage_for_json(result: CoverageForResult) -> str:
    if result.status != "ok":
        doc: dict[str, Any] = {
            "error": {"code": "ambiguous" if result.candidates else "error", "message": result.error},
            "coverage": {
                "command": "for",
                "status": "error",
                "target": result.target,
                "candidates": list(result.candidates),
                "suggestions": list(result.suggestions),
            },
        }
        return fact_json.render(doc)
    payload: dict[str, Any] = {
        "command": "for",
        "status": "ok",
        "target": result.target,
        "target_kind": result.target_kind,
        "file": result.file,
        "symbol": result.symbol or None,
        "line": result.line or None,
        "end_line": result.end_line or None,
        "basis": result.basis,
        "total_tests": len(result.tests),
        "direct_tests": sum(1 for t in result.tests if t.kind == "direct"),
        "transitive_tests": sum(1 for t in result.tests if t.kind == "transitive"),
        "tests": [
            {
                "file": t.file,
                "kind": t.kind,
                "distance": t.distance,
                "via": t.via or None,
                "production_count": t.production_count,
                "specificity": t.specificity,
                "symbol_refs": list(t.symbol_refs),
                "contexts": list(t.contexts),
                "basis": t.basis,
            }
            for t in result.tests
        ],
    }
    if result.dynamic is not None:
        payload["report_format"] = result.report_format
        payload["dynamic"] = _span_to_json(result.dynamic)
    return fact_json.render({"coverage": payload})


def format_coverage_for_sexp(result: CoverageForResult) -> str:
    if result.status != "ok":
        if result.candidates:
            rows = [f" ({_atom(c)})" for c in result.candidates]
            return "\n".join([f"(coverage-ambiguous {_atom(result.target)} :definitions {len(rows)}"] + rows) + ")"
        return f"(error coverage {_atom(result.error)})"
    target_label = f"{result.file}::{result.symbol}" if result.symbol else result.file
    direct_n = sum(1 for t in result.tests if t.kind == "direct")
    trans_n = sum(1 for t in result.tests if t.kind == "transitive")
    head = (
        f"(coverage-for {_atom(target_label)} :kind {result.target_kind} :basis {result.basis}"
        f" :tests {len(result.tests)} :direct {direct_n} :transitive {trans_n}"
    )
    if result.symbol and result.line:
        head += f" :lines {result.line}..{result.end_line}"
    if result.dynamic is not None:
        head += f" :hit {result.dynamic.hit_lines} :executable {result.dynamic.executable_lines}"
        if result.dynamic.line_rate is not None:
            head += f" :rate {result.dynamic.line_rate:.4f}"
    lines = [head]
    for t in result.tests:
        row = (
            f" (test {_atom(t.file)} :kind {t.kind} :distance {t.distance}"
            f" :specificity {t.specificity:.4f} :prod-files {t.production_count} :basis {t.basis}"
        )
        if t.via:
            row += f" :via {_atom(t.via)}"
        if t.symbol_refs:
            row += " (:refs " + " ".join(_atom(s) for s in t.symbol_refs) + ")"
        if t.contexts:
            row += " (:contexts " + " ".join(_atom(c) for c in t.contexts) + ")"
        lines.append(row + ")")
    if result.dynamic is not None and result.dynamic.missed_ranges:
        lines.append(" (missed-lines " + " ".join(result.dynamic.missed_ranges) + ")")
    return "\n".join(lines) + ")"


def format_coverage_for_human(result: CoverageForResult) -> str:
    if result.status != "ok":
        if result.candidates:
            body = "\n".join(f"  {c}" for c in result.candidates)
            return f"Ambiguous symbol {result.target}; choose one:\n{body}"
        return f"[wingbox coverage for] ERROR: {result.error}"
    label = f"{result.file}::{result.symbol}" if result.symbol else result.file
    lines = [f"Coverage for {label} ({result.basis}): {len(result.tests)} covering test(s)"]
    if result.dynamic is not None:
        rate_s = f"{result.dynamic.line_rate * 100:.1f}%" if result.dynamic.line_rate is not None else "n/a"
        lines.append(
            f"  dynamic ({result.report_format}): {result.dynamic.hit_lines}/{result.dynamic.executable_lines} lines ({rate_s})"
        )
        if result.dynamic.missed_ranges:
            lines.append("  missed lines: " + ", ".join(result.dynamic.missed_ranges))
    for t in result.tests:
        via_s = f" via {t.via}" if t.via else ""
        lines.append(
            f"  {t.file}  [{t.kind}, d={t.distance}{via_s}, specificity={t.specificity:.2f}, prod={t.production_count}, {t.basis}]"
        )
    return "\n".join(lines)


def format_coverage_of_json(result: CoverageOfResult) -> str:
    if result.status != "ok":
        return fact_json.render({
            "error": {"code": "error", "message": result.error},
            "coverage": {
                "command": "of",
                "status": "error",
                "test_file": result.test_file,
                "suggestions": list(result.suggestions),
            },
        })
    payload: dict[str, Any] = {
        "command": "of",
        "status": "ok",
        "test_file": result.test_file,
        "basis": result.basis,
        "direct_files": result.direct_files,
        "transitive_files": result.transitive_files,
        "total_files": result.total_files,
        "total_symbols": result.total_symbols,
        "specificity": result.specificity,
        "sources": [
            {
                "file": s.file,
                "kind": s.kind,
                "distance": s.distance,
                "symbols": list(s.symbols),
                "hit_lines": s.hit_lines,
                "basis": s.basis,
            }
            for s in result.sources
        ],
    }
    if result.report_format:
        payload["report_format"] = result.report_format
    return fact_json.render({"coverage": payload})


def format_coverage_of_sexp(result: CoverageOfResult) -> str:
    if result.status != "ok":
        return f"(error coverage {_atom(result.error)})"
    head = (
        f"(coverage-of {_atom(result.test_file)} :basis {result.basis}"
        f" :files {result.total_files} :direct {result.direct_files} :transitive {result.transitive_files}"
        f" :symbols {result.total_symbols} :specificity {result.specificity:.4f}"
    )
    lines = [head]
    for s in result.sources:
        row = f" (source {_atom(s.file)} :kind {s.kind} :distance {s.distance} :basis {s.basis}"
        if s.hit_lines:
            row += f" :hit-lines {s.hit_lines}"
        if s.symbols:
            row += " (:symbols " + " ".join(_atom(sym) for sym in s.symbols) + ")"
        lines.append(row + ")")
    return "\n".join(lines) + ")"


def format_coverage_of_human(result: CoverageOfResult) -> str:
    if result.status != "ok":
        return f"[wingbox coverage of] ERROR: {result.error}"
    lines = [
        f"Coverage of {result.test_file} ({result.basis}): "
        f"{result.total_files} production file(s) ({result.direct_files} direct, {result.transitive_files} transitive), "
        f"{result.total_symbols} symbol(s), specificity={result.specificity:.2f}"
    ]
    for s in result.sources:
        sym_s = f" symbols=[{', '.join(s.symbols)}]" if s.symbols else ""
        hit_s = f" hit-lines={s.hit_lines}" if s.hit_lines else ""
        lines.append(f"  {s.file}  [{s.kind}, d={s.distance}{hit_s}{sym_s}, {s.basis}]")
    return "\n".join(lines)


def format_coverage_gaps_json(result: CoverageGapsResult) -> str:
    if result.status != "ok":
        return fact_json.render({
            "error": {"code": "ambiguous" if result.candidates else "error", "message": result.error},
            "coverage": {
                "command": "gaps",
                "status": "error",
                "mode": result.mode,
                "target": result.target or None,
                "candidates": list(result.candidates),
                "suggestions": list(result.suggestions),
            },
        })
    payload: dict[str, Any] = {
        "command": "gaps",
        "status": "ok",
        "mode": result.mode,
        "target": result.target or None,
        "diff_ref": result.diff_ref or None,
        "basis": result.basis,
        "total_checked": result.total_checked,
        "gap_count": result.gap_count,
        "gaps": [
            {
                "scope": g.scope,
                "file": g.file,
                "symbol": g.symbol or None,
                "qualified": g.qualified,
                "kind": g.kind,
                "line": g.line or None,
                "end_line": g.end_line or None,
                "covering_tests": g.covering_tests,
                "static_tests": list(g.static_tests),
                "executable_lines": g.executable_lines,
                "hit_lines": g.hit_lines,
                "missed_lines": list(g.missed_lines),
                "missed_ranges": list(g.missed_ranges),
                "covered_ranges": list(g.covered_ranges),
                "line_rate": g.line_rate,
                "reason": g.reason,
                "has_gap": g.has_gap,
                "basis": g.basis,
                "contexts": list(g.dynamic_contexts),
            }
            for g in result.items
        ],
    }
    if result.report_format:
        payload["report_format"] = result.report_format
    return fact_json.render({"coverage": payload})


def format_coverage_gaps_sexp(result: CoverageGapsResult) -> str:
    if result.status != "ok":
        if result.candidates:
            rows = [f" ({_atom(c)})" for c in result.candidates]
            return "\n".join([f"(coverage-ambiguous {_atom(result.target)} :definitions {len(rows)}"] + rows) + ")"
        return f"(error coverage {_atom(result.error)})"
    head = f"(coverage-gaps :mode {result.mode}"
    if result.target:
        head += f" :target {_atom(result.target)}"
    if result.diff_ref:
        head += f" :diff {_atom(result.diff_ref)}"
    head += f" :basis {result.basis} :gaps {result.gap_count} :checked {result.total_checked}"
    lines = [head]
    for g in result.items:
        label = f"{g.file}::{g.symbol}" if g.symbol else g.file
        tag = "gap" if g.has_gap else "covered"
        row = f" ({tag} {g.scope} {_atom(label)} :kind {g.kind}"
        if g.line:
            row += f" :lines {g.line}..{g.end_line}"
        row += f" :tests {g.covering_tests}"
        if g.executable_lines:
            row += f" :hit {g.hit_lines} :executable {g.executable_lines}"
        if g.missed_ranges:
            row += " (:missed " + " ".join(g.missed_ranges) + ")"
        if g.covered_ranges and result.mode == "symbol":
            row += " (:covered " + " ".join(g.covered_ranges) + ")"
        if g.static_tests and result.mode == "symbol":
            row += " (:static-tests " + " ".join(_atom(t) for t in g.static_tests) + ")"
        row += f" :reason {g.reason} :basis {g.basis})"
        lines.append(row)
    return "\n".join(lines) + ")"


def format_coverage_gaps_human(result: CoverageGapsResult) -> str:
    if result.status != "ok":
        if result.candidates:
            body = "\n".join(f"  {c}" for c in result.candidates)
            return f"Ambiguous symbol {result.target}; choose one:\n{body}"
        return f"[wingbox coverage gaps] ERROR: {result.error}"
    scope_desc = result.target or (f"diff {result.diff_ref}" if result.diff_ref else "repository")
    lines = [
        f"Coverage gaps for {scope_desc} (mode={result.mode}, {result.basis}): "
        f"{result.gap_count} gap(s) out of {result.total_checked} checked"
    ]
    for g in result.items:
        label = f"{g.file}::{g.symbol}" if g.symbol else g.file
        span_s = f" lines {g.line}..{g.end_line}" if g.line else ""
        dyn_s = f" hit={g.hit_lines}/{g.executable_lines}" if g.executable_lines else ""
        miss_s = f" missed={','.join(g.missed_ranges)}" if g.missed_ranges else ""
        lines.append(f"  {label}{span_s}  [tests={g.covering_tests}{dyn_s}{miss_s}, {g.reason}, {g.basis}]")
    return "\n".join(lines)


__all__ = [
    "CoverageForResult",
    "CoverageGapsResult",
    "CoverageOfResult",
    "CoveredSource",
    "CoveringTest",
    "DynamicFileCoverage",
    "DynamicReport",
    "GapItem",
    "SpanCoverage",
    "compress_line_ranges",
    "format_coverage_for_human",
    "format_coverage_for_json",
    "format_coverage_for_sexp",
    "format_coverage_gaps_human",
    "format_coverage_gaps_json",
    "format_coverage_gaps_sexp",
    "format_coverage_of_human",
    "format_coverage_of_json",
    "format_coverage_of_sexp",
    "parse_coverage_report",
    "run_coverage_for",
    "run_coverage_gaps",
    "run_coverage_of",
]
