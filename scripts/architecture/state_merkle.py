"""Stable identities for local receiver dependencies. Coordinates are for displays only."""
from __future__ import annotations

from collections import Counter
import hashlib
import re
from collections.abc import Iterator
from tree_sitter import Node

from .behavior_syntax import nodes, text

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


def local_parts(root: Node) -> Iterator[Part]:
    """The cache holds only direct references, never the closure or a trace."""
    entries = [(k, n) for k, n in _decls(root) if re.fullmatch(r"[@\w.$]+", k, re.ASCII)]
    keys = Counter(k for k, _ in entries)
    for key, n in entries:
        if keys[key] > 1:
            # An ambiguous local definition cannot support a narrower slice.
            yield n.start_point.row + 1, key, "", "ambiguous"
            continue
        refs: set[str] = set()
        cls = key.partition(".")[0]
        if n.type != "import_statement":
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
        value = hashlib.sha256(n.text or b"").hexdigest()
        point = f"{n.start_point.column+1} {n.end_point.row+1} {n.end_point.column+1}"
        kind = "member-part"
        if n.type == "import_statement":
            named = re.fullmatch(r"import\s+type\s*\{[\w,$\s]+\}\s*from\s*['\"].+['\"];?", text(n))
            kind = "type-import" if named and not re.search(r"\bas\b", text(n)) else "import-part"
        elif n.type in {"interface_declaration", "type_alias_declaration"} and n.parent and n.parent.type == "export_statement":
            kind = "export-type"
        yield n.start_point.row+1, key, " ".join([point, value, *sorted(refs)]), kind
