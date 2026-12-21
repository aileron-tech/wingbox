"""Validate literal JSON reads against the current local files in the graph."""
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

if __package__:
    from .lang.operations.json_refs import loads
    from .lang.operations.shape import mismatch, parse_shape
else:
    from lang.operations.json_refs import loads
    from lang.operations.shape import mismatch, parse_shape


@dataclass(frozen=True)
class Issue:
    file: str
    line: int
    path: str
    reference: str
    kind: str


def issues(root: str, files: Iterable[str], known: set[str], read: Callable[[str], str | None]) -> Iterator[Issue]:
    targets = {p for p in known if p.lower().endswith(".json")}
    if not targets:
        return
    base = Path(root).resolve()
    seen = set()
    shapes = {}
    for file in sorted(set(files)):
        if not file.endswith((".py", ".js", ".jsx", ".ts", ".tsx", ".cjs", ".mjs", ".cts", ".mts")):
            continue
        if file not in known or not (base / file).is_relative_to(base) or (base / file).resolve() != base / file:
            continue
        for binding in loads(file, read(file) or ""):
            target = binding.file
            if target not in targets or (base / target).resolve() != base / target:
                continue
            if target not in shapes:
                shapes[target] = parse_shape(read(target) or "")
            shape = shapes[target]
            if shape is None:
                continue
            for access in binding.reads:
                problem = mismatch(shape, access.path)
                if problem is None:
                    continue
                path, kind = problem
                issue = Issue(file, access.line, path, target, kind)
                if issue not in seen:
                    seen.add(issue)
                    yield issue
