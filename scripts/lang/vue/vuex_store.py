"""Repository-wide Vuex store module graph, namespace resolution, and graph enrichment."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional, Sequence


@dataclass(frozen=True)
class VuexHandler:
    module_id: str
    name: str
    line: int
    namespace: str
    qualified: str


@dataclass(frozen=True)
class VuexStoreIndex:
    actions: dict[str, tuple[VuexHandler, ...]]
    mutations: dict[str, tuple[VuexHandler, ...]]
    module_namespaces: dict[str, frozenset[str]]


@dataclass
class _IndexBuilder:
    id_to_result: Mapping[str, Any]
    resolve_import: Callable[[str, str], Optional[str]]
    actions_map: dict[str, list[VuexHandler]] = field(default_factory=dict)
    mutations_map: dict[str, list[VuexHandler]] = field(default_factory=dict)
    ns_by_module: dict[str, set[str]] = field(default_factory=dict)
    visited_modules: set[tuple[str, str, str]] = field(default_factory=set)


def _imported_target_for_local(
    result: Any,
    local_name: str,
    resolve_import: Callable[[str, str], Optional[str]],
) -> Optional[tuple[str, str]]:
    for imp in getattr(result, "imported_names", ()):
        if imp.get("local") == local_name:
            target_id = resolve_import(str(imp.get("module", "")), result.path)
            if target_id:
                return target_id, str(imp.get("original", "default"))
    return None


def _register_handlers(
    builder: _IndexBuilder,
    def_module_id: str,
    handlers: Mapping[str, int],
    namespace: str,
    table: dict[str, list[VuexHandler]],
) -> None:
    builder.ns_by_module.setdefault(def_module_id, set()).add(namespace)
    for hname, hline in sorted(handlers.items()):
        qualified = f"{namespace}/{hname}" if namespace else hname
        entry = VuexHandler(def_module_id, hname, int(hline), namespace, qualified)
        bucket = table.setdefault(qualified, [])
        if entry not in bucket:
            bucket.append(entry)


def _resolve_handler_ref(
    builder: _IndexBuilder,
    owner_id: str,
    owner_result: Any,
    ref: Mapping[str, Any],
    namespace: str,
    fallback_export: str,
    table: dict[str, list[VuexHandler]],
) -> None:
    kind = ref.get("kind")
    if kind == "inline":
        handlers = ref.get("handlers")
        if isinstance(handlers, Mapping):
            _register_handlers(builder, owner_id, handlers, namespace, table)
        return
    if kind != "ident":
        return
    ident = str(ref.get("name", ""))
    own_objs = (getattr(owner_result, "vuex", None) or {}).get("objects") or {}
    if ident in own_objs:
        _register_handlers(builder, owner_id, own_objs[ident], namespace, table)
        return
    imported = _imported_target_for_local(owner_result, ident, builder.resolve_import)
    if imported is None:
        return
    target_id, orig_export = imported
    target_res = builder.id_to_result.get(target_id)
    t_objs = (getattr(target_res, "vuex", None) or {}).get("objects") or {} if target_res is not None else {}
    handlers = (
        t_objs.get(orig_export)
        or (t_objs.get(fallback_export) if orig_export == "default" else None)
        or t_objs.get("default")
    )
    if isinstance(handlers, Mapping):
        _register_handlers(builder, target_id, handlers, namespace, table)


def _child_namespace(active_ns: str, mod_key: str, sub_spec: Mapping[str, Any]) -> str:
    if not sub_spec.get("namespaced"):
        return active_ns
    return f"{active_ns}/{mod_key}" if active_ns else mod_key


def _walk_module_spec(
    builder: _IndexBuilder,
    owner_id: str,
    owner_result: Any,
    spec: Mapping[str, Any],
    active_ns: str,
) -> None:
    builder.ns_by_module.setdefault(owner_id, set()).add(active_ns)
    if isinstance(spec.get("actions"), Mapping):
        _resolve_handler_ref(builder, owner_id, owner_result, spec["actions"], active_ns, "actions", builder.actions_map)
    if isinstance(spec.get("mutations"), Mapping):
        _resolve_handler_ref(builder, owner_id, owner_result, spec["mutations"], active_ns, "mutations", builder.mutations_map)

    submodules = spec.get("modules")
    if not isinstance(submodules, Mapping):
        return
    for mod_key, mod_entry in sorted(submodules.items()):
        if isinstance(mod_entry, Mapping):
            _walk_submodule_entry(builder, owner_id, owner_result, mod_key, mod_entry, active_ns)


def _walk_submodule_entry(
    builder: _IndexBuilder,
    owner_id: str,
    owner_result: Any,
    mod_key: str,
    mod_entry: Mapping[str, Any],
    active_ns: str,
) -> None:
    mkind = mod_entry.get("kind")
    if mkind == "inline":
        sub_spec = mod_entry.get("module")
        if isinstance(sub_spec, Mapping):
            _walk_module_spec(builder, owner_id, owner_result, sub_spec, _child_namespace(active_ns, mod_key, sub_spec))
        return
    if mkind != "ident":
        return
    imported = _imported_target_for_local(owner_result, str(mod_entry.get("name", "")), builder.resolve_import)
    if imported is None:
        return
    target_id, orig_export = imported
    visit_key = (target_id, orig_export, f"{active_ns}/{mod_key}")
    if visit_key in builder.visited_modules:
        return
    builder.visited_modules.add(visit_key)
    target_res = builder.id_to_result.get(target_id)
    if target_res is None:
        return
    t_vuex = getattr(target_res, "vuex", None) or {}
    t_mods = t_vuex.get("modules") or {}
    sub_spec = t_mods.get(orig_export) or t_mods.get("default")
    if isinstance(sub_spec, Mapping):
        _walk_module_spec(builder, target_id, target_res, sub_spec, _child_namespace(active_ns, mod_key, sub_spec))
        return
    t_objs = t_vuex.get("objects") or {}
    if "actions" in t_objs:
        _register_handlers(builder, target_id, t_objs["actions"], active_ns, builder.actions_map)
    if "mutations" in t_objs:
        _register_handlers(builder, target_id, t_objs["mutations"], active_ns, builder.mutations_map)


def build_vuex_store_index(
    id_to_result: Mapping[str, Any],
    resolve_import: Callable[[str, str], Optional[str]],
) -> Optional[VuexStoreIndex]:
    """Trace every `createStore` / `new Vuex.Store` root to build the static namespace->handler index."""
    if not any((getattr(res, "vuex", None) or {}).get("stores") for res in id_to_result.values()):
        return None
    builder = _IndexBuilder(id_to_result=id_to_result, resolve_import=resolve_import)
    for node_id, result in sorted(id_to_result.items()):
        for store_spec in (getattr(result, "vuex", None) or {}).get("stores") or ():
            if isinstance(store_spec, Mapping):
                _walk_module_spec(builder, node_id, result, store_spec, "")
    if not builder.actions_map and not builder.mutations_map:
        return None
    return VuexStoreIndex(
        actions={k: tuple(v) for k, v in builder.actions_map.items()},
        mutations={k: tuple(v) for k, v in builder.mutations_map.items()},
        module_namespaces={k: frozenset(v) for k, v in builder.ns_by_module.items()},
    )


def _resolve_vuex_call_site(
    caller_id: str,
    site: Mapping[str, Any],
    store_index: VuexStoreIndex,
) -> tuple[VuexHandler, ...]:
    target = site.get("target")
    if not isinstance(target, str) or not target:
        return ()
    table = store_index.actions if site.get("kind") == "dispatch" else store_index.mutations
    caller_namespaces = store_index.module_namespaces.get(caller_id, frozenset())
    if not site.get("root") and caller_namespaces and "/" not in target:
        matched: list[VuexHandler] = []
        for ns in sorted(caller_namespaces):
            qualified = f"{ns}/{target}" if ns else target
            for handler in table.get(qualified, ()):
                if handler not in matched:
                    matched.append(handler)
        return tuple(matched)
    return table.get(target, ())


def vuex_uses_for_modules(
    id_to_result: Mapping[str, Any],
    resolve_import: Callable[[str, str], Optional[str]],
    target_node_ids: Optional[Sequence[str]] = None,
) -> dict[str, list[tuple[int, int, str, str, str]]]:
    """Compute `(line, col, def_module_id, handler_name, 'dispatch'|'commit')` for selected modules."""
    store_index = build_vuex_store_index(id_to_result, resolve_import)
    if store_index is None:
        return {}
    chosen = list(target_node_ids) if target_node_ids is not None else sorted(id_to_result.keys())
    out: dict[str, list[tuple[int, int, str, str, str]]] = {}
    for caller_id in chosen:
        calls = (getattr(id_to_result.get(caller_id), "vuex", None) or {}).get("calls") or ()
        sites = [
            (int(site["line"]), int(site["col"]), h.module_id, h.name, "dispatch" if site.get("kind") == "dispatch" else "commit")
            for site in calls
            for h in _resolve_vuex_call_site(caller_id, site, store_index)
        ]
        if sites:
            out[caller_id] = sites
    return out


def _record_unresolved_vuex(id_to_result: Mapping[str, Any], node_by_id: Mapping[str, dict]) -> None:
    for caller_id, res in sorted(id_to_result.items()):
        calls = (getattr(res, "vuex", None) or {}).get("calls") or ()
        unresolved = [
            {"kind": str(s.get("kind", "dispatch")), "line": int(s.get("line", 0)), "col": int(s.get("col", 1)), "expr": str(s.get("expr", ""))}
            for s in calls
            if s.get("target") is None
        ]
        if unresolved and caller_id in node_by_id:
            node_by_id[caller_id]["vuex_unresolved"] = unresolved


def _ensure_handler_entities(store_index: VuexStoreIndex, node_by_id: Mapping[str, dict]) -> None:
    for table in (store_index.actions, store_index.mutations):
        for handlers in table.values():
            for handler in handlers:
                _add_handler_entity(node_by_id.get(handler.module_id), handler)


def _add_handler_entity(def_node: Optional[dict], handler: VuexHandler) -> None:
    if def_node is None:
        return
    existing = list(def_node.get("entities", []))
    if any(ent.get("name") == handler.name for ent in existing):
        return
    existing.append({"name": handler.name, "kind": "function", "line": handler.line})
    existing.sort(key=lambda ent: (int(ent.get("line", 0)), str(ent.get("name", ""))))
    def_node["entities"] = existing


def _enrich_caller_module(
    caller_id: str,
    calls: Sequence[Mapping[str, Any]],
    caller_node: Optional[dict],
    store_index: VuexStoreIndex,
    include_uses: bool,
) -> list[dict]:
    local_entities = {str(e.get("name", "")) for e in ((caller_node or {}).get("entities") or ()) if e.get("name")}
    grouped: dict[tuple[str, str, str], tuple[set[int], set[str]]] = {}
    use_sites: list[tuple[int, int, str, str, str]] = []

    for site in calls:
        handlers = _resolve_vuex_call_site(caller_id, site, store_index)
        if not handlers:
            continue
        way = "dispatches" if site.get("kind") == "dispatch" else "commits"
        use_kind = "dispatch" if way == "dispatches" else "commit"
        enc = str(site.get("enclosing") or "")
        src_ref = f"{caller_id}::{enc}" if enc and enc in local_entities else caller_id
        ln, cl = int(site["line"]), int(site["col"])
        for h in handlers:
            lset, nset = grouped.setdefault((src_ref, f"{h.module_id}::{h.name}", way), (set(), set()))
            lset.add(ln)
            nset.add(h.qualified)
            use_sites.append((ln, cl, h.module_id, h.name, use_kind))

    if include_uses and use_sites and caller_node is not None:
        _merge_node_uses(caller_node, use_sites)

    return [
        {
            "source": src_ref,
            "target": tgt_ref,
            "type": "CALLS",
            "from_lines": sorted(lset),
            "vuex": way,
            "names": [[way, "", sorted(nset)[:3], len(nset)]],
        }
        for (src_ref, tgt_ref, way), (lset, nset) in sorted(grouped.items())
    ]


def _merge_node_uses(caller_node: dict, use_sites: Sequence[tuple[int, int, str, str, str]]) -> None:
    existing = list(caller_node.get("uses", []))
    seen = {(u[0], u[1], u[2], u[3], u[4]) for u in existing}
    for item in sorted(use_sites):
        if item not in seen:
            seen.add(item)
            existing.append(item)
    existing.sort()
    caller_node["uses"] = existing


def enrich_with_vuex(
    id_to_result: Mapping[str, Any],
    resolve_import: Callable[[str, str], Optional[str]],
    nodes: list[dict],
    _edges: list[dict],
    include_uses: bool = True,
) -> list[dict]:
    """Add Vuex handler entities, CALLS edges (`:dispatches`/`:commits`), uses, and unresolved facts."""
    node_by_id = {node["id"]: node for node in nodes}
    _record_unresolved_vuex(id_to_result, node_by_id)
    store_index = build_vuex_store_index(id_to_result, resolve_import)
    if store_index is None:
        return []
    _ensure_handler_entities(store_index, node_by_id)

    added: list[dict] = []
    for caller_id, res in sorted(id_to_result.items()):
        calls = (getattr(res, "vuex", None) or {}).get("calls") or ()
        if calls:
            added.extend(_enrich_caller_module(caller_id, calls, node_by_id.get(caller_id), store_index, include_uses))
    return added
