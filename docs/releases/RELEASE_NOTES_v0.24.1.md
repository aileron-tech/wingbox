# Wingbox 0.24.1

**Release date:** 2026-12-19

## Fixes

- **`.wingbox/config.yaml` top-level `security:` and `infra:` sections:** added `"security"` and `"infra"` to `allowed_file_keys` in `scripts/architecture/config.py:parse_config` (with mapping validation) so `wingbox build`, `wingbox impact`, `wingbox search`, and auto-refresh work cleanly when a repository configures `security:` or `infra:` blocks for `wingbox gate`.

## Upgrade

```bash
pipx upgrade wingbox
# or: brew upgrade wingbox
# or: uv tool upgrade wingbox
```
