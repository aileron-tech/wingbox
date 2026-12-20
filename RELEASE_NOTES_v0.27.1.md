# Wingbox v0.27.1

## Highlights

- **Light & Dark Themes for `.wingbox/map.html` (Zero External Assets):**
  - Complete offline `THEMES.light` and `THEMES.dark` CSS and Canvas 2D palettes with high-contrast text, grid, plane, link, badge, and inspector card tokens (`REQ-SEC-002`).
  - Supports `?theme=light|dark|auto`, `prefers-color-scheme`, live iframe host sync via `window.postMessage({ type: "wingbox:theme", theme })`, and a header theme toggle button with `localStorage` fallback.
- **60 FPS Interactive Performance & Zero Idle CPU Burn:**
  - Eliminated 2.8-5.6s `3D Layers` main-thread `settle()` freezes by seeding planes deterministically and settling incrementally within a `<= 7.5ms/frame` rAF budget; removed the redundant synchronous tick loop in `selectModule()`.
  - Batched Canvas 2D link and node draw calls with frustum culling, cached `d3.polygonHull` geometry, cached layout rects and number formatters, removed `#panel` `backdrop-filter: blur(8px)`, and stopped idle rAF loops once reveal animations finish or when hidden.
- **Compact Embedded Iframe UX (`?embed=1` & `<= 860px`):**
  - Collapsible bottom inspector drawer (42px collapsed summary bar, expanding up to `34vh`) leaving 86% of a `750x650` iframe for the interactive canvas.
  - Single-row compact header, merged issue filter pill, viewport-clamped callouts and tooltips, and deduplicated surface inspector rows.
- **Package-Grouped `3D Layers` Fallback:**
  - Automatically groups `3D Layers` planes by top-level package/domain with a `grouped by package` badge when architecture layers are undetermined, and always places `test` at the bottom.
- **Cross-Stack Surface Extraction Accuracy (`scripts/architecture/surfaces.py`):**
  - Added procedural `$route_*_<METHOD>` file-based route extraction (`source="file-route"`).
  - Masked JS/TS string, template-text, and regex literals before frontend HTTP scanning and added position-scoped constant resolution for concatenated URL expressions.
  - Eliminated SQL false-positive tables from `FOR UPDATE [OF ...] [SKIP LOCKED]`, `IS [NOT] DISTINCT FROM`, set-returning functions, CTEs, system catalogs (`information_schema.*`, `pg_catalog.*`, `pg_*`), and `*.entry.*` harnesses; registered inline `CREATE TABLE`/`ALTER TABLE` DDL in code migrations as `role="definition"`; fixed `canonical_table_key` (`aliases` -> `alias`, `canvases` -> `canvas`, `statuses` -> `status`); and bumped surface cache keys to `v2`.

## Verification

- Expanded `tests/test_surfaces.py` (`REQ-SURF-001` through `REQ-SURF-005`) and `tests/test_map_surfaces.py` (`REQ-MAP-006` through `REQ-MAP-008`).
- Verified visually and via Headless Chromium benchmarks on a 3,715-module / 8,295-edge monorepo (`hyper-code2`): 319 backend routes, 51/51 (100%) matched frontend APIs, 0 false `SURF001` orphans, 314 data definitions, 0 idle rAF/sec across all views, 60 FPS orbit/pan, and 13-25ms package expand in `3D Layers`.
