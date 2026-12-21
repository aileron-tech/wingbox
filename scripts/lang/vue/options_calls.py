"""Vue Options API component, method span, registration, and local `this.<method>()` call extractor."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Mapping, Optional

if TYPE_CHECKING:
    from tree_sitter import Node

from ..interface import Entity, EntityPayload, UsePayload
from ..typescript.parser import _node_text
from .ast_utils import call_args, call_callee_name, prop_key_name, string_literal, unwrap_expr

_COMPONENT_HOOK_KEYS: frozenset[str] = frozenset(
    {
        "data", "beforeCreate", "created", "beforeMount", "mounted",
        "beforeUpdate", "updated", "activated", "deactivated",
        "beforeDestroy", "destroyed", "beforeUnmount", "unmounted",
        "errorCaptured", "render",
    }
)
_BOUND_FN_TYPES: frozenset[str] = frozenset({"function_expression", "function", "generator_function"})
_REBOUND_THIS_NODES: frozenset[str] = _BOUND_FN_TYPES | frozenset(
    {
        "function_declaration", "generator_function_declaration",
        "method_definition", "class_declaration", "class", "abstract_class_declaration",
    }
)


@dataclass
class OptionsApiFacts:
    entities: list[EntityPayload] = field(default_factory=list)
    registrations: dict[str, tuple[str, int, int]] = field(default_factory=dict)
    local_uses: list[UsePayload] = field(default_factory=list)
    local_calls: list[tuple[str, str, int]] = field(default_factory=list)
    resolved_this_sites: set[tuple[str, int, int]] = field(default_factory=set)


def node_end_line(node: "Node") -> int:
    """1-based inclusive end line of a tree-sitter AST node."""
    row, col = node.end_point
    return row if (col == 0 and row > node.start_point[0]) else row + 1


def _options_from_expr(expr: "Node | None", local_objects: Mapping[str, "Node"]) -> Optional["Node"]:
    e = unwrap_expr(expr)
    if e is None:
        return None
    if e.type == "object":
        return e
    if e.type == "identifier" and _node_text(e) in local_objects:
        return local_objects[_node_text(e)]
    if e.type == "call_expression" and call_callee_name(e) in ("defineComponent", "Vue.extend"):
        args = call_args(e)
        if args and args[0].type == "object":
            return args[0]
    return None


def _find_options_object(root: "Node") -> tuple[Optional["Node"], int]:
    local_objects: dict[str, "Node"] = {}
    for stmt in root.named_children:
        if stmt.type in ("lexical_declaration", "variable_declaration"):
            _collect_local_options_vars(stmt, local_objects)
        elif stmt.type == "export_statement" and any(c.type == "default" for c in stmt.children):
            found = _default_export_options(stmt, local_objects)
            if found is not None:
                return found, stmt.start_point[0] + 1
    return None, 0


def _collect_local_options_vars(stmt: "Node", local_objects: dict[str, "Node"]) -> None:
    for decl in stmt.named_children:
        if decl.type != "variable_declarator":
            continue
        n_node = decl.child_by_field_name("name")
        v_node = _options_from_expr(decl.child_by_field_name("value"), local_objects)
        if n_node is not None and n_node.type == "identifier" and v_node is not None:
            local_objects[_node_text(n_node)] = v_node


def _default_export_options(stmt: "Node", local_objects: Mapping[str, "Node"]) -> Optional["Node"]:
    for child in stmt.named_children:
        if child.type != "comment":
            found = _options_from_expr(child, local_objects)
            if found is not None:
                return found
    return None


def _static_member_key(item: "Node") -> str:
    key_node = item.child_by_field_name("key") or item.child_by_field_name("name")
    if key_node is None:
        return ""
    lit = string_literal(key_node)
    if lit is not None:
        return lit
    if key_node.type in ("property_identifier", "identifier"):
        return _node_text(key_node)
    if key_node.type == "computed_property_name" and key_node.named_children:
        inner_lit = string_literal(unwrap_expr(key_node.named_children[0]))
        return inner_lit or ""
    return ""


def _collect_component_registrations(val_node: "Node") -> dict[str, tuple[str, int, int]]:
    regs: dict[str, tuple[str, int, int]] = {}
    for c_item in val_node.named_children:
        if c_item.type == "shorthand_property_identifier":
            ident = _node_text(c_item)
            if ident:
                regs[ident] = (ident, c_item.start_point[0] + 1, c_item.start_point[1] + 1)
        elif c_item.type == "pair":
            reg_tag = prop_key_name(c_item)
            cv = unwrap_expr(c_item.child_by_field_name("value"))
            if reg_tag and cv is not None and cv.type == "identifier":
                ident = _node_text(cv)
                if ident:
                    regs[reg_tag] = (ident, cv.start_point[0] + 1, cv.start_point[1] + 1)
    return regs


def _collect_options_methods(
    val_node: "Node", max_end_line: int,
) -> tuple[list[str], list[EntityPayload], list[tuple[str, "Node"]]]:
    names: list[str] = []
    entities: list[EntityPayload] = []
    bound_bodies: list[tuple[str, "Node"]] = []
    for m_item in val_node.named_children:
        mname, body, this_bound = _inspect_method_entry(m_item)
        if not mname:
            continue
        start_ln = m_item.start_point[0] + 1
        end_ln = max(start_ln, min(max_end_line, node_end_line(m_item)))
        names.append(mname)
        entities.append({"name": mname, "kind": "function", "line": start_ln, "end_line": end_ln})
        if this_bound and body is not None:
            bound_bodies.append((mname, body))
    return names, entities, bound_bodies


def _inspect_method_entry(m_item: "Node") -> tuple[str, Optional["Node"], bool]:
    if m_item.type == "method_definition":
        mname = _static_member_key(m_item)
        return mname, m_item.child_by_field_name("body"), bool(mname)
    if m_item.type == "pair":
        mname = _static_member_key(m_item)
        mv = unwrap_expr(m_item.child_by_field_name("value"))
        if mname and mv is not None:
            if mv.type in _BOUND_FN_TYPES:
                return mname, mv.child_by_field_name("body"), True
            if mv.type == "arrow_function":
                return mname, mv.child_by_field_name("body"), False
    return "", None, False


def _collect_auxiliary_bound_bodies(
    key: str, pair_node: "Node", val_node: "Node | None", comp_name: str,
) -> list[tuple[str, "Node"]]:
    if key in _COMPONENT_HOOK_KEYS:
        body = _bound_body_from_member(pair_node, val_node)
        return [(comp_name, body)] if body is not None else []
    if key in ("computed", "watch") and val_node is not None and val_node.type == "object":
        return _collect_object_hook_bodies(val_node, comp_name)
    return []


def _bound_body_from_member(member: "Node", val_node: "Node | None") -> Optional["Node"]:
    if member.type == "method_definition":
        return member.child_by_field_name("body")
    if val_node is not None and val_node.type in _BOUND_FN_TYPES:
        return val_node.child_by_field_name("body")
    return None


def _collect_object_hook_bodies(obj_node: "Node", comp_name: str) -> list[tuple[str, "Node"]]:
    bodies: list[tuple[str, "Node"]] = []
    for item in obj_node.named_children:
        if item.type == "method_definition":
            body = item.child_by_field_name("body")
            if body is not None:
                bodies.append((comp_name, body))
        elif item.type == "pair":
            iv = unwrap_expr(item.child_by_field_name("value"))
            if iv is not None and iv.type in _BOUND_FN_TYPES:
                body = iv.child_by_field_name("body")
                if body is not None:
                    bodies.append((comp_name, body))
            elif iv is not None and iv.type == "object":
                bodies.extend(_collect_nested_accessor_bodies(iv, comp_name))
    return bodies


def _collect_nested_accessor_bodies(inner_obj: "Node", comp_name: str) -> list[tuple[str, "Node"]]:
    found: list[tuple[str, "Node"]] = []
    for sub in inner_obj.named_children:
        skey = _static_member_key(sub)
        if skey not in ("get", "set", "handler"):
            continue
        sv = unwrap_expr(sub.child_by_field_name("value")) if sub.type == "pair" else None
        body = _bound_body_from_member(sub, sv)
        if body is not None:
            found.append((comp_name, body))
    return found


def _scan_this_method_calls(
    body_node: "Node",
    caller_name: str,
    static_methods: frozenset[str],
    facts: OptionsApiFacts,
) -> None:
    todo = list(reversed(body_node.named_children))
    while todo:
        cur = todo.pop()
        if cur.type in _REBOUND_THIS_NODES:
            continue
        if cur.type == "call_expression":
            _record_if_this_call(cur, caller_name, static_methods, facts)
        todo.extend(reversed(cur.named_children))


def _record_if_this_call(
    call_node: "Node",
    caller_name: str,
    static_methods: frozenset[str],
    facts: OptionsApiFacts,
) -> None:
    fn = unwrap_expr(call_node.child_by_field_name("function"))
    if fn is None or fn.type != "member_expression":
        return
    obj = unwrap_expr(fn.child_by_field_name("object"))
    prop = fn.child_by_field_name("property")
    if obj is None or obj.type != "this" or prop is None or prop.type != "property_identifier":
        return
    callee = _node_text(prop)
    if callee not in static_methods:
        return
    ln = prop.start_point[0] + 1
    col = prop.start_point[1] + 1
    facts.local_uses.append({"path": [callee], "at": [[ln, col]], "kind": "call"})
    facts.local_calls.append((caller_name, callee, ln))
    facts.resolved_this_sites.add((callee, ln, col))


@dataclass
class _OptionsScanAcc:
    comp_name: str
    comp_line: int
    method_entities: list[EntityPayload] = field(default_factory=list)
    method_names: list[str] = field(default_factory=list)
    method_bodies: list[tuple[str, "Node"]] = field(default_factory=list)
    raw_aux_members: list[tuple[str, "Node", Optional["Node"]]] = field(default_factory=list)


def _process_options_member(
    child: "Node", max_end_line: int, acc: _OptionsScanAcc, facts: OptionsApiFacts,
) -> None:
    if child.type == "method_definition":
        key = _static_member_key(child)
        if key:
            acc.raw_aux_members.append((key, child, None))
        return
    if child.type != "pair":
        return
    key = prop_key_name(child) or ""
    val_node = unwrap_expr(child.child_by_field_name("value"))
    if not key or val_node is None:
        return
    if key == "name" and val_node.type == "string":
        raw = string_literal(val_node)
        if raw:
            acc.comp_name = raw
            acc.comp_line = child.start_point[0] + 1
    elif key == "components" and val_node.type == "object":
        facts.registrations.update(_collect_component_registrations(val_node))
    elif key == "methods" and val_node.type == "object":
        m_names, m_ents, m_bodies = _collect_options_methods(val_node, max_end_line)
        acc.method_names.extend(m_names)
        acc.method_entities.extend(m_ents)
        acc.method_bodies.extend(m_bodies)
    else:
        acc.raw_aux_members.append((key, child, val_node))


def extract_options_api_facts(root: "Node", default_stem: str, max_end_line: int) -> OptionsApiFacts:
    """Extract Options API component/method spans, registrations, and local `this.<method>()` calls."""
    facts = OptionsApiFacts()
    options_obj, export_line = _find_options_object(root)
    if options_obj is None:
        return facts

    start_line = export_line or (options_obj.start_point[0] + 1)
    acc = _OptionsScanAcc(comp_name=default_stem, comp_line=start_line)
    for child in options_obj.named_children:
        _process_options_member(child, max_end_line, acc, facts)

    comp_end = max(acc.comp_line, min(max_end_line, node_end_line(options_obj)))
    comp_entity = Entity(
        acc.comp_name, "class", acc.comp_line, acc.method_names, [], [], end_line=comp_end, synthetic=True,
    ).to_dict()
    facts.entities = [comp_entity, *acc.method_entities]

    static_set = frozenset(acc.method_names)
    if static_set:
        all_bodies = list(acc.method_bodies)
        for key, member_node, val_node in acc.raw_aux_members:
            all_bodies.extend(_collect_auxiliary_bound_bodies(key, member_node, val_node, acc.comp_name))
        for caller_name, body_node in all_bodies:
            _scan_this_method_calls(body_node, caller_name, static_set, facts)
    return facts
