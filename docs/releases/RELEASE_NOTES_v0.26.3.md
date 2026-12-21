# Wingbox v0.26.3

## Highlights

- **Merkle-Tree Full-Repo Snapshot & SHA-256 Per-File Gate Cache (`scripts/gate_cache.py`):**
  - Deterministic Merkle-tree snapshot over source files, graph metadata, and gate configuration delivers sub-second warm `wingbox gate` runs (`0.55s--0.72s` warm JSON/SARIF vs `13s--54s` in v0.26.2, up to `92x` faster on large TypeScript monorepos) with exact JSON and SARIF determinism.
  - Per-file SHA-256 result caching accelerates incremental runs across quality, security, surfaces, dead-code, manifest-deps, and dispatch-roots checks.
- **Parallel Worker Pool & Cache Controls (`--jobs N`, `--no-cache`):**
  - Cold `wingbox gate` analysis runs across a configurable worker pool (`--jobs N`) with `--no-cache` to bypass cache reads and writes for clean benchmarking or CI diagnostics.
- **Realtime Watch CLI (`wingbox watch`, `scripts/gate_watch.py`):**
  - Continuous local watcher emitting newline-delimited JSON (`NDJSON`) gate updates on source edits without third-party dependencies.
- **In-Memory Incremental MCP Gate Session (`wingbox mcp --watch`):**
  - Keeps a warm incremental gate session in memory across MCP tool invocations for sub-second agent verification loops.

## Fixes & Security

- **Python Docstring Stripping (`COMP001`/`COMP002`/`DUP001`, `scripts/quality_metrics.py`):**
  - Strip Python triple-quoted strings (`"""..."""` and `'''...'''`) prior to complexity and duplicate tokenization, eliminating false-positive `COMP002` findings triggered by `if`/`for`/`and`/`or` prose inside docstrings.
- **Symlink & NTFS Junction Hardening (`scripts/gate_cache.py`, `scripts/code_graph_search.py`, `tests/test_write_zones.py`):**
  - Reject symbolic links and NTFS directory junctions under `.wingbox/` before cache reads/writes, preserving local write-zone guarantees.
- **macOS CI `pipx` Verification Fix (`tools/check_update.py`):**
  - Automatically locate or install a `pipx`-trusted Python interpreter when host framework directories on macOS runners are group-writable.
