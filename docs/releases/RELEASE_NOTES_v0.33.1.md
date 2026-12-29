# Wingbox 0.33.1

### Changes

- `boundaries` now sends an agent a task when a part lacks rules. `learn --apply` validates a profile or a custom order of files and folders before saving. Flat Python, Rust and Go services can match the layered profile by filename.

### Fixes

- Nuxt auto-imports keep component names such as `ColorChip` intact on case-insensitive Windows paths.
- The daemon binds its HTTP listener without waiting for reverse DNS. On platforms without Unix sockets, the CLI explains how to use the standard I/O transport.

Run `wingbox boundaries all --strict` after rebuilding. For parts without rules, inspect the task on stderr, submit the answer with `wingbox learn --apply` and check coverage again.
