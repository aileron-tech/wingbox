# Wingbox v0.30.1

Wingbox 0.30.1 fixes Vue Single-File Component method span attribution in `diff_functions`, resolves intra-component Options API `this.<method>()` calls, adds static `:test-resource` discovery for JS/TS tests, and exposes distinct `render`, `register`, and `import` locations in `usages`.

### Highlights

- **Exact `diff_functions` syntax spans & hunk intersection:** bounds Vue and TypeScript declarations to their syntax nodes within their `<script>` block (never extending the final method to `EOF`) and intersects deleted lines with `<ref>` spans and added lines with current spans across `<template>`, multiple `<style>` blocks, `<script setup lang="ts">`, plain `.ts`, and CRLF files (`REQ-VUE-007`).
- **Local Vue Options API `this.<method>()` resolution:** resolves `this.<method>()` and `await this.<method>()` calls within component-bound methods/hooks and nested arrow functions to exact `(line, col)` `call` sites in `usages` and intra-component `CALLS` edges in `flow`, `find_calls`, `find_callers`, and `find_callchain` without self-imports (`REQ-VUE-008`).
- **Static `:test-resource` discovery & distinct `render` / `register` / `import` usages:** detects literal local `readFileSync(new URL(literal, import.meta.url))` reads in JS/TS tests as `:test-resource` `refs` edges selected by `impact` and `affected-tests`, and separates `render`, `register`, and `import` positions in `usages` (`REQ-VUE-009`).
