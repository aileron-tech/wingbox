# Wingbox v0.31.1

## Fixes

- The graph builder and architecture checks resolve explicit TypeScript imports to existing source files. A boundary rule can now catch imports that previously escaped the check.
- Declaration files keep their own graph nodes and type-only edges. A JavaScript implementation keeps its runtime edge alongside its declaration.
- The parser skips compiler session transcripts stored in JavaScript files and records the reason.
- Long runs of indentation in documentation comments no longer stall module description extraction.

Run `wingbox build .` after upgrading to rebuild the graph with these fixes.
