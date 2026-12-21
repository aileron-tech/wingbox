# Wingbox 0.23.0

**Release date:** 2026-12-18

## Highlights

### Deterministic Quality Gates (`wingbox gate` and `wingbox coverage gate`)

Single offline, read-only command running **7 graph-native verification families (25 rules)** across TypeScript/JS, Python, Go, Rust, C#, Java, and C/C++ without executing project code or calling external LLMs:

- **Architecture & Safety Isolation (`arch`: `ARCH001`–`ARCH006`, plus `ARCH007` required-edge checks):** layer, forbid, closed allowlist, deep-import, cycle, and required-edge rules plus transitive sink isolation for explicitly isolated modules (`safety_isolated`, `pure`, `no-io`).
- **3-Surface Contract Drift (`surfaces`: `SURF001`–`SURF004`):** backend API, frontend API, and data-access drift (building on `v0.21.0` 3-Surface Tracking) plus breaking removed/renamed exported symbols with active cross-file callers (`SURF004`).
- **Impact-Surface Coverage (`coverage`: `COV001`–`COV003`):** newly added/modified public symbol coverage (requiring explicit symbol references in tests), barrel-filtered blast-radius coverage (including 3-surface consumers), and unexecuted high-signal affected tests against LCOV, Cobertura XML, Go `cover.out`, Jest/Vitest JSON, and `coverage.py` JSON artifacts (building on `v0.22.0` Bidirectional Impact Coverage).
- **Wiring Integrity (`wiring`: `INSP001`, `INSP002`, `INSP004`):** diff-scoped barrel export drift, unreferenced newly exported symbols with zero callers, and unreachable newly added route/handler modules.
- **Change Risk (`risk`: `RISK001`–`RISK003`):** high-blast-radius hub escalation (`--max-blast-radius`, default `20`), disconnected scope-creep detection, and new third-party dependencies in restricted core/safety layers.
- **Test Integrity & Anti-Cheat (`test-integrity`: `TEST001`–`TEST003`):** deleted or skipped tests (`.skip`, `xit`, `@pytest.mark.skip`, `t.Skip`, `#[ignore]`), `.wingbox/` policy/baseline or strictness config tampering, and mock-only new tests covering zero changed production files.
- **Graph Security Parity (`security`: `SEC001`–`SEC002`):** sibling route auth/guard middleware parity and newly introduced transitive flows from auth/secret/PII modules to unapproved external sinks.

### 8 CI & Machine Output Formats + Platform Integrations (`ci/`)

- **8 formats:** `--format json|sexp|human|github|gitlab|azure|sarif|markdown` with deterministic 32-character SHA-256 fingerprints, `--out PATH`, and exit codes `0` (clean/warning-only), `1` (`--strict` failure), `2` (invalid arguments), `3` (missing graph or unreadable coverage artifact).
- **GitHub Actions / Marketplace:** [`aileron-tech/wingbox-action`](https://github.com/aileron-tech/wingbox-action) and [`ci/github-action/action.yml`](../../ci/github-action/action.yml) (`::warning`/`::error` annotations, sticky PR comment, SARIF 2.1.0 upload).
- **GitLab CI:** [`ci/gitlab/wingbox-quality-gate.yml`](../../ci/gitlab/wingbox-quality-gate.yml) emitting native `gl-code-quality-report.json` for monorepo-root and per-service pipelines.
- **Azure DevOps:** [`ci/azure-devops/vss-extension.json`](../../ci/azure-devops/vss-extension.json) (`WingboxQualityGate@0`, `##vso[task.logissue ...]`, offline `.vsix` packaging for air-gapped enterprise and avionics self-hosted build agents).
- **MCP:** read-only `quality_gate` tool added to `wingbox mcp` (15 MCP tools total).

### Fast BM25 + Trigram / Jaro-Winkler Fuzzy Search (`scripts/fuzzy_bm25.py`)

- Replaced O(N*M) Levenshtein scans across `scripts/architecture/words.py`, `scripts/code_graph_search.py`, and `scripts/lang/purpose.py` with identifier-aware Okapi BM25 + inverted character trigram/bigram + Jaro-Winkler + acronym subsequence matching.
- **421.7x faster** than Levenshtein on 10,000-term fuzzy lookup (`4.43ms` vs `1869.71ms`), with `<0.15ms` queries on 10,000-file corpora.

### Verification, Real-World QA & Research

- **Test suite:** `1,323` passing tests across Wingbox.
- **Adversarial real-world QA:** verified on production monorepos (Element Web, ProtonMail WebClients, and NestJS/React microservices) plus a polyglot TypeScript/Python/Go/Rust matrix covering all 7 rule families, all 8 CI formats, and exit codes `0/1/2/3` with zero crashes, zero schema errors, and zero barrel fan-out leaks.
- **Research preprint:** [Zenodo record 25050530](https://zenodo.org/records/25050530).

## Upgrade

```bash
pipx upgrade wingbox
# or: brew upgrade wingbox
# or: uv tool upgrade wingbox
```

## Quick Example

```bash
wingbox build .
wingbox gate --diff origin/main --format human
wingbox gate --diff origin/main --checks arch,surfaces,coverage --from coverage.xml --strict --format github
wingbox coverage gate --diff --from lcov.info --min-diff-coverage 0.8 --strict --format sarif --out wingbox.sarif
```
