"""Vuex top-level store, module, and exported handler object AST extractors."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Mapping, Optional

if TYPE_CHECKING:
    from tree_sitter import Node

from ..typescript.parser import _node_text
from .ast_utils import (
    call_args,
    call_callee_name,
    prop_key_name,
    resolve_string_or_const,
    unwrap_expr,
)


@dataclass
class VuexFileState:
    const_strings: dict[str, str]
    local_objects: dict[str, "Node"] = field(default_factory=dict)
    store_roots: list[dict[str, Any]] = field(default_factory=list)
    exported_objects: dict[str, dict[str, int]] = field(default_factory=dict)
    exported_modules: dict[str, dict[str, Any]] = field(default_factory=dict)
    local_store_vars: set[str] = field(default_factory=set)
    namespaced_helpers: dict[str, tuple[str, str]] = field(default_factory=dict)
    named_exports: list[tuple[str, str]] = field(default_factory=list)
    calls: list[dict[str, Any]] = field(default_factory=list)


def extract_handler_map(obj_node: "Node", const_strings: Mapping[str, str]) -> dict[str, int]:
    """Extract `{handlerName: 1_based_line}` from an actions or mutations object literal."""
    handlers: dict[str, int] = {}
    for child in obj_node.named_children:
        name = _handler_entry_name(child, const_strings)
        if name:
            handlers[name] = child.start_point[0] + 1
    return handlers


def _handler_entry_name(child: "Node", const_strings: Mapping[str, str]) -> Optional[str]:
    if child.type in ("method_definition", "shorthand_property_identifier"):
        return prop_key_name(child, const_strings)
    if child.type != "pair":
        return None
    val = unwrap_expr(child.child_by_field_name("value"))
    if val is not None and val.type in ("arrow_function", "function_expression", "function", "identifier"):
        return prop_key_name(child, const_strings)
    return None


def _extract_handler_ref(
    val_node: "Node | None",
    local_objects: Mapping[str, "Node"],
    const_strings: Mapping[str, str],
) -> Optional[dict[str, Any]]:
    val = unwrap_expr(val_node)
    if val is None:
        return None
    if val.type == "object":
        return {"kind": "inline", "handlers": extract_handler_map(val, const_strings)}
    if val.type in ("identifier", "shorthand_property_identifier"):
        ident = _node_text(val)
        if ident in local_objects:
            return {"kind": "inline", "handlers": extract_handler_map(local_objects[ident], const_strings)}
        return {"kind": "ident", "name": ident}
    return None


def extract_vuex_module_spec(
    obj_node: "Node",
    local_objects: Mapping[str, "Node"],
    const_strings: Mapping[str, str],
    depth: int = 0,
) -> dict[str, Any]:
    """Parse `{ namespaced, actions, mutations, modules }` from a Vuex store or module object."""
    if depth > 6:
        return {}
    spec: dict[str, Any] = {"namespaced": False}
    for child in obj_node.named_children:
        _apply_module_prop(child, spec, local_objects, const_strings, depth)
    return spec


def _apply_module_prop(
    child: "Node",
    spec: dict[str, Any],
    local_objects: Mapping[str, "Node"],
    const_strings: Mapping[str, str],
    depth: int,
) -> None:
    if child.type == "shorthand_property_identifier":
        key = _node_text(child)
        if key in ("actions", "mutations"):
            ref = _extract_handler_ref(child, local_objects, const_strings)
            if ref is not None:
                spec[key] = ref
        return
    if child.type != "pair":
        return
    key = prop_key_name(child, const_strings)
    val = unwrap_expr(child.child_by_field_name("value"))
    if not key or val is None:
        return
    if key == "namespaced":
        spec["namespaced"] = _node_text(val).strip() == "true"
    elif key in ("actions", "mutations"):
        ref = _extract_handler_ref(val, local_objects, const_strings)
        if ref is not None:
            spec[key] = ref
    elif key == "modules":
        mods = _read_submodules_map(val, local_objects, const_strings, depth)
        if mods:
            spec["modules"] = mods


def _read_submodules_map(
    val: "Node",
    local_objects: Mapping[str, "Node"],
    const_strings: Mapping[str, str],
    depth: int,
) -> dict[str, dict[str, Any]]:
    mod_obj = local_objects.get(_node_text(val)) if val.type == "identifier" else val
    if mod_obj is None or mod_obj.type != "object":
        return {}
    modules_map: dict[str, dict[str, Any]] = {}
    for mchild in mod_obj.named_children:
        entry = _submodule_entry(mchild, local_objects, const_strings, depth)
        if entry is not None:
            modules_map[entry[0]] = entry[1]
    return modules_map


def _submodule_entry(
    mchild: "Node",
    local_objects: Mapping[str, "Node"],
    const_strings: Mapping[str, str],
    depth: int,
) -> Optional[tuple[str, dict[str, Any]]]:
    if mchild.type == "shorthand_property_identifier":
        mname = _node_text(mchild)
        if not mname:
            return None
        if mname in local_objects:
            sub = extract_vuex_module_spec(local_objects[mname], local_objects, const_strings, depth + 1)
            return mname, {"kind": "inline", "module": sub}
        return mname, {"kind": "ident", "name": mname}
    if mchild.type != "pair":
        return None
    mname = prop_key_name(mchild, const_strings)
    mval = unwrap_expr(mchild.child_by_field_name("value"))
    if not mname or mval is None:
        return None
    if mval.type == "object":
        return mname, {"kind": "inline", "module": extract_vuex_module_spec(mval, local_objects, const_strings, depth + 1)}
    if mval.type == "identifier":
        ident = _node_text(mval)
        if ident in local_objects:
            sub = extract_vuex_module_spec(local_objects[ident], local_objects, const_strings, depth + 1)
            return mname, {"kind": "inline", "module": sub}
        return mname, {"kind": "ident", "name": ident}
    return None


def _store_creation_object(node: "Node | None") -> Optional["Node"]:
    target = unwrap_expr(node)
    if target is None:
        return None
    if target.type == "call_expression" and call_callee_name(target) in ("createStore", "Vuex.createStore"):
        args = call_args(target)
        return args[0] if args and args[0].type == "object" else None
    if target.type == "new_expression":
        ctor = _node_text(unwrap_expr(target.child_by_field_name("constructor"))).strip()
        if ctor in ("Vuex.Store", "Store"):
            args_node = target.child_by_field_name("arguments")
            first = next((unwrap_expr(c) for c in args_node.named_children if c.type != "comment"), None) if args_node else None
            return first if first is not None and first.type == "object" else None
    return None


def register_exported_object(name: str, obj_node: "Node", state: VuexFileState) -> None:
    handlers = extract_handler_map(obj_node, state.const_strings)
    if handlers:
        state.exported_objects[name] = handlers
    mod_spec = extract_vuex_module_spec(obj_node, state.local_objects, state.const_strings)
    if mod_spec.get("namespaced") or "actions" in mod_spec or "mutations" in mod_spec or "modules" in mod_spec:
        state.exported_modules[name] = mod_spec


def scan_top_statement(stmt: "Node", state: VuexFileState) -> None:
    is_export = stmt.type == "export_statement"
    is_default = is_export and any(c.type == "default" for c in stmt.children)
    target = _unwrap_export_target(stmt, state) if is_export else stmt

    if target.type in ("lexical_declaration", "variable_declaration"):
        _scan_top_declarators(target, is_export, state)
    store_direct = _store_creation_object(target)
    if store_direct is not None:
        state.store_roots.append(extract_vuex_module_spec(store_direct, state.local_objects, state.const_strings))
    elif is_default:
        def_obj = target if target.type == "object" else state.local_objects.get(_node_text(target)) if target.type == "identifier" else None
        if def_obj is not None:
            register_exported_object("default", def_obj, state)


def _unwrap_export_target(stmt: "Node", state: VuexFileState) -> "Node":
    for child in stmt.children:
        if child.type == "export_clause":
            _collect_export_specifiers(child, state)
            continue
        if child.type not in ("export", "default", "comment", "decorator", "{", "}", ",", ";"):
            return child
    return stmt


def _collect_export_specifiers(clause: "Node", state: VuexFileState) -> None:
    for spec in clause.named_children:
        if spec.type != "export_specifier":
            continue
        orig_n = spec.child_by_field_name("name")
        alias_n = spec.child_by_field_name("alias")
        if orig_n is not None:
            orig_s = _node_text(orig_n)
            state.named_exports.append((_node_text(alias_n) if alias_n is not None else orig_s, orig_s))


def _scan_top_declarators(decl_list: "Node", is_export: bool, state: VuexFileState) -> None:
    for decl in decl_list.named_children:
        if decl.type != "variable_declarator":
            continue
        name_node = decl.child_by_field_name("name")
        val_node = unwrap_expr(decl.child_by_field_name("value"))
        if name_node is None or val_node is None:
            continue
        if name_node.type == "identifier":
            _scan_ident_declarator(_node_text(name_node), val_node, is_export, state)
        elif name_node.type == "object_pattern" and val_node.type == "call_expression":
            _scan_namespaced_helpers(name_node, val_node, state)


def _scan_ident_declarator(vname: str, val_node: "Node", is_export: bool, state: VuexFileState) -> None:
    store_obj = _store_creation_object(val_node)
    if store_obj is not None:
        state.local_store_vars.add(vname)
        state.store_roots.append(extract_vuex_module_spec(store_obj, state.local_objects, state.const_strings))
    elif val_node.type == "call_expression" and call_callee_name(val_node) in ("useStore", "vuex.useStore"):
        state.local_store_vars.add(vname)
    elif val_node.type == "object":
        state.local_objects[vname] = val_node
        if is_export:
            register_exported_object(vname, val_node, state)


def _scan_namespaced_helpers(pattern: "Node", call_node: "Node", state: VuexFileState) -> None:
    if call_callee_name(call_node) != "createNamespacedHelpers":
        return
    args = call_args(call_node)
    ns_val, _ = resolve_string_or_const(args[0], state.const_strings) if args else (None, None)
    if not ns_val:
        return
    clean_ns = ns_val.strip("/")
    for prop in pattern.named_children:
        if prop.type == "shorthand_property_identifier_pattern":
            hname = _node_text(prop)
            if hname in ("mapActions", "mapMutations"):
                state.namespaced_helpers[hname] = (clean_ns, hname)
        elif prop.type == "pair_pattern":
            k, v = prop.child_by_field_name("key"), prop.child_by_field_name("value")
            if k is not None and v is not None and _node_text(k) in ("mapActions", "mapMutations") and v.type == "identifier":
                state.namespaced_helpers[_node_text(v)] = (clean_ns, _node_text(k))
