"""Vue `<template>` component tag resolution and tree-sitter directive/mustache expression analysis."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Mapping, Optional, Sequence

if TYPE_CHECKING:
    from tree_sitter import Language as _TsLanguage
    from tree_sitter import Node

from ..interface import ImportedNamePayload, UsePayload
from ..typescript.parser import _node_text
from .ast_utils import byte_to_char_map, call_args, offset_to_line_col, unwrap_expr
from .template_scan import HTML_VOID_ELEMENTS, TemplateTag, vfor_bound_vars

_IDENT_RE = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")

_NATIVE_HTML_SVG_TAGS: frozenset[str] = HTML_VOID_ELEMENTS | frozenset(
    {
        "a", "abbr", "address", "article", "aside", "audio", "b", "bdi", "bdo", "blockquote",
        "body", "button", "canvas", "caption", "cite", "code", "colgroup", "data", "datalist",
        "dd", "del", "details", "dfn", "dialog", "div", "dl", "dt", "em", "fieldset",
        "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6", "head",
        "header", "hgroup", "html", "i", "iframe", "ins", "kbd", "label", "legend", "li",
        "main", "map", "mark", "menu", "meter", "nav", "noscript", "object", "ol", "optgroup",
        "option", "output", "p", "picture", "pre", "progress", "q", "rp", "rt", "ruby", "s",
        "samp", "script", "search", "section", "select", "slot", "small", "span", "strong",
        "style", "sub", "summary", "sup", "table", "tbody", "td", "template", "textarea",
        "tfoot", "th", "thead", "time", "title", "tr", "u", "ul", "var", "video",
        "svg", "g", "path", "rect", "circle", "ellipse", "line", "polyline", "polygon",
        "text", "tspan", "defs", "use", "symbol", "clipPath", "clippath", "linearGradient",
        "lineargradient", "radialGradient", "radialgradient", "stop", "mask", "pattern",
        "filter", "foreignObject", "foreignobject", "image", "marker",
        "transition", "transition-group", "keep-alive", "teleport", "suspense",
    }
)

_JS_EXPRESSION_GLOBALS: frozenset[str] = frozenset(
    {
        "true", "false", "null", "undefined", "this", "arguments", "$event",
        "Math", "Number", "String", "Boolean", "Array", "Object", "Date", "JSON",
        "Promise", "RegExp", "Error", "Map", "Set", "Symbol", "BigInt",
        "parseInt", "parseFloat", "isNaN", "isFinite", "encodeURIComponent",
        "decodeURIComponent", "console", "window", "document", "Infinity", "NaN",
        "$store", "$router", "$route", "$emit", "$refs", "$slots", "$attrs",
        "$el", "$parent", "$root", "$nextTick", "$props", "$data",
    }
)


@dataclass
class TemplateAnalysisSink:
    binds: list[dict[str, Any]]
    uses: list[UsePayload]
    vuex_calls: list[dict[str, Any]]


def _kebab_to_pascal(tag: str) -> str:
    if "-" not in tag:
        return tag[:1].upper() + tag[1:] if tag else ""
    return "".join(part[:1].upper() + part[1:] for part in tag.split("-") if part)


def _kebab_to_camel(tag: str) -> str:
    pascal = _kebab_to_pascal(tag)
    return pascal[:1].lower() + pascal[1:] if pascal else ""


def resolve_component_tag(
    tag_name: str,
    registered_map: Mapping[str, tuple[str, int, int]],
    setup_bindings: frozenset[str],
    imported_by_local: Mapping[str, ImportedNamePayload],
) -> Optional[tuple[str, str, bool]]:
    """Resolve `<TagName>` or `<tag-name>` to `(local_ident, module_spec, via_registration)`."""
    candidates = [tag_name]
    for variant in (_kebab_to_pascal(tag_name), _kebab_to_camel(tag_name)):
        if variant and variant not in candidates:
            candidates.append(variant)

    for cand in candidates:
        if cand in registered_map:
            local_ident = registered_map[cand][0]
            imp = imported_by_local.get(local_ident)
            if imp is not None:
                return local_ident, imp["module"], True

    if tag_name.lower() in _NATIVE_HTML_SVG_TAGS and tag_name == tag_name.lower():
        return None
    for cand in candidates:
        if cand in setup_bindings:
            imp = imported_by_local.get(cand)
            if imp is not None:
                return cand, imp["module"], False
    return None


def resolve_tag_or_dynamic_is(
    t_tag: TemplateTag,
    registered_map: Mapping[str, tuple[str, int, int]],
    setup_bindings: frozenset[str],
    imported_by_local: Mapping[str, ImportedNamePayload],
) -> Optional[tuple[str, str, bool]]:
    """Resolve either a direct component tag or `<component :is="CompIdent">`."""
    direct = resolve_component_tag(t_tag.name, registered_map, setup_bindings, imported_by_local)
    if direct is not None or t_tag.name != "component":
        return direct
    for attr in t_tag.attrs:
        if attr.name in (":is", "v-bind:is") and attr.value:
            ident = attr.value.strip()
            if _IDENT_RE.fullmatch(ident):
                return resolve_component_tag(ident, registered_map, setup_bindings, imported_by_local)
            break
    return None


def _member_chain(node: "Node") -> Optional[tuple[list[str], list["Node"]]]:
    segments: list[str] = []
    nodes: list["Node"] = []
    cur: Optional["Node"] = node
    while cur is not None and cur.type == "member_expression":
        prop = cur.child_by_field_name("property")
        if prop is None or prop.type not in ("property_identifier", "identifier"):
            return None
        segments.append(_node_text(prop))
        nodes.append(prop)
        cur = unwrap_expr(cur.child_by_field_name("object"))
    if cur is None:
        return None
    if cur.type == "this":
        return list(reversed(segments)), list(reversed(nodes))
    if cur.type == "identifier":
        segments.append(_node_text(cur))
        nodes.append(cur)
        return list(reversed(segments)), list(reversed(nodes))
    return None


def _mark_member_chain_visited(node: "Node", visited: set[int]) -> None:
    cur: Optional["Node"] = node
    while cur is not None and cur.type == "member_expression":
        visited.add(cur.id)
        prop_n = cur.child_by_field_name("property")
        if prop_n is not None:
            visited.add(prop_n.id)
        cur = unwrap_expr(cur.child_by_field_name("object"))
    if cur is not None:
        visited.add(cur.id)


def _directive_kind_for_attr(name: str) -> Optional[str]:
    if name == "v-model" or name.startswith(("v-model:", "v-model.")):
        return "v-model"
    if name == "v-for" or name.startswith("v-for."):
        return "for"
    if name.startswith(":") or name == "v-bind" or name.startswith(("v-bind:", "v-bind.")):
        return "bind"
    if name.startswith("@") or name == "v-on" or name.startswith(("v-on:", "v-on.")):
        return "event"
    if name in ("v-if", "v-else-if", "v-show") or name.startswith(("v-if.", "v-else-if.", "v-show.")):
        return "condition"
    return None


def analyze_tag_directives(
    t_tag: TemplateTag,
    starts: Sequence[int],
    ts_language: "_TsLanguage",
    sink: TemplateAnalysisSink,
) -> None:
    """Analyze all bound directive expressions on one `<template>` start tag."""
    for attr in t_tag.attrs:
        if attr.value is None:
            continue
        kind = _directive_kind_for_attr(attr.name)
        if kind is None:
            continue
        expr = attr.value
        offset = attr.value_offset
        if kind == "for":
            _vars, rhs_info = vfor_bound_vars(expr)
            if rhs_info is None:
                continue
            expr, delta = rhs_info
            offset += delta
        analyze_template_expression(expr, offset, kind, t_tag.scoped_vars, starts, ts_language, sink)


def analyze_template_expression(
    expr: str,
    expr_char_offset: int,
    directive_kind: str,
    scoped_vars: frozenset[str],
    starts: Sequence[int],
    ts_language: "_TsLanguage",
    sink: TemplateAnalysisSink,
) -> None:
    """Parse one Vue template directive or mustache expression with tree-sitter at exact `(line, col)`."""
    if not expr or not expr.strip():
        return
    from tree_sitter import Parser as _TsParser

    wrapped = f"({expr})"
    root = _TsParser(ts_language).parse(wrapped.encode("utf-8")).root_node
    b2c = byte_to_char_map(wrapped)

    def locate(n: "Node") -> tuple[int, int]:
        char_in_wrapped = b2c[min(n.start_byte, len(b2c) - 1)]
        return offset_to_line_col(starts, expr_char_offset + max(0, char_in_wrapped - 1))

    if directive_kind == "v-model":
        _record_vmodel_target(root, scoped_vars, locate, sink)
        return
    visited_ids: set[int] = set()
    _walk_bound_expr(root, directive_kind, scoped_vars, locate, visited_ids, sink)


def _record_vmodel_target(
    root: "Node",
    scoped_vars: frozenset[str],
    locate: Callable[["Node"], tuple[int, int]],
    sink: TemplateAnalysisSink,
) -> None:
    inner = [c for c in root.named_children if c.type != "comment"]
    target = unwrap_expr(inner[0]) if inner else None
    if target is not None and target.type == "expression_statement" and target.named_children:
        target = unwrap_expr(target.named_children[0])
    if target is None or target.type not in ("member_expression", "identifier", "subscript_expression"):
        return

    chain = _member_chain(target) if target.type == "member_expression" else None
    if chain is not None:
        segs, seg_nodes = chain
        line, col = locate(seg_nodes[0])
        is_scoped = bool(segs) and segs[0] in scoped_vars
        sink.binds.append(
            {"kind": "v-model", "target": ".".join(segs), "line": line, "col": col, **({"scoped": True} if is_scoped else {})}
        )
        if not is_scoped and segs[0] not in _JS_EXPRESSION_GLOBALS:
            sink.uses.append({"path": segs, "at": [list(locate(sn)) for sn in seg_nodes]})
        return

    if target.type == "identifier":
        ident = _node_text(target)
        if ident and ident not in _JS_EXPRESSION_GLOBALS:
            line, col = locate(target)
            is_scoped = ident in scoped_vars
            sink.binds.append(
                {"kind": "v-model", "target": ident, "line": line, "col": col, **({"scoped": True} if is_scoped else {})}
            )
            if not is_scoped:
                sink.uses.append({"path": [ident], "at": [[line, col]]})
        return

    raw_target = _node_text(target).strip()
    if raw_target:
        line, col = locate(target)
        sink.binds.append({"kind": "v-model", "target": raw_target, "line": line, "col": col})


def _walk_bound_expr(
    node: "Node",
    directive_kind: str,
    scoped_vars: frozenset[str],
    locate: Callable[["Node"], tuple[int, int]],
    visited_ids: set[int],
    sink: TemplateAnalysisSink,
) -> None:
    if node.type in ("comment", "string", "regex"):
        return
    if node.type == "template_string":
        for sub in node.named_children:
            if sub.type == "template_substitution":
                for child in sub.named_children:
                    _walk_bound_expr(child, directive_kind, scoped_vars, locate, visited_ids, sink)
        return
    if node.type == "call_expression":
        _record_expr_call(node, scoped_vars, locate, visited_ids, sink)
    if node.type == "member_expression" and node.id not in visited_ids:
        if _record_expr_member(node, directive_kind, scoped_vars, locate, visited_ids, sink):
            return
    if node.type == "identifier" and node.id not in visited_ids:
        _record_expr_ident(node, scoped_vars, locate, sink)
        return
    for child in node.named_children:
        _walk_bound_expr(child, directive_kind, scoped_vars, locate, visited_ids, sink)


def _record_expr_call(
    node: "Node",
    scoped_vars: frozenset[str],
    locate: Callable[["Node"], tuple[int, int]],
    visited_ids: set[int],
    sink: TemplateAnalysisSink,
) -> None:
    fn = unwrap_expr(node.child_by_field_name("function"))
    args = call_args(node)
    if fn is None:
        return
    if fn.type == "member_expression" and args:
        obj_txt = _node_text(unwrap_expr(fn.child_by_field_name("object"))).strip()
        prop_name = _node_text(fn.child_by_field_name("property"))
        if prop_name in ("dispatch", "commit") and obj_txt in ("$store", "this.$store", "store"):
            first = args[0]
            line, col = locate(first)
            if first.type == "string":
                sink.vuex_calls.append(
                    {"kind": prop_name, "target": _node_text(first).strip("'\""), "root": False, "enclosing": "", "line": line, "col": col}
                )
            else:
                sink.vuex_calls.append(
                    {"kind": prop_name, "target": None, "expr": _node_text(first).strip()[:120], "root": False, "enclosing": "", "line": line, "col": col}
                )
    elif fn.type == "identifier":
        fn_name = _node_text(fn)
        if fn_name and fn_name not in _JS_EXPRESSION_GLOBALS and fn_name not in scoped_vars:
            line, col = locate(fn)
            sink.uses.append({"path": [fn_name], "at": [[line, col]], "kind": "call"})
            visited_ids.add(fn.id)


def _record_expr_member(
    node: "Node",
    directive_kind: str,
    scoped_vars: frozenset[str],
    locate: Callable[["Node"], tuple[int, int]],
    visited_ids: set[int],
    sink: TemplateAnalysisSink,
) -> bool:
    chain = _member_chain(node)
    if chain is None:
        return False
    _mark_member_chain_visited(node, visited_ids)
    segs, seg_nodes = chain
    if not segs or segs[0] in scoped_vars or segs[0] in ("$store", "$router", "$emit"):
        return True
    line, col = locate(seg_nodes[0])
    sink.binds.append({"kind": f"field:{directive_kind}", "target": ".".join(segs), "line": line, "col": col})
    if segs[0] not in _JS_EXPRESSION_GLOBALS:
        parent = node.parent
        is_call = parent is not None and parent.type == "call_expression" and parent.child_by_field_name("function") == node
        use_entry: UsePayload = {"path": segs, "at": [list(locate(sn)) for sn in seg_nodes]}
        if is_call:
            use_entry["kind"] = "call"
        sink.uses.append(use_entry)
    return True


def _record_expr_ident(
    node: "Node",
    scoped_vars: frozenset[str],
    locate: Callable[["Node"], tuple[int, int]],
    sink: TemplateAnalysisSink,
) -> None:
    parent = node.parent
    if parent is not None and parent.type == "pair" and parent.child_by_field_name("key") == node:
        return
    ident = _node_text(node)
    if ident and ident not in _JS_EXPRESSION_GLOBALS and ident not in scoped_vars:
        line, col = locate(node)
        sink.uses.append({"path": [ident], "at": [[line, col]]})
