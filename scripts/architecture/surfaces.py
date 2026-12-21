"""Architectural surfaces (`wingbox surfaces` and `wingbox inspect --check surfaces`).

Extracts and cross-checks four architectural surfaces across
TypeScript/JS, Python, Go, Rust, SQL, Prisma, and OpenAPI using pure static
analysis:

1. Backend API Surface (`backend_api`):
   `(method, normalized_path, file, line, framework)` from Express/Fastify/Hono/
   Next.js App Router/Pages Router, Python FastAPI/Flask/Django, Go
   net/http/gin/chi/echo, Rust axum/actix, and OpenAPI YAML/JSON specs.

2. Frontend API Surface (`frontend_api`):
   `(method, normalized_path, file, line, client)` from `fetch(...)`,
   `axios.*(...)`, `$fetch(...)`, `ky.*(...)`, and `apiClient.*(...)` calls
   with per-file base-URL constant and template-literal resolution.

3. Data Access Surface (`data_access`):
   `(kind, target, file, line)` covering schema/model definitions (SQL
   migrations, Prisma models, SQLAlchemy, GORM, Diesel, Drizzle/TypeORM),
   SQL/ORM query table references, and filesystem I/O.

4. Infrastructure Surface (infra):
   Docker stages, Compose, Kubernetes, Kustomize, Helm and Terraform resources.

Deterministic cross-surface inspections:
- `SURF001` (`orphan-frontend-call`): frontend calls `METHOD /path` when the
  repo defines a non-empty Backend API surface and no matching backend route
  or OpenAPI endpoint exists (includes closest backend routes in `hint`).
- `SURF002` (`surface-contract-impact`): when `--files` (or `--diff`) touches
  a backend route file or data-access schema/model file, lists the exact
  cross-surface dependents (frontend callers or query files).
- `SURF003` (`data-access-leak`): reports `data-access` capabilities
  (`sql`, `db-client`, `filesystem`) inside layers/paths where
  `.wingbox/config.yaml` or the active architecture style forbids them.
"""
from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
import difflib
import hashlib
import json
import os
import re
import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import AbstractSet, Any, Callable, Mapping, Optional, Sequence

from . import infra
from .arch_engine import (
    _git_diff_files,
    _load_code_graph,
    _to_overlay_rel,
    build_node_arch_map,
)
from .capabilities import (
    SURFACE_MAP,
    CapabilityRule,
    Finding as CapabilityFinding,
    detect as scan_capabilities,
    supported as capability_supported,
)
from .config import CONFIG_FILE, ConfigOk, parse_config, plan_from_config
from .facts import part_capability_rules
from .labels import TEST as LABEL_TEST, label_file
from .library import load_library
from .overlay_imports import strip_c_comments_preserve_lines
from .plan import detect_plan
from .repository import list_files, text_reader
from .sexp import q

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DATA_ACCESS_CAPABILITIES: frozenset[str] = frozenset(SURFACE_MAP["data-access"])

_SKIP_DIRS: frozenset[str] = frozenset({
    ".git",
    ".hg",
    ".svn",
    ".wingbox",
    "node_modules",
    "target",
    "vendor",
    ".venv",
    "venv",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "dist",
    "build",
    "out",
    ".next",
    ".nuxt",
    ".cache",
    ".tox",
    ".gradle",
    "bin",
    "obj",
    ".dart_tool",
    "coverage",
})

_JS_EXTS: tuple[str, ...] = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts", ".vue")
_FRONTEND_EXTS: tuple[str, ...] = _JS_EXTS + (".vue", ".svelte")
_HTTP_METHODS: frozenset[str] = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"})
_STATIC_ASSET_EXTS: tuple[str, ...] = (
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".webp", ".avif",
    ".css", ".scss", ".less", ".js", ".mjs", ".cjs", ".map", ".wasm",
    ".woff", ".woff2", ".ttf", ".eot", ".otf",
    ".html", ".htm", ".txt", ".xml", ".pdf", ".mp3", ".mp4", ".webm", ".ogg",
)

_TEST_DIR_EXACT: frozenset[str] = frozenset({
    "test", "tests", "__tests__", "spec", "specs", "e2e",
    "integration_test", "integration_tests", "__mocks__", "mocks",
    "fixtures", "testdata", "__snapshots__", "snapshots", "benchmarks",
})
_TEST_DIR_PREFIXES: frozenset[str] = frozenset({"test", "tests", "spec", "specs", "e2e"})
_TEST_STEM_SUFFIXES: tuple[str, ...] = (
    ".test", ".tests", ".spec", ".specs",
    "_test", "_tests", "_spec", "_specs",
    "-test", "-tests", "-spec", "-specs",
    ".e2e-spec", ".e2e-test",
    ".mock", ".mocks", ".fixture", ".fixtures", ".stories", ".story",
    ".entry",
)
_TEST_STEM_PREFIXES: tuple[str, ...] = ("test_", "tests_", "spec_", "test-", "spec-")
_CAMEL_TEST_SUFFIX_RE = re.compile(r"[a-z0-9](?:Test|Tests|Spec|Specs)$")

_SQL_SYSTEM_SCHEMAS: frozenset[str] = frozenset({
    "information_schema",
    "pg_catalog",
    "pg_toast",
    "pg_temp",
    "performance_schema",
})

_SQL_NON_TABLES: frozenset[str] = frozenset({
    "select", "from", "where", "set", "values", "into", "update", "delete", "insert",
    "join", "inner", "left", "right", "outer", "full", "cross", "natural", "on", "using",
    "as", "and", "or", "not", "in", "is", "null", "true", "false", "group", "order", "by",
    "having", "limit", "offset", "union", "all", "distinct", "case", "when", "then", "else",
    "end", "exists", "lateral", "unnest", "generate_series", "dual", "only", "table", "index",
    "view", "if", "temp", "temporary", "default", "returning", "conflict", "do", "nothing",
    "excluded", "current_timestamp", "information_schema", "pg_catalog", "sqlite_master",
    "skip", "of", "locked", "nowait", "cascade", "restrict",
})

_SURF_CACHE_VERSION = "v2"

_NON_ROUTER_RECEIVERS: frozenset[str] = frozenset({
    "axios", "ky", "got", "superagent", "http", "https", "client", "apiclient", "httpclient",
    "fetch", "$fetch", "map", "weakmap", "set", "cache", "store", "headers", "params",
    "searchparams", "urlsearchparams", "cookies", "session", "localstorage", "sessionstorage",
    "redis", "env", "config", "process", "fs", "path", "object", "reflect", "formdata",
    "window", "document", "console", "math", "json", "date", "promise", "array", "buffer",
    "req", "request", "res", "response", "reply", "ctx", "context", "next", "logger", "log",
})

_NON_CLIENT_RECEIVERS: frozenset[str] = frozenset({
    "app", "router", "server", "fastify", "hono", "koa", "express", "map", "weakmap", "set",
    "cache", "store", "headers", "params", "searchparams", "urlsearchparams", "cookies",
    "localstorage", "sessionstorage", "redis", "env", "config", "process", "fs", "path",
    "object", "reflect", "formdata", "req", "request", "res", "response", "reply", "ctx",
})

_SERVICE_CONTAINER_DIRS: frozenset[str] = frozenset({
    "services", "apps", "applications", "packages", "crates", "libs", "modules",
})
_SHARED_SCHEMA_SERVICE_NAMES: frozenset[str] = frozenset({
    "shared", "common", "commons", "db", "database", "prisma", "schema", "schemas", "models", "entities", "core",
})

ReadText = Callable[[str], Optional[str]]
ServiceResolver = Callable[[str], str]


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class BackendRoute:
    method: str
    path: str
    raw_path: str
    file: str
    line: int
    framework: str
    service: str = "root"

    def to_dict(self) -> dict[str, Any]:
        return {
            "method": self.method,
            "path": self.path,
            "rawPath": self.raw_path,
            "file": self.file,
            "line": self.line,
            "framework": self.framework,
            "service": self.service,
        }


@dataclass(frozen=True)
class FrontendCall:
    method: str
    path: str
    raw_path: str
    file: str
    line: int
    client: str
    service: str = "root"

    def to_dict(self) -> dict[str, Any]:
        return {
            "method": self.method,
            "path": self.path,
            "rawPath": self.raw_path,
            "file": self.file,
            "line": self.line,
            "client": self.client,
            "service": self.service,
        }


@dataclass(frozen=True)
class DataAccessEntry:
    kind: str         # schema-table | schema-model | query-table | orm-query | filesystem
    target: str       # normalized table/model/resource name
    raw_target: str   # source identifier or trimmed evidence
    file: str
    line: int
    role: str         # definition | query | io
    source: str       # sql-migration | prisma | sqlalchemy | gorm | diesel | sql-query | prisma-query | orm-query | filesystem
    service: str = "root"

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "target": self.target,
            "rawTarget": self.raw_target,
            "file": self.file,
            "line": self.line,
            "role": self.role,
            "source": self.source,
            "service": self.service,
        }


@dataclass(frozen=True)
class ServiceSurfaceSummary:
    service: str
    backend_api: tuple[BackendRoute, ...] = ()
    frontend_api: tuple[FrontendCall, ...] = ()
    data_access: tuple[DataAccessEntry, ...] = ()
    infra: tuple[infra.InfraEntry, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "counts": {
                "backendApi": len(self.backend_api),
                "frontendApi": len(self.frontend_api),
                "dataAccess": len(self.data_access),
                "infra": len(self.infra),
            },
            "backendApi": [r.to_dict() for r in self.backend_api],
            "frontendApi": [c.to_dict() for c in self.frontend_api],
            "dataAccess": [d.to_dict() for d in self.data_access],
            "infra": [entry.to_dict() for entry in self.infra],
        }


@dataclass(frozen=True)
class SurfaceInventory:
    backend_api: tuple[BackendRoute, ...] = ()
    frontend_api: tuple[FrontendCall, ...] = ()
    data_access: tuple[DataAccessEntry, ...] = ()
    openapi_servers: tuple[str, ...] = ()
    infra: tuple[infra.InfraEntry, ...] = ()

    def by_service(self) -> dict[str, ServiceSurfaceSummary]:
        b_map: dict[str, list[BackendRoute]] = defaultdict(list)
        f_map: dict[str, list[FrontendCall]] = defaultdict(list)
        d_map: dict[str, list[DataAccessEntry]] = defaultdict(list)
        services: set[str] = set()
        i_map: dict[str, list[infra.InfraEntry]] = defaultdict(list)
        for entry in self.infra:
            i_map[entry.service].append(entry)
            services.add(entry.service)
        for r in self.backend_api:
            b_map[r.service].append(r)
            services.add(r.service)
        for c in self.frontend_api:
            f_map[c.service].append(c)
            services.add(c.service)
        for d in self.data_access:
            d_map[d.service].append(d)
            services.add(d.service)
        return {
            svc: ServiceSurfaceSummary(
                service=svc,
                backend_api=tuple(b_map.get(svc, ())),
                frontend_api=tuple(f_map.get(svc, ())),
                data_access=tuple(d_map.get(svc, ())),
                infra=tuple(i_map.get(svc, ())),
            )
            for svc in sorted(services)
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "backendApi": [r.to_dict() for r in self.backend_api],
            "frontendApi": [c.to_dict() for c in self.frontend_api],
            "dataAccess": [d.to_dict() for d in self.data_access],
            "infra": [entry.to_dict() for entry in self.infra],
            "openapiServers": list(self.openapi_servers),
        }


@dataclass(frozen=True)
class SurfaceFinding:
    code: str            # SURF001 | SURF002 | SURF003
    inspection: str      # orphan-frontend-call | surface-contract-impact | data-access-leak
    severity: str        # warning | error | info
    surface: str         # frontend-api | backend-api | data-access
    file: str
    line: int
    message: str
    hint: str
    method: str = ""
    path: str = ""
    target: str = ""
    capability: str = ""
    layer: str = ""
    service: str = ""
    owner_service: str = ""
    dependents: tuple[str, ...] = ()
    related_routes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "code": self.code,
            "inspection": self.inspection,
            "severity": self.severity,
            "surface": self.surface,
            "file": self.file,
            "line": self.line,
            "message": self.message,
            "hint": self.hint,
        }
        if self.service:
            out["service"] = self.service
        if self.owner_service:
            out["ownerService"] = self.owner_service
        if self.method:
            out["method"] = self.method
        if self.path:
            out["path"] = self.path
        if self.target:
            out["target"] = self.target
        if self.capability:
            out["capability"] = self.capability
        if self.layer:
            out["layer"] = self.layer
        if self.dependents:
            out["dependents"] = list(self.dependents)
        if self.related_routes:
            out["relatedRoutes"] = list(self.related_routes)
        return out


@dataclass(frozen=True)
class SurfacesResult:
    status: str          # clean | findings | error
    workspace_root: str
    checked_files: tuple[str, ...]
    inventory: SurfaceInventory
    findings: tuple[SurfaceFinding, ...]
    elapsed_ms: float
    exit_code: int
    error: str = ""


# ---------------------------------------------------------------------------
# Pure path & naming helpers
# ---------------------------------------------------------------------------

def _norm_rel(path: str) -> str:
    cleaned = path.replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def default_service_for_file(rel_path: str) -> str:
    """Infer owning service/app from workspace path (`services/*`, `apps/*`, `packages/*`), else `'root'`."""
    norm = _norm_rel(rel_path)
    parts = norm.split("/")
    if len(parts) >= 3 and parts[0].lower() in _SERVICE_CONTAINER_DIRS:
        return f"{parts[0]}/{parts[1]}"
    return "root"


def make_service_resolver(
    configured_roots: Sequence[str] = (),
) -> ServiceResolver:
    """Build a deterministic file -> service resolver using configured parts/modules, then workspace dirs."""
    # Longest non-root prefix wins
    roots = sorted(
        {_norm_rel(r).strip("/") for r in configured_roots if r and _norm_rel(r).strip("/") not in ("", ".")},
        key=lambda p: (-len(p), p),
    )

    def _resolve(rel_path: str) -> str:
        norm = _norm_rel(rel_path)
        for root in roots:
            if norm == root or norm.startswith(root + "/"):
                return root
        return default_service_for_file(norm)

    return _resolve


def _is_exclusive_schema_owner(service: str) -> bool:
    """True when `service` represents an isolated service/app whose tables/models should not be queried by other services."""
    if not service or service in ("root", "."):
        return False
    leaf = service.rsplit("/", 1)[-1].lower()
    if leaf in _SHARED_SCHEMA_SERVICE_NAMES:
        return False
    return True


def _is_test_or_support_file(rel_path: str) -> bool:
    norm = _norm_rel(rel_path)
    if not norm:
        return True
    parts = norm.split("/")
    for seg in parts[:-1]:
        low = seg.lower()
        if low in _TEST_DIR_EXACT:
            return True
        head = re.split(r"[-_.]", low, maxsplit=1)[0]
        if head in _TEST_DIR_PREFIXES:
            return True
    base = parts[-1]
    low_base = base.lower()
    if low_base.endswith((".d.ts", ".d.mts", ".d.cts", ".min.js", ".min.mjs", ".min.cjs", ".bundle.js")):
        return True
    stem = base.rsplit(".", 1)[0] if "." in base else base
    low_stem = stem.lower()
    if low_stem.endswith(_TEST_STEM_SUFFIXES) or low_stem.startswith(_TEST_STEM_PREFIXES):
        return True
    if _CAMEL_TEST_SUFFIX_RE.search(stem):
        return True
    return False


def _line_number_at(text: str, offset: int) -> int:
    return text.count("\n", 0, max(0, offset)) + 1


_TEMPLATE_EXPR_RE = re.compile(r"\$\{[^}]+\}")
_DJANGO_REGEX_PARAM_RE = re.compile(r"\(\?P<[^>]+>[^)]+\)")
_ANGLE_PARAM_RE = re.compile(r"<[^>]+>")
_BRACE_PARAM_RE = re.compile(r"\{[^{}]+\}")
_BRACKET_PARAM_RE = re.compile(r"\[\[?\.{0,3}[^\[\]]+\]?\]")
_PRINTF_PARAM_RE = re.compile(r"%[sdvfq]")


def normalize_api_path(raw: str) -> str:
    """Normalize an API route or client URL path so parameter syntaxes match identically.

    Examples:
        `/api/users/:id` -> `/api/users/{param}`
        `/api/users/${userId}?active=1` -> `/api/users/{param}`
        `/api/users/[id]/` -> `/api/users/{param}`
        `/api/users/<int:pk>/` -> `/api/users/{param}`
    """
    text = raw.strip().strip("'\"`")
    if not text:
        return ""
    # Strip regex anchors from Django re_path
    if text.startswith("^"):
        text = text[1:]
    if text.endswith("$"):
        text = text[:-1]
    # Strip query string and fragment
    text = text.split("#", 1)[0].split("?", 1)[0].strip()
    if not text:
        return ""
    # Replace regex named groups before splitting segments (regex may contain slashes)
    text = _DJANGO_REGEX_PARAM_RE.sub("{param}", text)
    # Replace template expressions ${...}
    text = _TEMPLATE_EXPR_RE.sub("{param}", text)
    # Collapse repeated slashes
    text = re.sub(r"/{2,}", "/", text)
    if not text.startswith("/"):
        text = "/" + text

    segments: list[str] = []
    for seg in text.split("/"):
        if not seg:
            continue
        if seg.startswith(":") and len(seg) > 1:
            segments.append("{param}")
        elif seg == "*" or (seg.startswith("*") and len(seg) > 1):
            segments.append("{param}")
        elif _BRACKET_PARAM_RE.fullmatch(seg):
            segments.append("{param}")
        elif _ANGLE_PARAM_RE.fullmatch(seg):
            segments.append("{param}")
        elif _BRACE_PARAM_RE.fullmatch(seg):
            segments.append("{param}")
        elif _PRINTF_PARAM_RE.fullmatch(seg):
            segments.append("{param}")
        else:
            replaced = _ANGLE_PARAM_RE.sub("{param}", seg)
            replaced = _BRACE_PARAM_RE.sub("{param}", replaced)
            replaced = _BRACKET_PARAM_RE.sub("{param}", replaced)
            replaced = _PRINTF_PARAM_RE.sub("{param}", replaced)
            segments.append(replaced)

    if not segments:
        return "/"
    return "/" + "/".join(segments)


def _join_route_prefix(prefix: str, subpath: str) -> str:
    p = prefix.strip().rstrip("/")
    s = subpath.strip()
    if not p:
        return s or "/"
    if not s or s == "/":
        return p if p.startswith("/") else "/" + p
    if not s.startswith("/"):
        s = "/" + s
    joined = f"{p}{s}"
    return joined if joined.startswith("/") else "/" + joined


def _is_external_url(raw: str) -> bool:
    low = raw.strip().lower()
    return low.startswith(("http://", "https://", "ws://", "wss://", "//"))


def _match_openapi_server(raw_url: str, openapi_servers: Sequence[str]) -> Optional[str]:
    """If `raw_url` matches a configured OpenAPI server URL, return its relative API path."""
    cleaned = raw_url.strip()
    for server in openapi_servers:
        srv = server.strip().rstrip("/")
        if not srv:
            continue
        if cleaned == srv:
            return "/"
        if cleaned.startswith(srv + "/"):
            return cleaned[len(srv):]
        # Also allow server URL with base path (e.g. https://api.example.com/api/v1)
        m_srv = re.match(r"^(https?://[^/]+)(/.*)$", srv, re.IGNORECASE)
        if m_srv:
            origin, base_path = m_srv.group(1), m_srv.group(2)
            if cleaned.startswith(origin + "/"):
                rest = cleaned[len(origin):]
                if rest.startswith(base_path + "/") or rest == base_path:
                    return rest
    return None


def _is_static_asset_path(norm_path: str) -> bool:
    low = norm_path.lower()
    return any(low.endswith(ext) for ext in _STATIC_ASSET_EXTS)


def canonical_table_key(name: str) -> str:
    """Normalize a table or ORM model name so `User`, `user`, and `users` match."""
    cleaned = name.strip().strip("\"'`[]")
    if "." in cleaned:
        cleaned = cleaned.rsplit(".", 1)[-1].strip("\"'`[]")
    if not cleaned:
        return ""
    # CamelCase -> snake_case
    snake = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", cleaned)
    snake = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", snake).lower()
    snake = re.sub(r"[^a-z0-9_]", "", snake)
    if not snake:
        return ""
    # Simple, conservative singularization for table/model matching
    if len(snake) > 4 and snake.endswith("ies"):
        return snake[:-3] + "y"
    if len(snake) > 4 and snake.endswith((
        "ches", "shes", "xes", "zes", "sses",
        "iases", "canvases", "statuses", "bonuses", "campuses", "viruses", "atlases",
    )):
        return snake[:-2]
    if len(snake) > 3 and snake.endswith("s") and not snake.endswith(("ss", "us", "is", "as")):
        return snake[:-1]
    return snake


# ---------------------------------------------------------------------------
# OpenAPI extractor (YAML and JSON, stdlib only)
# ---------------------------------------------------------------------------

def _is_openapi_candidate_path(rel_path: str) -> bool:
    low = rel_path.lower()
    base = low.rsplit("/", 1)[-1]
    if not base.endswith((".yaml", ".yml", ".json")):
        return False
    return any(tok in base for tok in ("openapi", "swagger", "api-spec", "apispec"))


def _extract_openapi(rel_path: str, text: str) -> tuple[list[BackendRoute], list[str]]:
    routes: list[BackendRoute] = []
    servers: list[str] = []
    low = rel_path.lower()
    if low.endswith(".json"):
        try:
            data = json.loads(text)
        except ValueError:
            return routes, servers
        if not isinstance(data, dict) or ("openapi" not in data and "swagger" not in data):
            return routes, servers
        raw_servers = data.get("servers")
        if isinstance(raw_servers, list):
            for item in raw_servers:
                if isinstance(item, dict) and isinstance(item.get("url"), str) and item["url"].strip():
                    servers.append(item["url"].strip())
        base_path = data.get("basePath") if isinstance(data.get("basePath"), str) else ""
        if base_path and base_path.startswith("/") and base_path not in servers:
            servers.append(base_path)
        paths_obj = data.get("paths")
        if isinstance(paths_obj, dict):
            lines = text.splitlines()
            for raw_path, methods_obj in paths_obj.items():
                if not isinstance(raw_path, str) or not isinstance(methods_obj, dict):
                    continue
                path_line = 1
                needle = f'"{raw_path}"'
                for idx, line in enumerate(lines, start=1):
                    if needle in line:
                        path_line = idx
                        break
                for m_name in methods_obj:
                    up = str(m_name).upper()
                    if up in _HTTP_METHODS:
                        norm = normalize_api_path(raw_path)
                        if norm:
                            routes.append(BackendRoute(up, norm, raw_path, rel_path, path_line, "openapi"))
                            for srv in servers:
                                if srv.startswith("/") and srv != "/":
                                    prefixed = normalize_api_path(_join_route_prefix(srv, raw_path))
                                    if prefixed and prefixed != norm:
                                        routes.append(BackendRoute(up, prefixed, _join_route_prefix(srv, raw_path), rel_path, path_line, "openapi"))
        return routes, servers

    # Lightweight indentation-based OpenAPI YAML parser (no PyYAML required)
    if not re.search(r"^\s*(?:openapi|swagger)\s*:", text, re.MULTILINE):
        return routes, servers
    lines = text.splitlines()
    section = ""
    section_indent = -1
    current_path = ""
    current_path_indent = -1
    for lineno, raw_line in enumerate(lines, start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        # Top-level keys
        if indent == 0:
            current_path = ""
            current_path_indent = -1
            if stripped.startswith("servers:"):
                section = "servers"
                section_indent = 0
            elif stripped.startswith("paths:"):
                section = "paths"
                section_indent = 0
            elif stripped.startswith("basePath:"):
                val = stripped.split(":", 1)[1].strip().strip("'\"")
                if val.startswith("/"):
                    servers.append(val)
                section = ""
            else:
                section = ""
            continue

        if section == "servers":
            m_url = re.match(r"^(?:-\s*)?url\s*:\s*['\"]?([^'\"#\s]+)['\"]?", stripped)
            if m_url:
                servers.append(m_url.group(1).strip())
        elif section == "paths":
            # Path line like `  /api/users/{id}:` or `  "/api/users/{id}":`
            m_path = re.match(r"^['\"]?(/[^'\":\s]+)['\"]?\s*:\s*(?:#.*)?$", stripped)
            if m_path and (current_path_indent < 0 or indent <= current_path_indent):
                current_path = m_path.group(1)
                current_path_indent = indent
                continue
            if current_path and indent > current_path_indent:
                m_method = re.match(r"^(get|post|put|patch|delete|options|head)\s*:\s*(?:#.*)?$", stripped, re.IGNORECASE)
                if m_method:
                    method = m_method.group(1).upper()
                    norm = normalize_api_path(current_path)
                    if norm:
                        routes.append(BackendRoute(method, norm, current_path, rel_path, lineno, "openapi"))
                        for srv in servers:
                            if srv.startswith("/") and srv != "/":
                                prefixed = normalize_api_path(_join_route_prefix(srv, current_path))
                                if prefixed and prefixed != norm:
                                    routes.append(BackendRoute(method, prefixed, _join_route_prefix(srv, current_path), rel_path, lineno, "openapi"))
            elif indent <= section_indent:
                section = ""
                current_path = ""
    return routes, servers


# ---------------------------------------------------------------------------
# Backend API extractors (TS/JS, Python, Go, Rust)
# ---------------------------------------------------------------------------

_JS_BACKEND_IMPORT_RE = re.compile(
    r"""(?:from\s+|require\(\s*)['"](?:express|fastify|hono|koa|@koa/router|@nestjs/(?:common|core|platform-express|platform-fastify)|next/server|restify|@hapi/hapi)['"]"""
    r"""|\b(?:express|Fastify|Router)\s*\(|\bnew\s+Hono\s*\(""",
)
_JS_ROUTE_CALL_RE = re.compile(
    r"""\b([A-Za-z_$][A-Za-z0-9_$]*)\s*\.\s*(get|post|put|patch|delete|options|head|all)\s*\(\s*(['"`])(/[^'"`]*)\3""",
    re.IGNORECASE,
)
_JS_CHAIN_ROUTE_RE = re.compile(
    r"""\b([A-Za-z_$][A-Za-z0-9_$]*)\s*\.\s*route\s*\(\s*(['"`])(/[^'"`]*)\2\s*\)([^;]{0,400})""",
    re.DOTALL,
)
_JS_CHAIN_METHOD_RE = re.compile(r"""\.\s*(get|post|put|patch|delete|options|head|all)\s*\(""", re.IGNORECASE)
_JS_FASTIFY_ROUTE_OBJ_RE = re.compile(
    r"""\.\s*route\s*\(\s*\{([^{}]{0,400})\}\s*\)""",
    re.DOTALL,
)
_JS_BASE_PATH_RE = re.compile(
    r"""\b(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*[^;\n]*\.basePath\s*\(\s*(['"`])(/[^'"`]*)\2\s*\)"""
)
_JS_USE_MOUNT_RE = re.compile(
    r"""\b[A-Za-z_$][A-Za-z0-9_$]*\s*\.\s*(?:use|route)\s*\(\s*(['"`])(/[^'"`]*)\1\s*,\s*([A-Za-z_$][A-Za-z0-9_$]*)"""
)
_JS_FASTIFY_REGISTER_RE = re.compile(
    r"""\b[A-Za-z_$][A-Za-z0-9_$]*\s*\.\s*register\s*\(\s*([A-Za-z_$][A-Za-z0-9_$]*)\s*,\s*\{[^}]*prefix\s*:\s*(['"`])(/[^'"`]*)\2""",
    re.DOTALL,
)
_JS_IMPORT_REL_RE = re.compile(
    r"""import\s+([^;'"\n]+?)\s+from\s+['"](\.[^'"]+)['"]"""
)
_JS_REQUIRE_REL_RE = re.compile(
    r"""\b(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*|\{[^}]+\})\s*=\s*require\(\s*['"](\.[^'"]+)['"]\s*\)"""
)
_NEXT_APP_ROUTE_PATH_RE = re.compile(
    r"""^(?:.*/)?(?:src/)?app/(api(?:/.*)?)/route\.(?:ts|tsx|js|jsx|mjs|cjs)$""",
    re.IGNORECASE,
)
_NEXT_APP_HANDLER_RE = re.compile(
    r"""\bexport\s+(?:async\s+)?(?:function\s+(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\b|(?:const|let|var)\s+(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s*=)"""
)
_NEXT_PAGES_API_RE = re.compile(
    r"""^(?:.*/)?(?:src/)?pages/(api(?:/.*)?)\.(?:ts|tsx|js|jsx|mjs|cjs)$""",
    re.IGNORECASE,
)
_NEST_CONTROLLER_RE = re.compile(r"""@Controller\s*\(\s*(?:['"]([^'"]*)['"])?\s*\)""")
_NEST_METHOD_RE = re.compile(
    r"""@(Get|Post|Put|Patch|Delete|Options|Head|All)\s*\(\s*(?:['"]([^'"]*)['"])?\s*\)"""
)


def _resolve_relative_js_file(from_file: str, spec: str, known_files: set[str]) -> Optional[str]:
    folder = from_file.rpartition("/")[0]
    base = os.path.normpath(os.path.join(folder, spec)).replace("\\", "/").lstrip("./")
    if base in known_files:
        return base
    # Handle ESM .js -> .ts mapping
    stem = base
    for ext in (".js", ".mjs", ".cjs"):
        if base.endswith(ext):
            stem = base[:-len(ext)]
            break
    for ext in _JS_EXTS:
        cand = stem + ext
        if cand in known_files:
            return cand
    for idx in ("index.ts", "index.tsx", "index.js", "index.mjs"):
        cand = f"{stem}/{idx}"
        if cand in known_files:
            return cand
    return None


def _detect_js_framework(text: str) -> str:
    if re.search(r"""['"]fastify['"]|\bFastify\s*\(""", text):
        return "fastify"
    if re.search(r"""['"]hono['"]|\bnew\s+Hono\s*\(""", text):
        return "hono"
    if re.search(r"""['"]@nestjs/""", text):
        return "nestjs"
    if re.search(r"""['"]koa['"]|['"]@koa/router['"]""", text):
        return "koa"
    if re.search(r"""['"]next/server['"]""", text):
        return "nextjs"
    return "express"


def _extract_js_mounts(rel_path: str, cleaned: str, known_files: set[str]) -> dict[str, str]:
    """Extract cross-file router mount prefixes (`target_file -> prefix`) from an app entrypoint."""
    ident_to_file: dict[str, str] = {}
    for m in _JS_IMPORT_REL_RE.finditer(cleaned):
        clause, spec = m.group(1), m.group(2)
        target = _resolve_relative_js_file(rel_path, spec, known_files)
        if not target:
            continue
        # Default import or named imports
        for part in re.findall(r"[A-Za-z_$][A-Za-z0-9_$]*", clause):
            if part not in ("as", "type", "default"):
                ident_to_file[part] = target
    for m in _JS_REQUIRE_REL_RE.finditer(cleaned):
        lhs, spec = m.group(1), m.group(2)
        target = _resolve_relative_js_file(rel_path, spec, known_files)
        if not target:
            continue
        for part in re.findall(r"[A-Za-z_$][A-Za-z0-9_$]*", lhs):
            ident_to_file[part] = target

    mounts: dict[str, str] = {}
    for m in _JS_USE_MOUNT_RE.finditer(cleaned):
        prefix, ident = m.group(2), m.group(3)
        target = ident_to_file.get(ident)
        if target:
            mounts[target] = prefix
    for m in _JS_FASTIFY_REGISTER_RE.finditer(cleaned):
        ident, prefix = m.group(1), m.group(3)
        target = ident_to_file.get(ident)
        if target:
            mounts[target] = prefix
    return mounts


def _extract_procedural_file_route(rel_path: str) -> Optional[BackendRoute]:
    """Extract file-based procedural route `<dir>/$route_<pathParts>_<METHOD>.ts` (and JS/TS exts).

    Follows the convention where `_` separates path segments (empty or leading `_` targets
    the module root), `$param` becomes `:param`, and the route prefix comes from the module
    directory beneath the last `src/` root (or full parent directory when no `src/` root exists).
    """
    norm_rel = _norm_rel(rel_path)
    parts = norm_rel.split("/")
    base = parts[-1]
    stem, ext = os.path.splitext(base)
    if ext.lower() not in _JS_EXTS or not stem.startswith("$route_"):
        return None
    rest = stem[len("$route_"):]
    if not rest:
        return None
    idx = rest.rfind("_")
    path_raw = "" if idx == -1 else rest[:idx]
    method = rest if idx == -1 else rest[idx + 1:]
    if method not in _HTTP_METHODS:
        return None
    path_parts = [seg for seg in path_raw.split("_") if seg] if path_raw else []
    dir_parts = parts[:-1]
    src_idx = -1
    for i, seg in enumerate(dir_parts):
        if seg == "src":
            src_idx = i
    module_segments = dir_parts[src_idx + 1:] if src_idx >= 0 else dir_parts
    raw_segments = [
        f":{seg[1:]}" if seg.startswith("$") and len(seg) > 1 else seg
        for seg in (*module_segments, *path_parts)
        if seg
    ]
    raw_route = "/" + "/".join(raw_segments)
    norm_route = normalize_api_path(raw_route)
    if not norm_route:
        return None
    return BackendRoute(method, norm_route, raw_route, rel_path, 1, "file-route")


def _extract_js_backend_routes(
    rel_path: str,
    text: str,
    mount_prefix: str = "",
    cleaned: Optional[str] = None,
) -> list[BackendRoute]:
    routes: list[BackendRoute] = []
    if cleaned is None:
        cleaned = strip_c_comments_preserve_lines(text)

    # 0. Procedural file-based route convention: <dir>/$route_<pathParts>_<METHOD>.ts
    proc_route = _extract_procedural_file_route(rel_path)
    if proc_route is not None:
        routes.append(proc_route)
        return routes

    # 1. Next.js App Router: app/api/**/route.ts
    m_app = _NEXT_APP_ROUTE_PATH_RE.match(rel_path)
    if m_app:
        raw_segments = [seg for seg in m_app.group(1).split("/") if seg and not (seg.startswith("(") and seg.endswith(")"))]
        raw_route = "/" + "/".join(raw_segments)
        norm_route = normalize_api_path(raw_route)
        found_handler = False
        for hm in _NEXT_APP_HANDLER_RE.finditer(cleaned):
            verb = (hm.group(1) or hm.group(2) or "").upper()
            if verb in _HTTP_METHODS:
                found_handler = True
                routes.append(BackendRoute(verb, norm_route, raw_route, rel_path, _line_number_at(cleaned, hm.start()), "nextjs"))
        if not found_handler and re.search(r"\bexport\s+default\b", cleaned):
            routes.append(BackendRoute("ANY", norm_route, raw_route, rel_path, 1, "nextjs"))
        return routes

    # 2. Next.js Pages Router: pages/api/**/*.ts
    m_pages = _NEXT_PAGES_API_RE.match(rel_path)
    if m_pages:
        raw_seg_path = m_pages.group(1)
        if raw_seg_path.endswith("/index"):
            raw_seg_path = raw_seg_path[:-6]
        raw_route = "/" + raw_seg_path.lstrip("/")
        norm_route = normalize_api_path(raw_route)
        methods = sorted({m.group(1).upper() for m in re.finditer(r"""req\.method\s*===?\s*['"](GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)['"]""", cleaned, re.IGNORECASE)})
        if methods:
            for verb in methods:
                routes.append(BackendRoute(verb, norm_route, raw_route, rel_path, 1, "nextjs"))
        else:
            routes.append(BackendRoute("ANY", norm_route, raw_route, rel_path, 1, "nextjs"))
        return routes

    if not _JS_BACKEND_IMPORT_RE.search(cleaned):
        return routes

    framework = _detect_js_framework(cleaned)
    local_prefixes: dict[str, str] = {}
    for bm in _JS_BASE_PATH_RE.finditer(cleaned):
        local_prefixes[bm.group(1)] = bm.group(3)
    # Local app.use('/prefix', localRouter)
    for um in _JS_USE_MOUNT_RE.finditer(cleaned):
        local_prefixes[um.group(3)] = um.group(2)

    # 3. NestJS decorators
    if framework == "nestjs":
        ctrl_match = _NEST_CONTROLLER_RE.search(cleaned)
        ctrl_prefix = "/" + (ctrl_match.group(1) or "").strip("/") if ctrl_match and ctrl_match.group(1) else ""
        for mm in _NEST_METHOD_RE.finditer(cleaned):
            verb = mm.group(1).upper()
            verb = "ANY" if verb == "ALL" else verb
            sub = mm.group(2) or ""
            full_raw = _join_route_prefix(mount_prefix, _join_route_prefix(ctrl_prefix, sub))
            norm = normalize_api_path(full_raw)
            if norm:
                routes.append(BackendRoute(verb, norm, full_raw, rel_path, _line_number_at(cleaned, mm.start()), "nestjs"))

    # 4. Express / Fastify / Hono direct verb calls: app.get('/api/users/:id', ...)
    for m in _JS_ROUTE_CALL_RE.finditer(cleaned):
        recv = m.group(1)
        if recv.lower() in _NON_ROUTER_RECEIVERS:
            continue
        verb = m.group(2).upper()
        verb = "ANY" if verb == "ALL" else verb
        raw_sub = m.group(4)
        prefix = _join_route_prefix(mount_prefix, local_prefixes.get(recv, ""))
        full_raw = _join_route_prefix(prefix, raw_sub)
        norm = normalize_api_path(full_raw)
        if norm:
            routes.append(BackendRoute(verb, norm, full_raw, rel_path, _line_number_at(cleaned, m.start()), framework))

    # 5. Chained router.route('/users/:id').get(...).post(...)
    for cm in _JS_CHAIN_ROUTE_RE.finditer(cleaned):
        recv, raw_sub, tail = cm.group(1), cm.group(3), cm.group(4)
        if recv.lower() in _NON_ROUTER_RECEIVERS:
            continue
        prefix = _join_route_prefix(mount_prefix, local_prefixes.get(recv, ""))
        full_raw = _join_route_prefix(prefix, raw_sub)
        norm = normalize_api_path(full_raw)
        base_line = _line_number_at(cleaned, cm.start())
        for vm in _JS_CHAIN_METHOD_RE.finditer(tail):
            verb = vm.group(1).upper()
            verb = "ANY" if verb == "ALL" else verb
            if norm:
                routes.append(BackendRoute(verb, norm, full_raw, rel_path, base_line, framework))

    # 6. Fastify .route({ method: 'GET', url: '/api/...' })
    for fm in _JS_FASTIFY_ROUTE_OBJ_RE.finditer(cleaned):
        body = fm.group(1)
        url_m = re.search(r"""\b(?:url|path)\s*:\s*(['"`])(/[^'"`]*)\1""", body)
        meth_m = re.search(r"""\bmethod\s*:\s*(['"])([A-Za-z]+)\1""", body)
        if url_m:
            verb = meth_m.group(2).upper() if meth_m else "ANY"
            if verb == "ALL":
                verb = "ANY"
            full_raw = _join_route_prefix(mount_prefix, url_m.group(2))
            norm = normalize_api_path(full_raw)
            if norm:
                routes.append(BackendRoute(verb, norm, full_raw, rel_path, _line_number_at(cleaned, fm.start()), "fastify"))

    return routes


_PY_FRAMEWORK_RE = re.compile(
    r"""^[ \t]*(?:from|import)\s+(?:fastapi|flask|starlette|django\.urls|django\.conf\.urls|sanic|litestar|aiohttp\.web)\b"""
    r"""|\b(?:FastAPI|APIRouter|Flask|Blueprint)\s*\(""",
    re.MULTILINE,
)
_PY_ROUTER_PREFIX_RE = re.compile(
    r"""^[ \t]*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?:APIRouter|Blueprint)\s*\([^)]*?(?:prefix|url_prefix)\s*=\s*['"]([^'"]+)['"]""",
    re.MULTILINE | re.DOTALL,
)
_PY_DECORATOR_VERB_RE = re.compile(
    r"""^[ \t]*@([A-Za-z_][A-Za-z0-9_.]*)\.(get|post|put|patch|delete|options|head)\s*\(\s*r?(['"])([^'"]*)\3""",
    re.MULTILINE | re.IGNORECASE,
)
_PY_DECORATOR_ROUTE_RE = re.compile(
    r"""^[ \t]*@([A-Za-z_][A-Za-z0-9_.]*)\.(?:route|api_route)\s*\(\s*r?(['"])([^'"]*)\2([^)]*)\)""",
    re.MULTILINE | re.DOTALL,
)
_PY_METHODS_LIST_RE = re.compile(r"""methods\s*=\s*[\[\(]([^\]\)]+)[\]\)]""")
_PY_INCLUDE_ROUTER_RE = re.compile(
    r"""\.(?:include_router|register_blueprint)\s*\(\s*([A-Za-z_][A-Za-z0-9_.]*)([^)]*)\)""",
    re.DOTALL,
)
_PY_DJANGO_PATH_RE = re.compile(
    r"""\b(?:re_path|path)\s*\(\s*r?['"]([^'"]+)['"]\s*,"""
)


def _extract_py_mounts(rel_path: str, text: str, known_files: set[str]) -> dict[str, str]:
    """Resolve simple FastAPI `include_router(mod.router, prefix=...)` and Flask `register_blueprint(...)`."""
    mounts: dict[str, str] = {}
    if "include_router" not in text and "register_blueprint" not in text:
        return mounts
    ident_to_file: dict[str, str] = {}
    folder = rel_path.rpartition("/")[0]
    for m in re.finditer(r"^[ \t]*from\s+(\.?[A-Za-z0-9_.]+)\s+import\s+([^\n#]+)", text, re.MULTILINE):
        mod_spec, names_raw = m.group(1), m.group(2)
        if mod_spec.startswith("."):
            dots = len(mod_spec) - len(mod_spec.lstrip("."))
            rest_mod = mod_spec[dots:].replace(".", "/")
            base_dir = folder
            for _ in range(dots - 1):
                base_dir = base_dir.rpartition("/")[0]
            cand_prefix = f"{base_dir}/{rest_mod}".strip("/") if rest_mod else base_dir
        else:
            cand_prefix = mod_spec.replace(".", "/")
        for raw_name in names_raw.split(","):
            tok = raw_name.strip()
            if not tok:
                continue
            parts = tok.split(" as ")
            orig = parts[0].strip()
            alias = parts[1].strip() if len(parts) > 1 else orig
            for cand in (f"{cand_prefix}.py", f"{cand_prefix}/{orig}.py", f"{cand_prefix}/__init__.py"):
                cand_norm = cand.lstrip("/")
                if cand_norm in known_files:
                    ident_to_file[alias] = cand_norm
                    break
                # Suffix match when repo has src/ or backend/ prefix
                for kf in known_files:
                    if kf.endswith("/" + cand_norm):
                        ident_to_file[alias] = kf
                        break

    for im in _PY_INCLUDE_ROUTER_RE.finditer(text):
        arg, rest = im.group(1), im.group(2)
        pm = re.search(r"""(?:prefix|url_prefix)\s*=\s*['"]([^'"]+)['"]""", rest)
        if not pm:
            continue
        prefix = pm.group(1)
        root_ident = arg.split(".", 1)[0]
        target = ident_to_file.get(arg) or ident_to_file.get(root_ident)
        if target:
            mounts[target] = prefix
    return mounts


def _extract_py_backend_routes(rel_path: str, text: str, mount_prefix: str = "") -> list[BackendRoute]:
    routes: list[BackendRoute] = []
    if not _PY_FRAMEWORK_RE.search(text):
        return routes

    if re.search(r"\b(?:fastapi|APIRouter|FastAPI)\b", text):
        framework = "fastapi"
    elif re.search(r"\b(?:flask|Blueprint|Flask)\b", text):
        framework = "flask"
    elif re.search(r"\bdjango\b", text):
        framework = "django"
    else:
        framework = "fastapi"

    local_prefixes: dict[str, str] = {}
    for pm in _PY_ROUTER_PREFIX_RE.finditer(text):
        local_prefixes[pm.group(1)] = pm.group(2)
    # Also local app.include_router(router, prefix="/api")
    for im in _PY_INCLUDE_ROUTER_RE.finditer(text):
        arg, rest = im.group(1), im.group(2)
        pm = re.search(r"""(?:prefix|url_prefix)\s*=\s*['"]([^'"]+)['"]""", rest)
        if pm and "." not in arg:
            existing = local_prefixes.get(arg, "")
            local_prefixes[arg] = _join_route_prefix(pm.group(1), existing)

    for m in _PY_DECORATOR_VERB_RE.finditer(text):
        recv = m.group(1).split(".")[-1]
        verb = m.group(2).upper()
        raw_sub = m.group(4)
        prefix = _join_route_prefix(mount_prefix, local_prefixes.get(recv, ""))
        full_raw = _join_route_prefix(prefix, raw_sub)
        norm = normalize_api_path(full_raw)
        if norm:
            routes.append(BackendRoute(verb, norm, full_raw, rel_path, _line_number_at(text, m.start()), framework))

    for m in _PY_DECORATOR_ROUTE_RE.finditer(text):
        recv = m.group(1).split(".")[-1]
        raw_sub = m.group(3)
        rest = m.group(4)
        prefix = _join_route_prefix(mount_prefix, local_prefixes.get(recv, ""))
        full_raw = _join_route_prefix(prefix, raw_sub)
        norm = normalize_api_path(full_raw)
        if not norm:
            continue
        lineno = _line_number_at(text, m.start())
        ml = _PY_METHODS_LIST_RE.search(rest)
        if ml:
            methods = [tok.upper() for tok in re.findall(r"['\"]([A-Za-z]+)['\"]", ml.group(1)) if tok.upper() in _HTTP_METHODS]
        else:
            methods = ["GET"]
        for verb in (methods or ["GET"]):
            routes.append(BackendRoute(verb, norm, full_raw, rel_path, lineno, framework))

    if framework == "django" or rel_path.endswith("/urls.py") or rel_path == "urls.py":
        if re.search(r"\b(?:from\s+django\.|import\s+django\.)", text):
            for dm in _PY_DJANGO_PATH_RE.finditer(text):
                raw_sub = dm.group(1)
                # Ignore include() prefix entries that have no endpoint themselves unless non-include
                tail = text[dm.end():dm.end() + 80]
                if re.match(r"\s*include\s*\(", tail):
                    continue
                full_raw = _join_route_prefix(mount_prefix, "/" + raw_sub.lstrip("/"))
                norm = normalize_api_path(full_raw)
                if norm:
                    routes.append(BackendRoute("ANY", norm, full_raw, rel_path, _line_number_at(text, dm.start()), "django"))

    return routes


_GO_HTTP_IMPORT_RE = re.compile(
    r""""(?:net/http|github\.com/(?:gin-gonic/gin|go-chi/chi[\w/]*|labstack/echo[\w/]*|gofiber/fiber[\w/]*|gorilla/mux))" """.strip()
)
_GO_GROUP_RE = re.compile(r"""\b([A-Za-z_]\w*)\s*:?=\s*([A-Za-z_]\w*)\.Group\s*\(\s*"([^"]+)"\s*\)""")
_GO_HANDLE_RE = re.compile(r"""\b[A-Za-z_]\w*\.(?:HandleFunc|Handle)\s*\(\s*"([^"]+)"\s*,""")
_GO_GIN_ECHO_RE = re.compile(r"""\b([A-Za-z_]\w*)\.(GET|POST|PUT|PATCH|DELETE|OPTIONS|HEAD|Any)\s*\(\s*"([^"]+)"\s*,""")
_GO_CHI_RE = re.compile(r"""\b([A-Za-z_]\w*)\.(Get|Post|Put|Patch|Delete|Options|Head)\s*\(\s*"([^"]+)"\s*,""")
_GO_CHI_METHOD_RE = re.compile(r"""\b([A-Za-z_]\w*)\.Method(?:Func)?\s*\(\s*"([A-Za-z]+)"\s*,\s*"([^"]+)"\s*,""")
_GO_CHI_ROUTE_OPEN_RE = re.compile(r"""\.Route\s*\(\s*"([^"]+)"\s*,\s*func\s*\([^)]*\)\s*\{""")


def _extract_go_backend_routes(rel_path: str, text: str) -> list[BackendRoute]:
    routes: list[BackendRoute] = []
    if not _GO_HTTP_IMPORT_RE.search(text):
        return routes
    cleaned = strip_c_comments_preserve_lines(text, single_quote_char_literal=True, backtick_escapes=False)

    has_gin = "gin-gonic/gin" in cleaned
    has_echo = "labstack/echo" in cleaned
    has_chi = "go-chi/chi" in cleaned

    # Track Gin/Echo group prefixes (including nested groups)
    groups: dict[str, str] = {}
    for gm in _GO_GROUP_RE.finditer(cleaned):
        var, parent, seg = gm.group(1), gm.group(2), gm.group(3)
        groups[var] = _join_route_prefix(groups.get(parent, ""), seg)

    # Track Chi `.Route("/prefix", func(r chi.Router) { ... })` line spans
    chi_spans: list[tuple[int, int, str]] = []
    if has_chi:
        for rm in _GO_CHI_ROUTE_OPEN_RE.finditer(cleaned):
            prefix = rm.group(1)
            brace_pos = rm.end() - 1
            depth = 1
            pos = brace_pos + 1
            while pos < len(cleaned) and depth > 0:
                if cleaned[pos] == "{":
                    depth += 1
                elif cleaned[pos] == "}":
                    depth -= 1
                pos += 1
            chi_spans.append((rm.start(), pos, prefix))

    def _chi_prefix_at(offset: int) -> str:
        prefix = ""
        for start, end, seg in chi_spans:
            if start < offset < end:
                prefix = _join_route_prefix(prefix, seg)
        return prefix

    # 1. net/http HandleFunc / Handle
    for hm in _GO_HANDLE_RE.finditer(cleaned):
        raw_pat = hm.group(1).strip()
        m_go122 = re.match(r"^(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+(/\S*)$", raw_pat)
        if m_go122:
            verb, raw_path = m_go122.group(1), m_go122.group(2)
        elif raw_pat.startswith("/"):
            verb, raw_path = "ANY", raw_pat
        else:
            continue
        norm = normalize_api_path(raw_path)
        if norm:
            routes.append(BackendRoute(verb, norm, raw_path, rel_path, _line_number_at(cleaned, hm.start()), "go-http"))

    # 2. Gin / Echo uppercase verb methods
    if has_gin or has_echo:
        fw = "gin" if has_gin else "echo"
        for m in _GO_GIN_ECHO_RE.finditer(cleaned):
            recv, verb_raw, raw_sub = m.group(1), m.group(2), m.group(3)
            verb = "ANY" if verb_raw.upper() == "ANY" else verb_raw.upper()
            full_raw = _join_route_prefix(groups.get(recv, ""), raw_sub)
            norm = normalize_api_path(full_raw)
            if norm:
                routes.append(BackendRoute(verb, norm, full_raw, rel_path, _line_number_at(cleaned, m.start()), fw))

    # 3. Chi titlecase verb methods
    if has_chi:
        for m in _GO_CHI_RE.finditer(cleaned):
            recv, verb_raw, raw_sub = m.group(1), m.group(2), m.group(3)
            if recv.lower() in _NON_ROUTER_RECEIVERS:
                continue
            verb = verb_raw.upper()
            full_raw = _join_route_prefix(_chi_prefix_at(m.start()), raw_sub)
            norm = normalize_api_path(full_raw)
            if norm:
                routes.append(BackendRoute(verb, norm, full_raw, rel_path, _line_number_at(cleaned, m.start()), "chi"))
        for m in _GO_CHI_METHOD_RE.finditer(cleaned):
            verb = m.group(2).upper()
            raw_sub = m.group(3)
            if verb in _HTTP_METHODS:
                full_raw = _join_route_prefix(_chi_prefix_at(m.start()), raw_sub)
                norm = normalize_api_path(full_raw)
                if norm:
                    routes.append(BackendRoute(verb, norm, full_raw, rel_path, _line_number_at(cleaned, m.start()), "chi"))

    return routes


_RS_WEB_RE = re.compile(r"\b(?:axum|actix_web)\b|#\[(?:actix_web::)?(?:get|post|put|patch|delete|head|options)\s*\(")
_RS_AXUM_ROUTE_RE = re.compile(r"""\.route\s*\(\s*"(/[^"]*)"\s*,""")
_RS_AXUM_VERB_RE = re.compile(r"""\b(?:axum::routing::)?(get|post|put|patch|delete|head|options|any)\s*\(""")
_RS_ACTIX_ATTR_RE = re.compile(
    r"""#\[(?:actix_web::)?(get|post|put|patch|delete|head|options)\s*\(\s*"(/[^"]*)"\s*\)\]"""
)
_RS_ACTIX_WEB_METHOD_RE = re.compile(r"""\bweb::(get|post|put|patch|delete|head|options)\s*\(\s*\)""")


def _balanced_call_slice(text: str, open_paren_index: int, max_chars: int = 600) -> str:
    """Return substring inside matching parentheses starting at `open_paren_index`."""
    if open_paren_index < 0 or open_paren_index >= len(text) or text[open_paren_index] != "(":
        return ""
    depth = 1
    pos = open_paren_index + 1
    end_limit = min(len(text), open_paren_index + max_chars)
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
                    return text[open_paren_index + 1:pos]
        pos += 1
    return text[open_paren_index + 1:pos]


def _extract_rust_backend_routes(rel_path: str, text: str) -> list[BackendRoute]:
    routes: list[BackendRoute] = []
    if not _RS_WEB_RE.search(text):
        return routes
    cleaned = strip_c_comments_preserve_lines(
        text, single_quote_char_literal=True, backtick_escapes=False, rust_raw_strings=True
    )

    # 1. Actix attribute macros: #[get("/api/users/{id}")]
    for am in _RS_ACTIX_ATTR_RE.finditer(cleaned):
        verb = am.group(1).upper()
        raw_path = am.group(2)
        norm = normalize_api_path(raw_path)
        if norm:
            routes.append(BackendRoute(verb, norm, raw_path, rel_path, _line_number_at(cleaned, am.start()), "actix"))

    # 2. Axum & Actix `.route("/path", ...)`
    has_axum = "axum" in cleaned
    has_actix = "actix_web" in cleaned
    for rm in _RS_AXUM_ROUTE_RE.finditer(cleaned):
        raw_path = rm.group(1)
        norm = normalize_api_path(raw_path)
        if not norm:
            continue
        paren_idx = cleaned.find("(", rm.start())
        call_body = _balanced_call_slice(cleaned, paren_idx, max_chars=400)
        lineno = _line_number_at(cleaned, rm.start())
        if has_actix and "web::" in call_body:
            methods = [m.group(1).upper() for m in _RS_ACTIX_WEB_METHOD_RE.finditer(call_body)]
            for verb in (methods or ["ANY"]):
                routes.append(BackendRoute(verb, norm, raw_path, rel_path, lineno, "actix"))
        elif has_axum:
            # Skip first argument string literal before searching routing verbs
            after_comma = call_body.split(",", 1)[1] if "," in call_body else ""
            methods = [
                ("ANY" if m.group(1).upper() == "ANY" else m.group(1).upper())
                for m in _RS_AXUM_VERB_RE.finditer(after_comma)
            ]
            for verb in (methods or ["ANY"]):
                routes.append(BackendRoute(verb, norm, raw_path, rel_path, lineno, "axum"))

    return routes


# ---------------------------------------------------------------------------
# Frontend API surface extractor (TS/JS/JSX/TSX/Vue/Svelte)
# ---------------------------------------------------------------------------

_SCRIPT_TAG_RE = re.compile(r"<script\b[^>]*>(.*?)</script>", re.IGNORECASE | re.DOTALL)
_JS_CONST_DECL_RE = re.compile(
    r"""\b(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*(?::\s*string\s*)?=\s*([^\n;]+)"""
)
_JS_CLIENT_CREATE_RE = re.compile(
    r"""\b(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(?:axios|ky)\.create\s*\(\s*\{([^{}]{0,400})\}\s*\)""",
    re.DOTALL,
)
_JS_FETCH_RE = re.compile(r"""(?<![\w.$])(\$?fetch)\s*\(""")
_JS_AXIOS_METHOD_RE = re.compile(
    r"""\b([A-Za-z_$][A-Za-z0-9_$]*)\s*\.\s*(get|post|put|patch|delete|head|options)\s*(?:<[^>()]*>)?\s*\(""",
    re.IGNORECASE,
)
_JS_AXIOS_CONFIG_RE = re.compile(r"""(?<![\w.$])(axios|ky)\s*(?:<[^>()]*>)?\s*\(\s*\{([^{}]{0,500})\}""", re.DOTALL)
_JS_KY_CALL_RE = re.compile(r"""(?<![\w.$])ky\s*\(\s*(['"`][^'"`\n]+['"`]|[A-Za-z_$][A-Za-z0-9_$]*)""")
_JS_METHOD_OPT_RE = re.compile(r"""\bmethod\s*:\s*['"`](GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)['"`]""", re.IGNORECASE)

_NON_NEWLINE_RE = re.compile(r"[^\n]+")
_JS_MASK_SCAN_RE = re.compile(r"""["'`/{}]""")
_JS_DQ_STR_RE = re.compile(r'"(?:\\[\s\S]|[^"\\\n])*"')
_JS_SQ_STR_RE = re.compile(r"'(?:\\[\s\S]|[^'\\\n])*'")
_JS_REGEX_LIT_RE = re.compile(r"""/(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\n])+/""")
_JS_TPL_CHUNK_RE = re.compile(r"""(?:\\[\s\S]|[^`\\$]|\$(?!\{))+""")
_JS_REGEX_PREV_KW: frozenset[str] = frozenset({
    "return", "case", "throw", "yield", "await", "typeof", "void", "delete", "in", "of", "else", "do", "new",
})


def _blank_non_newlines(text: str) -> str:
    if "\n" not in text:
        return " " * len(text)
    return _NON_NEWLINE_RE.sub(lambda m: " " * (m.end() - m.start()), text)


def _can_start_js_regex(text: str, slash_pos: int) -> bool:
    j = slash_pos - 1
    while j >= 0 and text[j] in " \t\r\n":
        j -= 1
    if j < 0:
        return True
    prev = text[j]
    if prev in "([{,;:=!&|?+-*%^~<>":
        return True
    if prev.isalnum() or prev in "_$":
        k = j
        while k > 0 and (text[k - 1].isalnum() or text[k - 1] in "_$"):
            k -= 1
        return text[k:j + 1] in _JS_REGEX_PREV_KW
    return False


def _mask_js_string_literals(cleaned: str) -> str:
    """Replace contents of JS/TS string, regex, and template text literals with spaces.

    Preserves exact character offsets and newlines, keeps quote/backtick delimiters,
    and leaves `${ ... }` template interpolation expressions unmasked so real calls
    outside string text (including calls whose arguments are template literals) match
    at identical offsets while calls embedded inside strings (e.g. `browser.evaluate`)
    are ignored.
    """
    if not cleaned or ('"' not in cleaned and "'" not in cleaned and "`" not in cleaned):
        return cleaned
    n = len(cleaned)
    out: list[str] = []
    pos = 0
    in_template = False
    tpl_brace_stack: list[int] = []

    while pos < n:
        if in_template:
            m_chunk = _JS_TPL_CHUNK_RE.match(cleaned, pos)
            if m_chunk:
                out.append(_blank_non_newlines(m_chunk.group(0)))
                pos = m_chunk.end()
                continue
            ch = cleaned[pos]
            if ch == "`":
                out.append("`")
                pos += 1
                in_template = False
            elif ch == "$" and pos + 1 < n and cleaned[pos + 1] == "{":
                out.append("${")
                pos += 2
                tpl_brace_stack.append(1)
                in_template = False
            else:
                out.append("\n" if ch == "\n" else " ")
                pos += 1
            continue

        m_tok = _JS_MASK_SCAN_RE.search(cleaned, pos)
        if m_tok is None:
            out.append(cleaned[pos:])
            break
        tok_pos = m_tok.start()
        if tok_pos > pos:
            out.append(cleaned[pos:tok_pos])
        ch = cleaned[tok_pos]
        if ch == '"':
            m_s = _JS_DQ_STR_RE.match(cleaned, tok_pos)
            if m_s:
                raw_s = m_s.group(0)
                out.append('"' + _blank_non_newlines(raw_s[1:-1]) + '"')
                pos = m_s.end()
            else:
                out.append('"')
                pos = tok_pos + 1
        elif ch == "'":
            m_s = _JS_SQ_STR_RE.match(cleaned, tok_pos)
            if m_s:
                raw_s = m_s.group(0)
                out.append("'" + _blank_non_newlines(raw_s[1:-1]) + "'")
                pos = m_s.end()
            else:
                out.append("'")
                pos = tok_pos + 1
        elif ch == "`":
            out.append("`")
            pos = tok_pos + 1
            in_template = True
        elif ch == "{":
            out.append("{")
            if tpl_brace_stack:
                tpl_brace_stack[-1] += 1
            pos = tok_pos + 1
        elif ch == "}":
            out.append("}")
            pos = tok_pos + 1
            if tpl_brace_stack:
                tpl_brace_stack[-1] -= 1
                if tpl_brace_stack[-1] == 0:
                    tpl_brace_stack.pop()
                    in_template = True
        elif ch == "/":
            if _can_start_js_regex(cleaned, tok_pos):
                m_rx = _JS_REGEX_LIT_RE.match(cleaned, tok_pos)
                if m_rx:
                    raw_rx = m_rx.group(0)
                    out.append("/" + (" " * (len(raw_rx) - 2)) + "/")
                    pos = m_rx.end()
                    continue
            out.append("/")
            pos = tok_pos + 1

    return "".join(out)


def _extract_script_preserving_lines(rel_path: str, text: str) -> str:
    if not rel_path.lower().endswith((".vue", ".svelte")):
        return text
    out_lines = [""] * (text.count("\n") + 1)
    for m in _SCRIPT_TAG_RE.finditer(text):
        start_line = _line_number_at(text, m.start(1)) - 1
        for offset, line in enumerate(m.group(1).splitlines()):
            if start_line + offset < len(out_lines):
                out_lines[start_line + offset] = line
    return "\n".join(out_lines)


def _extract_js_constants(cleaned: str) -> tuple[dict[str, str], dict[str, str], dict[str, list[tuple[int, str]]]]:
    """Return `(string_consts, client_base_urls, scoped_const_decls)` resolved up to 2 passes."""
    decl_entries: list[tuple[int, str, str]] = []
    raw_exprs: dict[str, str] = {}
    resolved: dict[str, str] = {}
    for m in _JS_CONST_DECL_RE.finditer(cleaned):
        name = m.group(1)
        rhs, _ = _split_first_argument(m.group(2))
        if not rhs:
            continue
        if rhs[0] in ("'", '"', "`") or "+" in rhs:
            decl_entries.append((m.start(), name, rhs))
            raw_exprs[name] = rhs
            val = _resolve_js_url_expr(rhs, {})
            if val is not None:
                resolved[name] = val

    for _ in range(2):
        changed = False
        for name, expr in raw_exprs.items():
            new_val = _resolve_js_url_expr(expr, resolved)
            if new_val is not None and new_val != resolved.get(name):
                resolved[name] = new_val
                changed = True
        for name, val in list(resolved.items()):
            if "${" not in val:
                continue

            def _subst(match: re.Match[str]) -> str:
                expr_var = match.group(1).strip()
                return resolved.get(expr_var, match.group(0))

            new_val = re.sub(r"\$\{([A-Za-z_$][A-Za-z0-9_$]*)\}", _subst, val)
            if new_val != val:
                resolved[name] = new_val
                changed = True
        if not changed:
            break

    scoped_decls: dict[str, list[tuple[int, str]]] = {}
    for pos, name, expr in decl_entries:
        val = _resolve_js_url_expr(expr, resolved)
        if val is not None:
            if "${" in val:
                val = re.sub(
                    r"\$\{([A-Za-z_$][A-Za-z0-9_$]*)\}",
                    lambda match: resolved.get(match.group(1).strip(), match.group(0)),
                    val,
                )
            scoped_decls.setdefault(name, []).append((pos, val))
    multi_decls = {k: v for k, v in scoped_decls.items() if len(v) > 1}

    client_bases: dict[str, str] = {}
    for cm in _JS_CLIENT_CREATE_RE.finditer(cleaned):
        var_name, body = cm.group(1), cm.group(2)
        bm = re.search(r"""\b(?:baseURL|prefixUrl)\s*:\s*(['"`])([^'"`\n]+)\1""", body)
        if bm:
            base_val = bm.group(2)
            base_val = re.sub(
                r"\$\{([A-Za-z_$][A-Za-z0-9_$]*)\}",
                lambda m: resolved.get(m.group(1), m.group(0)),
                base_val,
            )
            client_bases[var_name] = base_val
        else:
            bm_id = re.search(r"""\b(?:baseURL|prefixUrl)\s*:\s*([A-Za-z_$][A-Za-z0-9_$]*)\b""", body)
            if bm_id and bm_id.group(1) in resolved:
                client_bases[var_name] = resolved[bm_id.group(1)]
            else:
                client_bases[var_name] = ""
    return resolved, client_bases, multi_decls


def _consts_at_offset(
    consts: Mapping[str, str],
    multi_decls: Mapping[str, Sequence[tuple[int, str]]],
    offset: int,
) -> Mapping[str, str]:
    """Return constants effective at `offset`, resolving shadowed local `const` declarations."""
    if not multi_decls:
        return consts
    eff = dict(consts)
    for name, entries in multi_decls.items():
        chosen: Optional[str] = None
        for pos, val in entries:
            if pos < offset:
                chosen = val
            else:
                break
        if chosen is not None:
            eff[name] = chosen
    return eff


def _split_first_argument(call_body: str) -> tuple[str, str]:
    """Split `arg0, rest...` respecting quotes, templates, brackets, and parentheses."""
    depth = 0
    in_quote: Optional[str] = None
    for idx, ch in enumerate(call_body):
        if in_quote is not None:
            if ch == "\\" and idx + 1 < len(call_body):
                continue
            if ch == in_quote:
                in_quote = None
            continue
        if ch in ("'", '"', "`"):
            in_quote = ch
        elif ch in ("(", "[", "{"):
            depth += 1
        elif ch in (")", "]", "}"):
            depth = max(0, depth - 1)
        elif ch == "," and depth == 0:
            return call_body[:idx].strip(), call_body[idx + 1:].strip()
    return call_body.strip(), ""


def _resolve_js_url_expr(expr: str, consts: Mapping[str, str]) -> Optional[str]:
    """Resolve a JS URL expression (literal, template literal, const, or `+` concat) to a raw URL string."""
    s = expr.strip()
    if not s:
        return None
    # Single quoted or double quoted literal
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        inner = s[1:-1]
        if s[0] not in inner:
            return inner
    # Template literal `...`
    if len(s) >= 2 and s[0] == "`" and s[-1] == "`":
        inner = s[1:-1]

        def _tpl_replace(m: re.Match[str]) -> str:
            var = m.group(1).strip()
            if var in consts:
                return consts[var]
            return "${" + var + "}"

        return re.sub(r"\$\{([^}]+)\}", _tpl_replace, inner)
    # Identifier constant
    if re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", s):
        return consts.get(s)
    # String concatenation: API_BASE + '/users/' + id
    if "+" in s:
        parts = _split_plus_expr(s)
        if len(parts) >= 2:
            assembled: list[str] = []
            saw_literal_or_const = False
            for part in parts:
                p = part.strip()
                if len(p) >= 2 and p[0] == p[-1] and p[0] in ("'", '"', "`"):
                    resolved_part = _resolve_js_url_expr(p, consts)
                    if resolved_part is not None:
                        assembled.append(resolved_part)
                        saw_literal_or_const = True
                        continue
                if re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", p) and p in consts:
                    assembled.append(consts[p])
                    saw_literal_or_const = True
                else:
                    assembled.append("{param}")
            if saw_literal_or_const:
                return "".join(assembled)
    return None


def _split_plus_expr(expr: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    in_quote: Optional[str] = None
    i = 0
    while i < len(expr):
        ch = expr[i]
        if in_quote is not None:
            buf.append(ch)
            if ch == "\\" and i + 1 < len(expr):
                buf.append(expr[i + 1])
                i += 2
                continue
            if ch == in_quote:
                in_quote = None
        else:
            if ch in ("'", '"', "`"):
                in_quote = ch
                buf.append(ch)
            elif ch in ("(", "[", "{"):
                depth += 1
                buf.append(ch)
            elif ch in (")", "]", "}"):
                depth = max(0, depth - 1)
                buf.append(ch)
            elif ch == "+" and depth == 0:
                parts.append("".join(buf))
                buf = []
            else:
                buf.append(ch)
        i += 1
    if buf:
        parts.append("".join(buf))
    return parts


def _normalize_frontend_url(
    raw_url: str,
    base_prefix: str,
    openapi_servers: Sequence[str],
) -> Optional[tuple[str, str]]:
    """Return `(normalized_path, raw_combined)` or `None` if external/asset/unresolvable."""
    combined = raw_url.strip()
    if base_prefix:
        if _is_external_url(combined):
            pass
        elif _is_external_url(base_prefix):
            combined = base_prefix.rstrip("/") + "/" + combined.lstrip("/")
        else:
            combined = _join_route_prefix(base_prefix, combined)

    if not combined:
        return None

    if _is_external_url(combined):
        matched = _match_openapi_server(combined, openapi_servers)
        if matched is None:
            return None
        combined = matched

    # Ignore unresolved leading template expressions like `${process.env.HOST}/foo`
    if not combined.startswith("/"):
        return None
    norm = normalize_api_path(combined)
    if not norm or _is_static_asset_path(norm):
        return None
    return norm, combined


def _extract_frontend_calls(
    rel_path: str,
    text: str,
    openapi_servers: Sequence[str],
    backend_route_lines: set[tuple[str, int]],
    cleaned: Optional[str] = None,
) -> list[FrontendCall]:
    calls: list[FrontendCall] = []
    if cleaned is None:
        script_text = _extract_script_preserving_lines(rel_path, text)
        cleaned = strip_c_comments_preserve_lines(script_text)
    consts, client_bases, multi_decls = _extract_js_constants(cleaned)

    has_backend_fw = bool(_JS_BACKEND_IMPORT_RE.search(cleaned))
    known_client_names = {"axios", "ky", "apiclient", "httpclient", "api", "client"} | {k.lower() for k in client_bases}
    client_base_by_lower = {k.lower(): v for k, v in client_bases.items()}

    seen: set[tuple[int, str, str, str]] = set()

    def _add(method: str, norm_path: str, raw_path: str, line: int, client: str) -> None:
        if (rel_path, line) in backend_route_lines:
            return
        key = (line, method, norm_path, client)
        if key not in seen:
            seen.add(key)
            calls.append(FrontendCall(method, norm_path, raw_path, rel_path, line, client))

    # Mask string/template/regex literal bodies so `fetch(...)`/`axios(...)` inside strings
    # (e.g. `browser.evaluate({ expression: `fetch('/api/v1/...')` })`) are never matched.
    masked = _mask_js_string_literals(cleaned)

    # 1. fetch(...) and $fetch(...)
    for m in _JS_FETCH_RE.finditer(masked):
        client = m.group(1)
        paren_idx = cleaned.find("(", m.start())
        body = _balanced_call_slice(cleaned, paren_idx, max_chars=700)
        arg0, rest = _split_first_argument(body)
        raw_url = _resolve_js_url_expr(arg0, _consts_at_offset(consts, multi_decls, m.start()))
        if not raw_url:
            continue
        res = _normalize_frontend_url(raw_url, "", openapi_servers)
        if res is None:
            continue
        norm_path, combined = res
        mm = _JS_METHOD_OPT_RE.search(rest)
        method = mm.group(1).upper() if mm else "GET"
        _add(method, norm_path, combined, _line_number_at(cleaned, m.start()), client)

    # 2. axios({ method: 'POST', url: '/api/...' }) / ky({ ... })
    for m in _JS_AXIOS_CONFIG_RE.finditer(masked):
        client = m.group(1)
        body = cleaned[m.start(2):m.end(2)]
        um = re.search(r"""\burl\s*:\s*([^,\n}]+)""", body)
        if not um:
            continue
        raw_url = _resolve_js_url_expr(um.group(1).strip(), _consts_at_offset(consts, multi_decls, m.start()))
        if not raw_url:
            continue
        res = _normalize_frontend_url(raw_url, "", openapi_servers)
        if res is None:
            continue
        norm_path, combined = res
        mm = _JS_METHOD_OPT_RE.search(body)
        method = mm.group(1).upper() if mm else "GET"
        _add(method, norm_path, combined, _line_number_at(cleaned, m.start()), client)

    # 3. ky('/api/...', { method: 'POST' })
    for m in _JS_KY_CALL_RE.finditer(masked):
        paren_idx = cleaned.find("(", m.start())
        body = _balanced_call_slice(cleaned, paren_idx, max_chars=500)
        arg0, rest = _split_first_argument(body)
        raw_url = _resolve_js_url_expr(arg0, _consts_at_offset(consts, multi_decls, m.start()))
        if not raw_url:
            continue
        res = _normalize_frontend_url(raw_url, "", openapi_servers)
        if res is None:
            continue
        norm_path, combined = res
        mm = _JS_METHOD_OPT_RE.search(rest)
        method = mm.group(1).upper() if mm else "GET"
        _add(method, norm_path, combined, _line_number_at(cleaned, m.start()), "ky")

    # 4. axios.get / ky.post / apiClient.delete / custom axios.create client calls
    for m in _JS_AXIOS_METHOD_RE.finditer(masked):
        recv = m.group(1)
        recv_low = recv.lower()
        if recv_low in _NON_CLIENT_RECEIVERS:
            continue
        if has_backend_fw and recv_low not in ("axios", "ky", "apiclient", "httpclient") and recv_low not in client_base_by_lower:
            continue
        if recv_low not in known_client_names and not recv_low.endswith(("client", "api")):
            continue
        verb = m.group(2).upper()
        paren_idx = cleaned.find("(", m.start())
        body = _balanced_call_slice(cleaned, paren_idx, max_chars=500)
        arg0, _rest = _split_first_argument(body)
        raw_url = _resolve_js_url_expr(arg0, _consts_at_offset(consts, multi_decls, m.start()))
        if not raw_url:
            continue
        base_prefix = client_base_by_lower.get(recv_low, "")
        res = _normalize_frontend_url(raw_url, base_prefix, openapi_servers)
        if res is None:
            continue
        norm_path, combined = res
        client_label = recv if recv_low in ("axios", "ky") else ("apiClient" if recv_low not in ("axios", "ky") else recv_low)
        _add(verb, norm_path, combined, _line_number_at(cleaned, m.start()), client_label)

    return calls


# ---------------------------------------------------------------------------
# Data Access surface extractor (SQL, Prisma, SQLAlchemy, GORM, Diesel, FS)
# ---------------------------------------------------------------------------

_SQL_CREATE_ALTER_RE = re.compile(
    r"""\b(?:CREATE\s+(?:TEMP(?:ORARY)?\s+)?TABLE|ALTER\s+TABLE)\s+(?:IF\s+(?:NOT\s+)?EXISTS\s+)?(?:ONLY\s+)?(?:["`\[\]]?([A-Za-z_]\w*)["`\[\]]?\.)?["`\[\]]?([A-Za-z_][A-Za-z0-9_]*)["`\[\]]?""",
    re.IGNORECASE,
)
_SQL_TABLE_REF_RE = re.compile(
    r"""\b(FROM|JOIN|INTO|UPDATE)\s+(?:ONLY\s+)?(?:["`\[\]]?([A-Za-z_]\w*)["`\[\]]?\.)?["`\[\]]?([A-Za-z_][A-Za-z0-9_]*)["`\[\]]?""",
    re.IGNORECASE,
)
_SQL_FOR_UPDATE_RE = re.compile(
    r"""\b(?:FOR(?:\s+NO\s+KEY)?|ON)\s+UPDATE(?:\s+OF\s+[A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)?(?:\s+(?:NOWAIT|SKIP\s+LOCKED))?\b""",
    re.IGNORECASE,
)
_SQL_DISTINCT_FROM_RE = re.compile(
    r"""\bIS\s+(?:NOT\s+)?DISTINCT\s+FROM\b""",
    re.IGNORECASE,
)
_SQL_CTE_START_RE = re.compile(
    r"""\bWITH\s+(?:RECURSIVE\s+)?["`\[\]]?([A-Za-z_][A-Za-z0-9_]*)["`\[\]]?(?:\s*\([^)]*\))?\s+AS\s+(?:(?:NOT\s+)?MATERIALIZED\s+)?\(""",
    re.IGNORECASE,
)
_SQL_CTE_NEXT_RE = re.compile(
    r"""(?:\s*['"`]\s*\+\s*['"`])?\s*,\s*["`\[\]]?([A-Za-z_][A-Za-z0-9_]*)["`\[\]]?(?:\s*\([^)]*\))?\s+AS\s+(?:(?:NOT\s+)?MATERIALIZED\s+)?\(""",
    re.IGNORECASE,
)
_SQL_DDL_CONTEXT_RE = re.compile(
    r"""(?:\.(?:exec|execute|executescript|query|raw)\s*\(|\bsql\s*[:`])"""
)
_PY_COMMENT_LINE_RE = re.compile(r"^[ \t]*#.*$", re.MULTILINE)
_PRISMA_MODEL_RE = re.compile(r"""^[ \t]*model\s+([A-Za-z_][A-Za-z0-9_]*)\s*\{""", re.MULTILINE)
_PRISMA_MAP_RE = re.compile(r"""@@map\s*\(\s*"([^"]+)"\s*\)""")
_PRISMA_QUERY_RE = re.compile(
    r"""\bprisma\.([A-Za-z_][A-Za-z0-9_]*)\.(?:findMany|findUnique|findFirst|findUniqueOrThrow|findFirstOrThrow|create|createMany|update|updateMany|upsert|delete|deleteMany|count|aggregate|groupBy)\s*\("""
)
_KNEX_KYSELY_QUERY_RE = re.compile(
    r"""(?:\bknex|\.(?:selectFrom|insertInto|updateTable|deleteFrom))\s*\(\s*['"`]([A-Za-z_][A-Za-z0-9_]*)['"`]"""
)
_TS_ENTITY_DEF_RE = re.compile(
    r"""@Entity\s*\(\s*['"]([A-Za-z_][A-Za-z0-9_]*)['"]\s*\)|\b(?:pgTable|mysqlTable|sqliteTable)\s*\(\s*['"]([A-Za-z_][A-Za-z0-9_]*)['"]"""
)
_PY_TABLENAME_RE = re.compile(r"""\b(?:__tablename__|db_table)\s*=\s*['"]([A-Za-z_][A-Za-z0-9_]*)['"]""")
_PY_SA_TABLE_RE = re.compile(r"""\bTable\s*\(\s*['"]([A-Za-z_][A-Za-z0-9_]*)['"]""")
_PY_SA_QUERY_RE = re.compile(r"""\b(?:session\.query|select)\s*\(\s*([A-Z][A-Za-z0-9_]*)\s*[,\)]""")
_GO_GORM_TABLENAME_RE = re.compile(
    r"""func\s*\([^)]+\)\s*TableName\s*\(\s*\)\s*string\s*\{\s*return\s+"([A-Za-z_][A-Za-z0-9_]*)"\s*\}""",
    re.DOTALL,
)
_GO_GORM_STRUCT_RE = re.compile(r"""type\s+([A-Z][A-Za-z0-9_]*)\s+struct\s*\{([^}]*)\}""", re.DOTALL)
_GO_GORM_QUERY_RE = re.compile(r"""\.Table\s*\(\s*"([A-Za-z_][A-Za-z0-9_]*)"\s*\)|\.Model\s*\(\s*&?([A-Z][A-Za-z0-9_]*)\s*\{""")
_RS_DIESEL_TABLE_MACRO_RE = re.compile(r"""\b(?:diesel::)?table!\s*\{\s*(?:use\s+[^;]+;\s*)?([a-z_][a-z0-9_]*)\s*\(""", re.DOTALL)
_RS_DIESEL_ATTR_RE = re.compile(r"""#\[diesel\([^)]*table_name\s*=\s*(?:"([A-Za-z_][A-Za-z0-9_]*)"|([a-z_][a-z0-9_]*))""")
_RS_DIESEL_QUERY_RE = re.compile(r"""\b(?:schema::)?([a-z_][a-z0-9_]*)::(?:table|dsl)\b""")


def _find_matching_sql_paren(text: str, open_idx: int, max_chars: int = 20000) -> int:
    """Find the index of the matching `)` for `text[open_idx] == '('`, or -1."""
    if open_idx < 0 or open_idx >= len(text) or text[open_idx] != "(":
        return -1
    depth = 1
    pos = open_idx + 1
    limit = min(len(text), open_idx + max_chars)
    in_quote: Optional[str] = None
    while pos < limit:
        ch = text[pos]
        if in_quote is not None:
            if ch == "\\" and pos + 1 < limit:
                pos += 2
                continue
            if ch == in_quote:
                if pos + 1 < limit and text[pos + 1] == in_quote:
                    pos += 2
                    continue
                in_quote = None
            pos += 1
            continue
        if ch in ("'", '"'):
            in_quote = ch
        elif ch == "-" and pos + 1 < limit and text[pos + 1] == "-":
            nl = text.find("\n", pos + 2, limit)
            if nl < 0:
                return -1
            pos = nl + 1
            continue
        elif ch == "/" and pos + 1 < limit and text[pos + 1] == "*":
            end_blk = text.find("*/", pos + 2, limit)
            if end_blk < 0:
                return -1
            pos = end_blk + 2
            continue
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return pos
        pos += 1
    return -1


def _extract_sql_cte_names(text: str) -> frozenset[str]:
    """Collect lowercase CTE names from `WITH [RECURSIVE] <name> AS (` and chained `, <name> AS (`."""
    if "with" not in text.lower():
        return frozenset()
    ctes: set[str] = set()
    for m in _SQL_CTE_START_RE.finditer(text):
        ctes.add(m.group(1).lower())
        close_idx = _find_matching_sql_paren(text, m.end() - 1)
        while close_idx >= 0:
            nxt = _SQL_CTE_NEXT_RE.match(text, close_idx + 1)
            if nxt is None:
                break
            ctes.add(nxt.group(1).lower())
            close_idx = _find_matching_sql_paren(text, nxt.end() - 1)
    return frozenset(ctes)


def _is_valid_sql_table_name(
    schema: Optional[str],
    tbl: str,
    cte_names: AbstractSet[str] = frozenset(),
) -> bool:
    if schema:
        s_low = schema.lower()
        if s_low in _SQL_SYSTEM_SCHEMAS or s_low.startswith("pg_temp"):
            return False
    t_low = tbl.lower()
    if t_low in _SQL_NON_TABLES or t_low in cte_names:
        return False
    if t_low.startswith(("pg_", "sqlite_")):
        return False
    return True


def _sanitize_sql_for_table_scan(snippet: str) -> str:
    """Neutralize `FOR UPDATE [OF ...] [SKIP LOCKED]` and `IS [NOT] DISTINCT FROM` while keeping offsets/newlines."""
    sanitized = _SQL_FOR_UPDATE_RE.sub(lambda m: _blank_non_newlines(m.group(0)), snippet)
    sanitized = _SQL_DISTINCT_FROM_RE.sub(lambda m: _blank_non_newlines(m.group(0)), sanitized)
    return sanitized


def _extract_sql_tables_from_text(
    snippet: str,
    cte_names: AbstractSet[str] = frozenset(),
) -> list[str]:
    sanitized = _sanitize_sql_for_table_scan(snippet)
    found: list[str] = []
    for m in _SQL_TABLE_REF_RE.finditer(sanitized):
        kw = m.group(1).upper()
        schema = m.group(2)
        tbl = m.group(3)
        # Reject Postgres set-returning functions (`FROM jsonb_array_elements(...)`, `JOIN jsonb_to_recordset(...)`),
        # while still allowing `INSERT INTO users(id, email) ...`.
        if kw in ("FROM", "JOIN") and sanitized[m.end():].lstrip().startswith("("):
            continue
        if _is_valid_sql_table_name(schema, tbl, cte_names):
            found.append(tbl)
    return found


def _extract_data_access(
    rel_path: str,
    text: str,
    cap_findings: Sequence[CapabilityFinding],
    cleaned: Optional[str] = None,
) -> list[DataAccessEntry]:
    entries: list[DataAccessEntry] = []
    seen: set[tuple[str, str, int, str]] = set()
    low = rel_path.lower()

    def _add(kind: str, raw_target: str, line: int, role: str, source: str, explicit_target: Optional[str] = None) -> None:
        target = explicit_target if explicit_target is not None else canonical_table_key(raw_target)
        if not target:
            return
        key = (kind, target, line, role)
        if key not in seen:
            seen.add(key)
            entries.append(DataAccessEntry(kind, target, raw_target, rel_path, line, role, source))

    file_ctes = _extract_sql_cte_names(text)

    # 1. SQL migration / query files (*.sql)
    if low.endswith(".sql"):
        for m in _SQL_CREATE_ALTER_RE.finditer(text):
            schema, tbl = m.group(1), m.group(2)
            if _is_valid_sql_table_name(schema, tbl):
                _add("schema-table", tbl, _line_number_at(text, m.start()), "definition", "sql-migration")
        sanitized = _sanitize_sql_for_table_scan(text)
        for m in _SQL_TABLE_REF_RE.finditer(sanitized):
            kw, schema, tbl = m.group(1).upper(), m.group(2), m.group(3)
            if kw in ("FROM", "JOIN") and sanitized[m.end():].lstrip().startswith("("):
                continue
            if _is_valid_sql_table_name(schema, tbl, file_ctes):
                _add("query-table", tbl, _line_number_at(sanitized, m.start()), "query", "sql-query")
        return entries

    # 2. Prisma schema (*.prisma)
    if low.endswith(".prisma"):
        for m in _PRISMA_MODEL_RE.finditer(text):
            model_name = m.group(1)
            lineno = _line_number_at(text, m.start())
            _add("schema-model", model_name, lineno, "definition", "prisma")
            # Scan inside model block for @@map("table_name")
            block_end = text.find("}", m.end())
            if block_end > m.end():
                block = text[m.end():block_end]
                mm = _PRISMA_MAP_RE.search(block)
                if mm:
                    _add("schema-table", mm.group(1), lineno, "definition", "prisma")
        return entries

    # 3. Language-specific schema/model definitions and ORM queries
    ddl_source: Optional[str] = None
    if low.endswith(_JS_EXTS):
        js_cleaned = cleaned if cleaned is not None else strip_c_comments_preserve_lines(text)
        ddl_source = js_cleaned
        for m in _TS_ENTITY_DEF_RE.finditer(js_cleaned):
            raw = m.group(1) or m.group(2)
            if raw:
                _add("schema-table", raw, _line_number_at(js_cleaned, m.start()), "definition", "orm-schema")
        for m in _PRISMA_QUERY_RE.finditer(js_cleaned):
            _add("orm-query", m.group(1), _line_number_at(js_cleaned, m.start()), "query", "prisma-query")
        for m in _KNEX_KYSELY_QUERY_RE.finditer(js_cleaned):
            _add("orm-query", m.group(1), _line_number_at(js_cleaned, m.start()), "query", "orm-query")

    elif low.endswith(".py"):
        ddl_source = _PY_COMMENT_LINE_RE.sub("", text)
        for m in _PY_TABLENAME_RE.finditer(text):
            _add("schema-table", m.group(1), _line_number_at(text, m.start()), "definition", "sqlalchemy")
        if re.search(r"\b(?:sqlalchemy|sqlmodel)\b", text):
            for m in _PY_SA_TABLE_RE.finditer(text):
                _add("schema-table", m.group(1), _line_number_at(text, m.start()), "definition", "sqlalchemy")
            for m in _PY_SA_QUERY_RE.finditer(text):
                _add("orm-query", m.group(1), _line_number_at(text, m.start()), "query", "orm-query")

    elif low.endswith(".go"):
        cleaned = strip_c_comments_preserve_lines(text, single_quote_char_literal=True, backtick_escapes=False)
        ddl_source = cleaned
        for m in _GO_GORM_TABLENAME_RE.finditer(cleaned):
            _add("schema-table", m.group(1), _line_number_at(cleaned, m.start()), "definition", "gorm")
        for m in _GO_GORM_STRUCT_RE.finditer(cleaned):
            if "gorm:" in m.group(2):
                _add("schema-model", m.group(1), _line_number_at(cleaned, m.start()), "definition", "gorm")
        if "gorm.io/gorm" in cleaned:
            for m in _GO_GORM_QUERY_RE.finditer(cleaned):
                raw = m.group(1) or m.group(2)
                if raw:
                    _add("orm-query", raw, _line_number_at(cleaned, m.start()), "query", "orm-query")

    elif low.endswith(".rs"):
        cleaned = strip_c_comments_preserve_lines(
            text, single_quote_char_literal=True, backtick_escapes=False, rust_raw_strings=True
        )
        ddl_source = cleaned
        for m in _RS_DIESEL_TABLE_MACRO_RE.finditer(cleaned):
            _add("schema-table", m.group(1), _line_number_at(cleaned, m.start()), "definition", "diesel")
        for m in _RS_DIESEL_ATTR_RE.finditer(cleaned):
            raw = m.group(1) or m.group(2)
            if raw:
                _add("schema-table", raw, _line_number_at(cleaned, m.start()), "definition", "diesel")
        if "diesel" in cleaned:
            for m in _RS_DIESEL_QUERY_RE.finditer(cleaned):
                if m.group(1) not in ("diesel", "schema"):
                    _add("orm-query", m.group(1), _line_number_at(cleaned, m.start()), "query", "orm-query")

    # 3b. Inline SQL DDL (`CREATE TABLE` / `ALTER TABLE`) inside TS/JS/Py/Go/Rs migration & query files
    if ddl_source is not None and "table" in ddl_source.lower():
        has_sql_context = (
            any(f.capability in ("sql", "db-client") for f in cap_findings)
            or any(tok in low for tok in ("migration", "migrate", "schema"))
            or bool(_SQL_DDL_CONTEXT_RE.search(ddl_source))
        )
        if has_sql_context:
            for m in _SQL_CREATE_ALTER_RE.finditer(ddl_source):
                schema, tbl = m.group(1), m.group(2)
                if _is_valid_sql_table_name(schema, tbl):
                    _add("schema-table", tbl, _line_number_at(ddl_source, m.start()), "definition", "sql-migration")

    # 4. Raw SQL query table references on lines where capabilities.detect() found non-suspect SQL
    lines = text.splitlines()
    for finding in cap_findings:
        if finding.suspect:
            continue
        if finding.capability == "sql":
            idx = finding.line - 1
            line_tables = _extract_sql_tables_from_text(lines[idx], file_ctes) if 0 <= idx < len(lines) else []
            if not line_tables:
                # Only look at continuation lines when the query line itself did not name a table (multi-line SQL)
                window = "\n".join(lines[idx:min(len(lines), idx + 4)])
                line_tables = _extract_sql_tables_from_text(window, file_ctes)
            for tbl in line_tables:
                _add("query-table", tbl, finding.line, "query", "sql-query")
        elif finding.capability == "filesystem":
            _add("filesystem", finding.evidence, finding.line, "io", "filesystem", explicit_target="filesystem")

    return entries


# ---------------------------------------------------------------------------
# Pure inventory extraction over an in-memory or disk file set
# ---------------------------------------------------------------------------

def _extract_surfaces_single_file(
    rel: str,
    content: str,
    prefix: str,
    openapi_servers: Sequence[str],
    js_cleaned: Optional[str] = None,
) -> tuple[
    list[list[Any]],  # backend routes (without service)
    list[list[Any]],  # frontend calls (without service)
    list[list[Any]],  # data entries (without service)
    list[list[Any]],  # cap findings
]:
    """Pure single-file Pass-3 surface extraction returning JSON-serializable lists."""
    low = rel.lower()
    cap_findings: tuple[CapabilityFinding, ...] = ()
    if capability_supported(rel):
        cap_findings = scan_capabilities(rel, content)

    if low.endswith(_JS_EXTS) and js_cleaned is None:
        js_cleaned = strip_c_comments_preserve_lines(content)

    file_backend_routes: list[BackendRoute] = []
    if low.endswith(_JS_EXTS):
        file_backend_routes = _extract_js_backend_routes(rel, content, mount_prefix=prefix, cleaned=js_cleaned)
    elif low.endswith(".py"):
        file_backend_routes = _extract_py_backend_routes(rel, content, mount_prefix=prefix)
    elif low.endswith(".go"):
        file_backend_routes = _extract_go_backend_routes(rel, content)
    elif low.endswith(".rs"):
        file_backend_routes = _extract_rust_backend_routes(rel, content)

    be_raw = [
        [r.method, r.path, r.raw_path, r.file, r.line, r.framework]
        for r in file_backend_routes
    ]

    fe_raw: list[list[Any]] = []
    if low.endswith(_FRONTEND_EXTS):
        route_lines = {(r.file, r.line) for r in file_backend_routes}
        raw_calls = _extract_frontend_calls(rel, content, openapi_servers, route_lines, cleaned=js_cleaned)
        fe_raw = [
            [c.method, c.path, c.raw_path, c.file, c.line, c.client]
            for c in raw_calls
        ]

    raw_data = _extract_data_access(rel, content, cap_findings, cleaned=js_cleaned)
    da_raw = [
        [d.kind, d.target, d.raw_target, d.file, d.line, d.role, d.source]
        for d in raw_data
    ]

    cap_raw = [
        [c.capability, c.line, c.evidence, c.suspect]
        for c in cap_findings
    ]
    return be_raw, fe_raw, da_raw, cap_raw


def _extract_surfaces_batch_worker(
    args: tuple[str, list[tuple[str, str]], list[str]],
) -> list[tuple[str, list[list[Any]], list[list[Any]], list[list[Any]], list[list[Any]]]]:
    """Top-level picklable worker for parallel Pass-3 surface extraction."""
    abs_root, items, openapi_servers = args
    results: list[tuple[str, list[list[Any]], list[list[Any]], list[list[Any]], list[list[Any]]]] = []
    for rel, prefix in items:
        full = os.path.join(abs_root, rel)
        try:
            if os.path.getsize(full) > 2 * 1024 * 1024:
                continue
            with open(full, "r", encoding="utf-8", errors="replace") as handle:
                content = handle.read()
        except OSError:
            continue
        be_raw, fe_raw, da_raw, cap_raw = _extract_surfaces_single_file(
            rel, content, prefix, openapi_servers
        )
        results.append((rel, be_raw, fe_raw, da_raw, cap_raw))
    return results


def extract_surfaces(
    files: Sequence[str],
    read_text: ReadText,
    *,
    service_for_file: Optional[ServiceResolver] = None,
    jobs: int = 1,
    gate_cache: Optional[Any] = None,
    abs_root: Optional[str] = None,
) -> tuple[SurfaceInventory, dict[str, tuple[CapabilityFinding, ...]]]:
    """Extract all 3 surfaces deterministically from `files` using `read_text`.

    Returns `(SurfaceInventory, capabilities_by_file)`.
    """
    resolve_service = service_for_file or default_service_for_file
    norm_files = sorted({_norm_rel(f) for f in files if f})
    known_set = set(norm_files)

    relevant_files: list[str] = []
    for rel in norm_files:
        if _is_test_or_support_file(rel):
            continue
        low = rel.lower()
        is_relevant = (
            low.endswith(_FRONTEND_EXTS)
            or low.endswith((".py", ".go", ".rs", ".sql", ".prisma"))
            or capability_supported(rel)
            or _is_openapi_candidate_path(rel)
        )
        if is_relevant:
            relevant_files.append(rel)

    texts: dict[str, str] = {}
    sha_by_rel: dict[str, Optional[str]] = {}
    openapi_routes: list[BackendRoute] = []
    openapi_servers: list[str] = []
    mount_prefixes: dict[str, str] = {}
    cleaned_js_cache: dict[str, str] = {}

    # Pass 1 + 2: OpenAPI specs and cross-file router mount prefixes (with per-file SHA-256 cache)
    # Cache mount targets only when the known file set digest matches, or cache raw mount pairs.
    known_digest = hashlib.sha256("\0".join(norm_files).encode("utf-8")).hexdigest()[:12]
    meta_section = f"surf_meta_{_SURF_CACHE_VERSION}:{known_digest}"

    use_surf_cache = gate_cache is not None and gate_cache.enabled
    meta_by_rel: dict[str, dict[str, Any]] = {}
    uncached_meta: list[str] = []
    for rel in relevant_files:
        sha: Optional[str] = None
        if use_surf_cache:
            sha = gate_cache.file_sha256(rel)
            if sha is None:
                continue
            sha_by_rel[rel] = sha
            cached_meta = gate_cache.get_section(rel, sha, meta_section)
            if isinstance(cached_meta, dict):
                meta_by_rel[rel] = cached_meta
                continue
        uncached_meta.append(rel)

    if uncached_meta:
        for rel in uncached_meta:
            content = read_text(rel)
            if content is None:
                continue
            texts[rel] = content
            low = rel.lower()
            oa_r_raw: list[list[Any]] = []
            oa_s_raw: list[str] = []
            mounts_raw: list[list[str]] = []

            if _is_openapi_candidate_path(rel):
                oa_routes, oa_servers = _extract_openapi(rel, content)
                for r in oa_routes:
                    oa_r_raw.append([r.method, r.path, r.raw_path, r.file, r.line, r.framework])
                for srv in oa_servers:
                    oa_s_raw.append(srv)

            if low.endswith(_JS_EXTS):
                if "use(" in content or "route(" in content or "register(" in content:
                    cleaned = strip_c_comments_preserve_lines(content)
                    cleaned_js_cache[rel] = cleaned
                    for target_file, prefix in _extract_js_mounts(rel, cleaned, known_set).items():
                        mounts_raw.append([target_file, prefix])
            elif low.endswith(".py"):
                for target_file, prefix in _extract_py_mounts(rel, content, known_set).items():
                    mounts_raw.append([target_file, prefix])

            meta_payload: dict[str, Any] = {}
            if oa_r_raw:
                meta_payload["oa_r"] = oa_r_raw
            if oa_s_raw:
                meta_payload["oa_s"] = oa_s_raw
            if mounts_raw:
                meta_payload["m"] = mounts_raw
            meta_by_rel[rel] = meta_payload

            if use_surf_cache:
                sha = sha_by_rel.get(rel)
                gate_cache.put_section(rel, sha, meta_section, meta_payload)

    existing_relevant: list[str] = [rel for rel in relevant_files if rel in meta_by_rel]
    for rel in existing_relevant:
        meta = meta_by_rel[rel]
        oa_r = meta.get("oa_r")
        if oa_r:
            svc = resolve_service(rel)
            for r in oa_r:
                openapi_routes.append(
                    BackendRoute(r[0], r[1], r[2], r[3], int(r[4]), r[5], svc)
                )
        for srv in meta.get("oa_s", ()):
            if srv not in openapi_servers:
                openapi_servers.append(srv)
        for target_file, prefix in meta.get("m", ()):
            mount_prefixes.setdefault(target_file, prefix)

    # Pass 3: Extract backend routes, capabilities, data access, and frontend calls (cached + parallel)
    backend_routes: list[BackendRoute] = list(openapi_routes)
    frontend_calls: list[FrontendCall] = []
    data_entries: list[DataAccessEntry] = []
    capabilities_by_file: dict[str, tuple[CapabilityFinding, ...]] = {}

    oa_sig = hashlib.sha256("\0".join(openapi_servers).encode("utf-8")).hexdigest()[:8] if openapi_servers else "0"
    p3_results: dict[str, tuple[list[list[Any]], list[list[Any]], list[list[Any]], list[list[Any]]]] = {}
    uncached_p3: list[tuple[str, str]] = []  # (rel, prefix)

    for rel in existing_relevant:
        prefix = mount_prefixes.get(rel, "")
        sha = sha_by_rel.get(rel)
        p3_section = f"surf_p3_{_SURF_CACHE_VERSION}:{oa_sig}:{prefix}"
        if use_surf_cache and sha:
            cached_p3 = gate_cache.get_section(rel, sha, p3_section)
            if isinstance(cached_p3, dict) and "b" in cached_p3:
                p3_results[rel] = (
                    cached_p3["b"],
                    cached_p3["f"],
                    cached_p3["d"],
                    cached_p3["c"],
                )
                continue
        uncached_p3.append((rel, prefix))

    if uncached_p3:
        ran_parallel = False
        if jobs > 1 and len(uncached_p3) >= 64 and abs_root is not None:
            chunk_count = min(len(uncached_p3), jobs * 2)
            chunk_size = max(1, (len(uncached_p3) + chunk_count - 1) // chunk_count)
            batches = [
                (abs_root, uncached_p3[i : i + chunk_size], list(openapi_servers))
                for i in range(0, len(uncached_p3), chunk_size)
            ]
            try:
                try:
                    from .. import gate_cache as _gc_p3
                except ImportError:
                    import gate_cache as _gc_p3  # type: ignore[no-redef]
                mapped_p3 = (
                    gate_cache.map_batches(_extract_surfaces_batch_worker, batches, jobs)
                    if gate_cache is not None and hasattr(gate_cache, "map_batches")
                    else None
                )
                if mapped_p3 is None:
                    with _gc_p3.make_process_pool(jobs) as pool:
                        mapped_p3 = list(pool.map(_extract_surfaces_batch_worker, batches))
                for batch_res in mapped_p3:
                    for rel, be_raw, fe_raw, da_raw, cap_raw in batch_res:
                        p3_results[rel] = (be_raw, fe_raw, da_raw, cap_raw)
                        if use_surf_cache:
                            sha = sha_by_rel.get(rel)
                            prefix = mount_prefixes.get(rel, "")
                            gate_cache.put_section(
                                rel,
                                sha,
                                f"surf_p3_{_SURF_CACHE_VERSION}:{oa_sig}:{prefix}",
                                {"b": be_raw, "f": fe_raw, "d": da_raw, "c": cap_raw},
                            )
                ran_parallel = True
            except (OSError, RuntimeError, PermissionError):
                ran_parallel = False

        if not ran_parallel:
            for rel, prefix in uncached_p3:
                content = texts.get(rel)
                if content is None:
                    content = read_text(rel)
                if content is None:
                    continue
                be_raw, fe_raw, da_raw, cap_raw = _extract_surfaces_single_file(
                    rel, content, prefix, openapi_servers, js_cleaned=cleaned_js_cache.get(rel)
                )
                p3_results[rel] = (be_raw, fe_raw, da_raw, cap_raw)
                if use_surf_cache:
                    sha = sha_by_rel.get(rel)
                    gate_cache.put_section(
                        rel,
                        sha,
                        f"surf_p3_{_SURF_CACHE_VERSION}:{oa_sig}:{prefix}",
                        {"b": be_raw, "f": fe_raw, "d": da_raw, "c": cap_raw},
                    )

    for rel in sorted(p3_results.keys()):
        be_raw, fe_raw, da_raw, cap_raw = p3_results[rel]
        svc = resolve_service(rel)
        if cap_raw:
            capabilities_by_file[rel] = tuple(
                CapabilityFinding(c[0], int(c[1]), c[2], bool(c[3])) for c in cap_raw
            )
        for r in be_raw:
            backend_routes.append(
                BackendRoute(r[0], r[1], r[2], r[3], int(r[4]), r[5], svc)
            )
        for c in fe_raw:
            frontend_calls.append(
                FrontendCall(c[0], c[1], c[2], c[3], int(c[4]), c[5], svc)
            )
        for d in da_raw:
            data_entries.append(
                DataAccessEntry(d[0], d[1], d[2], d[3], int(d[4]), d[5], d[6], svc)
            )

    # Deduplicate and sort deterministically
    dedup_backend = sorted(
        set(backend_routes),
        key=lambda r: (r.service, r.path, r.method, r.file, r.line, r.framework),
    )
    dedup_frontend = sorted(
        set(frontend_calls),
        key=lambda c: (c.service, c.file, c.line, c.method, c.path, c.client),
    )
    dedup_data = sorted(
        set(data_entries),
        key=lambda d: (d.service, d.file, d.line, d.kind, d.target, d.role),
    )

    inventory = SurfaceInventory(
        backend_api=tuple(dedup_backend),
        frontend_api=tuple(dedup_frontend),
        data_access=tuple(dedup_data),
        infra=tuple(infra.inventory(norm_files, read_text, resolve_service)),
        openapi_servers=tuple(openapi_servers),
    )
    return inventory, capabilities_by_file


# ---------------------------------------------------------------------------
# Pure cross-surface inspections (SURF001, SURF002, SURF003)
# ---------------------------------------------------------------------------

def _route_matches_call(route: BackendRoute, call: FrontendCall) -> bool:
    if route.path != call.path:
        return False
    return route.method == call.method or route.method in ("ANY", "ALL") or call.method == "ANY"


def _closest_backend_routes(call: FrontendCall, routes: Sequence[BackendRoute], limit: int = 3) -> tuple[str, ...]:
    scored: list[tuple[float, str]] = []
    seen_labels: set[str] = set()
    call_segs = [s for s in call.path.split("/") if s]
    for r in routes:
        label = f"{r.method} {r.path} ({r.file}:{r.line})"
        if label in seen_labels:
            continue
        seen_labels.add(label)
        if r.path == call.path:
            score = 0.95
        else:
            ratio = difflib.SequenceMatcher(None, call.path, r.path).ratio()
            r_segs = [s for s in r.path.split("/") if s]
            shared = len(set(call_segs) & set(r_segs)) / max(1, len(set(call_segs) | set(r_segs)))
            method_bonus = 0.08 if (r.method == call.method or r.method == "ANY") else 0.0
            score = 0.6 * ratio + 0.32 * shared + method_bonus
        scored.append((score, label))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return tuple(label for score, label in scored[:limit] if score >= 0.35)


def inspect_surfaces(
    inventory: SurfaceInventory,
    capabilities_by_file: Mapping[str, Sequence[CapabilityFinding]],
    *,
    target_files: Optional[Sequence[str]] = None,
    layer_by_file: Optional[Mapping[str, tuple[str, str, bool]]] = None,
    capability_rules_by_part: Optional[Mapping[str, Mapping[str, CapabilityRule]]] = None,
) -> tuple[SurfaceFinding, ...]:
    """Run deterministic SURF001, SURF002, and SURF003 checks over extracted surfaces.

    Parameters
    ----------
    inventory:
        Extracted 3-surface inventory.
    capabilities_by_file:
        Mapping `file -> tuple[CapabilityFinding, ...]`.
    target_files:
        Optional edited/scoped file paths (`--files` / `--diff`).
        - `SURF001`: checks all frontend calls if None, else calls in `target_files`.
        - `SURF002`: runs only when `target_files` is provided.
        - `SURF003`: checks all files if None, else files in `target_files`.
    layer_by_file:
        Mapping `file -> (part_path, layer_id, is_composition_root)`.
    capability_rules_by_part:
        Mapping `part_path -> {capability_name: CapabilityRule}`.
    """
    target_set = {_norm_rel(f) for f in target_files if f} if target_files is not None else None
    findings: list[SurfaceFinding] = []

    # ---- SURF001: Orphan Frontend API Call ----
    # Zero false positives guard: stay completely silent if the repo has NO backend API surface.
    if inventory.backend_api:
        routes_by_path: dict[str, list[BackendRoute]] = defaultdict(list)
        for r in inventory.backend_api:
            routes_by_path[r.path].append(r)

        for call in inventory.frontend_api:
            if target_set is not None and call.file not in target_set:
                continue
            candidates = routes_by_path.get(call.path, ())
            if any(_route_matches_call(r, call) for r in candidates):
                continue
            closest = _closest_backend_routes(call, inventory.backend_api, limit=3)
            if closest:
                hint = f"Closest backend routes: {', '.join(closest)}"
            else:
                hint = f"Define a backend route for {call.method} {call.path} or update the client endpoint."
            findings.append(SurfaceFinding(
                code="SURF001",
                inspection="orphan-frontend-call",
                severity="warning",
                surface="frontend-api",
                file=call.file,
                line=call.line,
                method=call.method,
                path=call.path,
                service=call.service,
                message=f"Frontend {call.client} call '{call.method} {call.path}' has no matching backend route or OpenAPI endpoint",
                hint=hint,
                related_routes=closest,
            ))

    # ---- SURF002: Cross-Surface Contract Impact (only when --files / --diff given) ----
    if target_set:
        # 2a. Edited backend route files -> dependent frontend caller files
        routes_by_file: dict[str, list[BackendRoute]] = defaultdict(list)
        for r in inventory.backend_api:
            routes_by_file[r.file].append(r)

        for edited in sorted(target_set):
            edited_routes = routes_by_file.get(edited, ())
            if not edited_routes:
                continue
            seen_route_keys: set[tuple[str, str]] = set()
            for r in edited_routes:
                rk = (r.method, r.path)
                if rk in seen_route_keys:
                    continue
                seen_route_keys.add(rk)
                dep_files = sorted({
                    c.file for c in inventory.frontend_api
                    if c.file != edited and _route_matches_call(r, c)
                })
                if not dep_files:
                    continue
                dep_preview = ", ".join(dep_files[:5])
                if len(dep_files) > 5:
                    dep_preview += f", +{len(dep_files) - 5} more"
                findings.append(SurfaceFinding(
                    code="SURF002",
                    inspection="surface-contract-impact",
                    severity="warning",
                    surface="backend-api",
                    file=edited,
                    line=r.line,
                    method=r.method,
                    path=r.path,
                    service=r.service,
                    dependents=tuple(dep_files),
                    message=(
                        f"Edited backend route '{r.method} {r.path}' in '{edited}' "
                        f"impacts {len(dep_files)} frontend caller file(s): {dep_preview}"
                    ),
                    hint=f"Verify and update dependent frontend caller(s) for {r.method} {r.path}: {dep_preview}",
                ))

        # 2b. Edited data-access schema/model files -> dependent query files
        defs_by_file: dict[str, list[DataAccessEntry]] = defaultdict(list)
        queries_by_target: dict[str, set[str]] = defaultdict(set)
        for d in inventory.data_access:
            if d.role == "definition":
                defs_by_file[d.file].append(d)
            elif d.role == "query":
                queries_by_target[d.target].add(d.file)

        for edited in sorted(target_set):
            edited_defs = defs_by_file.get(edited, ())
            if not edited_defs:
                continue
            seen_targets: set[str] = set()
            for d in edited_defs:
                if d.target in seen_targets:
                    continue
                seen_targets.add(d.target)
                dep_files = sorted(f for f in queries_by_target.get(d.target, ()) if f != edited)
                if not dep_files:
                    continue
                dep_preview = ", ".join(dep_files[:5])
                if len(dep_files) > 5:
                    dep_preview += f", +{len(dep_files) - 5} more"
                findings.append(SurfaceFinding(
                    code="SURF002",
                    inspection="surface-contract-impact",
                    severity="warning",
                    surface="data-access",
                    file=edited,
                    line=d.line,
                    target=d.raw_target,
                    service=d.service,
                    dependents=tuple(dep_files),
                    message=(
                        f"Edited data-access schema/model '{d.raw_target}' in '{edited}' "
                        f"impacts {len(dep_files)} query file(s): {dep_preview}"
                    ),
                    hint=f"Verify and update dependent data-access query file(s) referencing '{d.raw_target}': {dep_preview}",
                ))

    # ---- SURF003: Data Access Capability Leak (layer rule + cross-service shared-DB leak) ----
    service_by_file: dict[str, str] = {}
    for d in inventory.data_access:
        service_by_file.setdefault(d.file, d.service)
    for r in inventory.backend_api:
        service_by_file.setdefault(r.file, r.service)
    for c in inventory.frontend_api:
        service_by_file.setdefault(c.file, c.service)

    if layer_by_file and capability_rules_by_part:
        seen_leaks: set[tuple[str, int, str]] = set()
        for rel_file, caps in sorted(capabilities_by_file.items()):
            if target_set is not None and rel_file not in target_set:
                continue
            if _is_test_or_support_file(rel_file):
                continue
            layer_info = layer_by_file.get(rel_file)
            if layer_info is None:
                continue
            part_path, layer_id, is_comp_root = layer_info
            if is_comp_root or not layer_id or layer_id in (LABEL_TEST, "test", "none", "unplaced", "other"):
                continue
            part_rules = capability_rules_by_part.get(part_path)
            if not part_rules:
                continue
            file_svc = service_by_file.get(rel_file) or (part_path if part_path not in ("", ".") else default_service_for_file(rel_file))
            for cap in caps:
                if cap.suspect or cap.capability not in DATA_ACCESS_CAPABILITIES:
                    continue
                rule = part_rules.get(cap.capability)
                if rule is None or not rule.breaks(layer_id):
                    continue
                key = (rel_file, cap.line, cap.capability)
                if key in seen_leaks:
                    continue
                seen_leaks.add(key)
                if rule.allowed_in:
                    policy_desc = f"allowed only in {', '.join(rule.allowed_in)}"
                else:
                    policy_desc = f"forbidden in {layer_id}"
                hint = rule.fix or f"Move '{cap.capability}' data access out of layer '{layer_id}' ({policy_desc})."
                findings.append(SurfaceFinding(
                    code="SURF003",
                    inspection="data-access-leak",
                    severity="warning",
                    surface="data-access",
                    file=rel_file,
                    line=cap.line,
                    capability=cap.capability,
                    layer=layer_id,
                    service=file_svc,
                    target=cap.evidence,
                    message=(
                        f"Data-access capability '{cap.capability}' leaks into layer '{layer_id}' "
                        f"at {rel_file}:{cap.line} ({policy_desc})"
                    ),
                    hint=hint,
                ))

    # Cross-service shared-database leak: service A queries a table/model exclusively defined by service B
    owners_by_target: dict[str, dict[str, DataAccessEntry]] = defaultdict(dict)
    for d in inventory.data_access:
        if d.role == "definition" and _is_exclusive_schema_owner(d.service):
            owners_by_target[d.target].setdefault(d.service, d)

    seen_cross_svc: set[tuple[str, int, str, str]] = set()
    for q_entry in inventory.data_access:
        if q_entry.role != "query":
            continue
        if target_set is not None and q_entry.file not in target_set:
            continue
        if not _is_exclusive_schema_owner(q_entry.service):
            continue
        target_owners = owners_by_target.get(q_entry.target)
        if not target_owners or q_entry.service in target_owners:
            continue
        # Deterministic primary owner service
        owner_svc = sorted(target_owners)[0]
        owner_def = target_owners[owner_svc]
        ckey = (q_entry.file, q_entry.line, q_entry.target, owner_svc)
        if ckey in seen_cross_svc:
            continue
        seen_cross_svc.add(ckey)
        findings.append(SurfaceFinding(
            code="SURF003",
            inspection="data-access-leak",
            severity="warning",
            surface="data-access",
            file=q_entry.file,
            line=q_entry.line,
            capability="cross-service-data-access",
            service=q_entry.service,
            owner_service=owner_svc,
            target=q_entry.raw_target,
            message=(
                f"Cross-service data-access leak: service '{q_entry.service}' queries table/model "
                f"'{q_entry.raw_target}' owned by service '{owner_svc}' ({owner_def.file}:{owner_def.line})"
            ),
            hint=(
                f"Do not query '{owner_svc}' storage directly from '{q_entry.service}'; "
                f"call an API endpoint exposed by '{owner_svc}' instead."
            ),
        ))

    findings.sort(key=lambda f: (f.code, f.file, f.line, f.method, f.path, f.target, f.capability))
    return tuple(findings)


# ---------------------------------------------------------------------------
# Workspace-backed runner (`wingbox surfaces`)
# ---------------------------------------------------------------------------

def _resolve_layer_and_capability_context(
    abs_root: str,
    file_paths: Sequence[str],
    graph: Any = None,
) -> tuple[dict[str, tuple[str, str, bool]], dict[str, dict[str, CapabilityRule]], ServiceResolver]:
    """Resolve `(layer_by_file, capability_rules_by_part, service_resolver)` from `.wingbox/config.yaml`, style, and optional graph."""
    library = load_library()
    reader = text_reader(abs_root)
    layer_by_file: dict[str, tuple[str, str, bool]] = {}
    rules_by_part: dict[str, dict[str, CapabilityRule]] = {}
    configured_service_roots: list[str] = []

    cfg_path = os.path.join(abs_root, CONFIG_FILE)
    parsed_cfg: Optional[ConfigOk] = None
    if os.path.isfile(cfg_path):
        parsed = parse_config(Path(cfg_path).read_text(encoding="utf-8", errors="replace"), library)
        if isinstance(parsed, ConfigOk):
            parsed_cfg = parsed

    if parsed_cfg is not None and parsed_cfg.parts:
        plan = plan_from_config(parsed_cfg, tuple(file_paths), reader, library)
        for p in parsed_cfg.parts:
            if p.path and p.path not in ("", "."):
                configured_service_roots.append(p.path)
    else:
        plan = detect_plan(tuple(file_paths), reader, library)

    if parsed_cfg is not None and parsed_cfg.arch is not None:
        for mod in parsed_cfg.arch.modules:
            if mod.root and mod.root not in ("", "."):
                configured_service_roots.append(mod.root)

    for part in plan.parts:
        if part.path and part.path not in ("", "."):
            configured_service_roots.append(part.path)
        cap_rules = part_capability_rules(part, library)
        if cap_rules:
            rules_by_part[part.path] = {r.capability: r for r in cap_rules}

    for rel in file_paths:
        part = plan.part_of(rel)
        part_path = part.path if part is not None else "."
        lbl = label_file(rel, plan, library)
        layer_id = lbl.layer if lbl.layer not in ("none", "unplaced", "other") else ""
        layer_by_file[rel] = (part_path, layer_id, bool(lbl.root))

    # Also consult formal `arch.layers` if defined in config.yaml
    if parsed_cfg is not None and parsed_cfg.arch is not None and parsed_cfg.arch.layers:
        node_map = build_node_arch_map(file_paths, parsed_cfg.arch, graph=graph)
        for rel, info in node_map.items():
            if info.layer:
                prev = layer_by_file.get(rel)
                part_path = info.part or (prev[0] if prev else ".")
                layer_by_file[rel] = (part_path, info.layer, info.role == "composition-root")

    # Supplement with graph capability rules and labels when loaded
    if graph is not None and getattr(graph, "arch_capabilities", None):
        for part_path, cap_map in graph.arch_capabilities.items():
            target_map = rules_by_part.setdefault(part_path, {})
            for cap_name, fact in cap_map.items():
                if cap_name not in target_map:
                    target_map[cap_name] = CapabilityRule(
                        capability=cap_name,
                        allowed_in=tuple(x for x in fact.allowed if x),
                        forbidden_in=tuple(x for x in fact.forbidden if x),
                        fix=fact.fix,
                    )
    if graph is not None and getattr(graph, "labels", None):
        import code_graph_search as _cgs  # type: ignore

        for nid, lbl in graph.labels.items():
            fpath = _norm_rel(_cgs.module_file(graph, nid))
            prev = layer_by_file.get(fpath)
            if (prev is None or not prev[1]) and lbl.layer and lbl.layer not in ("none", "unplaced", "other"):
                layer_by_file[fpath] = (lbl.part, lbl.layer, bool(getattr(lbl, "composition_root", getattr(lbl, "root", False))))

    return layer_by_file, rules_by_part, make_service_resolver(configured_service_roots)


def _disk_reader(abs_root: str) -> ReadText:
    def _read(rel_path: str) -> Optional[str]:
        full = os.path.join(abs_root, rel_path)
        if not os.path.isfile(full):
            return None
        try:
            if os.path.getsize(full) > 2 * 1024 * 1024:
                return None
            return Path(full).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None

    return _read


def run_surfaces(
    root: str,
    *,
    files: Optional[Sequence[str]] = None,
    diff_ref: Optional[str] = None,
    strict: bool = False,
    cwd: Optional[str] = None,
    graph: Any = None,
) -> SurfacesResult:
    """Scan workspace `root`, extract all 3 surfaces, and run SURF001/SURF002/SURF003."""
    t0 = time.perf_counter()
    abs_root = os.path.abspath(root)
    if not os.path.isdir(abs_root):
        return SurfacesResult(
            status="error",
            workspace_root=abs_root,
            checked_files=(),
            inventory=SurfaceInventory(),
            findings=(),
            elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            exit_code=2,
            error=f"workspace directory does not exist: {abs_root}",
        )

    all_files = list(list_files(abs_root, _SKIP_DIRS, frozenset()))
    known_set = set(all_files)

    target_files: Optional[list[str]] = None
    if files is not None or diff_ref is not None:
        resolved: set[str] = set()
        if files:
            for raw in files:
                resolved.add(_to_overlay_rel(abs_root, raw, cwd=cwd))
        if diff_ref is not None:
            for diff_f in _git_diff_files(abs_root, diff_ref):
                resolved.add(_norm_rel(diff_f))
        target_files = sorted(resolved)
        for tf in target_files:
            if tf not in known_set and os.path.isfile(os.path.join(abs_root, tf)):
                all_files.append(tf)
                known_set.add(tf)
        all_files.sort()

    # Load graph opportunistically if present (not required for pure surface extraction)
    loaded_graph = graph
    if loaded_graph is None and os.path.isfile(os.path.join(abs_root, ".wingbox", "index.sexp")):
        loaded_graph, _ = _load_code_graph(abs_root)

    layer_by_file, rules_by_part, service_resolver = _resolve_layer_and_capability_context(
        abs_root, all_files, graph=loaded_graph
    )
    inventory, caps_by_file = extract_surfaces(
        all_files, _disk_reader(abs_root), service_for_file=service_resolver
    )

    findings = inspect_surfaces(
        inventory,
        caps_by_file,
        target_files=target_files,
        layer_by_file=layer_by_file,
        capability_rules_by_part=rules_by_part,
    )

    status = "findings" if findings else "clean"
    exit_code = 1 if (strict and findings) else 0
    return SurfacesResult(
        status=status,
        workspace_root=abs_root,
        checked_files=tuple(target_files) if target_files is not None else (),
        inventory=inventory,
        findings=findings,
        elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        exit_code=exit_code,
    )


# ---------------------------------------------------------------------------
# Output formatters (json, sexp, human)
# ---------------------------------------------------------------------------

def format_surfaces_json(result: SurfacesResult) -> str:
    surf001 = sum(1 for f in result.findings if f.code == "SURF001")
    surf002 = sum(1 for f in result.findings if f.code == "SURF002")
    surf003 = sum(1 for f in result.findings if f.code == "SURF003")
    by_svc = result.inventory.by_service()
    payload: dict[str, Any] = {
        "status": result.status,
        "workspaceRoot": result.workspace_root,
        "checkedFiles": list(result.checked_files),
        "counts": {
            "services": len(by_svc),
            "backendApi": len(result.inventory.backend_api),
            "frontendApi": len(result.inventory.frontend_api),
            "dataAccess": len(result.inventory.data_access),
            "infra": len(result.inventory.infra),
            "findings": len(result.findings),
            "orphanFrontendCalls": surf001,
            "contractImpacts": surf002,
            "dataAccessLeaks": surf003,
        },
        "surfaces": result.inventory.to_dict(),
        "byService": {svc: slice_obj.to_dict() for svc, slice_obj in by_svc.items()},
        "findings": [f.to_dict() for f in result.findings],
        "elapsedMs": result.elapsed_ms,
    }
    if result.error:
        payload["error"] = result.error
    return json.dumps(payload, indent=2)


def format_surface_finding_sexp(f: SurfaceFinding, head: str = "surface-finding") -> str:
    parts = [
        f"({head} {f.code} {q(f.file)} :line {f.line} :inspection {f.inspection} "
        f":severity {f.severity} :surface {f.surface}"
    ]
    if f.service:
        parts.append(f":service {q(f.service)}")
    if f.owner_service:
        parts.append(f":owner-service {q(f.owner_service)}")
    if f.method:
        parts.append(f":method {f.method}")
    if f.path:
        parts.append(f":path {q(f.path)}")
    if f.capability:
        parts.append(f":capability {f.capability}")
    if f.layer:
        parts.append(f":layer {f.layer}")
    if f.target:
        parts.append(f":target {q(f.target)}")
    if f.dependents:
        deps = " ".join(q(d) for d in f.dependents)
        parts.append(f":dependents ({deps})")
    parts.append(f":message {q(f.message)} :hint {q(f.hint)})")
    return " ".join(parts)


def format_surfaces_sexp(result: SurfacesResult) -> str:
    if result.error:
        return f"(surfaces :status error :error {q(result.error)})"
    checked = " ".join(q(f) for f in result.checked_files)
    by_svc = result.inventory.by_service()
    lines = [
        f"(surfaces :status {result.status} :checked-files ({checked}) "
        f":services {len(by_svc)} "
        f":backend-api {len(result.inventory.backend_api)} "
        f":frontend-api {len(result.inventory.frontend_api)} "
        f":data-access {len(result.inventory.data_access)} :infra {len(result.inventory.infra)} "
        f":findings {len(result.findings)} :elapsed-ms {result.elapsed_ms})"
    ]
    for svc, s in by_svc.items():
        lines.append(
            f"(surface-service {q(svc)} :backend-api {len(s.backend_api)} "
            f":frontend-api {len(s.frontend_api)} :data-access {len(s.data_access)} :infra {len(s.infra)})"
        )
    for r in result.inventory.backend_api:
        lines.append(
            f"(backend-route {r.method} {q(r.path)} :service {q(r.service)} "
            f":file {q(r.file)} :line {r.line} :framework {r.framework})"
        )
    for c in result.inventory.frontend_api:
        lines.append(
            f"(frontend-call {c.method} {q(c.path)} :service {q(c.service)} "
            f":file {q(c.file)} :line {c.line} :client {c.client})"
        )
    for entry in result.inventory.infra:
        deps = " ".join(q(dep) for dep in entry.depends_on)
        lines.append(f"(infra {q(entry.kind)} {q(entry.name)} :file {q(entry.file)} :line {entry.line} "
                     f":service {q(entry.service)} :depends-on ({deps}))")
    for d in result.inventory.data_access:
        lines.append(
            f"(data-access {d.kind} {q(d.target)} :service {q(d.service)} "
            f":role {d.role} :source {d.source} :file {q(d.file)} :line {d.line})"
        )
    for f in result.findings:
        lines.append(format_surface_finding_sexp(f))
    return "\n".join(lines)


def format_surfaces_human(result: SurfacesResult) -> str:
    if result.error:
        return f"[wingbox surfaces] ERROR: {result.error}"
    by_svc = result.inventory.by_service()
    summary = (
        f"services={len(by_svc)}, "
        f"backend-api={len(result.inventory.backend_api)}, "
        f"frontend-api={len(result.inventory.frontend_api)}, "
        f"data-access={len(result.inventory.data_access)}, infra={len(result.inventory.infra)}"
    )
    service_lines: list[str] = []
    if len(by_svc) > 1 or (len(by_svc) == 1 and "root" not in by_svc):
        service_lines.append("Services:")
        for svc, s in by_svc.items():
            service_lines.append(
                f"  - {svc}: backend-api={len(s.backend_api)}, "
                f"frontend-api={len(s.frontend_api)}, data-access={len(s.data_access)}, infra={len(s.infra)}"
            )
    if not result.findings:
        scope = ", ".join(result.checked_files) if result.checked_files else "workspace"
        lines = [f"[wingbox surfaces] CLEAN ({scope}): {summary}, 0 findings ({result.elapsed_ms}ms)"]
        lines.extend(service_lines)
        return "\n".join(lines)
    noun = "finding" if len(result.findings) == 1 else "findings"
    lines = [
        f"[wingbox surfaces] {len(result.findings)} {noun} ({summary}, {result.elapsed_ms}ms)"
    ]
    lines.extend(service_lines)
    for f in result.findings:
        svc_tag = f" ({f.service})" if f.service and f.service != "root" else ""
        lines.append(f"- {f.code} [{f.inspection}]{svc_tag} {f.file}:{f.line}: {f.message}")
        if f.dependents:
            lines.append(f"  Dependents: {', '.join(f.dependents)}")
        lines.append(f"  Hint: {f.hint}")
    return "\n".join(lines)
