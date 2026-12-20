# Wingbox v0.26.0

## Highlights

- **Zero-LSP Function-to-Function Callers & Minimal Dependency Slice (`wingbox callers`, `wingbox slice`):**
  - Resolves multi-hop function-level callers (`caller_mod::caller_fn @ file:line:col`) and outgoing callees offline across all supported languages without running a language server.
  - Extracts minimal self-contained dependency slices (definition span, source code, callers, callees, dependencies) in S-expression, typed `--json`, or `--human` format.
  - Supports anonymous `export default [async] function (...)` handlers with multi-line TypeScript parameter and `Promise<{...}>` return-type annotations.
- **2-Level Namespaced `dispatch_roots` (`ctx.fns.<ns>.<fn>`):**
  - Extends `dispatch_roots` to resolve both 1-level (`ctx.fns.appendMessage()`) and 2-level namespaced (`ctx.fns.session.appendMessage()`, `ctx.fns.agent.run()`) calls against named exports and default-exported file-stem handlers, disambiguating colliding names via namespace.
- **Graph-Backed Polyglot Dead Code Detection (`wingbox dead`, `DEAD001`):**
  - Finds unused exports (`unreferenced` vs `export-only-internal`) across all languages while respecting `dispatch_roots` callers, wildcard/namespace imports, barrels, tests, decorators, and `package.json` entrypoints.
- **9th Quality Gate Family (`wingbox quality`, `wingbox gate --checks quality` — `COMP001`, `COMP002`, `DUP001`, `DEAD001`):**
  - `COMP001`: mixed `&&`/`||` (and Python `and`/`or`) boolean precedence hazards.
  - `COMP002`: high cyclomatic complexity (`>= 15`) and deep nesting (`>= 5`) hotspots per function.
  - `DUP001`: token-normalized structural code clone detection across TS/JS, Python, Rust, Go, Java, C#, Ruby, PHP, C/C++, Dart, and Pascal.
  - All 4 rules emit collapsible `<details>` Markdown fix examples in `--format markdown` and support optional `.wingbox/config.yaml` `quality:` thresholds.
- **CI Partial-Clone Fix for `RISK004`/`RISK005`:**
  - Passes `--no-renames` to `git log --name-only`, avoiding promisor blob fetches on `--filter=blob:none` and shallow CI clones (~50ms over 450+ commits).
