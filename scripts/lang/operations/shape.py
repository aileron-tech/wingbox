"""Structural JSON types. Keep keys, discard scalar contents and array lengths."""
from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Mapping


@dataclass(frozen=True)
class Shape:
    kind: str
    fields: Mapping[str, Shape] | None = None
    item: Shape | None = None


def infer(value: object) -> Shape:
    if isinstance(value, dict):
        return Shape("object", {key: infer(v) for key, v in value.items()})
    if isinstance(value, list):
        if not value:
            return Shape("array")
        first = infer(value[0])
        if all(infer(v) == first for v in value[1:]):
            return Shape("array", item=first)
        return Shape("array")
    if value is None:
        return Shape("null")
    if isinstance(value, bool):
        return Shape("boolean")
    return Shape("string" if isinstance(value, str) else "number")


def parse_shape(text: str) -> Shape | None:
    try:
        return infer(json.loads(text))
    except (ValueError, RecursionError):
        return None


def mismatch(shape: Shape, path: tuple[str | int, ...]) -> tuple[str, str] | None:
    names = []
    for key in path:
        names.append(str(key))
        if shape.fields is not None:
            if str(key) not in shape.fields:
                if key in ("toString", "valueOf", "hasOwnProperty", "constructor"):
                    return None
                return (".".join(names), shape.kind)
            shape = shape.fields[str(key)]
        elif shape.kind == "array" and isinstance(key, int):
            if shape.item is None:
                return None
            shape = shape.item
        elif shape.kind in ("string", "array") and key == "length":
            shape = Shape("number")
        elif shape.kind == "string" and isinstance(key, int):
            shape = Shape("string")
        elif shape.kind == "null":
            return None
        else:
            return (".".join(names), shape.kind)
    return None
