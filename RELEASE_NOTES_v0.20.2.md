# Wingbox 0.20.2

Wingbox 0.20.2 fixes the polyglot in-memory overlay used by `wingbox arch check --files` and `--diff` so local dependency resolution works accurately across Go, Rust, Python, TypeScript/JavaScript, C/C++, Java, C#, Ruby, PHP, Dart, and Pascal without requiring a full graph rebuild or importing tree-sitter.

## Highlights

- **Go `--files` Overlay Resolution**: Parses `go.mod` module paths (including nested monorepo modules) and resolves single and block `import` statements to all non-test `.go` files in the target package directory on disk or in the graph, catching `ARCH001..ARCH005` violations that previously fell back to external `pkg:go/...` edges.
- **Rust `--files` Overlay Resolution**: Parses `Cargo.toml` packages and workspaces (using stdlib `tomllib`), expands single-line and multiline nested `use` trees, out-of-line `mod` declarations, and inline qualified `crate::`/`super::` paths, tracks inline `mod { ... }` nesting depth (preventing `#[cfg(test)] mod tests { use super::*; }` false positives), and resolves symbols via deepest-prefix module lookup while preserving Rust lifetimes and raw strings during comment stripping.
- **Full Polyglot Overlay Coverage**: Extends the pure-Python overlay extractor (`scripts/architecture/overlay_imports.py`) with `tsconfig.json` `paths`/`baseUrl` resolution for TypeScript/JS, PEP 420 namespace-package and multiline `from ... import (...)` support for Python, and native import resolution for C/C++ (`#include` + `CMakeLists.txt`), Java, C#, Ruby, PHP (PSR-4 `composer.json`), Dart (`pubspec.yaml`), and Pascal.
- **Exact Line Reporting and Path Normalization**: Fixes line-start regex matching across blank lines for accurate violation line numbers, normalizes `--files` paths with `realpath` and `cwd` fallback, and preserves Rust lifetimes/raw strings in `wingbox inspect` `mod.rs` barrel analysis.

## Verification

- Added 13 deterministic polyglot overlay regression tests (`tests/test_arch_overlay_polyglot.py`) covering end-to-end `wingbox arch check --files --no-refresh --json` on TypeScript, Python, Go, and Rust plus unit coverage for C/C++, Java, C#, Ruby, PHP, Dart, Pascal, and zero tree-sitter import guarantees.
- Verified docs, assurance, plugin, release-integrity, English-only, arch, and inspection test suites plus `tools/sync_plugin.py --check` and `tools/requirements_index.py --check`.
- Reproducible wheel, sdist, CycloneDX SBOM, and `SHA256SUMS` built with `uv build` and `tools/release_files.py`.
