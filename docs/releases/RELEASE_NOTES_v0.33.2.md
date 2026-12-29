# Wingbox 0.33.2

### Changes

- `analyze` lists JavaScript and TypeScript module bindings from object and array destructuring at their declaration lines. A renamed property appears under the local name.

### Fixes

- Compact decimal conditionals such as `w > 470?.71:.72` no longer cause a partial parse warning. Optional chains still work and syntax errors still produce warnings.
- Importers can follow explicitly exported destructured names and aliases. Private bindings stay local.

Run `wingbox build .` to refresh the graph, then `wingbox analyze path/to/file.mjs` to see the names.
