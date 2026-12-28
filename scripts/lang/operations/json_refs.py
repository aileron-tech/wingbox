"""Static bindings to local JSON. Do not follow dynamic names or run the consumer."""
from __future__ import annotations

from dataclasses import dataclass
import posixpath
from typing import Optional


@dataclass(frozen=True)
class Access:
    path: tuple[str | int, ...]
    line: int


@dataclass(frozen=True)
class Load:
    file: str
    line: int
    reads: tuple[Access, ...]


def _relative(source: str, literal: str, module: bool) -> str:
    if not literal.lower().endswith(".json") or ":" in literal or literal.startswith(("/", "\\")):
        return ""
    folder = posixpath.dirname(source) if module else ""
    target = posixpath.normpath(posixpath.join(folder, literal.replace("\\", "/")))
    return "" if target.startswith("../") else target


@dataclass(frozen=True)
class Binding:
    index: int
    path: tuple[str | int, ...] = ()


class Reader:
    """Collect locations while walking one consumer. A binding lives in its lexical scope."""

    def __init__(self, source: str):
        self.source = source
        self.files: list[tuple[str, int]] = []
        self.reads: list[list[Access]] = []

    def load(self, literal: str, line: int, module: bool = False) -> Optional[Binding]:
        path = _relative(self.source, literal, module)
        if not path:
            return None
        self.files.append((path, line))
        self.reads.append([])
        return Binding(len(self.files) - 1)

    def field(self, parent: Binding | None, key: str | int, line: int) -> Binding | None:
        if parent is None:
            return None
        binding = Binding(parent.index, (*parent.path, key))
        self.reads[binding.index].append(Access(binding.path, line))
        return binding

    def result(self) -> tuple[Load, ...]:
        return tuple(Load(path, line, tuple(self.reads[i])) for i, (path, line) in enumerate(self.files))


def loads(source: str, text: str) -> tuple[Load, ...]:
    if ".json" not in text.lower():
        return ()
    if source.endswith(".py"):
        from .json_python import collect
    elif source.endswith((".js", ".jsx", ".ts", ".tsx", ".cjs", ".mjs", ".cts", ".mts")):
        from .json_javascript import collect
    else:
        return ()
    reader = Reader(source)
    collect(reader, text)
    return reader.result()
