"""Inventory of infrastructure resources, separate from API and database facts."""
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Iterator, Optional

if "." in __package__:
    from ..lang.operations import dockerfile, infra_items, manifest_candidate, yaml_candidate
else:
    from lang.operations import dockerfile, infra_items, manifest_candidate, yaml_candidate


@dataclass(frozen=True)
class InfraEntry:
    service: str
    file: str
    line: int
    kind: str
    name: str
    key: str
    depends_on: tuple[str, ...]
    paths: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {"service": self.service, "file": self.file, "line": self.line,
                "kind": self.kind, "name": self.name, "key": self.key,
                "dependsOn": list(self.depends_on), "paths": list(self.paths)}


def candidate(path: str) -> bool:
    return dockerfile(path) or path.endswith(".tf") or yaml_candidate(path)


def inventory(files: Iterable[str], read: Callable[[str], Optional[str]],
              service: Callable[[str], str]) -> Iterator[InfraEntry]:
    files = tuple(files)
    charts = {Path(f).parent for f in files if Path(f).name == "Chart.yaml"}
    for path in files:
        if not candidate(path):
            continue
        text = read(path)
        if not text:
            continue
        if yaml_candidate(path):
            location = Path(path)
            in_chart = any(parent in charts for parent in location.parents)
            if not manifest_candidate(location, in_chart, text[:16384]):
                continue
        try:
            items = infra_items(path, text)
        except ValueError:
            # The builder records parser errors. Do not retain partial YAML facts.
            continue
        for item in items:
            yield InfraEntry(service(path), path, item.line, item.kind, item.name, item.key,
                             item.depends, item.paths)
