"""Minimal TypeScript/TSX tree-sitter syntax and branch helpers for wingbox package modules."""
from __future__ import annotations

from collections.abc import Iterable, Iterator

from tree_sitter import Language, Node, Parser
import tree_sitter_typescript

_TS_LANG = Language(tree_sitter_typescript.language_typescript())
_TSX_LANG = Language(tree_sitter_typescript.language_tsx())
_TS_PARSER = Parser(_TS_LANG)
_TSX_PARSER = Parser(_TSX_LANG)

_SCOPES = {
    "program",
    "method_definition",
    "function_declaration",
    "generator_function_declaration",
}

Arm = tuple[Node, str, str]


def parse_ts_root(path: str, source: str) -> Node:
    parser = _TSX_PARSER if path.endswith((".tsx", ".jsx")) else _TS_PARSER
    return parser.parse(source.encode("utf-8")).root_node


def text(node: Node | None) -> str:
    if node is None or node.text is None:
        return ""
    return node.text.decode("utf-8", errors="replace")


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


def name(call: Node) -> str:
    fn = call.child_by_field_name("function")
    if fn and fn.type == "member_expression":
        return text(fn.child_by_field_name("property"))
    return text(fn) if fn and fn.type == "identifier" else ""


def _exits(node: Node | None) -> bool:
    if node is None:
        return False
    if node.type in {"statement_block", "else_clause"} and node.named_children:
        return _exits(node.named_children[-1])
    return node.type in {
        "return_statement",
        "throw_statement",
        "continue_statement",
        "break_statement",
    }


def _continuation(previous: Node) -> Iterator[Arm]:
    if previous.type != "if_statement":
        return
    yes = _exits(previous.child_by_field_name("consequence"))
    no = _exits(previous.child_by_field_name("alternative"))
    condition = previous.child_by_field_name("condition")
    if yes != no and condition:
        yield condition, "false" if yes else "true", ""


def _direct(parent: Node, child: Node) -> Iterator[Arm]:
    p = parent.child_by_field_name
    condition = p("condition")
    if parent.type in {"if_statement", "ternary_expression"} and condition:
        if child == p("consequence"):
            yield condition, "true", ""
        if child == p("alternative"):
            yield condition, "false", ""
    if (
        parent.type in {"for_statement", "while_statement"}
        and condition
        and child == p("body")
    ):
        yield condition, "loop", ""
    if parent.type == "binary_expression" and child == p("right"):
        label = {"&&": "true", "||": "false", "??": "nullish"}.get(text(p("operator")))
        left = p("left")
        if left and label:
            yield left, label, ""
    if parent.type == "switch_body" and parent.parent:
        value = parent.parent.child_by_field_name("value")
        if value and child.type in {"switch_case", "switch_default"}:
            yield (
                value,
                "case" if child.type == "switch_case" else "default",
                str(child.start_byte),
            )


def flow(scope: Node):
    cache: dict[Node, tuple[Arm, ...]] = {scope: ()}

    def incoming(node: Node) -> tuple[Arm, ...]:
        chain = []
        while node not in cache and node.parent:
            parent = node.parent
            previous = node.prev_named_sibling
            if parent.type == "statement_block" and previous:
                chain.append((node, tuple(_continuation(previous))))
                node = previous
            else:
                chain.append((node, tuple(_direct(parent, node))))
                node = parent
        arms = cache.get(node, ())
        for part, extra in reversed(chain):
            arms += extra
            cache[part] = arms
        return arms

    return incoming
