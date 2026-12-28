from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

try:
    from ...ts_source import DECLARATION_SUFFIXES
except ImportError:  # Loaded with scripts/ on sys.path.
    from ts_source import DECLARATION_SUFFIXES

from ..interface import (
    BoundLanguage,
    DiscoveryExclusions,
    FileResult,
    LanguageDependency,
)
from ..vue import NUXT_CONFIG_NAMES, VITE_CONFIG_NAMES
from .imports import BoundTypeScriptLanguage
from .javascript import (
    JAVASCRIPT_EXTENSIONS,
    is_bundled_javascript_name,
    is_javascript_file,
)


def parse_typescript_treesitter(
    path: str,
    content: str,
    repo: str,
    mtime: float,
) -> FileResult:
    from .parser import parse_typescript_treesitter as parse_typescript

    return parse_typescript(path, content, repo, mtime)


@dataclass(frozen=True)
class TypeScriptLanguage:
    name: str = "typescript"
    result_languages: tuple[str, ...] = ("typescript", "tsx", "javascript", "vue")
    lsp_result_languages: tuple[str, ...] = ("typescript", "tsx")
    project_config_names: tuple[str, ...] = ("tsconfig.json", "jsconfig.json") + VITE_CONFIG_NAMES + NUXT_CONFIG_NAMES
    lsp_command: tuple[str, ...] = ("typescript-language-server", "--stdio")
    lsp_label: str = "TS"
    display_name: str = "TypeScript"
    cli_label: str = "ts"
    dependencies: tuple[LanguageDependency, ...] = (
        LanguageDependency("tree-sitter", "0.25.2"),
        LanguageDependency("tree-sitter-typescript", "0.23.2"),
    )
    source_extensions: tuple[str, ...] = (".ts", ".tsx", ".mts", ".cts", ".vue") + JAVASCRIPT_EXTENSIONS

    def accepts_file(self, file_name: str) -> bool:
        if file_name.endswith(".vue"):
            return True
        if is_javascript_file(file_name):
            return not is_bundled_javascript_name(file_name)
        return file_name.endswith((".ts", ".tsx", ".mts", ".cts"))

    def accepts_project_config(self, file_name: str) -> bool:
        return file_name in self.project_config_names

    def parse(
        self,
        path: str,
        content: str,
        repo: str,
        mtime: float,
    ) -> FileResult:
        if path.endswith(".vue"):
            from ..vue import parse_vue_sfc

            return parse_vue_sfc(path, content, repo, mtime)
        return parse_typescript_treesitter(path, content, repo, mtime)

    def bind(
        self,
        root: str,
        path_to_id: Mapping[str, str],
        discovery_exclusions: DiscoveryExclusions,
    ) -> BoundLanguage:
        return BoundTypeScriptLanguage.create(
            root,
            path_to_id,
            discovery_exclusions,
        )

    def normalize_module_id(self, relative_path: str) -> str:
        # .mjs, .cjs, .mts, .cts and .vue keep their extension: .vue stays distinct from same-stem .js/.ts.
        if relative_path.endswith(DECLARATION_SUFFIXES + (".mjs", ".cjs", ".mts", ".cts", ".vue")):
            return relative_path
        for extension in (".tsx", ".ts", ".jsx", ".js"):
            if relative_path.endswith(extension):
                module_id = relative_path[: -len(extension)]
                break
        else:
            raise ValueError(
                f"Not a TypeScript or JavaScript module path: {relative_path}"
            )
        if module_id.endswith("/index") and extension != ".jsx":
            return module_id[: -len("/index")]
        return module_id

    def output_language_code(self, result_language: str) -> str:
        if result_language == "typescript":
            return "ts"
        if result_language == "tsx":
            return "tsx"
        if result_language == "javascript":
            return "js"
        if result_language == "vue":
            return "vue"
        raise ValueError(f"Unsupported TypeScript result language: {result_language}")

    def lsp_language_id(self, path: str) -> str:
        return "typescriptreact" if path.endswith(".tsx") else "typescript"


TYPESCRIPT_LANGUAGE = TypeScriptLanguage()


__all__ = [
    "TYPESCRIPT_LANGUAGE",
    "TypeScriptLanguage",
    "parse_typescript_treesitter",
]
