"""Static Nuxt 3/4 component auto-import resolution and unresolved template-tag diagnostics."""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Sequence

from .template_expr import _kebab_to_pascal

NUXT_CONFIG_NAMES: tuple[str, ...] = (
    "nuxt.config.ts",
    "nuxt.config.js",
    "nuxt.config.mjs",
    "nuxt.config.cjs",
)

_NUXT_PACKAGES: frozenset[str] = frozenset({"nuxt", "nuxt3", "nuxt-nightly"})

_NUXT_BUILTIN_COMPONENTS: frozenset[str] = frozenset(
    {
        "ClientOnly",
        "DevOnly",
        "NuxtClientFallback",
        "NuxtErrorBoundary",
        "NuxtImg",
        "NuxtIsland",
        "NuxtLayout",
        "NuxtLink",
        "NuxtLoadingIndicator",
        "NuxtPage",
        "NuxtPicture",
        "NuxtRouteAnnouncer",
        "NuxtTime",
        "NuxtWelcome",
    }
)

_MODE_SUFFIXES: tuple[str, ...] = (".client", ".server", ".global")
_LINE_COMMENT_RE = re.compile(r"//[^\n]*")
_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.S)
_QUOTED_STR_RE = re.compile(r"""^(['"])([^'"]*)\1$""")
_DTS_IMPORT_RE = re.compile(
    r"""['"]?([A-Za-z_][A-Za-z0-9_-]*)['"]?\s*:\s*typeof\s+import\(\s*['"]([^'"]+\.vue)['"]\s*\)""",
)


def _extract_top_level_config_props(config_text: str) -> dict[str, str]:
    """Extract only top-level `key: value` entries of `defineNuxtConfig({ ... })` / `export default { ... }`.

    Ignores nested keys inside module options (e.g. `htmlValidator: { options: { extends: [...] } }`).
    """
    start_match = re.search(r"(?:defineNuxtConfig\s*\(\s*|export\s+default\s+)\{", config_text)
    if start_match is None:
        return {}
    open_idx = start_match.end() - 1
    n = len(config_text)
    i = open_idx + 1
    depth = 1
    props: dict[str, str] = {}

    def _skip_string(pos: int, quote: str) -> int:
        pos += 1
        while pos < n:
            ch = config_text[pos]
            if ch == "\\":
                pos += 2
                continue
            if ch == quote:
                return pos + 1
            pos += 1
        return n

    while i < n and depth > 0:
        ch = config_text[i]
        if ch in ("'", '"', "`"):
            i = _skip_string(i, ch)
            continue
        if ch in "{[(":
            depth += 1
            i += 1
            continue
        if ch in "}])":
            depth -= 1
            i += 1
            continue
        if depth == 1 and (ch.isalpha() or ch in ("_", "$", "'", '"')):
            key_start = i
            if ch in ("'", '"'):
                key_end = _skip_string(i, ch)
                key = config_text[key_start + 1 : key_end - 1].strip()
                j = key_end
            else:
                j = i + 1
                while j < n and (config_text[j].isalnum() or config_text[j] in ("_", "$")):
                    j += 1
                key = config_text[key_start:j]
            while j < n and config_text[j].isspace():
                j += 1
            if j < n and config_text[j] == ":":
                val_start = j + 1
                k = val_start
                val_depth = 0
                while k < n:
                    vc = config_text[k]
                    if vc in ("'", '"', "`"):
                        k = _skip_string(k, vc)
                        continue
                    if vc in "{[(":
                        val_depth += 1
                    elif vc in "}])":
                        if val_depth == 0:
                            break
                        val_depth -= 1
                    elif vc == "," and val_depth == 0:
                        break
                    k += 1
                props[key] = config_text[val_start:k].strip()
                i = k + 1 if k < n and config_text[k] == "," else k
                continue
        i += 1
    return props


@dataclass(frozen=True)
class NuxtProjectConfig:
    root_dir: str
    status: str  # "default" | "disabled" | "uncertain" | "declarations"
    reason: str
    src_dir: Optional[str] = None
    declared_map: Mapping[str, tuple[str, ...]] = ()  # type: ignore[assignment]


def _norm_path(path: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(path)))


def _strip_js_comments(text: str) -> str:
    no_block = _BLOCK_COMMENT_RE.sub("", text)
    return _LINE_COMMENT_RE.sub("", no_block)


def _split_pascal_words(segment: str) -> list[str]:
    """Split kebab/snake/camel/Pascal segment into capitalized words."""
    parts = re.split(r"[-_.\s]+", segment)
    words: list[str] = []
    for part in parts:
        if not part:
            continue
        sub = re.findall(r"[A-Z]+(?=[A-Z][a-z]|$)|[A-Z]?[a-z0-9]+|[A-Z]", part)
        for token in sub:
            words.append(token[:1].upper() + token[1:])
    return words


def canonical_nuxt_component_name(rel_under_components: str) -> str:
    """Compute Nuxt's canonical PascalCase component name from a path relative to `components/`."""
    rel = rel_under_components.replace("\\", "/").strip("/")
    if not rel.casefold().endswith(".vue"):
        return ""
    stem_path = rel[:-4]
    for suffix in _MODE_SUFFIXES:
        if stem_path.casefold().endswith(suffix):
            stem_path = stem_path[: -len(suffix)]
            break
    segments = [seg for seg in stem_path.split("/") if seg]
    if not segments:
        return ""
    if len(segments) > 1 and segments[-1].casefold() == "index":
        segments = segments[:-1]

    words: list[str] = []
    for seg in segments:
        seg_words = _split_pascal_words(seg)
        if not seg_words:
            continue
        # Nuxt deduplicates prefix segments when the filename repeats directory prefix words
        # (e.g. `base/BaseButton.vue` -> `BaseButton`, `foo/bar/FooBarBaz.vue` -> `FooBarBaz`).
        overlap = 0
        max_k = min(len(words), len(seg_words))
        for k in range(max_k, 0, -1):
            if [w.casefold() for w in words[-k:]] == [w.casefold() for w in seg_words[:k]]:
                overlap = k
                break
        words.extend(seg_words[overlap:])
    return "".join(words)


def _normalize_tag_name(raw_tag: str) -> tuple[str, bool]:
    """Return `(canonical_pascal_name, is_lazy)` for a Vue template tag."""
    pascal = _kebab_to_pascal(raw_tag) if "-" in raw_tag else (raw_tag[:1].upper() + raw_tag[1:] if raw_tag else "")
    if pascal.startswith("Lazy") and len(pascal) > 4 and pascal[4].isupper():
        return pascal[4:], True
    return pascal, False


def _has_nuxt_dependency(pkg_json_path: str) -> bool:
    try:
        data = json.loads(open(pkg_json_path, encoding="utf-8", errors="replace").read())
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    for section in ("dependencies", "devDependencies", "peerDependencies"):
        deps = data.get(section)
        if isinstance(deps, dict) and any(k in _NUXT_PACKAGES for k in deps):
            return True
    return False


def _is_nuxt_root_dir(directory: str) -> bool:
    for cfg in NUXT_CONFIG_NAMES:
        if os.path.isfile(os.path.join(directory, cfg)):
            return True
    pkg_json = os.path.join(directory, "package.json")
    return os.path.isfile(pkg_json) and _has_nuxt_dependency(pkg_json)


def _find_nearest_nuxt_root(file_path: str, repo_root: str) -> Optional[str]:
    norm_repo = _norm_path(repo_root)
    cur = _norm_path(os.path.dirname(file_path))
    while True:
        if _is_nuxt_root_dir(cur):
            return cur
        if cur == norm_repo:
            return None
        parent = os.path.dirname(cur)
        if parent == cur or not parent.startswith(norm_repo):
            return None
        cur = parent


def _read_generated_declarations(
    nuxt_root: str,
    norm_path_to_id: Mapping[str, str],
) -> dict[str, tuple[str, ...]]:
    dts_path = os.path.join(nuxt_root, ".nuxt", "components.d.ts")
    if not os.path.isfile(dts_path):
        return {}
    try:
        text = open(dts_path, encoding="utf-8", errors="replace").read()
    except OSError:
        return {}
    dts_dir = os.path.dirname(dts_path)
    buckets: dict[str, list[str]] = {}
    for match in _DTS_IMPORT_RE.finditer(text):
        comp_name, rel_import = match.group(1), match.group(2)
        if comp_name.startswith("Lazy") and len(comp_name) > 4 and comp_name[4].isupper():
            continue
        target_abs = _norm_path(os.path.join(dts_dir, rel_import))
        node_id = norm_path_to_id.get(target_abs)
        if node_id and target_abs.startswith(nuxt_root):
            lst = buckets.setdefault(comp_name, [])
            if node_id not in lst:
                lst.append(node_id)
    return {k: tuple(sorted(v)) for k, v in buckets.items()}


def _inspect_nuxt_config(
    nuxt_root: str,
    norm_path_to_id: Mapping[str, str],
) -> NuxtProjectConfig:
    declared = _read_generated_declarations(nuxt_root, norm_path_to_id)
    if declared:
        return NuxtProjectConfig(
            root_dir=nuxt_root,
            status="declarations",
            reason="local .nuxt/components.d.ts declarations",
            declared_map=declared,
        )

    config_text = ""
    for cfg in NUXT_CONFIG_NAMES:
        cfg_path = os.path.join(nuxt_root, cfg)
        if os.path.isfile(cfg_path):
            try:
                config_text = _strip_js_comments(open(cfg_path, encoding="utf-8", errors="replace").read())
            except OSError:
                return NuxtProjectConfig(nuxt_root, "uncertain", "unreadable nuxt.config", declared_map={})
            break

    if config_text:
        top_props = _extract_top_level_config_props(config_text)
        if "extends" in top_props:
            return NuxtProjectConfig(
                nuxt_root,
                "uncertain",
                "Nuxt layers (extends) configured; component auto-imports cannot be resolved without local declarations",
                declared_map={},
            )
        if "components" in top_props:
            val = re.sub(r"\s+", "", top_props["components"])
            if val == "false":
                return NuxtProjectConfig(
                    nuxt_root,
                    "disabled",
                    "Nuxt component auto-imports disabled (components: false)",
                    declared_map={},
                )
            if val not in ("true", "{}"):
                return NuxtProjectConfig(
                    nuxt_root,
                    "uncertain",
                    "custom Nuxt components configuration; auto-imports not resolved by default directory convention",
                    declared_map={},
                )
        if "srcDir" in top_props:
            raw_src = top_props["srcDir"].strip()
            str_match = _QUOTED_STR_RE.match(raw_src)
            if not str_match:
                return NuxtProjectConfig(
                    nuxt_root,
                    "uncertain",
                    "dynamic Nuxt srcDir configuration; auto-imports not resolved statically",
                    declared_map={},
                )
            return NuxtProjectConfig(
                nuxt_root,
                "default",
                "Nuxt convention",
                src_dir=str_match.group(2).strip("/"),
                declared_map={},
            )

    return NuxtProjectConfig(nuxt_root, "default", "Nuxt convention", src_dir=None, declared_map={})


def _index_nuxt_components(
    cfg: NuxtProjectConfig,
    vue_nodes_in_root: Sequence[tuple[str, str]],
) -> dict[str, tuple[str, ...]]:
    if cfg.status == "declarations":
        return dict(cfg.declared_map)
    if cfg.status != "default":
        return {}

    if cfg.src_dir is not None:
        comp_dirs = [
            _norm_path(os.path.join(cfg.root_dir, cfg.src_dir, "components"))
            if cfg.src_dir
            else _norm_path(os.path.join(cfg.root_dir, "components"))
        ]
    else:
        comp_dirs = [
            _norm_path(os.path.join(cfg.root_dir, "app", "components")),
            _norm_path(os.path.join(cfg.root_dir, "components")),
        ]

    buckets: dict[str, list[str]] = {}
    for node_id, filename in vue_nodes_in_root:
        # Windows folds path keys. Component names need the original word boundaries.
        norm_file = os.path.normcase(filename)
        for comp_dir in comp_dirs:
            prefix = comp_dir + os.sep
            if norm_file.startswith(prefix):
                rel = filename[len(prefix) :]
                cname = canonical_nuxt_component_name(rel)
                if cname:
                    lst = buckets.setdefault(cname, [])
                    if node_id not in lst:
                        lst.append(node_id)
                break
    return {k: tuple(sorted(v)) for k, v in buckets.items()}


def _append_diagnostic(node: dict, line: int, message: str) -> None:
    diags = list(node.get("diagnostics", ()))
    if not any(int(d.get("line", 0)) == line and str(d.get("message", "")) == message for d in diags):
        diags.append({"line": line, "column": 1, "message": message})
        node["diagnostics"] = diags
    if not node.get("incomplete"):
        node["incomplete"] = "unresolved-template-tag"


def enrich_with_nuxt_auto_imports(
    root: str,
    id_to_result: Mapping[str, Any],
    nodes: list[dict],
    existing_edges: Sequence[dict],
) -> list[dict]:
    """Resolve Nuxt 3/4 auto-imported Vue components and record unresolved template tags."""
    vue_items = [
        (node_id, res, _norm_path(res.path))
        for node_id, res in sorted(id_to_result.items())
        if getattr(res, "language", "") == "vue"
    ]
    if not vue_items:
        return []

    norm_path_to_id = {norm_file: node_id for node_id, _res, norm_file in vue_items}
    root_cache: dict[str, Optional[str]] = {}
    nodes_by_nuxt_root: dict[str, list[tuple[str, str]]] = {}
    nuxt_root_of: dict[str, str] = {}

    for node_id, res, norm_file in vue_items:
        parent_dir = os.path.dirname(norm_file)
        if parent_dir not in root_cache:
            root_cache[parent_dir] = _find_nearest_nuxt_root(res.path, root)
        nroot = root_cache[parent_dir]
        if nroot is not None:
            nuxt_root_of[node_id] = nroot
            nodes_by_nuxt_root.setdefault(nroot, []).append((node_id, os.path.abspath(res.path)))

    if not nodes_by_nuxt_root:
        return []

    configs = {
        nroot: _inspect_nuxt_config(nroot, norm_path_to_id)
        for nroot in sorted(nodes_by_nuxt_root)
    }
    component_indices = {
        nroot: _index_nuxt_components(configs[nroot], vue_list)
        for nroot, vue_list in nodes_by_nuxt_root.items()
    }

    existing_pairs = {
        (edge["source"].split("::")[0], edge["target"].split("::")[0])
        for edge in existing_edges
        if edge.get("type") in ("IMPORTS", "REFERENCES")
    }
    node_by_id = {node["id"]: node for node in nodes}

    added_edges: list[dict] = []
    for consumer_id, res, _norm_file in vue_items:
        nroot = nuxt_root_of.get(consumer_id)
        if nroot is None:
            continue
        unresolved_rels = [
            rel for rel in getattr(res, "relations", ())
            if rel.get("relation") == "unresolved-template-tag"
        ]
        if not unresolved_rels:
            continue

        cfg = configs[nroot]
        index = component_indices[nroot]
        consumer_node = node_by_id.get(consumer_id)

        # Group by target_id so multiple tags referencing the same auto-imported component emit one edge.
        resolved_by_target: dict[str, tuple[set[int], set[str]]] = {}
        unresolved_diag_seen: set[tuple[int, str]] = set()

        for rel in unresolved_rels:
            raw_tag = str(rel.get("symbol") or "").strip()
            line = int(rel.get("line") or 0)
            if not raw_tag:
                continue
            canonical, is_lazy = _normalize_tag_name(raw_tag)
            if not canonical or canonical in _NUXT_BUILTIN_COMPONENTS:
                continue

            if cfg.status in ("disabled", "uncertain"):
                if consumer_node is not None and (line, raw_tag) not in unresolved_diag_seen:
                    unresolved_diag_seen.add((line, raw_tag))
                    _append_diagnostic(consumer_node, line, f"unresolved template tag <{raw_tag}>: {cfg.reason}")
                continue

            candidates = index.get(canonical, ())
            if len(candidates) == 1:
                target_id = candidates[0]
                if target_id == consumer_id:
                    continue
                if (consumer_id, target_id) in existing_pairs:
                    # Explicit import/reference already links consumer -> target; do not duplicate.
                    continue
                lines_set, syms_set = resolved_by_target.setdefault(target_id, (set(), set()))
                if line > 0:
                    lines_set.add(line)
                display_sym = f"Lazy{canonical}" if is_lazy else canonical
                syms_set.add(display_sym)
            elif len(candidates) > 1:
                if consumer_node is not None and (line, raw_tag) not in unresolved_diag_seen:
                    unresolved_diag_seen.add((line, raw_tag))
                    cand_list = ", ".join(candidates)
                    _append_diagnostic(
                        consumer_node,
                        line,
                        f"unresolved template tag <{raw_tag}>: ambiguous Nuxt component candidates ({cand_list})",
                    )
            else:
                if consumer_node is not None and (line, raw_tag) not in unresolved_diag_seen:
                    unresolved_diag_seen.add((line, raw_tag))
                    _append_diagnostic(
                        consumer_node,
                        line,
                        f"unresolved template tag <{raw_tag}>: no matching component in this Nuxt project root",
                    )

        for target_id, (lns, syms) in sorted(resolved_by_target.items()):
            ordered_syms = sorted(syms)
            edge: dict[str, Any] = {
                "source": consumer_id,
                "target": target_id,
                "type": "REFERENCES",
                "relations": ["renders", "inferred"],
                "names": [["renders", "", ordered_syms[:3], len(ordered_syms)]],
            }
            if lns:
                edge["lines"] = sorted(lns)
            added_edges.append(edge)

    return added_edges


__all__ = [
    "NUXT_CONFIG_NAMES",
    "NuxtProjectConfig",
    "canonical_nuxt_component_name",
    "enrich_with_nuxt_auto_imports",
]
