# Wingbox v0.29.1

Wingbox 0.29.1 adds the air-gapped, read-only `wingbox audit [PATH] --out DIR` evaluation command and a non-root container image (`ghcr.io/aileron-tech/wingbox-cli:0.29.1`, `linux/amd64` and `linux/arm64`).

### Highlights
- `wingbox audit [PATH] --out DIR`: copies repository sources into a temporary folder under `DIR` (leaving `PATH` untouched, compatible with `-v /repo:/repo:ro` and `--network none`), borrows git history safely via `objects/info/alternates`, and writes `index.html`, `map.html`, `gate.json`, and `audit-summary.json`.
- Actionable Executive Audit Report (`index.html`): detects `owner/repo` from Git remote (or `--name`), ranks highest-risk files by churn, 2-hop blast radius, uncovered symbol share, and gate findings with ready-to-run commands, includes plain-English rule titles from `RULE_CATALOG`, sample `file:line` findings, and pure-CSS visual bars (zero JS, zero external resources).
- Non-root Docker image (`wingbox`, uid 10001) keeping `ENTRYPOINT ["wingbox"]` and `CMD ["build", "."]`.
- Guards the CI savings section when a repository has no test files.

```bash
mkdir -p audit && docker run --rm --network none \
  -v "$PWD":/repo:ro -v "$PWD/audit":/out \
  ghcr.io/aileron-tech/wingbox-cli:0.29.1 audit /repo --out /out --ci-minutes 35
```
