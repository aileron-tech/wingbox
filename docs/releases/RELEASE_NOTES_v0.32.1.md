# Wingbox 0.32.1

### Changes

- **Nuxt 3/4 auto-imported Vue components (`#249`):** `wingbox build` and `wingbox impact` resolve unambiguous Nuxt component auto-imports statically from `app/components/` (Nuxt 4), `components/` (Nuxt 3), and optional local `.nuxt/components.d.ts` declarations, covering PascalCase, kebab-case, nested prefixes, and `Lazy*` tags without running project code. Auto-imported consumers are marked `:via refs :basis inferred (:renders <Component>)` instead of handwritten imports, explicit imports are not duplicated, and disabled (`components: false`), layered (`extends`), custom, ambiguous, or cross-package components emit explicit unresolved-tag diagnostics and impact notes rather than guessed edges.
- **SQL migrations and views as `wingbox impact` roots (`#248`):** `.sql` files are indexed directly in the code graph without external parser dependencies. `wingbox impact` follows `SQL -> SQL` (`:queries`) and `application -> SQL` (`:queries :basis inferred`) chains with line evidence, keeps explicitly qualified schemas isolated from bare names, and distinguishes dynamic SQL and ambiguous search paths from confirmed zero consumers via `impact-incomplete-sql` notes.

### Thanks

- Thanks to [@explosivebit](https://github.com/explosivebit) for the reproductions and acceptance cases in [#248](https://github.com/aileron-tech/wingbox/issues/248) and [#249](https://github.com/aileron-tech/wingbox/issues/249).

Run `wingbox build .` after upgrading to rebuild the graph with SQL and Nuxt component tracking.
