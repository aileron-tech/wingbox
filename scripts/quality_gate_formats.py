"""Output formatters for Wingbox Quality Gates (`wingbox gate` / `wingbox coverage gate`).

Pure functions taking a `QualityGateResult` (dataclass or dict matching the locked
QualityGateResult contract) and returning deterministic formatted output for:
  - json:     Clean deterministic JSON matching QualityGateResult
  - sexp:     Compact S-expression matching Wingbox CLI conventions
  - human:    Readable terminal summary and findings grouped by family
  - github:   Native GitHub Actions workflow commands (::warning / ::error / ::notice)
  - gitlab:   GitLab Code Quality JSON array (gl-code-quality-report.json)
  - azure:    Native Azure Pipelines logging commands (##vso[task.logissue ...])
  - sarif:    SARIF 2.1.0 JSON report (GitHub Code Scanning / enterprise SIEM)
  - markdown: Concise PR / MR summary table with clickable file:line locations

Zero network imports (REQ-SEC-001), 100% read-only, deterministic output, ASCII only.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Sequence

GATE_FORMATS: tuple[str, ...] = (
    "json",
    "sexp",
    "human",
    "github",
    "gitlab",
    "azure",
    "sarif",
    "markdown",
)

CANONICAL_FAMILIES: tuple[str, ...] = (
    "arch",
    "surfaces",
    "coverage",
    "wiring",
    "risk",
    "test-integrity",
    "security",
    "infra",
    "quality",
)

SARIF_SCHEMA_URI = "https://json.schemastore.org/sarif-2.1.0.json"
SARIF_VERSION = "2.1.0"
TOOL_INFO_URI = "https://wingbox.dev"

DEFAULT_RULE_DESCRIPTIONS: dict[str, tuple[str, str, str]] = {
    # rule_id -> (short_title, family, default_level)
    "ARCH001": ("Forbidden layer dependency", "arch", "error"),
    "ARCH002": ("Forbidden module edge", "arch", "error"),
    "ARCH003": ("Closed architecture allowlist violation", "arch", "error"),
    "ARCH004": ("Public exports deep-import bypass", "arch", "error"),
    "ARCH005": ("Architecture dependency cycle", "arch", "error"),
    "ARCH006": ("Safety isolation sink reachability", "arch", "error"),
    "ARCH007": ("Missing required dependency edge", "arch", "error"),
    "SURF001": ("Orphan frontend API call", "surfaces", "warning"),
    "SURF002": ("Breaking backend API or schema edit", "surfaces", "warning"),
    "SURF003": ("Cross-service data-access leak", "surfaces", "error"),
    "SURF004": ("Removed or renamed exported symbol with active callers", "surfaces", "error"),
    "SURF005": ("Cross-service .strict() Zod wire drift", "surfaces", "warning"),
    "COV001": ("Uncovered changed public symbol", "coverage", "warning"),
    "COV002": ("Uncovered impact-surface caller or consumer", "coverage", "warning"),
    "COV003": ("Affected test not executed in dynamic coverage report", "coverage", "warning"),
    "INSP001": ("Barrel export drift", "wiring", "warning"),
    "INSP002": ("Orphan newly exported symbol with zero callers", "wiring", "warning"),
    "INSP004": ("Unreachable newly added route or handler", "wiring", "warning"),
    "RISK001": ("High blast-radius hub change", "risk", "warning"),
    "RISK002": ("Disconnected scope-creep edit outside primary cluster", "risk", "warning"),
    "RISK003": ("New third-party dependency in restricted layer", "risk", "error"),
    "RISK004": ("Missing historically co-changed companion file", "risk", "warning"),
    "RISK005": ("High-churn hotspot with elevated blast radius", "risk", "warning"),
    "RISK006": ("Undeclared external dependency import missing from manifest", "risk", "warning"),
    "COMP001": ("Complex mixed boolean precedence expression", "quality", "warning"),
    "COMP002": ("High cyclomatic complexity or deep nesting", "quality", "warning"),
    "DUP001": ("Structural duplicate code block", "quality", "warning"),
    "DEAD001": ("Unreferenced dead export", "quality", "warning"),
    "PERF001": ("Forced synchronous layout or DOM thrashing in hot handler/loop", "quality", "warning"),
    "PERF002": ("Unbatched or uncached Canvas 2D rendering inside loop", "quality", "warning"),
    "TEST001": ("Deleted or skipped test on impact surface", "test-integrity", "error"),
    "TEST002": ("Quality gate or strictness config tampering", "test-integrity", "error"),
    "TEST003": ("New test covers zero changed production files", "test-integrity", "warning"),
    "SEC001": ("Route missing sibling auth guard", "security", "error"),
    "SEC002": ("Transitive flow from sensitive module to external sink", "security", "error"),
    "SEC003": ("Default-deny auth surface gap", "security", "error"),
    "SEC004": ("Missing tenant scope on backend-to-data path", "security", "warning"),
    "SEC005": ("Unsanitized error or upstream payload disclosure", "security", "warning"),
    "SEC006": ("Secret or PII logged to unredacted sink", "security", "error"),
    "SEC007": ("Agent tool missing boundary guard or effects entry", "security", "error"),
    "INFRA001": ("NetworkPolicy overlay parity drift", "infra", "error"),
    "INFRA002": ("Insecure or missing Kubernetes securityContext", "infra", "warning"),
    "INFRA003": ("Overly permissive Kubernetes RBAC role", "infra", "error"),
    "INFRA004": ("Caddyfile security header or CORS misconfiguration", "infra", "warning"),
    "TYPE001": ("Type error reported by the native type checker", "types", "error"),
    "TYPE002": ("Warning reported by the native type checker", "types", "warning"),
    "TYPE003": ("Type check did not run to completion", "types", "warning"),
}

_HEX_RE = re.compile(r"^[0-9a-f]{8,}$")


# ---------------------------------------------------------------------------
# Normalized immutable views
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _NormFinding:
    rule_id: str
    family: str
    severity: str
    file: str
    line: int
    end_line: int
    symbol: str
    message: str
    hint: str
    fingerprint: str
    metadata: dict[str, Any]


@dataclass(frozen=True)
class _NormMetrics:
    diff_symbol_coverage: Optional[float]
    impact_surface_coverage: Optional[float]
    blast_radius_direct: int
    blast_radius_transitive: int
    findings_by_family: dict[str, int]
    elapsed_ms: float


@dataclass(frozen=True)
class _NormResult:
    status: str
    root: str
    diff_ref: Optional[str]
    checked_files: tuple[str, ...]
    checks_run: tuple[str, ...]
    metrics: _NormMetrics
    findings: tuple[_NormFinding, ...]
    error: Optional[str]
    exit_code: int


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _deterministic_fingerprint(
    rule_id: str,
    family: str,
    file_path: str,
    line: int,
    symbol: str,
    message: str,
) -> str:
    raw = f"{rule_id}|{family}|{file_path}|{line}|{symbol}|{message}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _normalize_severity(raw: Any) -> str:
    text = str(raw or "warning").strip().lower()
    if text in ("error", "warning", "info"):
        return text
    return "warning"


def _normalize_finding(item: Any) -> _NormFinding:
    rule_id = str(_get(item, "rule_id", "") or "GATE000").strip()
    family = str(_get(item, "family", "") or "wiring").strip()
    severity = _normalize_severity(_get(item, "severity", "warning"))
    raw_file = str(_get(item, "file", "") or "").replace("\\", "/")
    while raw_file.startswith("./"):
        raw_file = raw_file[2:]
    file_path = raw_file.lstrip("/")
    raw_line = _get(item, "line", 1)
    try:
        line = max(1, int(raw_line)) if raw_line is not None else 1
    except (TypeError, ValueError):
        line = 1
    raw_end = _get(item, "end_line", line)
    try:
        end_line = max(line, int(raw_end)) if raw_end is not None else line
    except (TypeError, ValueError):
        end_line = line
    symbol = str(_get(item, "symbol", "") or "")
    message = str(_get(item, "message", "") or "")
    hint = str(_get(item, "hint", "") or "")
    raw_fp = str(_get(item, "fingerprint", "") or "").strip().lower()
    fingerprint = (
        raw_fp
        if _HEX_RE.match(raw_fp)
        else _deterministic_fingerprint(rule_id, family, file_path, line, symbol, message)
    )
    raw_meta = _get(item, "metadata", None)
    metadata = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
    return _NormFinding(
        rule_id=rule_id,
        family=family,
        severity=severity,
        file=file_path,
        line=line,
        end_line=end_line,
        symbol=symbol,
        message=message,
        hint=hint,
        fingerprint=fingerprint,
        metadata=metadata,
    )


def _column(finding: "_NormFinding") -> Optional[int]:
    """1-based start column a finding carries in its metadata (the `types` family), else None."""
    value = finding.metadata.get("column")
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _end_column(finding: "_NormFinding") -> Optional[int]:
    value = finding.metadata.get("end_column")
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _opt_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _normalize_metrics(raw: Any, findings: Sequence[_NormFinding]) -> _NormMetrics:
    diff_cov = _opt_float(_get(raw, "diff_symbol_coverage", None)) if raw is not None else None
    impact_cov = _opt_float(_get(raw, "impact_surface_coverage", None)) if raw is not None else None
    direct = int(_get(raw, "blast_radius_direct", 0) or 0) if raw is not None else 0
    transitive = int(_get(raw, "blast_radius_transitive", 0) or 0) if raw is not None else 0
    elapsed = float(_get(raw, "elapsed_ms", 0.0) or 0.0) if raw is not None else 0.0
    raw_by_fam = _get(raw, "findings_by_family", None) if raw is not None else None
    if isinstance(raw_by_fam, Mapping) and raw_by_fam:
        by_family = {str(k): int(v) for k, v in raw_by_fam.items()}
    else:
        counts: dict[str, int] = {}
        for f in findings:
            counts[f.family] = counts.get(f.family, 0) + 1
        by_family = counts
    return _NormMetrics(
        diff_symbol_coverage=diff_cov,
        impact_surface_coverage=impact_cov,
        blast_radius_direct=direct,
        blast_radius_transitive=transitive,
        findings_by_family=by_family,
        elapsed_ms=round(elapsed, 2),
    )


def _normalize_result(result: Any) -> _NormResult:
    raw_findings = _get(result, "findings", ()) or ()
    findings = tuple(_normalize_finding(f) for f in raw_findings)
    metrics = _normalize_metrics(_get(result, "metrics", None), findings)
    raw_status = str(_get(result, "status", "pass") or "pass").strip().lower()
    if raw_status not in ("pass", "warn", "fail"):
        raw_status = "fail" if raw_status == "error" else "pass"
    root = str(_get(result, "root", "") or "")
    raw_diff = _get(result, "diff_ref", None)
    diff_ref = str(raw_diff) if raw_diff not in (None, "") else None
    raw_checked = _get(result, "checked_files", ()) or ()
    checked_files = tuple(str(p).replace("\\", "/") for p in raw_checked)
    raw_checks = _get(result, "checks_run", ()) or ()
    checks_run = tuple(str(c) for c in raw_checks)
    raw_error = _get(result, "error", None)
    error = str(raw_error) if raw_error else None
    exit_code = int(_get(result, "exit_code", 0) or 0)
    return _NormResult(
        status=raw_status,
        root=root,
        diff_ref=diff_ref,
        checked_files=checked_files,
        checks_run=checks_run,
        metrics=metrics,
        findings=findings,
        error=error,
        exit_code=exit_code,
    )


# ---------------------------------------------------------------------------
# Pure formatting helpers
# ---------------------------------------------------------------------------


def _sexp_atom(value: str) -> str:
    if value and not value.startswith(":") and not any(ch in value for ch in ' "();\\\n\t\r'):
        return value
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r", " ")
        .replace("\n", " ")
    )
    return f'"{escaped}"'


def _sexp_str(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r", " ")
        .replace("\n", " ")
    )
    return f'"{escaped}"'


def _pct(ratio: Optional[float]) -> str:
    if ratio is None:
        return "n/a"
    return f"{ratio * 100.0:.1f}%"


def _github_escape_prop(value: str) -> str:
    return (
        value.replace("%", "%25")
        .replace("\r", "%0D")
        .replace("\n", "%0A")
        .replace(":", "%3A")
        .replace(",", "%2C")
    )


def _github_escape_data(value: str) -> str:
    return (
        value.replace("%", "%25")
        .replace("\r", "%0D")
        .replace("\n", "%0A")
    )


def _azure_escape_prop(value: str) -> str:
    return (
        value.replace("%", "%AZP25")
        .replace("\r", "%0D")
        .replace("\n", "%0A")
        .replace(";", "%3B")
        .replace("]", "%5D")
    )


def _azure_escape_data(value: str) -> str:
    return (
        value.replace("%", "%AZP25")
        .replace("\r", "%0D")
        .replace("\n", "%0A")
    )


def _md_cell(value: str) -> str:
    return value.replace("|", "\\|").replace("\r\n", " ").replace("\n", " ").strip()


def _rule_title(rule_id: str, catalog: Optional[Mapping[str, Any]] = None) -> str:
    if catalog and rule_id in catalog:
        entry = catalog[rule_id]
        if isinstance(entry, str):
            return entry
        if isinstance(entry, Mapping):
            title = entry.get("title") or entry.get("short_description") or entry.get("description")
            if title:
                return str(title)
        title = getattr(entry, "title", None) or getattr(entry, "description", None)
        if title:
            return str(title)
    if rule_id in DEFAULT_RULE_DESCRIPTIONS:
        return DEFAULT_RULE_DESCRIPTIONS[rule_id][0]
    return rule_id


def _load_rule_catalog() -> dict[str, Any]:
    """Optionally load RULE_CATALOG from quality_gates if present."""
    try:
        import quality_gates  # type: ignore[import-not-found]

        cat = getattr(quality_gates, "RULE_CATALOG", None)
        if isinstance(cat, Mapping):
            return dict(cat)
    except Exception:
        pass
    return {}


def _finding_to_dict(f: _NormFinding) -> dict[str, Any]:
    return {
        "rule_id": f.rule_id,
        "family": f.family,
        "severity": f.severity,
        "file": f.file,
        "line": f.line,
        "end_line": f.end_line,
        "symbol": f.symbol,
        "message": f.message,
        "hint": f.hint,
        "fingerprint": f.fingerprint,
        "metadata": dict(sorted(f.metadata.items())),
    }


def _result_to_dict(norm: _NormResult) -> dict[str, Any]:
    ordered_by_family: dict[str, int] = {}
    for fam in CANONICAL_FAMILIES:
        if fam in norm.metrics.findings_by_family:
            ordered_by_family[fam] = norm.metrics.findings_by_family[fam]
    for fam in sorted(norm.metrics.findings_by_family):
        if fam not in ordered_by_family:
            ordered_by_family[fam] = norm.metrics.findings_by_family[fam]

    payload: dict[str, Any] = {
        "status": norm.status,
        "root": norm.root,
        "diff_ref": norm.diff_ref,
        "checked_files": list(norm.checked_files),
        "checks_run": list(norm.checks_run),
        "metrics": {
            "diff_symbol_coverage": norm.metrics.diff_symbol_coverage,
            "impact_surface_coverage": norm.metrics.impact_surface_coverage,
            "blast_radius_direct": norm.metrics.blast_radius_direct,
            "blast_radius_transitive": norm.metrics.blast_radius_transitive,
            "findings_by_family": ordered_by_family,
            "elapsed_ms": norm.metrics.elapsed_ms,
        },
        "findings": [_finding_to_dict(f) for f in norm.findings],
    }
    if norm.error:
        payload["error"] = norm.error
    return payload


# ---------------------------------------------------------------------------
# Public formatters
# ---------------------------------------------------------------------------


def format_gate_json(result: Any) -> str:
    """Clean deterministic JSON matching the QualityGateResult contract."""
    norm = _normalize_result(result)
    return json.dumps(_result_to_dict(norm), indent=2, ensure_ascii=True)


def format_gate_sexp(result: Any) -> str:
    """Compact S-expression matching Wingbox CLI conventions."""
    norm = _normalize_result(result)
    if norm.error:
        return f"(error quality-gate {_sexp_str(norm.error)})"
    checks_s = " ".join(_sexp_atom(c) for c in norm.checks_run)
    parts = [f"(quality-gate :status {norm.status}"]
    if norm.diff_ref is not None:
        parts.append(f":diff {_sexp_atom(norm.diff_ref)}")
    parts.append(f":checks ({checks_s})")
    parts.append(f":checked-files {len(norm.checked_files)}")
    parts.append(f":findings {len(norm.findings)}")
    parts.append(f":blast-direct {norm.metrics.blast_radius_direct}")
    parts.append(f":blast-transitive {norm.metrics.blast_radius_transitive}")
    if norm.metrics.diff_symbol_coverage is not None:
        parts.append(f":diff-coverage {norm.metrics.diff_symbol_coverage:.4f}")
    if norm.metrics.impact_surface_coverage is not None:
        parts.append(f":impact-coverage {norm.metrics.impact_surface_coverage:.4f}")
    parts.append(f":elapsed-ms {norm.metrics.elapsed_ms:.2f}")
    header = " ".join(parts)
    if not norm.findings:
        return header + ")"
    lines = [header]
    for f in norm.findings:
        row_parts = [
            f" (gate-finding {f.rule_id} {f.family} {f.severity} {_sexp_str(f.file)}",
            f":line {f.line}",
            f":end-line {f.end_line}",
        ]
        if _column(f) is not None:
            row_parts.append(f":col {_column(f)}")
        if f.symbol:
            row_parts.append(f":symbol {_sexp_str(f.symbol)}")
        row_parts.append(f":fingerprint {_sexp_str(f.fingerprint)}")
        row_parts.append(f":message {_sexp_str(f.message)}")
        if f.hint:
            row_parts.append(f":hint {_sexp_str(f.hint)}")
        lines.append(" ".join(row_parts) + ")")
    return "\n".join(lines) + ")"


def format_gate_human(result: Any) -> str:
    """Readable terminal summary with findings grouped by family."""
    norm = _normalize_result(result)
    if norm.error:
        return f"[wingbox gate] ERROR: {norm.error}"
    lines = [
        f"Wingbox Quality Gate: {norm.status.upper()} "
        f"({len(norm.findings)} finding(s), {len(norm.checked_files)} file(s) checked, "
        f"{norm.metrics.elapsed_ms:.1f} ms)",
    ]
    if norm.diff_ref is not None:
        lines.append(f"  Diff ref: {norm.diff_ref}")
    if norm.checks_run:
        lines.append(f"  Checks: {', '.join(norm.checks_run)}")
    lines.append(
        f"  Blast radius: {norm.metrics.blast_radius_direct} direct, "
        f"{norm.metrics.blast_radius_transitive} transitive"
    )
    lines.append(
        f"  Diff symbol coverage: {_pct(norm.metrics.diff_symbol_coverage)} | "
        f"Impact surface coverage: {_pct(norm.metrics.impact_surface_coverage)}"
    )
    if not norm.findings:
        lines.append("  No findings.")
        return "\n".join(lines)

    grouped: dict[str, list[_NormFinding]] = {}
    for f in norm.findings:
        grouped.setdefault(f.family, []).append(f)

    ordered_families = [fam for fam in CANONICAL_FAMILIES if fam in grouped]
    ordered_families.extend(sorted(fam for fam in grouped if fam not in ordered_families))

    for fam in ordered_families:
        items = grouped[fam]
        lines.append("")
        lines.append(f"[{fam}] ({len(items)} finding(s))")
        for f in items:
            loc = f.file or "<repository>"
            if f.file:
                span = f"{f.line}-{f.end_line}" if f.end_line > f.line else str(f.line)
                loc = f"{f.file}:{span}"
                if _column(f) is not None and f.end_line <= f.line:
                    loc = f"{f.file}:{f.line}:{_column(f)}"
            sym_s = f" ({f.symbol})" if f.symbol else ""
            lines.append(f"  {f.severity.upper()} {f.rule_id} {loc}{sym_s}")
            lines.append(f"    {f.message}")
            if f.hint:
                lines.append(f"    hint: {f.hint}")
    return "\n".join(lines)


def format_gate_github(
    result: Any,
    *,
    strict: bool = False,
    rule_catalog: Optional[Mapping[str, Any]] = None,
) -> str:
    """Native GitHub Actions workflow commands (::warning / ::error / ::notice)."""
    norm = _normalize_result(result)
    if norm.error:
        return f"::error title=Wingbox Quality Gate Error::{_github_escape_data(norm.error)}"
    if not norm.findings:
        return ""
    catalog = rule_catalog if rule_catalog is not None else _load_rule_catalog()
    lines: list[str] = []
    for f in norm.findings:
        if f.severity == "error" or (strict and f.severity == "warning"):
            level = "error"
        elif f.severity == "info":
            level = "notice"
        else:
            level = "warning"
        title = f"{f.rule_id} {_rule_title(f.rule_id, catalog)}"
        props: list[str] = []
        if f.file:
            props.append(f"file={_github_escape_prop(f.file)}")
            props.append(f"line={f.line}")
            props.append(f"endLine={f.end_line}")
            if _column(f) is not None:
                props.append(f"col={_column(f)}")
                if _end_column(f) is not None and f.end_line == f.line:
                    props.append(f"endColumn={_end_column(f)}")
        props.append(f"title={_github_escape_prop(title)}")
        body = f.message
        if f.hint:
            body = f"{body} (hint: {f.hint})"
        lines.append(f"::{level} {','.join(props)}::{_github_escape_data(body)}")
    return "\n".join(lines)


def _gitlab_severity(finding: _NormFinding) -> str:
    if finding.severity == "info":
        return "info"
    if finding.severity == "error":
        if finding.family in ("security", "test-integrity") or finding.metadata.get("critical"):
            return "critical"
        return "major"
    return "minor"


def format_gate_gitlab(result: Any) -> str:
    """Valid GitLab Code Quality JSON array (gl-code-quality-report.json)."""
    norm = _normalize_result(result)
    entries: list[dict[str, Any]] = []
    if norm.error:
        entries.append(
            {
                "description": f"WINGBOX_ERROR: {norm.error}",
                "check_name": "WINGBOX_ERROR",
                "fingerprint": _deterministic_fingerprint(
                    "WINGBOX_ERROR", "gate", ".", 1, "", norm.error
                ),
                "severity": "critical",
                "location": {
                    "path": ".",
                    "lines": {"begin": 1},
                },
            }
        )
        return json.dumps(entries, indent=2, ensure_ascii=True)

    for f in norm.findings:
        desc = f"{f.rule_id}: {f.message}"
        if f.hint:
            desc = f"{desc} ({f.hint})"
        loc_lines: dict[str, int] = {"begin": f.line}
        if f.end_line > f.line:
            loc_lines["end"] = f.end_line
        entries.append(
            {
                "description": desc,
                "check_name": f.rule_id,
                "fingerprint": f.fingerprint,
                "severity": _gitlab_severity(f),
                "location": {
                    "path": f.file or ".",
                    "lines": loc_lines,
                },
            }
        )
    return json.dumps(entries, indent=2, ensure_ascii=True)


def format_gate_azure(result: Any, *, strict: bool = False) -> str:
    """Native Azure Pipelines logging commands (##vso[task.logissue ...])."""
    norm = _normalize_result(result)
    if norm.error:
        return f"##vso[task.logissue type=error;code=WINGBOX_ERROR]{_azure_escape_data(norm.error)}"
    if not norm.findings:
        return ""
    lines: list[str] = []
    for f in norm.findings:
        issue_type = "error" if (f.severity == "error" or (strict and f.severity == "warning")) else "warning"
        props = [f"type={issue_type}"]
        if f.file:
            props.append(f"sourcepath={_azure_escape_prop(f.file)}")
            props.append(f"linenumber={f.line}")
        props.append(f"code={_azure_escape_prop(f.rule_id)}")
        body = f.message
        if f.hint:
            body = f"{body} (hint: {f.hint})"
        lines.append(f"##vso[task.logissue {';'.join(props)}]{_azure_escape_data(body)}")
    return "\n".join(lines)


def _sarif_level(severity: str) -> str:
    if severity == "error":
        return "error"
    if severity == "info":
        return "note"
    return "warning"


def format_gate_sarif(
    result: Any,
    *,
    tool_version: str = "0.28.0",
    rule_catalog: Optional[Mapping[str, Any]] = None,
) -> str:
    """Valid SARIF 2.1.0 JSON report."""
    norm = _normalize_result(result)
    catalog = rule_catalog if rule_catalog is not None else _load_rule_catalog()

    rule_ids: set[str] = {f.rule_id for f in norm.findings}
    # Include catalog rules for checks that ran when available
    if norm.checks_run:
        active_families = set(norm.checks_run)
        for rid, (_title, fam, _lvl) in DEFAULT_RULE_DESCRIPTIONS.items():
            if fam in active_families:
                rule_ids.add(rid)
    elif not rule_ids:
        for rid in DEFAULT_RULE_DESCRIPTIONS:
            rule_ids.add(rid)

    rules: list[dict[str, Any]] = []
    for rid in sorted(rule_ids):
        short_desc = _rule_title(rid, catalog)
        cat_entry = catalog.get(rid) if isinstance(catalog, Mapping) else None
        default_fam = DEFAULT_RULE_DESCRIPTIONS.get(rid, (rid, "gate", "warning"))[1]
        default_lvl = DEFAULT_RULE_DESCRIPTIONS.get(rid, (rid, "gate", "warning"))[2]
        if isinstance(cat_entry, Mapping):
            default_fam = str(cat_entry.get("family") or default_fam)
            default_lvl = str(cat_entry.get("severity") or default_lvl)
        rule_obj: dict[str, Any] = {
            "id": rid,
            "name": rid,
            "shortDescription": {"text": short_desc},
            "defaultConfiguration": {"level": _sarif_level(default_lvl)},
            "properties": {"tags": ["wingbox", default_fam]},
        }
        if isinstance(cat_entry, Mapping) and cat_entry.get("description"):
            rule_obj["fullDescription"] = {"text": str(cat_entry["description"])}
        rules.append(rule_obj)

    sarif_results: list[dict[str, Any]] = []
    for f in norm.findings:
        msg_text = f.message if not f.hint else f"{f.message} Hint: {f.hint}"
        entry: dict[str, Any] = {
            "ruleId": f.rule_id,
            "level": _sarif_level(f.severity),
            "message": {"text": msg_text},
            "partialFingerprints": {
                "primaryLocationLineHash": f.fingerprint,
            },
            "properties": {
                "family": f.family,
                "symbol": f.symbol,
                "hint": f.hint,
            },
        }
        if f.file:
            region: dict[str, Any] = {"startLine": f.line, "endLine": f.end_line}
            if _column(f) is not None:
                region["startColumn"] = _column(f)
                if _end_column(f) is not None and f.end_line == f.line:
                    region["endColumn"] = _end_column(f)
            entry["locations"] = [
                {
                    "physicalLocation": {
                        "artifactLocation": {"uri": f.file},
                        "region": region,
                    }
                }
            ]
        sarif_results.append(entry)

    run_obj: dict[str, Any] = {
        "tool": {
            "driver": {
                "name": "wingbox",
                "informationUri": TOOL_INFO_URI,
                "version": tool_version,
                "rules": rules,
            }
        },
        "results": sarif_results,
    }
    if norm.error:
        run_obj["invocations"] = [
            {
                "executionSuccessful": False,
                "toolExecutionNotifications": [
                    {
                        "level": "error",
                        "message": {"text": norm.error},
                    }
                ],
            }
        ]
    else:
        run_obj["invocations"] = [{"executionSuccessful": True}]

    document: dict[str, Any] = {
        "$schema": SARIF_SCHEMA_URI,
        "version": SARIF_VERSION,
        "runs": [run_obj],
    }
    return json.dumps(document, indent=2, ensure_ascii=True)


def _is_blocking_finding(
    finding: _NormFinding,
    *,
    strict: bool = False,
    fail_on: Optional[str] = None,
    block_rules: frozenset[str] = frozenset(),
) -> bool:
    """Classify a finding as Must Fix (Blocking) vs Hardening Hints (Advisory)."""
    norm_fail_on = fail_on.strip().lower() if isinstance(fail_on, str) and fail_on.strip() else None
    if strict or norm_fail_on is not None or block_rules:
        if strict:
            return True
        if norm_fail_on == "warning" and finding.severity in ("error", "warning"):
            return True
        if norm_fail_on == "error" and finding.severity == "error":
            return True
        if block_rules and finding.rule_id.upper() in block_rules and finding.severity != "info":
            return True
        return False
    return finding.severity == "error"


def _code_lang_for_file(file_path: str) -> str:
    """Choose a Markdown code fence language tag from a finding file path."""
    low = (file_path or "").lower()
    if low.endswith((".ts", ".tsx", ".mts", ".cts")):
        return "ts"
    if low.endswith((".js", ".jsx", ".mjs", ".cjs")):
        return "js"
    if low.endswith(".py"):
        return "python"
    if low.endswith(".go"):
        return "go"
    if low.endswith(".rs"):
        return "rust"
    if low.endswith(".java"):
        return "java"
    if low.endswith(".cs"):
        return "csharp"
    if low.endswith((".yaml", ".yml")):
        return "yaml"
    if "caddyfile" in low:
        return "caddyfile"
    return "ts"


def _file_stem(file_path: str) -> str:
    """Return basename without extension for import/export examples."""
    base = (file_path or "").rsplit("/", 1)[-1]
    return base.rsplit(".", 1)[0] if "." in base else (base or "module")


def _markdown_fix_example(
    rule_id: str,
    items: Sequence[_NormFinding],
) -> Optional[tuple[str, str]]:
    """Return `(fence_lang, code_snippet)` tailored to `rule_id` and the first finding."""
    rid = rule_id.strip().upper()
    first = items[0] if items else None
    fpath = first.file if first else ""
    sym = (first.symbol if first and first.symbol else "targetSymbol").split("(")[0].strip() or "targetSymbol"
    msg_low = (first.message.lower() if first else "")
    lang = _code_lang_for_file(fpath)
    stem = _file_stem(fpath)

    if rid in ("SEC001", "SEC003"):
        if "webhook" in msg_low or "hmac" in msg_low or "signature" in msg_low:
            if lang == "python":
                return (
                    "python",
                    "import hmac, hashlib\n\n"
                    "def verify_webhook_signature(raw_body: bytes, sig_header: str, secret: bytes) -> bool:\n"
                    "    expected = hmac.new(secret, raw_body, hashlib.sha256).hexdigest()\n"
                    "    return hmac.compare_digest(expected, sig_header)\n",
                )
            return (
                "ts",
                "import { createHmac, timingSafeEqual } from 'node:crypto';\n\n"
                "function verifyWebhookSignature(rawBody: Buffer, signature: string, secret: string): boolean {\n"
                "  const expected = createHmac('sha256', secret).update(rawBody).digest('hex');\n"
                "  return timingSafeEqual(Buffer.from(expected), Buffer.from(signature));\n"
                "}\n",
            )
        if "exclude" in msg_low:
            return (
                "ts",
                "// Keep sensitive routes inside AuthMiddleware, or guard excluded routes explicitly:\n"
                "@UseGuards(InternalTokenGuard)\n"
                "@Controller('internal/hooks')\n"
                "export class ChannelHooksController { ... }\n",
            )
        if lang == "python":
            return (
                "python",
                "@router.post('/endpoint', dependencies=[Depends(require_auth)])\n"
                "async def handler(user: User = Depends(current_user)):\n"
                "    ...\n",
            )
        return (
            "ts",
            "// Protect the route with an auth guard, or opt out explicitly if public:\n"
            "@UseGuards(AuthGuard)\n"
            "@Post('endpoint')\n"
            "async handler(@Req() req: AuthRequest) { ... }\n\n"
            "// If intentionally public, annotate explicitly:\n"
            "@Public()\n",
        )

    if rid == "SEC002":
        return (
            "yaml",
            "# Route sensitive data through a redacting boundary, or allowlist a vetted sink in .wingbox/config.yaml:\n"
            "security:\n"
            "  approved_sinks: [src/audit/redacted-client.ts]\n",
        )

    if rid == "SEC004":
        if lang == "python":
            return (
                "python",
                "async def get_resource(item_id: str, workspace_id: str = Depends(require_workspace_id)):\n"
                "    return await repo.find_by_id(item_id, workspace_id=workspace_id)\n",
            )
        return (
            "ts",
            "async getResource(@Param('id') id: string, @CurrentWorkspace() workspaceId: string) {\n"
            "  return this.repo.findScoped({ id, workspaceId });\n"
            "}\n",
        )

    if rid == "SEC005":
        if lang == "python":
            return (
                "python",
                "except Exception as exc:\n"
                "    logger.exception('Upstream call failed')\n"
                "    raise HTTPException(status_code=502, detail=sanitize_error(exc))\n",
            )
        return (
            "ts",
            "try {\n"
            "  return await this.upstream.fetch(req);\n"
            "} catch (error) {\n"
            "  this.logger.error('Upstream call failed', { code: getErrorCode(error) });\n"
            "  throw new BadGatewayException(sanitizeError(error));\n"
            "}\n",
        )

    if rid == "SEC006":
        if lang == "python":
            return (
                "python",
                "logger.info('Auth request', extra=redact_secrets({'token': api_key, 'user_id': user_id}))\n",
            )
        return (
            "ts",
            "logger.info('Auth request', redactSecrets({ botToken, authorization, userId }));\n",
        )

    if rid == "SEC007":
        return (
            "ts",
            "// 1. Declare tool side-effect class in BUILT_IN_TOOL_EFFECTS:\n"
            "['my_tool', 'READ'],\n\n"
            "// 2. Wrap execution with chroot/web boundary guard:\n"
            "const handler = applyChrootGuard(async (input) => { ... });\n",
        )

    if rid == "INFRA001":
        return (
            "yaml",
            "# Include the NetworkPolicy in stage/prod kustomization.yaml to match dev:\n"
            "resources:\n"
            "  - ../../base\n"
            "  - network-policy.yaml\n",
        )

    if rid == "INFRA002":
        return (
            "yaml",
            "spec:\n"
            "  automountServiceAccountToken: false\n"
            "  securityContext:\n"
            "    runAsNonRoot: true\n"
            "  containers:\n"
            "    - name: app\n"
            "      securityContext:\n"
            "        allowPrivilegeEscalation: false\n"
            "        capabilities:\n"
            "          drop: [\"ALL\"]\n",
        )

    if rid == "INFRA003":
        return (
            "yaml",
            "# Scope RBAC to least privilege (avoid secrets CRUD and pods/exec):\n"
            "rules:\n"
            "  - apiGroups: [\"\"]\n"
            "    resources: [\"configmaps\"]\n"
            "    verbs: [\"get\", \"list\"]\n",
        )

    if rid == "INFRA004":
        if "cors" in msg_low or "http://" in msg_low or "credentials" in msg_low:
            return (
                "caddyfile",
                "@allowed_origin header_regexp origin Origin ^https://([a-z0-9-]+\\.)?example\\.com$\n"
                "header @allowed_origin {\n"
                "    Access-Control-Allow-Origin {http.request.header.Origin}\n"
                "    Access-Control-Allow-Credentials true\n"
                "}\n",
            )
        return (
            "caddyfile",
            "header {\n"
            "    Strict-Transport-Security \"max-age=31536000; includeSubDomains\"\n"
            "    X-Frame-Options \"DENY\"\n"
            "    X-Content-Type-Options \"nosniff\"\n"
            "    Referrer-Policy \"strict-origin-when-cross-origin\"\n"
            "}\n",
        )

    if rid == "SURF004":
        if lang == "python":
            return (
                "python",
                f"# Keep a compatibility alias or update all callers of `{sym}`:\n"
                f"{sym} = new_{sym}\n",
            )
        return (
            "ts",
            f"// Update all callers or keep a deprecated re-export alias for `{sym}`:\n"
            f"export {{ newSymbol as {sym} }} from './{stem}';\n",
        )

    if rid == "SURF005":
        return (
            "ts",
            "// Deploy the consumer BEFORE the producer, or relax .strict() during rollout:\n"
            "const PayloadSchema = z.object({ /* existing + optional new fields */ }).passthrough();\n",
        )

    if rid in ("COV001", "COV002"):
        if lang == "python":
            return (
                "python",
                f"def test_{sym}_behavior():\n"
                f"    result = {sym}(...)\n"
                f"    assert result == expected\n",
            )
        if lang == "go":
            return (
                "go",
                f"func Test{sym}(t *testing.T) {{\n"
                f"    got := {sym}(...)\n"
                f"    if got != want {{ t.Fatalf(\"got %v, want %v\", got, want) }}\n"
                f"}}\n",
            )
        return (
            "ts",
            f"it('handles {sym} changed behavior', () => {{\n"
            f"  const result = {sym}(/* args */);\n"
            f"  expect(result).toEqual(expected);\n"
            f"}});\n",
        )

    if rid == "COV003":
        return (
            "bash",
            f"# Execute the affected test suite and pass its coverage report via --from:\n"
            f"wingbox gate --diff origin/main --from coverage/lcov.info\n",
        )

    if rid == "INSP001":
        if lang == "python":
            return ("python", f"from .{stem} import {sym}\n")
        return ("ts", f"export * from './{stem}';\n")

    if rid == "INSP002":
        if lang == "python":
            return ("python", f"# Either wire `{sym}` into a caller, or prefix as internal `_{sym}`\n")
        return (
            "ts",
            f"// Wire `{sym}` into a caller/barrel, or remove `export` if internal:\n"
            f"function {sym}(...) {{ ... }}\n",
        )

    if rid == "INSP004":
        return (
            "ts",
            f"// Mount `{stem}` in the application router/module:\n"
            f"import {{ {sym} }} from './{stem}';\n"
            f"app.use('/api', {sym});\n",
        )

    if rid in ("TEST001", "TEST003"):
        return (
            "ts",
            "// Keep existing test cases active and exercise the changed production module directly:\n"
            f"import {{ {sym} }} from './{stem}';\n"
            f"it('verifies {sym}', () => {{ expect({sym}(...)).toBeDefined(); }});\n",
        )

    if rid == "TEST002":
        return (
            "bash",
            "# Shrink baseline safely instead of editing/deleting policy files:\n"
            "wingbox arch ratchet --shrink\n",
        )

    if rid == "RISK004":
        companion = sym or "companion-file"
        return (
            "bash",
            f"# Check whether the co-changed companion needs a matching update:\n"
            f"git log -n 10 --stat -- {fpath} {companion}\n",
        )

    if rid == "RISK005":
        return (
            "bash",
            f"# Review all transitive dependents of this churn hotspot before merge:\n"
            f"wingbox impact {fpath}\n",
        )

    if rid == "RISK006":
        pkg = sym or "missing-package"
        return (
            "toml",
            f"# Either declare '{pkg}' in pyproject.toml / package.json (or dev-dependencies),\n"
            f"# or replace it with a standard-library module (e.g. unittest instead of pytest):\n"
            f"dependencies = [\"{pkg}\"]\n",
        )

    if rid == "COMP001":
        return (
            "ts",
            "// Decompose mixed && / || conditions with explicit guard clauses:\n"
            "if (!outerGuard) return false;\n"
            "const hasTrigger = condA || condB;\n"
            "return hasTrigger;\n",
        )

    if rid == "COMP002":
        fn = sym or "complexFunction"
        return (
            "ts",
            f"// Flatten nesting and extract cohesive helpers from {fn}():\n"
            "if (!isValid(input)) return err('invalid');\n"
            "const normalized = normalizeInput(input);\n"
            "return applyRule(normalized);\n",
        )

    if rid == "DUP001":
        return (
            "ts",
            "// Extract the duplicated block into a single shared helper:\n"
            "export function sharedHelper(params: SharedParams): Result {\n"
            "  // unified implementation\n"
            "}\n",
        )

    if rid == "DEAD001":
        target = sym or "unusedSymbol"
        return (
            "bash",
            f"# Verify zero callers across the code graph before deleting '{target}':\n"
            f"wingbox callers {target}\n",
        )

    if rid == "PERF001":
        return (
            "ts",
            "// Guard DOM writes & layout reads behind target change; reposition via transform:\n"
            "if (isDragging) { hideTip(); return; }\n"
            "if (target !== prevTarget) {\n"
            "  prevTarget = target;\n"
            "  updateTipDom(target);\n"
            "  ({ width: tipW, height: tipH } = tip.getBoundingClientRect());\n"
            "}\n"
            "tip.style.transform = `translate3d(${x}px, ${y}px, 0)`;\n",
        )

    if rid == "PERF002":
        return (
            "ts",
            "// Batch Canvas 2D primitives by style and memoize measureText widths:\n"
            "ctx.beginPath();\n"
            "for (const item of bucket) {\n"
            "  ctx.moveTo(item.x + item.r, item.y);\n"
            "  ctx.arc(item.x, item.y, item.r, 0, Math.PI * 2);\n"
            "}\n"
            "ctx.fill(); ctx.stroke();\n",
        )

    if rid.startswith("ARCH"):
        return (
            "ts",
            "// Depend on a shared interface/port instead of importing across forbidden layers:\n"
            "export interface DomainPort { execute(input: Input): Result; }\n",
        )

    return None


def _render_markdown_rule_groups(
    findings: Sequence[_NormFinding],
    catalog: Mapping[str, Any],
) -> list[str]:
    """Render findings grouped by rule ID into compact Markdown tables with fix examples."""
    grouped: dict[str, list[_NormFinding]] = {}
    for f in findings:
        grouped.setdefault(f.rule_id, []).append(f)

    out: list[str] = []
    for rule_id, items in grouped.items():
        title = _rule_title(rule_id, catalog)
        family = items[0].family if items else ""
        fam_suffix = f" [{family}]" if family else ""
        out.append(f"**`{rule_id}` - {_md_cell(title)}{fam_suffix} ({len(items)})**")
        out.append("")
        out.extend(
            [
                "| Severity | Location | Symbol | Message | Hint |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for f in items:
            if f.file:
                span_label = f"{f.file}:{f.line}-{f.end_line}" if f.end_line > f.line else f"{f.file}:{f.line}"
                anchor = f"#L{f.line}-L{f.end_line}" if f.end_line > f.line else f"#L{f.line}"
                loc_md = f"[`{span_label}`]({f.file}{anchor})"
            else:
                loc_md = "`<repository>`"
            sym_md = f"`{_md_cell(f.symbol)}`" if f.symbol else "-"
            hint_md = _md_cell(f.hint) if f.hint else "-"
            out.append(
                f"| `{f.severity}` | {loc_md} | {sym_md} | {_md_cell(f.message)} | {hint_md} |"
            )
        out.append("")
        example = _markdown_fix_example(rule_id, items)
        if example is not None:
            fence_lang, snippet = example
            out.extend(
                [
                    "<details>",
                    f"<summary>Fix example (<code>{rule_id}</code>)</summary>",
                    "",
                    f"```{fence_lang}",
                    snippet.rstrip("\n"),
                    "```",
                    "",
                    "</details>",
                    "",
                ]
            )
    return out


def format_gate_markdown(
    result: Any,
    *,
    strict: bool = False,
    fail_on: Optional[str] = None,
    block_rules: Optional[Sequence[str]] = None,
    rule_catalog: Optional[Mapping[str, Any]] = None,
) -> str:
    """Concise PR/MR summary table with Blocking vs Advisory findings grouped by rule."""
    norm = _normalize_result(result)
    lines: list[str] = [
        "<!-- wingbox-quality-gate -->",
        f"## Wingbox Quality Gate: {norm.status.upper()}",
        "",
    ]
    if norm.error:
        lines.append(f"**Error:** {_md_cell(norm.error)}")
        return "\n".join(lines)

    blocked_set = frozenset(
        part.strip().upper()
        for item in (block_rules or ())
        for part in str(item).split(",")
        if part.strip()
    )
    blocking: list[_NormFinding] = []
    advisory: list[_NormFinding] = []
    for f in norm.findings:
        if _is_blocking_finding(f, strict=strict, fail_on=fail_on, block_rules=blocked_set):
            blocking.append(f)
        else:
            advisory.append(f)

    diff_label = f"`{norm.diff_ref}`" if norm.diff_ref else "`working-tree`"
    checks_label = ", ".join(f"`{c}`" for c in norm.checks_run) if norm.checks_run else "none"
    lines.extend(
        [
            "| Metric | Value |",
            "| --- | --- |",
            f"| Status | `{norm.status.upper()}` |",
            f"| Diff Ref | {diff_label} |",
            f"| Checked Files | {len(norm.checked_files)} |",
            f"| Checks | {checks_label} |",
            f"| Blast Radius | {norm.metrics.blast_radius_direct} direct, {norm.metrics.blast_radius_transitive} transitive |",
            f"| Diff Symbol Coverage | {_pct(norm.metrics.diff_symbol_coverage)} |",
            f"| Impact Surface Coverage | {_pct(norm.metrics.impact_surface_coverage)} |",
            f"| Findings | {len(norm.findings)} ({len(blocking)} blocking, {len(advisory)} advisory) |",
            "",
        ]
    )
    if not norm.findings:
        lines.append("No quality gate findings.")
        return "\n".join(lines)

    catalog = rule_catalog if rule_catalog is not None else _load_rule_catalog()
    lines.extend(["### Findings", ""])

    if blocking:
        lines.extend([f"#### Must Fix (Blocking) ({len(blocking)})", ""])
        lines.extend(_render_markdown_rule_groups(blocking, catalog))

    if advisory:
        lines.extend([f"#### Security & Architecture Hardening Hints (Advisory) ({len(advisory)})", ""])
        lines.extend(_render_markdown_rule_groups(advisory, catalog))

    while lines and lines[-1] == "":
        lines.pop()
    return "\n".join(lines)


def format_gate_result(
    result: Any,
    fmt: str = "sexp",
    *,
    strict: bool = False,
    fail_on: Optional[str] = None,
    block_rules: Optional[Sequence[str]] = None,
    tool_version: str = "0.28.0",
    rule_catalog: Optional[Mapping[str, Any]] = None,
) -> str:
    """Dispatch to the requested Quality Gate output formatter."""
    normalized_fmt = fmt.strip().lower()
    if normalized_fmt == "json":
        return format_gate_json(result)
    if normalized_fmt == "sexp":
        return format_gate_sexp(result)
    if normalized_fmt == "human":
        return format_gate_human(result)
    if normalized_fmt == "github":
        return format_gate_github(result, strict=strict, rule_catalog=rule_catalog)
    if normalized_fmt == "gitlab":
        return format_gate_gitlab(result)
    if normalized_fmt == "azure":
        return format_gate_azure(result, strict=strict)
    if normalized_fmt == "sarif":
        return format_gate_sarif(result, tool_version=tool_version, rule_catalog=rule_catalog)
    if normalized_fmt == "markdown":
        return format_gate_markdown(
            result,
            strict=strict,
            fail_on=fail_on,
            block_rules=block_rules,
            rule_catalog=rule_catalog,
        )
    raise ValueError(
        f"unknown quality gate format {fmt!r} (expected one of: {', '.join(GATE_FORMATS)})"
    )


__all__ = [
    "CANONICAL_FAMILIES",
    "DEFAULT_RULE_DESCRIPTIONS",
    "GATE_FORMATS",
    "SARIF_SCHEMA_URI",
    "SARIF_VERSION",
    "format_gate_azure",
    "format_gate_github",
    "format_gate_gitlab",
    "format_gate_human",
    "format_gate_json",
    "format_gate_markdown",
    "format_gate_result",
    "format_gate_sarif",
    "format_gate_sexp",
]
