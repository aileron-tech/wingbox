"""Stable identities for local receiver dependencies. Coordinates are for displays only."""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
import hashlib
import re

from tree_sitter import Node

from ._ts_syntax import nodes, parse_ts_root, text

_NAME = re.compile(r"[A-Za-z_$][a-zA-Z0-9_$]*")
Part = tuple[int, str, str, str]


def _decls(root: Node) -> Iterator[tuple[str, Node]]:
    for top in root.named_children:
        declaration = top.child_by_field_name("declaration") or top
        if declaration.type == "import_statement":
            for item in nodes(declaration):
                if item.type == "identifier":
                    yield "@" + text(item), declaration
            continue
        if declaration.type in {"lexical_declaration", "variable_declaration"}:
            for var in declaration.named_children:
                if var.type == "variable_declarator":
                    yield "@" + text(var.child_by_field_name("name")), var
            continue
        cls = text(declaration.child_by_field_name("name"))
        if declaration.type != "class_declaration":
            if cls:
                yield "@" + cls, declaration
            continue
        body = declaration.child_by_field_name("body")
        if not body or not _NAME.fullmatch(cls):
            continue
        for member in body.named_children:
            name = text(member.child_by_field_name("name"))
            if not _NAME.fullmatch(name):
                continue
            if name != "constructor":
                yield cls + "." + name, member
                continue
            params = member.child_by_field_name("parameters")
            if params:
                for p in params.named_children:
                    if any(c.type in {"accessibility_modifier", "readonly"} for c in p.children):
                        yield cls + "." + text(p.child_by_field_name("pattern")), p


_PURE_TOP = {
    "comment",
    "import_statement",
    "interface_declaration",
    "type_alias_declaration",
    "function_declaration",
    "class_declaration",
    "enum_declaration",
}
_IMPURE_EXPR = {
    "call_expression",
    "new_expression",
    "assignment_expression",
    "augmented_assignment_expression",
    "update_expression",
    "await_expression",
}
_DEFERRED_SCOPE = {
    "function_declaration",
    "function_expression",
    "arrow_function",
    "class_declaration",
    "class",
    "interface_declaration",
    "type_alias_declaration",
}


def _has_load_effect(node: Node) -> bool:
    stack = [node]
    while stack:
        cur = stack.pop()
        if cur.type in _DEFERRED_SCOPE:
            continue
        if cur.type in _IMPURE_EXPR:
            return True
        stack.extend(cur.named_children)
    return False


def _is_pure_module(root: Node) -> bool:
    for top in root.named_children:
        if top.type in _PURE_TOP:
            continue
        decl = top.child_by_field_name("declaration") if top.type == "export_statement" else top
        if decl is None:
            return False
        if decl.type in _PURE_TOP:
            continue
        if decl.type == "lexical_declaration" and text(decl).startswith("const "):
            if any(
                c.type == "variable_declarator" and c.child_by_field_name("value") and _has_load_effect(c.child_by_field_name("value"))
                for c in decl.named_children
            ):
                return False
            continue
        return False
    return True


def _is_pure_const_decl(n: Node) -> bool:
    if not (n.type == "variable_declarator" and n.parent and n.parent.type == "lexical_declaration" and text(n.parent).startswith("const ")):
        return False
    val = n.child_by_field_name("value")
    return val is None or not _has_load_effect(val)


def _decl_role(n: Node, pure_module: bool) -> str:
    if n.type in {"interface_declaration", "type_alias_declaration"}:
        return "export-type" if n.parent and n.parent.type == "export_statement" else ("local-type" if pure_module else "member-part")
    if pure_module and n.type in {"function_declaration", "enum_declaration"}:
        return "export-value" if n.parent and n.parent.type == "export_statement" else "local-value"
    if pure_module and _is_pure_const_decl(n):
        return "export-value" if n.parent.parent and n.parent.parent.type == "export_statement" else "local-value"
    return "member-part"


def _is_companion_pair(pair: list[Node]) -> bool:
    if len(pair) != 2:
        return False
    has_export_type = any(
        node.type in {"interface_declaration", "type_alias_declaration"} and node.parent and node.parent.type == "export_statement"
        for node in pair
    )
    has_export_pure_const = any(
        _is_pure_const_decl(node) and node.parent and node.parent.parent and node.parent.parent.type == "export_statement"
        for node in pair
    )
    return has_export_type and has_export_pure_const


def _collect_refs(n: Node, key: str, keys: Counter[str], cls: str) -> set[str]:
    refs: set[str] = set()
    if n.type == "import_statement":
        return refs
    for item in nodes(n, set()):
        if item.type in {"identifier", "type_identifier", "shorthand_property_identifier"}:
            symbol = "@" + text(item)
            if symbol in keys and symbol != key:
                refs.add(symbol)
        if item.type == "this":
            parent = item.parent
            if parent and parent.type == "member_expression" and parent.child_by_field_name("object") == item:
                field = cls + "." + text(parent.child_by_field_name("property"))
                if field in keys:
                    refs.add(field)
            else:
                # A computed key or escaped receiver may read any of its members.
                refs.update(k for k in keys if k.startswith(cls + "."))
    return refs


def local_parts(root: Node) -> Iterator[Part]:
    """The cache holds only direct references, never the closure or a trace."""
    pure_module = _is_pure_module(root)
    entries = [(k, n) for k, n in _decls(root) if re.fullmatch(r"[@\w.$]+", k, re.ASCII)]
    keys = Counter(k for k, _ in entries)
    grouped: dict[str, list[Node]] = {}
    for k, n in entries:
        grouped.setdefault(k, []).append(n)
    emitted_companions: set[str] = set()
    for key, n in entries:
        if keys[key] > 1:
            pair = grouped[key]
            if _is_companion_pair(pair):
                if key in emitted_companions:
                    continue
                emitted_companions.add(key)
                ordered = sorted(pair, key=lambda node: node.type)
                refs = set().union(*(_collect_refs(node, key, keys, key.partition(".")[0]) for node in ordered))
                value = hashlib.sha256((ordered[0].text or b"") + b"\x00" + (ordered[1].text or b"")).hexdigest()
                point = f"{ordered[0].start_point.column+1} {ordered[0].end_point.row+1} {ordered[0].end_point.column+1}"
                companion_kind = "export-both" if pure_module else "export-type"
                yield ordered[0].start_point.row + 1, key, " ".join([point, value, *sorted(refs)]), companion_kind
                continue
            # An ambiguous local definition cannot support a narrower slice.
            yield n.start_point.row + 1, key, "", "ambiguous"
            continue
        cls = key.partition(".")[0]
        refs = _collect_refs(n, key, keys, cls)
        value = hashlib.sha256(n.text or b"").hexdigest()
        point = f"{n.start_point.column+1} {n.end_point.row+1} {n.end_point.column+1}"
        if n.type == "import_statement":
            named_type = re.fullmatch(r"import\s+type\s*\{[\w,$\s]+\}\s*from\s*['\"].+['\"];?", text(n))
            named_value = re.fullmatch(r"import\s*\{[\w,$\s]+\}\s*from\s*['\"].+['\"];?", text(n))
            if named_type and not re.search(r"\bas\b", text(n)):
                kind = "type-import"
            elif named_value and not re.search(r"\bas\b", text(n)):
                kind = "value-import"
            else:
                kind = "import-part"
        else:
            kind = _decl_role(n, pure_module)
        yield n.start_point.row + 1, key, " ".join([point, value, *sorted(refs)]), kind


def extract_state_merkle(path: str, source: str) -> list[dict[str, object]]:
    """Extract state_merkle local_parts for a TypeScript/JavaScript source buffer."""
    root = parse_ts_root(path, source)
    return [
        {"file": path, "line": line, "key": key, "payload": payload, "kind": kind}
        for line, key, payload, kind in local_parts(root)
    ]
