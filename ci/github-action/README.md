# Wingbox Quality Gate GitHub Action

Deterministic, offline code-graph quality gates for pull requests (Wingbox `v0.26.2+`). Runs all 9 Wingbox gate families and 42 rules (`arch`: `ARCH001`--`ARCH007`; `surfaces`: `SURF001`--`SURF005`; `coverage`: `COV001`--`COV003`; `wiring`: `INSP001`/`INSP002`/`INSP004`; `risk`: `RISK001`--`RISK006`; `test-integrity`: `TEST001`--`TEST003`; `security`: `SEC001`--`SEC007`; `infra`: `INFRA001`--`INFRA004`; `quality`: `COMP001`/`COMP002`/`DUP001`/`DEAD001`) with tiered `--block-rules`/`--fail-on` enforcement and collapsible Markdown code-fix examples across 8 CI output formats without executing project code or calling external LLMs.

## Quick Start

```yaml
name: Wingbox Quality Gate

on:
  pull_request:

permissions:
  contents: read
  pull-requests: write

jobs:
  quality-gate:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - uses: aileron-tech/wingbox-action@v1
        with:
          checks: "all"
          strict: "false"
          comment: "true"
```

## Full CI Pipeline with Coverage and SARIF Code Scanning

```yaml
name: Wingbox Quality Gate (Strict + SARIF)

on:
  pull_request:

permissions:
  contents: read
  pull-requests: write
  security-events: write

jobs:
  quality-gate:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - name: Run unit tests with coverage
        run: pytest --cov=src --cov-report=xml:coverage.xml
      - name: Run Wingbox Quality Gate
        uses: aileron-tech/wingbox-action@v1
        with:
          checks: "arch,surfaces,coverage,wiring,risk,test-integrity,security"
          coverage-report: "coverage.xml"
          depth: "2"
          strict: "true"
          format: "github"
          comment: "true"
          sarif-file: "wingbox.sarif"
      - name: Upload SARIF to GitHub Code Scanning
        if: always()
        uses: github/codeql-action/upload-sarif@v3
        with:
          sarif_file: "wingbox.sarif"
```

## Inputs

| Input | Default | Description |
| --- | --- | --- |
| `checks` | `all` | Comma-separated check families (`arch`, `surfaces`, `coverage`, `wiring`, `risk`, `test-integrity`, `security`, or `all`). |
| `diff-ref` | auto | Git ref to diff against (auto-detects `origin/<base_ref>` on PRs). |
| `coverage-report` | `""` | Dynamic coverage file path(s), one per line (LCOV, Cobertura XML, Go `cover.out`, Jest JSON, `coverage.py` JSON). |
| `depth` | `2` | Blast-radius hop depth for impact-surface coverage (`COV002`). |
| `strict` | `false` | Exit 1 when any finding or coverage threshold breach occurs. |
| `format` | `github` | Primary stdout format (`github`, `json`, `sexp`, `human`, `gitlab`, `azure`, `sarif`, `markdown`). |
| `comment` | `true` | Post or update a sticky PR summary comment (`<!-- wingbox-quality-gate -->`). |
| `sarif-file` | `""` | Optional output path for SARIF 2.1.0 results. |
| `root` | `.` | Project root directory. |
| `include-surfaces` | `true` | Include 3-surface consumers in impact coverage. |
| `min-diff-coverage` | `""` | Minimum diff symbol coverage ratio in `[0.0, 1.0]`. |
| `min-impact-coverage` | `""` | Minimum impact-surface coverage ratio in `[0.0, 1.0]`. |
| `max-blast-radius` | `20` | Transitive dependent threshold for `RISK001`. |
| `wingbox-version` | `""` | Optional pinned Wingbox PyPI version. |
| `github-token` | `${{ github.token }}` | Token for posting sticky PR comments. |

## Outputs

| Output | Description |
| --- | --- |
| `status` | Gate result status (`pass`, `warn`, `fail`). |
| `findings-count` | Total number of reported findings. |
| `json-file` | Path to the generated JSON report. |
| `markdown-file` | Path to the generated Markdown summary. |
| `sarif-file` | Path to the generated SARIF 2.1.0 report (if requested). |
