# Wingbox 0.21.0

Wingbox 0.21.0 introduces the deterministic **3-Surface Tracking System** (`wingbox surfaces` and `wingbox inspect --check surfaces`) with per-service microservice scoping and ships comprehensive **C#/.NET static analysis, symbol query, extension method, and DI impact fixes** (#225).

## Highlights

- **3-Surface Tracking System (`SURF001`..`SURF003`)**: Pure static extraction and cross-surface drift checking across Backend API, Frontend API, and Data Access surfaces (TypeScript/JS, Python, Go, Rust, SQL, Prisma, OpenAPI), supporting S-expression, `--json`, and `--human` outputs:
  - `SURF001` (`orphan-frontend-call`): detects frontend calls without a matching backend route or OpenAPI endpoint, with closest backend route suggestions.
  - `SURF002` (`surface-contract-impact`): reports cross-surface frontend callers and SQL/ORM query dependents when `--files` or `--diff` edits a backend route or schema/model file.
  - `SURF003` (`data-access-leak`): detects data-access capability leaks (`sql`, `db-client`, `filesystem`, including Rust capabilities) in forbidden layers as well as cross-service shared-database queries.
- **C#/.NET Symbol Positions & Method Spans (#225)**: Adds `csharp_use_positions` and exact method spans (including interface methods) so `usages`, `find_function`, `source`, and `diff_functions` report exact `line:col` positions and line ranges across C# codebases.
- **C# Extension Methods, Nested Types & DI Interface Impact (#225)**: Emits dependency edges for `this T ...` extension methods in imported namespaces, indexes nested types (`Outer.Middle.Nested`), eliminates false-positive `IMPORTS` edges from namespace segments / PascalCase members, and propagates `impact` / `affected-tests` on C# implementations through implemented interfaces (`:basis implements-interface`).
- **C# `wingbox init` & `REPORT.md` Deduplication (#225)**: Prevents `Interfaces/` folders from being misclassified as presentation `interface` layers and removes duplicate `(from, to, rule)` rows from `REPORT.md`.

## Verification

- Verified `tests/test_surfaces.py` (11/11), `tests/test_csharp_issue225.py` (8/8), `tests/test_csharp_language.py` (5/5), `tests/test_review_wp9_mcp_ci_docs.py` (including `REQ-DOC-013`), and assurance/release-integrity suites.
- Empirically verified all 7 points of issue #225 on live `jasontaylordev/CleanArchitecture` and the minimal 3-file `.csproj` repro.
- Reproducible wheel, sdist, CycloneDX SBOM, and `SHA256SUMS` built with `uv build` and `tools/release_files.py`.
