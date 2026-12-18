# Wingbox 0.23.0

## Highlights

### Deterministic Quality Gates for Automated Pipelines (`wingbox gate` / `wingbox coverage gate`)
Single offline command running 7 graph-native verification families (25 rules) across TypeScript/JS, Python, Go, Rust, C#, Java, and C/C++:
- **Architecture & Safety Isolation (`ARCH001`–`ARCH006`):** layer/boundary/deep-import rules plus transitive isolation for explicitly marked safety/pure modules.
- **3-Surface Contract Drift (`SURF001`–`SURF004`):** backend API, frontend API, DB access drift, and breaking removed/renamed exports with active cross-file callers.
- **Impact-Surface Coverage (`COV001`–`COV003`):** newly added public symbol test coverage, barrel-filtered blast-radius coverage (including 3-surface consumers), and missing affected tests against LCOV/Cobertura/Go/Jest/`coverage.py` artifacts.
- **Wiring Integrity (`INSP001`, `INSP002`, `INSP004`):** diff-scoped barrel drift, orphan new exports, and unreachable route/handler modules.
- **Change Risk (`RISK001`–`RISK003`):** hub blast-radius escalation, disconnected scope-creep detection, and restricted-layer third-party dependency guard.
- **Test Integrity & Anti-Cheat (`TEST001`–`TEST003`):** deleted/skipped tests, `.wingbox/` policy/baseline or strictness tampering, and mock-only new tests.
- **Graph Security Parity (`SEC001`–`SEC002`):** sibling route auth middleware parity and newly added transitive sink paths from sensitive modules.

### Native CI Outputs & Platform Templates (`ci/`)
- `--format json|sexp|human|github|gitlab|azure|sarif|markdown` with deterministic fingerprints and exit codes `0/1/2/3`.
- **GitHub Actions / Marketplace:** `ci/github-action/action.yml` (`::warning`/`::error`, sticky PR comment, SARIF 2.1.0).
- **GitLab CI:** `ci/gitlab/wingbox-quality-gate.yml` (`gl-code-quality-report.json`, monorepo & per-service support).
- **Azure DevOps:** `ci/azure-devops/vss-extension.json` (`##vso[task.logissue ...]`, air-gapped self-hosted agent / `.vsix` support).
- **MCP:** read-only `quality_gate` tool added to `wingbox mcp`.

### Fast BM25 + Trigram / Jaro-Winkler Fuzzy Search
- Replaced Levenshtein scans across `words.py`, `code_graph_search.py`, and `lang/purpose.py` with identifier-aware Okapi BM25 + inverted-trigram / Jaro-Winkler / subsequence acronym matching (>400x faster on 10k-term lookup, sub-millisecond search on 10k-file corpora).
