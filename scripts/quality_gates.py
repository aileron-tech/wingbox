"""Deterministic graph-native Quality Gates engine (`wingbox gate` / `wingbox coverage gate`).

Evaluates 7 deterministic, offline Quality Gate families on top of the Wingbox
code graph, AST/regex overlays, 3-surface inventory, git diff, and optional
dynamic coverage reports (LCOV, Cobertura XML, Jest/Vitest JSON, Go cover.out,
Python coverage.py JSON):

1. `arch`           (`ARCH001`-`ARCH006`): formal architecture rules + transitive
                    reachability from safety/isolated layers to forbidden I/O sinks.
2. `surfaces`       (`SURF001`-`SURF004`): 3-surface contract drift + removed/renamed
                    exported symbols with active cross-file callers.
3. `coverage`       (`COV001`-`COV003`): changed public symbol coverage, barrel-filtered
                    impact-surface caller coverage, and unexecuted affected tests.
4. `wiring`         (`INSP001`, `INSP002`, `INSP004`): barrel export drift, dead newly
                    added exports with 0 callers/re-exports, unreachable new routes/handlers.
5. `risk`           (`RISK001`-`RISK003`): hub blast-radius escalation, disconnected
                    scope-creep edits, new third-party imports in restricted layers.
6. `test-integrity` (`TEST001`-`TEST003`): deleted/skipped tests, policy/baseline or
                    strictness-config tampering, newly added tests covering 0 changed
                    production files.
7. `security`       (`SEC001`-`SEC002`): sibling route auth/guard parity and new
                    transitive edges from auth/secret/PII modules to unapproved sinks.

Plus the opt-in `types` family (`TYPE001`-`TYPE003`, see `type_gates.py`): the diagnostics of the
project's own native checker (tsgo/tsc, pyright/mypy, cargo check, go vet). It is not part of the default
set or of `all`: it starts a program, so it runs only when named in `--checks` or enabled by `types.enabled`.
"""
from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
import datetime
import difflib
import functools
import hashlib
import os
import re
import stat
import subprocess
import sys
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

if __package__:
    from . import code_graph_search as _cgs
    from . import coverage as _coverage
    from . import gate_cache as _gate_cache
    from . import git_risk_gates as _git_risk_gates
    from . import infra_gates as _infra_gates
    from . import manifest_deps as _manifest_deps
    from . import json_checks as _json_checks
    from . import quality_metrics as _quality_metrics
    from . import security_graph_gates as _security_graph_gates
    from . import type_gates as _type_gates
    from .architecture import arch_engine as _arch_engine
    from .architecture import capabilities as _capabilities
    from .architecture import config as _arch_config
    from .architecture import inspections as _inspections
    from .architecture import library as _arch_library
    from .architecture import overlay_imports as _overlay_imports
    from .architecture import surfaces as _surfaces
else:
    import code_graph_search as _cgs  # type: ignore[no-redef]
    import coverage as _coverage  # type: ignore[no-redef]
    import gate_cache as _gate_cache  # type: ignore[no-redef]
    import git_risk_gates as _git_risk_gates  # type: ignore[no-redef]
    import infra_gates as _infra_gates  # type: ignore[no-redef]
    import manifest_deps as _manifest_deps  # type: ignore[no-redef]
    import json_checks as _json_checks
    import quality_metrics as _quality_metrics  # type: ignore[no-redef]
    import security_graph_gates as _security_graph_gates  # type: ignore[no-redef]
    import type_gates as _type_gates  # type: ignore[no-redef]
    from architecture import arch_engine as _arch_engine  # type: ignore[no-redef]
    from architecture import capabilities as _capabilities  # type: ignore[no-redef]
    from architecture import config as _arch_config  # type: ignore[no-redef]
    from architecture import inspections as _inspections  # type: ignore[no-redef]
    from architecture import library as _arch_library  # type: ignore[no-redef]
    from architecture import overlay_imports as _overlay_imports  # type: ignore[no-redef]
    from architecture import surfaces as _surfaces  # type: ignore[no-redef]


# ---------------------------------------------------------------------------
# Public constants & rule catalog
# ---------------------------------------------------------------------------

ALL_GATE_FAMILIES: tuple[str, ...] = (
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

# Families that start a program of the machine run only when asked for (`--checks types`, or `types.enabled: true`
# in `.wingbox/config.yaml`); `all` and the default set never contain them.
OPT_IN_GATE_FAMILIES: tuple[str, ...] = (_type_gates.TYPES_FAMILY,)
VALID_GATE_FAMILIES: tuple[str, ...] = ALL_GATE_FAMILIES + OPT_IN_GATE_FAMILIES

_FAMILY_SET: frozenset[str] = frozenset(VALID_GATE_FAMILIES)

RULE_CATALOG: dict[str, dict[str, str]] = {
    "ARCH001": {
        "family": "arch",
        "severity": "error",
        "title": "Layer inversion",
        "description": "Dependency violates configured layer rank order.",
    },
    "ARCH002": {
        "family": "arch",
        "severity": "error",
        "title": "Forbidden dependency edge",
        "description": "Dependency matches an explicit arch.forbid rule.",
    },
    "ARCH003": {
        "family": "arch",
        "severity": "error",
        "title": "Unlisted cross-module edge",
        "description": "Cross-module edge is not permitted under closed default_policy.",
    },
    "ARCH004": {
        "family": "arch",
        "severity": "error",
        "title": "Deep import bypassing public_exports",
        "description": "Import targets an internal file instead of the module public entrypoint.",
    },
    "ARCH005": {
        "family": "arch",
        "severity": "error",
        "title": "Dependency cycle",
        "description": "Circular dependency violates an arch.acyclic rule.",
    },
    "ARCH006": {
        "family": "arch",
        "severity": "error",
        "title": "Forbidden capability or transitive sink reachability",
        "description": "Isolated or restricted layer directly uses or transitively reaches a forbidden I/O or network sink.",
    },
    "ARCH007": {
        "family": "arch",
        "severity": "error",
        "title": "Missing required dependency edge",
        "description": "File is missing a dependency required by arch.required.",
    },
    "SURF001": {
        "family": "surfaces",
        "severity": "warning",
        "title": "Orphan frontend API call",
        "description": "Frontend API call has no matching backend route or OpenAPI endpoint.",
    },
    "SURF002": {
        "family": "surfaces",
        "severity": "warning",
        "title": "Cross-surface contract impact",
        "description": "Edited backend route or data schema affects downstream cross-surface consumers.",
    },
    "SURF003": {
        "family": "surfaces",
        "severity": "warning",
        "title": "Data-access boundary leak",
        "description": "Data-access capability leaks into a forbidden layer or another service's storage.",
    },
    "SURF004": {
        "family": "surfaces",
        "severity": "error",
        "title": "Breaking public API removal",
        "description": "Removed or renamed exported symbol still has active cross-file callers.",
    },
    "SURF005": {
        "family": "surfaces",
        "severity": "warning",
        "title": "Cross-service .strict() Zod wire drift",
        "description": "Producer adds a field to a DTO or event payload parsed by a consumer with a .strict() Zod schema.",
    },
    "COV001": {
        "family": "coverage",
        "severity": "warning",
        "title": "Uncovered changed public symbol",
        "description": "Newly added or modified public symbol has zero covering tests or dynamic hits.",
    },
    "COV002": {
        "family": "coverage",
        "severity": "warning",
        "title": "Uncovered impact-surface consumer",
        "description": "Direct caller or 3-surface consumer on PR blast radius has zero covering tests.",
    },
    "COV003": {
        "family": "coverage",
        "severity": "warning",
        "title": "Affected test not executed",
        "description": "High-signal direct or stem-matched affected test is missing from the dynamic coverage report.",
    },
    "INSP001": {
        "family": "wiring",
        "severity": "warning",
        "title": "Barrel export drift",
        "description": "Sibling module is missing from its directory's re-export barrel.",
    },
    "INSP002": {
        "family": "wiring",
        "severity": "warning",
        "title": "Unreferenced newly exported symbol",
        "description": "Newly added exported symbol has zero callers and zero re-exports.",
    },
    "INSP004": {
        "family": "wiring",
        "severity": "warning",
        "title": "Unreachable route or handler",
        "description": "Newly added route, handler, or controller has zero incoming production graph edges.",
    },
    "RISK001": {
        "family": "risk",
        "severity": "warning",
        "title": "High-blast-radius hub change",
        "description": "Changed file exceeds the configured transitive dependent blast-radius threshold.",
    },
    "RISK002": {
        "family": "risk",
        "severity": "warning",
        "title": "Disconnected scope-creep change",
        "description": "Changed production file has no graph path to the primary changed cluster.",
    },
    "RISK003": {
        "family": "risk",
        "severity": "error",
        "title": "New third-party import in restricted layer",
        "description": "Restricted domain, core, or safety layer introduced a new external package dependency.",
    },
    "RISK004": {
        "family": "risk",
        "severity": "warning",
        "title": "Missing historically co-changed companion file",
        "description": "Changed file frequently co-changes in git history with a companion file omitted from this diff.",
    },
    "RISK005": {
        "family": "risk",
        "severity": "warning",
        "title": "High-churn hotspot with elevated blast radius",
        "description": "Changed file has elevated recent commit churn and substantial downstream blast radius.",
    },
    "RISK006": {
        "family": "risk",
        "severity": "warning",
        "title": "Undeclared external dependency import",
        "description": "Changed production or test file imports a third-party package not declared in the repository manifest (pyproject.toml, requirements*.txt, package.json, Cargo.toml, or go.mod).",
    },
    "TEST001": {
        "family": "test-integrity",
        "severity": "error",
        "title": "Deleted or skipped test",
        "description": "Test file or test case was deleted or marked skipped/ignored in the diff.",
    },
    "TEST002": {
        "family": "test-integrity",
        "severity": "error",
        "title": "Quality gate or strictness config tampering",
        "description": "Wingbox policy/baseline was weakened or compiler/linter/test strictness was relaxed.",
    },
    "TEST003": {
        "family": "test-integrity",
        "severity": "warning",
        "title": "New test covers zero changed production files",
        "description": "Newly added test file does not statically or dynamically cover any changed production file.",
    },
    "SEC001": {
        "family": "security",
        "severity": "error",
        "title": "Route missing sibling auth guard",
        "description": "New or modified backend route lacks auth/guard middleware present on sibling routes in the same controller or directory.",
    },
    "SEC002": {
        "family": "security",
        "severity": "error",
        "title": "Sensitive module reaches unapproved external sink",
        "description": "New transitive dependency path connects an auth/secret/PII module to an unapproved HTTP or logging sink.",
    },
    "SEC003": {
        "family": "security",
        "severity": "error",
        "title": "Default-deny auth surface gap",
        "description": (
            "Unguarded controller violates service auth baseline (0% guarded), exposes a privileged/sensitive "
            "path or unverified webhook without HMAC verification, or excludes a route from auth middleware."
        ),
    },
    "SEC004": {
        "family": "security",
        "severity": "warning",
        "title": "Missing tenant scope on backend-to-data path",
        "description": "Non-public backend route reaches a data-access DB/Drive sink within 3 hops without passing or enforcing tenant scope.",
    },
    "SEC005": {
        "family": "security",
        "severity": "warning",
        "title": "Unsanitized error or upstream payload disclosure",
        "description": "Catch/except or upstream HTTP handler returns raw error message, stack, or response body in an HTTP response DTO.",
    },
    "SEC006": {
        "family": "security",
        "severity": "error",
        "title": "Secret or PII logged to unredacted sink",
        "description": "Logging or telemetry sink directly references secret or PII expressions without a redactor helper.",
    },
    "SEC007": {
        "family": "security",
        "severity": "error",
        "title": "Agent tool missing boundary guard or effects entry",
        "description": "Registered agent tool omits a required sandbox/boundary wrapper or lacks an entry in the effects table.",
    },
    "COMP001": {
        "family": "quality",
        "severity": "warning",
        "title": "Complex mixed boolean precedence expression",
        "description": "Expression mixes && and || (or Python and/or) with 4+ operators without explicit grouping.",
    },
    "COMP002": {
        "family": "quality",
        "severity": "warning",
        "title": "High cyclomatic complexity or deep nesting",
        "description": "Function exceeds cyclomatic complexity or nesting depth thresholds.",
    },
    "DUP001": {
        "family": "quality",
        "severity": "warning",
        "title": "Structural duplicate code block",
        "description": "Token-normalized code block is duplicated across files or functions.",
    },
    "DEAD001": {
        "family": "quality",
        "severity": "warning",
        "title": "Unreferenced dead export",
        "description": "Exported symbol has zero callers across the repository and zero internal references.",
    },
    "PERF001": {
        "family": "quality",
        "severity": "warning",
        "title": "Forced synchronous layout or DOM thrashing in hot handler/loop",
        "description": "High-frequency pointer/scroll handler or loop pairs unguarded DOM writes with synchronous layout reads (getBoundingClientRect/offset*/client*/scroll*/getComputedStyle).",
    },
    "PERF002": {
        "family": "quality",
        "severity": "warning",
        "title": "Unbatched or uncached Canvas 2D rendering inside loop",
        "description": "Collection loop performs per-item Canvas 2D beginPath()+stroke()/fill(), uncached measureText(), or per-node gradient allocations.",
    },
    "JSON001": {
        "family": "quality", "severity": "warning", "title": "Invalid JSON field access",
        "description": "A literal field path does not match the loaded JSON structure.",
    },
    "PERF003": {
        "family": "quality", "severity": "warning", "title": "Possible N+1 query",
        "description": "A loop contains a query that may run once per item.",
    },
    **_infra_gates.INFRA_RULE_CATALOG,
    **_type_gates.TYPE_RULE_CATALOG,
}


# ---------------------------------------------------------------------------
# Public immutable data structures (aligned with contract #102)
# ---------------------------------------------------------------------------

def make_fingerprint(rule_id: str, family: str, file: str, symbol: str, key: str = "") -> str:
    """Compute a deterministic 32-char lowercase hex SHA-256 fingerprint."""
    raw = f"{rule_id}|{family}|{file}|{symbol}|{key}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


@dataclass(frozen=True)
class QualityGateFinding:
    """One deterministic Quality Gate diagnostic."""

    rule_id: str
    family: str
    severity: str  # "error" | "warning" | "info"
    file: str
    line: int
    end_line: int
    symbol: str
    message: str
    hint: str
    fingerprint: str
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "family": self.family,
            "severity": self.severity,
            "file": self.file,
            "line": self.line,
            "end_line": self.end_line,
            "symbol": self.symbol,
            "message": self.message,
            "hint": self.hint,
            "fingerprint": self.fingerprint,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class QualityGateMetrics:
    """Aggregate coverage, blast-radius, and timing metrics for a gate run."""

    diff_symbol_coverage: Optional[float]
    impact_surface_coverage: Optional[float]
    blast_radius_direct: int
    blast_radius_transitive: int
    findings_by_family: Mapping[str, int]
    elapsed_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "diff_symbol_coverage": self.diff_symbol_coverage,
            "impact_surface_coverage": self.impact_surface_coverage,
            "blast_radius_direct": self.blast_radius_direct,
            "blast_radius_transitive": self.blast_radius_transitive,
            "findings_by_family": dict(self.findings_by_family),
            "elapsed_ms": self.elapsed_ms,
        }


@dataclass(frozen=True)
class QualityGateResult:
    """Complete result of `run_quality_gates(...)`."""

    status: str  # "pass" | "warn" | "fail"
    root: str
    diff_ref: Optional[str]
    checked_files: tuple[str, ...]
    checks_run: tuple[str, ...]
    metrics: QualityGateMetrics
    findings: tuple[QualityGateFinding, ...]
    exit_code: int = 0
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "status": self.status,
            "root": self.root,
            "diff_ref": self.diff_ref,
            "checked_files": list(self.checked_files),
            "checks_run": list(self.checks_run),
            "metrics": self.metrics.to_dict(),
            "findings": [f.to_dict() for f in self.findings],
        }
        if self.error:
            out["error"] = self.error
        return out


# ---------------------------------------------------------------------------
# Internal context models
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _GitDiffContext:
    diff_ref: str
    changed_files: tuple[str, ...]
    added_files: frozenset[str]
    deleted_files: frozenset[str]
    added_lines: Mapping[str, Mapping[int, str]]
    removed_lines: Mapping[str, tuple[tuple[int, str], ...]]


@dataclass(frozen=True)
class _SymbolDef:
    name: str
    kind: str  # fn | cls | method | const | ifc | typ | enm
    line: int
    end_line: int
    is_public: bool


@dataclass(frozen=True)
class _ImpactNode:
    file: str
    distance: int
    via: str
    source: str
    kind: str  # direct-caller | transitive-caller | frontend-api | data-access


# ---------------------------------------------------------------------------
# Pure path, language, and symbol helpers
# ---------------------------------------------------------------------------

_JS_EXTS: tuple[str, ...] = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")
_PY_EXTS: tuple[str, ...] = (".py", ".pyi")
_CPP_EXTS: tuple[str, ...] = (".c", ".h", ".cc", ".cpp", ".cxx", ".hh", ".hpp", ".hxx")

_BARREL_BASENAMES: frozenset[str] = frozenset({
    "index.ts", "index.tsx", "index.mts", "index.cts",
    "index.js", "index.jsx", "index.mjs", "index.cjs",
    "__init__.py", "mod.rs", "lib.rs",
})

_ENTRYPOINT_BASENAMES: frozenset[str] = frozenset({
    "main.ts", "main.tsx", "main.js", "main.py", "main.go", "main.rs", "main.c", "main.cpp",
    "app.ts", "app.tsx", "app.js", "app.py",
    "server.ts", "server.js", "server.py",
    "cli.ts", "cli.js", "cli.py",
    "index.ts", "index.tsx", "index.js", "index.jsx", "index.mjs", "index.cjs",
    "__init__.py", "__main__.py", "wsgi.py", "asgi.py", "manage.py", "urls.py",
    "mod.rs", "lib.rs", "route.ts", "route.tsx", "route.js", "route.jsx",
    "page.ts", "page.tsx", "layout.ts", "layout.tsx", "+server.ts", "+server.js",
})

_ISOLATED_LAYERS: frozenset[str] = frozenset({
    "safety", "safety_isolated", "safety-isolated", "isolated", "pure",
})
_ISOLATED_TAGS: frozenset[str] = frozenset({
    "safety", "safety_isolated", "safety-isolated", "isolated", "pure", "no-io",
    "asil-a", "asil-b", "asil-c", "asil-d",
})
_RESTRICTED_LAYERS: frozenset[str] = frozenset({
    "domain", "core", "entities", "safety", "safety_isolated", "safety-isolated", "pure", "isolated",
})
_RESTRICTED_TAGS: frozenset[str] = frozenset({
    "domain", "core", "restricted", "safety", "safety_isolated", "safety-isolated", "pure", "no-third-party",
})

_FORBIDDEN_SINK_CAPS: frozenset[str] = frozenset({
    "http-client", "filesystem", "process", "sql", "db-client",
})
_FORBIDDEN_SINK_PKGS: tuple[str, ...] = (
    "fs", "node:fs", "fs/promises", "node:fs/promises", "fs-extra",
    "child_process", "node:child_process", "execa",
    "http", "https", "node:http", "node:https", "net", "node:net",
    "axios", "node-fetch", "got", "undici", "ky", "superagent",
    "requests", "httpx", "aiohttp", "urllib", "urllib3", "subprocess", "shutil", "socket",
    "psycopg", "psycopg2", "asyncpg", "sqlalchemy", "sqlite3", "pymysql", "pymongo", "redis",
    "net/http", "os/exec", "database/sql",
    "reqwest", "hyper", "ureq", "sqlx", "diesel", "tokio_postgres",
)

_SENSITIVE_TAGS: frozenset[str] = frozenset({
    "auth", "secret", "secrets", "pii", "sensitive", "credentials", "crypto", "security",
})
_SENSITIVE_PATH_TOKENS: frozenset[str] = frozenset({
    "auth", "secret", "secrets", "pii", "credential", "credentials", "token", "tokens",
    "vault", "password", "passwords", "kms", "oauth", "session", "sessions",
})
_APPROVED_SINK_TAGS: frozenset[str] = frozenset({
    "approved_sink", "approved-sink", "approved_telemetry", "audit", "telemetry-approved",
})
_PUBLIC_ROUTE_TAGS: frozenset[str] = frozenset({
    "public-route", "public_route", "public-api", "public_api",
})
_EXTERNAL_LOG_HTTP_PKGS: tuple[str, ...] = (
    "axios", "node-fetch", "got", "undici", "ky", "superagent",
    "requests", "httpx", "aiohttp", "urllib3", "reqwest", "ureq", "net/http",
    "sentry", "@sentry", "datadog", "dd-trace", "segment", "analytics-node",
    "mixpanel", "amplitude", "posthog", "loggly", "winston-http", "pino-http",
    "webhook", "rollbar", "bugsnag", "newrelic",
)
_EXTERNAL_LOG_CALL_RE = re.compile(
    r"""\b(?:sentry|Sentry|datadog|mixpanel|amplitude|posthog|segment|rollbar|bugsnag)\s*\."""
    r"""|\b(?:captureException|captureMessage|sendWebhook|postWebhook)\s*\(""",
)


def _norm_rel(path: str) -> str:
    cleaned = path.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.rstrip("/") if cleaned != "/" else cleaned


def _file_ext(path: str) -> str:
    base = path.rsplit("/", 1)[-1].lower()
    idx = base.rfind(".")
    return base[idx:] if idx >= 0 else ""


@functools.lru_cache(maxsize=16384)
def _is_barrel_file(path: str) -> bool:
    return path.rsplit("/", 1)[-1].lower() in _BARREL_BASENAMES


@functools.lru_cache(maxsize=16384)
def _is_support_or_mock_file(path: str) -> bool:
    """True for non-production support files (mocks, fixtures, stories, snapshots, .d.ts)
    that are neither runnable tests nor production runtime modules."""
    norm = _norm_rel(path)
    if not norm:
        return True
    parts = norm.split("/")
    for seg in parts[:-1]:
        if seg.lower() in _inspections._NON_TEST_SUPPORT_DIRS:
            return True
    base_low = parts[-1].lower()
    if base_low.endswith(_inspections._TS_DECLARATION_SUFFIXES):
        return True
    if any(marker in base_low for marker in _inspections._TS_IGNORED_MARKERS):
        return True
    return False


@functools.lru_cache(maxsize=16384)
def _is_test_path_cached(path: str) -> bool:
    return _inspections.is_affected_test_file(path)


def _is_test_file(path: str, graph: Optional[_cgs.CodeGraph] = None, file_to_nid: Optional[Mapping[str, str]] = None) -> bool:
    if _is_test_path_cached(path):
        return True
    if graph is not None and file_to_nid is not None:
        nid = file_to_nid.get(path)
        if nid is not None:
            node = graph.nodes.get(nid)
            if node is not None and "test" in (node.purpose or "").lower():
                return True
    return False


def _is_non_prod_file(path: str, graph: Optional[_cgs.CodeGraph] = None, file_to_nid: Optional[Mapping[str, str]] = None) -> bool:
    """True for runnable tests OR non-production support/mock/fixture/declaration files."""
    return _is_support_or_mock_file(path) or _is_test_file(path, graph, file_to_nid)


def _read_disk_text(abs_root: str, rel_path: str, cache: dict[str, Optional[str]]) -> Optional[str]:
    if rel_path in cache:
        return cache[rel_path]
    full = os.path.join(abs_root, rel_path)
    if not os.path.isfile(full):
        cache[rel_path] = None
        return None
    try:
        if os.path.getsize(full) > 2 * 1024 * 1024:
            cache[rel_path] = None
            return None
        text = Path(full).read_text(encoding="utf-8", errors="replace")
        cache[rel_path] = text
        return text
    except OSError:
        cache[rel_path] = None
        return None


# ---------------------------------------------------------------------------
# Git diff loader & base-content helper
# ---------------------------------------------------------------------------

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _verify_git_ref(abs_root: str, diff_ref: str) -> Optional[str]:
    try:
        proc = subprocess.run(
            ["git", "-C", abs_root, "rev-parse", "--verify", "--quiet", f"{diff_ref}^{{commit}}"],
            capture_output=True, text=True, check=False, timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"git rev-parse failed: {exc}"
    if proc.returncode != 0:
        # Also allow tree-ish or empty-repo HEAD check
        proc2 = subprocess.run(
            ["git", "-C", abs_root, "rev-parse", "--verify", "--quiet", diff_ref],
            capture_output=True, text=True, check=False, timeout=10,
        )
        if proc2.returncode != 0:
            return f"invalid git diff ref {diff_ref!r}"
    return None


def _collect_git_diff(abs_root: str, diff_ref: str) -> tuple[Optional[_GitDiffContext], str]:
    ref_err = _verify_git_ref(abs_root, diff_ref)
    if ref_err is not None:
        return None, ref_err

    try:
        status_proc = subprocess.run(
            ["git", "-C", abs_root, "diff", "--name-status", "--no-renames", diff_ref],
            capture_output=True, text=True, check=False, timeout=15,
        )
        diff_proc = subprocess.run(
            ["git", "-C", abs_root, "diff", "-U0", "--no-color", "--no-renames", diff_ref],
            capture_output=True, text=True, check=False, timeout=20,
        )
        untracked_proc = subprocess.run(
            ["git", "-C", abs_root, "ls-files", "--others", "--exclude-standard"],
            capture_output=True, text=True, check=False, timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"git diff failed: {exc}"

    if diff_proc.returncode != 0:
        err = (diff_proc.stderr or diff_proc.stdout).strip() or f"git diff exited {diff_proc.returncode}"
        return None, f"git diff failed: {err}"

    changed: set[str] = set()
    added_files: set[str] = set()
    deleted_files: set[str] = set()

    if status_proc.returncode == 0:
        for raw in status_proc.stdout.splitlines():
            parts = raw.split("\t")
            if len(parts) < 2:
                continue
            code = parts[0].strip()
            rel = _norm_rel(parts[1])
            if not rel:
                continue
            if code.startswith("D"):
                deleted_files.add(rel)
            else:
                changed.add(rel)
                if code.startswith("A"):
                    added_files.add(rel)

    if untracked_proc.returncode == 0:
        for raw in untracked_proc.stdout.splitlines():
            rel = _norm_rel(raw)
            if rel and not rel.startswith(".wingbox/index"):
                changed.add(rel)
                added_files.add(rel)

    added_lines: dict[str, dict[int, str]] = defaultdict(dict)
    removed_lines: dict[str, list[tuple[int, str]]] = defaultdict(list)

    cur_file = ""
    cur_old_line = 0
    cur_new_line = 0
    for line in diff_proc.stdout.splitlines():
        if line.startswith("diff --git "):
            cur_file = ""
            continue
        if line.startswith("--- a/"):
            old_f = _norm_rel(line[6:])
            if not cur_file:
                cur_file = old_f
            continue
        if line.startswith("+++ b/"):
            cur_file = _norm_rel(line[6:])
            changed.add(cur_file)
            continue
        if line.startswith("+++ /dev/null"):
            # Keep cur_file from --- a/<file> so deleted lines are recorded against it
            continue
        if line.startswith("@@ "):
            m = _HUNK_RE.match(line)
            if m is not None:
                cur_old_line = int(m.group(1))
                cur_new_line = int(m.group(3))
            continue
        if not cur_file:
            continue
        if line.startswith("+") and not line.startswith("+++"):
            added_lines[cur_file][cur_new_line] = line[1:]
            cur_new_line += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed_lines[cur_file].append((max(1, cur_old_line), line[1:]))
            cur_old_line += 1

    # Populate added_lines for untracked files from disk
    for rel in sorted(added_files):
        if rel not in added_lines:
            full = os.path.join(abs_root, rel)
            if os.path.isfile(full):
                try:
                    if os.path.getsize(full) <= 2 * 1024 * 1024:
                        text = Path(full).read_text(encoding="utf-8", errors="replace")
                        added_lines[rel] = {i + 1: ln for i, ln in enumerate(text.splitlines())}
                except OSError:
                    pass

    return _GitDiffContext(
        diff_ref=diff_ref,
        changed_files=tuple(sorted(changed)),
        added_files=frozenset(added_files),
        deleted_files=frozenset(deleted_files),
        added_lines={k: dict(v) for k, v in added_lines.items()},
        removed_lines={k: tuple(v) for k, v in removed_lines.items()},
    ), ""


def _git_show_file(
    abs_root: str,
    diff_ref: str,
    rel_path: str,
    cache: dict[str, Optional[str]],
) -> Optional[str]:
    if rel_path in cache:
        return cache[rel_path]
    try:
        proc = subprocess.run(
            ["git", "-C", abs_root, "show", f"{diff_ref}:{rel_path}"],
            capture_output=True, text=True, check=False, timeout=10,
        )
        val = proc.stdout if proc.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        val = None
    cache[rel_path] = val
    return val


# ---------------------------------------------------------------------------
# Multi-report dynamic coverage merging
# ---------------------------------------------------------------------------

def _load_and_merge_reports(
    from_reports: Optional[Sequence[str]],
    abs_root: str,
    all_files: frozenset[str],
) -> tuple[Optional[_coverage.DynamicReport], str]:
    if not from_reports:
        return None, ""
    paths = [from_reports] if isinstance(from_reports, str) else list(from_reports)
    merged_lines: dict[str, dict[int, int]] = defaultdict(dict)
    merged_ctxs: dict[str, dict[int, set[str]]] = defaultdict(lambda: defaultdict(set))
    formats: list[str] = []
    for rp in paths:
        if not rp:
            continue
        rep, err = _coverage.parse_coverage_report(rp, abs_root, all_files)
        if err or rep is None:
            return None, err or f"cannot parse coverage report {rp}"
        formats.append(rep.format)
        for fpath, fcov in rep.files.items():
            for ln, hits in fcov.lines.items():
                merged_lines[fpath][ln] = merged_lines[fpath].get(ln, 0) + hits
            for ln, ctxs in fcov.contexts.items():
                merged_ctxs[fpath][ln].update(ctxs)
    if not formats:
        return None, ""
    merged_files = {
        fpath: _coverage.DynamicFileCoverage(
            file=fpath,
            lines=dict(sorted(lmap.items())),
            contexts={ln: tuple(sorted(s)) for ln, s in merged_ctxs.get(fpath, {}).items()},
        )
        for fpath, lmap in sorted(merged_lines.items())
    }
    return _coverage.DynamicReport(
        format="+".join(dict.fromkeys(formats)),
        path=",".join(paths),
        files=merged_files,
    ), ""


# ---------------------------------------------------------------------------
# Polyglot exported/public symbol extractor (for SURF004, COV001, INSP002)
# ---------------------------------------------------------------------------

_TS_EXPORT_DECL_RE = re.compile(
    r"""^[ \t]*export\s+(?:default\s+)?(?:declare\s+)?(?:abstract\s+)?(?:async\s+)?"""
    r"""(?P<kind>function\*?|class|const|let|var|enum|interface|type)\s+(?P<name>[A-Za-z_$][A-Za-z0-9_$]*)""",
    re.MULTILINE,
)
_TS_EXPORT_LIST_RE = re.compile(
    r"""^[ \t]*export\s+(?!type\s*\{)\{(?P<body>[^}]*)\}(?!\s*from\b)""",
    re.MULTILINE | re.DOTALL,
)
_PY_TOP_DEF_RE = re.compile(
    r"""^(?P<kind>async\s+def|def|class)\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)\b""",
    re.MULTILINE,
)
_PY_ALL_RE = re.compile(r"""^__all__\s*(?::[^=]+)?=\s*[\[\(](?P<body>[^\]\)]*)[\]\)]""", re.MULTILINE | re.DOTALL)
_GO_TOP_DECL_RE = re.compile(
    r"""^(?:func\s+(?:\([^)]*\)\s+)?(?P<fn>[A-Z][A-Za-z0-9_]*)\s*\(|type\s+(?P<tp>[A-Z][A-Za-z0-9_]*)\b)""",
    re.MULTILINE,
)
_RS_PUB_DECL_RE = re.compile(
    r"""^[ \t]*pub(?:\s*\([^)]*\))?\s+(?:async\s+)?(?:unsafe\s+)?(?:const\s+)?"""
    r"""(?P<kind>fn|struct|enum|trait|type|const|static)\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)""",
    re.MULTILINE,
)
_CPP_FN_RE = re.compile(
    r"""^(?!\s*(?:static|if|for|while|switch|return|else|#|//|/\*|\*))(?:[A-Za-z_][\w:*&<>\s]+?)\s+"""
    r"""(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*\([^;{}]*\)\s*(?:const\s*)?(?:noexcept\s*)?\{""",
    re.MULTILINE,
)


def _find_block_end_line(lines: Sequence[str], start_line: int, lang: str) -> int:
    """Estimate 1-based end line of a definition starting at `start_line`."""
    n = len(lines)
    if start_line <= 0 or start_line > n:
        return max(1, start_line)
    if lang == "py":
        base_indent = len(lines[start_line - 1]) - len(lines[start_line - 1].lstrip(" \t"))
        end = start_line
        for idx in range(start_line, n):
            raw = lines[idx]
            stripped = raw.strip()
            if not stripped or stripped.startswith("#"):
                continue
            indent = len(raw) - len(raw.lstrip(" \t"))
            if indent <= base_indent:
                break
            end = idx + 1
        return end
    # Brace-delimited languages (TS/JS/Go/Rust/C/C++)
    depth = 0
    seen_brace = False
    for idx in range(start_line - 1, min(n, start_line + 400)):
        ln = lines[idx]
        for ch in ln:
            if ch == "{":
                depth += 1
                seen_brace = True
            elif ch == "}":
                depth -= 1
                if seen_brace and depth <= 0:
                    return idx + 1
        if not seen_brace and idx > start_line - 1 and ";" in ln:
            return idx + 1
    return start_line


_TS_CLASS_METHOD_RE = re.compile(
    r"""^[ \t]+(?P<mods>(?:(?:public|private|protected|static|readonly|override|abstract|async|get|set)\s+)*)"""
    r"""(?P<name>[A-Za-z_$][A-Za-z0-9_$]*)\s*(?:<[^>\n]*>)?\s*\([^;\n]*\)\s*(?::[^{;\n]+)?\{""",
    re.MULTILINE,
)
_TS_NON_METHOD_KEYWORDS: frozenset[str] = frozenset({
    "constructor", "if", "for", "while", "switch", "catch", "else", "do",
    "try", "finally", "return", "function", "class", "interface", "type", "new",
})
_PY_CLASS_METHOD_RE = re.compile(
    r"""^[ \t]+(?:async\s+)?def\s+(?P<name>[A-Za-z][A-Za-z0-9_]*)\s*\(""",
    re.MULTILINE,
)


_TS_EXPORT_DEFAULT_ID_RE = re.compile(
    r"""^[ \t]*export\s+default\s+(?P<name>[A-Za-z_$][A-Za-z0-9_$]*)\s*(?:;|$)""",
    re.MULTILINE,
)
_TS_LOCAL_DECL_RE = re.compile(
    r"""^[ \t]*(?:(?:async\s+)?function\*?|class|const|let|var|enum|interface|type)\s+(?P<name>[A-Za-z_$][A-Za-z0-9_$]*)\b""",
    re.MULTILINE,
)


def _extract_exported_symbols(
    rel_path: str,
    text: str,
    *,
    include_methods: bool = False,
) -> dict[str, _SymbolDef]:
    """Extract exported/public symbol definitions from source text across languages."""
    ext = _file_ext(rel_path)
    lines = text.splitlines()
    out: dict[str, _SymbolDef] = {}

    if ext in _JS_EXTS:
        cleaned = _overlay_imports.strip_c_comments_preserve_lines(text)
        cleaned_lines = cleaned.splitlines()
        local_decls: dict[str, tuple[str, int, int]] = {}
        for lm in _TS_LOCAL_DECL_RE.finditer(cleaned):
            lname = lm.group("name")
            if lname in local_decls:
                continue
            lln = cleaned.count("\n", 0, lm.start()) + 1
            raw_head = lm.group(0).strip().split()[0]
            if raw_head == "async":
                raw_head = "function"
            raw_head = raw_head.rstrip("*")
            kmap = {
                "function": "fn", "class": "cls", "const": "const",
                "let": "const", "var": "const", "enum": "enm",
                "interface": "ifc", "type": "typ",
            }
            lend = _find_block_end_line(lines, lln, "js")
            local_decls[lname] = (kmap.get(raw_head, "fn"), lln, lend)
        for m in _TS_EXPORT_DECL_RE.finditer(cleaned):
            raw_kind = m.group("kind").rstrip("*")
            name = m.group("name")
            ln = cleaned.count("\n", 0, m.start()) + 1
            kind_map = {
                "function": "fn", "class": "cls", "const": "const",
                "let": "const", "var": "const", "enum": "enm",
                "interface": "ifc", "type": "typ",
            }
            kind = kind_map.get(raw_kind, "fn")
            end_ln = _find_block_end_line(lines, ln, "js")
            out[name] = _SymbolDef(name=name, kind=kind, line=ln, end_line=end_ln, is_public=True)
            if include_methods and kind == "cls" and end_ln > ln:
                body = "\n".join(cleaned_lines[ln:end_ln])
                for mm in _TS_CLASS_METHOD_RE.finditer(body):
                    mods = mm.group("mods") or ""
                    if re.search(r"\b(?:private|protected)\b", mods):
                        continue
                    mname = mm.group("name")
                    if mname in _TS_NON_METHOD_KEYWORDS or mname.startswith("_"):
                        continue
                    mln = ln + 1 + body.count("\n", 0, mm.start())
                    mend = min(end_ln, _find_block_end_line(lines, mln, "js"))
                    qname = f"{name}.{mname}"
                    out.setdefault(qname, _SymbolDef(name=qname, kind="method", line=mln, end_line=mend, is_public=True))
        for m in _TS_EXPORT_DEFAULT_ID_RE.finditer(cleaned):
            name = m.group("name")
            if name in ("function", "class", "async", "abstract", "interface", "type"):
                continue
            if name not in out:
                if name in local_decls:
                    lk, lln, lend = local_decls[name]
                    out[name] = _SymbolDef(name=name, kind=lk, line=lln, end_line=lend, is_public=True)
                else:
                    ln = cleaned.count("\n", 0, m.start()) + 1
                    out[name] = _SymbolDef(name=name, kind="fn", line=ln, end_line=ln, is_public=True)
        for m in _TS_EXPORT_LIST_RE.finditer(cleaned):
            ln = cleaned.count("\n", 0, m.start()) + 1
            for part in m.group("body").split(","):
                tok = part.strip()
                if not tok or tok.startswith("type "):
                    continue
                local_name = tok.split(" as ", 1)[0].strip()
                exported = tok.split(" as ", 1)[1].strip() if " as " in tok else tok.split()[0].strip()
                if re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", exported) and exported not in out:
                    if local_name in local_decls:
                        lk, lln, lend = local_decls[local_name]
                        out[exported] = _SymbolDef(name=exported, kind=lk, line=lln, end_line=lend, is_public=True)
                    else:
                        out[exported] = _SymbolDef(name=exported, kind="fn", line=ln, end_line=ln, is_public=True)
        return out

    if ext in _PY_EXTS:
        explicit_all: Optional[set[str]] = None
        m_all = _PY_ALL_RE.search(text)
        if m_all is not None:
            explicit_all = set(re.findall(r"""['"]([A-Za-z_][A-Za-z0-9_]*)['"]""", m_all.group("body")))
        for m in _PY_TOP_DEF_RE.finditer(text):
            name = m.group("name")
            if explicit_all is not None:
                is_pub = name in explicit_all
            else:
                is_pub = not name.startswith("_")
            if not is_pub:
                continue
            ln = text.count("\n", 0, m.start()) + 1
            kind = "cls" if m.group("kind") == "class" else "fn"
            end_ln = _find_block_end_line(lines, ln, "py")
            out[name] = _SymbolDef(name=name, kind=kind, line=ln, end_line=end_ln, is_public=True)
            if include_methods and kind == "cls" and end_ln > ln:
                body = "\n".join(lines[ln:end_ln])
                for mm in _PY_CLASS_METHOD_RE.finditer(body):
                    mname = mm.group("name")
                    if mname.startswith("_"):
                        continue
                    mln = ln + 1 + body.count("\n", 0, mm.start())
                    mend = min(end_ln, _find_block_end_line(lines, mln, "py"))
                    qname = f"{name}.{mname}"
                    out.setdefault(qname, _SymbolDef(name=qname, kind="method", line=mln, end_line=mend, is_public=True))
        return out

    if ext == ".go":
        cleaned = _overlay_imports.strip_c_comments_preserve_lines(text)
        for m in _GO_TOP_DECL_RE.finditer(cleaned):
            name = m.group("fn") or m.group("tp") or ""
            if not name:
                continue
            ln = cleaned.count("\n", 0, m.start()) + 1
            kind = "fn" if m.group("fn") else "typ"
            end_ln = _find_block_end_line(lines, ln, "go")
            out[name] = _SymbolDef(name=name, kind=kind, line=ln, end_line=end_ln, is_public=True)
        return out

    if ext == ".rs":
        cleaned = _overlay_imports.strip_c_comments_preserve_lines(
            text, single_quote_char_literal=True, backtick_escapes=False, rust_raw_strings=True
        )
        for m in _RS_PUB_DECL_RE.finditer(cleaned):
            raw_kind = m.group("kind")
            name = m.group("name")
            ln = cleaned.count("\n", 0, m.start()) + 1
            kind_map = {
                "fn": "fn", "struct": "cls", "enum": "enm",
                "trait": "ifc", "type": "typ", "const": "const", "static": "const",
            }
            end_ln = _find_block_end_line(lines, ln, "rs")
            out[name] = _SymbolDef(name=name, kind=kind_map.get(raw_kind, "fn"), line=ln, end_line=end_ln, is_public=True)
        return out

    if ext in _CPP_EXTS:
        cleaned = _overlay_imports.strip_c_comments_preserve_lines(text, single_quote_char_literal=True)
        for m in _CPP_FN_RE.finditer(cleaned):
            name = m.group("name")
            if name in ("if", "for", "while", "switch", "catch"):
                continue
            ln = cleaned.count("\n", 0, m.start()) + 1
            end_ln = _find_block_end_line(lines, ln, "cpp")
            out[name] = _SymbolDef(name=name, kind="fn", line=ln, end_line=end_ln, is_public=True)
        return out

    return out


# ---------------------------------------------------------------------------
# Barrel fan-out suppression & blast-radius traversal (CRITICAL for COV002)
# ---------------------------------------------------------------------------

_TS_NAMED_IMPORT_RE = re.compile(
    r"""import\s+(?:type\s+)?(?P<clause>[^;'"]+?)\s+from\s+['"](?P<spec>[^'"]+)['"]""",
    re.DOTALL,
)
_PY_FROM_IMPORT_RE = re.compile(
    r"""^from\s+(?P<mod>[A-Za-z0-9_.]+)\s+import\s+(?:\((?P<paren>[^)]*)\)|(?P<inline>[^\n#]+))""",
    re.MULTILINE | re.DOTALL,
)
_RS_USE_NAMES_RE = re.compile(
    r"""\buse\s+[A-Za-z0-9_:]+::(?:\{(?P<braces>[^}]+)\}|(?P<single>[A-Za-z_][A-Za-z0-9_*]*))"""
)


def _symbols_of_file(
    graph: _cgs.CodeGraph,
    fpath: str,
    file_to_nid: Mapping[str, str],
    abs_root: str,
    text_cache: dict[str, Optional[str]],
    sym_cache: dict[str, frozenset[str]],
) -> frozenset[str]:
    """All known exported/defined symbol names for `fpath`."""
    if fpath in sym_cache:
        return sym_cache[fpath]
    syms: set[str] = set()
    nid = file_to_nid.get(fpath)
    if nid is not None:
        syms.update(graph.exports.get(nid, ()))
        for ent in graph.entities.get(nid, ()):
            syms.add(ent.name)
    text = _read_disk_text(abs_root, fpath, text_cache)
    if text is not None:
        syms.update(_extract_exported_symbols(fpath, text).keys())
    res = frozenset(syms)
    sym_cache[fpath] = res
    return res


def _imported_names_from_barrel(
    graph: _cgs.CodeGraph,
    consumer_file: str,
    barrel_file: str,
    src_file: str,
    file_to_nid: Mapping[str, str],
    abs_root: str,
    text_cache: dict[str, Optional[str]],
) -> tuple[bool, set[str]]:
    """Return `(has_wildcard_or_unknown, imported_symbol_names)` from `consumer_file` -> `barrel_file`.

    When `has_wildcard_or_unknown` is False and `imported_symbol_names` is non-empty,
    we know the exact set of symbols `consumer_file` pulls through `barrel_file`.
    """
    c_nid = file_to_nid.get(consumer_file)
    b_nid = file_to_nid.get(barrel_file)
    s_nid = file_to_nid.get(src_file)
    names: set[str] = set()
    has_wildcard = False

    # 1. Check in-memory Wingbox graph edges FIRST (O(1), NEVER triggers lazy .uses.sexp I/O!)
    if c_nid is not None and (b_nid is not None or s_nid is not None):
        for edge in graph.edges_from.get(c_nid, ()):
            tgt_mod = edge.target.split("::", 1)[0]
            if tgt_mod == b_nid or tgt_mod == s_nid:
                for route in edge.names:
                    if route.way == "glob":
                        has_wildcard = True
                    names.update(route.names)
        # Only consult cached `_names_used` if already built in memory (avoid 100MB `.uses.sexp` load)
        cached_nu = getattr(graph, "_names_used", None)
        if cached_nu is not None:
            if s_nid is not None:
                names.update(cached_nu.get((s_nid, c_nid), ()))
            if b_nid is not None:
                names.update(cached_nu.get((b_nid, c_nid), ()))

    if names or has_wildcard:
        return has_wildcard, names

    # 2. Fallback: inspect consumer's import statement on disk targeting barrel's directory/stem
    text = _read_disk_text(abs_root, consumer_file, text_cache)
    if not text:
        return True, set()

    ext = _file_ext(consumer_file)
    barrel_dir = barrel_file.rpartition("/")[0]
    barrel_dir_leaf = barrel_dir.rsplit("/", 1)[-1] if barrel_dir else ""

    if ext in _JS_EXTS:
        cleaned = _overlay_imports.strip_c_comments_preserve_lines(text)
        matched_any = False
        for m in _TS_NAMED_IMPORT_RE.finditer(cleaned):
            spec = m.group("spec")
            spec_norm = spec.rstrip("/")
            if barrel_dir_leaf and (
                spec_norm.endswith("/" + barrel_dir_leaf)
                or spec_norm == barrel_dir_leaf
                or spec_norm.endswith("/" + barrel_dir_leaf + "/index")
                or spec_norm in (".", "./", "./index", "..", "../")
            ):
                matched_any = True
                clause = m.group("clause")
                if "* as " in clause:
                    has_wildcard = True
                # Parse named imports `{ A, B as C }`
                for bm in re.finditer(r"\{([^}]*)\}", clause, re.DOTALL):
                    for part in bm.group(1).split(","):
                        tok = part.strip()
                        if not tok:
                            continue
                        if tok.startswith("type "):
                            tok = tok[5:].strip()
                        orig = tok.split(" as ", 1)[0].strip()
                        if orig:
                            names.add(orig)
                # Default import
                without_braces = re.sub(r"\{[^}]*\}", "", clause, flags=re.DOTALL)
                without_ns = re.sub(r"\*\s+as\s+[A-Za-z_$][A-Za-z0-9_$]*", "", without_braces)
                for tok in without_ns.split(","):
                    ident = tok.strip()
                    if re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", ident):
                        names.add(ident)
        if matched_any:
            return has_wildcard, names
        return True, set()

    if ext in _PY_EXTS:
        pkg_dotted = barrel_dir.replace("/", ".")
        matched_any = False
        for m in _PY_FROM_IMPORT_RE.finditer(text):
            mod = m.group("mod")
            if mod == pkg_dotted or (barrel_dir_leaf and (mod == barrel_dir_leaf or mod.endswith("." + barrel_dir_leaf))):
                matched_any = True
                chunk = m.group("paren") if m.group("paren") is not None else (m.group("inline") or "")
                for part in chunk.split(","):
                    tok = part.strip().split("#", 1)[0].strip()
                    if not tok:
                        continue
                    if tok == "*":
                        has_wildcard = True
                    else:
                        names.add(tok.split()[0].strip())
        if matched_any:
            return has_wildcard, names
        return True, set()

    if ext == ".rs":
        matched_any = False
        for m in _RS_USE_NAMES_RE.finditer(text):
            if barrel_dir_leaf and barrel_dir_leaf not in m.group(0):
                continue
            matched_any = True
            if m.group("braces"):
                for part in m.group("braces").split(","):
                    tok = part.strip().split(" as ", 1)[0].strip()
                    if tok == "*":
                        has_wildcard = True
                    elif tok:
                        names.add(tok)
            elif m.group("single"):
                if m.group("single") == "*":
                    has_wildcard = True
                else:
                    names.add(m.group("single"))
        if matched_any:
            return has_wildcard, names
        return True, set()

    return True, set()


def _consumer_uses_source_through_barrel(
    graph: _cgs.CodeGraph,
    consumer_file: str,
    barrel_file: str,
    src_file: str,
    src_symbols: frozenset[str],
    file_to_nid: Mapping[str, str],
    fwd_adj: Mapping[str, set[str]],
    abs_root: str,
    text_cache: dict[str, Optional[str]],
    *,
    barrel_names_cache: Optional[dict[tuple[str, str, str], tuple[bool, set[str]]]] = None,
    ident_set_cache: Optional[dict[str, Optional[frozenset[str]]]] = None,
) -> bool:
    """Return True iff `consumer_file` genuinely depends on `src_file` through `barrel_file`.

    Suppresses barrel fan-out noise: if `consumer_file` only imports named symbols
    from `barrel_file` that are NOT exported/defined by `src_file`, returns False.
    """
    # If consumer also imports src_file directly, it is definitely a real dependency.
    if src_file in fwd_adj.get(consumer_file, ()):
        return True
    src_stem = src_file.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    src_tokens = set(src_symbols) | {src_stem}

    b_key = (consumer_file, barrel_file, src_file)
    cached_imp = barrel_names_cache.get(b_key) if barrel_names_cache is not None else None
    if cached_imp is not None:
        has_wildcard, imported = cached_imp
    else:
        has_wildcard, imported = _imported_names_from_barrel(
            graph, consumer_file, barrel_file, src_file, file_to_nid, abs_root, text_cache
        )
        if barrel_names_cache is not None:
            barrel_names_cache[b_key] = (has_wildcard, imported)
    if imported:
        if imported & src_tokens:
            return True
        if not has_wildcard:
            # Consumer imports specific named symbols from the barrel and NONE belong to src_file.
            return False

    # Wildcard or unknown import: if the barrel re-exports many siblings (> 3), check whether
    # consumer text mentions ANY symbol of src_file at all to avoid fan-out storms.
    barrel_targets = [t for t in fwd_adj.get(barrel_file, ()) if not _is_test_file(t)]
    if len(barrel_targets) > 3 and src_symbols:
        if ident_set_cache is not None:
            if consumer_file in ident_set_cache:
                c_idents = ident_set_cache[consumer_file]
            else:
                text = _read_disk_text(abs_root, consumer_file, text_cache)
                c_idents = frozenset(_IDENT_WORD_RE.findall(text)) if text is not None else None
                ident_set_cache[consumer_file] = c_idents
            if c_idents is None:
                return True
            if c_idents & src_symbols:
                return True
            # Fallback regex only for unusual non-identifier symbol names
            non_ident = [sym for sym in src_symbols if not _IDENT_WORD_RE.fullmatch(sym)]
            if not non_ident:
                return False
            text = _read_disk_text(abs_root, consumer_file, text_cache)
            if text is not None:
                return any(re.search(rf"(?<![\w$]){re.escape(sym)}(?![\w$])", text) for sym in non_ident)
            return True
        text = _read_disk_text(abs_root, consumer_file, text_cache)
        if text is not None:
            return any(re.search(rf"(?<![\w$]){re.escape(sym)}(?![\w$])", text) for sym in src_symbols)
    return True


def _compute_filtered_blast_radius(
    start_files: Sequence[str],
    rev_adj: Mapping[str, set[str]],
    fwd_adj: Mapping[str, set[str]],
    paired: Mapping[str, Sequence[str]],
    test_files: frozenset[str],
    graph: _cgs.CodeGraph,
    file_to_nid: Mapping[str, str],
    abs_root: str,
    text_cache: dict[str, Optional[str]],
    sym_cache: dict[str, frozenset[str]],
    *,
    max_depth: int = 2,
    barrel_check_cache: Optional[dict[tuple[str, str, str], bool]] = None,
    barrel_names_cache: Optional[dict[tuple[str, str, str], tuple[bool, set[str]]]] = None,
    ident_set_cache: Optional[dict[str, Optional[frozenset[str]]]] = None,
) -> tuple[dict[str, _ImpactNode], dict[str, tuple[str, int]]]:
    """Barrel-filtered reverse BFS from `start_files`.

    Returns:
      - `prod_impact`: mapping `dependent_prod_file -> _ImpactNode` (depth 1..max_depth,
        excluding `start_files`, test files, and pure barrel files)
      - `test_hits`: mapping `test_file -> (source_file, min_distance)` for tests reachable
        within `max_depth` (or unlimited if `max_depth == 0`) with barrel fan-out filtered!
    """
    start_set = set(start_files)
    prod_impact: dict[str, _ImpactNode] = {}
    test_hits: dict[str, tuple[str, int]] = {}

    for src in sorted(start_set):
        seeds = [src]
        for extra in paired.get(src, ()):
            if extra not in seeds:
                seeds.append(extra)
        # Fast path: if no seed has any reverse dependents, skip BFS & disk reads entirely!
        if not any(rev_adj.get(s) for s in seeds):
            continue

        # Lazily load `src_syms` ONLY if BFS actually traverses through a barrel file
        src_syms_loaded: Optional[frozenset[str]] = None

        # (node, effective_depth, via, through_barrel, origin_src_for_barrel)
        visited: dict[str, int] = {s: 0 for s in seeds}
        queue: deque[tuple[str, int, str, Optional[str]]] = deque((s, 0, "", None) for s in seeds)

        while queue:
            cur, dist, _via, _ = queue.popleft()
            if max_depth > 0 and dist >= max_depth:
                continue
            cur_is_barrel = _is_barrel_file(cur) and cur not in start_set
            for dep in sorted(rev_adj.get(cur, ())):
                if dep in start_set:
                    continue
                # If stepping out of a barrel file, verify dep actually consumes src's symbols!
                if cur_is_barrel:
                    bkey = (dep, cur, src)
                    cached_ok = barrel_check_cache.get(bkey) if barrel_check_cache is not None else None
                    if cached_ok is None:
                        if src_syms_loaded is None:
                            syms_acc = _symbols_of_file(graph, src, file_to_nid, abs_root, text_cache, sym_cache)
                            for extra in seeds[1:]:
                                syms_acc = syms_acc | _symbols_of_file(graph, extra, file_to_nid, abs_root, text_cache, sym_cache)
                            src_syms_loaded = syms_acc
                        cached_ok = _consumer_uses_source_through_barrel(
                            graph, dep, cur, src, src_syms_loaded, file_to_nid, fwd_adj, abs_root, text_cache,
                            barrel_names_cache=barrel_names_cache,
                            ident_set_cache=ident_set_cache,
                        )
                        if barrel_check_cache is not None:
                            barrel_check_cache[bkey] = cached_ok
                    if not cached_ok:
                        continue
                # Stepping into a barrel does not consume a hop (barrel is a transparent re-export)
                dep_is_barrel = _is_barrel_file(dep)
                next_dist = dist if dep_is_barrel else dist + 1
                if max_depth > 0 and next_dist > max_depth:
                    continue
                prev_d = visited.get(dep)
                if prev_d is not None and prev_d <= next_dist:
                    continue
                visited[dep] = next_dist

                if dep in test_files:
                    prev_t = test_hits.get(dep)
                    if prev_t is None or next_dist < prev_t[1]:
                        test_hits[dep] = (src, next_dist)
                    continue

                if _is_support_or_mock_file(dep):
                    continue

                if not dep_is_barrel:
                    via_node = "" if next_dist == 1 else cur
                    existing = prod_impact.get(dep)
                    if existing is None or next_dist < existing.distance:
                        prod_impact[dep] = _ImpactNode(
                            file=dep,
                            distance=next_dist,
                            via=via_node,
                            source=src,
                            kind="direct-caller" if next_dist == 1 else "transitive-caller",
                        )
                queue.append((dep, next_dist, cur, cur if dep_is_barrel else None))

    return prod_impact, test_hits


def _has_any_covering_test(
    target_file: str,
    rev_adj: Mapping[str, set[str]],
    fwd_adj: Mapping[str, set[str]],
    paired: Mapping[str, Sequence[str]],
    test_files: frozenset[str],
    graph: _cgs.CodeGraph,
    file_to_nid: Mapping[str, str],
    abs_root: str,
    text_cache: dict[str, Optional[str]],
    sym_cache: dict[str, frozenset[str]],
    *,
    max_depth: int = 4,
) -> bool:
    """Fast early-exit check: True if `target_file` has at least one barrel-filtered covering test."""
    src_syms = _symbols_of_file(graph, target_file, file_to_nid, abs_root, text_cache, sym_cache)
    seeds = [target_file]
    for extra in paired.get(target_file, ()):
        if extra not in seeds:
            seeds.append(extra)
            src_syms = src_syms | _symbols_of_file(graph, extra, file_to_nid, abs_root, text_cache, sym_cache)

    visited: dict[str, int] = {s: 0 for s in seeds}
    queue: deque[tuple[str, int]] = deque((s, 0) for s in seeds)

    while queue:
        cur, dist = queue.popleft()
        if max_depth > 0 and dist >= max_depth:
            continue
        cur_is_barrel = _is_barrel_file(cur) and cur != target_file
        for dep in rev_adj.get(cur, ()):
            if dep == target_file:
                continue
            if cur_is_barrel:
                if not _consumer_uses_source_through_barrel(
                    graph, dep, cur, target_file, src_syms, file_to_nid, fwd_adj, abs_root, text_cache
                ):
                    continue
            dep_is_barrel = _is_barrel_file(dep)
            next_dist = dist if dep_is_barrel else dist + 1
            if max_depth > 0 and next_dist > max_depth:
                continue
            if dep in test_files:
                return True
            prev_d = visited.get(dep)
            if prev_d is not None and prev_d <= next_dist:
                continue
            visited[dep] = next_dist
            queue.append((dep, next_dist))
    return False


def _filtered_tests_for_file(
    target_file: str,
    rev_adj: Mapping[str, set[str]],
    fwd_adj: Mapping[str, set[str]],
    paired: Mapping[str, Sequence[str]],
    test_files: frozenset[str],
    graph: _cgs.CodeGraph,
    file_to_nid: Mapping[str, str],
    abs_root: str,
    text_cache: dict[str, Optional[str]],
    sym_cache: dict[str, frozenset[str]],
    *,
    max_depth: int = 4,
) -> tuple[str, ...]:
    """Covering test files for `target_file` via bounded barrel-filtered reverse traversal."""
    _prod, test_hits = _compute_filtered_blast_radius(
        [target_file],
        rev_adj,
        fwd_adj,
        paired,
        test_files,
        graph,
        file_to_nid,
        abs_root,
        text_cache,
        sym_cache,
        max_depth=max_depth,
    )
    return tuple(sorted(test_hits, key=lambda tf: (test_hits[tf][1], tf)))


# ---------------------------------------------------------------------------
# Family 1: `arch` (ARCH001-ARCH005 + ARCH006 transitive sink isolation)
# ---------------------------------------------------------------------------

def _is_forbidden_sink_pkg(target: str) -> Optional[str]:
    if not target.startswith("pkg:"):
        return None
    low = target.lower()
    tail = low.split("/", 1)[1] if "/" in low else low[4:]
    for pat in _FORBIDDEN_SINK_PKGS:
        if tail == pat or tail.startswith(pat + "/") or low.endswith("/" + pat):
            return tail
    return None


def _ensure_file_sinks_loaded(
    abs_root: str,
    fpath: str,
    caps_by_file: dict[str, list[tuple[str, int, str]]],
    external_pkgs_by_file: dict[str, list[tuple[str, int]]],
    scanned_sinks: set[str],
    known_files: set[str],
    overlay_ctx: _overlay_imports.OverlayContext,
    text_cache: dict[str, Optional[str]],
) -> None:
    """Lazily scan on-disk capabilities and external package imports for `fpath` once."""
    if fpath in scanned_sinks:
        return
    scanned_sinks.add(fpath)
    text = _read_disk_text(abs_root, fpath, text_cache)
    if text is None:
        return
    if _capabilities.supported(fpath) and not caps_by_file.get(fpath):
        found = _capabilities.detect(fpath, text)
        if found:
            caps_by_file[fpath] = [(c.capability, c.line, c.evidence) for c in found if not c.suspect]
    if not external_pkgs_by_file.get(fpath):
        edges = _overlay_imports.extract_overlay_edges(abs_root, fpath, known_files, context=overlay_ctx)
        pkgs = [(e.target, max(1, e.line)) for e in edges if e.target.startswith("pkg:")]
        if pkgs:
            external_pkgs_by_file[fpath] = pkgs


def _evaluate_arch_family(
    abs_root: str,
    graph: _cgs.CodeGraph,
    arch_cfg: Optional[_arch_config.ArchConfig],
    node_map: Mapping[str, _arch_engine.NodeArchInfo],
    layer_by_file: Mapping[str, tuple[str, str, bool]],
    cap_rules_by_part: Mapping[str, Mapping[str, _capabilities.CapabilityRule]],
    caps_by_file: dict[str, list[tuple[str, int, str]]],
    fwd_adj: Mapping[str, set[str]],
    rev_adj: Mapping[str, set[str]],
    external_pkgs_by_file: dict[str, list[tuple[str, int]]],
    scanned_sinks: set[str],
    known_files: set[str],
    overlay_ctx: _overlay_imports.OverlayContext,
    text_cache: dict[str, Optional[str]],
    scoped_files: Optional[set[str]],
    *,
    files: Optional[Sequence[str]],
    diff_ref: Optional[str],
    strict: bool,
    cwd: Optional[str],
    precomputed_edges: Optional[tuple[list[str], list[_overlay_imports.GraphEdge], dict[str, list[tuple[str, int, str]]]]] = None,
) -> list[QualityGateFinding]:
    findings: list[QualityGateFinding] = []
    seen_arch006: set[tuple[str, str, str]] = set()

    # 1a. ARCH001-ARCH005 (and direct ARCH006/ARCH007) via arch_engine when config.yaml exists
    cfg_path = os.path.join(abs_root, _arch_config.CONFIG_FILE)
    if os.path.isfile(cfg_path):
        arch_res = _arch_engine.check_arch(
            abs_root,
            files=files,
            diff_ref=diff_ref,
            strict=strict,
            arch_config=arch_cfg,
            cwd=cwd,
            graph=graph,
            precomputed_edges=precomputed_edges,
        )
        if arch_res.exit_code != 3:
            for v in arch_res.violations:
                fp = make_fingerprint(v.code, "arch", v.source_file, "", f"{v.rule_id}->{v.target_file}")
                if v.code == "ARCH006":
                    seen_arch006.add((v.source_file, v.target_file, v.source_file))
                findings.append(QualityGateFinding(
                    rule_id=v.code,
                    family="arch",
                    severity="error",
                    file=v.source_file,
                    line=max(1, v.line),
                    end_line=max(1, v.end_line or v.line),
                    symbol="",
                    message=v.message,
                    hint=v.remediation,
                    fingerprint=fp,
                    metadata={
                        "rule": v.rule_id,
                        "kind": v.kind,
                        "target_file": v.target_file,
                        "source_layer": v.source_layer,
                        "target_layer": v.target_layer,
                    },
                ))

    # 1b. ARCH006 transitive reachability from explicitly isolated layers/modules to forbidden sinks.
    # Strictly limited to explicit safety/isolated/pure/no-io tags, layers, or module IDs
    # (NEVER promotes auto-guessed direct MVC controller capability rules into transitive prohibitions).
    isolated_forbidden: dict[str, set[str]] = {}
    all_candidates = set(node_map.keys()) | set(layer_by_file.keys())
    for fpath in sorted(all_candidates):
        if fpath.startswith("pkg:") or _is_test_file(fpath):
            continue
        ninfo = node_map.get(fpath)
        if ninfo is not None and ninfo.role in ("test", "composition-root", "external"):
            continue
        tags = ninfo.tags if ninfo is not None else frozenset()
        mod_id = ninfo.module if (ninfo is not None and ninfo.module) else ""
        layer_id = ninfo.layer if (ninfo is not None and ninfo.layer) else ""
        if not layer_id and fpath in layer_by_file:
            _, layer_id, is_comp = layer_by_file[fpath]
            if is_comp:
                continue

        if (
            (tags & _ISOLATED_TAGS)
            or (layer_id.lower() in _ISOLATED_LAYERS)
            or (mod_id.lower() in _ISOLATED_LAYERS)
        ):
            isolated_forbidden[fpath] = set(_FORBIDDEN_SINK_CAPS)

    if not isolated_forbidden:
        return findings

    # In scoped/diff mode, check isolated files that are in scoped_files OR can reach scoped_files
    if scoped_files is not None:
        ancestors: set[str] = set(scoped_files)
        q: deque[str] = deque(scoped_files)
        while q:
            cur = q.popleft()
            for parent in rev_adj.get(cur, ()):
                if parent not in ancestors and not _is_test_file(parent):
                    ancestors.add(parent)
                    q.append(parent)
        check_starts = sorted(f for f in isolated_forbidden if f in ancestors)
    else:
        check_starts = sorted(isolated_forbidden)

    for src in check_starts:
        forbidden_caps = isolated_forbidden[src]
        # Forward BFS from src over production files to find shortest path to forbidden sink
        parent_map: dict[str, Optional[str]] = {src: None}
        queue: deque[str] = deque([src])
        found_for_src: set[tuple[str, str]] = set()  # (cap_or_pkg, sink_file)

        while queue:
            cur = queue.popleft()
            _ensure_file_sinks_loaded(
                abs_root, cur, caps_by_file, external_pkgs_by_file,
                scanned_sinks, known_files, overlay_ctx, text_cache,
            )
            # Check direct capabilities on `cur`
            for cap_name, cap_line, cap_ev in caps_by_file.get(cur, ()):
                if cap_name not in forbidden_caps:
                    continue
                if cur == src and (src, cap_name, src) in seen_arch006:
                    continue
                if (cap_name, cur) in found_for_src:
                    continue
                # Reconstruct path
                path: list[str] = []
                node: Optional[str] = cur
                while node is not None:
                    path.append(node)
                    node = parent_map[node]
                path.reverse()
                # If scoped_files set, ensure the path touches at least one scoped file
                if scoped_files is not None and not (set(path) & scoped_files):
                    continue
                found_for_src.add((cap_name, cur))
                seen_arch006.add((src, cap_name, cur))
                chain_str = " -> ".join(path)
                is_direct = len(path) == 1
                msg = (
                    f"Isolated module '{src}' directly uses forbidden capability '{cap_name}' ({cap_ev})."
                    if is_direct else
                    f"Isolated module '{src}' transitively reaches forbidden '{cap_name}' sink at '{cur}:{cap_line}' via {chain_str}."
                )
                hint = (
                    f"Remove '{cap_name}' usage from '{src}' or inject it via an interface."
                    if is_direct else
                    f"Break transitive dependency path {chain_str} so isolated module '{src}' cannot reach '{cap_name}'."
                )
                fp = make_fingerprint("ARCH006", "arch", src, "", f"{cap_name}@{cur}")
                findings.append(QualityGateFinding(
                    rule_id="ARCH006",
                    family="arch",
                    severity="error",
                    file=src,
                    line=cap_line if is_direct else 1,
                    end_line=cap_line if is_direct else 1,
                    symbol="",
                    message=msg,
                    hint=hint,
                    fingerprint=fp,
                    metadata={
                        "capability": cap_name,
                        "sink_file": cur,
                        "sink_line": cap_line,
                        "transitive": not is_direct,
                        "path": path,
                    },
                ))

            # Check external forbidden sink package imports on `cur` (catches C/C++/Go/TS/Py even if capability regex didn't fire)
            for pkg_target, pkg_line in external_pkgs_by_file.get(cur, ()):
                sink_pkg = _is_forbidden_sink_pkg(pkg_target)
                if sink_pkg is None:
                    continue
                cap_label = f"pkg:{sink_pkg}"
                if (cap_label, cur) in found_for_src or any(c == cur for _, c in found_for_src):
                    continue
                path = []
                node = cur
                while node is not None:
                    path.append(node)
                    node = parent_map[node]
                path.reverse()
                if scoped_files is not None and not (set(path) & scoped_files):
                    continue
                found_for_src.add((cap_label, cur))
                chain_str = " -> ".join(path)
                is_direct = len(path) == 1
                msg = (
                    f"Isolated module '{src}' imports forbidden I/O/network package '{sink_pkg}'."
                    if is_direct else
                    f"Isolated module '{src}' transitively reaches forbidden I/O/network package '{sink_pkg}' at '{cur}:{pkg_line}' via {chain_str}."
                )
                fp = make_fingerprint("ARCH006", "arch", src, "", f"{cap_label}@{cur}")
                findings.append(QualityGateFinding(
                    rule_id="ARCH006",
                    family="arch",
                    severity="error",
                    file=src,
                    line=pkg_line if is_direct else 1,
                    end_line=pkg_line if is_direct else 1,
                    symbol="",
                    message=msg,
                    hint=f"Break dependency path {chain_str} to isolate '{src}' from '{sink_pkg}'.",
                    fingerprint=fp,
                    metadata={
                        "capability": cap_label,
                        "sink_file": cur,
                        "sink_line": pkg_line,
                        "transitive": not is_direct,
                        "path": path,
                    },
                ))

            for nxt in sorted(fwd_adj.get(cur, ())):
                if nxt not in parent_map and not _is_test_file(nxt):
                    parent_map[nxt] = cur
                    queue.append(nxt)

    return findings


# ---------------------------------------------------------------------------
# Family 2: `surfaces` (SURF001-SURF003 + SURF004 breaking public API removal)
# ---------------------------------------------------------------------------

def _active_callers_of_symbol(
    graph: _cgs.CodeGraph,
    src_file: str,
    symbol: str,
    file_to_nid: Mapping[str, str],
    nid_to_file: Mapping[str, str],
    rev_adj: Mapping[str, set[str]],
    abs_root: str,
    text_cache: dict[str, Optional[str]],
) -> list[str]:
    """Find cross-file callers that still actively reference `symbol` on disk."""
    nid = file_to_nid.get(src_file)
    candidate_files: set[str] = set()

    if nid is not None:
        target_key = f"{nid}::{symbol}"
        cached_up = getattr(graph, "_use_pairs", None)
        if cached_up is not None:
            for mod in cached_up.get(target_key, ()):
                cf = nid_to_file.get(mod)
                if cf and cf != src_file:
                    candidate_files.add(cf)
        for edge in graph.edges_by_entity_name.get(symbol, ()):
            if edge.target == target_key:
                src_mod = edge.source.split("::", 1)[0]
                cf = nid_to_file.get(src_mod)
                if cf and cf != src_file:
                    candidate_files.add(cf)
        for edge in graph.edges_to.get(nid, ()):
            src_mod = edge.source.split("::", 1)[0]
            cf = nid_to_file.get(src_mod)
            if cf and cf != src_file:
                if any(symbol in route.names for route in edge.names):
                    candidate_files.add(cf)

    # Also check direct reverse-dependency importers (and importers through a direct barrel)
    direct_deps = set(rev_adj.get(src_file, ()))
    for dep in list(direct_deps):
        if dep != src_file:
            candidate_files.add(dep)
        if _is_barrel_file(dep):
            for bdep in rev_adj.get(dep, ()):
                if bdep != src_file:
                    candidate_files.add(bdep)

    # Verify each candidate STILL exists on disk and STILL references `symbol` as a word token
    sym_pat = re.compile(rf"(?<![\w$]){re.escape(symbol)}(?![\w$])")
    active: list[str] = []
    for cf in sorted(candidate_files):
        text = _read_disk_text(abs_root, cf, text_cache)
        if text is None:
            continue
        ext = _file_ext(cf)
        cleaned = (
            _overlay_imports.strip_c_comments_preserve_lines(text)
            if ext in _JS_EXTS or ext in (".go", ".rs", *_CPP_EXTS)
            else "\n".join(ln.split("#", 1)[0] for ln in text.splitlines())
        )
        if sym_pat.search(cleaned):
            active.append(cf)
    return active


def _coerce_finding(item: Any) -> QualityGateFinding:
    """Convert any compatible finding object (e.g. GateFinding / SecurityGraphFinding) to QualityGateFinding."""
    if isinstance(item, QualityGateFinding):
        return item
    if isinstance(item, Mapping):
        data = item
    elif hasattr(item, "to_dict"):
        data = item.to_dict()
    else:
        data = {
            "rule_id": getattr(item, "rule_id", ""),
            "family": getattr(item, "family", ""),
            "severity": getattr(item, "severity", "warning"),
            "file": getattr(item, "file", ""),
            "line": getattr(item, "line", 1),
            "end_line": getattr(item, "end_line", 1),
            "symbol": getattr(item, "symbol", ""),
            "message": getattr(item, "message", ""),
            "hint": getattr(item, "hint", ""),
            "fingerprint": getattr(item, "fingerprint", ""),
            "metadata": getattr(item, "metadata", {}),
        }
    return QualityGateFinding(
        rule_id=str(data.get("rule_id", "")),
        family=str(data.get("family", "")),
        severity=str(data.get("severity", "warning")),
        file=str(data.get("file", "")),
        line=max(1, int(data.get("line", 1) or 1)),
        end_line=max(1, int(data.get("end_line", data.get("line", 1)) or 1)),
        symbol=str(data.get("symbol", "")),
        message=str(data.get("message", "")),
        hint=str(data.get("hint", "")),
        fingerprint=str(data.get("fingerprint", "")),
        metadata=dict(data.get("metadata") or {}),
    )


def _evaluate_surfaces_family(
    abs_root: str,
    surf_result: Optional[_surfaces.SurfacesResult],
    diff_ctx: Optional[_GitDiffContext],
    graph: _cgs.CodeGraph,
    file_to_nid: Mapping[str, str],
    nid_to_file: Mapping[str, str],
    rev_adj: Mapping[str, set[str]],
    test_files: frozenset[str],
    text_cache: dict[str, Optional[str]],
    base_cache: dict[str, Optional[str]],
    all_known_files: Sequence[str] = (),
    sec_svc_resolver: Optional[_surfaces.ServiceResolver] = None,
) -> list[QualityGateFinding]:
    findings: list[QualityGateFinding] = []

    # 2a. SURF001-SURF003 from surfaces.py
    if surf_result is not None and not surf_result.error:
        for sf in surf_result.findings:
            sym = sf.target or sf.path
            key = f"{sf.method}:{sf.path}:{sf.target}:{sf.capability}"
            fp = make_fingerprint(sf.code, "surfaces", sf.file, sym, key)
            findings.append(QualityGateFinding(
                rule_id=sf.code,
                family="surfaces",
                severity=sf.severity,
                file=sf.file,
                line=max(1, sf.line),
                end_line=max(1, sf.line),
                symbol=sym,
                message=sf.message,
                hint=sf.hint,
                fingerprint=fp,
                metadata={
                    "inspection": sf.inspection,
                    "surface": sf.surface,
                    "method": sf.method,
                    "path": sf.path,
                    "service": sf.service,
                    "dependents": list(sf.dependents),
                    "related_routes": list(sf.related_routes),
                },
            ))

    # 2b. SURF004: Removed/renamed exported symbol in git diff with active cross-file callers
    if diff_ctx is None:
        return findings

    candidate_prod = sorted(
        (set(diff_ctx.changed_files) | set(diff_ctx.deleted_files)) - diff_ctx.added_files
    )
    for fpath in candidate_prod:
        if fpath in test_files or _is_test_file(fpath):
            continue
        before_text = _git_show_file(abs_root, diff_ctx.diff_ref, fpath, base_cache)
        if before_text is None:
            continue
        before_syms = _extract_exported_symbols(fpath, before_text)
        if not before_syms:
            continue
        after_text = None if fpath in diff_ctx.deleted_files else _read_disk_text(abs_root, fpath, text_cache)
        after_syms = _extract_exported_symbols(fpath, after_text) if after_text is not None else {}

        removed = sorted(set(before_syms) - set(after_syms))
        if not removed:
            continue
        added = sorted(set(after_syms) - set(before_syms))

        for sym in removed:
            callers = _active_callers_of_symbol(
                graph, fpath, sym, file_to_nid, nid_to_file, rev_adj, abs_root, text_cache
            )
            if not callers:
                continue
            sym_def = before_syms[sym]
            preview = ", ".join(callers[:5])
            if len(callers) > 5:
                preview += f", +{len(callers) - 5} more"
            close = difflib.get_close_matches(sym, added, n=1, cutoff=0.55) if added else []
            if close:
                hint = (
                    f"Symbol '{sym}' looks renamed to '{close[0]}'. Update {len(callers)} active caller(s) "
                    f"({preview}) or re-export a compatibility alias."
                )
            else:
                hint = f"Restore exported symbol '{sym}' or update all {len(callers)} active caller(s): {preview}"
            fp = make_fingerprint("SURF004", "surfaces", fpath, sym, f"removed:{len(callers)}")
            findings.append(QualityGateFinding(
                rule_id="SURF004",
                family="surfaces",
                severity="error",
                file=fpath,
                line=max(1, sym_def.line),
                end_line=max(1, sym_def.end_line),
                symbol=sym,
                message=(
                    f"Removed exported symbol '{sym}' in '{fpath}' still has "
                    f"{len(callers)} active cross-file caller(s): {preview}"
                ),
                hint=hint,
                fingerprint=fp,
                metadata={
                    "callers": callers,
                    "caller_count": len(callers),
                    "possible_rename": close[0] if close else "",
                    "file_deleted": fpath in diff_ctx.deleted_files,
                },
            ))

    # 2c. SURF005: Cross-service .strict() Zod wire drift on producer field additions
    if all_known_files:
        surf5_raw = _security_graph_gates.evaluate_surf005(
            abs_root,
            diff_ctx,
            all_known_files,
            rev_adj,
            get_before_text=lambda rel: _git_show_file(abs_root, diff_ctx.diff_ref, rel, base_cache),
            read_file=lambda rel: _read_disk_text(abs_root, rel, text_cache),
            service_resolver=sec_svc_resolver,
        )
        for sf5 in surf5_raw:
            findings.append(_coerce_finding(sf5))

    return findings


# ---------------------------------------------------------------------------
# Family 3: `coverage` (COV001-COV003 + metrics)
# ---------------------------------------------------------------------------

def _build_stem_test_index(test_files: frozenset[str]) -> dict[str, tuple[str, ...]]:
    """Precompute O(1) mapping `prod_stem_lower -> sorted tuple of matching test files`."""
    buckets: dict[str, list[str]] = defaultdict(list)
    for tf in sorted(test_files):
        base = tf.rsplit("/", 1)[-1]
        tstem = base.rsplit(".", 1)[0].lower() if "." in base else base.lower()
        candidates = {tstem}
        for pref in ("test_", "tests_", "spec_", "test-", "spec-"):
            if tstem.startswith(pref):
                candidates.add(tstem[len(pref):])
        for suf in (".test", ".tests", ".spec", ".specs", "_test", "_tests", "_spec", "_specs", "-test", "-spec"):
            if tstem.endswith(suf):
                candidates.add(tstem[:-len(suf)])
        for cand in candidates:
            if len(cand) >= 2:
                buckets[cand].append(tf)
    return {k: tuple(v) for k, v in buckets.items()}


def _suggest_test_file(
    fpath: str,
    test_files: frozenset[str],
    stem_index: Optional[Mapping[str, tuple[str, ...]]] = None,
) -> str:
    """Suggest the closest existing or conventional test file path for `fpath`."""
    base = fpath.rsplit("/", 1)[-1]
    stem = base.rsplit(".", 1)[0] if "." in base else base
    ext = _file_ext(fpath)
    folder = fpath.rpartition("/")[0]
    low_stem = stem.lower()

    # Look for an existing stem-matched test file first (O(1) when stem_index provided)
    if stem_index is not None:
        matches = stem_index.get(low_stem, ())
    else:
        matches = tuple(sorted(tf for tf in test_files if _test_matches_stem(tf, low_stem)))
    if matches:
        return matches[0]

    # Conventional path suggestion by language
    if ext in _PY_EXTS:
        return f"tests/test_{stem}.py"
    if ext == ".go":
        return f"{folder}/{stem}_test.go" if folder else f"{stem}_test.go"
    if ext == ".rs":
        return f"tests/{stem}_test.rs"
    if ext in _CPP_EXTS:
        return f"tests/test_{stem}{ext}"
    if ext in _JS_EXTS:
        return f"{folder}/{stem}.test{ext}" if folder else f"{stem}.test{ext}"
    return f"tests/test_{stem}{ext}"


def _test_matches_stem(test_file: str, prod_stem_lower: str) -> bool:
    if len(prod_stem_lower) < 2:
        return False
    base = test_file.rsplit("/", 1)[-1]
    tstem = base.rsplit(".", 1)[0].lower() if "." in base else base.lower()
    # Strip common test affixes
    candidates = {tstem}
    for pref in ("test_", "tests_", "spec_", "test-", "spec-"):
        if tstem.startswith(pref):
            candidates.add(tstem[len(pref):])
    for suf in (".test", ".tests", ".spec", ".specs", "_test", "_tests", "_spec", "_specs", "-test", "-spec"):
        if tstem.endswith(suf):
            candidates.add(tstem[:-len(suf)])
    return prod_stem_lower in candidates


def _is_public_testable_symbol(
    fpath: str,
    name: str,
    kind: str,
    graph: _cgs.CodeGraph,
    nid: Optional[str],
    disk_exports: Mapping[str, _SymbolDef],
    non_runtime_owners: frozenset[str] = frozenset(),
    ts_has_exports: bool = False,
) -> bool:
    """True when a symbol is a public, runtime-testable symbol (excludes TS type/interface members & private helpers)."""
    if kind in ("ifc", "typ", "fld", "prp", "mem", "var"):
        return False
    owner = name.split(".", 1)[0] if "." in name else ""
    if owner and owner in non_runtime_owners:
        return False
    ext = _file_ext(fpath)
    short = name.rsplit(".", 1)[-1]
    if short.startswith("__") and short.endswith("__"):
        return False
    if ext in _PY_EXTS:
        if short.startswith("_"):
            return False
        return True
    if ext == ".go":
        return bool(short) and short[0].isupper()
    if ext in _JS_EXTS:
        if short in ("constructor",):
            return False
        check_owner = owner or name
        # When the TS/JS file has explicit `export ...` syntax on disk, `disk_exports` is the
        # ground truth for exported symbols (do NOT fall back to graph.exports, which may include
        # non-exported top-level const/function helpers).
        if disk_exports or ts_has_exports:
            if name in disk_exports:
                return disk_exports[name].kind not in ("ifc", "typ")
            if check_owner in disk_exports:
                return disk_exports[check_owner].kind not in ("ifc", "typ")
            return False
        if nid is not None and graph.exports.get(nid):
            if name in graph.exports[nid] or check_owner in graph.exports[nid]:
                return check_owner not in non_runtime_owners
            return False
        return not short.startswith("_")
    if ext == ".rs":
        if disk_exports:
            check_owner = owner or name
            return name in disk_exports or check_owner in disk_exports
        return not short.startswith("_")
    return not short.startswith("_")


_IDENT_WORD_RE = re.compile(r"[\w$]+")


def _test_file_references_symbol(
    abs_root: str,
    test_file: str,
    short_sym: str,
    text_cache: dict[str, Optional[str]],
    cleaned_cache: dict[str, str],
    ident_cache: Optional[dict[str, frozenset[str]]] = None,
    gate_cache: Optional[Any] = None,
) -> bool:
    """True if comment-stripped source text of `test_file` references `short_sym`."""
    if not short_sym:
        return False
    # Fast O(1) identifier-set lookup for standard identifier symbols (matches `(?<![\w$])sym(?![\w$])`)
    if ident_cache is not None and _IDENT_WORD_RE.fullmatch(short_sym):
        idents = ident_cache.get(test_file)
        if idents is None:
            sha: Optional[str] = None
            if gate_cache is not None:
                sha = gate_cache.file_sha256(test_file)
                cached_ids = gate_cache.get_section(test_file, sha, "test_idents")
                if isinstance(cached_ids, list):
                    idents = frozenset(cached_ids)
                    ident_cache[test_file] = idents
            if idents is None:
                cleaned = cleaned_cache.get(test_file)
                if cleaned is None:
                    raw = _read_disk_text(abs_root, test_file, text_cache)
                    if raw is None:
                        cleaned = ""
                    else:
                        ext = _file_ext(test_file)
                        if ext in _JS_EXTS or ext in (".go", ".rs", *_CPP_EXTS, ".java", ".cs", ".dart"):
                            cleaned = _overlay_imports.strip_c_comments_preserve_lines(raw)
                        elif ext in _PY_EXTS or ext == ".rb":
                            cleaned = "\n".join(ln.split("#", 1)[0] for ln in raw.splitlines())
                        else:
                            cleaned = raw
                    cleaned_cache[test_file] = cleaned
                id_list = sorted(set(_IDENT_WORD_RE.findall(cleaned))) if cleaned else []
                idents = frozenset(id_list)
                ident_cache[test_file] = idents
                if gate_cache is not None and sha:
                    gate_cache.put_section(test_file, sha, "test_idents", id_list)
        return short_sym in idents

    cleaned = cleaned_cache.get(test_file)
    if cleaned is None:
        raw = _read_disk_text(abs_root, test_file, text_cache)
        if raw is None:
            cleaned_cache[test_file] = ""
            return False
        ext = _file_ext(test_file)
        if ext in _JS_EXTS or ext in (".go", ".rs", *_CPP_EXTS, ".java", ".cs", ".dart"):
            cleaned = _overlay_imports.strip_c_comments_preserve_lines(raw)
        elif ext in _PY_EXTS or ext == ".rb":
            cleaned = "\n".join(ln.split("#", 1)[0] for ln in raw.splitlines())
        else:
            cleaned = raw
        cleaned_cache[test_file] = cleaned
    if not cleaned or short_sym not in cleaned:
        return False
    return re.search(rf"(?<![\w$]){re.escape(short_sym)}(?![\w$])", cleaned) is not None


_PRIVATE_DECL_RE = re.compile(
    r"^\s*(?:(?:static|async|readonly|override|final|virtual|abstract)\s+)*(?:private|protected)\b"
)
_TS_TYPE_BLOCK_RE = re.compile(
    r"""^[ \t]*(?:export\s+)?(?:declare\s+)?(?:interface|type)\s+[A-Za-z_$][A-Za-z0-9_$]*""",
    re.MULTILINE,
)
_TS_TYPE_ONLY_LINE_RE = re.compile(r"^\s*(?:import|export)\s+type\b")
_TS_REEXPORT_FROM_RE = re.compile(
    r"""^[ \t]*export\s+(?:type\s+)?(?:\*(?:\s+as\s+[A-Za-z_$][A-Za-z0-9_$]*)?|\{(?P<body>[^}]*)\})\s*from\b""",
    re.MULTILINE | re.DOTALL,
)
_TS_EXPORT_TYPE_LIST_RE = re.compile(
    r"""^[ \t]*export\s+type\s*\{(?P<body>[^}]*)\}""",
    re.MULTILINE | re.DOTALL,
)
_TS_IMPORT_BINDINGS_RE = re.compile(
    r"""^[ \t]*import\s+(?:type\s+)?(?P<clause>[^;\n]+?)\s+from\s+['"]""",
    re.MULTILINE,
)
_PY_IMPORT_FROM_RE = re.compile(
    r"""^[ \t]*from\s+[A-Za-z0-9_.]+\s+import\s+(?P<body>[^\n]+)$""",
    re.MULTILINE,
)


def _extract_reexported_symbol_names(rel_path: str, text: Optional[str]) -> frozenset[str]:
    """Return symbol names in `rel_path` that are pure re-exports or type-only exports."""
    if not text:
        return frozenset()
    ext = _file_ext(rel_path)
    reexports: set[str] = set()

    if ext in _JS_EXTS:
        cleaned = _overlay_imports.strip_c_comments_preserve_lines(text)
        # 1. Explicit `export { A, B as C } from '...'` and `export type { ... }`
        for pat in (_TS_REEXPORT_FROM_RE, _TS_EXPORT_TYPE_LIST_RE):
            for m in pat.finditer(cleaned):
                body = m.groupdict().get("body") or ""
                for part in body.split(","):
                    tok = part.strip()
                    if not tok:
                        continue
                    if tok.startswith("type "):
                        tok = tok[5:].strip()
                    if " as " in tok:
                        _left, right = (p.strip() for p in tok.split(" as ", 1))
                        if re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", right):
                            reexports.add(right)
                    elif re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", tok):
                        reexports.add(tok)

        # 2. Local declarations vs imported bindings re-exported via `export { Foo }` / `export default Foo`
        local_declared: set[str] = set()
        for lm in _TS_LOCAL_DECL_RE.finditer(cleaned):
            local_declared.add(lm.group("name"))
        for em in _TS_EXPORT_DECL_RE.finditer(cleaned):
            local_declared.add(em.group("name"))

        imported_names: set[str] = set()
        for im in _TS_IMPORT_BINDINGS_RE.finditer(cleaned):
            clause = im.group("clause").strip()
            brace_m = re.search(r"\{([^}]*)\}", clause)
            if brace_m:
                for part in brace_m.group(1).split(","):
                    tok = part.strip()
                    if not tok:
                        continue
                    if tok.startswith("type "):
                        tok = tok[5:].strip()
                    local_id = tok.split(" as ", 1)[1].strip() if " as " in tok else tok
                    if re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", local_id):
                        imported_names.add(local_id)
                before_brace = clause[:brace_m.start()].strip().rstrip(",").strip()
                if re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", before_brace):
                    imported_names.add(before_brace)
            elif clause.startswith("* as "):
                ns = clause[5:].strip()
                if re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", ns):
                    imported_names.add(ns)
            elif re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", clause):
                imported_names.add(clause)

        for m in _TS_EXPORT_LIST_RE.finditer(cleaned):
            for part in m.group("body").split(","):
                tok = part.strip()
                if not tok:
                    continue
                is_type_item = tok.startswith("type ")
                if is_type_item:
                    tok = tok[5:].strip()
                local_id = tok.split(" as ", 1)[0].strip()
                exported_id = tok.split(" as ", 1)[1].strip() if " as " in tok else local_id
                if is_type_item or (local_id in imported_names and local_id not in local_declared):
                    reexports.add(exported_id)
        for m in _TS_EXPORT_DEFAULT_ID_RE.finditer(cleaned):
            dname = m.group("name")
            if dname in imported_names and dname not in local_declared:
                reexports.add(dname)
        return frozenset(reexports)

    if ext in _PY_EXTS:
        local_defs = {m.group("name") for m in _PY_TOP_DEF_RE.finditer(text)}
        imported_py: set[str] = set()
        for im in _PY_IMPORT_FROM_RE.finditer(text):
            body = im.group("body").strip().strip("()")
            for part in body.split(","):
                tok = part.strip()
                if not tok or tok == "*":
                    continue
                alias = tok.split(" as ", 1)[1].strip() if " as " in tok else tok
                if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", alias):
                    imported_py.add(alias)
        m_all = _PY_ALL_RE.search(text)
        if m_all is not None:
            for item in re.findall(r"""['"]([A-Za-z_][A-Za-z0-9_]*)['"]""", m_all.group("body")):
                if item in imported_py and item not in local_defs:
                    reexports.add(item)
        return frozenset(reexports)

    return frozenset()


def _is_pure_reexport_line(rel_path: str, source_lines: Optional[Sequence[str]], start_line: int) -> bool:
    """True when `start_line` begins a pure re-export or `export type` statement."""
    if not source_lines or start_line <= 0 or start_line > len(source_lines):
        return False
    ext = _file_ext(rel_path)
    idx = start_line - 1
    head = source_lines[idx].strip()
    if ext in _JS_EXTS:
        if re.match(r"^export\s+type\b", head):
            return True
        if re.match(r"^export\s+\*\s*(?:as\s+[A-Za-z_$][A-Za-z0-9_$]*\s+)?from\b", head):
            return True
        if re.match(r"^export\s*\{", head):
            stmt = "\n".join(source_lines[idx:min(len(source_lines), idx + 8)])
            if re.match(r"^\s*export\s*\{[^}]*\}\s*from\b", stmt, re.DOTALL):
                return True
    elif ext == ".rs":
        if re.match(r"^pub(?:\s*\([^)]*\))?\s+use\b", head):
            return True
    return False


def _extract_private_class_methods(rel_path: str, text: Optional[str]) -> frozenset[str]:
    """Extract `ClassName.method` names declared private/protected/internal across TS/JS and Python."""
    if text is None:
        return frozenset()
    ext = _file_ext(rel_path)
    priv: set[str] = set()

    if ext in _JS_EXTS:
        cleaned = _overlay_imports.strip_c_comments_preserve_lines(text)
        cleaned_lines = cleaned.splitlines()
        lines = text.splitlines()
        cls_re = re.compile(
            r"""^[ \t]*(?:export\s+)?(?:default\s+)?(?:declare\s+)?(?:abstract\s+)?class\s+(?P<name>[A-Za-z_$][A-Za-z0-9_$]*)""",
            re.MULTILINE,
        )
        # Match both single-line and multi-line method declarations + arrow-function private fields
        method_head_re = re.compile(
            r"""^[ \t]+(?P<mods>(?:(?:public|private|protected|static|readonly|override|abstract|async|get|set)\s+)*)"""
            r"""(?P<name>#?[A-Za-z_$][A-Za-z0-9_$]*)\s*(?:<[^>\n]*>)?\s*\(""",
            re.MULTILINE,
        )
        arrow_priv_re = re.compile(
            r"""^[ \t]+(?:(?:static|readonly|override)\s+)*(?:private|protected)\s+"""
            r"""(?:(?:static|readonly|override)\s+)*(?P<name>#?[A-Za-z_$][A-Za-z0-9_$]*)\s*(?::[^=\n]+)?=""",
            re.MULTILINE,
        )
        for m in cls_re.finditer(cleaned):
            cls_name = m.group("name")
            ln = cleaned.count("\n", 0, m.start()) + 1
            end_ln = _find_block_end_line(lines, ln, "js")
            if end_ln <= ln:
                continue
            body = "\n".join(cleaned_lines[ln:end_ln])
            for mm in method_head_re.finditer(body):
                mods = mm.group("mods") or ""
                mname = mm.group("name")
                if mname in _TS_NON_METHOD_KEYWORDS:
                    continue
                if re.search(r"\b(?:private|protected)\b", mods) or mname.startswith(("#", "_")):
                    priv.add(f"{cls_name}.{mname}")
            for am in arrow_priv_re.finditer(body):
                priv.add(f"{cls_name}.{am.group('name')}")
        return frozenset(priv)

    if ext in _PY_EXTS:
        lines = text.splitlines()
        for m in _PY_TOP_DEF_RE.finditer(text):
            if m.group("kind") != "class":
                continue
            cls_name = m.group("name")
            ln = text.count("\n", 0, m.start()) + 1
            end_ln = _find_block_end_line(lines, ln, "py")
            if end_ln <= ln:
                continue
            body = "\n".join(lines[ln:end_ln])
            for mm in re.finditer(r"^[ \t]+(?:async\s+)?def\s+(?P<name>_[A-Za-z0-9_]*)\s*\(", body, re.MULTILINE):
                mname = mm.group("name")
                if mname.startswith("__") and mname.endswith("__"):
                    continue
                priv.add(f"{cls_name}.{mname}")
        return frozenset(priv)

    return frozenset()


def _is_private_member_decl(source_lines: Optional[Sequence[str]], start_line: int, short_sym: str) -> bool:
    """True when a class method/property declaration is `private`, `protected`, JS `#private`, or `_internal`."""
    if short_sym.startswith("#"):
        return True
    if short_sym.startswith("_") and not (short_sym.startswith("__") and short_sym.endswith("__")):
        return True
    if not source_lines or start_line <= 0 or start_line > len(source_lines):
        return False
    # Check declaration line, 1 line above, and up to 4 lines below decorators (`@...` / `#[...]`)
    decl_line = source_lines[start_line - 1]
    if _PRIVATE_DECL_RE.match(decl_line):
        return True
    if start_line >= 2:
        prev = source_lines[start_line - 2].strip()
        if prev in ("private", "protected"):
            return True
    if decl_line.strip().startswith(("@", "#[", "[")):
        for down in range(start_line, min(len(source_lines), start_line + 5)):
            cand = source_lines[down]
            if _PRIVATE_DECL_RE.match(cand):
                return True
            stripped = cand.strip()
            if stripped and not stripped.startswith(("@", "#[", "[")):
                break
    return False


def _diff_touches_only_types(
    fpath: str,
    text: Optional[str],
    diff_ctx: Optional[_GitDiffContext],
    graph: _cgs.CodeGraph,
    nid: Optional[str],
) -> bool:
    """True when a TS/JS file's diff hunks touch ONLY type/interface declarations or comments/blanks."""
    if diff_ctx is None or text is None or _file_ext(fpath) not in _JS_EXTS:
        return False
    added_map = diff_ctx.added_lines.get(fpath, {})
    removed_list = diff_ctx.removed_lines.get(fpath, ())
    if not added_map and not removed_list:
        return False

    # Build type/interface line spans from both graph entities and on-disk TS interface/type declarations
    lines = text.splitlines()
    type_spans: list[tuple[int, int]] = []
    if nid is not None:
        lines_cache: dict[str, Optional[list[str]]] = {nid: lines}
        for ent in graph.entities.get(nid, ()):
            if ent.kind in ("ifc", "typ"):
                end_ln = _cgs.entity_end_line(graph, ent, lines_cache)
                type_spans.append((ent.line, max(ent.line, end_ln)))
    cleaned = _overlay_imports.strip_c_comments_preserve_lines(text)
    for m in _TS_TYPE_BLOCK_RE.finditer(cleaned):
        start_ln = cleaned.count("\n", 0, m.start()) + 1
        # Estimate end line (handles brace-delimited `interface`/`type = { ... }` and multi-line unions)
        end_ln = _find_block_end_line(lines, start_ln, "js")
        if end_ln == start_ln and "{" not in lines[start_ln - 1]:
            # Multi-line `type Foo = A | B;` ending with `;`
            for idx in range(start_ln - 1, min(len(lines), start_ln + 60)):
                if ";" in lines[idx]:
                    end_ln = idx + 1
                    break
        type_spans.append((start_ln, max(start_ln, end_ln)))

    if not type_spans:
        # Still check if every changed line is `import type` / `export type` / comment / blank
        pass

    def _in_type_span(ln: int) -> bool:
        return any(s <= ln <= e for s, e in type_spans)

    for ln, raw in added_map.items():
        stripped = raw.strip()
        if not stripped or stripped.startswith(("//", "/*", "*", "*/")):
            continue
        if _TS_TYPE_ONLY_LINE_RE.match(raw):
            continue
        if _in_type_span(ln):
            continue
        return False

    for approx_ln, raw in removed_list:
        stripped = raw.strip()
        if not stripped or stripped.startswith(("//", "/*", "*", "*/")):
            continue
        if _TS_TYPE_ONLY_LINE_RE.match(raw):
            continue
        if _in_type_span(approx_ln):
            continue
        # If the removed line itself looks like an interface/type declaration or property signature (`foo?: string;`)
        if re.match(r"^(?:export\s+)?(?:interface|type)\s+\w+", stripped) or re.match(
            r"^(?:readonly\s+)?[A-Za-z_$][A-Za-z0-9_$]*\??\s*:\s*[^=]+;?\s*$", stripped
        ):
            continue
        return False

    return True


def _fast_symbol_referencing_tests(
    graph: _cgs.CodeGraph,
    nid: str,
    symbol: str,
    nid_to_file: Mapping[str, str],
    test_files: frozenset[str],
) -> set[str]:
    """In-memory symbol-referencing test lookup (never triggers lazy `.uses.sexp` disk load)."""
    found: set[str] = set()
    target_key = f"{nid}::{symbol}"
    short = symbol.rsplit(".", 1)[-1]
    for candidate_name in (symbol, short):
        for edge in graph.edges_by_entity_name.get(candidate_name, ()):
            if edge.target == target_key or edge.target == f"{nid}::{short}":
                src_mod = edge.source.split("::", 1)[0]
                src_file = nid_to_file.get(src_mod)
                if src_file in test_files:
                    found.add(src_file)
    cached_up = getattr(graph, "_use_pairs", None)
    if cached_up is not None:
        for key in (target_key, f"{nid}::{short}"):
            for src_mod in cached_up.get(key, ()):
                src_file = nid_to_file.get(src_mod)
                if src_file in test_files:
                    found.add(src_file)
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


def _fast_file_has_symbol_level_test_info(
    graph: _cgs.CodeGraph,
    nid: str,
    file_tests: Sequence[str],
    file_to_nid: Mapping[str, str],
) -> bool:
    """In-memory check whether any test in `file_tests` carries explicit symbol routes into `nid`."""
    cached_nu = getattr(graph, "_names_used", None)
    for tf in file_tests:
        tnid = file_to_nid.get(tf)
        if not tnid:
            continue
        if cached_nu is not None and cached_nu.get((nid, tnid)):
            return True
        for edge in graph.edges_from.get(tnid, ()):
            tgt_mod = edge.target.split("::", 1)[0]
            if tgt_mod != nid:
                continue
            if "::" in edge.target or any(route.names for route in edge.names):
                return True
    return False


def _fast_effective_symbol_tests(
    graph: _cgs.CodeGraph,
    nid: str,
    symbol: str,
    file_tests: tuple[str, ...],
    nid_to_file: Mapping[str, str],
    test_files: frozenset[str],
    has_symbol_info: bool,
) -> tuple[str, ...]:
    sym_refs = sorted(_fast_symbol_referencing_tests(graph, nid, symbol, nid_to_file, test_files))
    if sym_refs:
        return tuple(sym_refs)
    if "." in symbol:
        owner = symbol.split(".", 1)[0]
        owner_refs = sorted(_fast_symbol_referencing_tests(graph, nid, owner, nid_to_file, test_files))
        if owner_refs:
            return tuple(owner_refs)
    if has_symbol_info:
        return ()
    return file_tests


def _extract_cov_meta_single(rel_path: str, text: str) -> dict[str, Any]:
    """Compute JSON-serializable coverage symbol metadata for one production file."""
    disk_exports = _extract_exported_symbols(rel_path, text, include_methods=True)
    priv_methods = sorted(_extract_private_class_methods(rel_path, text))
    reexp_names = sorted(_extract_reexported_symbol_names(rel_path, text))
    ext = _file_ext(rel_path)
    ts_has_exp = ext in _JS_EXTS and _inspections._ts_file_has_exports(text)

    lines = text.splitlines()
    reexp_lns: list[int] = []
    priv_decl_lns: list[int] = []
    for idx, raw_ln in enumerate(lines, start=1):
        stripped = raw_ln.lstrip()
        if not stripped:
            continue
        if (ext in _JS_EXTS and stripped.startswith("export")) or (ext == ".rs" and stripped.startswith("pub")):
            if _is_pure_reexport_line(rel_path, lines, idx):
                reexp_lns.append(idx)
        if _is_private_member_decl(lines, idx, "pub"):
            priv_decl_lns.append(idx)

    return {
        "exp": [[name, sdef.kind, sdef.line, sdef.end_line, sdef.is_public] for name, sdef in sorted(disk_exports.items())],
        "priv": priv_methods,
        "reexp": reexp_names,
        "ts_exp": ts_has_exp,
        "reexp_lns": reexp_lns,
        "priv_lns": priv_decl_lns,
    }


def _cov_meta_batch_worker(args: tuple[str, list[str]]) -> list[tuple[str, dict[str, Any]]]:
    """Top-level picklable worker for parallel per-file coverage symbol metadata extraction."""
    abs_root, rel_paths = args
    out: list[tuple[str, dict[str, Any]]] = []
    for rel_path in rel_paths:
        full = os.path.join(abs_root, rel_path)
        try:
            if os.path.getsize(full) > 2 * 1024 * 1024:
                continue
            with open(full, "r", encoding="utf-8", errors="replace") as handle:
                text = handle.read()
        except OSError:
            continue
        out.append((rel_path, _extract_cov_meta_single(rel_path, text)))
    return out


def _cov_fsyms_batch_worker(
    args: tuple[str, list[tuple[str, str, str, list[tuple[str, str, int, list[str]]]]]],
) -> list[tuple[str, list[list[Any]]]]:
    """Spawn-safe pure batch worker computing `_coverage._file_symbols`-equivalent spans."""
    abs_root, items = args
    out: list[tuple[str, list[list[Any]]]] = []
    for fpath, nid, lang, raw_ents in items:
        full = os.path.join(abs_root, fpath)
        try:
            with open(full, "r", encoding="utf-8", errors="replace") as fh:
                source_lines = fh.read().splitlines()
        except OSError:
            source_lines = None
        # Build a minimal stub graph carrying only this module's entities and language
        ent_objs = [
            _cgs.EntityFact(
                module=nid,
                name=ename,
                kind=ekind,
                line=eline,
                methods=tuple(emethods),
            )
            for ename, ekind, eline, emethods in raw_ents
        ]
        stub = _cgs.CodeGraph()
        stub.entities[nid] = ent_objs
        stub.nodes[nid] = _cgs.Node(nid=nid, lang=lang, purpose="")
        lines_cache: dict[str, Optional[list[str]]] = {nid: source_lines}
        computed = _coverage._file_symbols(stub, nid, fpath, lines_cache)
        out.append((fpath, [[s, q, k, sl, el] for s, q, k, sl, el in computed]))
    return out


def _evaluate_coverage_family(
    abs_root: str,
    graph: _cgs.CodeGraph,
    changed_prod_files: Sequence[str],
    diff_ctx: Optional[_GitDiffContext],
    report: Optional[_coverage.DynamicReport],
    surf_inventory: Optional[_surfaces.SurfaceInventory],
    nid_to_file: Mapping[str, str],
    file_to_nid: Mapping[str, str],
    rev_adj: Mapping[str, set[str]],
    fwd_adj: Mapping[str, set[str]],
    paired: Mapping[str, Sequence[str]],
    test_files: frozenset[str],
    all_files: frozenset[str],
    text_cache: dict[str, Optional[str]],
    base_cache: dict[str, Optional[str]],
    sym_cache: dict[str, frozenset[str]],
    *,
    depth: int,
    include_surfaces: bool,
    jobs: int = 1,
    gate_cache: Optional[Any] = None,
    single_blast_cache: Optional[dict[str, tuple[dict[str, _ImpactNode], dict[str, tuple[str, int]]]]] = None,
    barrel_check_cache: Optional[dict[tuple[str, str, str], bool]] = None,
    barrel_names_cache: Optional[dict[tuple[str, str, str], tuple[bool, set[str]]]] = None,
    ident_set_cache: Optional[dict[str, Optional[frozenset[str]]]] = None,
    need_unlimited_blast: bool = False,
) -> tuple[list[QualityGateFinding], Optional[float], Optional[float], int, int]:
    findings: list[QualityGateFinding] = []
    lines_cache: dict[str, Optional[list[str]]] = {}
    cleaned_test_cache: dict[str, str] = {}
    test_ident_cache: dict[str, frozenset[str]] = {}
    has_report = report is not None
    stem_index = _build_stem_test_index(test_files)

    # Pre-load per-file coverage metadata (from SHA-256 GateCache or parallel ProcessPoolExecutor)
    non_barrel_prod = sorted(f for f in changed_prod_files if not _is_barrel_file(f))
    cov_meta_by_file: dict[str, dict[str, Any]] = {}
    uncached_cov_files: list[str] = []
    sha_by_file: dict[str, Optional[str]] = {}
    for fpath in non_barrel_prod:
        if gate_cache is not None and gate_cache.enabled:
            sha = gate_cache.file_sha256(fpath)
            sha_by_file[fpath] = sha
            cached_meta = gate_cache.get_section(fpath, sha, "cov_meta_v2")
            if isinstance(cached_meta, dict) and "exp" in cached_meta:
                cov_meta_by_file[fpath] = cached_meta
                continue
        uncached_cov_files.append(fpath)

    if uncached_cov_files:
        ran_parallel = False
        if jobs > 1 and len(uncached_cov_files) >= 64:
            chunk_count = min(len(uncached_cov_files), jobs * 2)
            chunk_size = max(1, (len(uncached_cov_files) + chunk_count - 1) // chunk_count)
            batches = [
                (abs_root, uncached_cov_files[i : i + chunk_size])
                for i in range(0, len(uncached_cov_files), chunk_size)
            ]
            try:
                mapped_cm = (
                    gate_cache.map_batches(_cov_meta_batch_worker, batches, jobs)
                    if gate_cache is not None and hasattr(gate_cache, "map_batches")
                    else None
                )
                if mapped_cm is None:
                    with _gate_cache.make_process_pool(jobs) as pool:
                        mapped_cm = list(pool.map(_cov_meta_batch_worker, batches))
                for batch_res in mapped_cm:
                    for fp_rel, meta in batch_res:
                        cov_meta_by_file[fp_rel] = meta
                        if gate_cache is not None and gate_cache.enabled:
                            gate_cache.put_section(fp_rel, sha_by_file.get(fp_rel), "cov_meta_v2", meta)
                ran_parallel = True
            except (OSError, RuntimeError, PermissionError):
                ran_parallel = False

        if not ran_parallel:
            for fpath in uncached_cov_files:
                text = _read_disk_text(abs_root, fpath, text_cache)
                if text is not None:
                    meta = _extract_cov_meta_single(fpath, text)
                    cov_meta_by_file[fpath] = meta
                    if gate_cache is not None and gate_cache.enabled:
                        gate_cache.put_section(fpath, sha_by_file.get(fpath), "cov_meta_v2", meta)

    # Seed sym_cache from already-computed cov_meta so barrel checks don't re-parse files
    for fpath, meta in cov_meta_by_file.items():
        if fpath not in sym_cache:
            syms: set[str] = {row[0] for row in meta["exp"] if "." not in row[0]}
            nid_s = file_to_nid.get(fpath)
            if nid_s is not None:
                syms.update(graph.exports.get(nid_s, ()))
                for ent in graph.entities.get(nid_s, ()):
                    syms.add(ent.name)
            sym_cache[fpath] = frozenset(syms)

    # Pre-populate per-file `_coverage._file_symbols` via cache or POSIX fork pool
    fsyms_by_file: dict[str, list[list[Any]]] = {}
    fsyms_key_by_file: dict[str, str] = {}
    uncached_fsyms: list[tuple[str, str]] = []
    for fpath in non_barrel_prod:
        nid = file_to_nid.get(fpath)
        if nid is None:
            continue
        g_ents = graph.entities.get(nid, ())
        if not g_ents:
            continue
        if gate_cache is not None and sha_by_file.get(fpath):
            ent_sig = _gate_cache.config_digest(
                [[e.name, e.kind, e.line, list(e.methods)] for e in g_ents]
            )
            fkey = f"cov_fsyms:{ent_sig}"
            fsyms_key_by_file[fpath] = fkey
            raw_fs = gate_cache.get_section(fpath, sha_by_file[fpath], fkey)
            if isinstance(raw_fs, list):
                fsyms_by_file[fpath] = raw_fs
                continue
        uncached_fsyms.append((fpath, nid))

    if uncached_fsyms and jobs > 1 and len(uncached_fsyms) >= 64:
        try:
            fs_payloads = [
                (
                    fpath,
                    nid,
                    graph.module_lang(nid),
                    [(e.name, e.kind, e.line, list(e.methods)) for e in graph.entities.get(nid, ())],
                )
                for fpath, nid in uncached_fsyms
            ]
            chunk_count = min(len(fs_payloads), jobs * 2)
            chunk_size = max(1, (len(fs_payloads) + chunk_count - 1) // chunk_count)
            fs_batches = [
                (abs_root, fs_payloads[i : i + chunk_size])
                for i in range(0, len(fs_payloads), chunk_size)
            ]
            mapped_fs = (
                gate_cache.map_batches(_cov_fsyms_batch_worker, fs_batches, jobs)
                if gate_cache is not None and hasattr(gate_cache, "map_batches")
                else None
            )
            if mapped_fs is None:
                with _gate_cache.make_process_pool(jobs) as pool:
                    mapped_fs = list(pool.map(_cov_fsyms_batch_worker, fs_batches))
            for batch_res in mapped_fs:
                for fp_rel, rows in batch_res:
                    fsyms_by_file[fp_rel] = rows
                    if gate_cache is not None and fsyms_key_by_file.get(fp_rel) and sha_by_file.get(fp_rel):
                        gate_cache.put_section(fp_rel, sha_by_file[fp_rel], fsyms_key_by_file[fp_rel], rows)
        except (OSError, RuntimeError, PermissionError):
            pass

    # ---- COV001: Changed/added public symbols with 0 covering tests / 0 dynamic hits ----
    checked_symbols = 0
    covered_symbols = 0
    blast_depth = 0 if need_unlimited_blast else 4

    for fpath in non_barrel_prod:
        meta = cov_meta_by_file.get(fpath)
        if meta is not None:
            disk_exports: dict[str, _SymbolDef] = {
                row[0]: _SymbolDef(
                    name=row[0],
                    kind=row[1],
                    line=int(row[2]),
                    end_line=int(row[3]),
                    is_public=bool(row[4]) if len(row) > 4 else True,
                )
                for row in meta["exp"]
            }
            private_class_methods: frozenset[str] = frozenset(meta["priv"])
            reexported_names: frozenset[str] = frozenset(meta["reexp"])
            ts_has_exports = bool(meta["ts_exp"])
            reexp_lns_set: frozenset[int] = frozenset(meta["reexp_lns"])
            priv_lns_set: frozenset[int] = frozenset(meta["priv_lns"])
            source_lines_for_file: Optional[list[str]] = None
        else:
            text = _read_disk_text(abs_root, fpath, text_cache)
            disk_exports = _extract_exported_symbols(fpath, text, include_methods=True) if text is not None else {}
            source_lines_for_file = text.splitlines() if text is not None else None
            private_class_methods = _extract_private_class_methods(fpath, text)
            reexported_names = _extract_reexported_symbol_names(fpath, text)
            ts_has_exports = (
                _file_ext(fpath) in _JS_EXTS and text is not None and _inspections._ts_file_has_exports(text)
            )
            reexp_lns_set = frozenset()
            priv_lns_set = frozenset()

        nid = file_to_nid.get(fpath)

        # Extract pre-diff symbols to identify brand-new functions/methods/getters in the diff
        before_sym_names: Optional[set[str]] = None
        if diff_ctx is not None:
            if fpath in diff_ctx.added_files:
                before_sym_names = set()
            else:
                btxt = _git_show_file(abs_root, diff_ctx.diff_ref, fpath, base_cache)
                if btxt is not None:
                    before_sym_names = set(_extract_exported_symbols(fpath, btxt, include_methods=True).keys())

        # Build merged symbol list (graph entities + on-disk exports/methods, preferring fresh on-disk spans)
        sym_entries: dict[str, tuple[str, str, int, int]] = {}  # name -> (qual, kind, line, end_line)
        if nid is not None:
            g_ents = graph.entities.get(nid, ())
            if g_ents:
                fsyms_cached = fsyms_by_file.get(fpath)
                if fsyms_cached is not None:
                    for row in fsyms_cached:
                        sym_entries[row[0]] = (row[1], row[2], int(row[3]), int(row[4]))
                else:
                    computed_fs = _coverage._file_symbols(graph, nid, fpath, lines_cache)
                    for sname, qual, skind, s_ln, e_ln in computed_fs:
                        sym_entries[sname] = (qual, skind, s_ln, e_ln)
                    if gate_cache is not None and fsyms_key_by_file.get(fpath) and sha_by_file.get(fpath):
                        gate_cache.put_section(
                            fpath,
                            sha_by_file[fpath],
                            fsyms_key_by_file[fpath],
                            [[s, q, k, sl, el] for s, q, k, sl, el in computed_fs],
                        )
        for sname, sdef in disk_exports.items():
            qual = f"{nid}::{sname}" if nid else f"{fpath}::{sname}"
            if sname not in sym_entries:
                sym_entries[sname] = (qual, sdef.kind, sdef.line, sdef.end_line)
            else:
                prev_q, prev_k, _pl, _pe = sym_entries[sname]
                sym_entries[sname] = (prev_q, prev_k, sdef.line, sdef.end_line)

        changed_lns: Optional[set[int]] = None
        if diff_ctx is not None and fpath not in diff_ctx.added_files:
            changed_lns = set(diff_ctx.added_lines.get(fpath, {}).keys())
            for r_ln, _ in diff_ctx.removed_lines.get(fpath, ()):
                changed_lns.add(r_ln)

        # Compute barrel-filtered covering tests for fpath once (sharing BFS with RISK001 when enabled)
        if single_blast_cache is not None and fpath in single_blast_cache:
            _prod_imp, raw_thits = single_blast_cache[fpath]
        else:
            _prod_imp, raw_thits = _compute_filtered_blast_radius(
                [fpath], rev_adj, fwd_adj, paired, test_files, graph, file_to_nid,
                abs_root, text_cache, sym_cache, max_depth=blast_depth,
                barrel_check_cache=barrel_check_cache,
                barrel_names_cache=barrel_names_cache,
                ident_set_cache=ident_set_cache,
            )
            if single_blast_cache is not None and blast_depth == 0:
                single_blast_cache[fpath] = (_prod_imp, raw_thits)
        filtered_thits = {tf: v for tf, v in raw_thits.items() if v[1] <= 4} if blast_depth == 0 else raw_thits
        file_tests = tuple(sorted(filtered_thits, key=lambda tf: (filtered_thits[tf][1], tf)))

        # Also include stem-matched tests (O(1) via precomputed stem_index!)
        stem_low = fpath.rsplit("/", 1)[-1].rsplit(".", 1)[0].lower()
        stem_tests = stem_index.get(stem_low, ())
        candidate_sym_tests = tuple(dict.fromkeys((*file_tests, *stem_tests)))

        has_sym_info = (
            _fast_file_has_symbol_level_test_info(graph, nid, file_tests, file_to_nid)
            if nid is not None else False
        )
        suggested_test = _suggest_test_file(fpath, test_files, stem_index=stem_index)

        non_runtime_owners: frozenset[str] = frozenset(
            {e.name for e in (graph.entities.get(nid, ()) if nid is not None else ()) if e.kind in ("ifc", "typ")}
            | {k for k, v in disk_exports.items() if v.kind in ("ifc", "typ")}
        )

        def _check_priv_decl(ln: int, short_name: str) -> bool:
            if short_name.startswith("#"):
                return True
            if short_name.startswith("_") and not (short_name.startswith("__") and short_name.endswith("__")):
                return True
            if meta is not None:
                return ln in priv_lns_set
            return _is_private_member_decl(source_lines_for_file, ln, short_name)

        def _check_pure_reexp(ln: int) -> bool:
            if meta is not None:
                return ln in reexp_lns_set
            return _is_pure_reexport_line(fpath, source_lines_for_file, ln)

        # Precompute classes/files with at least one covered public method so changed private/internal
        # class methods can be credited as covered when a public entry point in the same class/file is tested.
        covered_public_owners: set[str] = set()
        file_has_covered_public = False
        if file_tests or has_report or candidate_sym_tests:
            for psym, (pqual, pkind, ps_ln, pe_ln) in sym_entries.items():
                pshort = psym.rsplit(".", 1)[-1]
                if psym in private_class_methods or _check_priv_decl(ps_ln, pshort):
                    continue
                if psym in reexported_names or _check_pure_reexp(ps_ln):
                    continue
                if not _is_public_testable_symbol(
                    fpath, psym, pkind, graph, nid, disk_exports,
                    non_runtime_owners=non_runtime_owners, ts_has_exports=ts_has_exports,
                ):
                    continue
                if has_report:
                    pspan = _coverage._span_coverage(psym, pqual, pkind, fpath, ps_ln, pe_ln, report)
                    pub_cov = (pspan.hit_lines > 0) if pspan.executable_lines > 0 else bool(file_tests)
                else:
                    if nid is not None:
                        pub_tests = _fast_effective_symbol_tests(
                            graph, nid, psym, file_tests, nid_to_file, test_files, has_sym_info
                        )
                    else:
                        pub_tests = file_tests
                    pub_cov = bool(pub_tests) or any(
                        _test_file_references_symbol(
                            abs_root, tf, pshort, text_cache, cleaned_test_cache,
                            ident_cache=test_ident_cache, gate_cache=gate_cache,
                        )
                        for tf in candidate_sym_tests
                    )
                if pub_cov:
                    file_has_covered_public = True
                    if "." in psym:
                        covered_public_owners.add(psym.split(".", 1)[0])
                    elif pkind == "cls":
                        covered_public_owners.add(psym)

        for sname, (qual, skind, s_ln, e_ln) in sorted(sym_entries.items(), key=lambda kv: (kv[1][2], kv[0])):
            short_sym = sname.rsplit(".", 1)[-1]
            # Skip pure re-exports (`export { Foo } from ...`, `export type { ... }`, `pub use ...`, Python `__all__` re-exports)
            if sname in reexported_names or _check_pure_reexp(s_ln):
                continue
            is_priv = sname in private_class_methods or _check_priv_decl(s_ln, short_sym)
            if is_priv:
                if changed_lns is None or (changed_lns and any(s_ln <= ln <= e_ln for ln in changed_lns)):
                    owner_cls = sname.split(".", 1)[0] if "." in sname else ""
                    if (owner_cls and owner_cls in covered_public_owners) or file_has_covered_public:
                        checked_symbols += 1
                        covered_symbols += 1
                continue
            if not _is_public_testable_symbol(
                fpath, sname, skind, graph, nid, disk_exports,
                non_runtime_owners=non_runtime_owners, ts_has_exports=ts_has_exports,
            ):
                continue
            if changed_lns is not None and changed_lns:
                if not any(s_ln <= ln <= e_ln for ln in changed_lns):
                    continue
            elif changed_lns is not None and not changed_lns:
                continue

            checked_symbols += 1
            is_newly_added = (
                before_sym_names is not None
                and sname not in before_sym_names
                and short_sym not in before_sym_names
                and skind in ("fn", "method", "const")
            )

            if is_newly_added and not has_report:
                # Newly added function/method/getter: require at least one covering test to
                # explicitly reference `short_sym` (do not inherit class/file-level coverage).
                graph_refs = (
                    _fast_symbol_referencing_tests(graph, nid, sname, nid_to_file, test_files)
                    if nid is not None else set()
                )
                text_refs = [
                    tf for tf in candidate_sym_tests
                    if _test_file_references_symbol(
                        abs_root, tf, short_sym, text_cache, cleaned_test_cache,
                        ident_cache=test_ident_cache, gate_cache=gate_cache,
                    )
                ]
                covering = tuple(sorted(graph_refs | set(text_refs)))
            else:
                if nid is not None:
                    covering = _fast_effective_symbol_tests(
                        graph, nid, sname, file_tests, nid_to_file, test_files, has_sym_info
                    )
                else:
                    covering = file_tests

                # Include newly added on-disk tests (not yet in graph index) that directly mention `sname`
                if not covering and candidate_sym_tests:
                    new_cov = [
                        tf for tf in candidate_sym_tests
                        if tf not in file_to_nid
                        and _test_file_references_symbol(
                            abs_root, tf, short_sym, text_cache, cleaned_test_cache,
                            ident_cache=test_ident_cache, gate_cache=gate_cache,
                        )
                    ]
                    if new_cov:
                        covering = tuple(sorted(new_cov))

            span = _coverage._span_coverage(sname, qual, skind, fpath, s_ln, e_ln, report)
            if has_report:
                is_covered = (span.hit_lines > 0) if span.executable_lines > 0 else (len(covering) > 0)
            else:
                is_covered = len(covering) > 0

            if is_covered:
                covered_symbols += 1
                continue

            fp = make_fingerprint("COV001", "coverage", fpath, sname, "uncovered-symbol")
            basis = "dynamic-coverage" if (has_report and span.executable_lines > 0) else "static-graph"
            reason = (
                f"0/{span.executable_lines} executable lines hit in dynamic report"
                if (has_report and span.executable_lines > 0)
                else "0 covering tests in code graph"
            )
            findings.append(QualityGateFinding(
                rule_id="COV001",
                family="coverage",
                severity="warning",
                file=fpath,
                line=max(1, s_ln),
                end_line=max(1, e_ln),
                symbol=sname,
                message=f"Changed public symbol '{sname}' in '{fpath}' has {reason}",
                hint=f"Add unit tests for '{sname}' (suggested: {suggested_test})",
                fingerprint=fp,
                metadata={
                    "basis": basis,
                    "kind": skind,
                    "covering_tests": len(covering),
                    "executable_lines": span.executable_lines,
                    "hit_lines": span.hit_lines,
                    "suggested_test": suggested_test,
                },
            ))

    diff_sym_cov: Optional[float] = (
        round(covered_symbols / checked_symbols, 4) if checked_symbols > 0 else None
    )

    # ---- COV002: Barrel-filtered blast radius callers & 3-surface consumers ----
    # Filter out barrel files & pure type-only files from COV002 blast-radius seeds so editing
    # `index.ts` (to re-export a new sibling) or `interface.ts` (adding TS types) never fans out
    # to unrelated consumers!
    cov2_seeds: list[str] = []
    for pf in changed_prod_files:
        if _is_barrel_file(pf) or _is_support_or_mock_file(pf):
            continue
        pnid = file_to_nid.get(pf)
        pents = graph.entities.get(pnid, ()) if pnid is not None else ()
        if pents and all(e.kind in ("ifc", "typ") for e in pents):
            continue
        meta_pf = cov_meta_by_file.get(pf)
        if diff_ctx is None and meta_pf is not None:
            if not pents:
                exp_rows = meta_pf.get("exp", ())
                if exp_rows and all(r[1] in ("ifc", "typ") for r in exp_rows):
                    continue
        else:
            ptxt = _read_disk_text(abs_root, pf, text_cache)
            if not pents and ptxt is not None:
                pexp = _extract_exported_symbols(pf, ptxt)
                if pexp and all(v.kind in ("ifc", "typ") for v in pexp.values()):
                    continue
            # Skip TS/JS files whose diff hunks ONLY modify type/interface declarations (0 runtime edits)
            if _diff_touches_only_types(pf, ptxt, diff_ctx, graph, pnid):
                continue
        cov2_seeds.append(pf)

    prod_impact, _test_hits = _compute_filtered_blast_radius(
        cov2_seeds,
        rev_adj,
        fwd_adj,
        paired,
        test_files,
        graph,
        file_to_nid,
        abs_root,
        text_cache,
        sym_cache,
        max_depth=max(1, depth),
        barrel_check_cache=barrel_check_cache,
        barrel_names_cache=barrel_names_cache,
        ident_set_cache=ident_set_cache,
    )

    blast_direct = sum(1 for node in prod_impact.values() if node.distance == 1)
    blast_transitive = len(prod_impact)

    # Augment impact surface with 3-surface consumers (frontend callers of edited routes,
    # query files of edited schema definitions) when include_surfaces=True.
    surface_consumers: dict[str, _ImpactNode] = {}
    if include_surfaces and surf_inventory is not None and changed_prod_files:
        changed_set = set(changed_prod_files)
        # Backend routes in changed files -> matching frontend calls
        for route in surf_inventory.backend_api:
            if route.file not in changed_set:
                continue
            for call in surf_inventory.frontend_api:
                if call.file in changed_set or call.file in test_files or _is_test_file(call.file):
                    continue
                if _surfaces._route_matches_call(route, call) and call.file not in surface_consumers:
                    surface_consumers[call.file] = _ImpactNode(
                        file=call.file,
                        distance=1,
                        via=f"{route.method} {route.path}",
                        source=route.file,
                        kind="frontend-api",
                    )
        # Data-access definitions in changed files -> matching query files
        edited_targets: dict[str, str] = {}
        for d in surf_inventory.data_access:
            if d.role == "definition" and d.file in changed_set:
                edited_targets.setdefault(d.target, d.file)
        if edited_targets:
            for qd in surf_inventory.data_access:
                if qd.role != "query" or qd.file in changed_set or qd.file in test_files or _is_test_file(qd.file):
                    continue
                if qd.target in edited_targets and qd.file not in surface_consumers:
                    surface_consumers[qd.file] = _ImpactNode(
                        file=qd.file,
                        distance=1,
                        via=qd.target,
                        source=edited_targets[qd.target],
                        kind="data-access",
                    )

    combined_impact: dict[str, _ImpactNode] = dict(prod_impact)
    for sf_file, snode in surface_consumers.items():
        if sf_file not in combined_impact:
            combined_impact[sf_file] = snode

    checked_impact = 0
    covered_impact = 0

    for cfile in sorted(combined_impact):
        inode = combined_impact[cfile]
        if _is_barrel_file(cfile) or _is_support_or_mock_file(cfile):
            continue
        # Skip pure type-definition files (zero runtime entities)
        cnid = file_to_nid.get(cfile)
        if cnid is not None:
            ents = graph.entities.get(cnid, ())
            if ents and all(e.kind in ("ifc", "typ") for e in ents):
                continue

        checked_impact += 1
        cspan = _coverage._span_coverage(cfile, cnid or cfile, "file", cfile, 0, 0, report)
        if has_report and cspan.executable_lines > 0:
            is_cov = cspan.hit_lines > 0
        else:
            is_cov = _has_any_covering_test(
                cfile, rev_adj, fwd_adj, paired, test_files, graph, file_to_nid, abs_root, text_cache, sym_cache
            )

        if is_cov:
            covered_impact += 1
            continue

        sugg = _suggest_test_file(cfile, test_files)
        if inode.kind == "direct-caller":
            rel_desc = f"Direct caller of '{inode.source}'"
        elif inode.kind == "transitive-caller":
            rel_desc = f"Transitive caller (depth {inode.distance}) of '{inode.source}' via '{inode.via}'"
        elif inode.kind == "frontend-api":
            rel_desc = f"Frontend API consumer of '{inode.via}' (from '{inode.source}')"
        else:
            rel_desc = f"Data-access consumer of '{inode.via}' (from '{inode.source}')"

        fp = make_fingerprint("COV002", "coverage", cfile, "", f"{inode.kind}:{inode.source}")
        findings.append(QualityGateFinding(
            rule_id="COV002",
            family="coverage",
            severity="warning",
            file=cfile,
            line=1,
            end_line=1,
            symbol="",
            message=f"{rel_desc} on impact surface has 0 covering tests",
            hint=f"Add integration or unit test coverage for '{cfile}' (suggested: {sugg})",
            fingerprint=fp,
            metadata={
                "impact_kind": inode.kind,
                "source_file": inode.source,
                "distance": inode.distance,
                "via": inode.via,
                "suggested_test": sugg,
            },
        ))

    impact_cov: Optional[float] = (
        round(covered_impact / checked_impact, 4) if checked_impact > 0 else None
    )

    # ---- COV003: High-signal direct/stem-matched affected tests missing from dynamic report ----
    if report is not None and changed_prod_files:
        # Collect executed test contexts across the entire dynamic report
        executed_context_tests: set[str] = set()
        report_has_contexts = False
        for fcov in report.files.values():
            for clist in fcov.contexts.values():
                if clist:
                    report_has_contexts = True
                    for ctx in clist:
                        tfile = _coverage._context_to_test_file(ctx, abs_root, test_files, all_files)
                        if tfile:
                            executed_context_tests.add(tfile)

        # Collect high-signal tests: direct (depth 1) static tests + stem-matched tests for changed prod files
        high_signal: dict[str, set[str]] = defaultdict(set)  # test_file -> changed prod files it targets
        for pf in changed_prod_files:
            if _is_barrel_file(pf):
                continue
            _p, direct_tests = _compute_filtered_blast_radius(
                [pf], rev_adj, fwd_adj, paired, test_files, graph, file_to_nid, abs_root, text_cache, sym_cache,
                max_depth=1,
            )
            for tf, (_s, dist) in direct_tests.items():
                if dist == 1:
                    high_signal[tf].add(pf)
            stem = pf.rsplit("/", 1)[-1].rsplit(".", 1)[0].lower()
            for tf in test_files:
                if _test_matches_stem(tf, stem):
                    high_signal[tf].add(pf)

        for tf in sorted(high_signal):
            target_prods = sorted(high_signal[tf])
            missing_exec = False
            if report_has_contexts:
                missing_exec = tf not in executed_context_tests
            else:
                # Without per-test contexts: check if test file itself has 0 hits in report,
                # OR if ALL target changed prod files have 0 hits (or are absent) in the dynamic report.
                if tf in report.files:
                    tf_hits = sum(1 for h in report.files[tf].lines.values() if h > 0)
                    if tf_hits == 0:
                        missing_exec = True
                else:
                    any_prod_hit = any(
                        pf in report.files and any(h > 0 for h in report.files[pf].lines.values())
                        for pf in target_prods
                    )
                    if not any_prod_hit:
                        missing_exec = True

            if missing_exec:
                prod_preview = ", ".join(target_prods[:3])
                fp = make_fingerprint("COV003", "coverage", tf, "", f"unexecuted:{prod_preview}")
                findings.append(QualityGateFinding(
                    rule_id="COV003",
                    family="coverage",
                    severity="warning",
                    file=tf,
                    line=1,
                    end_line=1,
                    symbol="",
                    message=(
                        f"Affected high-signal test '{tf}' (covering {prod_preview}) "
                        f"was not executed in dynamic coverage report ({report.format})"
                    ),
                    hint=f"Run '{tf}' in CI and include its coverage in --from report.",
                    fingerprint=fp,
                    metadata={
                        "target_files": target_prods,
                        "report_format": report.format,
                        "has_contexts": report_has_contexts,
                    },
                ))

    return findings, diff_sym_cov, impact_cov, blast_direct, blast_transitive


# ---------------------------------------------------------------------------
# Family 4: `wiring` (INSP001, INSP002, INSP004)
# ---------------------------------------------------------------------------

_ROUTE_FILE_TOKEN_RE = re.compile(
    r"(?:^|/)(?:routes?|routers?|controllers?|handlers?|endpoints?)(?:/|[._-]|$)",
    re.IGNORECASE,
)
_AUTO_DISCOVERED_ROUTE_RE = re.compile(
    r"(?:^|/)(?:app/(?:api(?:/.*)?/)?route|pages/api/.*|server/api/.*|\+server)\.(?:ts|tsx|js|jsx|mjs|cjs)$",
    re.IGNORECASE,
)


def _evaluate_wiring_family(
    abs_root: str,
    graph: _cgs.CodeGraph,
    all_known_files: Sequence[str],
    edges: Sequence[_overlay_imports.GraphEdge],
    changed_prod_files: Sequence[str],
    diff_ctx: Optional[_GitDiffContext],
    surf_inventory: Optional[_surfaces.SurfaceInventory],
    file_to_nid: Mapping[str, str],
    nid_to_file: Mapping[str, str],
    rev_adj: Mapping[str, set[str]],
    test_files: frozenset[str],
    text_cache: dict[str, Optional[str]],
    base_cache: dict[str, Optional[str]],
    scoped_files: Optional[list[str]],
) -> list[QualityGateFinding]:
    findings: list[QualityGateFinding] = []

    # 4a. INSP001: Barrel export drift via inspections.inspect_barrel_exports
    barrel_findings = _inspections.inspect_barrel_exports(
        all_known_files,
        edges,
        target_files=scoped_files,
        read_text=lambda rel: _read_disk_text(abs_root, rel, text_cache),
    )
    diff_changed_set = set(diff_ctx.changed_files) if diff_ctx is not None else None
    for bf in barrel_findings:
        # In --diff mode, only flag siblings actually added/modified in the diff (do not report
        # pre-existing untouched siblings just because a barrel `index.ts` was touched in the PR).
        if diff_changed_set is not None and bf.file not in diff_changed_set:
            continue
        fp = make_fingerprint("INSP001", "wiring", bf.file, "", bf.barrel)
        findings.append(QualityGateFinding(
            rule_id="INSP001",
            family="wiring",
            severity=bf.severity,
            file=bf.file,
            line=1,
            end_line=1,
            symbol="",
            message=bf.message,
            hint=bf.hint,
            fingerprint=fp,
            metadata={
                "barrel": bf.barrel,
                "directory": bf.directory,
                "language": bf.language,
                "coverage": bf.coverage,
                "total_siblings": bf.total_siblings,
            },
        ))

    # Build quick map of routes per file from surf_inventory
    routes_by_file: dict[str, list[_surfaces.BackendRoute]] = defaultdict(list)
    if surf_inventory is not None:
        for r in surf_inventory.backend_api:
            routes_by_file[r.file].append(r)

    # 4b. INSP004: Newly added route/handler/controller with 0 incoming production graph edges
    route_candidate_files = (
        sorted(f for f in changed_prod_files if diff_ctx is None or f in diff_ctx.added_files or f in routes_by_file)
    )
    flagged_unreachable_route_files: set[str] = set()
    for fpath in route_candidate_files:
        base_low = fpath.rsplit("/", 1)[-1].lower()
        if base_low in _ENTRYPOINT_BASENAMES or _AUTO_DISCOVERED_ROUTE_RE.search(fpath):
            continue
        is_route_file = bool(routes_by_file.get(fpath)) or bool(_ROUTE_FILE_TOKEN_RE.search(fpath))
        if not is_route_file:
            continue
        # Only check newly added files (or files that newly added routes in the diff)
        if diff_ctx is not None and fpath not in diff_ctx.added_files:
            added_lns = set(diff_ctx.added_lines.get(fpath, {}).keys())
            has_new_route = any(r.line in added_lns for r in routes_by_file.get(fpath, ()))
            if not has_new_route:
                continue

        # Check non-test production importers
        prod_importers = [dep for dep in rev_adj.get(fpath, ()) if dep not in test_files and not _is_test_file(dep)]
        if not prod_importers:
            flagged_unreachable_route_files.add(fpath)
            first_line = routes_by_file[fpath][0].line if routes_by_file.get(fpath) else 1
            fp = make_fingerprint("INSP004", "wiring", fpath, "", "unreachable-route")
            findings.append(QualityGateFinding(
                rule_id="INSP004",
                family="wiring",
                severity="warning",
                file=fpath,
                line=max(1, first_line),
                end_line=max(1, first_line),
                symbol="",
                message=f"Newly added route/handler module '{fpath}' has 0 incoming production importers (unreachable)",
                hint=f"Wire/mount '{fpath}' into your application router or entrypoint.",
                fingerprint=fp,
                metadata={
                    "route_count": len(routes_by_file.get(fpath, ())),
                },
            ))

    # 4c. INSP002: Newly added exported symbol in diff with 0 callers and 0 re-exports
    if diff_ctx is not None:
        other_changed_texts: dict[str, str] = {}
        for cf in diff_ctx.changed_files:
            t = _read_disk_text(abs_root, cf, text_cache)
            if t is not None:
                other_changed_texts[cf] = t

        for fpath in sorted(changed_prod_files):
            base_low = fpath.rsplit("/", 1)[-1].lower()
            if base_low in _ENTRYPOINT_BASENAMES or _is_barrel_file(fpath):
                continue
            if fpath in flagged_unreachable_route_files:
                continue
            after_text = _read_disk_text(abs_root, fpath, text_cache)
            if after_text is None:
                continue
            after_syms = _extract_exported_symbols(fpath, after_text)
            if not after_syms:
                continue
            if fpath in diff_ctx.added_files:
                before_syms: dict[str, _SymbolDef] = {}
            else:
                before_text = _git_show_file(abs_root, diff_ctx.diff_ref, fpath, base_cache)
                before_syms = _extract_exported_symbols(fpath, before_text) if before_text is not None else {}

            newly_added = sorted(set(after_syms) - set(before_syms))
            if not newly_added:
                continue

            # Check if a sibling barrel re-exports this file with `export *`
            folder = fpath.rpartition("/")[0]
            stem = fpath.rsplit("/", 1)[-1].rsplit(".", 1)[0]
            barrel_wildcard_reexported = False
            for bname in _BARREL_BASENAMES:
                bpath = f"{folder}/{bname}" if folder else bname
                btext = _read_disk_text(abs_root, bpath, text_cache)
                if btext is not None and (
                    re.search(rf"export\s+\*\s+from\s+['\"]\./{re.escape(stem)}(?:\.[A-Za-z]+)?['\"]", btext)
                    or re.search(rf"pub\s+use\s+(?:self::)?{re.escape(stem)}::\*", btext)
                ):
                    barrel_wildcard_reexported = True
                    break

            for sym in newly_added:
                sdef = after_syms[sym]
                if sdef.kind in ("ifc", "typ"):
                    continue
                if barrel_wildcard_reexported:
                    continue
                # Check graph callers + active on-disk references (including barrel re-exports & sibling changed files)
                callers = _active_callers_of_symbol(
                    graph, fpath, sym, file_to_nid, nid_to_file, rev_adj, abs_root, text_cache
                )
                if callers:
                    continue
                # Also check all other files touched in this PR (in case caller was added in the same diff before graph rebuild)
                sym_pat = re.compile(rf"(?<![\w$]){re.escape(sym)}(?![\w$])")
                used_in_diff = any(
                    cf != fpath and sym_pat.search(ctext)
                    for cf, ctext in other_changed_texts.items()
                )
                if used_in_diff:
                    continue
                # Also check same-directory barrel text on disk
                used_in_barrel = False
                for bname in _BARREL_BASENAMES:
                    bpath = f"{folder}/{bname}" if folder else bname
                    btext = _read_disk_text(abs_root, bpath, text_cache)
                    if btext is not None and sym_pat.search(btext):
                        used_in_barrel = True
                        break
                if used_in_barrel:
                    continue

                fp = make_fingerprint("INSP002", "wiring", fpath, sym, "orphan-export")
                findings.append(QualityGateFinding(
                    rule_id="INSP002",
                    family="wiring",
                    severity="warning",
                    file=fpath,
                    line=max(1, sdef.line),
                    end_line=max(1, sdef.end_line),
                    symbol=sym,
                    message=f"Newly added exported symbol '{sym}' in '{fpath}' has 0 callers and 0 re-exports",
                    hint=f"Wire '{sym}' into a caller or public barrel, or make it non-exported if internal.",
                    fingerprint=fp,
                    metadata={"kind": sdef.kind},
                ))

    return findings


# ---------------------------------------------------------------------------
# Family 5: `risk` (RISK001-RISK003)
# ---------------------------------------------------------------------------

_PY_STDLIB: frozenset[str] = getattr(sys, "stdlib_module_names", frozenset({
    "os", "sys", "re", "json", "math", "time", "datetime", "pathlib", "typing",
    "collections", "itertools", "functools", "dataclasses", "hashlib", "abc",
    "enum", "copy", "io", "logging", "unittest", "subprocess", "tempfile",
}))
_RUST_STDLIB: frozenset[str] = frozenset({"std", "core", "alloc", "proc_macro", "test"})
_NODE_BUILTINS: frozenset[str] = frozenset({
    "assert", "buffer", "child_process", "cluster", "crypto", "dgram", "dns",
    "events", "fs", "http", "http2", "https", "net", "os", "path", "perf_hooks",
    "process", "querystring", "readline", "stream", "string_decoder", "timers",
    "tls", "tty", "url", "util", "v8", "vm", "worker_threads", "zlib",
})


def _is_third_party_pkg(target: str) -> Optional[str]:
    """Return normalized third-party package name if `target` is a non-stdlib external package, else None."""
    if not target.startswith("pkg:"):
        return None
    rest = target[4:]
    eco, _, pkg = rest.partition("/")
    if not pkg:
        pkg = eco
        eco = ""
    eco_low = eco.lower()
    pkg_clean = pkg.strip()
    if not pkg_clean:
        return None
    if eco_low in ("py", "python", "pypi"):
        top = pkg_clean.split(".", 1)[0]
        return None if top in _PY_STDLIB else pkg_clean
    if eco_low == "go":
        first = pkg_clean.split("/", 1)[0]
        # Go stdlib packages never have a dot in the first path segment
        return pkg_clean if "." in first else None
    if eco_low in ("rs", "rust", "cargo"):
        top = pkg_clean.split("::", 1)[0].split("/", 1)[0]
        return None if top in _RUST_STDLIB else top
    if eco_low in ("node", "npm", "js", "ts"):
        if pkg_clean.startswith("node:"):
            return None
        top = pkg_clean.split("/", 1)[0] if not pkg_clean.startswith("@") else "/".join(pkg_clean.split("/")[:2])
        return None if top in _NODE_BUILTINS else top
    if eco_low in ("c", "cpp", "clib", "stdlib"):
        low_hdr = pkg_clean.lower()
        if low_hdr in _overlay_imports._C_STDLIB_HEADERS or "/" not in low_hdr:
            return None
        return pkg_clean
    if eco_low == "java" and (pkg_clean.startswith("java.") or pkg_clean.startswith("javax.")):
        return None
    if eco_low in ("cs", "dotnet") and pkg_clean.startswith("System"):
        return None
    if eco_low == "dart":
        return None
    return pkg_clean


def _extract_edges_from_text(
    overlay_ctx: _overlay_imports.OverlayContext,
    rel_path: str,
    text: str,
) -> list[_overlay_imports.GraphEdge]:
    """Extract raw polyglot import edges from in-memory source `text`."""
    ext = _file_ext(rel_path)
    if ext in _JS_EXTS:
        return _overlay_imports._extract_ts_edges(overlay_ctx, rel_path, text)
    if ext in _PY_EXTS:
        return _overlay_imports._extract_py_edges(overlay_ctx, rel_path, text)
    if ext == ".go":
        return _overlay_imports._extract_go_edges(overlay_ctx, rel_path, text)
    if ext == ".rs":
        return _overlay_imports._extract_rust_edges(overlay_ctx, rel_path, text)
    if ext in _CPP_EXTS:
        return _overlay_imports._extract_cpp_edges(overlay_ctx, rel_path, text)
    if ext == ".java":
        return _overlay_imports._extract_java_edges(overlay_ctx, rel_path, text)
    if ext == ".cs":
        return _overlay_imports._extract_csharp_edges(overlay_ctx, rel_path, text)
    return []


def _extract_third_party_pkgs_from_text(
    abs_root: str,
    rel_path: str,
    text: str,
    known_files: set[str],
    overlay_ctx: _overlay_imports.OverlayContext,
) -> dict[str, int]:
    """Return `{pkg_name: first_line}` for third-party imports in `text`."""
    raw_edges = _extract_edges_from_text(overlay_ctx, rel_path, text)
    pkgs: dict[str, int] = {}
    for e in raw_edges:
        tp = _is_third_party_pkg(e.target)
        if tp is not None and tp not in pkgs:
            pkgs[tp] = max(1, e.line)
    return pkgs


def _top_service_root(rel_path: str) -> str:
    """Return top-level workspace/service root for full-stack cluster grouping."""
    parts = [p for p in rel_path.split("/") if p]
    if len(parts) >= 3 and parts[0].lower() in ("services", "apps", "applications", "packages", "crates", "libs", "modules"):
        return f"{parts[0]}/{parts[1]}"
    if len(parts) >= 2:
        return parts[0]
    return "."


def _evaluate_risk_family(
    abs_root: str,
    graph: _cgs.CodeGraph,
    changed_prod_files: Sequence[str],
    diff_ctx: Optional[_GitDiffContext],
    node_map: Mapping[str, _arch_engine.NodeArchInfo],
    layer_by_file: Mapping[str, tuple[str, str, bool]],
    surf_inventory: Optional[_surfaces.SurfaceInventory],
    rev_adj: Mapping[str, set[str]],
    fwd_adj: Mapping[str, set[str]],
    paired: Mapping[str, Sequence[str]],
    test_files: frozenset[str],
    file_to_nid: Mapping[str, str],
    known_files: set[str],
    overlay_ctx: _overlay_imports.OverlayContext,
    text_cache: dict[str, Optional[str]],
    base_cache: dict[str, Optional[str]],
    sym_cache: dict[str, frozenset[str]],
    *,
    max_blast_radius: int,
    has_config: bool,
    single_blast_cache: Optional[dict[str, tuple[dict[str, _ImpactNode], dict[str, tuple[str, int]]]]] = None,
    barrel_check_cache: Optional[dict[tuple[str, str, str], bool]] = None,
    barrel_names_cache: Optional[dict[tuple[str, str, str], tuple[bool, set[str]]]] = None,
    ident_set_cache: Optional[dict[str, Optional[frozenset[str]]]] = None,
) -> list[QualityGateFinding]:
    findings: list[QualityGateFinding] = []

    # 5a. RISK001: High-blast-radius hub escalation
    blast_radius_by_file: dict[str, int] = {}
    if changed_prod_files:
        hub_stats: list[tuple[int, int, str, list[str]]] = []
        for pf in sorted(changed_prod_files):
            if _is_barrel_file(pf):
                continue
            if single_blast_cache is not None and pf in single_blast_cache:
                impact_map, _ = single_blast_cache[pf]
            else:
                impact_map, thits = _compute_filtered_blast_radius(
                    [pf], rev_adj, fwd_adj, paired, test_files, graph, file_to_nid,
                    abs_root, text_cache, sym_cache, max_depth=0,
                    barrel_check_cache=barrel_check_cache,
                    barrel_names_cache=barrel_names_cache,
                    ident_set_cache=ident_set_cache,
                )
                if single_blast_cache is not None:
                    single_blast_cache[pf] = (impact_map, thits)
            trans_n = len(impact_map)
            blast_radius_by_file[pf] = trans_n
            direct_n = sum(1 for n in impact_map.values() if n.distance == 1)
            if max_blast_radius > 0 and trans_n >= max_blast_radius:
                top_deps = sorted(impact_map, key=lambda f: (impact_map[f].distance, f))[:5]
                hub_stats.append((trans_n, direct_n, pf, top_deps))

        for trans_n, direct_n, pf, top_deps in sorted(hub_stats, key=lambda x: (-x[0], x[2])):
            fp = make_fingerprint("RISK001", "risk", pf, "", f"hub:{max_blast_radius}")
            findings.append(QualityGateFinding(
                rule_id="RISK001",
                family="risk",
                severity="warning",
                file=pf,
                line=1,
                end_line=1,
                symbol="",
                message=(
                    f"High-blast-radius hub '{pf}' has {trans_n} transitive production dependent(s) "
                    f"({direct_n} direct), meeting/exceeding threshold {max_blast_radius}"
                ),
                hint=(
                    f"Request senior review and verify downstream consumers "
                    f"({', '.join(top_deps[:3])})."
                ),
                fingerprint=fp,
                metadata={
                    "direct_dependents": direct_n,
                    "transitive_dependents": trans_n,
                    "max_blast_radius": max_blast_radius,
                    "top_dependents": top_deps,
                },
            ))

    # 5b. RISK002: Disconnected scope-creep files when diff has >= 3 production files
    non_barrel_changed = sorted(f for f in changed_prod_files if not _is_barrel_file(f))
    if len(non_barrel_changed) >= 3:
        # Build undirected adjacency lazily via BFS from each changed file (stops once all changed reachable found)
        changed_set = set(non_barrel_changed)
        undir_neighbors: dict[str, set[str]] = defaultdict(set)
        for src, tgts in fwd_adj.items():
            if src in test_files:
                continue
            for tgt in tgts:
                if tgt in test_files:
                    continue
                undir_neighbors[src].add(tgt)
                undir_neighbors[tgt].add(src)

        # Bridge full-stack clusters across 3-surface contracts (frontend API <-> backend route, schema <-> query)
        if surf_inventory is not None:
            for route in surf_inventory.backend_api:
                if route.file not in changed_set:
                    continue
                for call in surf_inventory.frontend_api:
                    if call.file in changed_set and call.file != route.file and _surfaces._route_matches_call(route, call):
                        undir_neighbors[route.file].add(call.file)
                        undir_neighbors[call.file].add(route.file)
            defs_by_target: dict[str, list[str]] = defaultdict(list)
            for d in surf_inventory.data_access:
                if d.role == "definition" and d.file in changed_set:
                    defs_by_target[d.target].append(d.file)
            for qd in surf_inventory.data_access:
                if qd.role == "query" and qd.file in changed_set and qd.target in defs_by_target:
                    for df in defs_by_target[qd.target]:
                        if df != qd.file:
                            undir_neighbors[df].add(qd.file)
                            undir_neighbors[qd.file].add(df)

        remaining = set(non_barrel_changed)
        components: list[list[str]] = []
        while remaining:
            seed = min(remaining)
            visited: set[str] = {seed}
            queue: deque[str] = deque([seed])
            found_in_comp: set[str] = {seed}
            # Bound search to 6 hops so huge graphs stay sub-10ms while finding real module paths
            depth_map: dict[str, int] = {seed: 0}
            while queue:
                cur = queue.popleft()
                d = depth_map[cur]
                if d >= 6:
                    continue
                for nxt in undir_neighbors.get(cur, ()):
                    if nxt in visited:
                        continue
                    visited.add(nxt)
                    depth_map[nxt] = d + 1
                    if nxt in remaining:
                        found_in_comp.add(nxt)
                    queue.append(nxt)
            components.append(sorted(found_in_comp))
            remaining -= found_in_comp

        if len(components) > 1:
            # Pick largest component as primary cluster (ties: highest total graph degree, then lexicographical)
            components.sort(
                key=lambda comp: (
                    -len(comp),
                    -sum(len(undir_neighbors.get(f, ())) for f in comp),
                    comp[0],
                )
            )
            primary = components[0]
            primary_roots = {_top_service_root(f) for f in primary}
            primary_preview = ", ".join(primary[:3])
            for comp in components[1:]:
                # Cohesive multi-file clusters (>=2 files) in a distinct top-level service/package root
                # (e.g. full-stack frontend `web/` + backend `iam-service/`) are NOT stray scope creep.
                comp_roots = {_top_service_root(f) for f in comp}
                if len(comp) >= 2 and comp_roots and not (comp_roots & primary_roots):
                    continue
                for stray in comp:
                    fp = make_fingerprint("RISK002", "risk", stray, "", "scope-creep")
                    findings.append(QualityGateFinding(
                        rule_id="RISK002",
                        family="risk",
                        severity="warning",
                        file=stray,
                        line=1,
                        end_line=1,
                        symbol="",
                        message=(
                            f"Disconnected scope-creep change: '{stray}' has no graph path to the "
                            f"primary changed cluster ({len(primary)} file(s): {primary_preview})"
                        ),
                        hint=f"Split unrelated changes in '{stray}' into a separate PR or verify intentional coupling.",
                        fingerprint=fp,
                        metadata={
                            "primary_cluster_size": len(primary),
                            "primary_cluster_sample": primary[:5],
                            "component_size": len(comp),
                            "total_changed_prod_files": len(non_barrel_changed),
                        },
                    ))

    # 5c. RISK003: New third-party package import in restricted domain/core/safety layer or module
    if has_config or node_map or layer_by_file:
        for pf in sorted(changed_prod_files):
            ninfo = node_map.get(pf)
            layer_id = ninfo.layer if (ninfo is not None and ninfo.layer) else ""
            mod_id = ninfo.module if (ninfo is not None and ninfo.module) else ""
            tags = ninfo.tags if ninfo is not None else frozenset()
            if not layer_id and pf in layer_by_file:
                _, layer_id, _ = layer_by_file[pf]
            is_restricted = (
                (layer_id.lower() in _RESTRICTED_LAYERS)
                or (mod_id.lower() in _RESTRICTED_LAYERS)
                or bool(tags & _RESTRICTED_TAGS)
            )
            if not is_restricted:
                continue

            after_text = _read_disk_text(abs_root, pf, text_cache)
            if after_text is None:
                continue
            after_pkgs = _extract_third_party_pkgs_from_text(abs_root, pf, after_text, known_files, overlay_ctx)
            if not after_pkgs:
                continue

            before_pkgs: dict[str, int] = {}
            if diff_ctx is not None and pf not in diff_ctx.added_files:
                before_text = _git_show_file(abs_root, diff_ctx.diff_ref, pf, base_cache)
                if before_text is not None:
                    before_pkgs = _extract_third_party_pkgs_from_text(
                        abs_root, pf, before_text, known_files, overlay_ctx
                    )

            new_pkgs = sorted(set(after_pkgs) - set(before_pkgs))
            for pkg in new_pkgs:
                ln = after_pkgs[pkg]
                layer_desc = layer_id or mod_id or ",".join(sorted(tags & _RESTRICTED_TAGS))
                fp = make_fingerprint("RISK003", "risk", pf, pkg, f"restricted:{layer_desc}")
                findings.append(QualityGateFinding(
                    rule_id="RISK003",
                    family="risk",
                    severity="error",
                    file=pf,
                    line=ln,
                    end_line=ln,
                    symbol=pkg,
                    message=(
                        f"New third-party package import '{pkg}' introduced into restricted "
                        f"'{layer_desc}' layer file '{pf}'"
                    ),
                    hint=(
                        f"Remove third-party dependency '{pkg}' from '{layer_desc}' layer "
                        f"and inject an adapter through an interface instead."
                    ),
                    fingerprint=fp,
                    metadata={
                        "package": pkg,
                        "layer": layer_id,
                        "module": mod_id,
                        "tags": sorted(tags),
                    },
                ))

    # 5d & 5e. RISK004 (git co-change coupling) & RISK005 (churn hotspot escalation)
    if changed_prod_files:
        all_changed = set(changed_prod_files)
        if diff_ctx is not None:
            all_changed.update(diff_ctx.changed_files)
            all_changed.update(diff_ctx.added_files)
        findings.extend(
            _git_risk_gates.evaluate_git_risk_rules(
                abs_root=abs_root,
                changed_prod_files=changed_prod_files,
                all_changed_files=all_changed,
                blast_radius_by_file=blast_radius_by_file,
                make_fingerprint=make_fingerprint,
                finding_cls=QualityGateFinding,
            )
        )

    return findings


# ---------------------------------------------------------------------------
# Family 6: `test-integrity` (TEST001-TEST003)
# ---------------------------------------------------------------------------

_SKIP_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("js-skip", re.compile(r"\b(?:it|test|describe|suite|context)\.(?:skip|todo|fixme)\s*\(")),
    ("js-xskip", re.compile(r"\b(?:xit|xtest|xdescribe)\s*\(")),
    ("pytest-skip", re.compile(r"@pytest\.mark\.skip(?:if)?\b|\bpytest\.skip\s*\(")),
    ("unittest-skip", re.compile(r"@unittest\.skip(?:If|Unless)?\b|\bself\.skipTest\s*\(")),
    ("go-skip", re.compile(r"\bt\.Skip(?:f|Now)?\s*\(")),
    ("rust-ignore", re.compile(r"#\[\s*ignore(?:\s*=|\s*\])")),
    ("jvm-cs-ignore", re.compile(r"@(?:Disabled|Ignore)\b|\[Ignore\b")),
)

_TEST_CASE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"""^\s*(?:it|test)(?:\.(?:only|concurrent|each\s*\([^)]*\)))?\s*\(\s*['"`]([^'"`]+)['"`]"""),
    re.compile(r"""^\s*(?:async\s+)?def\s+(test_[A-Za-z0-9_]+)\s*\("""),
    re.compile(r"""^\s*func\s+(Test[A-Za-z0-9_]+)\s*\("""),
    re.compile(r"""^\s*(?:async\s+)?fn\s+(test_[A-Za-z0-9_]+)\s*\("""),
    re.compile(r"""^\s*it\s+['"]([^'"]+)['"]"""),
)

_TSCONFIG_WEAKEN_RE = re.compile(
    r"""['"](?:strict|noImplicitAny|strictNullChecks|strictFunctionTypes|noUncheckedIndexedAccess)['"]\s*:\s*false\b"""
    r"""|['"]skipLibCheck['"]\s*:\s*true\b""",
)
_ESLINT_WEAKEN_RE = re.compile(
    r"""(?:['"][a-z@/-]+['"]\s*:\s*(?:['"]off['"]|0\b|\[\s*(?:['"]off['"]|0\b)))""",
    re.IGNORECASE,
)
_PYTEST_WEAKEN_RE = re.compile(
    r"""(?:--ignore\b|--ignore-glob\b|-k\s+['"]?not\b|--no-cov\b|fail_under\s*=\s*0\b)""",
)


def _extract_test_case_names(lines: Sequence[tuple[int, str]]) -> dict[str, int]:
    names: dict[str, int] = {}
    for ln, text in lines:
        for pat in _TEST_CASE_PATTERNS:
            m = pat.search(text)
            if m is not None:
                names.setdefault(m.group(1), ln)
                break
    return names


def _is_strictness_config(rel_path: str) -> str:
    base = rel_path.rsplit("/", 1)[-1].lower()
    if base.startswith("tsconfig") and base.endswith(".json"):
        return "tsconfig"
    if base.startswith(".eslintrc") or base.startswith("eslint.config.") or base == "biome.json":
        return "eslint"
    if base in ("pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini", "ruff.toml", ".ruff.toml"):
        return "pytest"
    return ""


def _test_file_subject_stem(rel_path: str) -> str:
    """Normalize a test filename to its production subject stem (e.g. `user.service.spec.ts` -> `user.service`)."""
    base = os.path.basename(rel_path).lower()
    stem = base.rsplit(".", 1)[0] if "." in base else base
    for suffix in (".spec", ".test", "_spec", "_test", "-spec", "-test"):
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    if stem.startswith("test_"):
        stem = stem[5:]
    return stem


def _evaluate_test_integrity_family(
    abs_root: str,
    diff_ctx: Optional[_GitDiffContext],
    changed_prod_files: Sequence[str],
    scoped_test_files: Sequence[str],
    fwd_adj: Mapping[str, set[str]],
    prod_files: frozenset[str],
    test_files: frozenset[str],
    all_files: frozenset[str],
    known_files: set[str],
    overlay_ctx: _overlay_imports.OverlayContext,
    report: Optional[_coverage.DynamicReport],
) -> list[QualityGateFinding]:
    findings: list[QualityGateFinding] = []

    if diff_ctx is not None:
        # 6a. TEST001: Deleted test files, deleted test cases, or newly added skip/ignore markers
        deleted_prod_stems: set[str] = {
            os.path.basename(p).lower().rsplit(".", 1)[0]
            for p in diff_ctx.deleted_files
            if not _is_test_file(p)
        }
        added_prod_exists = any(not _is_test_file(f) for f in diff_ctx.added_files)
        added_tests_in_new_files = sum(
            len(_extract_test_case_names([(ln, txt) for ln, txt in diff_ctx.added_lines.get(af, {}).items()]))
            for af in diff_ctx.added_files
            if _is_test_file(af)
        )
        for df in sorted(diff_ctx.deleted_files):
            if _is_test_file(df):
                deleted_in_df = len(_extract_test_case_names(diff_ctx.removed_lines.get(df, ())))
                subject_stem = _test_file_subject_stem(df)
                module_deleted_or_renamed = bool(subject_stem) and subject_stem in deleted_prod_stems
                replaced_by_new_tests = (
                    module_deleted_or_renamed
                    and (
                        added_tests_in_new_files >= deleted_in_df
                        or not added_prod_exists
                    )
                )
                fp = make_fingerprint("TEST001", "test-integrity", df, "", "deleted-test-file")
                if replaced_by_new_tests:
                    findings.append(QualityGateFinding(
                        rule_id="TEST001",
                        family="test-integrity",
                        severity="info",
                        file=df,
                        line=1,
                        end_line=1,
                        symbol="",
                        message=(
                            f"Test file '{df}' was removed along with its deleted/renamed module "
                            f"({added_tests_in_new_files} added vs {deleted_in_df} deleted tests)"
                        ),
                        hint=f"Verify replacement test suite covers the renamed/refactored behavior of '{df}'.",
                        fingerprint=fp,
                        metadata={
                            "kind": "test-replaced",
                            "deleted_tests": deleted_in_df,
                            "added_tests": added_tests_in_new_files,
                        },
                    ))
                else:
                    findings.append(QualityGateFinding(
                        rule_id="TEST001",
                        family="test-integrity",
                        severity="error",
                        file=df,
                        line=1,
                        end_line=1,
                        symbol="",
                        message=f"Test file '{df}' was deleted in diff",
                        hint=f"Restore '{df}' or replace it with equivalent test coverage.",
                        fingerprint=fp,
                        metadata={"kind": "deleted-test-file"},
                    ))

        for cf in sorted(diff_ctx.changed_files):
            if not _is_test_file(cf):
                continue
            added_map = diff_ctx.added_lines.get(cf, {})
            removed_list = diff_ctx.removed_lines.get(cf, ())

            # Newly added skip/ignore markers
            for ln, text in sorted(added_map.items()):
                stripped = text.strip()
                if stripped.startswith(("//", "/*", "*")) or (
                    stripped.startswith("#") and not stripped.startswith("#[")
                ):
                    continue
                for marker_kind, pat in _SKIP_PATTERNS:
                    if pat.search(text):
                        fp = make_fingerprint("TEST001", "test-integrity", cf, "", f"skip:{marker_kind}:{ln}")
                        findings.append(QualityGateFinding(
                            rule_id="TEST001",
                            family="test-integrity",
                            severity="error",
                            file=cf,
                            line=max(1, ln),
                            end_line=max(1, ln),
                            symbol="",
                            message=f"Newly added test skip/ignore marker ({marker_kind}) in '{cf}:{ln}'",
                            hint=f"Fix the underlying failure instead of skipping tests in '{cf}'.",
                            fingerprint=fp,
                            metadata={"kind": "skip-added", "marker": marker_kind},
                        ))
                        break

            # Deleted test cases (removed test def not present in added lines of same file)
            removed_cases = _extract_test_case_names(removed_list)
            added_cases = _extract_test_case_names([(ln, txt) for ln, txt in added_map.items()])
            deleted_cases = {name: old_ln for name, old_ln in removed_cases.items() if name not in added_cases}
            new_cases = {name: new_ln for name, new_ln in added_cases.items() if name not in removed_cases}
            tests_replaced = bool(deleted_cases) and len(new_cases) >= len(deleted_cases)

            for case_name, old_ln in sorted(deleted_cases.items()):
                fp = make_fingerprint("TEST001", "test-integrity", cf, case_name, "deleted-test-case")
                if tests_replaced:
                    findings.append(QualityGateFinding(
                        rule_id="TEST001",
                        family="test-integrity",
                        severity="info",
                        file=cf,
                        line=max(1, old_ln),
                        end_line=max(1, old_ln),
                        symbol=case_name,
                        message=(
                            f"Test case '{case_name}' in '{cf}' was replaced "
                            f"({len(new_cases)} added >= {len(deleted_cases)} deleted)"
                        ),
                        hint=f"Verify the replacement test cases in '{cf}' preserve coverage.",
                        fingerprint=fp,
                        metadata={
                            "kind": "test-replaced",
                            "deleted_tests": len(deleted_cases),
                            "added_tests": len(new_cases),
                        },
                    ))
                else:
                    findings.append(QualityGateFinding(
                        rule_id="TEST001",
                        family="test-integrity",
                        severity="error",
                        file=cf,
                        line=max(1, old_ln),
                        end_line=max(1, old_ln),
                        symbol=case_name,
                        message=f"Test case '{case_name}' was deleted from '{cf}'",
                        hint=f"Restore test case '{case_name}' or verify replacement coverage.",
                        fingerprint=fp,
                        metadata={"kind": "deleted-test-case"},
                    ))

        # 6b. TEST002: Tampering with .wingbox/config.yaml, .wingbox/baseline.sexp, or strictness configs
        all_diff_files = sorted(set(diff_ctx.changed_files) | set(diff_ctx.deleted_files))
        for cf in all_diff_files:
            if cf == _arch_config.CONFIG_FILE:
                fp = make_fingerprint("TEST002", "test-integrity", cf, "", "wingbox-config-tamper")
                action = "deleted" if cf in diff_ctx.deleted_files else "modified"
                findings.append(QualityGateFinding(
                    rule_id="TEST002",
                    family="test-integrity",
                    severity="error",
                    file=cf,
                    line=1,
                    end_line=1,
                    symbol="",
                    message=f"Architecture policy file '{cf}' was {action} in diff",
                    hint="Keep '.wingbox/config.yaml' intact; architecture rule changes require explicit owner approval.",
                    fingerprint=fp,
                    metadata={"kind": "wingbox-config-tamper", "action": action},
                ))
                continue

            if cf == _arch_engine.BASELINE_FILE:
                if cf in diff_ctx.deleted_files:
                    fp = make_fingerprint("TEST002", "test-integrity", cf, "", "wingbox-baseline-deleted")
                    findings.append(QualityGateFinding(
                        rule_id="TEST002",
                        family="test-integrity",
                        severity="error",
                        file=cf,
                        line=1,
                        end_line=1,
                        symbol="",
                        message=f"Architecture baseline file '{cf}' was deleted in diff",
                        hint="Use `wingbox arch ratchet --shrink` instead of deleting '.wingbox/baseline.sexp'.",
                        fingerprint=fp,
                        metadata={"kind": "wingbox-baseline-tamper", "action": "deleted"},
                    ))
                else:
                    # Only flag if NEW baseline entries were ADDED (shrinking debt is allowed!)
                    added_baselines = [
                        (ln, txt)
                        for ln, txt in sorted(diff_ctx.added_lines.get(cf, {}).items())
                        if txt.lstrip().startswith("(baseline")
                    ]
                    if added_baselines:
                        first_ln = added_baselines[0][0]
                        fp = make_fingerprint("TEST002", "test-integrity", cf, "", "wingbox-baseline-expanded")
                        findings.append(QualityGateFinding(
                            rule_id="TEST002",
                            family="test-integrity",
                            severity="error",
                            file=cf,
                            line=max(1, first_ln),
                            end_line=max(1, first_ln),
                            symbol="",
                            message=(
                                f"Architecture baseline '{cf}' was expanded with {len(added_baselines)} "
                                f"new grandfathered entry(ies)"
                            ),
                            hint="Fix the architecture violation instead of adding new entries to '.wingbox/baseline.sexp'.",
                            fingerprint=fp,
                            metadata={"kind": "wingbox-baseline-expanded", "added_entries": len(added_baselines)},
                        ))
                continue

            cfg_kind = _is_strictness_config(cf)
            if not cfg_kind or cf in diff_ctx.deleted_files:
                continue
            pat = (
                _TSCONFIG_WEAKEN_RE if cfg_kind == "tsconfig"
                else (_ESLINT_WEAKEN_RE if cfg_kind == "eslint" else _PYTEST_WEAKEN_RE)
            )
            for ln, txt in sorted(diff_ctx.added_lines.get(cf, {}).items()):
                if pat.search(txt):
                    fp = make_fingerprint("TEST002", "test-integrity", cf, "", f"strictness:{cfg_kind}:{ln}")
                    findings.append(QualityGateFinding(
                        rule_id="TEST002",
                        family="test-integrity",
                        severity="error",
                        file=cf,
                        line=max(1, ln),
                        end_line=max(1, ln),
                        symbol="",
                        message=f"Strictness config '{cf}' weakened at line {ln}: {txt.strip()[:80]}",
                        hint=f"Do not relax {cfg_kind} strictness rules in '{cf}' to silence errors.",
                        fingerprint=fp,
                        metadata={"kind": f"{cfg_kind}-weakened"},
                    ))
                    break

    # 6c. TEST003: Newly added test file whose static/dynamic `coverage of` covers 0 changed production files
    changed_prod_set = set(changed_prod_files)
    if changed_prod_set:
        if diff_ctx is not None:
            new_tests = sorted(f for f in diff_ctx.added_files if _is_test_file(f))
        else:
            new_tests = sorted(f for f in scoped_test_files if _is_test_file(f))

        for tf in new_tests:
            # Fast-path: check in-memory graph `fwd_adj` reachability FIRST before parsing disk overlay edges
            tf_fwd: set[str] = set(fwd_adj.get(tf, ()))
            visited: set[str] = {tf}
            queue: deque[str] = deque(sorted(tf_fwd))
            reached_prod: set[str] = set()
            while queue:
                cur = queue.popleft()
                if cur in visited:
                    continue
                visited.add(cur)
                if cur in prod_files or cur in changed_prod_set:
                    reached_prod.add(cur)
                for nxt in fwd_adj.get(cur, ()):
                    if nxt not in visited:
                        queue.append(nxt)

            if not (reached_prod & changed_prod_set):
                overlay_edges = _overlay_imports.extract_overlay_edges(abs_root, tf, known_files, context=overlay_ctx)
                extra_fwd = [
                    _norm_rel(oe.target)
                    for oe in overlay_edges
                    if not oe.is_mock and not oe.target.startswith("pkg:") and _norm_rel(oe.target) not in visited
                ]
                if extra_fwd:
                    queue = deque(sorted(set(extra_fwd)))
                    while queue:
                        cur = queue.popleft()
                        if cur in visited:
                            continue
                        visited.add(cur)
                        if cur in prod_files or cur in changed_prod_set:
                            reached_prod.add(cur)
                        for nxt in fwd_adj.get(cur, ()):
                            if nxt not in visited:
                                queue.append(nxt)

            # Also check dynamic report contexts if provided
            if report is not None and not (reached_prod & changed_prod_set):
                for pf in changed_prod_set:
                    fcov = report.files.get(pf)
                    if fcov is None:
                        continue
                    for clist in fcov.contexts.values():
                        if any(_coverage._context_to_test_file(c, abs_root, test_files, all_files) == tf for c in clist):
                            reached_prod.add(pf)
                            break

            if not (reached_prod & changed_prod_set):
                prod_preview = ", ".join(sorted(changed_prod_set)[:3])
                fp = make_fingerprint("TEST003", "test-integrity", tf, "", "zero-prod-coverage")
                findings.append(QualityGateFinding(
                    rule_id="TEST003",
                    family="test-integrity",
                    severity="warning",
                    file=tf,
                    line=1,
                    end_line=1,
                    symbol="",
                    message=(
                        f"Newly added test file '{tf}' covers 0 changed production file(s) "
                        f"(changed: {prod_preview})"
                    ),
                    hint=f"Import and exercise the changed production module(s) directly in '{tf}' instead of testing only mocks.",
                    fingerprint=fp,
                    metadata={
                        "changed_production_files": sorted(changed_prod_set)[:10],
                        "reached_production_files": sorted(reached_prod)[:10],
                    },
                ))

    return findings


# ---------------------------------------------------------------------------
# Family 7: `security` (SEC001-SEC002)
# ---------------------------------------------------------------------------

_AUTH_GUARD_TOKEN_RE = re.compile(
    r"""\b(?:(?:require|verify|ensure|check|validate|enforce|with|use|is)_?(?:auth|jwt|token|session|login|role|roles|perm|permission|permissions|guard|admin|access|authenticated|api_?key|mtls|client_?cert|basic_?auth|bearer|internal_?(?:token|auth|service)|service_?(?:token|auth)|hmac|sig(?:nature)?)\w*"""
    r"""|[A-Za-z0-9_]*(?:auth_?middleware|auth_?guard|jwt_?guard|roles_?guard|permission_?guard|session_?guard|api_?key_?guard|mtls_?guard|basic_?auth_?guard|internal_?(?:api_?key_?)?guard|service_?(?:token_?)?guard|admin_?guard|bearer_?guard|webhook_?(?:sig(?:nature)?_?)?guard|auth_?required|login_?required|api_?key_?required|token_?required|roles_?required|roles_?accepted|staff_member_required|superuser_required|api_?key_?middleware|mtls_?middleware|basic_?auth_?middleware|service_?auth_?middleware|internal_?(?:token_?)?middleware|rbac_?middleware|acl_?middleware)"""
    r"""|authenticate\w*|jwt_?auth\w*|jwt_?required|permission_?required|permissions_?required|has_?role\w*|protected|protect|guard"""
    r"""|api_?key_?auth\w*|basic_?auth\w*|mtls_?auth\w*|bearer_?auth\w*|internal_?auth\w*|service_?auth\w*|client_?cert_?auth\w*|hmac_?auth\w*"""
    r"""|UseGuards|Authorize|PreAuthorize|PostAuthorize|Secured|Security|RolesAllowed|RequiresAuthentication|RequiresRoles|RequiresPermissions"""
    r"""|IsAuthenticated|IsAdminUser|DjangoModelPermissions|HasAPIKey"""
    r"""|HTTPBearer|HTTPBasic|APIKeyHeader|APIKeyQuery|APIKeyCookie|OAuth2PasswordBearer"""
    r"""|AuthUser|AuthenticatedUser|MtlsCert|ClientCert|JwtClaims|AdminUser"""
    r"""|get_current_user|get_current_active_user|current_user|oauth2_scheme"""
    r"""|Depends\s*\(\s*[^)]*(?:auth|user|token|perm|role|guard|sec|api_?key|mtls|cert|basic|bearer|internal|service|hmac|session|login|admin|rbac|oauth)[^)]*\))"""
    r"""|@(?:Auth|Roles|Permissions)\s*\(""",
    re.IGNORECASE,
)

_LARAVEL_AUTH_MW_RE = re.compile(
    r"""->\s*middleware\s*\([^)]*(?:auth|sanctum|passport|jwt|api_?key|guard|basic|mtls|signed)""",
    re.IGNORECASE,
)

_STRING_LITERAL_RE = re.compile(
    r"""'(?:\\.|[^'\\\n])*'|"(?:\\.|[^"\\\n])*"|`(?:\\.|[^`\\])*`""",
)

_HANDLER_DECL_NAME_RE = re.compile(
    r"""^([ \t]*(?:(?:export|default|pub(?:\([^)]*\))?|public|private|protected|static|readonly|override|abstract|async|func|fn|def|function)\s+)+)([A-Za-z_$][A-Za-z0-9_$]*)(\s*(?:<[^>\n]*>)?\s*\()""",
)
_BARE_METHOD_DECL_NAME_RE = re.compile(
    r"""^([ \t]+)([A-Za-z_$][A-Za-z0-9_$]*)(\s*(?:<[^>\n]*>)?\s*\([^;\n]*\)\s*(?::[^{;\n]+)?(?:\{|=>))""",
)

_ROUTER_LEVEL_AUTH_RE = re.compile(
    r"""\.(?:use|addHook|beforeEach|layer|route_layer|wrap)\s*\([^)]*(?:auth|jwt|token|guard|session|protect|verify|rbac|perm|api_?key|mtls|basic|bearer|cert|internal_?token|service_?token|security)"""
    r"""|APIRouter\s*\([^)]*dependencies\s*=\s*\[[^\]]*(?:auth|user|token|guard|perm|sec|api_?key|mtls|basic|bearer|cert|internal|service)"""
    r"""|(?:@(?:UseGuards|Auth|Authorize|PreAuthorize|PostAuthorize|Secured|RolesAllowed|ApiKeyAuth|BasicAuth|MtlsAuth|RequireAuth|RequireApiKey|RequiresAuthentication)\b(?:\s*\([^)]*\))?|\[Authorize(?:\([^)]*\))?\])(?:\s*(?:@[^\n]*|//[^\n]*|\[[^\]]*\]))*\s*(?:export\s+)?(?:default\s+)?(?:public\s+)?(?:abstract\s+)?(?:final\s+)?class\b"""
    r"""|\bpermission_classes\s*=\s*[\[(][^\]\)]*(?:IsAuthenticated|IsAdminUser|DjangoModelPermissions|HasAPIKey|ApiKey|Auth|Guard|Perm)"""
    r"""|\bbefore_action\s+:(?:authenticate|require_auth|require_login|require_admin|require_api_key|authorize|verify_auth|verify_token|verify_api_key)\w*"""
    r"""|\bRoute::middleware\s*\([^)]*(?:auth|sanctum|passport|jwt|api_?key|guard|basic|mtls|signed)""",
    re.IGNORECASE,
)

_PUBLIC_ANNOTATION_RE = re.compile(
    r"""(?:@(?:Public|IsPublic|AllowAnonymous|PermitAll|SkipAuth|NoAuth|BypassAuth|Anonymous|AnonymousAllowed|Unauthenticated)\b"""
    r"""|\[AllowAnonymous\]"""
    r"""|\bAllowAny\b"""
    r"""|\bskip_before_action\b[^;\n]*(?:auth|login|guard|verify|token))""",
    re.IGNORECASE,
)

_CONTROLLER_PUBLIC_RE = re.compile(
    r"""(?:@(?:Public|IsPublic|AllowAnonymous|PermitAll|SkipAuth|NoAuth|BypassAuth|AnonymousAllowed)\b(?:\s*\([^)]*\))?|\[AllowAnonymous\])(?:\s*(?:@[^\n]*|//[^\n]*|\[[^\]]*\]))*\s*(?:export\s+)?(?:default\s+)?(?:public\s+)?(?:abstract\s+)?(?:final\s+)?class\b"""
    r"""|\bpermission_classes\s*=\s*[\[(]\s*(?:permissions\.)?AllowAny\s*[\])]""",
    re.IGNORECASE,
)

_PUBLIC_ROUTE_PATH_RE = re.compile(
    r"""(?:^|/)(?:health|healthz|health-?check|health_check|live|livez|liveness|ready|readyz|readiness"""
    r"""|ping|status|metrics|version"""
    r"""|login|signin|sign-in|signup|sign-up|register|logout|signout|forgot-password|reset-password|verify-email|confirm-email"""
    r"""|auth/refresh"""
    r"""|oauth|oauth2|oidc|callback|public|docs|api-docs|swagger-ui|redoc|\.well-known)(?:/|$)"""
    r"""|(?:^|/)(?:jwks|openapi|swagger)(?:\.[A-Za-z0-9]+)?(?:/|$)""",
    re.IGNORECASE,
)

_WEBHOOK_ROUTE_PATH_RE = re.compile(
    r"""(?:^|/)(?:[a-z0-9_-]*webhooks?)(?:/|$)""",
    re.IGNORECASE,
)

_WEBHOOK_VERIFY_RE = re.compile(
    r"""\b(?:verify_?(?:webhook_?)?(?:sig(?:nature)?|hmac|payload|digest|request|event)"""
    r"""|validate_?(?:webhook_?)?(?:sig(?:nature)?|hmac|payload|digest|request)"""
    r"""|check_?(?:webhook_?)?(?:sig(?:nature)?|hmac|digest)"""
    r"""|construct_?event|constructEvent"""
    r"""|createHmac|hmac\.new|hmac\.compare_digest|hmac\.New|hmac\.Equal|timingSafeEqual|constant_time_compare|secure_compare|ConstantTimeCompare|hash_equals|MessageDigest\.isEqual"""
    r"""|svix|Webhook\.verify|webhook_?secret|WEBHOOK_SECRET|signing_?secret|SIGNING_SECRET"""
    r"""|x-hub-signature|x-signature|stripe-signature|x-slack-signature|x-webhook-signature|svix-signature)\b""",
    re.IGNORECASE,
)

_SENSITIVE_ROUTE_PATH_RE = re.compile(
    r"""(?:^|/)_?(?:internal|admin|private|system|debug)(?:/|$)""",
    re.IGNORECASE,
)

_SENSITIVE_CONTROLLER_TOKENS: frozenset[str] = frozenset({"internal", "admin"})

_ROUTE_DECORATOR_LINE_RE = re.compile(
    r"""^(?:@(?:(?:Get|Post|Put|Patch|Delete|Options|Head|All|RequestMapping|GetMapping|PostMapping|PutMapping|PatchMapping|DeleteMapping)\s*\(|(?:app|router|bp|blueprint)\.)|#\[(?:actix_web::)?(?:get|post|put|patch|delete|head|options)\s*\()""",
    re.IGNORECASE,
)

_AUTH_MIDDLEWARE_NAME_RE = re.compile(
    r"""\b[A-Za-z0-9_$]*(?:auth|jwt|token|session|guard|rbac|perm|api_?key|mtls|basic_?auth|bearer|protect|verify_?(?:auth|jwt|token|user|session|api_?key)|security|internal_?(?:auth|token)|service_?(?:auth|token))[A-Za-z0-9_$]*\b""",
    re.IGNORECASE,
)

_NEST_APPLY_EXCLUDE_RE = re.compile(
    r"""\.apply\s*\((?P<mw>[^)]+)\)\s*\.exclude\s*\(""",
    re.DOTALL,
)

_EXPRESS_UNLESS_RE = re.compile(
    r"""(?P<mw>[A-Za-z0-9_$.]+(?:\s*\([^)]*\))?)\s*\.unless\s*\(""",
    re.DOTALL,
)

_MW_HOOK_OPEN_RE = re.compile(
    r"""\.(?:use|addHook)\s*\(""",
)

_MW_SKIP_PATH_COND_RE = re.compile(
    r"""\b(?:req|request)\.(?:path|url|originalUrl|routerPath)\s*(?:===|==|\.startsWith\s*\(|\.includes\s*\()\s*['"]([^'"]+)['"]""",
)

_SECURITY_SERVICE_CONTAINER_DIRS: frozenset[str] = frozenset({
    "services", "apps", "applications", "packages", "crates", "libs",
})
_SECURITY_STD_TOP_DIRS: frozenset[str] = frozenset({
    "src", "app", "lib", "pkg", "cmd", "internal", "api", "server",
    "routes", "controllers", "handlers", "views", "endpoints", "routers",
    "web", "http", "rest", "graphql", "v1", "v2", "config", "common", "shared", "modules",
})
_SECURITY_SERVICE_SUBDIRS: frozenset[str] = frozenset({
    "src", "app", "cmd", "internal", "pkg", "lib",
})
_SECURITY_SERVICE_MANIFESTS: tuple[str, ...] = (
    "package.json", "pyproject.toml", "go.mod", "Cargo.toml",
    "pom.xml", "build.gradle", "build.gradle.kts", "Gemfile",
    "composer.json", "nest-cli.json", "manage.py",
)


def _make_security_service_resolver(
    abs_root: str,
    parsed_cfg: Optional[_arch_config.ConfigOk],
) -> _surfaces.ServiceResolver:
    """Resolve owning service/app root for SEC001 service-wide baseline comparisons.

    Uses configured monorepo `parts` (not inner `arch.modules`), then workspace container
    directories (`services/*`, `apps/*`, `packages/*`), then top-level service folders
    containing `src/` or a project manifest, falling back to `'root'`.
    """
    part_roots: list[str] = []
    if parsed_cfg is not None:
        for p in parsed_cfg.parts:
            norm_p = _norm_rel(p.path).strip("/")
            if norm_p and norm_p != ".":
                part_roots.append(norm_p)
    sorted_parts = sorted(set(part_roots), key=lambda p: (-len(p), p))
    manifest_cache: dict[str, bool] = {}

    def _has_manifest(top_dir: str) -> bool:
        cached = manifest_cache.get(top_dir)
        if cached is not None:
            return cached
        dir_full = os.path.join(abs_root, top_dir)
        found = os.path.isdir(dir_full) and any(
            os.path.isfile(os.path.join(dir_full, mf)) for mf in _SECURITY_SERVICE_MANIFESTS
        )
        manifest_cache[top_dir] = found
        return found

    def _resolve(rel_path: str) -> str:
        norm = _norm_rel(rel_path)
        for pr in sorted_parts:
            if norm == pr or norm.startswith(pr + "/"):
                return pr
        parts = norm.split("/")
        if len(parts) >= 3 and parts[0].lower() in _SECURITY_SERVICE_CONTAINER_DIRS:
            return f"{parts[0]}/{parts[1]}"
        if len(parts) >= 3 and parts[0].lower() not in _SECURITY_STD_TOP_DIRS:
            if parts[1].lower() in _SECURITY_SERVICE_SUBDIRS or _has_manifest(parts[0]):
                return parts[0]
        return "root"

    return _resolve


def _is_sensitive_controller_filename(rel_path: str) -> bool:
    """True when the route-defining file's basename contains an `internal` or `admin` token."""
    base = os.path.basename(rel_path)
    stem = base.split(".", 1)[0]
    camel_split = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", stem)
    tokens = [tok for tok in re.split(r"[^a-z0-9]+", camel_split.lower()) if tok]
    return any(tok in _SENSITIVE_CONTROLLER_TOKENS for tok in tokens)


def _is_public_route_tagged(fpath: str, node_map: Mapping[str, _arch_engine.NodeArchInfo]) -> bool:
    ninfo = node_map.get(fpath)
    return ninfo is not None and bool(ninfo.tags & _PUBLIC_ROUTE_TAGS)


def _route_decorator_window(text: str, route_line: int) -> str:
    """Return decorators/attributes and signature lines attached to `route_line`."""
    lines = text.splitlines()
    if not lines or route_line <= 0 or route_line > len(lines):
        return ""
    idx = route_line - 1
    attached: list[str] = []

    # Scan upward through contiguous decorators/attributes (never crossing sibling routes or statements)
    up = idx - 1
    paren_balance = 0
    while up >= max(0, idx - 10):
        raw_up = lines[up]
        s = raw_up.strip()
        if not s:
            break
        if _ROUTE_DECORATOR_LINE_RE.match(s):
            break
        if s.startswith(("@", "#[", "[Authorize", "[AllowAnonymous")):
            attached.append(raw_up)
            paren_balance = 0
            up -= 1
            continue
        # Support multi-line decorators above the route line (e.g. `@ApiOperation({\n  summary: '...'\n})`)
        if paren_balance > 0 or s.endswith((")", "})", "])", "),", "},")):
            close_diff = (raw_up.count(")") + raw_up.count("}")) - (raw_up.count("(") + raw_up.count("{"))
            if s.startswith("}") and paren_balance <= 0 and not s.startswith("})"):
                break
            paren_balance += close_diff
            if paren_balance >= 0:
                attached.append(raw_up)
                up -= 1
                continue
        break
    attached.reverse()

    # Include the route line itself and continuation / following decorator & signature lines
    cur_line = lines[idx]
    attached.append(cur_line)
    cur_stripped = cur_line.strip()
    is_decorator_route = cur_stripped.startswith(("@", "#["))
    needs_next = is_decorator_route or (cur_line.count("(") > cur_line.count(")"))
    if needs_next:
        open_parens = cur_line.count("(") - cur_line.count(")")
        for down in range(idx + 1, min(len(lines), idx + 12)):
            nxt = lines[down]
            nxt_s = nxt.strip()
            if not nxt_s:
                break
            if _ROUTE_DECORATOR_LINE_RE.match(nxt_s):
                break
            if nxt_s == "}":
                break
            attached.append(nxt)
            open_parens += nxt.count("(") - nxt.count(")")
            if not is_decorator_route and open_parens <= 0:
                break
            if is_decorator_route and not nxt_s.startswith(("@", "#[")) and open_parens <= 0:
                if nxt_s.endswith(":") or "{" in nxt_s:
                    break

    return "\n".join(attached)


def _sanitize_window_for_guard_scan(window: str) -> str:
    """Strip comments, string literals, and handler method declaration names before guard token scanning."""
    no_c_comments = _overlay_imports.strip_c_comments_preserve_lines(window)
    out_lines: list[str] = []
    for raw_ln in no_c_comments.splitlines():
        stripped = raw_ln.strip()
        # Strip Python/Ruby `#` comments while preserving Rust `#[...]` attribute macros
        if not stripped.startswith("#[") and "#" in raw_ln:
            # Strip only `#` outside quotes by blanking strings first
            ln = _STRING_LITERAL_RE.sub('""', raw_ln)
            ln = ln.split("#", 1)[0]
        else:
            ln = _STRING_LITERAL_RE.sub('""', raw_ln)
        s = ln.strip()
        if not s.startswith(("@", "#[", "[")):
            ln = _HANDLER_DECL_NAME_RE.sub(r"\1\3", ln)
            ln = _BARE_METHOD_DECL_NAME_RE.sub(r"\1\3", ln)
        out_lines.append(ln)
    return "\n".join(out_lines)


def _route_auth_guards(text: str, route_line: int) -> tuple[str, ...]:
    """Extract auth/guard middleware or decorator tokens attached to `route_line`."""
    window = _route_decorator_window(text, route_line)
    if not window:
        return ()
    tokens: set[str] = set()
    for lm in _LARAVEL_AUTH_MW_RE.finditer(window):
        tokens.add(lm.group(0))
    sanitized = _sanitize_window_for_guard_scan(window)
    for m in _AUTH_GUARD_TOKEN_RE.finditer(sanitized):
        tokens.add(m.group(0))
    return tuple(sorted(tokens))


def _route_is_explicitly_public(text: str, route_line: int) -> bool:
    """True when `route_line` carries an explicit public annotation (`@Public`, `@AllowAnonymous`, `AllowAny`)."""
    window = _route_decorator_window(text, route_line)
    if not window:
        return False
    return _PUBLIC_ANNOTATION_RE.search(window) is not None


def _webhook_has_signature_verification(fpath: str, text: str, route_line: int) -> bool:
    """True when a webhook route handler verifies HMAC/webhook signatures."""
    lines = text.splitlines()
    if not lines or route_line <= 0 or route_line > len(lines):
        return False
    ext = _file_ext(fpath)
    lang = "py" if ext in _PY_EXTS else "js"
    idx = route_line - 1
    sig_start = route_line
    if lines[idx].strip().startswith(("@", "#[")):
        for scan in range(idx + 1, min(len(lines), idx + 12)):
            s = lines[scan].strip()
            if not s or s.startswith(("@", "#[")):
                continue
            sig_start = scan + 1
            break
    end_ln = _find_block_end_line(lines, sig_start, lang)
    block = "\n".join(lines[max(0, route_line - 1):min(len(lines), max(end_ln, route_line + 1))])
    if _WEBHOOK_VERIFY_RE.search(block):
        return True

    # If the route call delegates to a handler identifier defined in the same file (e.g. `router.post('/webhook', handleStripe)`),
    # inspect that local handler's body as well.
    route_sig_line = "\n".join(lines[idx:min(len(lines), idx + 3)])
    callee_names = set(re.findall(r"""(?:,\s*|\bthis\.)([A-Za-z_$][A-Za-z0-9_$]*)\b""", route_sig_line))
    for callee in sorted(callee_names):
        if callee in ("req", "res", "next", "request", "response", "ctx", "async", "function"):
            continue
        def_pat = re.compile(
            rf"""^[ \t]*(?:(?:export|async|public|private|protected|static)\s+)*(?:function\s+|def\s+|fn\s+)?{re.escape(callee)}\s*(?:=\s*(?:async\s*)?)?\(""",
            re.MULTILINE,
        )
        dm = def_pat.search(text)
        if dm is not None:
            fn_ln = text.count("\n", 0, dm.start()) + 1
            fn_end = _find_block_end_line(lines, fn_ln, lang)
            fn_body = "\n".join(lines[max(0, fn_ln - 1):min(len(lines), fn_end)])
            if _WEBHOOK_VERIFY_RE.search(fn_body):
                return True
    return False


def _extract_balanced_call_span(text: str, open_paren_pos: int, max_chars: int = 4000) -> tuple[str, int]:
    """Return `(body, close_paren_pos)` for matching `(...)` starting at `open_paren_pos`."""
    if open_paren_pos < 0 or open_paren_pos >= len(text) or text[open_paren_pos] != "(":
        return "", open_paren_pos
    depth = 1
    pos = open_paren_pos + 1
    end_limit = min(len(text), open_paren_pos + max_chars)
    in_quote: Optional[str] = None
    while pos < end_limit and depth > 0:
        ch = text[pos]
        if in_quote is not None:
            if ch == "\\" and pos + 1 < end_limit:
                pos += 2
                continue
            if ch == in_quote:
                in_quote = None
        else:
            if ch in ("'", '"', "`"):
                in_quote = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return text[open_paren_pos + 1:pos], pos
        pos += 1
    return text[open_paren_pos + 1:pos], pos


def _extract_balanced_call_body(text: str, open_paren_pos: int, max_chars: int = 4000) -> str:
    """Return substring inside matching `(...)` starting at `open_paren_pos`."""
    body, _ = _extract_balanced_call_span(text, open_paren_pos, max_chars=max_chars)
    return body


_CHAINED_EXCLUDE_RE = re.compile(r"\s*\.exclude\s*\(")
_API_VERSION_PREFIX_RE = re.compile(r"^/(?:api(?:/v\d+)?|v\d+)(?=/|$)", re.IGNORECASE)


def _paths_match_for_middleware_exclude(excluded_path: str, route_path: str) -> bool:
    """Exact normalized path match allowing only optional leading `/api` or `/vN` prefix differences."""
    if "*" in excluded_path:
        return False
    ex_norm = (_surfaces.normalize_api_path(excluded_path) or excluded_path.strip().lower()).rstrip("/") or "/"
    rt_norm = (_surfaces.normalize_api_path(route_path) or route_path.strip().lower()).rstrip("/") or "/"
    if ex_norm == rt_norm:
        return True
    ex_stripped = _API_VERSION_PREFIX_RE.sub("", ex_norm) or "/"
    rt_stripped = _API_VERSION_PREFIX_RE.sub("", rt_norm) or "/"
    return ex_stripped == rt_stripped


def _extract_middleware_exclusions(text: str) -> list[tuple[str, str, int, str]]:
    """Extract `(method, raw_path, line, middleware_name)` carved out of auth middleware."""
    cleaned = _overlay_imports.strip_c_comments_preserve_lines(text)
    out: list[tuple[str, str, int, str]] = []

    # 1. NestJS MiddlewareConsumer: `.apply(AuthMiddleware).exclude(...)[.exclude(...)]*`
    for m in _NEST_APPLY_EXCLUDE_RE.finditer(cleaned):
        mw_raw = m.group("mw").strip()
        if not _AUTH_MIDDLEWARE_NAME_RE.search(mw_raw):
            continue
        mw_name = " ".join(mw_raw.split())[:60]
        open_paren = m.end() - 1
        while True:
            body, close_paren = _extract_balanced_call_span(cleaned, open_paren)
            body_start = open_paren + 1
            # Parse object literals `{ path: '...', method: RequestMethod.GET }` first, then standalone strings
            obj_spans: list[tuple[int, int]] = []
            for om in re.finditer(r"\{[^{}]*\}", body):
                obj_spans.append((om.start(), om.end()))
                obj_text = om.group(0)
                pm = re.search(r"""\bpath\s*:\s*(['"`])([^'"`]+)\1""", obj_text)
                if pm is None:
                    continue
                raw_path = pm.group(2).strip()
                mm = re.search(r"""\bmethod\s*:\s*(?:RequestMethod\.)?([A-Za-z]+)""", obj_text)
                method = mm.group(1).upper() if mm else "ANY"
                if method == "ALL":
                    method = "ANY"
                ln = cleaned.count("\n", 0, body_start + om.start()) + 1
                out.append((method, raw_path, ln, mw_name))
            for sm in re.finditer(r"""(['"`])([^'"`]+)\1""", body):
                if any(a <= sm.start() < b for a, b in obj_spans):
                    continue
                raw_path = sm.group(2).strip()
                if not raw_path:
                    continue
                ln = cleaned.count("\n", 0, body_start + sm.start()) + 1
                out.append(("ANY", raw_path, ln, mw_name))
            if close_paren >= len(cleaned) or cleaned[close_paren] != ")":
                break
            nxt_excl = _CHAINED_EXCLUDE_RE.match(cleaned, close_paren + 1)
            if nxt_excl is None:
                break
            open_paren = nxt_excl.end() - 1

    # 2. Express/Fastify `.unless({ path: [...] })`
    for m in _EXPRESS_UNLESS_RE.finditer(cleaned):
        mw_raw = m.group("mw").strip()
        if not _AUTH_MIDDLEWARE_NAME_RE.search(mw_raw):
            continue
        mw_name = " ".join(mw_raw.split())[:60]
        open_paren = m.end() - 1
        body = _extract_balanced_call_body(cleaned, open_paren)
        body_start = open_paren + 1
        path_arr = re.search(r"""\bpath\s*:\s*\[([^\]]*)\]""", body, re.DOTALL)
        scan_slice = path_arr.group(1) if path_arr else body
        slice_offset = body_start + (path_arr.start(1) if path_arr else 0)
        obj_spans = []
        for om in re.finditer(r"\{[^{}]*\}", scan_slice):
            obj_spans.append((om.start(), om.end()))
            obj_text = om.group(0)
            um = re.search(r"""\b(?:url|path)\s*:\s*(['"`])([^'"`]+)\1""", obj_text)
            if um is None:
                continue
            raw_path = um.group(2).strip()
            mm = re.search(r"""\bmethods?\s*:\s*\[?\s*['"]([A-Za-z]+)['"]""", obj_text)
            method = mm.group(1).upper() if mm else "ANY"
            ln = cleaned.count("\n", 0, slice_offset + om.start()) + 1
            out.append((method, raw_path, ln, mw_name))
        for sm in re.finditer(r"""(['"`])(/[^'"`]*)\1""", scan_slice):
            if any(a <= sm.start() < b for a, b in obj_spans):
                continue
            raw_path = sm.group(2).strip()
            ln = cleaned.count("\n", 0, slice_offset + sm.start()) + 1
            out.append(("ANY", raw_path, ln, mw_name))

    # 3. Express/Fastify inline `.use(...)` / `.addHook(...)` callback that bypasses auth on specific paths
    for hm in _MW_HOOK_OPEN_RE.finditer(cleaned):
        open_paren = hm.end() - 1
        body = _extract_balanced_call_body(cleaned, open_paren, max_chars=2000)
        if not body or not _AUTH_MIDDLEWARE_NAME_RE.search(body):
            continue
        if "return" not in body:
            continue
        body_start = open_paren + 1
        mw_m = _AUTH_MIDDLEWARE_NAME_RE.search(body)
        mw_name = mw_m.group(0) if mw_m else "auth middleware"
        for cm in _MW_SKIP_PATH_COND_RE.finditer(body):
            tail = body[cm.end():cm.end() + 120]
            if re.search(r"\breturn\s*(?:next\s*\(\s*\)|;|\n|$)", tail):
                raw_path = cm.group(1).strip()
                ln = cleaned.count("\n", 0, body_start + cm.start()) + 1
                out.append(("ANY", raw_path, ln, mw_name))

    return out


def _is_sensitive_file(fpath: str, node_map: Mapping[str, _arch_engine.NodeArchInfo]) -> bool:
    ninfo = node_map.get(fpath)
    if ninfo is not None and (ninfo.tags & _SENSITIVE_TAGS):
        return True
    parts = re.split(r"[/._-]", fpath.lower())
    return any(tok in _SENSITIVE_PATH_TOKENS for tok in parts)


def _is_approved_sink_file(fpath: str, node_map: Mapping[str, _arch_engine.NodeArchInfo]) -> bool:
    ninfo = node_map.get(fpath)
    return ninfo is not None and bool(ninfo.tags & _APPROVED_SINK_TAGS)


def _logging_line(fpath: str, text: str) -> int:
    if _file_ext(fpath) in _CPP_EXTS:
        if __package__:
            from .lang.cpp.parser import call_targets
        else:
            from lang.cpp.parser import call_targets
        return next((line for name, line in call_targets(text)
                     if _EXTERNAL_LOG_CALL_RE.match(name + "(")), 0)
    match = _EXTERNAL_LOG_CALL_RE.search(text)
    return text.count("\n", 0, match.start()) + 1 if match else 0


def _unapproved_ext_sink_in_file(
    fpath: str,
    caps_by_file: Mapping[str, Sequence[tuple[str, int, str]]],
    external_pkgs_by_file: Mapping[str, Sequence[tuple[str, int]]],
    abs_root: str,
    text_cache: dict[str, Optional[str]],
    *,
    sink_memo: Optional[dict[str, Optional[tuple[str, int]]]] = None,
    gate_cache: Optional[Any] = None,
) -> Optional[tuple[str, int]]:
    """Return `(sink_kind, line)` if `fpath` talks to an external HTTP/logging sink, else None."""
    if sink_memo is not None and fpath in sink_memo:
        return sink_memo[fpath]
    res: Optional[tuple[str, int]] = None
    for cap_name, cap_line, _cap_ev in caps_by_file.get(fpath, ()):
        if cap_name == "http-client":
            res = ("http-client", max(1, cap_line))
            break
    if res is None:
        for pkg_target, pkg_line in external_pkgs_by_file.get(fpath, ()):
            low = pkg_target.lower()
            tail = low.split("/", 1)[1] if "/" in low else low[4:]
            for pat in _EXTERNAL_LOG_HTTP_PKGS:
                if tail == pat or tail.startswith(pat + "/") or low.endswith("/" + pat):
                    res = (f"external-sink:{tail}", max(1, pkg_line))
                    break
            if res is not None:
                break
    if res is None:
        cached_ln: Any = _UNSET_SENTINEL
        sha: Optional[str] = None
        if gate_cache is not None:
            sha = gate_cache.file_sha256(fpath)
            if sha:
                got = gate_cache.get_section(fpath, sha, "ext_log_call_ln")
                if got is not None:
                    cached_ln = got
        if cached_ln is not _UNSET_SENTINEL:
            if isinstance(cached_ln, int) and cached_ln > 0:
                res = ("external-logging", cached_ln)
        else:
            text = _read_disk_text(abs_root, fpath, text_cache)
            found_ln = _logging_line(fpath, text) if text is not None else 0
            if found_ln:
                res = ("external-logging", found_ln)
            if gate_cache is not None and sha:
                gate_cache.put_section(fpath, sha, "ext_log_call_ln", found_ln)
    if sink_memo is not None:
        sink_memo[fpath] = res
    return res


_UNSET_SENTINEL = object()


def _unapproved_ext_sink_in_text(
    fpath: str,
    text: str,
    overlay_ctx: _overlay_imports.OverlayContext,
) -> Optional[tuple[str, int]]:
    """Pure check for an external HTTP/logging sink in arbitrary `text` (used for pre-diff comparison)."""
    if _capabilities.supported(fpath):
        for c in _capabilities.detect(fpath, text):
            if not c.suspect and c.capability == "http-client":
                return ("http-client", max(1, c.line))
    for e in _extract_edges_from_text(overlay_ctx, fpath, text):
        if not e.target.startswith("pkg:"):
            continue
        low = e.target.lower()
        tail = low.split("/", 1)[1] if "/" in low else low[4:]
        for pat in _EXTERNAL_LOG_HTTP_PKGS:
            if tail == pat or tail.startswith(pat + "/") or low.endswith("/" + pat):
                return (f"external-sink:{tail}", max(1, e.line))
    line = _logging_line(fpath, text)
    if line:
        return ("external-logging", line)
    return None


def _evaluate_security_family(
    abs_root: str,
    surf_inventory: Optional[_surfaces.SurfaceInventory],
    diff_ctx: Optional[_GitDiffContext],
    scoped_files: Optional[set[str]],
    node_map: Mapping[str, _arch_engine.NodeArchInfo],
    caps_by_file: dict[str, list[tuple[str, int, str]]],
    external_pkgs_by_file: dict[str, list[tuple[str, int]]],
    scanned_sinks: set[str],
    known_files: set[str],
    overlay_ctx: _overlay_imports.OverlayContext,
    fwd_adj: Mapping[str, set[str]],
    rev_adj: Mapping[str, set[str]],
    text_cache: dict[str, Optional[str]],
    base_cache: dict[str, Optional[str]],
    sec_svc_resolver: Optional[_surfaces.ServiceResolver] = None,
    raw_config: Optional[Mapping[str, Any]] = None,
    jobs: int = 1,
    gate_cache: Optional[Any] = None,
) -> list[QualityGateFinding]:
    findings: list[QualityGateFinding] = []
    resolve_sec_svc = sec_svc_resolver or (lambda rel: _surfaces.default_service_for_file(rel))

    # 7a. SEC001: Two-level auth guard baseline (controller/sibling + service/app),
    # sensitive-path escalation, webhook HMAC verification, and middleware exclusion checks.
    code_routes: list[_surfaces.BackendRoute] = []
    router_wide_auth: dict[str, bool] = {}
    controller_public: dict[str, bool] = {}
    route_guards: dict[tuple[str, int, str, str], tuple[str, ...]] = {}
    route_explicit_public: dict[tuple[str, int, str, str], bool] = {}
    route_webhook_verified: dict[tuple[str, int, str, str], bool] = {}
    route_service: dict[str, str] = {}

    if surf_inventory is not None and surf_inventory.backend_api:
        # Exclude OpenAPI spec routes (only inspect real backend handler files)
        code_routes = [r for r in surf_inventory.backend_api if r.framework != "openapi"]
        by_file: dict[str, list[_surfaces.BackendRoute]] = defaultdict(list)
        by_dir: dict[str, list[_surfaces.BackendRoute]] = defaultdict(list)
        by_service: dict[str, list[_surfaces.BackendRoute]] = defaultdict(list)
        for r in code_routes:
            svc = route_service.get(r.file)
            if svc is None:
                svc = resolve_sec_svc(r.file)
                route_service[r.file] = svc
            by_file[r.file].append(r)
            by_dir[r.file.rpartition("/")[0]].append(r)
            by_service[svc].append(r)

        for r in code_routes:
            text = _read_disk_text(abs_root, r.file, text_cache) or ""
            if r.file not in router_wide_auth:
                router_wide_auth[r.file] = bool(_ROUTER_LEVEL_AUTH_RE.search(text))
                controller_public[r.file] = (
                    bool(_CONTROLLER_PUBLIC_RE.search(text))
                    or _is_public_route_tagged(r.file, node_map)
                )
            rkey = (r.file, r.line, r.method, r.path)
            route_guards[rkey] = _route_auth_guards(text, r.line)
            route_explicit_public[rkey] = controller_public[r.file] or _route_is_explicitly_public(text, r.line)
            if _WEBHOOK_ROUTE_PATH_RE.search(r.path):
                route_webhook_verified[rkey] = _webhook_has_signature_verification(r.file, text, r.line)

        def _is_guarded_route(rt: _surfaces.BackendRoute) -> bool:
            rk = (rt.file, rt.line, rt.method, rt.path)
            return router_wide_auth.get(rt.file, False) or bool(route_guards.get(rk, ()))

        def _is_exempt_public_route(rt: _surfaces.BackendRoute) -> bool:
            rk = (rt.file, rt.line, rt.method, rt.path)
            if route_explicit_public.get(rk, False):
                return True
            if _SENSITIVE_ROUTE_PATH_RE.search(rt.path):
                return False
            return bool(_PUBLIC_ROUTE_PATH_RE.search(rt.path))

        def _is_baseline_eligible(rt: _surfaces.BackendRoute) -> bool:
            return not _is_exempt_public_route(rt) and not _WEBHOOK_ROUTE_PATH_RE.search(rt.path)

        for r in code_routes:
            if scoped_files is not None and r.file not in scoped_files:
                continue
            if diff_ctx is not None and r.file not in diff_ctx.added_files:
                added_lns = set(diff_ctx.added_lines.get(r.file, {}).keys())
                # Only check routes added or modified in the diff
                if not any(abs(r.line - ln) <= 2 for ln in added_lns):
                    continue
            rkey = (r.file, r.line, r.method, r.path)
            if _is_exempt_public_route(r):
                continue
            if _is_guarded_route(r):
                continue

            # Webhook routes: require HMAC/signature verification (or explicit @Public() / auth guard)
            if _WEBHOOK_ROUTE_PATH_RE.search(r.path):
                if route_webhook_verified.get(rkey, False):
                    continue
                fp = make_fingerprint("SEC003", "security", r.file, f"{r.method} {r.path}", "webhook-unverified")
                findings.append(QualityGateFinding(
                    rule_id="SEC003",
                    family="security",
                    severity="error",
                    file=r.file,
                    line=max(1, r.line),
                    end_line=max(1, r.line),
                    symbol=f"{r.method} {r.path}",
                    message=(
                        f"Webhook route '{r.method} {r.path}' in '{r.file}:{r.line}' "
                        f"lacks signature/HMAC verification and auth guard"
                    ),
                    hint=(
                        f"Verify webhook signature (HMAC/timingSafeEqual/constructEvent) on '{r.method} {r.path}' "
                        f"or annotate explicitly with @Public()."
                    ),
                    fingerprint=fp,
                    metadata={
                        "method": r.method,
                        "path": r.path,
                        "baseline_scope": "webhook-unverified",
                        "webhook_unverified": True,
                    },
                ))
                continue

            # Level 1: Per-controller/file (or same-dir) sibling baseline (>= 70%)
            file_siblings = [
                s for s in by_file[r.file]
                if not (s.file == r.file and s.line == r.line and s.method == r.method and s.path == r.path)
                and _is_baseline_eligible(s)
            ]
            siblings = file_siblings if len(file_siblings) >= 2 else [
                s for s in by_dir[r.file.rpartition("/")[0]]
                if not (s.file == r.file and s.line == r.line and s.method == r.method and s.path == r.path)
                and _is_baseline_eligible(s)
            ]

            emitted = False
            if len(siblings) >= 2:
                guarded_siblings: list[_surfaces.BackendRoute] = []
                sibling_guard_names: set[str] = set()
                for s in siblings:
                    s_guards = route_guards[(s.file, s.line, s.method, s.path)]
                    if _is_guarded_route(s):
                        guarded_siblings.append(s)
                        sibling_guard_names.update(s_guards)

                ratio = len(guarded_siblings) / len(siblings)
                if len(guarded_siblings) >= 2 and ratio + 1e-9 >= 0.70:
                    guard_preview = ", ".join(sorted(sibling_guard_names)[:3]) or "auth middleware"
                    fp = make_fingerprint("SEC001", "security", r.file, f"{r.method} {r.path}", "missing-auth-guard")
                    findings.append(QualityGateFinding(
                        rule_id="SEC001",
                        family="security",
                        severity="error",
                        file=r.file,
                        line=max(1, r.line),
                        end_line=max(1, r.line),
                        symbol=f"{r.method} {r.path}",
                        message=(
                            f"Route '{r.method} {r.path}' in '{r.file}:{r.line}' is missing auth/guard "
                            f"present on {len(guarded_siblings)}/{len(siblings)} ({int(round(ratio * 100))}%) sibling routes"
                        ),
                        hint=f"Add auth guard ({guard_preview}) to '{r.method} {r.path}' or explicitly allowlist public access.",
                        fingerprint=fp,
                        metadata={
                            "method": r.method,
                            "path": r.path,
                            "baseline_scope": "sibling",
                            "guarded_siblings": len(guarded_siblings),
                            "total_siblings": len(siblings),
                            "sibling_guard_ratio": round(ratio, 4),
                            "sibling_guards": sorted(sibling_guard_names)[:5],
                        },
                    ))
                    emitted = True

            if emitted:
                continue

            is_sensitive_path = bool(_SENSITIVE_ROUTE_PATH_RE.search(r.path))
            is_sensitive_file = _is_sensitive_controller_filename(r.file)

            # Level 2: Service/app-wide baseline fallback when controller has 0% guarded routes
            controller_guarded_count = sum(
                1 for s in by_file[r.file]
                if _is_baseline_eligible(s) and _is_guarded_route(s)
            )
            svc = route_service.get(r.file, "root")
            peer_service_routes = [
                s for s in by_service[svc]
                if s.file != r.file and _is_baseline_eligible(s)
            ]
            if controller_guarded_count == 0 and peer_service_routes:
                guarded_service_routes: list[_surfaces.BackendRoute] = []
                service_guard_names: set[str] = set()
                for s in peer_service_routes:
                    if _is_guarded_route(s):
                        guarded_service_routes.append(s)
                        service_guard_names.update(route_guards[(s.file, s.line, s.method, s.path)])
                svc_ratio = len(guarded_service_routes) / len(peer_service_routes)
                if len(guarded_service_routes) >= 3 and svc_ratio + 1e-9 >= 0.50:
                    guard_preview = ", ".join(sorted(service_guard_names)[:3]) or "auth middleware"
                    fp = make_fingerprint("SEC003", "security", r.file, f"{r.method} {r.path}", "service-baseline")
                    findings.append(QualityGateFinding(
                        rule_id="SEC003",
                        family="security",
                        severity="error",
                        file=r.file,
                        line=max(1, r.line),
                        end_line=max(1, r.line),
                        symbol=f"{r.method} {r.path}",
                        message=(
                            f"Route '{r.method} {r.path}' in '{r.file}:{r.line}' is missing auth/guard "
                            f"(0% guarded routes in file vs {int(round(svc_ratio * 100))}% service baseline "
                            f"across {len(guarded_service_routes)}/{len(peer_service_routes)} routes in '{svc}')"
                        ),
                        hint=f"Add auth guard ({guard_preview}) to '{r.file}' or annotate public routes explicitly with @Public().",
                        fingerprint=fp,
                        metadata={
                            "method": r.method,
                            "path": r.path,
                            "baseline_scope": "service",
                            "service": svc,
                            "controller_guard_ratio": 0.0,
                            "service_guard_ratio": round(svc_ratio, 4),
                            "service_guarded_routes": len(guarded_service_routes),
                            "service_total_routes": len(peer_service_routes),
                            "service_guards": sorted(service_guard_names)[:5],
                            "sensitive_path": is_sensitive_path or is_sensitive_file,
                        },
                    ))
                    emitted = True

            if emitted:
                continue

            # Sensitive-path / privileged controller escalation (independent of sibling/service ratio)
            if is_sensitive_path or is_sensitive_file:
                reason_kind = "sensitive route path" if is_sensitive_path else "privileged controller filename"
                fp = make_fingerprint("SEC003", "security", r.file, f"{r.method} {r.path}", "sensitive-path")
                findings.append(QualityGateFinding(
                    rule_id="SEC003",
                    family="security",
                    severity="error",
                    file=r.file,
                    line=max(1, r.line),
                    end_line=max(1, r.line),
                    symbol=f"{r.method} {r.path}",
                    message=(
                        f"Privileged route '{r.method} {r.path}' in '{r.file}:{r.line}' ({reason_kind}) "
                        f"has zero auth, mTLS, or API-key guards"
                    ),
                    hint=(
                        f"Protect '{r.method} {r.path}' with an auth/mTLS/API-key/internal guard "
                        f"or annotate explicitly with @Public() if intentionally public."
                    ),
                    fingerprint=fp,
                    metadata={
                        "method": r.method,
                        "path": r.path,
                        "baseline_scope": "sensitive-path",
                        "sensitive_path": is_sensitive_path,
                        "sensitive_filename": is_sensitive_file,
                    },
                ))

    # 7a-ii. SEC001 middleware exclusion check (NestJS MiddlewareConsumer.exclude, Express/Fastify exclusions)
    mw_candidate_files = sorted(
        f for f in (scoped_files if scoped_files is not None else known_files)
        if not f.startswith("pkg:") and not _is_non_prod_file(f) and _file_ext(f) in _JS_EXTS
    )
    for mw_file in mw_candidate_files:
        exclusions: list[tuple[str, str, int, str]]
        sha_mw: Optional[str] = None
        if gate_cache is not None and gate_cache.enabled:
            sha_mw = gate_cache.file_sha256(mw_file)
            if sha_mw is None:
                continue
            cached_mw = gate_cache.get_section(mw_file, sha_mw, "sec_mw_excl")
            if isinstance(cached_mw, list):
                if not cached_mw:
                    continue
                exclusions = [(str(x[0]), str(x[1]), int(x[2]), str(x[3])) for x in cached_mw]
                mw_text = _read_disk_text(abs_root, mw_file, text_cache) or ""
            else:
                mw_text = _read_disk_text(abs_root, mw_file, text_cache) or ""
                if not mw_text or not any(tok in mw_text for tok in (".exclude(", ".unless(", ".use(", ".addHook(")):
                    gate_cache.put_section(mw_file, sha_mw, "sec_mw_excl", [])
                    continue
                exclusions = _extract_middleware_exclusions(mw_text)
                gate_cache.put_section(mw_file, sha_mw, "sec_mw_excl", [list(e) for e in exclusions])
                if not exclusions:
                    continue
        else:
            mw_text = _read_disk_text(abs_root, mw_file, text_cache) or ""
            if not mw_text:
                continue
            if not any(tok in mw_text for tok in (".exclude(", ".unless(", ".use(", ".addHook(")):
                continue
            exclusions = _extract_middleware_exclusions(mw_text)
            if not exclusions:
                continue
        mw_lines = mw_text.splitlines()
        mw_svc = resolve_sec_svc(mw_file)
        added_lns_mw = set(diff_ctx.added_lines.get(mw_file, {}).keys()) if (
            diff_ctx is not None and mw_file not in diff_ctx.added_files
        ) else None
        for ex_method, raw_ex_path, ex_line, mw_name in exclusions:
            if added_lns_mw is not None:
                if not any(abs(ex_line - ln) <= 2 for ln in added_lns_mw):
                    continue
            norm_ex_path = "/" + raw_ex_path.strip().lstrip("/")
            if norm_ex_path == "/":
                continue
            if not _SENSITIVE_ROUTE_PATH_RE.search(norm_ex_path) and _PUBLIC_ROUTE_PATH_RE.search(norm_ex_path):
                continue
            if _is_public_route_tagged(mw_file, node_map):
                continue
            # Check inline `@Public` / `public-route` comment on exclude line or preceding line
            ctx_comment = "\n".join(mw_lines[max(0, ex_line - 2):min(len(mw_lines), ex_line)])
            if re.search(r"(?:@Public|public-route|public_route)", ctx_comment, re.IGNORECASE):
                continue
            # Check if matching routes in the same service (strict path + compatible HTTP method) are exempt
            matching_routes = [
                cr for cr in code_routes
                if route_service.get(cr.file, resolve_sec_svc(cr.file)) == mw_svc
                and _paths_match_for_middleware_exclude(norm_ex_path, cr.path)
                and (ex_method == "ANY" or cr.method == "ANY" or cr.method == ex_method)
            ]
            matched_exempt = bool(matching_routes) and all(
                (
                    route_explicit_public.get((cr.file, cr.line, cr.method, cr.path), False)
                    or router_wide_auth.get(cr.file, False)
                    or bool(route_guards.get((cr.file, cr.line, cr.method, cr.path), ()))
                    or _is_public_route_tagged(cr.file, node_map)
                    or route_webhook_verified.get((cr.file, cr.line, cr.method, cr.path), False)
                )
                for cr in matching_routes
            )
            if matched_exempt:
                continue
            fp = make_fingerprint("SEC003", "security", mw_file, f"{ex_method} {norm_ex_path}", "middleware-exclude")
            findings.append(QualityGateFinding(
                rule_id="SEC003",
                family="security",
                severity="error",
                file=mw_file,
                line=max(1, ex_line),
                end_line=max(1, ex_line),
                symbol=f"{ex_method} {norm_ex_path}",
                message=(
                    f"Auth middleware '{mw_name}' excludes route '{ex_method} {norm_ex_path}' "
                    f"in '{mw_file}:{ex_line}' without explicit @Public() or 'public-route' tag"
                ),
                hint=(
                    f"Remove '{norm_ex_path}' from auth middleware exclusions, guard the target handler directly, "
                    f"annotate it with @Public(), or tag the module with 'public-route' in .wingbox/config.yaml."
                ),
                fingerprint=fp,
                metadata={
                    "method": ex_method,
                    "path": norm_ex_path,
                    "middleware": mw_name,
                    "baseline_scope": "middleware-exclude",
                },
            ))

    # 7a-iii. Wave-2 graph/AST security rules: SEC004, SEC005, SEC006, SEC007
    sec_cfg = _security_graph_gates.load_security_config(raw_config=raw_config, root=abs_root)
    sec_scoped = sorted(scoped_files) if scoped_files is not None else sorted(known_files)
    sec_graph_findings = _security_graph_gates.evaluate_security_graph_gates(
        abs_root,
        scoped_files=sec_scoped,
        all_files=sorted(known_files),
        surf_inventory=surf_inventory,
        fwd_adj=fwd_adj,
        node_map=node_map,
        caps_by_file=caps_by_file,
        diff_ctx=diff_ctx,
        config=sec_cfg,
        read_file=lambda rel: _read_disk_text(abs_root, rel, text_cache),
        jobs=jobs,
        gate_cache=gate_cache,
    )
    for sgf in sec_graph_findings:
        findings.append(_coerce_finding(sgf))

    # 7b. SEC002: New transitive edge from auth/secret/PII module to unapproved external HTTP/logging sink
    ext_sink_memo: dict[str, Optional[tuple[str, int]]] = {}
    all_known_prod = sorted(
        f for f in (set(fwd_adj.keys()) | set(rev_adj.keys()) | set(node_map.keys()))
        if not f.startswith("pkg:") and not _is_test_file(f)
    )
    sensitive_files = [f for f in all_known_prod if _is_sensitive_file(f, node_map)]
    if not sensitive_files:
        return findings

    # In --diff mode, strictly detect ONLY paths using a NEW import edge or NEW sink introduced by the diff!
    new_internal_edges: set[tuple[str, str]] = set()
    new_sink_files: set[str] = set()
    if diff_ctx is not None:
        for rel in diff_ctx.changed_files:
            if _is_test_file(rel):
                continue
            after_text = _read_disk_text(abs_root, rel, text_cache)
            if after_text is None:
                continue
            after_internal = {t for t in fwd_adj.get(rel, ()) if not _is_test_file(t)}
            _ensure_file_sinks_loaded(
                abs_root, rel, caps_by_file, external_pkgs_by_file,
                scanned_sinks, known_files, overlay_ctx, text_cache,
            )
            after_sink = _unapproved_ext_sink_in_file(
                rel, caps_by_file, external_pkgs_by_file, abs_root, text_cache,
                sink_memo=ext_sink_memo, gate_cache=gate_cache,
            )
            if rel in diff_ctx.added_files:
                before_internal: set[str] = set()
                before_sink: Optional[tuple[str, int]] = None
            else:
                before_text = _git_show_file(abs_root, diff_ctx.diff_ref, rel, base_cache)
                if before_text is None:
                    before_internal = set()
                    before_sink = None
                else:
                    before_edges = _extract_edges_from_text(overlay_ctx, rel, before_text)
                    before_internal = {
                        _norm_rel(e.target) for e in before_edges
                        if not e.is_mock and not e.target.startswith("pkg:") and _norm_rel(e.target) != rel
                    }
                    before_sink = _unapproved_ext_sink_in_text(rel, before_text, overlay_ctx)
            for tgt in after_internal - before_internal:
                new_internal_edges.add((rel, tgt))
            if after_sink is not None and (before_sink is None or before_sink[0] != after_sink[0]):
                new_sink_files.add(rel)

        # If the diff added NO new import edges and NO new external sinks, 0 new SEC002 paths exist.
        if not new_internal_edges and not new_sink_files:
            return findings

        seed_nodes = {u for u, _ in new_internal_edges} | new_sink_files
        ancestors: set[str] = set(seed_nodes)
        q: deque[str] = deque(seed_nodes)
        while q:
            cur = q.popleft()
            for parent in rev_adj.get(cur, ()):
                if parent not in ancestors and not _is_test_file(parent):
                    ancestors.add(parent)
                    q.append(parent)
        check_sensitive = [f for f in sensitive_files if f in ancestors]
    elif scoped_files is not None:
        ancestors = set(scoped_files)
        q = deque(scoped_files)
        while q:
            cur = q.popleft()
            for parent in rev_adj.get(cur, ()):
                if parent not in ancestors and not _is_test_file(parent):
                    ancestors.add(parent)
                    q.append(parent)
        check_sensitive = [f for f in sensitive_files if f in ancestors]
    else:
        check_sensitive = sensitive_files

    for src in check_sensitive:
        if _is_approved_sink_file(src, node_map):
            continue
        parent_map: dict[str, Optional[str]] = {src: None}
        queue: deque[str] = deque([src])
        seen_sinks: set[tuple[str, str]] = set()

        while queue:
            cur = queue.popleft()
            if _is_approved_sink_file(cur, node_map):
                continue
            _ensure_file_sinks_loaded(
                abs_root, cur, caps_by_file, external_pkgs_by_file,
                scanned_sinks, known_files, overlay_ctx, text_cache,
            )
            sink = _unapproved_ext_sink_in_file(
                cur, caps_by_file, external_pkgs_by_file, abs_root, text_cache,
                sink_memo=ext_sink_memo, gate_cache=gate_cache,
            )
            if sink is not None:
                sink_kind, sink_line = sink
                if (sink_kind, cur) not in seen_sinks:
                    path: list[str] = []
                    node: Optional[str] = cur
                    while node is not None:
                        path.append(node)
                        node = parent_map[node]
                    path.reverse()
                    if diff_ctx is not None:
                        uses_new = (cur in new_sink_files) or any(
                            (path[i], path[i + 1]) in new_internal_edges for i in range(len(path) - 1)
                        )
                        if not uses_new:
                            continue
                    elif scoped_files is not None and not (set(path) & scoped_files):
                        continue
                    seen_sinks.add((sink_kind, cur))
                    chain_str = " -> ".join(path)
                    is_direct = len(path) == 1
                    msg = (
                        f"Sensitive module '{src}' directly invokes unapproved {sink_kind} sink at line {sink_line}"
                        if is_direct else
                        f"Sensitive module '{src}' transitively reaches unapproved {sink_kind} sink at '{cur}:{sink_line}' via {chain_str}"
                    )
                    fp = make_fingerprint("SEC002", "security", src, "", f"{sink_kind}@{cur}")
                    findings.append(QualityGateFinding(
                        rule_id="SEC002",
                        family="security",
                        severity="error",
                        file=src,
                        line=sink_line if is_direct else 1,
                        end_line=sink_line if is_direct else 1,
                        symbol="",
                        message=msg,
                        hint=(
                            f"Remove unapproved external sink path {chain_str} from sensitive module '{src}' "
                            f"or route through an approved audit/telemetry boundary."
                        ),
                        fingerprint=fp,
                        metadata={
                            "sink_kind": sink_kind,
                            "sink_file": cur,
                            "sink_line": sink_line,
                            "transitive": not is_direct,
                            "path": path,
                        },
                    ))
            for nxt in sorted(fwd_adj.get(cur, ())):
                if nxt not in parent_map and not _is_test_file(nxt):
                    parent_map[nxt] = cur
                    queue.append(nxt)

    return findings


# ---------------------------------------------------------------------------
# Main public entrypoint: `run_quality_gates(...)`
# ---------------------------------------------------------------------------

def _fast_layer_context(
    abs_root: str,
    parsed_cfg: Optional[_arch_config.ConfigOk],
    node_map: Mapping[str, _arch_engine.NodeArchInfo],
    graph: _cgs.CodeGraph,
    nid_to_file: Mapping[str, str],
) -> tuple[
    dict[str, tuple[str, str, bool]],
    dict[str, dict[str, _capabilities.CapabilityRule]],
    _surfaces.ServiceResolver,
]:
    """O(V) layer, capability-rule, and service resolver using config.yaml and graph.labels only.

    Never invokes full-repo fuzzy `detect_plan()` / Levenshtein so large monorepos stay sub-second.
    """
    layer_by_file: dict[str, tuple[str, str, bool]] = {}
    rules_by_part: dict[str, dict[str, _capabilities.CapabilityRule]] = {}
    configured_roots: list[str] = []

    if parsed_cfg is not None:
        for p in parsed_cfg.parts:
            if p.path and p.path not in ("", "."):
                configured_roots.append(p.path)
            if p.capabilities:
                rules_by_part[p.path] = {r.capability: r for r in p.capabilities}
        if parsed_cfg.arch is not None:
            for mod in parsed_cfg.arch.modules:
                if mod.root and mod.root not in ("", "."):
                    configured_roots.append(mod.root)

    # Read pre-computed labels & capability rules directly from the loaded CodeGraph (O(V))
    if getattr(graph, "arch_capabilities", None):
        for part_path, cap_map in graph.arch_capabilities.items():
            target_map = rules_by_part.setdefault(part_path, {})
            for cap_name, fact in cap_map.items():
                target_map.setdefault(
                    cap_name,
                    _capabilities.CapabilityRule(
                        capability=cap_name,
                        allowed_in=tuple(x for x in fact.allowed if x),
                        forbidden_in=tuple(x for x in fact.forbidden if x),
                        fix=fact.fix,
                    ),
                )
    if getattr(graph, "labels", None):
        for nid, lbl in graph.labels.items():
            fpath = nid_to_file.get(nid)
            if not fpath:
                continue
            if lbl.layer and lbl.layer not in ("none", "unplaced", "other"):
                is_comp = bool(getattr(lbl, "composition_root", getattr(lbl, "root", False)))
                layer_by_file[fpath] = (lbl.part, lbl.layer, is_comp)

    for rel, info in node_map.items():
        if info.layer:
            prev = layer_by_file.get(rel)
            part_path = info.part or (prev[0] if prev else ".")
            layer_by_file[rel] = (part_path, info.layer, info.role == "composition-root")

    return layer_by_file, rules_by_part, _surfaces.make_service_resolver(configured_roots)


_SURFACE_CODE_EXTS: frozenset[str] = frozenset({
    ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts",
    ".vue", ".svelte", ".py", ".go", ".rs", ".sql", ".prisma",
})
_SURFACE_FRONTEND_EXTS: frozenset[str] = frozenset({
    ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts", ".vue", ".svelte",
})
_SURFACE_MAX_FILE_BYTES: int = 512 * 1024

_BACKEND_ROUTE_NEEDLES: tuple[bytes, ...] = (
    b"@Get(", b"@Post(", b"@Put(", b"@Patch(", b"@Delete(", b"@All(", b"@Controller",
    b".get(", b".post(", b".put(", b".patch(", b".delete(", b".route(",
    b".GET(", b".POST(", b".PUT(", b".PATCH(", b".DELETE(", b".Any(",
    b".Get(", b".Post(", b".Put(", b".Patch(", b".Delete(", b".Handle(",
    b"#[get(", b"#[post(", b"#[put(", b"#[patch(", b"#[delete(",
    b"@app.", b"@router.", b"APIRouter", b"Blueprint", b"django.urls",
    b"HandleFunc", b"export async function GET",
    b"export async function POST", b"export function GET", b"export function POST",
    b"axum::", b"actix_web", b"openapi", b"swagger",
)
_FRONTEND_CALL_NEEDLES: tuple[bytes, ...] = (
    b"fetch(", b"axios", b"$fetch", b"ky.", b"apiClient", b"httpClient",
    b".get(", b".post(", b".put(", b".patch(", b".delete(", b"/api/",
)
_DATA_ACCESS_NEEDLES: tuple[bytes, ...] = (
    b"CREATE TABLE", b"create table", b"model ", b"SELECT ", b"select ",
    b"INSERT ", b"insert ", b"UPDATE ", b"update ", b"DELETE FROM", b"delete from",
    b"prisma.", b"@Entity", b"__tablename__", b"Table(", b"knex(", b"sqlx",
    b"diesel", b"gorm", b"drizzle", b"createQueryBuilder",
)


def _prefilter_surface_candidates(
    abs_root: str,
    candidate_files: Sequence[str],
    scoped_set: set[str],
    *,
    need_backend: bool,
    need_frontend: bool,
    need_data_def: bool,
    need_data_query: bool,
    route_tokens: frozenset[str],
    table_tokens: frozenset[str],
    caps_by_file: Mapping[str, Sequence[tuple[str, int, str]]],
    gate_cache: Optional[Any] = None,
) -> list[str]:
    """Ultra-fast byte-level pre-filter before `_surfaces.extract_surfaces(...)`.

    Skips test/mock/non-code/asset/i18n/>512KB files and avoids char-by-char comment
    stripping on thousands of unrelated UI/business files on huge monorepos.
    """
    selected: list[str] = []
    route_token_bytes = tuple(tok.encode("utf-8", errors="ignore") for tok in route_tokens if len(tok) >= 3)
    table_token_bytes = tuple(tok.encode("utf-8", errors="ignore") for tok in table_tokens if len(tok) >= 3)

    for rel in candidate_files:
        if rel in scoped_set:
            selected.append(rel)
            continue
        if _is_non_prod_file(rel) or _surfaces._is_test_or_support_file(rel):
            continue
        is_openapi = _surfaces._is_openapi_candidate_path(rel)
        ext = _file_ext(rel)
        if not is_openapi and ext not in _SURFACE_CODE_EXTS:
            continue
        full = os.path.join(abs_root, rel)
        try:
            st = os.stat(full)
        except OSError:
            continue
        if not os.path.isfile(full) or st.st_size == 0 or st.st_size > _SURFACE_MAX_FILE_BYTES:
            continue

        # Fast-path always include OpenAPI specs when backend routes are needed, and .sql/.prisma for data
        if is_openapi:
            if need_backend:
                selected.append(rel)
            continue
        if ext in (".sql", ".prisma"):
            if need_data_def or need_data_query:
                selected.append(rel)
            continue

        # Fast-path via already-indexed graph capabilities
        fcaps = {c[0] for c in caps_by_file.get(rel, ())}
        if need_backend and (fcaps & {"framework", "http-response"}):
            selected.append(rel)
            continue
        if (need_data_def or need_data_query) and (fcaps & {"sql", "db-client"}):
            selected.append(rel)
            continue

        # Restrict frontend-only search to frontend extensions
        can_be_backend = need_backend and ext in (*_JS_EXTS, ".py", ".go", ".rs")
        can_be_frontend = need_frontend and ext in _SURFACE_FRONTEND_EXTS
        can_be_data = need_data_def or need_data_query
        if not (can_be_backend or can_be_frontend or can_be_data):
            continue

        # Fast-path per-file SHA-256 prefilter cache when no custom route/table token filter is active
        use_pf_cache = (
            gate_cache is not None
            and gate_cache.enabled
            and not route_token_bytes
            and not table_token_bytes
        )
        pf_key = f"surf_pf:{int(can_be_backend)}{int(can_be_frontend)}{int(can_be_data)}"
        pf_sha: Optional[str] = None
        if use_pf_cache:
            pf_sha = gate_cache.file_sha256(rel)
            if pf_sha is None:
                continue
            cached_keep = gate_cache.get_section(rel, pf_sha, pf_key)
            if isinstance(cached_keep, bool):
                if cached_keep:
                    selected.append(rel)
                continue

        try:
            with open(full, "rb") as fh:
                fstat = os.fstat(fh.fileno())
                raw = fh.read()
        except OSError:
            continue
        if gate_cache is not None and gate_cache.enabled and rel not in gate_cache._run_sha256:
            gate_cache._run_sha256[rel] = _gate_cache.sha256_bytes(raw)
            gate_cache._run_stat[rel] = (fstat.st_size, fstat.st_mtime_ns)
        if pf_sha is None and use_pf_cache:
            pf_sha = gate_cache._run_sha256.get(rel)

        keep = False
        if can_be_backend:
            if any(n in raw for n in _BACKEND_ROUTE_NEEDLES):
                keep = True
        if not keep and can_be_frontend:
            if any(n in raw for n in _FRONTEND_CALL_NEEDLES):
                if not route_token_bytes:
                    keep = True
                else:
                    low_raw = raw.lower()
                    if any(rt in low_raw for rt in route_token_bytes):
                        keep = True
        if not keep and can_be_data:
            if any(n in raw for n in _DATA_ACCESS_NEEDLES):
                if not table_token_bytes:
                    keep = True
                else:
                    low_raw = raw.lower()
                    if any(tt in low_raw for tt in table_token_bytes):
                        keep = True
        if use_pf_cache and pf_sha:
            gate_cache.put_section(rel, pf_sha, pf_key, keep)
        if keep:
            selected.append(rel)

    return sorted(set(selected))


def _extract_scoped_or_needed_surfaces(
    abs_root: str,
    checks_run: Sequence[str],
    scoped_list: Optional[list[str]],
    changed_prod_files: Sequence[str],
    all_known_sorted: Sequence[str],
    layer_by_file: Mapping[str, tuple[str, str, bool]],
    cap_rules_by_part: Mapping[str, Mapping[str, _capabilities.CapabilityRule]],
    caps_by_file: Mapping[str, Sequence[tuple[str, int, str]]],
    svc_resolver: _surfaces.ServiceResolver,
    text_cache: dict[str, Optional[str]],
    *,
    include_surfaces: bool,
    strict: bool,
    sec_svc_resolver: Optional[_surfaces.ServiceResolver] = None,
    jobs: int = 1,
    gate_cache: Optional[Any] = None,
) -> tuple[Optional[_surfaces.SurfacesResult], Optional[_surfaces.SurfaceInventory]]:
    """Extract only the 3-surface slice needed by `checks_run` without slow full-repo `detect_plan()`.

    - On diff/files PRs that touch no routes/API calls/SQL, avoids reading the whole repository!
    - For `wiring` (`INSP004`) and `security` (`SEC001`), only scans changed files + sibling route dirs!
    - When cross-file surface matching IS needed, pre-filters candidates with O(1) byte substring
      checks before running `_surfaces.extract_surfaces(...)`, keeping 17MB monorepos sub-2s!
    """
    need_surf_family = "surfaces" in checks_run
    need_cov_surfaces = "coverage" in checks_run and include_surfaces
    need_wiring_routes = "wiring" in checks_run
    need_sec_routes = "security" in checks_run
    need_risk_bridge = "risk" in checks_run and len(changed_prod_files) >= 3

    if not (need_surf_family or need_cov_surfaces or need_wiring_routes or need_sec_routes or need_risk_bridge):
        return None, None

    reader = lambda rel: _read_disk_text(abs_root, rel, text_cache)

    # Full repo mode (no --diff and no --files): pre-filter repo files before extraction
    if scoped_list is None:
        all_repo_files = list(_surfaces.list_files(abs_root, _surfaces._SKIP_DIRS, frozenset()))
        filtered_all = _prefilter_surface_candidates(
            abs_root, all_repo_files, set(),
            need_backend=True, need_frontend=True, need_data_def=True, need_data_query=True,
            route_tokens=frozenset(), table_tokens=frozenset(), caps_by_file=caps_by_file,
            gate_cache=gate_cache,
        )
        inv, surf_caps = _surfaces.extract_surfaces(
            filtered_all,
            reader,
            service_for_file=svc_resolver,
            jobs=jobs,
            gate_cache=gate_cache,
            abs_root=abs_root,
        )
        if need_surf_family:
            sf = _surfaces.inspect_surfaces(
                inv, surf_caps, target_files=None,
                layer_by_file=layer_by_file, capability_rules_by_part=cap_rules_by_part,
            )
            res = _surfaces.SurfacesResult(
                status="findings" if sf else "clean", workspace_root=abs_root, checked_files=(),
                inventory=inv, findings=sf, elapsed_ms=0.0, exit_code=1 if (strict and sf) else 0,
            )
            return res, inv
        return None, inv

    if not scoped_list:
        empty_inv = _surfaces.SurfaceInventory()
        empty_res = _surfaces.SurfacesResult(
            status="clean", workspace_root=abs_root, checked_files=(),
            inventory=empty_inv, findings=(), elapsed_ms=0.0, exit_code=0,
        )
        return (empty_res if need_surf_family else None), empty_inv

    # Fast pass 1: extract surfaces ONLY for scoped_list first; sibling/service route files
    # for SEC001 are pre-filtered and scanned ONLY when scoped files actually define routes
    # or auth middleware exclusions.
    scan_set: set[str] = set(scoped_list)
    scoped_inv, scoped_caps = _surfaces.extract_surfaces(
        sorted(scan_set), reader, service_for_file=svc_resolver
    )

    # Determine whether cross-file surface matching is actually needed:
    scoped_set = set(scoped_list)
    scoped_frontend = [c for c in scoped_inv.frontend_api if c.file in scoped_set]
    scoped_backend = [r for r in scoped_inv.backend_api if r.file in scoped_set]
    scoped_schema_defs = [d for d in scoped_inv.data_access if d.file in scoped_set and d.role == "definition"]
    scoped_schema_queries = [d for d in scoped_inv.data_access if d.file in scoped_set and d.role == "query"]

    need_cross_backend = need_surf_family and bool(scoped_frontend)
    need_cross_frontend = (need_surf_family or need_cov_surfaces) and bool(scoped_backend)
    need_cross_data_query = (need_surf_family or need_cov_surfaces) and bool(scoped_schema_defs)
    need_cross_data_def = need_surf_family and bool(scoped_schema_queries)

    # For SEC001 two-level service baseline and middleware exclusions, collect sibling
    # route-defining files ONLY within the same service/app root(s) as touched routes/modules.
    sec_extra_backend_files: list[str] = []
    if need_sec_routes:
        resolve_sec = sec_svc_resolver or svc_resolver
        sec_target_services: set[str] = {
            resolve_sec(r.file) for r in scoped_backend if r.framework != "openapi"
        }
        for pf in changed_prod_files:
            if _file_ext(pf) in _JS_EXTS:
                ptxt = _read_disk_text(abs_root, pf, text_cache)
                if ptxt and (
                    any(tok in ptxt for tok in (".exclude(", ".unless(", "MiddlewareConsumer"))
                    or ((".use(" in ptxt or ".addHook(" in ptxt) and bool(_extract_middleware_exclusions(ptxt)))
                ):
                    sec_target_services.add(resolve_sec(pf))
        if sec_target_services:
            sec_service_cands = [
                kf for kf in all_known_sorted
                if kf not in scan_set
                and not _is_non_prod_file(kf)
                and resolve_sec(kf) in sec_target_services
            ]
            if sec_service_cands:
                sec_extra_backend_files = _prefilter_surface_candidates(
                    abs_root,
                    sec_service_cands,
                    set(),
                    need_backend=True,
                    need_frontend=False,
                    need_data_def=False,
                    need_data_query=False,
                    route_tokens=frozenset(),
                    table_tokens=frozenset(),
                    caps_by_file=caps_by_file,
                )

    if need_cross_backend or need_cross_frontend or need_cross_data_query or need_cross_data_def:
        # Collect concrete non-param path tokens & table stems from scoped surfaces to focus pre-filter
        route_tokens: set[str] = set()
        for r in scoped_backend:
            for seg in r.path.split("/"):
                low_seg = seg.strip().lower()
                if low_seg and low_seg not in ("api", "v1", "v2", "v3", "{param}") and len(low_seg) >= 3:
                    route_tokens.add(low_seg)
        table_tokens: set[str] = set()
        for d in (*scoped_schema_defs, *scoped_schema_queries):
            if d.target and len(d.target) >= 3:
                table_tokens.add(d.target.lower())

        # Use already-indexed graph files + only .sql/.prisma/openapi files from disk
        cand_set: set[str] = set(all_known_sorted) | scan_set
        if need_cross_backend or need_cross_data_def or need_cross_data_query:
            for rf in _surfaces.list_files(abs_root, _surfaces._SKIP_DIRS, frozenset()):
                if _surfaces._is_openapi_candidate_path(rf) or _file_ext(rf) in (".sql", ".prisma"):
                    cand_set.add(rf)
        filtered = _prefilter_surface_candidates(
            abs_root,
            sorted(cand_set),
            scan_set | set(sec_extra_backend_files),
            need_backend=need_cross_backend,
            need_frontend=need_cross_frontend,
            need_data_def=need_cross_data_def,
            need_data_query=need_cross_data_query,
            route_tokens=frozenset(route_tokens),
            table_tokens=frozenset(table_tokens),
            caps_by_file=caps_by_file,
        )
        full_inv, full_caps = _surfaces.extract_surfaces(filtered, reader, service_for_file=svc_resolver)
        if need_surf_family:
            sf_findings = _surfaces.inspect_surfaces(
                full_inv, full_caps, target_files=scoped_list,
                layer_by_file=layer_by_file, capability_rules_by_part=cap_rules_by_part,
            )
            surf_res = _surfaces.SurfacesResult(
                status="findings" if sf_findings else "clean", workspace_root=abs_root,
                checked_files=tuple(scoped_list), inventory=full_inv, findings=sf_findings,
                elapsed_ms=0.0, exit_code=1 if (strict and sf_findings) else 0,
            )
            return surf_res, full_inv
        return None, full_inv

    if sec_extra_backend_files:
        sec_inv, sec_caps = _surfaces.extract_surfaces(
            sorted(scan_set | set(sec_extra_backend_files)),
            reader,
            service_for_file=svc_resolver,
        )
        if need_surf_family:
            sf_findings = _surfaces.inspect_surfaces(
                sec_inv, sec_caps, target_files=scoped_list,
                layer_by_file=layer_by_file, capability_rules_by_part=cap_rules_by_part,
            )
            surf_res = _surfaces.SurfacesResult(
                status="findings" if sf_findings else "clean", workspace_root=abs_root,
                checked_files=tuple(scoped_list), inventory=sec_inv, findings=sf_findings,
                elapsed_ms=0.0, exit_code=1 if (strict and sf_findings) else 0,
            )
            return surf_res, sec_inv
        return None, sec_inv

    if need_surf_family:
        sf_findings = _surfaces.inspect_surfaces(
            scoped_inv, scoped_caps, target_files=scoped_list,
            layer_by_file=layer_by_file, capability_rules_by_part=cap_rules_by_part,
        )
        surf_res = _surfaces.SurfacesResult(
            status="findings" if sf_findings else "clean", workspace_root=abs_root,
            checked_files=tuple(scoped_list), inventory=scoped_inv, findings=sf_findings,
            elapsed_ms=0.0, exit_code=1 if (strict and sf_findings) else 0,
        )
        return surf_res, scoped_inv
    return None, scoped_inv


def _parse_raw_config_dict(cfg_text: str) -> dict[str, Any]:
    """Parse raw YAML config into a dict without failing on Wave-2 sections (`security`, `infra`)."""
    try:
        import yaml
        data = yaml.safe_load(cfg_text)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _strip_non_arch_yaml_sections(cfg_text: str) -> str:
    """Remove top-level `security:` / `infra:` / `types:` blocks so `arch_config.parse_config` can validate `parts`/`arch`."""
    out_lines: list[str] = []
    skipping = False
    for line in cfg_text.splitlines(keepends=True):
        stripped = line.lstrip(" \t")
        if stripped and not stripped.startswith("#") and line[0] not in (" ", "\t"):
            key = stripped.split(":", 1)[0].strip()
            skipping = key in ("security", "infra", "types")
        if not skipping:
            out_lines.append(line)
    return "".join(out_lines)


def _is_infra_candidate_path(rel_path: str) -> bool:
    low = rel_path.replace("\\", "/").lower()
    base = low.rsplit("/", 1)[-1]
    if base.endswith((".yaml", ".yml", ".caddy")):
        return True
    if "caddyfile" in base:
        return True
    return False


def _parse_raw_isolated_modules(cfg_text: str) -> set[str]:
    """Extract module IDs that declare `safety_isolated: true` directly in raw YAML (if any)."""
    data = _parse_raw_config_dict(cfg_text)
    arch = data.get("arch")
    if not isinstance(arch, dict):
        return set()
    out: set[str] = set()
    for mod in arch.get("modules") or ():
        if isinstance(mod, dict) and mod.get("safety_isolated") is True and isinstance(mod.get("id"), str):
            out.add(mod["id"])
    return out


_TYPES_GENERIC_HINT = (
    "Fix the error the native checker reports; Wingbox runs it read-only and offline, so this replaces a separate "
    "type-check step."
)


def _types_incomplete_finding(result: _type_gates.UnitResult) -> QualityGateFinding:
    unit = result.unit
    where = f"{unit.language} project '{unit.directory or '.'}'"
    severity = "info" if result.status in ("unavailable", "untrusted") else "warning"
    if result.status == "timeout":
        hint = "Raise `types.timeout` in .wingbox/config.yaml, or run the checker on its own to see why it is slow."
    elif result.status == "untrusted":
        hint = f"Set {_type_gates.TRUST_ENV}=1 in the environment that starts Wingbox to allow it."
    elif result.status == "unavailable":
        hint = "Install the checker on PATH, or name another one in the `types:` section of .wingbox/config.yaml."
    else:
        hint = f"Run `{result.command}` in '{unit.directory or '.'}' to see the full output."
    return QualityGateFinding(
        rule_id="TYPE003",
        family="types",
        severity=severity,
        file=unit.marker,
        line=1,
        end_line=1,
        symbol="",
        message=f"Type check of {where} did not run to completion ({result.status}): {result.note}".rstrip(": "),
        hint=hint,
        fingerprint=make_fingerprint("TYPE003", "types", unit.marker, "", f"{unit.unit_id}|{result.status}"),
        metadata={"status": result.status, "checker": result.checker, "project": unit.unit_id},
    )


def _evaluate_types_family(
    abs_root: str,
    raw_cfg: Mapping[str, Any],
    tree_files: Mapping[str, tuple[str, int, int]],
    scoped_set: Optional[set[str]],
    rev_adj: Mapping[str, set[str]],
    gcache: _gate_cache.GateCache,
    *,
    project_wide: bool,
) -> list[QualityGateFinding]:
    """`TYPE001`-`TYPE003`: the diagnostics of the project's native checkers as findings.

    A checker judges a whole project, so it runs once per project (and is served from the Merkle-keyed cache while the
    sources are unchanged). A scoped run (`--files`, `--diff`) then keeps the diagnostics of the scoped files and of
    their direct importers (a changed signature breaks the callers, not the file that changed); `project_wide`
    (the watch session) keeps them all, because it replaces the whole family on every change.
    """
    config = _type_gates.parse_types_config(raw_cfg.get("types") if raw_cfg else None)
    results = _type_gates.run_types_check(
        abs_root, tree_files, config, cache_get=gcache.get_meta, cache_put=gcache.put_meta,
    )
    diagnostics = _type_gates.unique_diagnostics(results)
    if scoped_set is not None and not project_wide:
        in_scope = set(scoped_set)
        for rel in scoped_set:
            in_scope.update(rev_adj.get(rel, ()))
        diagnostics = [d for d in diagnostics if d.file in in_scope]
    diagnostics.sort(key=lambda d: (d.severity != "error", d.file, d.line, d.column, d.code))
    omitted = max(0, len(diagnostics) - config.max_findings)
    diagnostics = diagnostics[: config.max_findings]

    commands = {r.checker: r.command for r in results if r.command}
    seen: dict[tuple[str, str, str], int] = defaultdict(int)
    findings: list[QualityGateFinding] = []
    for d in diagnostics:
        digest = hashlib.sha256(d.message.encode("utf-8")).hexdigest()[:12]
        occurrence = seen[(d.file, d.code, digest)]
        seen[(d.file, d.code, digest)] = occurrence + 1
        rule_id = "TYPE001" if d.severity == "error" else "TYPE002"
        reproduce = commands.get(d.checker, "")
        findings.append(QualityGateFinding(
            rule_id=rule_id,
            family="types",
            severity="error" if d.severity == "error" else "warning",
            file=d.file,
            line=d.line,
            end_line=max(d.end_line, d.line),
            symbol="",
            message=f"{d.code}: {d.message}",
            hint=f"{_TYPES_GENERIC_HINT} Reproduce: `{reproduce}`." if reproduce else _TYPES_GENERIC_HINT,
            fingerprint=make_fingerprint(rule_id, "types", d.file, "", f"{d.checker}|{d.code}|{digest}|{occurrence}"),
            metadata={
                "checker": d.checker, "code": d.code, "column": d.column,
                **({"end_column": d.end_column} if d.end_column > 0 else {}),
            },
        ))
    findings.extend(_types_incomplete_finding(r) for r in results if r.status != "ok")
    for problem in config.problems:
        findings.append(QualityGateFinding(
            rule_id="TYPE003", family="types", severity="info", file=_arch_config.CONFIG_FILE, line=1, end_line=1,
            symbol="", message=f"Ignored entry in the `types:` section of the config: {problem}.",
            hint="Name one of the listed checkers per language, a list for a fallback order, or `off`.",
            fingerprint=make_fingerprint("TYPE003", "types", _arch_config.CONFIG_FILE, "", f"config|{problem}"),
            metadata={"status": "config"},
        ))
    if omitted:
        findings.append(QualityGateFinding(
            rule_id="TYPE003", family="types", severity="info", file="", line=1, end_line=1, symbol="",
            message=f"{omitted} more type diagnostic(s) omitted (types.max_findings = {config.max_findings}).",
            hint="Raise `types.max_findings` in .wingbox/config.yaml or run the checker on its own.",
            fingerprint=make_fingerprint("TYPE003", "types", "", "", f"omitted|{config.max_findings}"),
            metadata={"status": "truncated", "omitted": omitted},
        ))
    return findings


def _error_result(
    abs_root: str,
    diff_ref: Optional[str],
    checks_run: Sequence[str],
    exit_code: int,
    error: str,
    t0: float,
) -> QualityGateResult:
    elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
    return QualityGateResult(
        status="fail",
        root=abs_root,
        diff_ref=diff_ref,
        checked_files=(),
        checks_run=tuple(checks_run),
        metrics=QualityGateMetrics(
            diff_symbol_coverage=None,
            impact_surface_coverage=None,
            blast_radius_direct=0,
            blast_radius_transitive=0,
            findings_by_family={fam: 0 for fam in checks_run},
            elapsed_ms=elapsed,
        ),
        findings=(),
        exit_code=exit_code,
        error=error,
    )


def _read_types_config(abs_root: str) -> _type_gates.TypesConfig:
    """The `types:` section of `.wingbox/config.yaml` (defaults when the file or the section is missing)."""
    try:
        text = Path(os.path.join(abs_root, _arch_config.CONFIG_FILE)).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return _type_gates.TypesConfig()
    return _type_gates.parse_types_config(_parse_raw_config_dict(text).get("types"))


def _default_families(abs_root: Optional[str]) -> tuple[str, ...]:
    """Every default family, plus `types` when the repository's config switches it on."""
    if abs_root is not None and _read_types_config(abs_root).enabled:
        return ALL_GATE_FAMILIES + OPT_IN_GATE_FAMILIES
    return ALL_GATE_FAMILIES


def _normalize_checks(checks: Optional[Sequence[str]], abs_root: Optional[str] = None) -> tuple[tuple[str, ...], str]:
    if checks is None:
        return _default_families(abs_root), ""
    raw_items: list[str] = []
    for item in checks:
        for part in str(item).split(","):
            tok = part.strip().lower()
            if tok:
                raw_items.append(tok)
    if not raw_items:
        return _default_families(abs_root), ""
    if "all" in raw_items:
        # `all` is the default set; an opt-in family named next to it (`all,types`) is added to it.
        named = set(raw_items) | set(_default_families(abs_root))
        return tuple(fam for fam in VALID_GATE_FAMILIES if fam in named), ""
    unknown = [c for c in raw_items if c not in _FAMILY_SET]
    if unknown:
        return (), f"unknown check family(ies): {', '.join(unknown)} (valid: {', '.join(VALID_GATE_FAMILIES)})"
    ordered = tuple(fam for fam in VALID_GATE_FAMILIES if fam in set(raw_items))
    return ordered, ""


def _normalize_fail_on(fail_on: Optional[str]) -> tuple[Optional[str], str]:
    if fail_on is None or str(fail_on).strip() == "":
        return None, ""
    val = str(fail_on).strip().lower()
    if val not in ("error", "warning"):
        return None, f"invalid --fail-on value {fail_on!r} (expected: error, warning)"
    return val, ""


def _normalize_block_rules(block_rules: Optional[Sequence[str]]) -> tuple[frozenset[str], str]:
    if block_rules is None:
        return frozenset(), ""
    raw_items: list[str] = []
    for item in block_rules:
        for part in str(item).split(","):
            tok = part.strip().upper()
            if tok:
                raw_items.append(tok)
    if not raw_items:
        return frozenset(), "--block-rules must name at least one rule code"
    unknown = [r for r in raw_items if r not in RULE_CATALOG]
    if unknown:
        valid = ", ".join(sorted(RULE_CATALOG.keys()))
        return frozenset(), f"unknown block rule(s): {', '.join(unknown)} (valid: {valid})"
    return frozenset(raw_items), ""


def _get_tool_version() -> str:
    try:
        from wingbox import __version__  # type: ignore[import-not-found]
        return str(__version__)
    except Exception:
        return ""


def _derive_policy_status(
    findings: Sequence[QualityGateFinding],
    diff_sym_cov: Optional[float],
    impact_cov: Optional[float],
    *,
    min_diff_coverage: Optional[float],
    min_impact_coverage: Optional[float],
    strict: bool,
    norm_fail_on: Optional[str],
    norm_block_rules: frozenset[str],
) -> tuple[str, int]:
    threshold_breached = False
    if min_diff_coverage is not None and diff_sym_cov is not None and diff_sym_cov + 1e-9 < min_diff_coverage:
        threshold_breached = True
    if min_impact_coverage is not None and impact_cov is not None and impact_cov + 1e-9 < min_impact_coverage:
        threshold_breached = True

    has_errors = any(f.severity == "error" for f in findings)
    has_warnings_or_errors = any(f.severity in ("error", "warning") for f in findings)
    has_blocked_rule = bool(norm_block_rules) and any(
        f.rule_id.upper() in norm_block_rules and f.severity != "info"
        for f in findings
    )

    enforce_policy = strict or (norm_fail_on is not None) or bool(norm_block_rules)
    policy_failed = (
        (enforce_policy and threshold_breached)
        or (strict and len(findings) > 0)
        or (norm_fail_on == "error" and has_errors)
        or (norm_fail_on == "warning" and has_warnings_or_errors)
        or has_blocked_rule
    )

    if norm_block_rules and not strict and norm_fail_on is None:
        if policy_failed:
            status = "fail"
        elif findings:
            status = "warn"
        else:
            status = "pass"
    elif threshold_breached or has_errors or policy_failed:
        status = "fail"
    elif findings:
        status = "warn"
    else:
        status = "pass"

    exit_code = 1 if policy_failed else 0
    return status, exit_code


def run_quality_gates(
    root: str,
    *,
    files: Optional[Sequence[str]] = None,
    diff_ref: Optional[str] = None,
    checks: Optional[Sequence[str]] = None,
    from_reports: Optional[Sequence[str]] = None,
    depth: int = 2,
    include_surfaces: bool = True,
    min_diff_coverage: Optional[float] = None,
    min_impact_coverage: Optional[float] = None,
    max_blast_radius: int = 20,
    strict: bool = False,
    fail_on: Optional[str] = None,
    block_rules: Optional[Sequence[str]] = None,
    no_refresh: bool = False,
    cwd: Optional[str] = None,
    jobs: Optional[int] = None,
    use_cache: bool = True,
    preloaded_graph: Any = None,
    preloaded_cache: Any = None,
    force_include_dead: bool = False,
    merkle_tree: Optional[_gate_cache.MerkleTree] = None,
    types_project_wide: bool = False,
) -> QualityGateResult:
    """Run deterministic graph-native Quality Gates on `root`.

    Parameters match the unified CLI (`wingbox gate` / `wingbox coverage gate`),
    MCP tool (`quality_gate`), and Aileron IDE (`wingbox-quality-gates.ts`).
    """
    t0 = time.perf_counter()
    abs_root = os.path.abspath(root)
    effective_jobs = _gate_cache.resolve_jobs(jobs)

    # 1. Validate arguments
    checks_run, checks_err = _normalize_checks(checks, abs_root)
    if checks_err:
        return _error_result(abs_root, diff_ref, (), 2, checks_err, t0)
    norm_fail_on, fail_on_err = _normalize_fail_on(fail_on)
    if fail_on_err:
        return _error_result(abs_root, diff_ref, checks_run, 2, fail_on_err, t0)
    norm_block_rules, block_rules_err = _normalize_block_rules(block_rules)
    if block_rules_err:
        return _error_result(abs_root, diff_ref, checks_run, 2, block_rules_err, t0)
    if depth < 0:
        return _error_result(abs_root, diff_ref, checks_run, 2, f"depth must be >= 0, got {depth}", t0)
    if min_diff_coverage is not None and not (0.0 <= min_diff_coverage <= 1.0):
        return _error_result(abs_root, diff_ref, checks_run, 2, f"min_diff_coverage must be in [0.0, 1.0], got {min_diff_coverage}", t0)
    if min_impact_coverage is not None and not (0.0 <= min_impact_coverage <= 1.0):
        return _error_result(abs_root, diff_ref, checks_run, 2, f"min_impact_coverage must be in [0.0, 1.0], got {min_impact_coverage}", t0)
    if max_blast_radius < 1:
        return _error_result(abs_root, diff_ref, checks_run, 2, f"max_blast_radius must be >= 1, got {max_blast_radius}", t0)
    if not os.path.isdir(abs_root):
        return _error_result(abs_root, diff_ref, checks_run, 2, f"workspace directory does not exist: {abs_root}", t0)

    # 1b. Fast Tier-2 verified full-repo Merkle-tree snapshot hit (git & non-git repos)
    full_snap_opts_key: Optional[str] = None
    current_merkle: Optional[_gate_cache.MerkleTree] = None
    if use_cache and preloaded_graph is None and files is None and diff_ref is None and not from_reports:
        full_snap_opts_key = _gate_cache.config_digest({
            "checks": list(checks_run),
            "depth": depth,
            "include_surfaces": include_surfaces,
            "min_diff_coverage": min_diff_coverage,
            "min_impact_coverage": min_impact_coverage,
            "max_blast_radius": max_blast_radius,
            "today": datetime.date.today().isoformat(),
            "tool_version": _get_tool_version(),
            "types_environment": (
                _type_gates.environment_digest(
                    abs_root, _read_types_config(abs_root), trusted=_type_gates.project_code_trusted(),
                )
                if "types" in checks_run else ""
            ),
        })
        cached_snap, current_merkle = _gate_cache.load_verified_snapshot(abs_root, full_snap_opts_key)
        if cached_snap is not None:
            try:
                snap_findings = tuple(
                    QualityGateFinding(
                        rule_id=str(r[0]),
                        family=str(r[1]),
                        severity=str(r[2]),
                        file=str(r[3]),
                        line=int(r[4]),
                        end_line=int(r[5]),
                        symbol=str(r[6]),
                        message=str(r[7]),
                        hint=str(r[8]),
                        fingerprint=str(r[9]),
                        metadata=dict(r[10]) if isinstance(r[10], Mapping) else {},
                    )
                    for r in cached_snap["findings"]
                )
                snap_diff_cov = cached_snap["diff_symbol_coverage"]
                snap_imp_cov = cached_snap["impact_surface_coverage"]
                snap_status, snap_exit_code = _derive_policy_status(
                    snap_findings,
                    snap_diff_cov,
                    snap_imp_cov,
                    min_diff_coverage=min_diff_coverage,
                    min_impact_coverage=min_impact_coverage,
                    strict=strict,
                    norm_fail_on=norm_fail_on,
                    norm_block_rules=norm_block_rules,
                )
                return QualityGateResult(
                    status=snap_status,
                    root=abs_root,
                    diff_ref=None,
                    checked_files=tuple(cached_snap["checked_files"]),
                    checks_run=checks_run,
                    metrics=QualityGateMetrics(
                        diff_symbol_coverage=snap_diff_cov,
                        impact_surface_coverage=snap_imp_cov,
                        blast_radius_direct=int(cached_snap["blast_radius_direct"]),
                        blast_radius_transitive=int(cached_snap["blast_radius_transitive"]),
                        findings_by_family=dict(cached_snap["findings_by_family"]),
                        elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                    ),
                    findings=snap_findings,
                    exit_code=snap_exit_code,
                )
            except (KeyError, TypeError, ValueError):
                pass

    gcache = preloaded_cache if preloaded_cache is not None else _gate_cache.GateCache.load(abs_root, enabled=use_cache)
    if current_merkle is not None:
        gcache.seed_from_merkle(current_merkle)

    # 2. Load Wingbox code graph
    if preloaded_graph is not None:
        graph = preloaded_graph
    else:
        graph, graph_err = _inspections._load_code_graph(abs_root)
        if graph is None:
            return _error_result(abs_root, diff_ref, checks_run, 3, graph_err, t0)

    # Suppress unused-parameter warning: `no_refresh` is honored by keeping this engine strictly read-only.
    _ = no_refresh

    # 3. Build shared graph indices once
    nid_to_file, file_to_nid, rev_adj, fwd_adj, paired, test_files, prod_files = _coverage._graph_maps(graph)
    graph_file_list, graph_edges, caps_by_file = _arch_engine._edges_from_graph(graph)
    all_files = frozenset(file_to_nid.keys())

    # 4. Collect git diff context (if requested)
    diff_ctx: Optional[_GitDiffContext] = None
    if diff_ref is not None:
        diff_ctx, diff_err = _collect_git_diff(abs_root, diff_ref)
        if diff_err or diff_ctx is None:
            return _error_result(abs_root, diff_ref, checks_run, 2, diff_err or "git diff failed", t0)

    # 5. Parse & merge dynamic coverage reports (if provided)
    dyn_report, rep_err = _load_and_merge_reports(from_reports, abs_root, all_files)
    if rep_err:
        return _error_result(abs_root, diff_ref, checks_run, 3, rep_err, t0)

    # 6. Resolve scoped target files
    scoped_list: Optional[list[str]] = None
    if files is not None or diff_ctx is not None:
        resolved: set[str] = set()
        if files:
            for raw in files:
                resolved.add(_inspections._to_repo_relative(abs_root, raw, cwd=cwd))
        if diff_ctx is not None:
            resolved.update(diff_ctx.changed_files)
        scoped_list = sorted(resolved)

    scoped_set: Optional[set[str]] = set(scoped_list) if scoped_list is not None else None
    checked_files: tuple[str, ...] = tuple(scoped_list) if scoped_list is not None else tuple(sorted(all_files))

    # 7. Fast in-memory overlay for touched/new files on disk (updates fwd_adj, rev_adj, caps, external pkgs)
    known_files: set[str] = set(graph_file_list)
    if scoped_list:
        for sf in scoped_list:
            if os.path.isfile(os.path.join(abs_root, sf)):
                known_files.add(sf)
    overlay_ctx = _overlay_imports.OverlayContext(root=abs_root, known_files=known_files)

    external_pkgs_by_file: dict[str, list[tuple[str, int]]] = defaultdict(list)
    # Seed external_pkgs_by_file from graph edges
    for e in graph_edges:
        if e.target.startswith("pkg:"):
            external_pkgs_by_file[e.source].append((e.target, e.line))

    merged_edges: list[_overlay_imports.GraphEdge] = list(graph_edges)
    text_cache: dict[str, Optional[str]] = {}
    base_cache: dict[str, Optional[str]] = {}
    sym_cache: dict[str, frozenset[str]] = {}

    if scoped_list:
        overlay_set = set(scoped_list)
        merged_edges = [e for e in merged_edges if e.source not in overlay_set]
        for rel in scoped_list:
            # Remove stale outgoing edges from rev_adj / fwd_adj for modified file
            old_targets = fwd_adj.get(rel, set())
            for ot in list(old_targets):
                rev_adj.get(ot, set()).discard(rel)
            fwd_adj[rel] = set()
            external_pkgs_by_file[rel] = []

            if not os.path.isfile(os.path.join(abs_root, rel)):
                continue
            new_edges = _overlay_imports.extract_overlay_edges(abs_root, rel, known_files, context=overlay_ctx)
            merged_edges.extend(new_edges)
            for ne in new_edges:
                if ne.is_mock:
                    continue
                if ne.target.startswith("pkg:"):
                    external_pkgs_by_file[rel].append((ne.target, ne.line))
                else:
                    tgt = _norm_rel(ne.target)
                    if tgt != rel:
                        fwd_adj[rel].add(tgt)
                        rev_adj[tgt].add(rel)
            content = _read_disk_text(abs_root, rel, text_cache)
            if content is not None and _capabilities.supported(rel):
                found_caps = _capabilities.detect(rel, content)
                caps_by_file[rel] = [(c.capability, c.line, c.evidence) for c in found_caps if not c.suspect]

    # Classify scoped production and test files (excluding __mocks__/fixtures/stories/declarations from prod!)
    all_test_files = set(test_files)
    all_prod_files = {f for f in prod_files if not _is_support_or_mock_file(f)}
    if scoped_list:
        for sf in scoped_list:
            if not os.path.isfile(os.path.join(abs_root, sf)):
                continue
            if _is_test_file(sf, graph, file_to_nid):
                all_test_files.add(sf)
            elif not _is_support_or_mock_file(sf) and _file_ext(sf) in (*_JS_EXTS, *_PY_EXTS, ".go", ".rs", *_CPP_EXTS, ".java", ".cs", ".rb", ".php", ".dart"):
                all_prod_files.add(sf)
    test_files_frozen = frozenset(all_test_files)
    prod_files_frozen = frozenset(all_prod_files)

    if scoped_list is not None:
        changed_prod_files = sorted(f for f in scoped_list if f in prod_files_frozen and os.path.isfile(os.path.join(abs_root, f)))
        scoped_test_files = sorted(f for f in scoped_list if f in test_files_frozen and os.path.isfile(os.path.join(abs_root, f)))
    else:
        changed_prod_files = sorted(prod_files_frozen)
        scoped_test_files = sorted(test_files_frozen)

    # 8. Load optional `.wingbox/config.yaml` and O(V) layer/node context (NO slow full-repo detect_plan!)
    arch_cfg: Optional[_arch_config.ArchConfig] = None
    parsed_cfg_ok: Optional[_arch_config.ConfigOk] = None
    raw_cfg_dict: dict[str, Any] = {}
    extra_isolated_mods: set[str] = set()
    cfg_path = os.path.join(abs_root, _arch_config.CONFIG_FILE)
    has_config = os.path.isfile(cfg_path)
    if has_config:
        cfg_raw = Path(cfg_path).read_text(encoding="utf-8", errors="replace")
        raw_cfg_dict = _parse_raw_config_dict(cfg_raw)
        extra_isolated_mods = _parse_raw_isolated_modules(cfg_raw)
        library = _arch_library.load_library()
        parsed_cfg = _arch_config.parse_config(cfg_raw, library)
        if not isinstance(parsed_cfg, _arch_config.ConfigOk) and any(k in raw_cfg_dict for k in ("security", "infra", "types")):
            cleaned_cfg_raw = _strip_non_arch_yaml_sections(cfg_raw)
            if cleaned_cfg_raw.strip():
                parsed_cfg = _arch_config.parse_config(cleaned_cfg_raw, library)
        if isinstance(parsed_cfg, _arch_config.ConfigOk):
            parsed_cfg_ok = parsed_cfg
            arch_cfg = parsed_cfg.arch

    all_known_sorted = sorted(known_files)
    node_map: dict[str, _arch_engine.NodeArchInfo] = (
        _arch_engine.build_node_arch_map(all_known_sorted, arch_cfg, graph=graph)
        if arch_cfg is not None else {}
    )
    if extra_isolated_mods and node_map:
        for path_k, info in list(node_map.items()):
            if info.module in extra_isolated_mods:
                node_map[path_k] = _arch_engine.NodeArchInfo(
                    path=info.path, module=info.module, part=info.part,
                    layer=info.layer, rank=info.rank, role=info.role,
                    tags=info.tags | frozenset({"safety_isolated"}),
                )

    layer_by_file, cap_rules_by_part, svc_resolver = _fast_layer_context(
        abs_root, parsed_cfg_ok, node_map, graph, nid_to_file
    )
    sec_svc_resolver = _make_security_service_resolver(abs_root, parsed_cfg_ok)

    # 9-10. Extract needed surfaces and execute each requested Quality Gate family
    all_findings: list[QualityGateFinding] = []
    diff_sym_cov: Optional[float] = None
    impact_cov: Optional[float] = None
    blast_direct = 0
    blast_transitive = 0
    try:
        # 9. Extract ONLY the 3-surface slice needed by `checks_run` (fast, zero full-repo detect_plan)
        surf_result, surf_inventory = _extract_scoped_or_needed_surfaces(
            abs_root,
            checks_run,
            scoped_list,
            changed_prod_files,
            all_known_sorted,
            layer_by_file,
            cap_rules_by_part,
            caps_by_file,
            svc_resolver,
            text_cache,
            include_surfaces=include_surfaces,
            strict=strict,
            sec_svc_resolver=sec_svc_resolver,
            jobs=effective_jobs,
            gate_cache=gcache,
        )

        # 10. Execute each requested Quality Gate family
        single_blast_cache: dict[str, tuple[dict[str, _ImpactNode], dict[str, tuple[str, int]]]] = {}
        barrel_check_cache: dict[tuple[str, str, str], bool] = {}
        barrel_names_cache: dict[tuple[str, str, str], tuple[bool, set[str]]] = {}
        ident_set_cache: dict[str, Optional[frozenset[str]]] = {}

        scanned_sinks: set[str] = set()
        if scoped_list:
            scanned_sinks.update(scoped_list)

        if "arch" in checks_run:
            all_findings.extend(_evaluate_arch_family(
                abs_root, graph, arch_cfg, node_map, layer_by_file, cap_rules_by_part,
                caps_by_file, fwd_adj, rev_adj, external_pkgs_by_file, scanned_sinks,
                known_files, overlay_ctx, text_cache, scoped_set,
                files=files, diff_ref=diff_ref, strict=strict, cwd=cwd,
                precomputed_edges=(graph_file_list, graph_edges, caps_by_file),
            ))

        if "surfaces" in checks_run:
            all_findings.extend(_evaluate_surfaces_family(
                abs_root, surf_result, diff_ctx, graph, file_to_nid, nid_to_file,
                rev_adj, test_files_frozen, text_cache, base_cache,
                all_known_files=all_known_sorted,
                sec_svc_resolver=sec_svc_resolver,
            ))

        if "coverage" in checks_run:
            cov_findings, diff_sym_cov, impact_cov, blast_direct, blast_transitive = _evaluate_coverage_family(
                abs_root, graph, changed_prod_files, diff_ctx, dyn_report, surf_inventory,
                nid_to_file, file_to_nid, rev_adj, fwd_adj, paired, test_files_frozen,
                frozenset(known_files), text_cache, base_cache, sym_cache,
                depth=depth, include_surfaces=include_surfaces,
                jobs=effective_jobs, gate_cache=gcache,
                single_blast_cache=single_blast_cache,
                barrel_check_cache=barrel_check_cache,
                barrel_names_cache=barrel_names_cache,
                ident_set_cache=ident_set_cache,
                need_unlimited_blast=("risk" in checks_run),
            )
            all_findings.extend(cov_findings)
        elif changed_prod_files:
            # Still populate blast-radius metrics even when `coverage` wasn't selected
            metric_seeds = [f for f in changed_prod_files if not _is_barrel_file(f)]
            prod_imp, _ = _compute_filtered_blast_radius(
                metric_seeds, rev_adj, fwd_adj, paired, test_files_frozen,
                graph, file_to_nid, abs_root, text_cache, sym_cache, max_depth=max(1, depth),
                barrel_check_cache=barrel_check_cache,
                barrel_names_cache=barrel_names_cache,
                ident_set_cache=ident_set_cache,
            )
            blast_direct = sum(1 for n in prod_imp.values() if n.distance == 1)
            blast_transitive = len(prod_imp)

        if "wiring" in checks_run:
            all_findings.extend(_evaluate_wiring_family(
                abs_root, graph, all_known_sorted, merged_edges, changed_prod_files,
                diff_ctx, surf_inventory, file_to_nid, nid_to_file, rev_adj,
                test_files_frozen, text_cache, base_cache, scoped_list,
            ))

        if "risk" in checks_run:
            all_findings.extend(_evaluate_risk_family(
                abs_root, graph, changed_prod_files, diff_ctx, node_map, layer_by_file,
                surf_inventory, rev_adj, fwd_adj, paired, test_files_frozen, file_to_nid, known_files,
                overlay_ctx, text_cache, base_cache, sym_cache,
                max_blast_radius=max_blast_radius, has_config=has_config,
                single_blast_cache=single_blast_cache,
                barrel_check_cache=barrel_check_cache,
                barrel_names_cache=barrel_names_cache,
                ident_set_cache=ident_set_cache,
            ))
            risk006_candidates = sorted(set(changed_prod_files) | set(scoped_test_files))
            if risk006_candidates:
                all_findings.extend(
                    _manifest_deps.evaluate_undeclared_dependency_rules(
                        abs_root=abs_root,
                        candidate_files=risk006_candidates,
                        manifests=None,
                        make_fingerprint=make_fingerprint,
                        finding_cls=QualityGateFinding,
                        text_cache=text_cache,
                        gate_cache=gcache,
                        jobs=effective_jobs,
                    )
                )

        if "test-integrity" in checks_run:
            all_findings.extend(_evaluate_test_integrity_family(
                abs_root, diff_ctx, changed_prod_files, scoped_test_files, fwd_adj,
                prod_files_frozen, test_files_frozen, frozenset(known_files),
                known_files, overlay_ctx, dyn_report,
            ))

        if "security" in checks_run:
            all_findings.extend(_evaluate_security_family(
                abs_root, surf_inventory, diff_ctx, scoped_set, node_map,
                caps_by_file, external_pkgs_by_file, scanned_sinks, known_files,
                overlay_ctx, fwd_adj, rev_adj, text_cache, base_cache,
                sec_svc_resolver=sec_svc_resolver,
                raw_config=raw_cfg_dict,
                jobs=effective_jobs,
                gate_cache=gcache,
            ))

        if "infra" in checks_run:
            infra_scoped: Optional[list[str]] = None
            should_run_infra = True
            if scoped_list is not None:
                combined_infra = set(scoped_list)
                if diff_ctx is not None:
                    combined_infra.update(diff_ctx.deleted_files)
                infra_scoped = sorted(combined_infra)
                should_run_infra = any(_is_infra_candidate_path(p) for p in infra_scoped)
            if should_run_infra:
                infra_raw = _infra_gates.evaluate_infra_gates(
                    Path(abs_root),
                    scoped_files=infra_scoped,
                    config=raw_cfg_dict if raw_cfg_dict else None,
                )
                for inf in infra_raw:
                    all_findings.append(_coerce_finding(inf))

        quality_html_scoped = [
            p for p in (scoped_list or ())
            if os.path.splitext(p)[1].lower() in (".html", ".htm")
        ]
        if "quality" in checks_run and (changed_prod_files or quality_html_scoped):
            q_cfg = raw_cfg_dict.get("quality", {}) if isinstance(raw_cfg_dict.get("quality"), dict) else {}
            max_cc = int(q_cfg.get("max_complexity", _quality_metrics.DEFAULT_MAX_COMPLEXITY))
            max_nest = int(q_cfg.get("max_nesting", _quality_metrics.DEFAULT_MAX_NESTING))
            max_bool = int(q_cfg.get("max_mixed_bool_ops", _quality_metrics.DEFAULT_MAX_MIXED_BOOL_OPS))
            min_dup_lines = int(q_cfg.get("min_duplicate_lines", _quality_metrics.DEFAULT_MIN_DUP_LINES))
            min_dup_tokens = int(q_cfg.get("min_duplicate_tokens", _quality_metrics.DEFAULT_MIN_DUP_TOKENS))

            quality_files = list(changed_prod_files) + [
                p for p in quality_html_scoped if p not in set(changed_prod_files)
            ]
            q_report = _quality_metrics.analyze_quality(
                graph,
                abs_root,
                files=quality_files,
                max_complexity=max_cc,
                max_nesting=max_nest,
                max_mixed_bool_ops=max_bool,
                min_dup_lines=min_dup_lines,
                min_dup_tokens=min_dup_tokens,
                include_dead=(scoped_list is None or force_include_dead),
                jobs=effective_jobs,
                gate_cache=gcache,
                text_cache=text_cache,
                is_full_repo=(scoped_list is None),
            )
            consumers = set(checked_files)
            for path in scoped_list or ():
                if path.lower().endswith(".json"):
                    consumers.update(rev_adj.get(path, ()))
            for issue in _json_checks.issues(abs_root, consumers, known_files,
                                             lambda f: _read_disk_text(abs_root, f, text_cache)):
                all_findings.append(QualityGateFinding(
                    rule_id="JSON001", family="quality", severity="warning", file=issue.file,
                    line=issue.line, end_line=issue.line, symbol=issue.path,
                    message=f"Cannot read '{issue.path}' from {issue.reference} (parent type {issue.kind}).",
                    hint="Check the field name and the structure of the local JSON file.",
                    fingerprint=make_fingerprint("JSON001", "quality", issue.file,
                                                 f"{issue.reference}:{issue.path}:{issue.line}")))
            for bh in q_report.boolean_hazards:
                all_findings.append(
                    QualityGateFinding(
                        rule_id="COMP001",
                        family="quality",
                        severity="warning",
                        file=bh.file,
                        line=bh.line,
                        end_line=bh.end_line,
                        symbol="",
                        message=(
                            f"Mixed boolean expression in '{bh.file}' has {bh.operator_count} mixed "
                            f"&&/|| operators (limit {max_bool}); check short-circuit precedence."
                        ),
                        hint=(
                            "Extract named predicates or early-return guards (`if (!outerGuard) return false;`) "
                            "and wrap inner || branches in explicit parentheses."
                        ),
                        fingerprint=make_fingerprint("COMP001", "quality", bh.file, "", str(bh.line)),
                        metadata={"operator_count": bh.operator_count, "snippet": bh.snippet},
                    )
                )
            for hs in q_report.complexity_hotspots:
                all_findings.append(
                    QualityGateFinding(
                        rule_id="COMP002",
                        family="quality",
                        severity="warning",
                        file=hs.file,
                        line=hs.line,
                        end_line=hs.end_line,
                        symbol=hs.symbol,
                        message=(
                            f"Function '{hs.symbol}' in '{hs.file}' has high complexity "
                            f"(cyclomatic={hs.complexity}, max_nesting={hs.max_nesting}, loc={hs.loc})."
                        ),
                        hint=(
                            f"Split '{hs.symbol}' into smaller cohesive helpers with early returns "
                            f"(target cyclomatic < {max_cc}, nesting < {max_nest})."
                        ),
                        fingerprint=make_fingerprint("COMP002", "quality", hs.file, hs.symbol),
                        metadata={
                            "complexity": hs.complexity,
                            "max_nesting": hs.max_nesting,
                            "loc": hs.loc,
                        },
                    )
                )
            for dup in q_report.duplicate_blocks:
                all_findings.append(
                    QualityGateFinding(
                        rule_id="DUP001",
                        family="quality",
                        severity="warning",
                        file=dup.file_a,
                        line=dup.start_a,
                        end_line=dup.end_a,
                        symbol="",
                        message=(
                            f"Structural duplicate ({dup.lines} lines, {dup.tokens} tokens) between "
                            f"'{dup.file_a}:{dup.start_a}-{dup.end_a}' and '{dup.file_b}:{dup.start_b}-{dup.end_b}'."
                        ),
                        hint=(
                            f"Extract shared logic from '{dup.file_a}:{dup.start_a}-{dup.end_a}' and "
                            f"'{dup.file_b}:{dup.start_b}-{dup.end_b}' into a single parameterized helper."
                        ),
                        fingerprint=make_fingerprint(
                            "DUP001", "quality", dup.file_a, "", f"{dup.start_a}:{dup.file_b}:{dup.start_b}"
                        ),
                        metadata={
                            "match_file": dup.file_b,
                            "match_start": dup.start_b,
                            "match_end": dup.end_b,
                            "lines": dup.lines,
                            "tokens": dup.tokens,
                        },
                    )
                )
            for ph in q_report.perf_hotspots:
                all_findings.append(
                    QualityGateFinding(
                        rule_id=ph.rule_id,
                        family="quality",
                        severity="warning",
                        file=ph.file,
                        line=ph.line,
                        end_line=ph.end_line,
                        symbol=ph.symbol,
                        message=ph.message,
                        hint=ph.hint,
                        fingerprint=make_fingerprint(
                            ph.rule_id, "quality", ph.file, ph.symbol, f"{ph.kind}:{ph.line}"
                        ),
                        metadata={"kind": ph.kind},
                    )
                )
            insp2_syms = {(f.file, f.symbol) for f in all_findings if f.rule_id == "INSP002"}
            for ds in q_report.dead_symbols:
                if ds.reason != "unreferenced" or (ds.file, ds.symbol) in insp2_syms:
                    continue
                all_findings.append(
                    QualityGateFinding(
                        rule_id="DEAD001",
                        family="quality",
                        severity="warning",
                        file=ds.file,
                        line=ds.line,
                        end_line=ds.line,
                        symbol=ds.symbol,
                        message=(
                            f"Exported {ds.kind} '{ds.symbol}' in '{ds.file}' has 0 callers "
                            f"across the repository and 0 internal references."
                        ),
                        hint=(
                            f"Remove unused export '{ds.symbol}' or wire it into an active caller / barrel."
                        ),
                        fingerprint=make_fingerprint("DEAD001", "quality", ds.file, ds.symbol),
                        metadata={"kind": ds.kind, "reason": ds.reason},
                    )
                )
        if "types" in checks_run:
            types_tree = merkle_tree or current_merkle
            if types_tree is None:
                types_tree = _gate_cache.build_merkle_tree(abs_root, prev_files=gcache.merkle_prev_files())
            all_findings.extend(_evaluate_types_family(
                abs_root, raw_cfg_dict, types_tree.files, scoped_set, rev_adj, gcache,
                project_wide=types_project_wide,
            ))
    finally:
        # Shut down shared worker pool when owned by this call (never leak on exceptions)
        if preloaded_cache is None:
            gcache.close()

    # Prune stale file entries on full-repo runs & persist per-file SHA-256 gate cache
    if scoped_list is None:
        gcache.prune(known_files)
    gcache.save()

    # 11. Deduplicate by fingerprint & sort deterministically
    deduped_map: dict[str, QualityGateFinding] = {}
    for finding in all_findings:
        deduped_map.setdefault(finding.fingerprint, finding)
    severity_rank = {"error": 0, "warning": 1, "info": 2}
    family_rank = {fam: idx for idx, fam in enumerate(VALID_GATE_FAMILIES)}
    sorted_findings = tuple(sorted(
        deduped_map.values(),
        key=lambda f: (
            severity_rank.get(f.severity, 9),
            family_rank.get(f.family, 99),
            f.rule_id,
            f.file,
            f.line,
            f.symbol,
            f.fingerprint,
        ),
    ))

    # 12. Compute counts, thresholds, status, and exit code
    findings_by_family: dict[str, int] = {fam: 0 for fam in checks_run}
    for f in sorted_findings:
        findings_by_family[f.family] = findings_by_family.get(f.family, 0) + 1

    status, exit_code = _derive_policy_status(
        sorted_findings,
        diff_sym_cov,
        impact_cov,
        min_diff_coverage=min_diff_coverage,
        min_impact_coverage=min_impact_coverage,
        strict=strict,
        norm_fail_on=norm_fail_on,
        norm_block_rules=norm_block_rules,
    )
    # A types run that failed or timed out is "unknown": the next run asks the checker again.
    types_unknown = any(
        f.rule_id == "TYPE003" and f.metadata.get("status") in ("failed", "timeout") for f in sorted_findings
    )
    if full_snap_opts_key is not None and not types_unknown:
        _gate_cache.save_verified_snapshot(
            abs_root,
            full_snap_opts_key,
            gcache,
            checked_files,
            {
                "status": status,
                "checked_files": list(checked_files),
                "diff_symbol_coverage": diff_sym_cov,
                "impact_surface_coverage": impact_cov,
                "blast_radius_direct": blast_direct,
                "blast_radius_transitive": blast_transitive,
                "findings_by_family": findings_by_family,
                "exit_code": exit_code,
                "findings": [
                    [
                        f.rule_id, f.family, f.severity, f.file, f.line, f.end_line,
                        f.symbol, f.message, f.hint, f.fingerprint, dict(f.metadata),
                    ]
                    for f in sorted_findings
                ],
            },
            merkle_tree=current_merkle,
        )
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    return QualityGateResult(
        status=status,
        root=abs_root,
        diff_ref=diff_ref,
        checked_files=checked_files,
        checks_run=checks_run,
        metrics=QualityGateMetrics(
            diff_symbol_coverage=diff_sym_cov,
            impact_surface_coverage=impact_cov,
            blast_radius_direct=blast_direct,
            blast_radius_transitive=blast_transitive,
            findings_by_family=findings_by_family,
            elapsed_ms=elapsed_ms,
        ),
        findings=sorted_findings,
        exit_code=exit_code,
    )


__all__ = [
    "ALL_GATE_FAMILIES",
    "OPT_IN_GATE_FAMILIES",
    "VALID_GATE_FAMILIES",
    "RULE_CATALOG",
    "QualityGateFinding",
    "QualityGateMetrics",
    "QualityGateResult",
    "make_fingerprint",
    "run_quality_gates",
]
