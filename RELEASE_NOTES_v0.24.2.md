# Wingbox 0.24.2

**Release date:** 2026-12-19

## Highlights

- **Actionable Code-Fix Examples in GitHub/GitLab Markdown Comments (`--format markdown`):** each rule group in `#### Must Fix (Blocking)` and `#### Security & Architecture Hardening Hints (Advisory)` now includes a collapsible `<details><summary>Fix example (<code>RULE</code>)</summary>` fenced code block tailored to the rule and file language (`ts`, `python`, `go`, `yaml`, `caddyfile`, `bash`) — covering `SEC001`--`SEC007`, `INFRA001`--`INFRA004`, `SURF004`--`SURF005`, `COV001`--`COV003`, `INSP001`--`INSP004`, `TEST001`--`TEST003`, and `ARCH*`.

## Upgrade

```bash
pipx upgrade wingbox
# or: brew upgrade wingbox
# or: uv tool upgrade wingbox
```
