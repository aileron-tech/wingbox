# Wingbox 0.22.0

## Highlights

### Bidirectional Test Coverage Module (`wingbox coverage`)
Static + optional dynamic test coverage tracing in both directions, 100% read-only:
- `wingbox coverage for <file | file::symbol | symbol>` ranks direct and transitive covering tests by specificity.
- `wingbox coverage of <test_file>` traces which production modules and symbols a test covers.
- `wingbox coverage gaps [<file | file::symbol | symbol>] [--diff [REF]]` reports uncovered files, changed symbols in a diff, uncovered symbols with exact line spans in a file, or per-symbol uncovered ranges.
- `--from REPORT` supports LCOV (`lcov.info`), Cobertura XML (with XXE rejection), Go `cover.out`, Jest/Vitest/Istanbul `coverage-final.json`, and Python `coverage.py` JSON (including per-test `contexts`).

### Structured Symbol Spans and Exact `end_col`
- `wingbox usages <symbol> --json` now emits exact 1-based exclusive `end_col` across Python, TypeScript/JavaScript, Rust, C#, C, and C++ (preserving `--sexp` byte-for-byte).
- `wingbox find_function <name> --json` and `wingbox find_type <name> --json` expose structured span metadata alongside existing `facts`.
