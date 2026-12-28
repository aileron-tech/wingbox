"""SQL language support for schema migrations, views, and Data Access impact analysis."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from ..interface import (
    BoundLanguage,
    DiscoveryExclusions,
    FileResult,
    LanguageDependency,
)
from .bridge import enrich_with_sql_dependencies
from .parser import parse_sql


@dataclass(frozen=True)
class BoundSqlLanguage:
    path_to_id: Mapping[str, str]

    def resolve_import(self, import_name: str, source_path: str) -> str | None:
        del import_name, source_path
        return None

    def resolve_additional_imports(self, result: FileResult) -> tuple[str, ...]:
        del result
        return ()


@dataclass(frozen=True)
class SqlLanguage:
    name: str = "sql"
    result_languages: tuple[str, ...] = ("sql",)
    lsp_result_languages: tuple[str, ...] = ()
    project_config_names: tuple[str, ...] = ()
    lsp_command: tuple[str, ...] = ()
    lsp_label: str = "SQL"
    display_name: str = "SQL"
    cli_label: str = "sql"
    dependencies: tuple[LanguageDependency, ...] = ()
    source_extensions: tuple[str, ...] = (".sql",)

    def accepts_file(self, file_name: str) -> bool:
        return file_name.casefold().endswith(self.source_extensions)

    def accepts_project_config(self, file_name: str) -> bool:
        del file_name
        return False

    def parse(
        self,
        path: str,
        content: str,
        repo: str,
        mtime: float,
    ) -> FileResult:
        return parse_sql(path, content, repo, mtime)

    def bind(
        self,
        root: str,
        path_to_id: Mapping[str, str],
        discovery_exclusions: DiscoveryExclusions,
    ) -> BoundLanguage:
        del root, discovery_exclusions
        return BoundSqlLanguage(path_to_id=path_to_id)

    def normalize_module_id(self, relative_path: str) -> str:
        if relative_path.casefold().endswith(".sql"):
            return relative_path
        raise ValueError(f"SQL module path has unsupported extension: {relative_path}")

    def output_language_code(self, result_language: str) -> str:
        if result_language != "sql":
            raise ValueError(f"Unsupported SQL result language: {result_language}")
        return "sql"

    def lsp_language_id(self, path: str) -> str:
        del path
        return "sql"


SQL_LANGUAGE = SqlLanguage()

__all__ = ["BoundSqlLanguage", "SQL_LANGUAGE", "SqlLanguage", "enrich_with_sql_dependencies", "parse_sql"]
