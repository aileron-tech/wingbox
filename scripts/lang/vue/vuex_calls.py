"""Per-file static Vuex `dispatch`, `commit`, `mapActions`, and `mapMutations` call extractor."""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Mapping, Optional, Sequence

if TYPE_CHECKING:
    from tree_sitter import Node

from ..typescript.parser import _node_text
from .ast_utils import (
    call_args,
    call_callee_name,
    collect_const_strings,
    prop_key_name,
    resolve_string_or_const,
    unwrap_expr,
)
from .vuex_defs import VuexFileState, register_exported_object, scan_top_statement

_VUEX_TOKENS: tuple[str, ...] = (
    "createStore", "Vuex", "Store", "namespaced", "actions", "mutations",
    "$store", "dispatch", "commit", "mapActions", "mapMutations", "createNamespacedHelpers",
)
_STORE_RECEIVERS: frozenset[str] = frozenset({"$store", "store", "$root.$store"})


@dataclass(frozen=True)
class _WalkScope:
    enclosing: str = ""
    bare_fns: frozenset[str] = frozenset()
    ctx_vars: frozenset[str] = frozenset()
    in_actions: bool = False


def _has_root_true(options_node: "Node | None") -> bool:
    opts = unwrap_expr(options_node)
    if opts is None or opts.type != "object":
        return False
    for child in opts.named_children:
        if child.type == "pair" and prop_key_name(child) == "root":
            if _node_text(unwrap_expr(child.child_by_field_name("value"))).strip() == "true":
                return True
    return False


def _first_param_vuex_bindings(fn_node: "Node") -> tuple[frozenset[str], Optional[str]]:
    params = fn_node.child_by_field_name("parameters")
    if params is None:
        single = fn_node.child_by_field_name("parameter")
        return (frozenset(), _node_text(single)) if single is not None and single.type == "identifier" else (frozenset(), None)
    first = next((c for c in params.named_children if c.type != "comment"), None)
    if first is None:
        return frozenset(), None
    pat = first.child_by_field_name("pattern") if first.type in ("required_parameter", "optional_parameter") else first
    if pat is None:
        return frozenset(), None
    if pat.type == "object_pattern":
        return _destructured_dispatch_commit(pat), None
    if pat.type == "identifier" and _node_text(pat) in ("context", "ctx", "store", "vuexContext"):
        return frozenset(), _node_text(pat)
    return frozenset(), None


def _destructured_dispatch_commit(pattern: "Node") -> frozenset[str]:
    names: set[str] = set()
    for prop in pattern.named_children:
        if prop.type == "shorthand_property_identifier_pattern":
            pname = _node_text(prop)
            if pname in ("dispatch", "commit"):
                names.add(pname)
        elif prop.type == "pair_pattern":
            k, v = prop.child_by_field_name("key"), prop.child_by_field_name("value")
            if k is not None and v is not None and _node_text(k) in ("dispatch", "commit") and v.type == "identifier":
                names.add(_node_text(v))
    return frozenset(names)


def _advance_scope(node: "Node", scope: _WalkScope, state: VuexFileState) -> _WalkScope:
    if node.type == "variable_declarator":
        return _scope_for_declarator(node, scope)
    if node.type == "export_statement" and any(c.type == "default" for c in node.children):
        if any((unwrap_expr(c) is not None and unwrap_expr(c).type == "object") for c in node.named_children):
            return _WalkScope(scope.enclosing, scope.bare_fns, scope.ctx_vars, True)
    if node.type == "pair":
        return _scope_for_pair(node, scope, state)
    if node.type == "method_definition":
        return _scope_for_method(node, scope, state)
    if node.type == "function_declaration":
        fname = node.child_by_field_name("name")
        if fname is not None:
            return _WalkScope(_node_text(fname), scope.bare_fns, scope.ctx_vars, scope.in_actions)
    return scope


def _scope_for_declarator(node: "Node", scope: _WalkScope) -> _WalkScope:
    n_node = node.child_by_field_name("name")
    v_node = unwrap_expr(node.child_by_field_name("value"))
    if n_node is None or n_node.type != "identifier" or v_node is None:
        return scope
    v_ident = _node_text(n_node)
    if v_ident == "actions" and v_node.type == "object":
        return _WalkScope(scope.enclosing, scope.bare_fns, scope.ctx_vars, True)
    if v_node.type == "call_expression" and call_callee_name(v_node) in ("useStore", "vuex.useStore"):
        return _WalkScope(scope.enclosing, scope.bare_fns, scope.ctx_vars | {v_ident}, scope.in_actions)
    return scope


def _scope_for_pair(node: "Node", scope: _WalkScope, state: VuexFileState) -> _WalkScope:
    pkey = prop_key_name(node, state.const_strings)
    pval = unwrap_expr(node.child_by_field_name("value"))
    if pkey == "actions" and pval is not None and pval.type == "object":
        return _WalkScope(scope.enclosing, scope.bare_fns, scope.ctx_vars, True)
    if pkey and pval is not None and pval.type in ("arrow_function", "function_expression", "function"):
        bare, ctx = _first_param_vuex_bindings(pval) if scope.in_actions else (frozenset(), None)
        next_ctx = (scope.ctx_vars | {ctx}) if ctx else scope.ctx_vars
        return _WalkScope(pkey, scope.bare_fns | bare, next_ctx, scope.in_actions)
    return scope


def _scope_for_method(node: "Node", scope: _WalkScope, state: VuexFileState) -> _WalkScope:
    mname = prop_key_name(node, state.const_strings) or scope.enclosing
    if not scope.in_actions:
        return _WalkScope(mname, scope.bare_fns, scope.ctx_vars, scope.in_actions)
    bare, ctx = _first_param_vuex_bindings(node)
    next_ctx = (scope.ctx_vars | {ctx}) if ctx else scope.ctx_vars
    return _WalkScope(mname, scope.bare_fns | bare, next_ctx, scope.in_actions)


def _walk_calls(node: "Node", scope: _WalkScope, state: VuexFileState) -> None:
    next_scope = _advance_scope(node, scope, state)
    if node.type == "call_expression":
        _inspect_call(node, next_scope, state)
    for child in node.named_children:
        _walk_calls(child, next_scope, state)


def _inspect_call(call_node: "Node", scope: _WalkScope, state: VuexFileState) -> None:
    fn = unwrap_expr(call_node.child_by_field_name("function"))
    args = call_args(call_node)
    if fn is None or not args:
        return
    if fn.type == "identifier":
        _inspect_ident_call(fn, args, scope, state)
    elif fn.type == "member_expression":
        _inspect_member_call(fn, args, scope, state)


def _inspect_ident_call(fn: "Node", args: Sequence["Node"], scope: _WalkScope, state: VuexFileState) -> None:
    fn_name = _node_text(fn)
    if fn_name in ("mapActions", "mapMutations") or fn_name in state.namespaced_helpers:
        helper_ns, helper_kind = state.namespaced_helpers.get(fn_name, ("", fn_name))
        _record_mapper_call("dispatch" if helper_kind == "mapActions" else "commit", helper_ns, args, scope.enclosing, state)
    elif fn_name in ("dispatch", "commit") and fn_name in scope.bare_fns:
        _record_direct_vuex_call(fn_name, fn, args, scope.enclosing, state)


def _is_vuex_store_receiver(obj_txt: str, scope: _WalkScope, state: VuexFileState) -> bool:
    if obj_txt in _STORE_RECEIVERS or obj_txt.endswith(".$store"):
        return True
    return obj_txt in state.local_store_vars or obj_txt in scope.ctx_vars


def _inspect_member_call(fn: "Node", args: Sequence["Node"], scope: _WalkScope, state: VuexFileState) -> None:
    prop = fn.child_by_field_name("property")
    prop_name = _node_text(prop)
    if prop_name not in ("dispatch", "commit"):
        return
    obj_txt = _node_text(unwrap_expr(fn.child_by_field_name("object"))).strip()
    if _is_vuex_store_receiver(obj_txt, scope, state):
        _record_direct_vuex_call(prop_name, prop or fn, args, scope.enclosing, state)


def _record_direct_vuex_call(
    vuex_kind: str,
    site_node: "Node",
    args: Sequence["Node"],
    enclosing: str,
    state: VuexFileState,
) -> None:
    first = args[0]
    target_str, pos_node, is_root = _parse_dispatch_args(first, args, site_node, state.const_strings)
    line, col = pos_node.start_point[0] + 1, pos_node.start_point[1] + 1
    if target_str is not None:
        state.calls.append({"kind": vuex_kind, "target": target_str, "root": is_root, "enclosing": enclosing, "line": line, "col": col})
    else:
        state.calls.append(
            {"kind": vuex_kind, "target": None, "expr": _node_text(first).strip()[:120], "root": is_root, "enclosing": enclosing, "line": line, "col": col}
        )


def _parse_dispatch_args(
    first: "Node",
    args: Sequence["Node"],
    fallback_pos: "Node",
    const_strings: Mapping[str, str],
) -> tuple[Optional[str], "Node", bool]:
    if first.type == "object":
        target_str: Optional[str] = None
        pos_node = fallback_pos
        for pair in first.named_children:
            if pair.type == "pair" and prop_key_name(pair, const_strings) == "type":
                target_str, found = resolve_string_or_const(pair.child_by_field_name("value"), const_strings)
                pos_node = found or pos_node
        return target_str, pos_node, (len(args) >= 2 and _has_root_true(args[1]))

    target_str, found = resolve_string_or_const(first, const_strings)
    root_idx = 2 if len(args) >= 3 else (1 if len(args) == 2 else -1)
    is_root = root_idx >= 0 and _has_root_true(args[root_idx])
    return target_str, (found or fallback_pos), is_root


def _record_mapper_call(
    vuex_kind: str,
    preset_ns: str,
    args: Sequence["Node"],
    enclosing: str,
    state: VuexFileState,
) -> None:
    ns = preset_ns
    items_arg: Optional["Node"] = args[0] if len(args) == 1 else None
    if len(args) >= 2:
        ns_lit, _ = resolve_string_or_const(args[0], state.const_strings)
        if ns_lit is None:
            return
        ns = f"{ns}/{ns_lit.strip('/')}".strip("/") if ns else ns_lit.strip("/")
        items_arg = args[1]
    if items_arg is None:
        return
    if items_arg.type == "array":
        for elem in items_arg.named_children:
            _emit_mapped_target(vuex_kind, ns, elem, elem, enclosing, state)
    elif items_arg.type == "object":
        for pair in items_arg.named_children:
            if pair.type == "pair":
                _emit_mapped_target(vuex_kind, ns, pair.child_by_field_name("value"), pair, enclosing, state)


def _emit_mapped_target(
    vuex_kind: str,
    ns: str,
    expr_node: "Node | None",
    fallback_node: "Node",
    enclosing: str,
    state: VuexFileState,
) -> None:
    val, pos = resolve_string_or_const(expr_node, state.const_strings)
    if val is None:
        return
    p = pos or fallback_node
    full = f"{ns}/{val}" if ns and "/" not in val else val
    state.calls.append(
        {"kind": vuex_kind, "target": full, "root": True, "enclosing": enclosing, "line": p.start_point[0] + 1, "col": p.start_point[1] + 1}
    )


def extract_vuex_file_facts(root: "Node", content: str) -> dict[str, Any]:
    """Extract JSON-serializable Vuex store definitions, module exports, and dispatch/commit sites."""
    if not any(token in content for token in _VUEX_TOKENS):
        return {}
    state = VuexFileState(const_strings=collect_const_strings(root))
    for stmt in root.named_children:
        scan_top_statement(stmt, state)
    for exp_name, local_name in state.named_exports:
        if local_name in state.local_objects:
            register_exported_object(exp_name, state.local_objects[local_name], state)
    _walk_calls(root, _WalkScope(), state)

    payload: dict[str, Any] = {}
    if state.store_roots:
        payload["stores"] = state.store_roots
    if state.exported_modules:
        payload["modules"] = state.exported_modules
    if state.exported_objects:
        payload["objects"] = state.exported_objects
    if state.calls:
        payload["calls"] = state.calls
    return payload
