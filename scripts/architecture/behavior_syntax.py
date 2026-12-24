"""Syntax walkers shared by the TypeScript graph and its inspector."""
from __future__ import annotations

from typing import Iterable, Iterator
from tree_sitter import Node
if __package__ == "architecture":
    from lang.typescript.parser import _node_text as text
else:
    from ..lang.typescript.parser import _node_text as text

_SCOPES = {"program", "method_definition", "function_declaration", "generator_function_declaration"}


def nodes(root: Node, stop: set[str] = _SCOPES) -> Iterator[Node]:
    stack = [root]
    while stack:
        node = stack.pop()
        if node != root and node.type in stop:
            continue
        yield node
        stack.extend(reversed(node.named_children))


def scopes(root: Node) -> Iterable[Node]:
    return (n for n in nodes(root, set()) if n.type in _SCOPES)


def calls_in(root: Node) -> Iterable[Node]:
    return (n for n in nodes(root) if n.type == "call_expression")


def name(call: Node) -> str:
    fn = call.child_by_field_name("function")
    if fn and fn.type == "member_expression":
        return text(fn.child_by_field_name("property"))
    return text(fn) if fn and fn.type == "identifier" else ""
