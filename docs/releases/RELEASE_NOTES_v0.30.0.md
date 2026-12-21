# Wingbox v0.30.0

Wingbox 0.30.0 adds first-class Vue Single-File Component (`.vue`), Vite / Vue CLI static alias and extension resolution, distinct template component and binding tracking, and static Vuex store/namespace dispatch and commit graph resolution.

### Highlights

- **Vue Single-File Components (`.vue`):** indexes `.vue` modules with `<script>` and `<script setup>` parsed as JS/JSX/TS/TSX at original 1-based `(line, col)` offsets, HTML5 rawtext `<script>`/`<style>` handling, and `(diagnostic ...)` plus `:incomplete template-parse-error` on malformed templates while retaining script facts.
- **Static Vite & Vue CLI resolver (`vite.config.*`, `vue.config.*`):** evaluates `resolve.alias` and `resolve.extensions` via tree-sitter without executing project code, resolving bidirectional JS/TS <-> `.vue` and `.vue` <-> `.vue` static and dynamic imports with strict case sensitivity even without `tsconfig.json`.
- **Distinct template relations & bindings:** records `(:imports ...)`, `(:registers ...)`, and `(:renders ...)` edge routes separately, deduplicates reverse-impact dependents per file while showing every reason, and tracks `v-model` (`(template-bind ...)`) and bound expressions (`(template-access ...)`) at exact source lines and columns.
- **Static Vuex store & namespace graph:** traces `createStore` / `new Vuex.Store` module trees and `namespaced: true` flags, resolves literal and constant-propagated `dispatch`, `commit`, `mapActions`, `mapMutations`, and `createNamespacedHelpers` calls (`(:dispatches ...)` / `(:commits ...)`) without leaking across namespaces or guessing uncalled service methods, and reports dynamic targets as `(vuex-unresolved ...)`.
