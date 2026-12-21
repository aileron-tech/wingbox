"""File adapters for literal local dependencies in scripts and operations manifests."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
from typing import Mapping

from ..interface import DiscoveryExclusions, EntityPayload, FileResult
from ..source import detect_naming, file_hash
from .docker import docker
from .kubernetes import manifests
from .model import Item
from .shape import parse_shape
from .shell import scripts
from .sql import sql
from .terraform import terraform


def dockerfile(name: str) -> bool:
    base = os.path.basename(name).lower()
    return base == "dockerfile" or base.startswith("dockerfile.") or base.endswith(".dockerfile")


def yaml_candidate(name: str) -> bool:
    return name.lower().endswith((".yaml", ".yml", ".tpl")) or os.path.basename(name) == "Kustomization"


def manifest_candidate(path: Path, in_chart: bool, head: str) -> bool:
    """Only recognise manifests with a known layout or both Kubernetes keys."""
    name = path.name.lower()
    if name in ("chart.yaml", "kustomization", "kustomization.yaml", "kustomization.yml"):
        return True
    if re.fullmatch(r"(?:docker-)?compose(?:[.-][\w-]+)*\.ya?ml", name):
        return True
    if in_chart and (name.startswith("values") or "templates" in path.parts):
        return True
    return bool(re.search(r"(?m)^apiVersion:\s*\S+", head) and re.search(r"(?m)^kind:\s*\w+", head))


def manifest_file(path: str) -> bool:
    p = Path(path)
    chart = (p.name.lower().startswith("values") or "templates" in p.parts) and any(
        (d / "Chart.yaml").is_file() for d in p.parents)
    try:
        with p.open(encoding="utf-8-sig", errors="replace") as stream:
            return manifest_candidate(p, chart, stream.read(16384))
    except OSError:
        return False


def infra_items(path: str, text: str) -> tuple[Item, ...]:
    if dockerfile(path):
        return tuple(i for i in docker(text) if i.kind == "stage")
    if path.lower().endswith(".tf"):
        return tuple(terraform(text))
    if yaml_candidate(path):
        return tuple(manifests(path, text))
    return ()


@dataclass(frozen=True)
class LocalPaths:
    paths: Mapping[str, str]

    def resolve_import(self, import_name: str, source_path: str) -> str | None:
        if import_name.startswith("@") or os.path.isabs(import_name) or "*" in import_name:
            return None
        path = os.path.normpath(os.path.join(os.path.dirname(source_path), import_name))
        for candidate in (path, *(os.path.join(path, f) for f in ("kustomization.yaml", "kustomization.yml", "Kustomization"))):
            if candidate in self.paths:
                return self.paths[candidate]
        return None

    def resolve_additional_imports(self, result: FileResult) -> tuple[str, ...]:
        return ()


@dataclass(frozen=True)
class Adapter:
    name: str
    display_name: str
    source_extensions: tuple[str, ...]
    project_config_names = lsp_command = lsp_result_languages = dependencies = ()

    @property
    def result_languages(self) -> tuple[str, ...]:
        return (self.name,)

    @property
    def cli_label(self) -> str:
        return self.name

    @property
    def lsp_label(self) -> str:
        return self.display_name

    def accepts_file(self, name: str) -> bool:
        if self.name == "dockerfile":
            return dockerfile(name)
        if self.name == "json":
            return name.lower().endswith(".json")
        if self.name == "infra":
            return yaml_candidate(name)
        return name.lower().endswith(self.source_extensions)

    def accepts_project_config(self, name: str) -> bool:
        return False

    def normalize_module_id(self, relative_path: str) -> str:
        return relative_path

    def output_language_code(self, result_language: str) -> str:
        return self.name

    def lsp_language_id(self, path: str) -> str:
        return self.name

    def bind(self, root: str, path_to_id: Mapping[str, str], discovery_exclusions: DiscoveryExclusions) -> LocalPaths:
        return LocalPaths(path_to_id)

    def parse(self, path: str, content: str, repo: str, mtime: float) -> FileResult:
        if self.name in ("shell", "powershell"):
            items = tuple(scripts(content, self.name == "powershell"))
        elif self.name == "json":
            shape = parse_shape(content)
            if shape is None:
                raise ValueError("Invalid JSON data")
            items = ()
        elif self.name == "sql":
            items = tuple(sql(content))
        elif self.name == "dockerfile":
            items = tuple(docker(content))
        else:
            items = infra_items(path, content)
        lines: dict[str, list[int]] = {}
        entities: list[EntityPayload] = []
        for item in items:
            for ref in (*item.paths, *("@" + d for d in item.depends)):
                lines.setdefault(ref, []).append(item.line)
            if item.kind not in ("copy", "include", "query"):
                entities.append({"kind": "function" if item.kind == "function" else "variable",
                                 "name": item.name, "line": item.line})
        return FileResult(path=path, language=self.name, repo=repo, mtime=mtime, content_hash=file_hash(path),
                          imports=list(lines), import_lines=lines, exports_abstract=[], implements=[], extends=[],
                          purpose=self.display_name, naming_convention=detect_naming(path), has_validation=False,
                          entities=entities, imported_names=[], exported_names=[i.key for i in items if i.key])


ADAPTERS = (Adapter("shell", "Shell", (".sh", ".bash", ".zsh", ".fish")),
            Adapter("powershell", "PowerShell", (".ps1", ".psm1")),
            Adapter("sql", "SQL", (".sql",)), Adapter("terraform", "Terraform", (".tf",)),
            Adapter("dockerfile", "Dockerfile", (".dockerfile",)),
            Adapter("infra", "Infrastructure", ()), Adapter("json", "JSON", ()))
