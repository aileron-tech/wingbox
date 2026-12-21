"""Deterministic offline Infrastructure Security Gates (`INFRA001`-`INFRA004`).

Evaluates 4 offline, read-only infrastructure security checks on Kubernetes,
Kustomize, RBAC, and Caddyfile configurations:

1. `INFRA001` (`error`): NetworkPolicy overlay parity across Kustomize
   environments (e.g., present in `overlays/dev` but missing from
   `overlays/stage` or `overlays/prod*`).
2. `INFRA002` (`error` / `warning`): Pod and container `securityContext`
   hardening (`runAsNonRoot: true`, `allowPrivilegeEscalation: false`,
   `capabilities.drop: [ALL]`, `automountServiceAccountToken: false`),
   respecting Kustomize strategic-merge patch overlays.
3. `INFRA003` (`error`): Dangerous RBAC `ClusterRole` / `Role` permissions
   (`secrets` mutation/wildcard or cluster-wide read, `pods/exec`, `pods/attach`).
4. `INFRA004` (`error` / `warning`): Caddyfile baseline security headers on
   public site/reverse-proxy blocks and insecure `http://` CORS origin rules
   combined with `Access-Control-Allow-Credentials: true`.

Zero network imports, 100% read-only, deterministic output, ASCII only.
"""
from __future__ import annotations

import hashlib
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

try:
    import yaml  # type: ignore[import-untyped]

    _HAS_YAML = True
except ImportError:
    yaml = None  # type: ignore[assignment]
    _HAS_YAML = False

_infra_topo: Any = None
if _HAS_YAML:
    try:
        if __package__:
            from . import build_infra_topology as _infra_topo  # type: ignore[no-redef]
        else:
            import build_infra_topology as _infra_topo  # type: ignore[no-redef]
    except (ImportError, SystemExit):
        _infra_topo = None


# ---------------------------------------------------------------------------
# Public constants & data structures (matching scripts/quality_gates.py)
# ---------------------------------------------------------------------------

if __package__:
    from .lang.operations import dockerfile
    from .lang.operations.docker import floating_images
else:
    from lang.operations import dockerfile
    from lang.operations.docker import floating_images

INFRA_FAMILY = "infra"

INFRA_RULE_CATALOG: dict[str, dict[str, str]] = {
    "INFRA005": {
        "family": INFRA_FAMILY, "severity": "warning", "title": "Floating Docker base image",
        "description": "A Dockerfile stage uses latest or omits both tag and digest.",
    },
    "INFRA001": {
        "family": INFRA_FAMILY,
        "severity": "error",
        "title": "NetworkPolicy overlay parity drift",
        "description": (
            "NetworkPolicy present in a lower-environment Kustomize overlay (such as dev) "
            "is missing from a higher-environment overlay (stage or prod)."
        ),
    },
    "INFRA002": {
        "family": INFRA_FAMILY,
        "severity": "warning",
        "title": "Insecure or missing Kubernetes securityContext",
        "description": (
            "Kubernetes workload omits or weakens pod/container hardening controls "
            "(runAsNonRoot, allowPrivilegeEscalation, capabilities.drop ALL, "
            "automountServiceAccountToken)."
        ),
    },
    "INFRA003": {
        "family": INFRA_FAMILY,
        "severity": "error",
        "title": "Overly permissive Kubernetes RBAC role",
        "description": (
            "RBAC Role or ClusterRole grants dangerous secrets mutation/cluster-wide read "
            "or pods/exec or pods/attach permissions."
        ),
    },
    "INFRA004": {
        "family": INFRA_FAMILY,
        "severity": "warning",
        "title": "Caddyfile security header or CORS misconfiguration",
        "description": (
            "Public Caddyfile site block omits baseline security headers or allows insecure "
            "http:// CORS origins with Access-Control-Allow-Credentials enabled."
        ),
    },
}

DEFAULT_CADDY_REQUIRED_HEADERS: tuple[str, ...] = (
    "Strict-Transport-Security",
    "X-Frame-Options",
    "X-Content-Type-Options",
    "Referrer-Policy",
)

_BASE_SKIP_DIRS: frozenset[str] = frozenset(
    getattr(
        _infra_topo,
        "SKIP_DIRS",
        frozenset({"node_modules", ".git", ".venv", "dist", "build", "coverage", "target", "__pycache__"}),
    )
) | frozenset(
    {
        ".wingbox",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".next",
        ".nuxt",
        "vendor",
        ".terraform",
    }
)

KUSTOMIZE_FILENAMES: tuple[str, ...] = tuple(
    getattr(_infra_topo, "KUSTOMIZE_FILENAMES", ("kustomization.yaml", "kustomization.yml"))
)

_YAML_EXTS: frozenset[str] = frozenset({".yaml", ".yml"})
_MAX_FILE_BYTES: int = 2 * 1024 * 1024

_WORKLOAD_KINDS: frozenset[str] = frozenset(
    {"Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob", "Pod"}
)
_RBAC_KINDS: frozenset[str] = frozenset({"ClusterRole", "Role"})

_SECRETS_MUTATION_VERBS: frozenset[str] = frozenset(
    {"create", "update", "patch", "delete", "deletecollection", "*"}
)
_SECRETS_READ_VERBS: frozenset[str] = frozenset({"get", "list", "watch"})
_DANGEROUS_CAPABILITIES: frozenset[str] = frozenset(
    {"ALL", "SYS_ADMIN", "NET_ADMIN", "SYS_PTRACE", "SYS_MODULE", "DAC_OVERRIDE"}
)

_NETPOL_FILENAME_RE = re.compile(r"(?:network[-_]?policy|netpol)", re.IGNORECASE)
_PATCH_STEM_RE = re.compile(r"(?:^patch[-_.]|[-_.]patch$)", re.IGNORECASE)
_ENV_AFFIX_RE = re.compile(
    r"(?:^(?:dev|development|stage|staging|prod|production|prd|qa|uat|preprod)(?:[-_][a-z0-9]{2,4})?[-_]"
    r"|[-_](?:dev|development|stage|staging|prod|production|prd|qa|uat|preprod)(?:[-_][a-z0-9]{2,4})?$)",
    re.IGNORECASE,
)

# Matches plain http://, https?://, http(s)?://, http(?:s)?://, (http|https)://, (?:http|https)://
_INSECURE_HTTP_ORIGIN_RE = re.compile(
    r"(?:https\?://"
    r"|http(?:\(\?:s\)|\(s\))\?://"
    r"|\((?:\?:)?(?:http\|https|https\|http)\)://"
    r"|(?<![A-Za-z0-9])http://)",
    re.IGNORECASE,
)


def make_fingerprint(rule_id: str, family: str, file: str, symbol: str, key: str = "") -> str:
    """Compute a deterministic 32-char lowercase hex SHA-256 fingerprint."""
    raw = f"{rule_id}|{family}|{file}|{symbol}|{key}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


@dataclass(frozen=True)
class GateFinding:
    """One deterministic Quality Gate diagnostic (contract-identical to QualityGateFinding)."""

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


InfraGateFinding = GateFinding


# ---------------------------------------------------------------------------
# Internal configuration & parsed models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _InfraGateConfig:
    network_policy_exempt_overlays: frozenset[str] = frozenset()
    network_policy_exempt_names: frozenset[str] = frozenset()
    security_context_exempt_workloads: frozenset[str] = frozenset()
    automount_exempt_service_accounts: frozenset[str] = frozenset()
    rbac_exempt_roles: frozenset[str] = frozenset()
    caddy_required_headers: tuple[str, ...] = DEFAULT_CADDY_REQUIRED_HEADERS
    caddy_exempt_sites: frozenset[str] = frozenset()


@dataclass(frozen=True)
class _YamlDoc:
    data: dict[str, Any]
    start_line: int
    end_line: int
    lines: tuple[str, ...]


@dataclass(frozen=True)
class _NetworkPolicyEntry:
    name: str
    filename_stem: str
    source_file: str
    pod_selector: tuple[tuple[str, str], ...]
    env_name: str
    via_kustomization: bool
    line: int


@dataclass(frozen=True)
class _CaddyBlock:
    header: str
    addresses: tuple[str, ...]
    is_global: bool
    is_snippet: bool
    snippet_name: str
    start_line: int
    end_line: int
    body_lines: tuple[tuple[int, str], ...]


# ---------------------------------------------------------------------------
# Pure utility helpers
# ---------------------------------------------------------------------------


def _norm_rel(path: str) -> str:
    cleaned = path.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.rstrip("/") if cleaned != "/" else cleaned


def _to_rel_posix(root: Path, path: Path) -> str:
    try:
        return _norm_rel(path.resolve().relative_to(root.resolve()).as_posix())
    except ValueError:
        return _norm_rel(path.as_posix())


def _string_set(value: Any, *, lower: bool = True) -> frozenset[str]:
    if not isinstance(value, (list, tuple, set, frozenset)):
        return frozenset()
    items: list[str] = []
    for elem in value:
        if isinstance(elem, str) and elem.strip():
            items.append(elem.strip().lower() if lower else elem.strip())
    return frozenset(items)


def _parse_config(config: Optional[Mapping[str, Any]]) -> _InfraGateConfig:
    if not isinstance(config, Mapping):
        return _InfraGateConfig()
    section: Mapping[str, Any] = config.get("infra") if isinstance(config.get("infra"), Mapping) else config

    req_headers_raw = section.get("caddy_required_headers")
    req_headers: tuple[str, ...]
    if isinstance(req_headers_raw, (list, tuple)):
        cleaned = tuple(str(h).strip() for h in req_headers_raw if isinstance(h, str) and h.strip())
        req_headers = cleaned if cleaned else DEFAULT_CADDY_REQUIRED_HEADERS
    else:
        req_headers = DEFAULT_CADDY_REQUIRED_HEADERS

    return _InfraGateConfig(
        network_policy_exempt_overlays=_string_set(section.get("network_policy_exempt_overlays")),
        network_policy_exempt_names=_string_set(section.get("network_policy_exempt_names")),
        security_context_exempt_workloads=_string_set(section.get("security_context_exempt_workloads")),
        automount_exempt_service_accounts=_string_set(section.get("automount_exempt_service_accounts")),
        rbac_exempt_roles=_string_set(section.get("rbac_exempt_roles")),
        caddy_required_headers=req_headers,
        caddy_exempt_sites=_string_set(section.get("caddy_exempt_sites")),
    )


def _walk_dirs(root: Path) -> list[Path]:
    """Walk directories under root, skipping build/vendor dirs (never skipping .k8s)."""
    if _infra_topo is not None and hasattr(_infra_topo, "_walk_dirs"):
        raw_dirs: list[Path] = _infra_topo._walk_dirs(root)
        filtered: list[Path] = []
        for d in raw_dirs:
            try:
                rel_parts = d.relative_to(root).parts
            except ValueError:
                rel_parts = d.parts
            if any(part in _BASE_SKIP_DIRS for part in rel_parts):
                continue
            filtered.append(d)
        return filtered

    results: list[Path] = []
    for dirpath, dirnames, _ in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _BASE_SKIP_DIRS)
        results.append(Path(dirpath))
    return results


def _read_text_safe(path: Path) -> Optional[str]:
    try:
        if not path.is_file():
            return None
        if path.stat().st_size > _MAX_FILE_BYTES:
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _is_caddyfile_path(path: Path) -> bool:
    name = path.name
    low = name.lower()
    if low == "caddyfile" or low.startswith(("caddyfile.", "caddyfile-", "caddyfile_")):
        return True
    if low.endswith(".caddy"):
        return True
    return False


def _is_yaml_path(path: Path) -> bool:
    return path.suffix.lower() in _YAML_EXTS


def _is_helm_template(path: Path, text: str) -> bool:
    if "{{" not in text:
        return False
    parent = path.parent
    if parent.name == "templates" and (parent.parent / "Chart.yaml").is_file():
        return True
    for anc in path.parents:
        if anc.name == "templates" and (anc.parent / "Chart.yaml").is_file():
            return True
    return False


# ---------------------------------------------------------------------------
# Offline YAML loading (PyYAML + pure-Python graceful fallback)
# ---------------------------------------------------------------------------


def _split_yaml_doc_slices(text: str) -> list[tuple[int, int, tuple[str, ...]]]:
    """Split raw YAML text on top-level `---` document markers with 1-based line ranges."""
    all_lines = text.splitlines()
    if not all_lines:
        return []
    slices: list[tuple[int, int, tuple[str, ...]]] = []
    cur_start = 1
    cur_lines: list[str] = []

    for idx, line in enumerate(all_lines, start=1):
        stripped = line.strip()
        if stripped == "---" or stripped.startswith("--- "):
            if any(ln.strip() and not ln.strip().startswith("#") for ln in cur_lines):
                slices.append((cur_start, idx - 1, tuple(cur_lines)))
            cur_start = idx + 1
            cur_lines = []
        elif stripped == "...":
            if any(ln.strip() and not ln.strip().startswith("#") for ln in cur_lines):
                slices.append((cur_start, idx - 1, tuple(cur_lines)))
            cur_start = idx + 1
            cur_lines = []
        else:
            cur_lines.append(line)

    if any(ln.strip() and not ln.strip().startswith("#") for ln in cur_lines):
        slices.append((cur_start, len(all_lines), tuple(cur_lines)))

    return slices


def _parse_scalar(raw: str) -> Any:
    val = raw.strip()
    if not val or val in ("~", "null", "Null", "NULL"):
        return None
    if len(val) >= 2 and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
        return val[1:-1]
    low = val.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(part) for part in inner.split(",")]
    if val.startswith("{") and val.endswith("}"):
        inner = val[1:-1].strip()
        if not inner:
            return {}
        out: dict[str, Any] = {}
        for part in inner.split(","):
            if ":" in part:
                k, v = part.split(":", 1)
                out[str(_parse_scalar(k))] = _parse_scalar(v)
        return out
    try:
        return int(val)
    except ValueError:
        return val


def _strip_yaml_comment(line: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx]
    return line


def _fallback_parse_yaml_lines(lines: Sequence[str]) -> Optional[dict[str, Any]]:
    """Minimal indentation-based YAML subset parser used only when PyYAML is unavailable."""
    entries: list[tuple[int, str]] = []
    for raw in lines:
        cleaned = _strip_yaml_comment(raw).rstrip()
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        entries.append((indent, cleaned.strip()))

    if not entries:
        return None

    def parse_block(idx: int, min_indent: int) -> tuple[Any, int]:
        if idx >= len(entries):
            return None, idx
        base_indent, first_txt = entries[idx]
        if base_indent < min_indent:
            return None, idx
        if first_txt.startswith("- ") or first_txt == "-":
            items: list[Any] = []
            while idx < len(entries):
                ind, txt = entries[idx]
                if ind != base_indent or not (txt.startswith("- ") or txt == "-"):
                    break
                rest = txt[1:].strip()
                idx += 1
                if not rest:
                    child, idx = parse_block(idx, base_indent + 1)
                    items.append(child)
                elif ":" in rest and not rest.startswith(("'", '"', "[", "{")):
                    k, v = rest.split(":", 1)
                    item_dict: dict[str, Any] = {}
                    v_clean = v.strip()
                    if v_clean:
                        item_dict[str(_parse_scalar(k))] = _parse_scalar(v_clean)
                    else:
                        child, idx = parse_block(idx, base_indent + 2)
                        item_dict[str(_parse_scalar(k))] = child
                    while idx < len(entries) and entries[idx][0] > base_indent:
                        sub_ind, sub_txt = entries[idx]
                        if sub_txt.startswith("- ") or ":" not in sub_txt:
                            break
                        sk, sv = sub_txt.split(":", 1)
                        idx += 1
                        sv_clean = sv.strip()
                        if sv_clean:
                            item_dict[str(_parse_scalar(sk))] = _parse_scalar(sv_clean)
                        else:
                            sub_child, idx = parse_block(idx, sub_ind + 1)
                            item_dict[str(_parse_scalar(sk))] = sub_child
                    items.append(item_dict)
                else:
                    items.append(_parse_scalar(rest))
            return items, idx

        mapping: dict[str, Any] = {}
        while idx < len(entries):
            ind, txt = entries[idx]
            if ind < base_indent:
                break
            if ind > base_indent or txt.startswith("- ") or ":" not in txt:
                idx += 1
                continue
            k, v = txt.split(":", 1)
            key = str(_parse_scalar(k))
            v_clean = v.strip()
            idx += 1
            if v_clean:
                mapping[key] = _parse_scalar(v_clean)
            else:
                child, idx = parse_block(idx, base_indent + 1)
                mapping[key] = child
        return mapping, idx

    parsed, _ = parse_block(0, 0)
    return parsed if isinstance(parsed, dict) else None


def _load_yaml_documents(path: Path) -> list[_YamlDoc]:
    """Load one or more YAML mapping documents from `path`, never raising."""
    text = _read_text_safe(path)
    if text is None or not text.strip():
        return []
    if _is_helm_template(path, text):
        return []

    slices = _split_yaml_doc_slices(text)
    if not slices:
        return []

    docs: list[_YamlDoc] = []
    for start_line, end_line, doc_lines in slices:
        doc_text = "\n".join(doc_lines)
        parsed: Any = None
        if _HAS_YAML and yaml is not None:
            try:
                parsed = yaml.safe_load(doc_text)
            except (yaml.YAMLError, ValueError, RecursionError):
                parsed = None
        else:
            parsed = _fallback_parse_yaml_lines(doc_lines)

        if isinstance(parsed, dict):
            docs.append(_YamlDoc(data=parsed, start_line=start_line, end_line=end_line, lines=doc_lines))
    return docs


def _load_kustomization_dict(path: Path) -> Optional[dict[str, Any]]:
    """Load a single kustomization.yaml dict reusing build_infra_topology when available."""
    if _infra_topo is not None and hasattr(_infra_topo, "_safe_load_yaml"):
        warnings: list[str] = []
        data = _infra_topo._safe_load_yaml(path, warnings)
        if isinstance(data, dict):
            return data
        return None
    docs = _load_yaml_documents(path)
    return docs[0].data if docs else None


def _load_kustomization_resources(path: Path) -> list[str]:
    """Extract resources and components from a kustomization.yaml."""
    out: list[str] = []
    if _infra_topo is not None and hasattr(_infra_topo, "_parse_kustomization_resources"):
        warnings: list[str] = []
        out.extend(_infra_topo._parse_kustomization_resources(path, warnings))
        data = _load_kustomization_dict(path)
    else:
        data = _load_kustomization_dict(path)
        if isinstance(data, dict):
            res = data.get("resources")
            if isinstance(res, list):
                out.extend(str(r) for r in res if isinstance(r, str) and r.strip())

    if isinstance(data, dict):
        for key in ("bases", "components"):
            extra = data.get(key)
            if isinstance(extra, list):
                for item in extra:
                    if isinstance(item, str) and item.strip() and item not in out:
                        out.append(item)
    return out


def _find_line_in_doc(doc: _YamlDoc, pattern: re.Pattern[str], fallback: Optional[int] = None) -> int:
    for offset, line in enumerate(doc.lines):
        if pattern.search(line):
            return doc.start_line + offset
    return fallback if fallback is not None else doc.start_line


def _find_line_in_file(path: Path, pattern: re.Pattern[str], fallback: int = 1) -> int:
    text = _read_text_safe(path)
    if text is None:
        return fallback
    for idx, line in enumerate(text.splitlines(), start=1):
        if pattern.search(line):
            return idx
    return fallback


# ---------------------------------------------------------------------------
# Kustomize patch / resource index
# ---------------------------------------------------------------------------


def _collect_kustomize_paths(
    root: Path,
    kustom_files: Sequence[Path],
) -> tuple[frozenset[str], frozenset[str]]:
    """Return (patch_rel_paths, resource_rel_paths) declared across all kustomization files."""
    patch_paths: set[str] = set()
    resource_paths: set[str] = set()

    for kpath in kustom_files:
        data = _load_kustomization_dict(kpath)
        if not isinstance(data, dict):
            continue
        kdir = kpath.parent

        for res_str in _load_kustomization_resources(kpath):
            target = (kdir / res_str).resolve()
            if target.is_file():
                resource_paths.add(_to_rel_posix(root, target))

        for patch_key in ("patches", "patchesStrategicMerge", "patchesJson6902"):
            raw_patches = data.get(patch_key)
            if not isinstance(raw_patches, list):
                continue
            for entry in raw_patches:
                rel_p: Optional[str] = None
                if isinstance(entry, str) and entry.strip():
                    rel_p = entry.strip()
                elif isinstance(entry, dict) and isinstance(entry.get("path"), str) and entry["path"].strip():
                    rel_p = entry["path"].strip()
                if rel_p:
                    target = (kdir / rel_p).resolve()
                    patch_paths.add(_to_rel_posix(root, target))

    return frozenset(patch_paths), frozenset(resource_paths)


# ---------------------------------------------------------------------------
# INFRA001: NetworkPolicy Overlay Parity
# ---------------------------------------------------------------------------


def _classify_overlay_env_tier(env_name: str) -> Optional[int]:
    """Classify an overlay directory name into tier 1 (dev), 2 (stage), 3 (prod), or None."""
    low = env_name.strip().lower()
    if not low:
        return None
    if low in ("local", "integrated", "example", "examples", "template", "templates", "common", "shared"):
        return None
    if low.startswith(("local-", "local_", "example-", "example_")):
        return None
    if low in ("dev", "development", "qa", "test", "testing", "int", "integration"):
        return 1
    if low.startswith(("dev-", "dev_", "qa-", "qa_", "test-", "test_")):
        return 1
    if low in ("stage", "staging", "uat", "preprod", "pre-prod", "pre_prod"):
        return 2
    if low.startswith(("stage-", "stage_", "staging-", "staging_", "uat-", "uat_", "preprod-", "preprod_")):
        return 2
    if low in ("prod", "production", "prd", "live"):
        return 3
    if low.startswith(("prod-", "prod_", "production-", "production_", "prd-", "prd_", "live-", "live_")):
        return 3
    return None


def _normalize_policy_token(value: str) -> str:
    cleaned = value.strip().lower()
    cleaned = _ENV_AFFIX_RE.sub("", cleaned)
    return cleaned


def _extract_pod_selector_key(doc_data: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
    spec = doc_data.get("spec")
    if not isinstance(spec, Mapping):
        return ()
    selector = spec.get("podSelector")
    if not isinstance(selector, Mapping):
        return ()
    match_labels = selector.get("matchLabels")
    if not isinstance(match_labels, Mapping):
        return ()
    pairs: list[tuple[str, str]] = []
    for k, v in sorted(match_labels.items(), key=lambda kv: str(kv[0])):
        pairs.append((str(k).strip().lower(), str(v).strip().lower()))
    return tuple(pairs)


def _extract_netpols_from_file(
    root: Path,
    yaml_path: Path,
    env_name: str,
    *,
    via_kustomization: bool,
) -> list[_NetworkPolicyEntry]:
    rel = _to_rel_posix(root, yaml_path)
    stem = yaml_path.stem
    docs = _load_yaml_documents(yaml_path)
    entries: list[_NetworkPolicyEntry] = []

    for doc in docs:
        if doc.data.get("kind") != "NetworkPolicy":
            continue
        meta = doc.data.get("metadata")
        name = ""
        if isinstance(meta, Mapping) and isinstance(meta.get("name"), str):
            name = meta["name"].strip()
        if not name:
            name = stem
        entries.append(
            _NetworkPolicyEntry(
                name=name,
                filename_stem=stem,
                source_file=rel,
                pod_selector=_extract_pod_selector_key(doc.data),
                env_name=env_name,
                via_kustomization=via_kustomization,
                line=doc.start_line,
            )
        )

    if not entries and _NETPOL_FILENAME_RE.search(yaml_path.name):
        entries.append(
            _NetworkPolicyEntry(
                name=stem,
                filename_stem=stem,
                source_file=rel,
                pod_selector=(),
                env_name=env_name,
                via_kustomization=via_kustomization,
                line=1,
            )
        )
    return entries


def _find_kustomization_in_dir(directory: Path) -> Optional[Path]:
    for fname in KUSTOMIZE_FILENAMES:
        cand = directory / fname
        if cand.is_file():
            return cand
    return None


def _collect_kustomization_netpols(
    root: Path,
    directory: Path,
    env_name: str,
    *,
    max_depth: int = 6,
    visited: Optional[set[Path]] = None,
) -> tuple[list[_NetworkPolicyEntry], list[_NetworkPolicyEntry]]:
    """Return (local_via_kustom, inherited_from_other_dirs) NetworkPolicies reachable from kustomization.yaml."""
    if max_depth <= 0:
        return [], []
    if visited is None:
        visited = set()
    resolved_dir = directory.resolve()
    if resolved_dir in visited:
        return [], []
    visited.add(resolved_dir)

    kpath = _find_kustomization_in_dir(directory)
    if kpath is None:
        return [], []

    local_entries: list[_NetworkPolicyEntry] = []
    inherited_entries: list[_NetworkPolicyEntry] = []

    for res_str in _load_kustomization_resources(kpath):
        target = (directory / res_str).resolve()
        if target.is_file() and _is_yaml_path(target):
            found = _extract_netpols_from_file(root, target, env_name, via_kustomization=True)
            try:
                target.relative_to(resolved_dir)
                local_entries.extend(found)
            except ValueError:
                inherited_entries.extend(found)
        elif target.is_dir():
            sub_local, sub_inherited = _collect_kustomization_netpols(
                root, target, env_name, max_depth=max_depth - 1, visited=visited
            )
            inherited_entries.extend(sub_local)
            inherited_entries.extend(sub_inherited)

    return local_entries, inherited_entries


def _collect_disk_netpols(root: Path, directory: Path, env_name: str) -> list[_NetworkPolicyEntry]:
    entries: list[_NetworkPolicyEntry] = []
    for d in _walk_dirs(directory):
        try:
            children = sorted(d.iterdir())
        except OSError:
            continue
        for p in children:
            if not p.is_file() or not _is_yaml_path(p):
                continue
            if p.name in KUSTOMIZE_FILENAMES:
                continue
            entries.extend(_extract_netpols_from_file(root, p, env_name, via_kustomization=False))
    return entries


def _netpol_matches(a: _NetworkPolicyEntry, b: _NetworkPolicyEntry) -> bool:
    if a.name.lower() == b.name.lower():
        return True
    norm_a = _normalize_policy_token(a.name)
    norm_b = _normalize_policy_token(b.name)
    if norm_a and norm_b and norm_a == norm_b:
        return True
    if a.pod_selector and b.pod_selector and a.pod_selector == b.pod_selector:
        return True
    stem_a = _normalize_policy_token(a.filename_stem)
    stem_b = _normalize_policy_token(b.filename_stem)
    if stem_a and stem_b and stem_a == stem_b:
        return True
    return False


def _policy_display_name(entry: _NetworkPolicyEntry) -> str:
    if entry.name.lower() == entry.filename_stem.lower():
        return entry.name
    return f"{entry.name} ({entry.filename_stem})"


def _overlay_group_in_scope(
    root: Path,
    overlays_dir: Path,
    scoped_set: Optional[frozenset[str]],
) -> bool:
    if scoped_set is None:
        return True
    overlays_rel = _to_rel_posix(root, overlays_dir)
    base_dir = overlays_dir.parent / "base"
    base_rel = _to_rel_posix(root, base_dir)
    prefixes = [p for p in (overlays_rel, base_rel) if p]
    for sf in scoped_set:
        for pref in prefixes:
            if sf == pref or sf.startswith(pref + "/"):
                return True
    return False


def _evaluate_infra001_network_policy_parity(
    root: Path,
    all_dirs: Sequence[Path],
    scoped_set: Optional[frozenset[str]],
    cfg: _InfraGateConfig,
) -> list[GateFinding]:
    findings: list[GateFinding] = []
    overlay_roots = sorted(
        (d for d in all_dirs if d.name.lower() == "overlays"),
        key=lambda p: p.as_posix(),
    )

    for overlays_dir in overlay_roots:
        if not _overlay_group_in_scope(root, overlays_dir, scoped_set):
            continue
        try:
            env_dirs = sorted(
                (child for child in overlays_dir.iterdir() if child.is_dir()),
                key=lambda p: p.name.lower(),
            )
        except OSError:
            continue

        classified: list[tuple[int, str, Path]] = []
        for env_dir in env_dirs:
            tier = _classify_overlay_env_tier(env_dir.name)
            if tier is not None:
                classified.append((tier, env_dir.name, env_dir))
        if len(classified) < 2:
            continue

        # Collect base/ NetworkPolicies as fallback coverage for raw (non-kustomize) overlays
        base_dir = overlays_dir.parent / "base"
        base_netpols: list[_NetworkPolicyEntry] = []
        if base_dir.is_dir():
            base_k_local, base_k_inh = _collect_kustomization_netpols(root, base_dir, "base")
            base_netpols = base_k_local + base_k_inh + _collect_disk_netpols(root, base_dir, "base")

        # Per-env collected NetworkPolicies
        env_info: dict[str, dict[str, Any]] = {}
        for tier, env_name, env_dir in classified:
            kpath = _find_kustomization_in_dir(env_dir)
            k_local, k_inherited = _collect_kustomization_netpols(root, env_dir, env_name)
            disk_entries = _collect_disk_netpols(root, env_dir, env_name)

            # Active policies in this env when kustomization exists: k_local + k_inherited
            active_entries = k_local + k_inherited if kpath is not None else disk_entries + base_netpols

            # Own (non-base) policies declared in this env (prefer kustomization-wired entries)
            own_entries: list[_NetworkPolicyEntry] = list(k_local)
            for ke in k_inherited:
                if not any(_netpol_matches(ke, bp) for bp in base_netpols):
                    if not any(_netpol_matches(ke, oe) for oe in own_entries):
                        own_entries.append(ke)
            for de in disk_entries:
                if not any(_netpol_matches(de, ke) for ke in own_entries):
                    own_entries.append(de)

            env_info[env_name] = {
                "tier": tier,
                "dir": env_dir,
                "kpath": kpath,
                "active": active_entries,
                "disk": disk_entries,
                "own": own_entries,
                "has_kustomization": kpath is not None,
            }

        overlays_rel = _to_rel_posix(root, overlays_dir)
        reported_keys: set[tuple[str, str]] = set()

        # Compare each lower tier overlay (tier 1 -> 2,3; tier 2 -> 3)
        for src_tier, src_name, _ in sorted(classified, key=lambda x: (x[0], x[1].lower())):
            if src_tier >= 3:
                continue
            src_data = env_info[src_name]
            src_policies: list[_NetworkPolicyEntry] = src_data["own"]
            if not src_policies:
                continue

            for tgt_tier, tgt_name, tgt_dir in sorted(classified, key=lambda x: (x[0], x[1].lower())):
                if tgt_tier <= src_tier:
                    continue
                if tgt_name.lower() in cfg.network_policy_exempt_overlays:
                    continue
                tgt_data = env_info[tgt_name]
                tgt_active: list[_NetworkPolicyEntry] = tgt_data["active"]
                tgt_disk: list[_NetworkPolicyEntry] = tgt_data["disk"]

                for policy in src_policies:
                    if policy.name.lower() in cfg.network_policy_exempt_names:
                        continue
                    if policy.filename_stem.lower() in cfg.network_policy_exempt_names:
                        continue

                    # Already inherited from base by both? Skip.
                    if any(_netpol_matches(policy, bp) for bp in base_netpols):
                        if any(_netpol_matches(policy, tp) for tp in tgt_active):
                            continue

                    # Check target coverage
                    covered = any(_netpol_matches(policy, tp) for tp in tgt_active)
                    if not covered and not policy.via_kustomization and not tgt_data["has_kustomization"]:
                        covered = any(_netpol_matches(policy, dp) for dp in tgt_disk)
                    if covered:
                        continue

                    dedup_key = (_normalize_policy_token(policy.name) or policy.filename_stem.lower(), tgt_name.lower())
                    if dedup_key in reported_keys:
                        continue
                    reported_keys.add(dedup_key)

                    on_disk_unwired = tgt_data["has_kustomization"] and any(
                        _netpol_matches(policy, dp) for dp in tgt_disk
                    )

                    tgt_kpath: Optional[Path] = tgt_data["kpath"]
                    if tgt_kpath is not None:
                        finding_file = _to_rel_posix(root, tgt_kpath)
                        finding_line = _find_line_in_file(tgt_kpath, re.compile(r"^\s*resources\s*:"), fallback=1)
                    else:
                        finding_file = policy.source_file
                        finding_line = policy.line

                    src_overlay_label = f"{overlays_rel}/{src_name}" if overlays_rel else f"overlays/{src_name}"
                    tgt_overlay_label = f"{overlays_rel}/{tgt_name}" if overlays_rel else f"overlays/{tgt_name}"
                    disp = _policy_display_name(policy)

                    if on_disk_unwired:
                        msg = (
                            f"NetworkPolicy '{disp}' present in {src_overlay_label} exists on disk in "
                            f"{tgt_overlay_label} but is not listed in resources of {finding_file}"
                        )
                        hint = (
                            f"Add the NetworkPolicy file to `resources:` in `{finding_file}` "
                            f"(or promote it into `{overlays_rel.rsplit('/', 1)[0] + '/base' if '/' in overlays_rel else 'base'}`)."
                        )
                    else:
                        msg = (
                            f"NetworkPolicy '{disp}' present in {src_overlay_label} is missing from "
                            f"{tgt_overlay_label}"
                        )
                        hint = (
                            f"Add an equivalent NetworkPolicy to `{tgt_overlay_label}` and reference it in "
                            f"kustomization resources, or move the policy to `base/` so all overlays inherit it."
                        )

                    fp = make_fingerprint(
                        "INFRA001",
                        INFRA_FAMILY,
                        finding_file,
                        policy.name,
                        key=f"{src_overlay_label}->{tgt_overlay_label}:{policy.filename_stem}",
                    )
                    findings.append(
                        GateFinding(
                            rule_id="INFRA001",
                            family=INFRA_FAMILY,
                            severity="error",
                            file=finding_file,
                            line=finding_line,
                            end_line=finding_line,
                            symbol=policy.name,
                            message=msg,
                            hint=hint,
                            fingerprint=fp,
                            metadata={
                                "policy_name": policy.name,
                                "policy_file": policy.source_file,
                                "source_overlay": src_overlay_label,
                                "target_overlay": tgt_overlay_label,
                                "unwired_on_disk": on_disk_unwired,
                            },
                        )
                    )

    return findings


# ---------------------------------------------------------------------------
# INFRA002: Pod / Container securityContext Hardening
# ---------------------------------------------------------------------------


def _extract_pod_spec(kind: str, doc_data: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    spec = doc_data.get("spec")
    if not isinstance(spec, Mapping):
        return None
    if kind == "Pod":
        return spec
    if kind == "CronJob":
        jt = spec.get("jobTemplate")
        if not isinstance(jt, Mapping):
            return None
        jt_spec = jt.get("spec")
        if not isinstance(jt_spec, Mapping):
            return None
        tmpl = jt_spec.get("template")
        if not isinstance(tmpl, Mapping):
            return None
        ps = tmpl.get("spec")
        return ps if isinstance(ps, Mapping) else None
    tmpl = spec.get("template")
    if not isinstance(tmpl, Mapping):
        return None
    ps = tmpl.get("spec")
    return ps if isinstance(ps, Mapping) else None


def _is_minimal_overlay_patch(
    rel_path: str,
    kind: str,
    doc_data: Mapping[str, Any],
    pod_spec: Optional[Mapping[str, Any]],
    patch_paths: frozenset[str],
    resource_paths: frozenset[str],
) -> bool:
    """Return True if manifest is a Kustomize strategic-merge patch overlay rather than a full workload."""
    if rel_path in patch_paths:
        return True

    parts_low = [p.lower() for p in rel_path.split("/")]
    stem = Path(rel_path).stem
    if "patches" in parts_low[:-1] or _PATCH_STEM_RE.search(stem):
        return True

    if pod_spec is None:
        return True

    containers = pod_spec.get("containers")
    has_containers = isinstance(containers, list) and len(containers) > 0

    if kind != "Pod" and not has_containers:
        return True

    # Inside overlays/<env>/ and NOT listed in kustomization resources:
    # treat minimal container override patches (e.g. image-only / env-only / resources-only) as patches.
    if "overlays" in parts_low[:-1] and rel_path not in resource_paths:
        spec = doc_data.get("spec")
        has_selector = isinstance(spec, Mapping) and isinstance(spec.get("selector"), Mapping)
        if not has_selector and has_containers:
            full_container_keys = {"ports", "readinessProbe", "livenessProbe", "startupProbe", "command"}
            any_full = any(
                isinstance(c, Mapping) and bool(set(c.keys()) & full_container_keys)
                for c in containers
            )
            if not any_full:
                return True

    return False


def _check_explicit_insecure_container(
    c_sc: Mapping[str, Any],
    pod_sc: Mapping[str, Any],
) -> list[str]:
    """Return explicitly insecure settings (severity: error) on a container/pod securityContext."""
    issues: list[str] = []
    if c_sc.get("privileged") is True:
        issues.append("privileged: true")
    if c_sc.get("allowPrivilegeEscalation") is True:
        issues.append("allowPrivilegeEscalation: true")

    c_run_non_root = c_sc.get("runAsNonRoot")
    p_run_non_root = pod_sc.get("runAsNonRoot")
    if c_run_non_root is False or (c_run_non_root is None and p_run_non_root is False):
        issues.append("runAsNonRoot: false")

    c_uid = c_sc.get("runAsUser")
    p_uid = pod_sc.get("runAsUser")
    if c_uid == 0 and not isinstance(c_uid, bool):
        issues.append("runAsUser: 0")
    elif c_uid is None and p_uid == 0 and not isinstance(p_uid, bool):
        issues.append("runAsUser: 0")

    caps = c_sc.get("capabilities")
    if isinstance(caps, Mapping):
        added = caps.get("add")
        if isinstance(added, list):
            bad_caps = sorted(
                {str(cap).strip().upper() for cap in added if str(cap).strip().upper() in _DANGEROUS_CAPABILITIES}
            )
            if bad_caps:
                issues.append(f"capabilities.add grants {', '.join(bad_caps)}")

    return issues


def _evaluate_infra002_security_context(
    root: Path,
    yaml_files: Sequence[Path],
    patch_paths: frozenset[str],
    resource_paths: frozenset[str],
    cfg: _InfraGateConfig,
) -> list[GateFinding]:
    findings: list[GateFinding] = []

    for yaml_path in yaml_files:
        if yaml_path.name in KUSTOMIZE_FILENAMES:
            continue
        rel_path = _to_rel_posix(root, yaml_path)
        docs = _load_yaml_documents(yaml_path)

        for doc in docs:
            kind = doc.data.get("kind")
            if not isinstance(kind, str) or kind not in _WORKLOAD_KINDS:
                continue
            meta = doc.data.get("metadata")
            workload_name = (
                meta["name"].strip()
                if isinstance(meta, Mapping) and isinstance(meta.get("name"), str) and meta["name"].strip()
                else yaml_path.stem
            )
            if workload_name.lower() in cfg.security_context_exempt_workloads:
                continue

            pod_spec = _extract_pod_spec(kind, doc.data)
            if pod_spec is None:
                continue

            is_patch = _is_minimal_overlay_patch(
                rel_path, kind, doc.data, pod_spec, patch_paths, resource_paths
            )
            pod_sc_raw = pod_spec.get("securityContext")
            pod_sc: Mapping[str, Any] = pod_sc_raw if isinstance(pod_sc_raw, Mapping) else {}

            containers_raw = pod_spec.get("containers")
            init_containers_raw = pod_spec.get("initContainers")
            all_containers: list[Mapping[str, Any]] = []
            if isinstance(containers_raw, list):
                all_containers.extend(c for c in containers_raw if isinstance(c, Mapping))
            if isinstance(init_containers_raw, list):
                all_containers.extend(c for c in init_containers_raw if isinstance(c, Mapping))

            # For minimal patches without containers, only flag explicit insecure pod securityContext
            if is_patch and not all_containers:
                pod_explicit: list[str] = []
                if pod_sc.get("runAsNonRoot") is False:
                    pod_explicit.append("runAsNonRoot: false")
                if pod_sc.get("runAsUser") == 0 and not isinstance(pod_sc.get("runAsUser"), bool):
                    pod_explicit.append("runAsUser: 0")
                if pod_explicit:
                    line = _find_line_in_doc(doc, re.compile(r"^\s*securityContext\s*:"), fallback=doc.start_line)
                    sym = f"{kind}/{workload_name}"
                    fp = make_fingerprint("INFRA002", INFRA_FAMILY, rel_path, sym, key="pod-securityContext")
                    findings.append(
                        GateFinding(
                            rule_id="INFRA002",
                            family=INFRA_FAMILY,
                            severity="error",
                            file=rel_path,
                            line=line,
                            end_line=line,
                            symbol=sym,
                            message=(
                                f"{kind} '{workload_name}' patch sets insecure pod securityContext: "
                                f"{', '.join(pod_explicit)}"
                            ),
                            hint="Set `securityContext.runAsNonRoot: true` and avoid running as UID 0.",
                            fingerprint=fp,
                            metadata={
                                "kind": kind,
                                "workload": workload_name,
                                "explicit_insecure": pod_explicit,
                                "is_patch": True,
                            },
                        )
                    )
                continue

            # Check each container
            for idx, container in enumerate(all_containers):
                c_name = (
                    container["name"].strip()
                    if isinstance(container.get("name"), str) and container["name"].strip()
                    else f"container-{idx}"
                )
                c_sc_raw = container.get("securityContext")
                c_sc: Mapping[str, Any] = c_sc_raw if isinstance(c_sc_raw, Mapping) else {}

                explicit_issues = _check_explicit_insecure_container(c_sc, pod_sc)
                missing_issues: list[str] = []

                if not is_patch:
                    c_run_non_root = c_sc.get("runAsNonRoot")
                    p_run_non_root = pod_sc.get("runAsNonRoot")
                    effective_non_root = c_run_non_root if c_run_non_root is not None else p_run_non_root
                    if effective_non_root is not True and "runAsNonRoot: false" not in explicit_issues:
                        missing_issues.append("runAsNonRoot: true missing")

                    if c_sc.get("allowPrivilegeEscalation") is not False and "allowPrivilegeEscalation: true" not in explicit_issues:
                        missing_issues.append("allowPrivilegeEscalation: false missing")

                    caps = c_sc.get("capabilities")
                    drop_list = caps.get("drop") if isinstance(caps, Mapping) else None
                    drops_all = isinstance(drop_list, list) and any(
                        isinstance(cap, str) and cap.strip().upper() == "ALL" for cap in drop_list
                    )
                    if not drops_all:
                        missing_issues.append("capabilities.drop missing 'ALL'")

                all_issues = explicit_issues + missing_issues
                if not all_issues:
                    continue

                severity = "error" if explicit_issues else "warning"
                c_line = _find_line_in_doc(
                    doc,
                    re.compile(rf"^\s*-\s+name\s*:\s*['\"]?{re.escape(c_name)}['\"]?\s*$"),
                    fallback=_find_line_in_doc(
                        doc,
                        re.compile(r"^\s*securityContext\s*:"),
                        fallback=_find_line_in_doc(doc, re.compile(r"^\s*(?:initC|c)ontainers\s*:"), fallback=doc.start_line),
                    ),
                )
                sym = f"{kind}/{workload_name}:{c_name}"
                fp = make_fingerprint("INFRA002", INFRA_FAMILY, rel_path, sym, key="container-securityContext")
                findings.append(
                    GateFinding(
                        rule_id="INFRA002",
                        family=INFRA_FAMILY,
                        severity=severity,
                        file=rel_path,
                        line=c_line,
                        end_line=c_line,
                        symbol=sym,
                        message=(
                            f"{kind} '{workload_name}' container '{c_name}' has insecure/missing "
                            f"securityContext: {'; '.join(all_issues)}"
                        ),
                        hint=(
                            "Harden container securityContext with `runAsNonRoot: true`, "
                            "`allowPrivilegeEscalation: false`, and `capabilities: { drop: [ALL] }`."
                        ),
                        fingerprint=fp,
                        metadata={
                            "kind": kind,
                            "workload": workload_name,
                            "container": c_name,
                            "explicit_insecure": explicit_issues,
                            "missing": missing_issues,
                            "is_patch": is_patch,
                        },
                    )
                )

            # Check pod-level automountServiceAccountToken
            sa_raw = pod_spec.get("serviceAccountName") or pod_spec.get("serviceAccount") or ""
            sa_name = sa_raw.strip() if isinstance(sa_raw, str) else ""
            has_custom_sa = bool(sa_name) and sa_name.lower() != "default"
            sa_exempt = has_custom_sa or (sa_name.lower() in cfg.automount_exempt_service_accounts)
            automount = pod_spec.get("automountServiceAccountToken")

            if not sa_exempt:
                flag_automount = False
                if is_patch:
                    flag_automount = automount is True
                else:
                    flag_automount = automount is not False

                if flag_automount:
                    am_line = _find_line_in_doc(
                        doc,
                        re.compile(r"^\s*(?:automountServiceAccountToken|serviceAccountName)\s*:"),
                        fallback=_find_line_in_doc(doc, re.compile(r"^\s*spec\s*:"), fallback=doc.start_line),
                    )
                    sym = f"{kind}/{workload_name}"
                    fp = make_fingerprint("INFRA002", INFRA_FAMILY, rel_path, sym, key="automountServiceAccountToken")
                    reason = (
                        "explicitly enables automountServiceAccountToken: true"
                        if automount is True
                        else "does not set automountServiceAccountToken: false"
                    )
                    findings.append(
                        GateFinding(
                            rule_id="INFRA002",
                            family=INFRA_FAMILY,
                            severity="warning",
                            file=rel_path,
                            line=am_line,
                            end_line=am_line,
                            symbol=sym,
                            message=(
                                f"{kind} '{workload_name}' {reason} with default service account"
                            ),
                            hint=(
                                "Set `spec.template.spec.automountServiceAccountToken: false` "
                                "(or bind a dedicated least-privilege `serviceAccountName` if API access is required)."
                            ),
                            fingerprint=fp,
                            metadata={
                                "kind": kind,
                                "workload": workload_name,
                                "missing": ["automountServiceAccountToken: false"],
                                "service_account": sa_name or "default",
                            },
                        )
                    )

    return findings


# ---------------------------------------------------------------------------
# INFRA003: Dangerous RBAC (ClusterRole / Role)
# ---------------------------------------------------------------------------


def _evaluate_infra003_rbac(
    root: Path,
    yaml_files: Sequence[Path],
    cfg: _InfraGateConfig,
) -> list[GateFinding]:
    findings: list[GateFinding] = []

    for yaml_path in yaml_files:
        if yaml_path.name in KUSTOMIZE_FILENAMES:
            continue
        rel_path = _to_rel_posix(root, yaml_path)
        docs = _load_yaml_documents(yaml_path)

        for doc in docs:
            kind = doc.data.get("kind")
            if not isinstance(kind, str) or kind not in _RBAC_KINDS:
                continue
            meta = doc.data.get("metadata")
            role_name = (
                meta["name"].strip()
                if isinstance(meta, Mapping) and isinstance(meta.get("name"), str) and meta["name"].strip()
                else yaml_path.stem
            )
            if role_name.lower() in cfg.rbac_exempt_roles:
                continue

            rules = doc.data.get("rules")
            if not isinstance(rules, list):
                continue

            for rule_idx, rule in enumerate(rules):
                if not isinstance(rule, Mapping):
                    continue
                raw_groups = rule.get("apiGroups")
                api_groups = (
                    {str(g).strip().lower() for g in raw_groups if g is not None}
                    if isinstance(raw_groups, list)
                    else set()
                )
                touches_core = (not api_groups) or ("" in api_groups) or ("*" in api_groups)
                if not touches_core:
                    continue

                raw_resources = rule.get("resources")
                if not isinstance(raw_resources, list):
                    continue
                resources = {str(r).strip().lower() for r in raw_resources if isinstance(r, str) and r.strip()}

                raw_verbs = rule.get("verbs")
                if not isinstance(raw_verbs, list):
                    continue
                verbs = {str(v).strip().lower() for v in raw_verbs if isinstance(v, str) and v.strip()}
                if not verbs:
                    continue

                raw_res_names = rule.get("resourceNames")
                resource_names = (
                    [str(n).strip() for n in raw_res_names if isinstance(n, str) and n.strip()]
                    if isinstance(raw_res_names, list)
                    else []
                )

                reasons: list[str] = []
                tags: list[str] = []

                has_wildcard_res = "*" in resources
                has_secrets = "secrets" in resources or has_wildcard_res
                has_pod_exec = any(r in resources for r in ("pods/exec", "pods/attach", "pods/*")) or has_wildcard_res

                if has_secrets:
                    mut_verbs = sorted(verbs & _SECRETS_MUTATION_VERBS)
                    read_verbs = sorted(verbs & _SECRETS_READ_VERBS)
                    if mut_verbs:
                        res_label = "'*'" if has_wildcard_res and "secrets" not in resources else "'secrets'"
                        reasons.append(
                            f"grants {res_label} mutation/wildcard verbs ({', '.join(mut_verbs)})"
                        )
                        tags.append("secrets-mutation")
                    elif kind == "ClusterRole" and read_verbs:
                        broad_read = ("list" in verbs) or ("watch" in verbs) or (not resource_names)
                        if broad_read:
                            reasons.append(
                                f"grants cluster-wide 'secrets' read verbs ({', '.join(read_verbs)})"
                            )
                            tags.append("clusterrole-secrets-read")

                if has_pod_exec:
                    matched_exec = sorted(
                        r for r in resources if r in ("pods/exec", "pods/attach", "pods/*", "*")
                    )
                    reasons.append(
                        f"grants interactive pod access on {', '.join(matched_exec)} ({', '.join(sorted(verbs))})"
                    )
                    tags.append("pods-exec-attach")

                if not reasons:
                    continue

                rule_line = _find_line_in_doc(
                    doc,
                    re.compile(r"^\s*(?:-\s*)?(?:resources|verbs)\s*:.*(?:secrets|pods/exec|pods/attach|\*)", re.IGNORECASE),
                    fallback=_find_line_in_doc(doc, re.compile(r"^\s*rules\s*:"), fallback=doc.start_line),
                )
                sym = f"{kind}/{role_name}"
                fp = make_fingerprint(
                    "INFRA003",
                    INFRA_FAMILY,
                    rel_path,
                    sym,
                    key=f"rule-{rule_idx}:{'+'.join(tags)}",
                )
                findings.append(
                    GateFinding(
                        rule_id="INFRA003",
                        family=INFRA_FAMILY,
                        severity="error",
                        file=rel_path,
                        line=rule_line,
                        end_line=rule_line,
                        symbol=sym,
                        message=f"RBAC {kind} '{role_name}' {'; '.join(reasons)}",
                        hint=(
                            "Restrict RBAC permissions to namespace-scoped read-only access with explicit "
                            "`resourceNames` where needed, and remove `pods/exec`, `pods/attach`, and wildcard rules."
                        ),
                        fingerprint=fp,
                        metadata={
                            "kind": kind,
                            "role": role_name,
                            "rule_index": rule_idx,
                            "resources": sorted(resources),
                            "verbs": sorted(verbs),
                            "reasons": tags,
                        },
                    )
                )

    return findings


# ---------------------------------------------------------------------------
# INFRA004: Caddyfile Security Headers & CORS
# ---------------------------------------------------------------------------


def _strip_caddy_comment(line: str) -> str:
    in_double = False
    in_backtick = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == '"' and not in_backtick:
            in_double = not in_double
        elif ch == "`" and not in_double:
            in_backtick = not in_backtick
        elif ch == "#" and not in_double and not in_backtick:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx]
    return line


def _tokenize_caddy_line(line: str) -> list[str]:
    """Split a comment-stripped Caddyfile line into tokens preserving quoted/backticked strings."""
    tokens: list[str] = []
    buf: list[str] = []
    in_double = False
    in_backtick = False
    escaped = False

    for ch in line:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            buf.append(ch)
            continue
        if ch == '"' and not in_backtick:
            in_double = not in_double
            continue
        if ch == "`" and not in_double:
            in_backtick = not in_backtick
            continue
        if ch.isspace() and not in_double and not in_backtick:
            if buf:
                tokens.append("".join(buf))
                buf = []
        else:
            buf.append(ch)
    if buf:
        tokens.append("".join(buf))
    return tokens


def _line_opens_block(stripped: str) -> bool:
    if not stripped:
        return False
    return stripped == "{" or stripped.endswith(" {") or stripped.endswith("\t{")


def _line_closes_block(stripped: str) -> bool:
    return stripped == "}"


def _parse_caddy_blocks(text: str) -> list[_CaddyBlock]:
    """Parse top-level Caddyfile blocks (global options, snippets, and site blocks)."""
    blocks: list[_CaddyBlock] = []
    lines = text.splitlines()
    depth = 0
    cur_header = ""
    cur_start = 0
    cur_body: list[tuple[int, str]] = []

    for lineno, raw in enumerate(lines, start=1):
        cleaned = _strip_caddy_comment(raw).strip()
        if not cleaned:
            continue

        if depth == 0:
            if _line_opens_block(cleaned):
                cur_header = cleaned[:-1].strip()
                cur_start = lineno
                cur_body = []
                depth = 1
            continue

        if _line_closes_block(cleaned):
            depth -= 1
            if depth == 0:
                is_global = cur_header == ""
                is_snippet = bool(
                    re.fullmatch(r"\([^)\s]+\)", cur_header)
                )
                snippet_name = cur_header[1:-1].strip() if is_snippet else ""
                addresses: tuple[str, ...] = ()
                if not is_global and not is_snippet:
                    raw_addrs = [a.strip() for a in re.split(r"[,\s]+", cur_header) if a.strip()]
                    addresses = tuple(raw_addrs)
                blocks.append(
                    _CaddyBlock(
                        header=cur_header,
                        addresses=addresses,
                        is_global=is_global,
                        is_snippet=is_snippet,
                        snippet_name=snippet_name,
                        start_line=cur_start,
                        end_line=lineno,
                        body_lines=tuple(cur_body),
                    )
                )
                cur_header = ""
                cur_body = []
            else:
                cur_body.append((lineno, cleaned))
            continue

        if _line_opens_block(cleaned):
            depth += 1
            cur_body.append((lineno, cleaned))
            continue

        cur_body.append((lineno, cleaned))

    return blocks


def _expand_caddy_imports(
    body_lines: Sequence[tuple[int, str]],
    snippets: Mapping[str, Sequence[tuple[int, str]]],
    *,
    seen: Optional[frozenset[str]] = None,
) -> list[tuple[int, str, bool]]:
    """Expand `import <snippet>` directives. Returns list of (line_no, cleaned_line, from_snippet)."""
    if seen is None:
        seen = frozenset()
    expanded: list[tuple[int, str, bool]] = []
    for lineno, line in body_lines:
        tokens = _tokenize_caddy_line(line)
        if len(tokens) >= 2 and tokens[0] == "import":
            target = tokens[1]
            if target in snippets and target not in seen:
                for sub_line_no, sub_line, _ in _expand_caddy_imports(
                    snippets[target], snippets, seen=seen | {target}
                ):
                    expanded.append((sub_line_no, sub_line, True))
                continue
        expanded.append((lineno, line, False))
    return expanded


def _is_plain_http_or_internal_address(addr: str) -> bool:
    low = addr.strip().lower()
    if not low:
        return True
    if low in (":80", "http://", "http://:80", "http://*", "*:80", "0.0.0.0:80"):
        return True
    if low.startswith("http://"):
        return True
    # Strip scheme and port to inspect host
    host_part = re.sub(r"^https?://", "", low)
    host_only = host_part.split("/", 1)[0]
    if host_only.startswith("[::1]") or host_only in ("localhost", "127.0.0.1"):
        return True
    host_no_port = host_only.split(":", 1)[0]
    if host_no_port in ("localhost", "127.0.0.1", ""):
        # Bare port like :443 or :8443 is public HTTPS; bare :80 / :2019 / :8080 / :9090 is non-TLS/internal
        if host_only.startswith(":"):
            port_str = host_only[1:]
            if port_str in ("443", "8443"):
                return False
            return True
        return True
    if host_no_port.endswith((".local", ".internal", ".localhost", ".svc.cluster.local")):
        return True
    return False


_HEALTH_PATH_RE = re.compile(
    r"^/(?:health|healthz|ready|readyz|live|livez|metrics|ping|status)(?:/|$)", re.IGNORECASE
)


def _is_redirect_or_health_only_block(expanded: Sequence[tuple[int, str, bool]]) -> bool:
    """Return True if block only performs redirects or internal health/metrics responses."""
    has_traffic_handler = False
    has_redir = False
    has_respond = False
    has_non_health_respond = False

    block_stack: list[str] = []

    for _, line, _ in expanded:
        tokens = _tokenize_caddy_line(line)
        if not tokens:
            continue
        if _line_closes_block(line):
            if block_stack:
                block_stack.pop()
            continue

        opens = _line_opens_block(line)
        work_tokens = tokens[:-1] if (opens and tokens[-1] == "{") else tokens
        if not work_tokens:
            if opens:
                block_stack.append("other")
            continue

        cmd = work_tokens[0].lower()
        in_ignored = any(tag in ("matcher", "meta") for tag in block_stack)
        in_health_handle = "health_handle" in block_stack

        if not in_ignored and cmd.startswith("@"):
            if opens:
                block_stack.append("matcher")
            continue
        if not in_ignored and cmd in ("log", "tls", "tracing", "bind", "encode", "header", "request_header"):
            if opens:
                block_stack.append("meta")
            continue

        if opens:
            if not in_ignored and cmd in ("handle", "handle_path", "route") and len(work_tokens) >= 2:
                arg1 = work_tokens[1]
                is_health_scope = (
                    (arg1.startswith("@") and any(t in arg1.lower() for t in ("health", "ready", "live", "metric", "ping", "lb_root")))
                    or bool(_HEALTH_PATH_RE.match(arg1))
                )
                block_stack.append("health_handle" if is_health_scope else "other")
            else:
                block_stack.append("other")

        if in_ignored:
            continue

        if cmd in ("reverse_proxy", "file_server", "php_fastcgi", "templates", "try_files", "root"):
            has_traffic_handler = True
        elif cmd == "redir":
            has_redir = True
        elif cmd in ("respond", "metrics"):
            has_respond = True
            if cmd == "respond" and not in_health_handle:
                arg1 = work_tokens[1] if len(work_tokens) > 1 else ""
                if not (
                    (arg1.startswith("@") and any(tok in arg1.lower() for tok in ("health", "ready", "live", "metric", "ping", "lb_root")))
                    or _HEALTH_PATH_RE.match(arg1)
                ):
                    has_non_health_respond = True

    if has_traffic_handler:
        return False
    if has_redir:
        return True
    if has_respond and not has_non_health_respond:
        return True
    return not has_non_health_respond


def _analyze_caddy_block(
    expanded: Sequence[tuple[int, str, bool]],
) -> tuple[
    set[str],
    dict[str, list[tuple[int, str]]],
    list[tuple[Optional[str], int, dict[str, list[tuple[int, str]]]]],
]:
    """Extract:
    1. set of lowercase response header names set in the block
    2. matcher_origin_patterns: { "@matcher": [(line, pattern), ...] }
    3. header_directives: [(matcher_or_none, line, {header_name_lower: [(line, value), ...]})]
    """
    set_headers: set[str] = set()
    matcher_origin_patterns: dict[str, list[tuple[int, str]]] = {}
    header_directives: list[tuple[Optional[str], int, dict[str, list[tuple[int, str]]]]] = []

    # Stack entries: (ctx_kind, matcher_name, start_line, header_map)
    ctx_stack: list[tuple[str, Optional[str], int, dict[str, list[tuple[int, str]]]]] = []

    def _active_enclosing_matcher() -> Optional[str]:
        for kind, m_name, _, _ in reversed(ctx_stack):
            if kind == "scope" and m_name is not None:
                return m_name
        return None

    def _record_header_kv(
        target_map: dict[str, list[tuple[int, str]]],
        lineno: int,
        raw_field: str,
        value: str,
    ) -> None:
        if raw_field.startswith("-"):
            return
        field_clean = raw_field.lstrip("+>?").strip()
        if not field_clean or field_clean.lower() == "defer":
            return
        low = field_clean.lower()
        set_headers.add(low)
        target_map.setdefault(low, []).append((lineno, value))

    for lineno, line, _ in expanded:
        tokens = _tokenize_caddy_line(line)
        if not tokens:
            continue

        if _line_closes_block(line):
            if ctx_stack:
                kind, m_name, start_ln, h_map = ctx_stack.pop()
                if kind == "header":
                    header_directives.append((m_name, start_ln, h_map))
            continue

        opens = _line_opens_block(line)
        work_tokens = tokens[:-1] if (opens and tokens[-1] == "{") else tokens
        if not work_tokens:
            if opens:
                ctx_stack.append(("other", None, lineno, {}))
            continue

        cmd = work_tokens[0]
        cmd_low = cmd.lower()
        cur_ctx = ctx_stack[-1][0] if ctx_stack else "root"

        # Inside a named matcher `@name { ... }`
        if cur_ctx == "matcher":
            matcher_name = ctx_stack[-1][1] or ""
            if cmd_low == "header_regexp" and len(work_tokens) >= 3:
                # header_regexp [name] <field> <regexp>
                if len(work_tokens) >= 4 and work_tokens[2].lower() == "origin":
                    matcher_origin_patterns.setdefault(matcher_name, []).append((lineno, work_tokens[3]))
                elif work_tokens[1].lower() == "origin":
                    matcher_origin_patterns.setdefault(matcher_name, []).append((lineno, work_tokens[2]))
            elif cmd_low == "header" and len(work_tokens) >= 3 and work_tokens[1].lower() == "origin":
                matcher_origin_patterns.setdefault(matcher_name, []).append((lineno, work_tokens[2]))
            if opens:
                ctx_stack.append(("other", None, lineno, {}))
            continue

        # Inside a response `header [@matcher] { ... }` block
        if cur_ctx == "header":
            h_map = ctx_stack[-1][3]
            val = " ".join(work_tokens[1:]) if len(work_tokens) > 1 else ""
            _record_header_kv(h_map, lineno, work_tokens[0], val)
            if opens:
                ctx_stack.append(("other", None, lineno, {}))
            continue

        # Named matcher definition at block level (or inside handle/route)
        if cmd.startswith("@"):
            if opens:
                ctx_stack.append(("matcher", cmd, lineno, {}))
            else:
                # Single-line matcher: @cors header_regexp [name] Origin <pattern>
                if len(work_tokens) >= 4 and work_tokens[1].lower() == "header_regexp":
                    if len(work_tokens) >= 5 and work_tokens[3].lower() == "origin":
                        matcher_origin_patterns.setdefault(cmd, []).append((lineno, work_tokens[4]))
                    elif work_tokens[2].lower() == "origin":
                        matcher_origin_patterns.setdefault(cmd, []).append((lineno, work_tokens[3]))
                elif len(work_tokens) >= 4 and work_tokens[1].lower() == "header" and work_tokens[2].lower() == "origin":
                    matcher_origin_patterns.setdefault(cmd, []).append((lineno, work_tokens[3]))
            continue

        # Response `header` directive
        if cmd_low == "header":
            matcher_arg: Optional[str] = None
            rest = work_tokens[1:]
            if rest and (rest[0].startswith("@") or rest[0].startswith("/") or rest[0] == "*"):
                matcher_arg = rest[0]
                rest = rest[1:]
            effective_matcher = matcher_arg if matcher_arg is not None else _active_enclosing_matcher()
            if opens:
                ctx_stack.append(("header", effective_matcher, lineno, {}))
            elif rest:
                h_map_inline: dict[str, list[tuple[int, str]]] = {}
                val = " ".join(rest[1:]) if len(rest) > 1 else ""
                _record_header_kv(h_map_inline, lineno, rest[0], val)
                header_directives.append((effective_matcher, lineno, h_map_inline))
            continue

        # `header_down` inside reverse_proxy also sets response headers
        if cmd_low == "header_down" and len(work_tokens) >= 2:
            h_map_down: dict[str, list[tuple[int, str]]] = {}
            val = " ".join(work_tokens[2:]) if len(work_tokens) > 2 else ""
            _record_header_kv(h_map_down, lineno, work_tokens[1], val)
            header_directives.append((_active_enclosing_matcher(), lineno, h_map_down))
            if opens:
                ctx_stack.append(("other", None, lineno, {}))
            continue

        if opens:
            if cmd_low in ("handle", "handle_path", "route") and len(work_tokens) >= 2 and work_tokens[1].startswith("@"):
                ctx_stack.append(("scope", work_tokens[1], lineno, {}))
            else:
                ctx_stack.append(("other", None, lineno, {}))

    return set_headers, matcher_origin_patterns, header_directives


def _evaluate_infra004_caddyfile(
    root: Path,
    caddy_files: Sequence[Path],
    cfg: _InfraGateConfig,
) -> list[GateFinding]:
    findings: list[GateFinding] = []

    for caddy_path in caddy_files:
        text = _read_text_safe(caddy_path)
        if text is None or not text.strip():
            continue
        rel_path = _to_rel_posix(root, caddy_path)
        blocks = _parse_caddy_blocks(text)
        if not blocks:
            continue

        snippets: dict[str, Sequence[tuple[int, str]]] = {
            b.snippet_name: b.body_lines for b in blocks if b.is_snippet and b.snippet_name
        }

        for block in blocks:
            if block.is_global or block.is_snippet:
                continue
            site_label = ", ".join(block.addresses) if block.addresses else block.header
            if any(a.lower() in cfg.caddy_exempt_sites for a in block.addresses):
                continue

            expanded = _expand_caddy_imports(block.body_lines, snippets)
            set_headers, matcher_origins, header_dirs = _analyze_caddy_block(expanded)

            # 1. Check insecure http:// CORS + Access-Control-Allow-Credentials: true (severity: error)
            # Group header directives by matcher (or None) so split single-line directives correlate cleanly.
            creds_by_matcher: dict[Optional[str], list[int]] = {}
            direct_http_origin_by_matcher: dict[Optional[str], list[tuple[int, str]]] = {}
            acao_matchers: set[str] = set()

            for matcher_name, _, h_map in header_dirs:
                for ln, val in h_map.get("access-control-allow-credentials", ()):
                    if val.strip().lower() == "true":
                        creds_by_matcher.setdefault(matcher_name, []).append(ln)
                for ln, val in h_map.get("access-control-allow-origin", ()):
                    if matcher_name is not None:
                        acao_matchers.add(matcher_name)
                    if _INSECURE_HTTP_ORIGIN_RE.search(val):
                        direct_http_origin_by_matcher.setdefault(matcher_name, []).append((ln, val))

            cors_issues: list[tuple[int, str]] = []
            for matcher_name, _ in creds_by_matcher.items():
                # Check direct Access-Control-Allow-Origin http:// in same matcher or unconditional
                for ln, val in direct_http_origin_by_matcher.get(matcher_name, ()):
                    cors_issues.append((ln, f"Access-Control-Allow-Origin '{val}'"))
                if matcher_name is not None:
                    for ln, pat in matcher_origins.get(matcher_name, ()):
                        if _INSECURE_HTTP_ORIGIN_RE.search(pat):
                            cors_issues.append((ln, f"matcher {matcher_name} Origin pattern '{pat}'"))
                else:
                    # Unconditional credentials: true combined with any http:// direct origin or ACAO matcher
                    for m_key, entries in direct_http_origin_by_matcher.items():
                        if m_key is not None:
                            for ln, val in entries:
                                cors_issues.append((ln, f"Access-Control-Allow-Origin '{val}'"))
                    for m_name in sorted(acao_matchers):
                        for ln, pat in matcher_origins.get(m_name, ()):
                            if _INSECURE_HTTP_ORIGIN_RE.search(pat):
                                cors_issues.append((ln, f"matcher {m_name} Origin pattern '{pat}'"))

            if cors_issues:
                first_ln, first_desc = min(cors_issues, key=lambda x: x[0])
                # Ensure line stays within file bounds (if from snippet, use snippet line or block line)
                report_ln = first_ln if block.start_line <= first_ln <= block.end_line else block.start_line
                fp = make_fingerprint("INFRA004", INFRA_FAMILY, rel_path, site_label, key="insecure-http-cors")
                findings.append(
                    GateFinding(
                        rule_id="INFRA004",
                        family=INFRA_FAMILY,
                        severity="error",
                        file=rel_path,
                        line=report_ln,
                        end_line=block.end_line,
                        symbol=site_label,
                        message=(
                            f"Caddyfile site '{site_label}' allows insecure http:// CORS origin "
                            f"({first_desc}) with Access-Control-Allow-Credentials: true"
                        ),
                        hint=(
                            "Restrict CORS Origin matching to HTTPS-only patterns (`^https://...`) "
                            "whenever `Access-Control-Allow-Credentials: true` is enabled."
                        ),
                        fingerprint=fp,
                        metadata={
                            "site": site_label,
                            "issue_kind": "insecure-http-cors-credentials",
                            "matches": [desc for _, desc in cors_issues],
                        },
                    )
                )

            # 2. Check missing baseline security headers on public site/reverse-proxy blocks
            all_non_public = bool(block.addresses) and all(
                _is_plain_http_or_internal_address(a) for a in block.addresses
            )
            if all_non_public:
                continue
            if _is_redirect_or_health_only_block(expanded):
                continue

            missing_headers = [
                hdr for hdr in cfg.caddy_required_headers if hdr.lower() not in set_headers
            ]
            if missing_headers:
                fp = make_fingerprint("INFRA004", INFRA_FAMILY, rel_path, site_label, key="missing-security-headers")
                findings.append(
                    GateFinding(
                        rule_id="INFRA004",
                        family=INFRA_FAMILY,
                        severity="warning",
                        file=rel_path,
                        line=block.start_line,
                        end_line=block.end_line,
                        symbol=site_label,
                        message=(
                            f"Caddyfile site '{site_label}' is missing baseline security headers: "
                            f"{', '.join(missing_headers)}"
                        ),
                        hint=(
                            "Add a `header` block (or `import security_headers` snippet) setting "
                            "Strict-Transport-Security, X-Frame-Options, X-Content-Type-Options, and Referrer-Policy."
                        ),
                        fingerprint=fp,
                        metadata={
                            "site": site_label,
                            "issue_kind": "missing-security-headers",
                            "missing_headers": missing_headers,
                        },
                    )
                )

    return findings


# ---------------------------------------------------------------------------
# Public entrypoint
# ---------------------------------------------------------------------------


def _normalize_scoped_files(root: Path, scoped_files: Optional[Sequence[str]]) -> Optional[frozenset[str]]:
    if scoped_files is None:
        return None
    resolved_root = root.resolve()
    out: set[str] = set()
    for raw in scoped_files:
        if not isinstance(raw, str) or not raw.strip():
            continue
        p = Path(raw)
        if p.is_absolute():
            out.add(_to_rel_posix(resolved_root, p))
        else:
            out.add(_norm_rel(raw))
    return frozenset(out)


def evaluate_infra_gates(
    root: Path | str,
    scoped_files: Optional[Sequence[str]] = None,
    config: Optional[Mapping[str, Any]] = None,
) -> list[GateFinding]:
    """Evaluate INFRA001-INFRA004 offline against `root` (optionally scoped to `scoped_files`)."""
    root_path = Path(root)
    if not root_path.is_dir():
        return []
    root_resolved = root_path.resolve()

    scoped_set = _normalize_scoped_files(root_resolved, scoped_files)
    if scoped_set is not None and len(scoped_set) == 0:
        return []

    cfg = _parse_config(config)

    all_dirs = _walk_dirs(root_resolved)
    all_kustom_files: list[Path] = []
    all_yaml_files: list[Path] = []
    all_caddy_files: list[Path] = []
    dockerfiles: list[Path] = []

    for d in all_dirs:
        try:
            children = sorted(d.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for p in children:
            if not p.is_file():
                continue
            if dockerfile(p.name) and not p.is_symlink():
                dockerfiles.append(p)
            if p.name in KUSTOMIZE_FILENAMES:
                all_kustom_files.append(p)
            if _is_yaml_path(p):
                all_yaml_files.append(p)
            elif _is_caddyfile_path(p):
                all_caddy_files.append(p)

    patch_paths, resource_paths = _collect_kustomize_paths(root_resolved, all_kustom_files)

    if scoped_set is not None:
        target_yaml_files = [p for p in all_yaml_files if _to_rel_posix(root_resolved, p) in scoped_set]
        target_caddy_files = [p for p in all_caddy_files if _to_rel_posix(root_resolved, p) in scoped_set]
    else:
        target_yaml_files = all_yaml_files
        target_caddy_files = all_caddy_files

    raw_findings: list[GateFinding] = []
    for path in dockerfiles:
        rel = _to_rel_posix(root_resolved, path)
        if scoped_set is not None and rel not in scoped_set:
            continue
        for line in floating_images(_read_text_safe(path) or ""):
            raw_findings.append(GateFinding(
                "INFRA005", INFRA_FAMILY, "warning", rel, line, line, "FROM",
                "Base image uses latest or has no version.",
                "Choose a version or image digest for reproducible builds.",
                make_fingerprint("INFRA005", INFRA_FAMILY, rel, "FROM", str(line))))
    raw_findings.extend(_evaluate_infra001_network_policy_parity(root_resolved, all_dirs, scoped_set, cfg))
    raw_findings.extend(
        _evaluate_infra002_security_context(root_resolved, target_yaml_files, patch_paths, resource_paths, cfg)
    )
    raw_findings.extend(_evaluate_infra003_rbac(root_resolved, target_yaml_files, cfg))
    raw_findings.extend(_evaluate_infra004_caddyfile(root_resolved, target_caddy_files, cfg))

    # Deduplicate by fingerprint and sort deterministically (matching scripts/quality_gates.py)
    deduped: dict[str, GateFinding] = {}
    for finding in raw_findings:
        deduped.setdefault(finding.fingerprint, finding)

    severity_rank = {"error": 0, "warning": 1, "info": 2}
    return sorted(
        deduped.values(),
        key=lambda f: (
            severity_rank.get(f.severity, 9),
            f.rule_id,
            f.file,
            f.line,
            f.symbol,
            f.fingerprint,
        ),
    )


__all__ = [
    "DEFAULT_CADDY_REQUIRED_HEADERS",
    "INFRA_FAMILY",
    "INFRA_RULE_CATALOG",
    "GateFinding",
    "InfraGateFinding",
    "evaluate_infra_gates",
    "make_fingerprint",
]
