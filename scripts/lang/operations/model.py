"""Static operations facts. Only names and references enter the graph."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Item:
    kind: str
    name: str
    line: int
    depends: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()
    key: str = ""


def line_at(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1
