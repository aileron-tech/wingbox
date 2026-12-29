"""Closed grammar for a learn answer. Only order has nested forms, exactly one level."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Mapping

from .config import _order
from .sexp import parse

Order = tuple[tuple[str, tuple[str, ...]], ...]
MAX_ANSWER = 256 * 1024
_TOKEN = re.compile(r'"(?:[^"\\]|\\["\\])*"|[()]|[^\s()"]+')


@dataclass(frozen=True)
class Entry:
    kind: str
    part: str
    folder: str
    value: str
    because: str
    order: Order = ()


def read_entry(line: str, paths: Mapping[str, frozenset[str]]) -> Entry | str:
    """Consume the entire line, including keyword arguments. Keep quoted paths distinct from syntax."""
    tokens: list[str] = []
    end = 0
    for match in _TOKEN.finditer(line):
        gap = line[end:match.start()]
        if gap.strip() or (tokens and not gap and tokens[-1] != "(" and match[0] != ")"):
            return "invalid token or missing space"
        tokens.append(match[0])
        end = match.end()
    if end != len(line) or len(tokens) < 4 or tokens[0] != "(" or tokens[-1] != ")":
        return "not one complete S-expression"
    head = tokens[1]
    if head not in ("style", "layer", "unknown", "order"):
        return "use style, layer, unknown or order"
    body = tokens[2:-1]
    because = ""
    if len(body) >= 2 and body[-2] == ":because" and body[-1].startswith('"'):
        because = parse("(reason " + body[-1] + ")")[1]
        if not because.strip():
            return "empty :because"
        body = body[:-2]
    elif head != "style":
        return 'expected :because "reason"'
    if not body or any(t.startswith(":") for t in body):
        return "missing part or unexpected keyword"
    if head != "order":
        if len(body) != (3 if head == "layer" else 2) or any(t in ("(", ")") for t in body):
            return f"invalid {head} arguments"
        values = parse("(" + " ".join(body) + ")")
        return Entry(head, values[0], "" if head == "style" else values[1],
                     "" if head == "unknown" else values[-1], because)

    if not body[0].startswith('"'):
        return "order needs a quoted part"
    part = parse("(" + body[0] + ")")[0]
    allowed = paths.get(part, frozenset())
    groups = []
    i = 1
    while i < len(body):
        if body[i] != "(" or i + 2 >= len(body):
            return "expected (layer-name \"path\" ...)"
        name = body[i + 1]
        if name in ("other", "test", "none", "-", ".", ".."):
            return f"reserved layer name {name}"
        i += 2
        members: list[str] = []
        while i < len(body) and body[i].startswith('"'):
            path = parse("(" + body[i] + ")")[0]
            if path not in allowed:
                return f"{path} is not a source file or folder of part {part}"
            members.append(path)
            i += 1
        if not members or i >= len(body) or body[i] != ")":
            return "each layer needs quoted paths and a closing parenthesis"
        groups.append({name: members})
        i += 1
    if len(groups) < 2:
        return "order needs at least two layers"
    order = _order(groups, part)
    if isinstance(order, str):
        return order
    return Entry("order", part, "", "declared", because, order)
