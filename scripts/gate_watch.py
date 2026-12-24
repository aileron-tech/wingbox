"""In-memory Merkle-backed realtime Quality Gate engine for `wingbox watch` and `wingbox mcp`.

Zero external dependencies, zero network access, strictly local. Keeps the workspace
MerkleTree, last full QualityGateResult, per-file findings index, and reverse import
graph in memory so unchanged polls return in < 1 ms and small file edits (1..25 files)
re-evaluate only changed files plus their 1-hop reverse-import blast radius.
"""
from __future__ import annotations

import json
import os
import signal
import sys
import threading
import time
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Callable, Optional, Sequence

import coverage as _coverage
import gate_cache as _gate_cache
from execution_log import Executions
import quality_gate_formats as _formats
import quality_gates as _gates

# Changes to manifests or `.wingbox/` control files affect repository-wide rules
# (arch, RISK006 dependency graph, baseline) and therefore trigger a full re-evaluation.
_FULL_REBUILD_BASENAMES: frozenset[str] = frozenset({
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "pyproject.toml",
    "requirements.txt",
    "setup.py",
    "setup.cfg",
    "Cargo.toml",
    "go.mod",
    "composer.json",
    "Gemfile",
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "pubspec.yaml",
    "tsconfig.json",
    ".gitignore",
})

# Configuration of the native type checkers (`types` family): a change re-evaluates the whole repository.
_FULL_REBUILD_BASENAMES = _FULL_REBUILD_BASENAMES | frozenset({
    "pyrightconfig.json",
    "mypy.ini",
    ".mypy.ini",
    "Cargo.lock",
    "go.sum",
    "go.work",
})

_MAX_INCREMENTAL_CHANGED_FILES = 25


def _is_repo_wide_control_file(rel: str) -> bool:
    base = os.path.basename(rel)
    return base in _FULL_REBUILD_BASENAMES or (base.startswith("tsconfig") and base.endswith(".json"))


@dataclass(frozen=True)
class RealtimeUpdate:
    """Result of one realtime Merkle poll + gate evaluation."""
    result: _gates.QualityGateResult
    diff: _gate_cache.MerkleDiff
    mode: str  # "memory_hit" | "full" | "incremental"
    merkle_root: str
    impacted_files: tuple[str, ...]
    elapsed_ms: float


_WINGBOX_INDEX_FILES: frozenset[str] = frozenset({
    ".wingbox/index.sexp",
    ".wingbox/index.uses.sexp",
})


def _requires_full_reeval(diff: _gate_cache.MerkleDiff) -> bool:
    """Return True when the Merkle diff touches files that can affect repo-wide rules."""
    touched = diff.added + diff.modified + diff.deleted
    source_touched = [rel for rel in touched if rel not in _WINGBOX_INDEX_FILES]
    if not source_touched:
        # Only `.wingbox/index*.sexp` changed (e.g. external `wingbox build`) -> refresh full snapshot
        return True
    if len(source_touched) > _MAX_INCREMENTAL_CHANGED_FILES:
        return True
    for rel in source_touched:
        if rel.startswith(".wingbox/") or rel == ".wingbox":
            return True
        if _is_repo_wide_control_file(rel):
            return True
    return False


def _rebuild_merged_result(
    base: _gates.QualityGateResult,
    findings_by_file: dict[str, tuple[_gates.QualityGateFinding, ...]],
    checked_files: tuple[str, ...],
    *,
    strict: bool,
    fail_on: Optional[str],
    block_rules: Optional[Sequence[str]],
    elapsed_ms: float,
    min_diff_coverage: Optional[float] = None,
    min_impact_coverage: Optional[float] = None,
) -> _gates.QualityGateResult:
    """Reassemble a deterministic QualityGateResult from the updated per-file findings map."""
    deduped: dict[str, _gates.QualityGateFinding] = {}
    for bucket in findings_by_file.values():
        for finding in bucket:
            deduped.setdefault(finding.fingerprint, finding)

    severity_rank = {"error": 0, "warning": 1, "info": 2}
    family_rank = {fam: idx for idx, fam in enumerate(_gates.VALID_GATE_FAMILIES)}
    sorted_findings = tuple(sorted(
        deduped.values(),
        key=lambda f: (
            severity_rank.get(f.severity, 9),
            family_rank.get(f.family, 99),
            f.rule_id,
            f.file,
            f.line,
            f.symbol,
            f.fingerprint,
        ),
    ))

    findings_by_family: dict[str, int] = {fam: 0 for fam in base.checks_run}
    for f in sorted_findings:
        findings_by_family[f.family] = findings_by_family.get(f.family, 0) + 1

    norm_fail_on = fail_on.strip().lower() if isinstance(fail_on, str) and fail_on.strip() else None
    if norm_fail_on == "none":
        norm_fail_on = None
    norm_block = frozenset(r.strip().upper() for r in (block_rules or ()) if r and r.strip())

    threshold_breached = False
    if (
        min_diff_coverage is not None
        and base.metrics.diff_symbol_coverage is not None
        and base.metrics.diff_symbol_coverage + 1e-9 < min_diff_coverage
    ):
        threshold_breached = True
    if (
        min_impact_coverage is not None
        and base.metrics.impact_surface_coverage is not None
        and base.metrics.impact_surface_coverage + 1e-9 < min_impact_coverage
    ):
        threshold_breached = True

    has_errors = any(f.severity == "error" for f in sorted_findings)
    has_warnings_or_errors = any(f.severity in ("error", "warning") for f in sorted_findings)
    has_blocked = bool(norm_block) and any(
        f.rule_id.upper() in norm_block and f.severity != "info"
        for f in sorted_findings
    )
    enforce_policy = strict or (norm_fail_on is not None) or bool(norm_block)
    policy_failed = (
        (enforce_policy and threshold_breached)
        or (strict and len(sorted_findings) > 0)
        or (norm_fail_on == "error" and has_errors)
        or (norm_fail_on == "warning" and has_warnings_or_errors)
        or has_blocked
    )

    if norm_block and not strict and norm_fail_on is None:
        if policy_failed:
            status = "fail"
        elif sorted_findings:
            status = "warn"
        else:
            status = "pass"
    elif has_errors or policy_failed:
        status = "fail"
    elif sorted_findings:
        status = "warn"
    else:
        status = "pass"

    return _gates.QualityGateResult(
        status=status,
        root=base.root,
        diff_ref=None,
        checked_files=checked_files,
        checks_run=base.checks_run,
        metrics=_gates.QualityGateMetrics(
            diff_symbol_coverage=base.metrics.diff_symbol_coverage,
            impact_surface_coverage=base.metrics.impact_surface_coverage,
            blast_radius_direct=base.metrics.blast_radius_direct,
            blast_radius_transitive=base.metrics.blast_radius_transitive,
            findings_by_family=findings_by_family,
            elapsed_ms=round(elapsed_ms, 2),
        ),
        findings=sorted_findings,
        exit_code=1 if policy_failed else 0,
    )


def _graph_signature(graph: Any) -> tuple[int, int, int, int]:
    """Build a collision-resistant signature for a CodeGraph instance across reloads."""
    nodes = getattr(graph, "nodes", None)
    if nodes is not None:
        n_nodes = len(nodes)
    else:
        modules = getattr(graph, "modules", None)
        n_nodes = len(modules) if modules is not None else 0
    all_edges = getattr(graph, "all_edges", None)
    n_edges = len(all_edges) if all_edges is not None else 0
    loaded_mtime = int(getattr(graph, "_loaded_mtime", 0) or 0)
    if not loaded_mtime:
        map_path = getattr(graph, "_map_path", "")
        if map_path:
            try:
                loaded_mtime = os.stat(map_path).st_mtime_ns
            except OSError:
                loaded_mtime = 0
    return (id(graph), n_nodes, n_edges, loaded_mtime)


class RealtimeGateSession:
    """Stateful in-memory Merkle + incremental Quality Gate session for one repository."""

    def __init__(self, root: str) -> None:
        self.abs_root = os.path.abspath(root)
        self._lock = threading.RLock()
        self._merkle: Optional[_gate_cache.MerkleTree] = None
        self._opts_key: Optional[str] = None
        self._last_result: Optional[_gates.QualityGateResult] = None
        self._findings_by_file: dict[str, tuple[_gates.QualityGateFinding, ...]] = {}
        self._checked_files: set[str] = set()
        self._rev_adj: dict[str, set[str]] = {}
        self._fwd_adj: dict[str, set[str]] = {}
        self._graph_files: set[str] = set()
        self._graph_sig: tuple[int, int, int, int] = (0, 0, 0, 0)
        self._gcache: Optional[_gate_cache.GateCache] = None
        self._gcache_mtime_ns: int = -1

    @property
    def merkle_root(self) -> str:
        with self._lock:
            return self._merkle.root_hash if self._merkle is not None else ""

    def close(self) -> None:
        """Shut down any shared worker pool held by the session's in-memory GateCache."""
        with self._lock:
            if self._gcache is not None:
                self._gcache.close()
                self._gcache = None
                self._gcache_mtime_ns = -1

    def advance_merkle(self, tree: _gate_cache.MerkleTree) -> None:
        """Advance stored Merkle root when metadata (e.g. `.git/HEAD`) changed with empty file diff."""
        with self._lock:
            if self._merkle is not None and self._merkle.root_hash != tree.root_hash:
                self._merkle = tree

    def _cache_disk_mtime_ns(self) -> int:
        cache_path = os.path.join(self.abs_root, _gate_cache.GATE_CACHE_REL_PATH)
        try:
            return os.stat(cache_path).st_mtime_ns
        except OSError:
            return 0

    def _acquire_gcache(self, use_cache: bool) -> Optional[_gate_cache.GateCache]:
        """Return reusable in-memory GateCache, reloading only if disk cache changed externally."""
        if not use_cache:
            return None
        disk_mtime = self._cache_disk_mtime_ns()
        if self._gcache is None or disk_mtime != self._gcache_mtime_ns:
            if self._gcache is not None:
                self._gcache.close()
            self._gcache = _gate_cache.GateCache.load(self.abs_root, enabled=True)
            self._gcache_mtime_ns = disk_mtime
        self._gcache.reset_run_cache()
        return self._gcache

    def _refresh_gcache_mtime(self) -> None:
        if self._gcache is not None:
            self._gcache_mtime_ns = self._cache_disk_mtime_ns()

    def _sync_rev_adj(self, graph: Any) -> None:
        if graph is None:
            return
        sig = _graph_signature(graph)
        if sig == self._graph_sig and (self._rev_adj or self._graph_files):
            return
        try:
            _, file_to_nid, rev_adj, fwd_adj, _, _, _ = _coverage._graph_maps(graph)
            self._rev_adj = {k: set(v) for k, v in rev_adj.items()}
            self._fwd_adj = {k: set(v) for k, v in fwd_adj.items()}
            self._graph_files = set(file_to_nid.keys())
            self._graph_sig = sig
        except Exception:
            self._rev_adj = {}
            self._fwd_adj = {}
            self._graph_files = set()

    def _index_result(self, result: _gates.QualityGateResult) -> None:
        by_file: dict[str, list[_gates.QualityGateFinding]] = defaultdict(list)
        for f in result.findings:
            by_file[f.file].append(f)
        self._findings_by_file = {k: tuple(v) for k, v in by_file.items()}
        self._checked_files = set(result.checked_files)
        self._last_result = result

    def _prune_cross_file_dup_refs(self, touched_set: set[str]) -> None:
        """Drop stale DUP001 findings on non-impacted files whose partner file was modified/deleted."""
        if not touched_set:
            return
        for rel_k in list(self._findings_by_file.keys()):
            if rel_k in touched_set:
                continue
            bucket = self._findings_by_file[rel_k]
            if any(f.rule_id == "DUP001" and f.metadata.get("match_file") in touched_set for f in bucket):
                kept = tuple(
                    f for f in bucket
                    if not (f.rule_id == "DUP001" and f.metadata.get("match_file") in touched_set)
                )
                if kept:
                    self._findings_by_file[rel_k] = kept
                else:
                    del self._findings_by_file[rel_k]

    def _drop_family_findings(self, family: str) -> None:
        for rel_k in list(self._findings_by_file.keys()):
            kept = tuple(f for f in self._findings_by_file[rel_k] if f.family != family)
            if kept:
                self._findings_by_file[rel_k] = kept
            else:
                del self._findings_by_file[rel_k]

    def check_merkle(self) -> tuple[_gate_cache.MerkleTree, _gate_cache.MerkleDiff]:
        """Scan workspace Merkle tree against previous in-memory tree without running gates."""
        with self._lock:
            prev = self._merkle
            prev_files = prev.files if prev is not None else None
        next_tree = _gate_cache.build_merkle_tree(self.abs_root, prev_files=prev_files)
        if prev is None:
            diff = _gate_cache.MerkleDiff(
                added=tuple(sorted(next_tree.files.keys())),
                modified=(),
                deleted=(),
                changed_dirs=tuple(sorted(next_tree.dir_hashes.keys())),
            )
        else:
            diff = _gate_cache.diff_merkle_trees(prev, next_tree)
        return next_tree, diff

    def evaluate(
        self,
        *,
        preloaded_graph: Any = None,
        checks: Optional[Sequence[str]] = None,
        depth: int = 2,
        include_surfaces: bool = True,
        min_diff_coverage: Optional[float] = None,
        min_impact_coverage: Optional[float] = None,
        max_blast_radius: int = 20,
        strict: bool = False,
        fail_on: Optional[str] = None,
        block_rules: Optional[Sequence[str]] = None,
        jobs: Optional[int] = None,
        use_cache: bool = True,
        cwd: Optional[str] = None,
        force_full: bool = False,
        precomputed_tree: Optional[_gate_cache.MerkleTree] = None,
    ) -> RealtimeUpdate:
        """Evaluate repository gates using Merkle diff + 1-hop incremental blast-radius merge."""
        t0 = time.perf_counter()
        checks_norm, checks_err = _gates._normalize_checks(checks, self.abs_root)
        _, fail_on_err = _gates._normalize_fail_on(fail_on)
        _, block_rules_err = _gates._normalize_block_rules(block_rules)
        valid_policy = not (checks_err or fail_on_err or block_rules_err)

        # Exclude pure policy flags (strict, fail_on, block_rules) from opts_key so policy-only
        # changes reuse the in-memory findings and re-derive status/exit_code cleanly.
        opts_key = _gate_cache.config_digest({
            "checks": list(checks_norm) if not checks_err else list(checks or ()),
            "depth": depth,
            "include_surfaces": include_surfaces,
            "min_diff_coverage": min_diff_coverage,
            "min_impact_coverage": min_impact_coverage,
            "max_blast_radius": max_blast_radius,
        })

        with self._lock:
            prev_tree = self._merkle
            prev_files = prev_tree.files if prev_tree is not None else None
            next_tree = (
                precomputed_tree
                if precomputed_tree is not None
                else _gate_cache.build_merkle_tree(self.abs_root, prev_files=prev_files)
            )
            same_opts = (self._opts_key == opts_key)

            # Fast path 1: exact Merkle root hit in memory (< 1 ms after scan)
            if (
                valid_policy
                and not force_full
                and same_opts
                and prev_tree is not None
                and self._last_result is not None
                and not self._last_result.error
                and prev_tree.root_hash == next_tree.root_hash
            ):
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                rebuilt = _rebuild_merged_result(
                    self._last_result,
                    self._findings_by_file,
                    tuple(sorted(self._checked_files)),
                    strict=strict,
                    fail_on=fail_on,
                    block_rules=block_rules,
                    elapsed_ms=elapsed_ms,
                    min_diff_coverage=min_diff_coverage,
                    min_impact_coverage=min_impact_coverage,
                )
                empty_diff = _gate_cache.MerkleDiff((), (), (), ())
                return RealtimeUpdate(
                    result=rebuilt,
                    diff=empty_diff,
                    mode="memory_hit",
                    merkle_root=next_tree.root_hash,
                    impacted_files=(),
                    elapsed_ms=round(elapsed_ms, 2),
                )

            diff = (
                _gate_cache.diff_merkle_trees(prev_tree, next_tree)
                if prev_tree is not None
                else _gate_cache.MerkleDiff(
                    added=tuple(sorted(next_tree.files.keys())),
                    modified=(),
                    deleted=(),
                    changed_dirs=tuple(sorted(next_tree.dir_hashes.keys())),
                )
            )

            # Metadata-only root change (e.g. `.git/HEAD` after clean commit) with empty file diff
            if (
                valid_policy
                and not force_full
                and same_opts
                and prev_tree is not None
                and self._last_result is not None
                and not self._last_result.error
                and diff.is_empty
            ):
                self._merkle = next_tree
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                rebuilt = _rebuild_merged_result(
                    self._last_result,
                    self._findings_by_file,
                    tuple(sorted(self._checked_files)),
                    strict=strict,
                    fail_on=fail_on,
                    block_rules=block_rules,
                    elapsed_ms=elapsed_ms,
                    min_diff_coverage=min_diff_coverage,
                    min_impact_coverage=min_impact_coverage,
                )
                return RealtimeUpdate(
                    result=rebuilt,
                    diff=diff,
                    mode="memory_hit",
                    merkle_root=next_tree.root_hash,
                    impacted_files=(),
                    elapsed_ms=round(elapsed_ms, 2),
                )

            self._sync_rev_adj(preloaded_graph)

            # Fast path 2: incremental 1-hop blast-radius re-evaluation for small source edits
            can_incremental = (
                valid_policy
                and not force_full
                and same_opts
                and prev_tree is not None
                and self._last_result is not None
                and not self._last_result.error
                and bool(diff.added or diff.modified or diff.deleted)
                and not _requires_full_reeval(diff)
                # A deleted file breaks importers the 1-hop graph may no longer know: the checker re-judges everything.
                and not ("types" in checks_norm and diff.deleted)
            )

            if can_incremental:
                assert self._last_result is not None
                changed = {r for r in (set(diff.added) | set(diff.modified)) if r not in _WINGBOX_INDEX_FILES}
                deleted = {r for r in set(diff.deleted) if r not in _WINGBOX_INDEX_FILES}
                include_quality = "quality" in checks_norm
                impacted: set[str] = set(changed)
                for rel in changed | deleted:
                    for dependent in self._rev_adj.get(rel, ()):
                        if os.path.isfile(os.path.join(self.abs_root, dependent)):
                            impacted.add(dependent)
                    if include_quality:
                        for callee in self._fwd_adj.get(rel, ()):
                            if os.path.isfile(os.path.join(self.abs_root, callee)):
                                impacted.add(callee)
                impacted_sorted = tuple(sorted(impacted))
                impacted_set = set(impacted_sorted)

                if impacted_sorted:
                    gcache = self._acquire_gcache(use_cache)
                    if gcache is not None:
                        gcache.seed_from_merkle(next_tree)
                    try:
                        delta_res = _gates.run_quality_gates(
                            self.abs_root,
                            files=list(impacted_sorted),
                            checks=checks,
                            depth=depth,
                            include_surfaces=include_surfaces,
                            min_diff_coverage=min_diff_coverage,
                            min_impact_coverage=min_impact_coverage,
                            max_blast_radius=max_blast_radius,
                            strict=strict,
                            fail_on=fail_on,
                            block_rules=block_rules,
                            no_refresh=True,
                            cwd=cwd,
                            jobs=jobs,
                            use_cache=use_cache,
                            preloaded_graph=preloaded_graph,
                            preloaded_cache=gcache,
                            force_include_dead=include_quality,
                            merkle_tree=next_tree,
                            types_project_wide=True,
                        )
                    finally:
                        if gcache is not None:
                            gcache.close()
                        self._refresh_gcache_mtime()
                    if not delta_res.error:
                        # Mutate state ONLY after confirming delta evaluation succeeded
                        for rel in deleted:
                            self._findings_by_file.pop(rel, None)
                            self._checked_files.discard(rel)
                        self._prune_cross_file_dup_refs(impacted_set | deleted)
                        for rel in impacted_sorted:
                            self._findings_by_file.pop(rel, None)
                        if "types" in checks_norm:
                            # A checker judges the whole project: its answer replaces every earlier `types` finding.
                            self._drop_family_findings("types")

                        delta_by_file: dict[str, list[_gates.QualityGateFinding]] = defaultdict(list)
                        for f in delta_res.findings:
                            delta_by_file[f.file].append(f)
                        for rel, bucket in delta_by_file.items():
                            if rel in impacted_set:
                                self._findings_by_file[rel] = tuple(bucket)
                            else:
                                # Never overwrite unrelated files; only merge cross-file DUP001 referencing impacted files
                                dup_additions = [
                                    f for f in bucket
                                    if f.family == "types"
                                    or (f.rule_id == "DUP001" and f.metadata.get("match_file") in impacted_set)
                                ]
                                if dup_additions:
                                    existing = list(self._findings_by_file.get(rel, ()))
                                    existing.extend(dup_additions)
                                    self._findings_by_file[rel] = tuple(existing)

                        for rel in impacted_sorted:
                            if rel in self._graph_files or rel in self._checked_files:
                                self._checked_files.add(rel)

                        elapsed_ms = (time.perf_counter() - t0) * 1000.0
                        merged = _rebuild_merged_result(
                            self._last_result,
                            self._findings_by_file,
                            tuple(sorted(self._checked_files)),
                            strict=strict,
                            fail_on=fail_on,
                            block_rules=block_rules,
                            elapsed_ms=elapsed_ms,
                            min_diff_coverage=min_diff_coverage,
                            min_impact_coverage=min_impact_coverage,
                        )
                        self._merkle = next_tree
                        self._last_result = merged
                        return RealtimeUpdate(
                            result=merged,
                            diff=diff,
                            mode="incremental",
                            merkle_root=next_tree.root_hash,
                            impacted_files=impacted_sorted,
                            elapsed_ms=round(elapsed_ms, 2),
                        )
                else:
                    # Pure deletion with no remaining dependents
                    for rel in deleted:
                        self._findings_by_file.pop(rel, None)
                        self._checked_files.discard(rel)
                    self._prune_cross_file_dup_refs(deleted)
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    merged = _rebuild_merged_result(
                        self._last_result,
                        self._findings_by_file,
                        tuple(sorted(self._checked_files)),
                        strict=strict,
                        fail_on=fail_on,
                        block_rules=block_rules,
                        elapsed_ms=elapsed_ms,
                        min_diff_coverage=min_diff_coverage,
                        min_impact_coverage=min_impact_coverage,
                    )
                    self._merkle = next_tree
                    self._last_result = merged
                    return RealtimeUpdate(
                        result=merged,
                        diff=diff,
                        mode="incremental",
                        merkle_root=next_tree.root_hash,
                        impacted_files=(),
                        elapsed_ms=round(elapsed_ms, 2),
                    )

            # Full path (first run, options changed, manifest/config edited, or > 25 files changed)
            gcache = self._acquire_gcache(use_cache)
            if gcache is not None:
                gcache.seed_from_merkle(next_tree)
            try:
                full_res = _gates.run_quality_gates(
                    self.abs_root,
                    checks=checks,
                    depth=depth,
                    include_surfaces=include_surfaces,
                    min_diff_coverage=min_diff_coverage,
                    min_impact_coverage=min_impact_coverage,
                    max_blast_radius=max_blast_radius,
                    strict=strict,
                    fail_on=fail_on,
                    block_rules=block_rules,
                    no_refresh=True,
                    cwd=cwd,
                    jobs=jobs,
                    use_cache=use_cache,
                    preloaded_graph=preloaded_graph,
                    preloaded_cache=gcache,
                    merkle_tree=next_tree,
                )
            finally:
                if gcache is not None:
                    gcache.close()
                self._refresh_gcache_mtime()
            if not full_res.error:
                self._merkle = next_tree
                self._opts_key = opts_key
                self._index_result(full_res)
            else:
                self._last_result = full_res
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return RealtimeUpdate(
                result=full_res,
                diff=diff,
                mode="full",
                merkle_root=next_tree.root_hash,
                impacted_files=full_res.checked_files,
                elapsed_ms=elapsed_ms,
            )


def _format_watch_event(
    event_kind: str,
    update: RealtimeUpdate,
    *,
    fmt: str,
    strict: bool,
    fail_on: Optional[str],
    block_rules: Optional[Sequence[str]],
    tool_version: str,
    executions: Executions,
) -> str:
    """Format one watch lifecycle event (`ready` or `update`) for stdout."""
    res = update.result
    if fmt == "ndjson":
        payload_obj = json.loads(
            _formats.format_gate_result(
                res,
                "json",
                strict=strict,
                fail_on=fail_on,
                block_rules=block_rules,
                tool_version=tool_version,
                rule_catalog=_gates.RULE_CATALOG,
            )
        )
        envelope = {
            "event": event_kind,
            "mode": update.mode,
            "merkle_root": update.merkle_root,
            "elapsed_ms": update.elapsed_ms,
            "status": res.status,
            "exit_code": res.exit_code,
            "findings_count": len(res.findings),
            "changed": {
                "added": list(update.diff.added),
                "modified": list(update.diff.modified),
                "deleted": list(update.diff.deleted),
                "changed_dirs": list(update.diff.changed_dirs),
            },
            "impacted_files": list(update.impacted_files),
            "result": payload_obj,
        }
        if executions.identity:
            envelope["runtime"] = executions.summary()
        return json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))

    if fmt == "human":
        n_err = sum(1 for f in res.findings if f.severity == "error")
        n_warn = sum(1 for f in res.findings if f.severity == "warning")
        changed_n = len(update.diff.added) + len(update.diff.modified) + len(update.diff.deleted)
        header = (
            f"[wingbox watch] {event_kind} ({update.mode}, {update.elapsed_ms:.1f} ms) "
            f"status={res.status} errors={n_err} warnings={n_warn} "
            f"changed={changed_n} impacted={len(update.impacted_files)} "
            f"merkle={update.merkle_root[:12]}"
        )
        lines = [header]
        if executions.identity:
            lines.append(f"  QuickJS executions: {executions.current} current, "
                         f"{executions.history} historical, {executions.invalid} invalid")
        if event_kind == "update" and update.impacted_files:
            impacted_set = set(update.impacted_files)
            shown = [f for f in res.findings if f.file in impacted_set][:20]
        else:
            shown = list(res.findings[:20])
        for f in shown:
            lines.append(f"  {f.severity:7s} {f.rule_id:8s} {f.file}:{f.line} {f.message}")
        if len(res.findings) > len(shown):
            lines.append(f"  ... ({len(res.findings) - len(shown)} more findings)")
        return "\n".join(lines)

    return _formats.format_gate_result(
        res,
        fmt,
        strict=strict,
        fail_on=fail_on,
        block_rules=block_rules,
        tool_version=tool_version,
        rule_catalog=_gates.RULE_CATALOG,
    )


def run_watch_loop(
    root: str,
    *,
    checks: Optional[Sequence[str]] = None,
    depth: int = 2,
    strict: bool = False,
    fail_on: Optional[str] = None,
    block_rules: Optional[Sequence[str]] = None,
    fmt: str = "human",
    interval_ms: int = 500,
    jobs: Optional[int] = None,
    use_cache: bool = True,
    once: bool = False,
    max_events: Optional[int] = None,
    tool_version: str = "",
    graph_loader: Optional[Callable[[], Any]] = None,
    on_change_refresh: Optional[Callable[[], None]] = None,
    out_stream: Any = None,
) -> int:
    """Run the Merkle-backed realtime watch loop until interrupted (or `--once`)."""
    stream = out_stream if out_stream is not None else sys.stdout
    stop_event = threading.Event()

    def _handle_signal(_signum: int, _frame: Any) -> None:
        stop_event.set()

    prev_sigint = None
    prev_sigterm = None
    if threading.current_thread() is threading.main_thread():
        try:
            prev_sigint = signal.signal(signal.SIGINT, _handle_signal)
            prev_sigterm = signal.signal(signal.SIGTERM, _handle_signal)
        except (ValueError, OSError):
            pass

    session = RealtimeGateSession(root)
    events_emitted = 0
    interval_sec = max(0.05, float(interval_ms) / 1000.0)

    try:
        graph = graph_loader() if graph_loader is not None else None
        executions = Executions(root)
        executions.poll()
        initial = session.evaluate(
            preloaded_graph=graph,
            checks=checks,
            depth=depth,
            strict=strict,
            fail_on=fail_on,
            block_rules=block_rules,
            jobs=jobs,
            use_cache=use_cache,
            force_full=False,
        )
        if initial.result.error:
            print(f"[wingbox watch] ERROR: {initial.result.error}", file=sys.stderr)
            return int(initial.result.exit_code or 2)

        stream.write(
            _format_watch_event(
                "ready",
                initial,
                fmt=fmt,
                strict=strict,
                fail_on=fail_on,
                block_rules=block_rules,
                tool_version=tool_version,
                executions=executions,
            )
            + "\n"
        )
        stream.flush()
        events_emitted += 1

        if once or (max_events is not None and events_emitted >= max_events):
            return int(initial.result.exit_code)

        while not stop_event.is_set():
            stop_event.wait(interval_sec)
            if stop_event.is_set():
                break
            next_tree, diff = session.check_merkle()
            changed = bool(diff.added or diff.modified or diff.deleted)
            if not changed and not executions.poll():
                session.advance_merkle(next_tree)
                continue
            if changed and on_change_refresh is not None:
                try:
                    on_change_refresh()
                except Exception:
                    pass
                # Re-scan Merkle tree if graph refresh updated .wingbox/index.sexp
                next_tree, diff = session.check_merkle()
            if graph_loader is not None:
                try:
                    graph = graph_loader()
                except Exception:
                    pass
            if changed:
                executions.poll()
            update = session.evaluate(
                preloaded_graph=graph,
                checks=checks,
                depth=depth,
                strict=strict,
                fail_on=fail_on,
                block_rules=block_rules,
                jobs=jobs,
                use_cache=use_cache,
                precomputed_tree=next_tree,
            )
            stream.write(
                _format_watch_event(
                    "update",
                    update,
                    fmt=fmt,
                    strict=strict,
                    fail_on=fail_on,
                    block_rules=block_rules,
                    tool_version=tool_version,
                    executions=executions,
                )
                + "\n"
            )
            stream.flush()
            events_emitted += 1
            if max_events is not None and events_emitted >= max_events:
                break
        return 0
    except (KeyboardInterrupt, BrokenPipeError):
        return 0
    finally:
        session.close()
        if prev_sigint is not None:
            try:
                signal.signal(signal.SIGINT, prev_sigint)
            except (ValueError, OSError):
                pass
        if prev_sigterm is not None:
            try:
                signal.signal(signal.SIGTERM, prev_sigterm)
            except (ValueError, OSError):
                pass


__all__ = [
    "RealtimeGateSession",
    "RealtimeUpdate",
    "run_watch_loop",
]
