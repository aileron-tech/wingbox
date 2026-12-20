"""Wingbox System Graph (Step 1): unified code + surface + event + env + infra graph.

Builds `.wingbox/system.sexp` offline and deterministically by combining:
  - Code graph (`index.sexp`, loaded via `code_graph_search.CodeGraph`)
  - 3-Surface inventory (`scripts/architecture/surfaces.py`)
  - Infrastructure topology (`scripts/build_infra_topology.py`, including Compose)
  - Event/queue/hook channels (`scripts/system_events.py`)
  - Environment variable references (`scripts/system_env.py`, names only, no secrets)

Exposes two core queries:
  - `trace_system`: bidirectional end-to-end traversal across code and system nodes
  - `slice_system`: minimal runnable subgraph (`inside_files`, `required_infra`,
    `affected_tests`, and `cut_edges` virtualization boundary)
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence
from urllib.parse import urlparse

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from architecture.capabilities import Finding as CapabilityFinding  # noqa: E402
from architecture.repository import list_files, text_reader  # noqa: E402
from architecture.sexp import q as sexp_q  # noqa: E402
from architecture.surfaces import (  # noqa: E402
    DataAccessEntry,
    SurfaceInventory,
    _SKIP_DIRS,
    _is_test_or_support_file,
    extract_surfaces,
)
import build_infra_topology as infra_topo  # noqa: E402
from gate_cache import GateCache  # noqa: E402
import system_env  # noqa: E402
import system_events  # noqa: E402


SCHEMA_VERSION = 1
SYSTEM_SEXP_REL = ".wingbox/system.sexp"
SYSTEM_CACHE_REL = ".wingbox/cache.system.json"
SYSTEM_CACHE_VERSION = "v2"

_URL_RE = re.compile(r"""\b((?:https?|wss?|grpc)://[A-Za-z0-9._:-]{2,120})""")
_LOCAL_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "0.0.0.0", "::1", "example.com", "example.org"})

_WRITE_SQL_RE = re.compile(
    r"""\b(?:INSERT\s+INTO|UPDATE\s+\w|DELETE\s+FROM|UPSERT|MERGE\s+INTO|REPLACE\s+INTO|TRUNCATE\b)""",
    re.IGNORECASE,
)
_WRITE_ORM_RE = re.compile(
    r"""\.(?:create|createMany|update|updateMany|upsert|delete|deleteMany|insert|remove|save|destroy|bulkCreate|bulkWrite)\b""",
    re.IGNORECASE,
)
_READ_SQL_RE = re.compile(r"""\bSELECT\b""", re.IGNORECASE)
_READ_ORM_RE = re.compile(
    r"""\.(?:find|findOne|findMany|findUnique|findFirst|findAll|findByPk|get|count|aggregate|exists|select|filter|all)\b""",
    re.IGNORECASE,
)

_DB_ROLES: frozenset[str] = frozenset({"postgres", "mysql", "mongo"})
_BROKER_ROLE_BY_TRANSPORT: dict[str, str] = {
    "amqp": "rabbitmq",
    "kafka": "kafka",
    "nats": "nats",
    "bull": "redis",
    "mqtt": "mqtt",
    "pg-notify": "postgres",
    "vss": "vss",
}


# ---------------------------------------------------------------------------
# Immutable domain model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SystemNode:
    id: str
    kind: str  # route | table | event | queue | env | external | infra
    attrs: tuple[tuple[str, str], ...] = ()

    def attr_dict(self) -> dict[str, str]:
        return dict(self.attrs)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"id": self.id, "kind": self.kind}
        if self.attrs:
            out["attrs"] = dict(self.attrs)
        return out


@dataclass(frozen=True)
class SystemEdge:
    source: str
    target: str
    kind: str        # exposes | calls-route | defines-table | reads-table | writes-table | publishes | subscribes | reads-env | declares-env | configures | provides | infra-depends | calls-external
    file: str = ""
    line: int = 0
    confidence: str = "static"  # static | inferred | runtime
    attrs: tuple[tuple[str, str], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "source": self.source,
            "target": self.target,
            "kind": self.kind,
            "confidence": self.confidence,
        }
        if self.file:
            out["file"] = self.file
        if self.line:
            out["line"] = self.line
        if self.attrs:
            out["attrs"] = dict(self.attrs)
        return out


@dataclass(frozen=True)
class SystemGraph:
    meta: tuple[tuple[str, str], ...]
    nodes: tuple[SystemNode, ...]
    edges: tuple[SystemEdge, ...]

    def node_map(self) -> dict[str, SystemNode]:
        return {n.id: n for n in self.nodes}

    def meta_dict(self) -> dict[str, str]:
        return dict(self.meta)

    def to_dict(self) -> dict[str, Any]:
        return {
            "meta": self.meta_dict(),
            "nodes": [n.to_dict() for n in self.nodes],
            "edges": [e.to_dict() for e in self.edges],
        }


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def _norm_rel(path: str) -> str:
    return path.replace("\\", "/").lstrip("./")


def _code_id(rel_path: str) -> str:
    return f"code:{_norm_rel(rel_path)}"


def _strip_code_prefix(node_id: str) -> str:
    return node_id[5:] if node_id.startswith("code:") else node_id


def _normalize_infra_id(raw_id: str) -> str:
    """Convert build_infra_topology 'infra/foo' into canonical 'infra:foo'."""
    if raw_id.startswith("infra:"):
        return raw_id
    if raw_id.startswith("infra/"):
        return f"infra:{raw_id[6:]}"
    return f"infra:{raw_id}"


def _extract_external_targets(text: str) -> list[tuple[str, str, str]]:
    """Extract (node_id, proto, host) from literal external URLs in a line."""
    out: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for match in _URL_RE.finditer(text):
        raw = match.group(1).rstrip(".,;'\")}]>")
        try:
            parsed = urlparse(raw)
        except ValueError:
            continue
        host = (parsed.hostname or "").lower()
        proto = (parsed.scheme or "https").lower()
        if not host or host in _LOCAL_HOSTS or host.endswith(".local") or "." not in host:
            continue
        node_id = f"external:{proto}:{host}"
        if node_id not in seen:
            seen.add(node_id)
            out.append((node_id, proto, host))
    return out


def _classify_table_edge_kind(entry: DataAccessEntry, source_line: str) -> str:
    """Classify a DataAccessEntry as defines-table, writes-table, or reads-table."""
    if entry.role == "definition":
        return "defines-table"
    sample = f"{entry.raw_target} {source_line}"
    if _WRITE_SQL_RE.search(sample) or _WRITE_ORM_RE.search(sample):
        return "writes-table"
    if _READ_SQL_RE.search(sample) or _READ_ORM_RE.search(sample):
        return "reads-table"
    return "reads-table"


def _file_sha256(abs_path: Path) -> Optional[str]:
    try:
        data = abs_path.read_bytes()
    except OSError:
        return None
    return hashlib.sha256(data).hexdigest()[:16]


def _load_system_cache(cache_path: Path) -> dict[str, Any]:
    if not cache_path.is_file():
        return {"version": SYSTEM_CACHE_VERSION, "files": {}}
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and raw.get("version") == SYSTEM_CACHE_VERSION and isinstance(raw.get("files"), dict):
            return raw
    except (OSError, json.JSONDecodeError):
        pass
    return {"version": SYSTEM_CACHE_VERSION, "files": {}}


def _save_system_cache(cache_path: Path, payload: dict[str, Any]) -> None:
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, separators=(",", ":"), sort_keys=True), encoding="utf-8")
        os.replace(tmp, cache_path)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Builder
# ---------------------------------------------------------------------------


def build_system_graph(
    root: Path,
    *,
    use_cache: bool = True,
    deterministic: bool = False,
    write_artifact: bool = True,
) -> tuple[SystemGraph, dict[str, Any]]:
    """Build the unified SystemGraph for `root` and optionally write `.wingbox/system.sexp`."""
    t0 = time.perf_counter()
    abs_root = root.resolve()

    all_files = sorted(_norm_rel(f) for f in list_files(str(abs_root), _SKIP_DIRS, frozenset()))
    # Filter out forbidden secret .env files before any reading occurs
    safe_files = [f for f in all_files if not system_env.is_forbidden_secret_env_file(f)]
    raw_reader = text_reader(str(abs_root))
    text_memo: dict[str, Optional[str]] = {}

    def safe_read(rel_path: str) -> Optional[str]:
        norm = _norm_rel(rel_path)
        if system_env.is_forbidden_secret_env_file(norm):
            return None
        if norm not in text_memo:
            text_memo[norm] = raw_reader(norm)
        return text_memo[norm]

    # 1. Surfaces + Capabilities (reuses GateCache for sub-second warm runs)
    gate_cache = GateCache.load(str(abs_root), enabled=use_cache)
    inventory, caps_by_file = extract_surfaces(
        safe_files,
        safe_read,
        gate_cache=gate_cache,
        abs_root=str(abs_root),
    )
    if use_cache:
        gate_cache.save()

    # 2. Events + Env (with dedicated per-file SHA-256 cache)
    cache_path = abs_root / SYSTEM_CACHE_REL
    sys_cache = _load_system_cache(cache_path) if use_cache else {"version": SYSTEM_CACHE_VERSION, "files": {}}
    cached_files: dict[str, Any] = sys_cache.get("files", {})
    next_cached_files: dict[str, Any] = {}

    event_edges: list[system_events.EventEdge] = []
    grpc_entries: list[system_events.GrpcEntry] = []
    env_accesses: list[system_env.EnvAccess] = []
    unresolved_dynamic = 0
    cache_hits = 0

    scan_candidates = [
        f
        for f in safe_files
        if not _is_test_or_support_file(f)
        and (
            os.path.splitext(f)[1].lower() in system_events.SUPPORTED_EXTS
            or os.path.splitext(f)[1].lower() in system_env.CODE_EXTS
            or os.path.splitext(f)[1].lower() == ".proto"
            or system_env.is_env_template_file(f)
        )
    ]

    for rel in scan_candidates:
        sha = _file_sha256(abs_root / rel) if use_cache else None
        hit = cached_files.get(rel) if (use_cache and sha is not None) else None
        if isinstance(hit, dict) and hit.get("sha") == sha:
            cache_hits += 1
            for ev in hit.get("events", ()):
                event_edges.append(
                    system_events.EventEdge(
                        file=rel,
                        line=int(ev[0]),
                        kind=str(ev[1]),
                        transport=str(ev[2]),
                        channel=str(ev[3]),
                        direction=str(ev[4]),
                    )
                )
            for ge in hit.get("grpc", ()):
                grpc_entries.append(
                    system_events.GrpcEntry(
                        file=rel,
                        line=int(ge[0]),
                        service=str(ge[1]),
                        method=str(ge[2]),
                        kind=str(ge[3]),
                        framework=str(ge[4]),
                    )
                )
            for ea in hit.get("envs", ()):
                env_accesses.append(
                    system_env.EnvAccess(
                        file=rel,
                        line=int(ea[0]),
                        var_name=str(ea[1]),
                        kind=str(ea[2]),
                    )
                )
            unresolved_dynamic += int(hit.get("unresolved", 0))
            next_cached_files[rel] = hit
            continue

        text = safe_read(rel)
        if text is None:
            continue
        ev_list, dyn_count = system_events.extract_events_from_text(rel, text)
        ge_list = system_events.extract_grpc_from_text(rel, text)
        env_list = system_env.extract_env_from_text(rel, text)
        event_edges.extend(ev_list)
        grpc_entries.extend(ge_list)
        env_accesses.extend(env_list)
        unresolved_dynamic += dyn_count

        if use_cache and sha is not None:
            next_cached_files[rel] = {
                "sha": sha,
                "events": [[e.line, e.kind, e.transport, e.channel, e.direction] for e in ev_list],
                "grpc": [[g.line, g.service, g.method, g.kind, g.framework] for g in ge_list],
                "envs": [[a.line, a.var_name, a.kind] for a in env_list],
                "unresolved": dyn_count,
            }

    if use_cache:
        _save_system_cache(cache_path, {"version": SYSTEM_CACHE_VERSION, "files": next_cached_files})

    # 3. Infra topology (Compose + Kustomize + Helm + Terraform)
    topo = infra_topo.merge_results([
        infra_topo.parse_compose(abs_root),
        infra_topo.parse_kustomize(abs_root),
        infra_topo.parse_helm(abs_root),
        infra_topo.parse_terraform(abs_root),
    ])

    # 4. Assemble normalized nodes and edges
    nodes_by_id: dict[str, SystemNode] = {}
    edges_set: set[SystemEdge] = set()

    def add_node(node_id: str, kind: str, attrs: Optional[Mapping[str, str]] = None) -> None:
        if node_id in nodes_by_id:
            if attrs:
                merged = dict(nodes_by_id[node_id].attrs)
                for k, v in attrs.items():
                    if v and k not in merged:
                        merged[k] = v
                nodes_by_id[node_id] = SystemNode(id=node_id, kind=kind, attrs=tuple(sorted(merged.items())))
            return
        cleaned = tuple(sorted((k, v) for k, v in (attrs or {}).items() if v))
        nodes_by_id[node_id] = SystemNode(id=node_id, kind=kind, attrs=cleaned)

    def add_edge(
        source: str,
        target: str,
        kind: str,
        *,
        file: str = "",
        line: int = 0,
        confidence: str = "static",
        attrs: Optional[Mapping[str, str]] = None,
    ) -> None:
        cleaned = tuple(sorted((k, v) for k, v in (attrs or {}).items() if v))
        edges_set.add(
            SystemEdge(
                source=source,
                target=target,
                kind=kind,
                file=_norm_rel(file) if file else "",
                line=int(line),
                confidence=confidence,
                attrs=cleaned,
            )
        )

    # Routes (backend exposures + frontend callers)
    for route in inventory.backend_api:
        rid = f"route:{route.method.upper()}:{route.path}"
        add_node(
            rid,
            "route",
            {"method": route.method.upper(), "path": route.path, "framework": route.framework, "service": route.service},
        )
        add_edge(_code_id(route.file), rid, "exposes", file=route.file, line=route.line)

    for call in inventory.frontend_api:
        ext_hits = _extract_external_targets(call.raw_path)
        if ext_hits:
            for ext_id, proto, host in ext_hits:
                add_node(ext_id, "external", {"proto": proto, "host": host})
                add_edge(_code_id(call.file), ext_id, "calls-external", file=call.file, line=call.line)
            continue
        rid = f"route:{call.method.upper()}:{call.path}"
        add_node(rid, "route", {"method": call.method.upper(), "path": call.path, "service": call.service})
        add_edge(_code_id(call.file), rid, "calls-route", file=call.file, line=call.line)

    # Data access (tables/models, classified as defines / reads / writes)
    line_cache: dict[str, list[str]] = {}
    table_ids: set[str] = set()
    for da in inventory.data_access:
        if da.kind == "filesystem" or not da.target:
            continue
        tid = f"table:{da.target}"
        table_ids.add(tid)
        add_node(tid, "table", {"source": da.source, "service": da.service})
        src_line = ""
        if da.role != "definition":
            if da.file not in line_cache:
                txt = safe_read(da.file)
                line_cache[da.file] = txt.splitlines() if txt else []
            lines = line_cache[da.file]
            if 1 <= da.line <= len(lines):
                src_line = lines[da.line - 1]
        edge_kind = _classify_table_edge_kind(da, src_line)
        add_edge(_code_id(da.file), tid, edge_kind, file=da.file, line=da.line)

    # External URLs from http-client capabilities
    for rel, findings in caps_by_file.items():
        for finding in findings:
            if finding.capability != "http-client":
                continue
            for ext_id, proto, host in _extract_external_targets(finding.evidence):
                add_node(ext_id, "external", {"proto": proto, "host": host})
                add_edge(_code_id(rel), ext_id, "calls-external", file=rel, line=finding.line)

    # gRPC services & RPCs (.proto definitions + Rust tonic / Go / Python / C++ server impls)
    proto_services_by_short: dict[str, list[str]] = defaultdict(list)
    for ge in grpc_entries:
        if ge.kind == "defines-rpc" and ge.method == "*":
            short = ge.service.rsplit(".", 1)[-1].lower()
            proto_services_by_short[short].append(ge.service)

    for ge in grpc_entries:
        if ge.kind == "defines-rpc":
            rid = ge.route_id
            add_node(
                rid,
                "route",
                {"method": "GRPC", "service": ge.service, "rpc": ge.method, "framework": ge.framework},
            )
            add_edge(_code_id(ge.file), rid, "defines-rpc", file=ge.file, line=ge.line)
        else:
            # Resolve short tonic/Go/Python service name to full proto package service when unambiguous
            short = ge.service.rsplit(".", 1)[-1].lower()
            matches = sorted(set(proto_services_by_short.get(short, ())))
            canonical_svc = matches[0] if len(matches) == 1 else ge.service
            rid = f"route:GRPC:{canonical_svc}"
            add_node(
                rid,
                "route",
                {"method": "GRPC", "service": canonical_svc, "framework": ge.framework},
            )
            add_edge(_code_id(ge.file), rid, "exposes", file=ge.file, line=ge.line)

    # Events & Queues
    queue_transports: dict[str, str] = {}
    for ev in event_edges:
        nid = ev.node_id
        add_node(nid, ev.kind, {"transport": ev.transport, "channel": ev.channel})
        add_edge(_code_id(ev.file), nid, ev.direction, file=ev.file, line=ev.line, attrs={"transport": ev.transport})
        queue_transports[nid] = ev.transport

    # Env vars
    env_vars_present: set[str] = set()
    for ea in env_accesses:
        nid = ea.node_id
        env_vars_present.add(ea.var_name)
        add_node(nid, "env", {"name": ea.var_name})
        add_edge(_code_id(ea.file), nid, ea.kind, file=ea.file, line=ea.line)

    # Infra nodes & edges
    infra_by_role: dict[str, list[str]] = defaultdict(list)
    for inode in topo.nodes:
        iid = _normalize_infra_id(inode.id)
        attrs = {
            "infra-kind": inode.kind,
            "image": inode.image,
            "port": str(inode.port) if inode.port else "",
            "component": inode.component,
            "source": _norm_rel(inode.source_file),
        }
        add_node(iid, "infra", attrs)
        role = inode.component.lower()
        if not role:
            low_name = iid[6:].lower()
            for candidate in ("postgres", "mysql", "redis", "rabbitmq", "kafka", "nats", "mqtt", "minio", "vault", "mongo", "vss"):
                if candidate in low_name or (candidate == "postgres" and ("pg" in low_name or low_name.endswith("db") or "-db" in low_name)):
                    role = candidate
                    break
        if role:
            infra_by_role[role].append(iid)

    for iedge in topo.edges:
        src = _normalize_infra_id(iedge.source)
        if iedge.edge_type == "infra-env":
            env_id = iedge.target if iedge.target.startswith("env:") else f"env:{iedge.target}"
            var_name = env_id[4:]
            env_vars_present.add(var_name)
            add_node(env_id, "env", {"name": var_name})
            add_edge(src, env_id, "configures", confidence="static", attrs={"via": iedge.via})
        elif iedge.edge_type in ("compose-depends", "k8s-depends", "helm-depends", "tf-depends"):
            tgt = _normalize_infra_id(iedge.target)
            add_node(tgt, "infra", {})
            add_edge(src, tgt, "infra-depends", confidence="static", attrs={"via": iedge.via, "transport": iedge.transport})

    # Link infra services to env vars, tables, and queues via role heuristics
    for var_name in sorted(env_vars_present):
        role_hit = system_env.infer_infra_role_for_env(var_name)
        if role_hit is None:
            continue
        role, transport = role_hit
        for iid in sorted(set(infra_by_role.get(role, ())) ):
            add_edge(iid, f"env:{var_name}", "provides", confidence="inferred", attrs={"role": role, "transport": transport})

    db_infra_ids = sorted({iid for role in _DB_ROLES for iid in infra_by_role.get(role, ())})
    for tid in sorted(table_ids):
        for iid in db_infra_ids:
            add_edge(iid, tid, "provides", confidence="inferred", attrs={"role": "db"})

    for qid, transport in sorted(queue_transports.items()):
        broker_role = _BROKER_ROLE_BY_TRANSPORT.get(transport)
        if not broker_role:
            continue
        for iid in sorted(set(infra_by_role.get(broker_role, ()))):
            add_edge(iid, qid, "provides", confidence="inferred", attrs={"role": broker_role, "transport": transport})

    sorted_nodes = tuple(sorted(nodes_by_id.values(), key=lambda n: n.id))
    sorted_edges = tuple(
        sorted(
            edges_set,
            key=lambda e: (e.source, e.kind, e.target, e.file, e.line, e.confidence),
        )
    )

    code_index_path = abs_root / ".wingbox" / "index.sexp"
    code_hash = _file_sha256(code_index_path) or "missing"
    generated_at = "1970-01-01T00:00:00Z" if deterministic else datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    meta: tuple[tuple[str, str], ...] = (
        ("schema-version", str(SCHEMA_VERSION)),
        ("generated-at", generated_at),
        ("code-index-hash", code_hash),
        ("node-count", str(len(sorted_nodes))),
        ("edge-count", str(len(sorted_edges))),
        ("unresolved-dynamic", str(unresolved_dynamic)),
    )

    graph = SystemGraph(meta=meta, nodes=sorted_nodes, edges=sorted_edges)

    out_path = abs_root / SYSTEM_SEXP_REL
    if write_artifact:
        write_system_graph(graph, out_path)

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    by_kind: dict[str, int] = defaultdict(int)
    for n in sorted_nodes:
        by_kind[n.kind] += 1

    stats = {
        "root": str(abs_root),
        "artifact": str(out_path) if write_artifact else "",
        "elapsedMs": elapsed_ms,
        "nodeCount": len(sorted_nodes),
        "edgeCount": len(sorted_edges),
        "nodesByKind": dict(sorted(by_kind.items())),
        "unresolvedDynamic": unresolved_dynamic,
        "cacheHits": cache_hits,
        "warnings": list(topo.warnings),
    }
    return (graph, stats)


# ---------------------------------------------------------------------------
# S-expression serialization and parsing
# ---------------------------------------------------------------------------


def _fmt_attrs(attrs: Sequence[tuple[str, str]]) -> str:
    parts: list[str] = []
    for k, v in attrs:
        if not v:
            continue
        parts.append(f":{k} {sexp_q(v)}")
    return (" " + " ".join(parts)) if parts else ""


def render_system_sexp(graph: SystemGraph) -> str:
    """Render SystemGraph to deterministic S-expression text."""
    lines: list[str] = ["; Wingbox System Graph (Step 1) — generated offline"]
    meta_parts = " ".join(f":{k} {sexp_q(v)}" for k, v in graph.meta)
    lines.append(f"(system-graph-meta {meta_parts})")
    lines.append("")
    for node in graph.nodes:
        lines.append(f"(sys-node {sexp_q(node.id)} :kind {sexp_q(node.kind)}{_fmt_attrs(node.attrs)})")
    if graph.nodes:
        lines.append("")
    for edge in graph.edges:
        file_part = f" :file {sexp_q(edge.file)}" if edge.file else ""
        line_part = f" :line {edge.line}" if edge.line else ""
        lines.append(
            f"(sys-edge {sexp_q(edge.source)} {sexp_q(edge.target)} :kind {sexp_q(edge.kind)}"
            f"{file_part}{line_part} :confidence {sexp_q(edge.confidence)}{_fmt_attrs(edge.attrs)})"
        )
    return "\n".join(lines) + "\n"


def write_system_graph(graph: SystemGraph, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".sexp.tmp")
    tmp.write_text(render_system_sexp(graph), encoding="utf-8", newline="\n")
    os.replace(tmp, path)


_TOKEN_RE = re.compile(r'"(?:\\.|[^"\\])*"|[^\s()]+')


def _unquote(tok: str) -> str:
    if len(tok) >= 2 and tok[0] == '"' and tok[-1] == '"':
        inner = tok[1:-1]
        return inner.replace('\\"', '"').replace("\\n", "\n").replace("\\r", "\r").replace("\\t", "\t").replace("\\\\", "\\")
    return tok


def parse_system_sexp(text: str) -> SystemGraph:
    """Parse `.wingbox/system.sexp` back into an immutable SystemGraph."""
    meta: list[tuple[str, str]] = []
    nodes: list[SystemNode] = []
    edges: list[SystemEdge] = []

    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(";"):
            continue
        if not (line.startswith("(") and line.endswith(")")):
            continue
        tokens = _TOKEN_RE.findall(line[1:-1])
        if not tokens:
            continue
        head = tokens[0]
        if head == "system-graph-meta":
            i = 1
            while i + 1 < len(tokens):
                if tokens[i].startswith(":"):
                    meta.append((tokens[i][1:], _unquote(tokens[i + 1])))
                    i += 2
                else:
                    i += 1
        elif head == "sys-node" and len(tokens) >= 4:
            nid = _unquote(tokens[1])
            kind = ""
            attrs: list[tuple[str, str]] = []
            i = 2
            while i + 1 < len(tokens):
                if tokens[i].startswith(":"):
                    key = tokens[i][1:]
                    val = _unquote(tokens[i + 1])
                    if key == "kind":
                        kind = val
                    else:
                        attrs.append((key, val))
                    i += 2
                else:
                    i += 1
            nodes.append(SystemNode(id=nid, kind=kind, attrs=tuple(sorted(attrs))))
        elif head == "sys-edge" and len(tokens) >= 5:
            src = _unquote(tokens[1])
            tgt = _unquote(tokens[2])
            kind = ""
            file_path = ""
            line_no = 0
            confidence = "static"
            attrs = []
            i = 3
            while i + 1 < len(tokens):
                if tokens[i].startswith(":"):
                    key = tokens[i][1:]
                    val = _unquote(tokens[i + 1])
                    if key == "kind":
                        kind = val
                    elif key == "file":
                        file_path = val
                    elif key == "line":
                        line_no = int(val) if val.isdigit() else 0
                    elif key == "confidence":
                        confidence = val
                    else:
                        attrs.append((key, val))
                    i += 2
                else:
                    i += 1
            edges.append(
                SystemEdge(
                    source=src,
                    target=tgt,
                    kind=kind,
                    file=file_path,
                    line=line_no,
                    confidence=confidence,
                    attrs=tuple(sorted(attrs)),
                )
            )

    return SystemGraph(meta=tuple(meta), nodes=tuple(nodes), edges=tuple(edges))


def load_or_build_system_graph(
    root: Path,
    *,
    auto_build: bool = True,
    use_cache: bool = True,
) -> SystemGraph:
    abs_root = root.resolve()
    sexp_path = abs_root / SYSTEM_SEXP_REL
    if sexp_path.is_file():
        graph = parse_system_sexp(sexp_path.read_text(encoding="utf-8"))
        # Check freshness against index.sexp hash if auto_build enabled
        if auto_build:
            idx_hash = _file_sha256(abs_root / ".wingbox" / "index.sexp") or "missing"
            if graph.meta_dict().get("code-index-hash") != idx_hash:
                graph, _ = build_system_graph(abs_root, use_cache=use_cache, write_artifact=True)
        return graph
    if not auto_build:
        raise FileNotFoundError(f"System graph not found: {sexp_path}")
    graph, _ = build_system_graph(abs_root, use_cache=use_cache, write_artifact=True)
    return graph


# ---------------------------------------------------------------------------
# CodeGraph bridge helpers
# ---------------------------------------------------------------------------


def _code_graph_file_maps(code_graph: Any) -> tuple[dict[str, set[str]], dict[str, set[str]], set[str]]:
    """Build (forward_file_imports, reverse_file_imports, all_files) from CodeGraph."""
    fwd: dict[str, set[str]] = defaultdict(set)
    rev: dict[str, set[str]] = defaultdict(set)
    all_files: set[str] = set()
    if code_graph is None:
        return (fwd, rev, all_files)

    import code_graph_search as cgs

    nodes = getattr(code_graph, "nodes", None)
    if not isinstance(nodes, dict):
        return (fwd, rev, all_files)

    mod_to_file: dict[str, str] = {}
    for mod in nodes:
        fpath = cgs.module_file(code_graph, mod)
        if not fpath:
            continue
        norm = _norm_rel(str(fpath))
        mod_to_file[str(mod)] = norm
        all_files.add(norm)

    for src_mod, src_file in mod_to_file.items():
        deps = cgs.module_dependencies(code_graph, src_mod)
        for tgt_mod in deps:
            tgt_file = mod_to_file.get(str(tgt_mod))
            if tgt_file and tgt_file != src_file:
                fwd[src_file].add(tgt_file)
                rev[tgt_file].add(src_file)

    return (fwd, rev, all_files)


def _resolve_targets(
    sys_graph: SystemGraph,
    all_code_files: set[str],
    raw_targets: Sequence[str],
) -> list[str]:
    """Resolve user target strings into canonical system or code node IDs."""
    node_ids = {n.id for n in sys_graph.nodes}
    resolved: list[str] = []
    seen: set[str] = set()

    def add(nid: str) -> None:
        if nid not in seen:
            seen.add(nid)
            resolved.append(nid)

    for raw in raw_targets:
        t = raw.strip()
        if not t:
            continue
        if t in node_ids:
            add(t)
            continue
        norm = _norm_rel(t)
        if norm in all_code_files:
            add(_code_id(norm))
            continue
        if t.startswith("code:") and t[5:] in all_code_files:
            add(t)
            continue
        # Substring / suffix match on code files
        suffix_hits = sorted(f for f in all_code_files if f == norm or f.endswith("/" + norm))
        if suffix_hits:
            for f in suffix_hits:
                add(_code_id(f))
            continue
        # Partial match on system node IDs (e.g., table name or route path)
        low = t.lower()
        sys_hits = sorted(nid for nid in node_ids if low in nid.lower())
        for nid in sys_hits:
            add(nid)
    return resolved


# ---------------------------------------------------------------------------
# Query 1: trace_system
# ---------------------------------------------------------------------------


def trace_system(
    sys_graph: SystemGraph,
    code_graph: Any,
    target: str,
    *,
    direction: str = "both",
    depth: int = 4,
    max_paths: int = 40,
) -> dict[str, Any]:
    """Traverse end-to-end chains across code imports and system graph edges."""
    fwd_code, rev_code, all_files = _code_graph_file_maps(code_graph)
    seeds = _resolve_targets(sys_graph, all_files, [target])
    if not seeds:
        return {
            "target": target,
            "resolved": [],
            "direction": direction,
            "depth": depth,
            "chains": [],
            "truncated": False,
        }

    # Build combined directed adjacency: u -> list[(v, kind, file, line, confidence)]
    out_adj: dict[str, list[tuple[str, str, str, int, str]]] = defaultdict(list)
    in_adj: dict[str, list[tuple[str, str, str, int, str]]] = defaultdict(list)

    for e in sys_graph.edges:
        out_adj[e.source].append((e.target, e.kind, e.file, e.line, e.confidence))
        in_adj[e.target].append((e.source, e.kind, e.file, e.line, e.confidence))
        # Causal entrypoints: an exposed route or subscribed event triggers the handler file
        if e.kind in ("exposes", "subscribes") and e.source.startswith("code:"):
            in_adj[e.source].append((e.target, e.kind, e.file, e.line, e.confidence))

    for src_f, tgts in fwd_code.items():
        if _is_test_or_support_file(src_f):
            continue
        u = _code_id(src_f)
        for tgt_f in sorted(tgts):
            if _is_test_or_support_file(tgt_f):
                continue
            v = _code_id(tgt_f)
            out_adj[u].append((v, "imports", src_f, 0, "static"))
            in_adj[v].append((u, "imports", src_f, 0, "static"))

    chains: list[dict[str, Any]] = []
    seen_chains: set[tuple[tuple[str, str, str], ...]] = set()
    truncated = False

    def bfs(seed: str, mode: str) -> None:
        nonlocal truncated
        adj = out_adj if mode == "out" else in_adj
        # Queue elements: (current_node, steps_tuple)
        q: deque[tuple[str, tuple[tuple[str, str, str, str, int, str], ...]]] = deque([(seed, ())])
        visited_depth: dict[str, int] = {seed: 0}

        while q:
            curr, steps = q.popleft()
            if len(steps) >= depth:
                continue
            neighbors = sorted(adj.get(curr, ()), key=lambda item: (item[0].startswith("code:"), item[1], item[0]))
            for nxt, kind, fpath, line_no, conf in neighbors:
                if nxt == seed or any(s[0] == nxt or s[2] == nxt for s in steps):
                    continue
                is_system_node = not nxt.startswith("code:")
                if mode == "out":
                    step = (curr, kind, nxt, fpath, line_no, conf)
                    new_steps = steps + (step,)
                else:
                    # Causal incoming order: prepend so chain reads entrypoint -> ... -> seed
                    step = (nxt, kind, curr, fpath, line_no, conf)
                    new_steps = (step,) + steps
                if is_system_node:
                    sig = tuple((s[0], s[1], s[2]) for s in new_steps)
                    if sig not in seen_chains:
                        if len(chains) >= max_paths:
                            truncated = True
                            return
                        seen_chains.add(sig)
                        chains.append({
                            "direction": mode,
                            "seed": seed,
                            "endpoint": nxt,
                            "hops": len(new_steps),
                            "steps": [
                                {
                                    "source": s[0],
                                    "kind": s[1],
                                    "target": s[2],
                                    "file": s[3],
                                    "line": s[4],
                                    "confidence": s[5],
                                }
                                for s in new_steps
                            ],
                        })
                next_d = len(new_steps)
                prev_d = visited_depth.get(nxt)
                if prev_d is None or next_d < prev_d:
                    visited_depth[nxt] = next_d
                    q.append((nxt, new_steps))

    modes = ("in", "out") if direction == "both" else (direction,)
    for seed in seeds:
        for mode in modes:
            bfs(seed, mode)
            if truncated:
                break
        if truncated:
            break

    chains.sort(key=lambda c: (c["direction"], c["hops"], c["endpoint"], c["seed"]))
    return {
        "target": target,
        "resolved": seeds,
        "direction": direction,
        "depth": depth,
        "chains": chains,
        "truncated": truncated,
    }


# ---------------------------------------------------------------------------
# Query 2: slice_system (minimal runnable subgraph + cut_edges boundary)
# ---------------------------------------------------------------------------


def _git_diff_files(root: Path, diff_ref: str) -> list[str]:
    try:
        proc = subprocess.run(
            ["git", "diff", "--name-only", diff_ref],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        files = [_norm_rel(line.strip()) for line in proc.stdout.splitlines() if line.strip()]
        if files:
            return sorted(set(files))
    except (OSError, subprocess.SubprocessError):
        pass
    return []


def slice_system(
    sys_graph: SystemGraph,
    code_graph: Any,
    *,
    targets: Optional[Sequence[str]] = None,
    diff_ref: Optional[str] = None,
    depth: int = 2,
    root: Optional[Path] = None,
) -> dict[str, Any]:
    """Compute minimal runnable subgraph and virtualization cut_edges boundary."""
    fwd_code, rev_code, all_files = _code_graph_file_maps(code_graph)
    node_map = sys_graph.node_map()

    raw_targets: list[str] = list(targets or ())
    if diff_ref and root is not None:
        raw_targets.extend(_git_diff_files(root, diff_ref))

    resolved = _resolve_targets(sys_graph, all_files, raw_targets)

    # Seed code files from resolved targets (if a system node was passed, collect its attached code files)
    seed_files: set[str] = set()
    for nid in resolved:
        if nid.startswith("code:"):
            seed_files.add(_strip_code_prefix(nid))
        else:
            for e in sys_graph.edges:
                if e.target == nid and e.source.startswith("code:"):
                    seed_files.add(_strip_code_prefix(e.source))
                elif e.source == nid and e.target.startswith("code:"):
                    seed_files.add(_strip_code_prefix(e.target))

    # Routes exposed by any file (for knowing entrypoints)
    files_exposing_routes: set[str] = {
        _strip_code_prefix(e.source)
        for e in sys_graph.edges
        if e.kind == "exposes" and e.source.startswith("code:")
    }

    # Expand inside_files:
    # - Upstream callers up to `depth` (non-test files) to capture route/entrypoint handlers
    # - Downstream local dependencies up to `depth` (non-test files)
    inside_files: set[str] = {f for f in seed_files if not _is_test_or_support_file(f)}

    # Upstream BFS
    q_up: deque[tuple[str, int]] = deque((f, 0) for f in sorted(inside_files))
    seen_up: set[str] = set(inside_files)
    while q_up:
        curr, d = q_up.popleft()
        if d >= depth:
            continue
        for caller in sorted(rev_code.get(curr, ())):
            if _is_test_or_support_file(caller) or caller in seen_up:
                continue
            seen_up.add(caller)
            inside_files.add(caller)
            # Stop expanding past route entrypoints to keep slice minimal
            if caller not in files_exposing_routes:
                q_up.append((caller, d + 1))

    # Downstream BFS
    q_dn: deque[tuple[str, int]] = deque((f, 0) for f in sorted(inside_files))
    seen_dn: set[str] = set(inside_files)
    while q_dn:
        curr, d = q_dn.popleft()
        if d >= depth:
            continue
        for dep in sorted(fwd_code.get(curr, ())):
            if _is_test_or_support_file(dep) or dep in seen_dn:
                continue
            seen_dn.add(dep)
            inside_files.add(dep)
            q_dn.append((dep, d + 1))

    inside_code_ids = {_code_id(f) for f in inside_files}

    # Affected tests: test files directly or transitively importing inside_files (up to depth + 1)
    affected_tests: set[str] = {f for f in seed_files if _is_test_or_support_file(f)}
    q_test: deque[tuple[str, int]] = deque((f, 0) for f in sorted(inside_files))
    seen_test_walk: set[str] = set(inside_files)
    while q_test:
        curr, d = q_test.popleft()
        if d > depth:
            continue
        for caller in sorted(rev_code.get(curr, ())):
            if _is_test_or_support_file(caller):
                affected_tests.add(caller)
            elif caller not in seen_test_walk:
                seen_test_walk.add(caller)
                q_test.append((caller, d + 1))

    # Index system edges globally for boundary analysis
    route_exposers: dict[str, set[str]] = defaultdict(set)
    event_publishers: dict[str, set[str]] = defaultdict(set)
    event_subscribers: dict[str, set[str]] = defaultdict(set)
    infra_provides: dict[str, set[str]] = defaultdict(set)   # target_node -> set[infra_id]
    infra_configures: dict[str, set[str]] = defaultdict(set) # env_node -> set[infra_id]
    infra_deps: dict[str, set[str]] = defaultdict(set)       # infra_id -> set[infra_id]

    for e in sys_graph.edges:
        if e.kind == "exposes" and e.source.startswith("code:"):
            route_exposers[e.target].add(_strip_code_prefix(e.source))
        elif e.kind == "publishes" and e.source.startswith("code:"):
            event_publishers[e.target].add(_strip_code_prefix(e.source))
        elif e.kind == "subscribes" and e.source.startswith("code:"):
            event_subscribers[e.target].add(_strip_code_prefix(e.source))
        elif e.kind == "provides" and e.source.startswith("infra:"):
            infra_provides[e.target].add(e.source)
        elif e.kind == "configures" and e.source.startswith("infra:"):
            infra_configures[e.target].add(e.source)
        elif e.kind == "infra-depends" and e.source.startswith("infra:"):
            infra_deps[e.source].add(e.target)

    exposed_inside: set[str] = set()
    called_inside: set[str] = set()
    called_outside: set[str] = set()
    tables_ops: dict[str, set[str]] = defaultdict(set)
    tables_files: dict[str, set[str]] = defaultdict(set)
    touched_events: set[str] = set()
    required_env: set[str] = set()
    cut_edges: list[dict[str, Any]] = []
    seen_cuts: set[tuple[str, str, str]] = set()

    def add_cut(source: str, target: str, kind: str, boundary_kind: str, file_path: str = "", line_no: int = 0) -> None:
        key = (source, target, boundary_kind)
        if key in seen_cuts:
            return
        seen_cuts.add(key)
        cut_edges.append({
            "source": source,
            "target": target,
            "kind": kind,
            "boundaryKind": boundary_kind,
            "file": file_path,
            "line": line_no,
        })

    for e in sys_graph.edges:
        if e.source not in inside_code_ids:
            continue
        if e.kind == "exposes":
            exposed_inside.add(e.target)
        elif e.kind == "calls-route":
            exposers = route_exposers.get(e.target, set())
            if exposers & inside_files:
                called_inside.add(e.target)
            else:
                called_outside.add(e.target)
                add_cut(e.source, e.target, e.kind, "cross-service-route", e.file, e.line)
        elif e.kind in ("reads-table", "writes-table", "defines-table"):
            op = {"reads-table": "read", "writes-table": "write", "defines-table": "define"}[e.kind]
            tables_ops[e.target].add(op)
            tables_files[e.target].add(_strip_code_prefix(e.source))
        elif e.kind in ("publishes", "subscribes"):
            touched_events.add(e.target)
            if e.kind == "publishes":
                outside_subs = event_subscribers.get(e.target, set()) - inside_files
                if outside_subs or not (event_subscribers.get(e.target, set()) & inside_files):
                    add_cut(e.source, e.target, e.kind, "async-boundary", e.file, e.line)
            else:
                outside_pubs = event_publishers.get(e.target, set()) - inside_files
                if outside_pubs or not (event_publishers.get(e.target, set()) & inside_files):
                    add_cut(e.source, e.target, e.kind, "async-boundary", e.file, e.line)
        elif e.kind == "reads-env":
            required_env.add(e.target)
        elif e.kind == "calls-external":
            add_cut(e.source, e.target, e.kind, "external-service", e.file, e.line)

    # Minimal required_infra: ONLY infra nodes providing touched env, tables, or queues/events
    required_infra: set[str] = set()
    for env_id in required_env:
        required_infra.update(infra_provides.get(env_id, set()))
        # Only pull infra_configures when that infra node is a datastore/broker or explicitly provides the env
    for tid in tables_ops:
        required_infra.update(infra_provides.get(tid, set()))
    for eid in touched_events:
        required_infra.update(infra_provides.get(eid, set()))

    # Expand transitive infra-depends for required_infra
    q_infra: deque[str] = deque(sorted(required_infra))
    while q_infra:
        curr_infra = q_infra.popleft()
        for dep_infra in sorted(infra_deps.get(curr_infra, ())):
            if dep_infra not in required_infra:
                required_infra.add(dep_infra)
                q_infra.append(dep_infra)

    all_infra_ids = {n.id for n in sys_graph.nodes if n.kind == "infra"}
    excluded_infra = sorted(all_infra_ids - required_infra)

    # Code boundary edges (imports crossing out of inside_files into non-test files beyond depth)
    for src_f in sorted(inside_files):
        for dep_f in sorted(fwd_code.get(src_f, ())):
            if dep_f not in inside_files and not _is_test_or_support_file(dep_f):
                add_cut(_code_id(src_f), _code_id(dep_f), "imports", "code-boundary", src_f, 0)

    _boundary_rank = {
        "external-service": 0,
        "cross-service-route": 1,
        "async-boundary": 2,
        "code-boundary": 3,
    }
    cut_edges.sort(key=lambda c: (_boundary_rank.get(c["boundaryKind"], 9), c["target"], c["source"]))

    tables_summary = [
        {
            "id": tid,
            "ops": sorted(tables_ops[tid]),
            "files": sorted(tables_files[tid]),
        }
        for tid in sorted(tables_ops)
    ]

    events_summary = [
        {
            "id": eid,
            "kind": node_map[eid].kind if eid in node_map else eid.split(":", 1)[0],
            "transport": node_map[eid].attr_dict().get("transport", "") if eid in node_map else "",
            "publishedBy": sorted(event_publishers.get(eid, set()) & inside_files),
            "subscribedBy": sorted(event_subscribers.get(eid, set()) & inside_files),
        }
        for eid in sorted(touched_events)
    ]

    required_infra_details = [
        {
            "id": iid,
            "attrs": node_map[iid].attr_dict() if iid in node_map else {},
        }
        for iid in sorted(required_infra)
    ]

    return {
        "targets": raw_targets,
        "resolved": resolved,
        "depth": depth,
        "insideFiles": sorted(inside_files),
        "affectedTests": sorted(affected_tests),
        "routes": {
            "exposedInside": sorted(exposed_inside),
            "calledInside": sorted(called_inside),
            "calledOutside": sorted(called_outside),
        },
        "tables": tables_summary,
        "events": events_summary,
        "requiredEnv": sorted(required_env),
        "requiredInfra": required_infra_details,
        "excludedInfra": excluded_infra,
        "cutEdges": cut_edges,
    }


# ---------------------------------------------------------------------------
# Human & S-expression formatters
# ---------------------------------------------------------------------------


def format_build_human(stats: Mapping[str, Any]) -> str:
    kinds = ", ".join(f"{k}={v}" for k, v in stats.get("nodesByKind", {}).items()) or "none"
    lines = [
        f"System graph built in {stats['elapsedMs']} ms",
        f"  Nodes: {stats['nodeCount']} ({kinds})",
        f"  Edges: {stats['edgeCount']} (unresolved dynamic: {stats['unresolvedDynamic']})",
        f"  Cache hits: {stats['cacheHits']}",
    ]
    if stats.get("artifact"):
        lines.append(f"  Artifact: {stats['artifact']}")
    return "\n".join(lines)


def format_trace_human(result: Mapping[str, Any]) -> str:
    resolved = result.get("resolved", [])
    if not resolved:
        return f"No system or code node matched: {result.get('target', '')}"
    lines = [f"System trace for {result['target']} (resolved: {', '.join(resolved)})"]
    chains = result.get("chains", [])
    if not chains:
        lines.append("  No connected system chains within depth.")
        return "\n".join(lines)
    for ch in chains:
        arrow = " -> ".join(
            [ch["steps"][0]["source"]]
            + [f"-[{s['kind']}]-> {s['target']}" for s in ch["steps"]]
        )
        lines.append(f"  [{ch['direction']}] {arrow}")
    if result.get("truncated"):
        lines.append("  (truncated; raise --max-paths or narrow --direction)")
    return "\n".join(lines)


def format_slice_human(result: Mapping[str, Any]) -> str:
    lines = [
        f"System slice (depth={result['depth']}, inside={len(result['insideFiles'])} files, tests={len(result['affectedTests'])})",
        f"  Routes exposed: {len(result['routes']['exposedInside'])}, called outside: {len(result['routes']['calledOutside'])}",
        f"  Tables: {', '.join(t['id'] + '(' + '/'.join(t['ops']) + ')' for t in result['tables']) or 'none'}",
        f"  Events/Queues: {', '.join(e['id'] for e in result['events']) or 'none'}",
        f"  Required env: {', '.join(result['requiredEnv']) or 'none'}",
        f"  Required infra: {', '.join(i['id'] for i in result['requiredInfra']) or 'none'}",
    ]
    if result.get("excludedInfra"):
        lines.append(f"  Excluded infra: {', '.join(result['excludedInfra'])}")
    lines.append(f"  Cut edges ({len(result['cutEdges'])}):")
    for c in result["cutEdges"][:25]:
        loc = f" ({c['file']}:{c['line']})" if c.get("file") else ""
        lines.append(f"    [{c['boundaryKind']}] {c['source']} -[{c['kind']}]-> {c['target']}{loc}")
    if len(result["cutEdges"]) > 25:
        lines.append(f"    ... +{len(result['cutEdges']) - 25} more")
    return "\n".join(lines)
