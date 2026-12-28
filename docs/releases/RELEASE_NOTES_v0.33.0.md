# Wingbox 0.33.0

### Changes

- **Local infrastructure and script tracing (`#240`):** indexes literal local dependencies in Shell, PowerShell, Dockerfile, Docker Compose, Kubernetes, Kustomize, Helm, and Terraform. Infrastructure is reported on its own `infra` surface and separated in `map.html`, while SQL remains on `data-access`.
- **Local JSON consumer tracking and `JSON001`:** follows literal `.json` imports and reads in Python, JavaScript, and TypeScript without indexing unrelated JSON files or copying data values into graph or gate outputs. Flags missing keys and invalid scalar dereferences at their call sites and refreshes on JSON-only edits in `wingbox gate --watch`.
- **Loop query and container base-image checks (`PERF003`, `INFRA005`):** reports per-item database queries inside loops (`PERF003`) and floating Docker base images (`INFRA005`) with file and line locations under `wingbox gate --checks infra,quality`.

Run `wingbox build .` after upgrading to rebuild the graph with infrastructure, script, and JSON tracking (`CACHE_SCHEMA_VERSION` bumped to 11).
