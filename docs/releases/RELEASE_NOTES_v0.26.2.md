# Wingbox v0.26.2

## Highlights

- **Undeclared External Dependency Import Gate (`RISK006` in `wingbox gate --checks risk`):**
  - Compares external imports in both production and test files against `pyproject.toml`/`requirements*.txt`, `package.json` (+ `tsconfig.json` paths), `Cargo.toml`, and `go.mod`.
  - Ignores stdlib/builtins, local packages, well-known PyPI aliases (`pyyaml -> yaml`), and `try:`-guarded optional imports; renders collapsible `<details>` Markdown fix examples in `--format markdown`.
- **All 42 Rules Blockable via `--block-rules`:**
  - Added `RISK004`--`RISK006`, `COMP001`--`COMP002`, `DUP001`, and `DEAD001` to `_GATE_ALLOWED_RULES` across all 9 gate families.
- **Stdlib `unittest` Test Suite Compatibility:**
  - Converted `test_dispatch_roots.py`, `test_git_risk_gates.py`, and `test_infra_gates.py` to pure stdlib `unittest.TestCase` so CI runs cleanly without `pytest`.
