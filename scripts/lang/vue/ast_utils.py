"""Shared pure tree-sitter AST and 1-based source offset helpers for Vue, Vite, and Vuex."""
from __future__ import annotations

from bisect import bisect_right
import re
from typing import TYPE_CHECKING, Mapping, Optional, Sequence

if TYPE_CHECKING:
    from tree_sitter import Node

from ..typescript.parser import _node_text

_NON_NL_RE = re.compile(r"[^\n]+")
_UNWRAP_TYPES: frozenset[str] = frozenset(
    {
        "parenthesized_expression",
        "as_expression",
        "satisfies_expression",
        "non_null_expression",
        "type_assertion",
    }
)


def blank_preserving_newlines(text: str) -> str:
    """Replace every non-newline character with a space to preserve exact line and column offsets."""
    if "\n" not in text:
        return " " * len(text)
    return _NON_NL_RE.sub(lambda m: " " * (m.end() - m.start()), text)


def line_starts(content: str) -> list[int]:
    """0-based start offset of every 1-based line in `content`."""
    starts = [0]
    pos = content.find("\n")
    while pos != -1:
        starts.append(pos + 1)
        pos = content.find("\n", pos + 1)
    return starts


def offset_to_line_col(starts: Sequence[int], offset: int) -> tuple[int, int]:
    """Convert a 0-based character offset to 1-based `(line, column)`."""
    idx = max(0, bisect_right(starts, offset) - 1)
    return idx + 1, (offset - starts[idx]) + 1


def byte_to_char_map(text: str) -> list[int]:
    """Map UTF-8 byte index to Python character index for `text`."""
    mapping: list[int] = []
    for char_idx, ch in enumerate(text):
        mapping.extend([char_idx] * len(ch.encode("utf-8")))
    mapping.append(len(text))
    return mapping


def unwrap_expr(node: "Node | None") -> "Node | None":
    """Strip outer parentheses and TypeScript type assertions."""
    cur = node
    while cur is not None and cur.type in _UNWRAP_TYPES:
        named = cur.named_children
        if not named:
            return cur
        cur = named[0]
    return cur


def string_literal(node: "Node | None") -> Optional[str]:
    """Return unquoted string content for a static string or substitution-free template literal."""
    target = unwrap_expr(node)
    if target is None:
        return None
    if target.type == "string":
        raw = _node_text(target)
        if len(raw) >= 2 and raw[0] in ("'", '"') and raw[-1] == raw[0]:
            return raw[1:-1]
    if target.type == "template_string":
        if any(child.type == "template_substitution" for child in target.named_children):
            return None
        raw = _node_text(target)
        if len(raw) >= 2 and raw[0] == "`" and raw[-1] == "`":
            return raw[1:-1]
    return None


def prop_key_name(node: "Node", const_strings: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Extract property or method key name from an object member node."""
    if node.type == "shorthand_property_identifier":
        return _node_text(node)
    key_node = node.child_by_field_name("key") or node.child_by_field_name("name")
    if key_node is None:
        return None
    lit = string_literal(key_node)
    if lit is not None:
        return lit
    if key_node.type in ("property_identifier", "identifier"):
        return _node_text(key_node)
    if key_node.type == "computed_property_name" and key_node.named_children:
        inner = unwrap_expr(key_node.named_children[0])
        inner_lit = string_literal(inner)
        if inner_lit is not None:
            return inner_lit
        if inner is not None and inner.type == "identifier" and const_strings is not None:
            return const_strings.get(_node_text(inner))
    return None


def object_prop(obj_node: "Node", name: str) -> "Node | None":
    """Return the value node for a named property on an object literal."""
    for child in obj_node.named_children:
        if child.type == "pair" and prop_key_name(child) == name:
            return unwrap_expr(child.child_by_field_name("value"))
        if child.type == "method_definition" and prop_key_name(child) == name:
            return child
    return None


def call_callee_name(call_node: "Node") -> str:
    """Return `fn` or `obj.prop` name for a `call_expression`."""
    fn = unwrap_expr(call_node.child_by_field_name("function"))
    if fn is None:
        return ""
    if fn.type == "identifier":
        return _node_text(fn)
    if fn.type == "member_expression":
        obj = unwrap_expr(fn.child_by_field_name("object"))
        prop = fn.child_by_field_name("property")
        if obj is not None and prop is not None:
            return f"{_node_text(obj)}.{_node_text(prop)}"
    return ""


def call_args(call_node: "Node") -> list["Node"]:
    """Return non-comment unwrapped argument nodes of a `call_expression`."""
    args_node = call_node.child_by_field_name("arguments")
    if args_node is None:
        return []
    return [unwrap_expr(c) or c for c in args_node.named_children if c.type != "comment"]


def resolve_string_or_const(
    arg_node: "Node | None",
    const_strings: Mapping[str, str],
) -> tuple[Optional[str], Optional["Node"]]:
    """Resolve an AST expression to a string via literal or constant propagation."""
    arg = unwrap_expr(arg_node)
    if arg is None:
        return None, None
    lit = string_literal(arg)
    if lit is not None:
        return lit, arg
    if arg.type == "identifier":
        ident = _node_text(arg)
        if ident in const_strings:
            return const_strings[ident], arg
    return None, arg


def collect_const_strings(root: "Node") -> dict[str, str]:
    """Collect unambiguous `const NAME = 'literal'` bindings across an AST."""
    consts: dict[str, str] = {}
    ambiguous: set[str] = set()
    todo = [root]
    while todo:
        node = todo.pop()
        if node.type == "lexical_declaration" and any(c.type == "const" for c in node.children):
            _record_const_declarators(node, consts, ambiguous)
        todo.extend(reversed(node.named_children))
    return consts


def _record_const_declarators(
    decl_stmt: "Node",
    consts: dict[str, str],
    ambiguous: set[str],
) -> None:
    for decl in decl_stmt.named_children:
        if decl.type != "variable_declarator":
            continue
        name_node = decl.child_by_field_name("name")
        if name_node is None or name_node.type != "identifier":
            continue
        name = _node_text(name_node)
        if name in ambiguous:
            continue
        lit = string_literal(decl.child_by_field_name("value"))
        if lit is None:
            if name in consts:
                del consts[name]
                ambiguous.add(name)
            continue
        if name in consts and consts[name] != lit:
            del consts[name]
            ambiguous.add(name)
        else:
            consts[name] = lit
