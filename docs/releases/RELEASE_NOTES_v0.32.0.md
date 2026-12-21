# Wingbox v0.32.0

Run `wingbox build .` to trace local dependencies in Shell, PowerShell, SQL,
Dockerfiles, Compose, Kubernetes, Kustomize, Helm and Terraform. Open the map
to inspect Infrastructure separately from Data Access, which includes SQL.
Use `wingbox impact` or `wingbox impact-report` to follow the affected files.

Run `wingbox gate --watch --checks infra,quality` to see warnings by file and line.

- INFRA005 flags base images without a tag or with the latest tag.
- PERF003 flags queries inside loops. Check query counts at runtime to confirm N+1.
- JSON001 checks literal field paths against the structure of local JSON files
  loaded by Python, JavaScript and TypeScript.

The analysis follows static references. Dynamic paths, generated manifests
and ambiguous resource names may leave gaps in the graph.
