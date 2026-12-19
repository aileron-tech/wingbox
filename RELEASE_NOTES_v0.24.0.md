# Wingbox 0.24.0

**Release date:** 2026-12-19

## Highlights

### 8th Quality Gate Family: Pre-Deploy Infrastructure Gates (`--checks infra`, `INFRA001`--`INFRA004`)

- **`INFRA001` (NetworkPolicy Overlay Parity):** flags `NetworkPolicy` manifests present in `dev` overlays that are missing in `stage` or `prod*` overlays.
- **`INFRA002` (Pod/Container `securityContext`):** checks `runAsNonRoot: true`, `allowPrivilegeEscalation: false`, `capabilities.drop: ["ALL"]`, and `automountServiceAccountToken: false` with Kustomize strategic-merge patch awareness.
- **`INFRA003` (RBAC Least Privilege):** flags `Role`/`ClusterRole` grants for `secrets` CRUD and `pods/exec` or `pods/attach`.
- **`INFRA004` (Caddyfile Security Headers & CORS):** checks `Strict-Transport-Security`, `X-Frame-Options`, `X-Content-Type-Options`, `Referrer-Policy`, and insecure `http://` CORS regexes paired with `Access-Control-Allow-Credentials: true`.

### Graph-Native Security Gates (`SEC003`--`SEC007`) & Strict Wire Drift (`SURF005`)

- **`SEC003` (Default-Deny Auth Surface & `MiddlewareConsumer.exclude`):** closes the `SEC001` blind spot on completely unguarded controllers (0% guarded siblings), sensitive/internal routes, `/webhook*` endpoints without HMAC signature verification, and chained NestJS `MiddlewareConsumer.exclude(...)`.
- **`SEC004` (Tenant-Scope Graph Check):** traces non-public API routes to data-access sinks lacking `workspaceId`/`userId` or configured `tenant-scope` helpers.
- **`SEC005` (Unsanitized Error Disclosure):** catches `catch`/HTTP client errors flowing into HTTP responses or `processing_error` without configured `sanitizer`.
- **`SEC006` (AST Secret/PII Sink Check):** inspects arguments to `logger.*`, `console.*`, and `Sentry.capture*` for unredacted secret identifiers (`botToken`, `apiKey`, `authorization`, `cookie`, `password`, `editToken`, `x-run-capability`).
- **`SEC007` (Agent Tool Boundary Guard):** checks registered AI tools for chroot/isolation wrappers and `BUILT_IN_TOOL_EFFECTS` entries (object literals, `new Map([...])`, and spread helpers).
- **`SURF005` (Cross-Service `.strict()` Wire Drift):** warns when producer DTO/NATS payload additions risk breaking `.strict()` Zod consumers.

### Tiered CI Enforcement & Signal-to-Noise Fixes

- **`--block-rules` & `--fail-on`:** native exit-code policy on `wingbox gate` (e.g. `--block-rules SEC001,SEC002,SEC003,SEC006,INFRA001,INFRA002,INFRA003,INFRA004,TEST001,TEST002,SURF004,RISK003`) without needing external JSON post-processing.
- **Native Tiered Markdown (`--format markdown`):** groups findings into `#### Must Fix (Blocking)` and `#### Security & Architecture Hardening Hints (Advisory)` ready for PR/MR comments.
- **Lower CI Noise:** `COV001` credits transitive coverage of `private` methods via covered `public` methods and skips pure re-exports; `TEST001` downgrades replaced module tests to `info` (`test-replaced`); leading dot-directory paths (`.k8s/`, `.github/`) are preserved across all 8 output formats.
- **Linter Hygiene:** `wingbox build` creates `.wingbox/.gitignore` and warns when `biome.json` does not ignore `.wingbox/`.

## Upgrade

```bash
pipx upgrade wingbox
# or: brew upgrade wingbox
# or: uv tool upgrade wingbox
```
