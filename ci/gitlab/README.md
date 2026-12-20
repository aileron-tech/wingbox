# Wingbox Quality Gate for GitLab CI

Deterministic, offline code-graph quality gates for GitLab merge requests and branch pipelines (Wingbox `v0.26.2+`). Evaluates all 9 rule families and 42 rules (`arch`: `ARCH001`--`ARCH007`; `surfaces`: `SURF001`--`SURF005`; `coverage`: `COV001`--`COV003`; `wiring`: `INSP001`/`INSP002`/`INSP004`; `risk`: `RISK001`--`RISK006`; `test-integrity`: `TEST001`--`TEST003`; `security`: `SEC001`--`SEC007`; `infra`: `INFRA001`--`INFRA004`; `quality`: `COMP001`/`COMP002`/`DUP001`/`DEAD001`) with tiered `--block-rules`/`--fail-on` enforcement and emits native GitLab Code Quality reports (`gl-code-quality-report.json`) alongside JSON and Markdown MR summaries with collapsible code-fix examples.

## Usage: Monorepo Root

```yaml
include:
  - local: "ci/gitlab/wingbox-quality-gate.yml"

wingbox:quality-gate:
  variables:
    WINGBOX_CHECKS: "all"
    WINGBOX_COVERAGE_REPORTS: "coverage.xml"
    WINGBOX_STRICT: "false"
```

## Usage: Per-Service Jobs Inside a Monorepo

```yaml
include:
  - local: "ci/gitlab/wingbox-quality-gate.yml"

billing-service:quality-gate:
  extends: .wingbox-service-quality-gate
  variables:
    WINGBOX_SERVICE_DIR: "services/billing-service"
    WINGBOX_COVERAGE_REPORTS: "services/billing-service/coverage/lcov.info"
    WINGBOX_STRICT: "true"
```

## Variables

| Variable | Default | Description |
| --- | --- | --- |
| `WINGBOX_ROOT` | `.` | Repository or project root directory. |
| `WINGBOX_SERVICE_DIR` | `""` | Optional service subdirectory to scope changed files in monorepo pipelines. |
| `WINGBOX_CHECKS` | `all` | Comma-separated check families (`arch`, `surfaces`, `coverage`, `wiring`, `risk`, `test-integrity`, `security`, or `all`). |
| `WINGBOX_DIFF_REF` | auto | Git ref to diff against (auto-detects `origin/$CI_MERGE_REQUEST_TARGET_BRANCH_NAME` on MRs). |
| `WINGBOX_COVERAGE_REPORTS` | `""` | Space-separated dynamic coverage paths (LCOV, Cobertura XML, Go `cover.out`, Jest JSON, `coverage.py` JSON). |
| `WINGBOX_DEPTH` | `2` | Blast-radius hop depth for impact-surface coverage (`COV002`). |
| `WINGBOX_INCLUDE_SURFACES` | `true` | Include 3-surface API/frontend/DB consumers in impact coverage. |
| `WINGBOX_MIN_DIFF_COVERAGE` | `""` | Minimum diff symbol coverage ratio in `[0.0, 1.0]`. |
| `WINGBOX_MIN_IMPACT_COVERAGE` | `""` | Minimum impact-surface coverage ratio in `[0.0, 1.0]`. |
| `WINGBOX_MAX_BLAST_RADIUS` | `20` | Transitive dependent threshold for `RISK001`. |
| `WINGBOX_STRICT` | `false` | Exit `1` when findings or coverage threshold breaches occur. |
| `WINGBOX_OFFLINE` | `0` | Set to `"1"` on air-gapped runners with pre-installed `wingbox` to disallow `pip install`. |
| `WINGBOX_VERSION` | `""` | Optional pinned Wingbox version (for example `0.25.0`). |
| `WINGBOX_CODEQUALITY_REPORT` | `gl-code-quality-report.json` | Output path for the GitLab Code Quality report artifact. |

## Outputs & Exit Codes

- Artifacts: `gl-code-quality-report.json` (uploaded under `artifacts.reports.codequality`), `wingbox-gate.json`, and `wingbox-gate.md`.
- Exit codes: `0` clean or warning-only mode, `1` `--strict` failure, `2` invalid arguments, `3` missing code graph, unreadable coverage report, or missing `wingbox` binary when `WINGBOX_OFFLINE=1`.
