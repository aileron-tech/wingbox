"""Tree-sitter bindings for JS and TS imports, require and synchronous reads."""
from __future__ import annotations

from typing import TYPE_CHECKING

from .json_refs import Binding, Reader
from ..typescript.parser import _ts_lang, _tsx_lang

if TYPE_CHECKING:
    from tree_sitter import Node


def _literal(node: Node | None) -> str:
    if node is None or node.type != "string":
        return ""
    value = node.text.decode("utf-8")[1:-1]
    return value if "\\" not in value else ""


def _argument(call: Node, names: tuple[bytes, ...]) -> Node | None:
    if call.type != "call_expression":
        return None
    fn = call.child_by_field_name("function")
    args = call.child_by_field_name("arguments")
    if fn and fn.text in names and args and args.named_children:
        return args.named_children[0]
    return None


def _access(reader: Reader, scope: dict[bytes, Binding | None], value: Node) -> Binding | None:
    chain = []
    while value.type in ("member_expression", "subscript_expression"):
        prop = value.child_by_field_name("property")
        index = value.child_by_field_name("index")
        parent = value.child_by_field_name("object")
        if parent is None:
            return None
        if prop:
            chain.append((prop.text.decode(), prop.start_point.row + 1))
        elif index and _literal(index):
            chain.append((_literal(index), index.start_point.row + 1))
        elif index and index.text.isdigit() and len(index.text) < 10:
            chain.append((int(index.text), index.start_point.row + 1))
        else:
            return None
        value = parent
    binding = scope.get(value.text) if value.type == "identifier" else None
    for key, line in reversed(chain):
        binding = reader.field(binding, key, line)
    return binding


def _binding(reader: Reader, scope: dict[bytes, Binding | None], node: Node) -> Binding | None:
    line = node.start_point.row + 1
    arg = _argument(node, (b"require",))
    if arg:
        return reader.load(_literal(arg), line, module=True)
    arg = _argument(node, (b"JSON.parse",))
    if arg:
        path = _argument(arg, (b"readFileSync", b"fs.readFileSync"))
        return reader.load(_literal(path), line)
    return _access(reader, scope, node)


def _shadow(node: Node, scope: dict[bytes, Binding | None]) -> None:
    params = node.child_by_field_name("parameters")
    single = node.child_by_field_name("parameter")
    for arg in params.named_children if params else [single]:
        if arg:
            name = arg.child_by_field_name("pattern") or arg
            scope.pop(name.text, None)


def collect(reader: Reader, text: str) -> None:
    from tree_sitter import Parser

    lang = _ts_lang() if reader.source.endswith((".ts", ".mts", ".cts")) else _tsx_lang()
    tree = Parser(lang).parse(text.encode("utf-8"))
    todo: list[tuple[Node, dict[bytes, Binding | None]]] = [(tree.root_node, {})]
    while todo:
        node, scope = todo.pop()
        field = node.child_by_field_name
        if node.type == "statement_block":
            scope = scope.copy()
        elif node.type in ("function_declaration", "function_expression", "arrow_function", "method_definition"):
            scope = scope.copy()
            _shadow(node, scope)
        elif node.type == "import_statement":
            binding = reader.load(_literal(field("source")), node.start_point.row + 1, module=True)
            clause = next((c for c in node.named_children if c.type == "import_clause"), None)
            if clause and binding:
                for name in clause.named_children:
                    if name.type == "identifier":
                        scope[name.text] = binding
        elif node.type in ("variable_declarator", "assignment_expression"):
            name = field("name") or field("left")
            value = field("value") or field("right")
            if name and name.type == "identifier" and value:
                scope[name.text] = _binding(reader, scope, value)
        elif node.type in ("member_expression", "subscript_expression"):
            parent = node.parent
            if parent and ((parent.type == "assignment_expression" and parent.child_by_field_name("left") == node)
                           or parent.child_by_field_name("function") == node):
                todo.extend((child, scope) for child in node.named_children)
                continue
            _access(reader, scope, node)
            continue
        todo.extend((child, scope) for child in reversed(node.named_children))
