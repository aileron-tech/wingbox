"""Graph-backed polyglot dead code & unused export detector (`wingbox dead`, `DEAD001`).

Uses the Wingbox code graph (`exports`, `entities`, `uses_by_target`, `calls`, `refs`,
`imports`, `calls-api`, and `dispatch_roots`) to identify exported/public symbols with
zero external consumers across all supported languages (TS/JS, Python, Rust, Go, Java,
C#, C/C++, Ruby, PHP, Dart, Pascal, etc.).

Distinguishes:
  - `unreferenced`: 0 external usages AND 0 internal references inside its defining file
  - `export-only-internal`: 0 external usages, referenced only within its own file

Applies conservative entrypoint, barrel, test, and framework exclusions so real
repositories stay low-noise by default.
"""
from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
import json
import os
import re
from dataclasses import dataclass
from typing import Any, Optional, Sequence

if __package__:
    from . import code_graph_search as _cgs
    from . import dispatch_roots as _dispatch_roots
    from . import gate_cache as _gate_cache
else:
    import code_graph_search as _cgs  # type: ignore[no-redef]
    import dispatch_roots as _dispatch_roots  # type: ignore[no-redef]
    import gate_cache as _gate_cache  # type: ignore[no-redef]


_TEST_DIR_SEGMENTS = frozenset({"test", "tests", "__tests__", "spec", "specs", "__mocks__", "fixtures"})
_TEST_FILE_RE = re.compile(
    r"(?:^|/)(?:test_[^/]+|[^/]+_(?:test|spec)\.[^/]+|[^/]+\.(?:test|spec)\.[^/]+)$",
    re.IGNORECASE,
)


def is_test_path(rel_path: str) -> bool:
    """Return True if a repository-relative path is a test, spec, mock, or fixture file."""
    norm = rel_path.replace("\\", "/").lstrip("./")
    if not norm:
        return False
    parts = {p.lower() for p in norm.split("/")[:-1]}
    if parts & _TEST_DIR_SEGMENTS:
        return True
    return bool(_TEST_FILE_RE.search(norm))


_BARREL_BASENAMES = frozenset(
    {
        "index.ts",
        "index.tsx",
        "index.js",
        "index.jsx",
        "index.mjs",
        "index.cjs",
        "__init__.py",
        "mod.rs",
        "lib.rs",
    }
)

_ENTRYPOINT_BASENAMES = frozenset(
    {
        "main.ts",
        "main.tsx",
        "main.js",
        "main.mjs",
        "main.py",
        "__main__.py",
        "cli.ts",
        "cli.js",
        "cli.py",
        "main.rs",
        "main.go",
        "program.cs",
        "main.java",
        "setup.py",
        "conftest.py",
        "manage.py",
        "wsgi.py",
        "asgi.py",
        "server.ts",
        "server.js",
        "app.ts",
        "app.tsx",
        "app.js",
        "app.py",
    }
)

_ENTRYPOINT_DIRS = frozenset({"bin", "cli", "cmd", "scripts", "migrations", "pages", "routes"})

_SPECIAL_SYMBOL_NAMES = frozenset(
    {
        "default",
        "main",
        "Main",
        "init",
        "setup",
        "teardown",
        "constructor",
        "GET",
        "POST",
        "PUT",
        "PATCH",
        "DELETE",
        "HEAD",
        "OPTIONS",
        "middleware",
        "handler",
        "register",
        "activate",
        "deactivate",
    }
)

_FRAMEWORK_DECORATOR_TOKENS = (
    "route",
    "get",
    "post",
    "put",
    "patch",
    "delete",
    "controller",
    "injectable",
    "service",
    "component",
    "module",
    "command",
    "cli",
    "task",
    "celery",
    "fixture",
    "test",
    "no_mangle",
    "export_name",
    "pyfunction",
    "pyclass",
    "wasm_bindgen",
    "endpoint",
    "webhook",
    "listener",
    "subscribe",
)


@dataclass(frozen=True)
class DeadSymbol:
    """One exported/public symbol with zero external references in the code graph."""

    file: str
    module: str
    symbol: str
    kind: str
    line: int
    lang: str
    reason: str  # "unreferenced" | "export-only-internal"

    @property
    def qualified(self) -> str:
        return f"{self.module}::{self.symbol}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "qualified": self.qualified,
            "file": self.file,
            "module": self.module,
            "symbol": self.symbol,
            "kind": self.kind,
            "line": self.line,
            "lang": self.lang,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class DeadCodeResult:
    """Result of `wingbox dead`."""

    root: str
    dead_symbols: tuple[DeadSymbol, ...]
    total_checked: int
    skipped_entrypoints: int

    def to_dict(self) -> dict[str, Any]:
        by_kind: dict[str, int] = {}
        unreferenced = 0
        internal_only = 0
        for item in self.dead_symbols:
            by_kind[item.kind] = by_kind.get(item.kind, 0) + 1
            if item.reason == "unreferenced":
                unreferenced += 1
            else:
                internal_only += 1
        return {
            "root": self.root,
            "dead_symbols": [d.to_dict() for d in self.dead_symbols],
            "summary": {
                "total_checked": self.total_checked,
                "skipped_entrypoints": self.skipped_entrypoints,
                "dead_count": len(self.dead_symbols),
                "unreferenced_count": unreferenced,
                "internal_only_count": internal_only,
                "by_kind": by_kind,
            },
        }


def _rel_file(raw: str, root: str) -> str:
    if not raw:
        return ""
    if os.path.isabs(raw):
        try:
            rel = os.path.relpath(raw, root)
        except ValueError:
            rel = raw
    else:
        rel = raw
    return rel.replace(os.sep, "/")


def _abs_file(g: _cgs.CodeGraph, root: str, module_id: str) -> str:
    raw = g.module_to_file(module_id)
    if not raw:
        return ""
    if os.path.isabs(raw):
        return raw
    return os.path.normpath(os.path.join(root, raw))


def _load_package_entrypoints(root: str) -> set[str]:
    """Collect relative file paths declared as package entrypoints in package.json."""
    entry_paths: set[str] = set()
    pkg_json = os.path.join(root, "package.json")
    if not os.path.isfile(pkg_json):
        return entry_paths
    try:
        with open(pkg_json, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return entry_paths
    if not isinstance(data, dict):
        return entry_paths

    def _collect(val: Any) -> None:
        if isinstance(val, str):
            norm = val.strip().lstrip("./").replace("\\", "/")
            if norm:
                entry_paths.add(norm)
        elif isinstance(val, list):
            for item in val:
                _collect(item)
        elif isinstance(val, dict):
            for v in val.values():
                _collect(v)

    for key in ("main", "module", "types", "typings", "bin", "exports"):
        if key in data:
            _collect(data[key])
    return entry_paths


def _is_entrypoint_or_excluded_file(
    rel_path: str,
    include_barrels: bool,
    pkg_entrypoints: set[str],
) -> tuple[bool, bool]:
    """Return `(skip, is_entrypoint)` for a repository-relative file path."""
    norm = rel_path.replace("\\", "/").lstrip("./")
    if not norm:
        return True, False
    if is_test_path(norm):
        return True, False
    base = os.path.basename(norm).lower()
    if base.endswith(".d.ts") or ".config." in base or base.endswith(".stories.tsx") or base.endswith(".stories.ts"):
        return True, True
    if norm in pkg_entrypoints:
        return True, True
    if not include_barrels and base in _BARREL_BASENAMES:
        return True, True
    if base in _ENTRYPOINT_BASENAMES:
        return True, True
    parts = {p.lower() for p in norm.split("/")[:-1]}
    if parts & _ENTRYPOINT_DIRS:
        return True, True
    return False, False


def _has_framework_decorator(ent: _cgs.EntityFact) -> bool:
    for deco in ent.deco:
        low = deco.lower()
        if any(tok in low for tok in _FRAMEWORK_DECORATOR_TOKENS):
            return True
    return False


_IDENT_TOKEN_RE = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")
_AMBIENT_TYPE_KINDS = frozenset({"typ", "ifc", "enm", "type", "interface", "enum"})
# Matches PascalCase type references in type annotations, generics, heritage, casts, or namespace chains
# (e.g. `: Context`, `Promise<Session>`, `types.session.Message`, `as User`, `implements Foo`).
_AMBIENT_TYPE_REF_RE = re.compile(
    r"(?::|\b(?:extends|implements|as|is|satisfies|instanceof)\b|[<,|&]|\.)"
    r"\s*(?:[A-Za-z_$][A-Za-z0-9_$]*\.)*"
    r"([A-Z][A-Za-z0-9_$]*)"
)


def _ambient_refs_for_batch(
    batch: list[tuple[str, str, str]],  # (mod_id, abs_path, lang)
) -> list[tuple[str, list[str]]]:
    """Top-level worker for parallel ambient PascalCase type ref scanning."""
    out: list[tuple[str, list[str]]] = []
    for mod_id, abs_path, lang in batch:
        try:
            with open(abs_path, "r", encoding="utf-8", errors="replace") as handle:
                content = handle.read()
        except OSError:
            continue
        stripped = _dispatch_roots._strip_comments_and_strings(content, language=lang)
        names = sorted({match.group(1) for match in _AMBIENT_TYPE_REF_RE.finditer(stripped)})
        out.append((mod_id, names))
    return out


def _collect_ambient_type_refs(
    g: _cgs.CodeGraph,
    root: str,
    candidate_types: set[str],
    *,
    gate_cache: Optional[Any] = None,
    jobs: int = 1,
    text_cache: Optional[dict[str, Optional[str]]] = None,
) -> dict[str, set[str]]:
    """Map PascalCase type name -> set of modules referencing it in a type/namespace position.

    Handles ambient/global types (TS `declare global` / auto-generated global namespaces,
    C# `global using`, Java/Kotlin/Go same-package types) without language-specific hacks.
    """
    if not candidate_types:
        return {}
    refs: dict[str, set[str]] = {}
    uncached: list[tuple[str, str, str, str, Optional[str]]] = []  # (mod_id, abs_path, rel_path, lang, sha)

    for mod_id in sorted(g.nodes):
        abs_path = _abs_file(g, root, mod_id)
        if not abs_path:
            continue
        rel_path = _rel_file(abs_path, root)
        lang = g.module_lang(mod_id)
        sha: Optional[str] = None
        if gate_cache is not None and gate_cache.enabled and rel_path:
            sha = gate_cache.file_sha256(rel_path)
            if sha is None:
                continue
            cached = gate_cache.get_section(rel_path, sha, "dead_ambient")
            if isinstance(cached, list):
                for name in cached:
                    if name in candidate_types:
                        refs.setdefault(name, set()).add(mod_id)
                continue
        elif not os.path.isfile(abs_path):
            continue
        uncached.append((mod_id, abs_path, rel_path, lang, sha))

    if not uncached:
        return refs

    mod_meta = {m: (rel, sha) for m, _a, rel, _l, sha in uncached}
    if jobs > 1 and len(uncached) >= 64:
        worker_items = [(m, a, l) for m, a, _r, l, _s in uncached]
        chunk_count = min(len(worker_items), jobs * 2)
        chunk_size = max(1, (len(worker_items) + chunk_count - 1) // chunk_count)
        batches = [worker_items[i : i + chunk_size] for i in range(0, len(worker_items), chunk_size)]
        try:
            mapped_a = (
                gate_cache.map_batches(_ambient_refs_for_batch, batches, jobs)
                if gate_cache is not None and hasattr(gate_cache, "map_batches")
                else None
            )
            if mapped_a is None:
                with _gate_cache.make_process_pool(jobs) as pool:
                    mapped_a = list(pool.map(_ambient_refs_for_batch, batches))
            for batch_res in mapped_a:
                for mod_id, names in batch_res:
                    rel_path, sha = mod_meta[mod_id]
                    if gate_cache is not None and sha:
                        gate_cache.put_section(rel_path, sha, "dead_ambient", names)
                    for name in names:
                        if name in candidate_types:
                            refs.setdefault(name, set()).add(mod_id)
            return refs
        except (OSError, RuntimeError, PermissionError):
            pass

    for mod_id, abs_path, rel_path, lang, sha in uncached:
        content: Optional[str] = None
        if text_cache is not None and rel_path in text_cache:
            content = text_cache[rel_path]
        if content is None:
            try:
                with open(abs_path, "r", encoding="utf-8", errors="replace") as handle:
                    content = handle.read()
            except OSError:
                continue
            if text_cache is not None and rel_path:
                text_cache[rel_path] = content
        stripped = _dispatch_roots._strip_comments_and_strings(content, language=lang)
        names = sorted({match.group(1) for match in _AMBIENT_TYPE_REF_RE.finditer(stripped)})
        if gate_cache is not None and sha:
            gate_cache.put_section(rel_path, sha, "dead_ambient", names)
        for name in names:
            if name in candidate_types:
                refs.setdefault(name, set()).add(mod_id)
    return refs


def _file_ident_counts(
    abs_path: str,
    lang: str,
    counts_cache: dict[str, Optional[dict[str, int]]],
    *,
    rel_path: str = "",
    gate_cache: Optional[Any] = None,
    needed_symbols: Optional[Sequence[str]] = None,
) -> Optional[dict[str, int]]:
    """Return `{identifier: total_occurrences}` in comment/string-stripped source (cached O(1) lookup)."""
    use_gc = gate_cache is not None and gate_cache.enabled and bool(rel_path) and needed_symbols is not None
    if abs_path in counts_cache:
        cached_counts = counts_cache[abs_path]
        if cached_counts is not None and use_gc:
            assert gate_cache is not None and needed_symbols is not None
            sha_hit = gate_cache.file_sha256(rel_path)
            if sha_hit:
                existing = gate_cache.get_section(rel_path, sha_hit, "dead_sym_counts")
                if not isinstance(existing, dict) or any(s not in existing for s in needed_symbols):
                    merged = dict(existing) if isinstance(existing, dict) else {}
                    for s in needed_symbols:
                        merged[s] = cached_counts.get(s, 0)
                    gate_cache.put_section(rel_path, sha_hit, "dead_sym_counts", merged)
        return cached_counts
    sha: Optional[str] = None
    if use_gc:
        assert gate_cache is not None and needed_symbols is not None
        sha = gate_cache.file_sha256(rel_path)
        cached_map = gate_cache.get_section(rel_path, sha, "dead_sym_counts")
        if isinstance(cached_map, dict) and all(s in cached_map for s in needed_symbols):
            return cached_map
    if not abs_path or not os.path.isfile(abs_path):
        counts_cache[abs_path] = None
        return None
    try:
        with open(abs_path, "r", encoding="utf-8", errors="replace") as handle:
            content = handle.read()
    except OSError:
        counts_cache[abs_path] = None
        return None
    stripped = _dispatch_roots._strip_comments_and_strings(content, language=lang)
    counts: dict[str, int] = {}
    for tok in _IDENT_TOKEN_RE.findall(stripped):
        counts[tok] = counts.get(tok, 0) + 1
    counts_cache[abs_path] = counts
    if use_gc:
        assert gate_cache is not None and needed_symbols is not None
        if sha is None:
            sha = gate_cache.file_sha256(rel_path)
        if sha:
            existing = gate_cache.get_section(rel_path, sha, "dead_sym_counts")
            merged = dict(existing) if isinstance(existing, dict) else {}
            for s in needed_symbols:
                merged[s] = counts.get(s, 0)
            gate_cache.put_section(rel_path, sha, "dead_sym_counts", merged)
    return counts


def _count_internal_references(
    abs_path: str,
    symbol: str,
    _def_line: int,
    lang: str,
    counts_cache: dict[str, Optional[dict[str, int]]],
    *,
    rel_path: str = "",
    gate_cache: Optional[Any] = None,
    all_file_candidates: Optional[Sequence[str]] = None,
) -> int:
    """Count occurrences of `symbol` inside its own file beyond its single declaration token."""
    needed = all_file_candidates if all_file_candidates is not None else (symbol,)
    counts = _file_ident_counts(
        abs_path, lang, counts_cache, rel_path=rel_path, gate_cache=gate_cache, needed_symbols=needed
    )
    if not counts:
        return 0
    return max(0, counts.get(symbol, 0) - 1)


def _importer_mentions_symbol(
    g: _cgs.CodeGraph,
    root: str,
    importer_mod: str,
    symbol: str,
    counts_cache: dict[str, Optional[dict[str, int]]],
    *,
    gate_cache: Optional[Any] = None,
) -> bool:
    """Fallback O(1) check when an importer uses wildcard/namespace import without named list."""
    abs_path = _abs_file(g, root, importer_mod)
    rel_path = _rel_file(abs_path, root)
    counts = _file_ident_counts(
        abs_path, g.module_lang(importer_mod), counts_cache,
        rel_path=rel_path, gate_cache=gate_cache, needed_symbols=(symbol,),
    )
    return bool(counts and counts.get(symbol, 0) > 0)


def find_dead_code(
    g: _cgs.CodeGraph,
    root: str,
    paths: Optional[Sequence[str]] = None,
    kinds: Optional[Sequence[str]] = None,
    include_barrels: bool = False,
    include_internal_only: bool = True,
    *,
    gate_cache: Optional[Any] = None,
    jobs: int = 1,
    text_cache: Optional[dict[str, Optional[str]]] = None,
) -> DeadCodeResult:
    """Find exported/public symbols with zero external callers/usages across the code graph."""
    norm_paths: tuple[str, ...] = tuple(
        p.replace("\\", "/").lstrip("./").rstrip("/") for p in (paths or ()) if p.strip()
    )
    norm_exact_set: frozenset[str] = frozenset(norm_paths)
    kind_filter: Optional[set[str]] = {k.strip().lower() for k in kinds if k.strip()} if kinds else None
    pkg_entrypoints = _load_package_entrypoints(root)

    # Pre-index incoming references by qualified `module::symbol` and by target module.
    # Uses `g.use_modules_by_target` so `:positions no` graphs never trigger a full repo re-parse!
    external_uses_by_q: dict[str, int] = {}
    if hasattr(g, "use_modules_by_target"):
        for target_q, src_mods in g.use_modules_by_target.items():
            tgt_mod = target_q.split("::")[0]
            ext = sum(1 for src_mod in src_mods if src_mod != tgt_mod)
            if ext > 0:
                external_uses_by_q[target_q] = external_uses_by_q.get(target_q, 0) + ext
    else:
        for target_q, sites in g.uses_by_target.items():
            tgt_mod = target_q.split("::")[0]
            ext = sum(1 for (src_mod, _line, _col, _kind) in sites if src_mod != tgt_mod)
            if ext > 0:
                external_uses_by_q[target_q] = external_uses_by_q.get(target_q, 0) + ext

    named_imports_by_target: dict[str, set[str]] = {}
    wildcard_importers_by_target: dict[str, set[str]] = {}
    referenced_q: set[str] = set()
    called_modules_by_registry: set[str] = set()

    for edge in g.all_edges:
        src_mod = edge.source.split("::")[0]
        tgt_mod = edge.target.split("::")[0]
        if src_mod == tgt_mod:
            continue
        if edge.etype == "calls":
            if "::" in edge.target:
                referenced_q.add(edge.target)
            elif ":registry" in edge.flags:
                called_modules_by_registry.add(tgt_mod)
        elif edge.etype == "refs":
            if "::" in edge.target:
                referenced_q.add(edge.target)
        elif edge.etype == "calls-api":
            # Class/interface inherited or implemented by another module
            wildcard_importers_by_target.setdefault(tgt_mod, set()).add(src_mod)
        elif edge.etype == "imports":
            if edge.names:
                bucket = named_imports_by_target.setdefault(tgt_mod, set())
                for route in edge.names:
                    route_names = getattr(route, "names", None)
                    if route_names:
                        bucket.update(route_names)
                    elif isinstance(route, str):
                        bucket.add(route)
            else:
                # Namespace, default, or wildcard import -> inspect importer text lazily
                wildcard_importers_by_target.setdefault(tgt_mod, set()).add(src_mod)

    stripped_cache: dict[str, Optional[dict[str, int]]] = {}
    dead: list[DeadSymbol] = []
    total_checked = 0
    skipped_entrypoints = 0

    for mod_id in sorted(g.nodes.keys()):
        abs_path = _abs_file(g, root, mod_id)
        rel_path = _rel_file(abs_path, root)
        if norm_paths:
            if rel_path not in norm_exact_set:
                matched_dir = False
                slash_idx = rel_path.find("/")
                while slash_idx != -1:
                    if rel_path[:slash_idx] in norm_exact_set:
                        matched_dir = True
                        break
                    slash_idx = rel_path.find("/", slash_idx + 1)
                if not matched_dir:
                    continue

        skip, is_ep = _is_entrypoint_or_excluded_file(rel_path, include_barrels, pkg_entrypoints)
        if skip:
            if is_ep:
                skipped_entrypoints += 1
            continue

        exports_list = g.exports.get(mod_id, ())
        entities = g.entities.get(mod_id, ())
        entity_map: dict[str, _cgs.EntityFact] = {e.name: e for e in entities}

        # For languages where `g.exports` is populated (TS/JS/Rust/Go/etc.), audit exported symbols;
        # for languages where public top-level entities are exported implicitly (Python/Java/C#/etc.),
        # fall back to non-private entities when `g.exports` is empty.
        candidate_names: list[str]
        if exports_list:
            candidate_names = list(dict.fromkeys(exports_list))
        else:
            candidate_names = [
                e.name
                for e in entities
                if e.name and not e.name.startswith("_") and e.kind in ("fn", "cls", "ifc", "typ", "enm")
            ]

        lang = g.module_lang(mod_id)
        named_imp = named_imports_by_target.get(mod_id, set())
        wild_importers = wildcard_importers_by_target.get(mod_id, set())

        for sym in candidate_names:
            if not sym or sym in _SPECIAL_SYMBOL_NAMES or (sym.startswith("__") and sym.endswith("__")):
                continue
            ent = entity_map.get(sym)
            kind = ent.kind if ent is not None else "export"
            line = ent.line if ent is not None else 1
            if kind_filter is not None and kind.lower() not in kind_filter:
                continue
            if ent is not None and _has_framework_decorator(ent):
                continue

            total_checked += 1
            qname = f"{mod_id}::{sym}"

            # 1. Direct external uses or explicit calls/refs edges
            if external_uses_by_q.get(qname, 0) > 0 or qname in referenced_q:
                continue
            # 2. Explicit named import in another module
            if sym in named_imp:
                continue
            # 3. Namespace / wildcard / inheritance importer that mentions the symbol in code
            if wild_importers and any(
                _importer_mentions_symbol(g, root, imp_mod, sym, stripped_cache, gate_cache=gate_cache)
                for imp_mod in wild_importers
            ):
                continue

            internal_hits = _count_internal_references(
                abs_path, sym, line, lang, stripped_cache,
                rel_path=rel_path, gate_cache=gate_cache, all_file_candidates=candidate_names,
            )
            reason = "export-only-internal" if internal_hits > 0 else "unreferenced"
            if reason == "export-only-internal" and not include_internal_only:
                continue

            dead.append(
                DeadSymbol(
                    file=rel_path,
                    module=mod_id,
                    symbol=sym,
                    kind=kind,
                    line=line,
                    lang=lang,
                    reason=reason,
                )
            )

    # Filter out ambient/namespace-referenced types (e.g. TS global namespaces, C# global using,
    # Java/Go same-package types) that are actively referenced in type positions in other modules.
    ambient_candidates = {
        d.symbol
        for d in dead
        if d.kind.lower() in _AMBIENT_TYPE_KINDS and d.symbol and d.symbol[0].isupper()
    }
    if ambient_candidates:
        ambient_refs = _collect_ambient_type_refs(
            g, root, ambient_candidates, gate_cache=gate_cache, jobs=jobs, text_cache=text_cache
        )
        if ambient_refs:
            dead = [
                d
                for d in dead
                if d.kind.lower() not in _AMBIENT_TYPE_KINDS
                or not any(m != d.module for m in ambient_refs.get(d.symbol, ()))
            ]

    dead.sort(key=lambda d: (0 if d.reason == "unreferenced" else 1, d.file, d.line, d.symbol))
    return DeadCodeResult(
        root=root,
        dead_symbols=tuple(dead),
        total_checked=total_checked,
        skipped_entrypoints=skipped_entrypoints,
    )


def _sexp_str(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{escaped}"'


def format_dead_code(result: DeadCodeResult, fmt: str = "sexp") -> str:
    if fmt == "json":
        return json.dumps(result.to_dict(), indent=2)
    if fmt == "human":
        if not result.dead_symbols:
            return f"No dead exports found ({result.total_checked} symbols checked)."
        lines = [
            f"Dead / unused exports: {len(result.dead_symbols)} "
            f"({result.total_checked} checked, {result.skipped_entrypoints} entrypoints skipped)"
        ]
        for item in result.dead_symbols:
            lines.append(
                f"  [{item.reason}] {item.file}:{item.line}  {item.kind} {item.symbol} ({item.lang})"
            )
        return "\n".join(lines)

    if not result.dead_symbols:
        return f"(dead :checked {result.total_checked} :dead 0)"
    lines = [
        f"(dead :checked {result.total_checked} :dead {len(result.dead_symbols)} "
        f":skipped-entrypoints {result.skipped_entrypoints}"
    ]
    for item in result.dead_symbols:
        lines.append(
            f" (dead-symbol {_sexp_str(item.qualified)} :file {_sexp_str(item.file)} "
            f":line {item.line} :kind {item.kind} :lang {item.lang} :reason {item.reason})"
        )
    lines[-1] = lines[-1] + ")"
    return "\n".join(lines)
