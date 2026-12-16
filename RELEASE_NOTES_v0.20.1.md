# Wingbox 0.20.1

Wingbox 0.20.1 adds two high-signal static inspections built on the local code graph — barrel/sibling export checking and reverse-dependency affected-test discovery — along with post-0.20.0 CI and parser-loading fixes.

## Highlights

- **Barrel / Sibling Export Inspection (`wingbox inspect`)**: Detects source files in directories whose siblings are re-exported by a barrel/facade (`index.{ts,tsx,mts,cts,js,jsx,mjs,cjs}`, `__init__.py`, `mod.rs`) when the file itself is missing from that barrel (`INSP001`). Works without `.wingbox/config.yaml`, supports live on-disk overlay for newly created or edited files, applies high-SNR guards against non-exporting entrypoints, tests, mocks, and selective facades (`--min-coverage`), and supports `--files`, `--diff [REF]`, `--strict`, and `--format sexp|json|human`.
- **Affected-Test Inspection (`wingbox affected-tests`)**: Runs multi-source reverse-dependency BFS from one or more edited source files (with C/C++ paired-header expansion and cycle safety) to list affected test files deterministically grouped into `direct` (distance 1) and `transitive` (distance >= 2), with `--depth`, `--files`, `--diff [REF]`, and `--format sexp|json|human`.
- **Post-0.20.0 Hardening**: Fixes lazy tree-sitter Node/Parser imports, plugin sync metadata, Schema v2 test coverage, and `map-request` workflow checks.

## Verification

- Inspection, plugin, release-integrity, architecture, assurance-doc, and English-only unit tests pass under Python 3.13.
- `python3 tools/sync_plugin.py --check` and `python3 tools/requirements_index.py --check` exit 0.
- Reproducible wheel and sdist build verified with `uv build` and `tools/release_files.py`.
