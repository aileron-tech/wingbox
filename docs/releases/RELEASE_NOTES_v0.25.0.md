# Wingbox v0.25.0

## Highlights

- **Service-Locator & Context-Object Call Resolution (`dispatch_roots`):** add `dispatch_roots: ["ctx.fns"]` (or any dotted root such as `this.services`) in `.wingbox/config.yaml` to resolve dynamic `<root>.<symbol>(...)`, `<root>?.<symbol>(...)`, and `<root>["<symbol>"](...)` call sites offline in sub-second latency. Populates both `CALLS` edges and exact `file:line:col` use positions so `wingbox impact`, `wingbox rdeps`, `wingbox usages`, and `wingbox gate` blast radius include all dispatched callers. No-op with zero overhead when omitted.
- **Offline Git Temporal Coupling & Churn Hotspots (`RISK004` & `RISK005` in `wingbox gate --checks risk`):**
  - `RISK004` detects historically co-changed companion files omitted from the current diff (`>= 3` co-changes, `>= 60%` ratio, excluding bulk commits `> 25` files and lockfiles/changelogs).
  - `RISK005` escalates high-churn hotspots (`>= max(10, 3 * repo_median)` recent commits) with downstream blast radius `>= 5`.
  - Both rules route strictly through `scripts/git_safe.py` (no hooks, no network fetch, short timeout, graceful no-op on shallow/non-git repos) and render collapsible `<details>` Markdown fix examples in `--format markdown`.
