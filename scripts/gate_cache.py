"""Persistent per-file SHA-256 cache and worker-count helper for Wingbox Quality Gates.

Stores per-file extracted metrics/findings keyed by exact file content SHA-256 under
`.wingbox/cache.gate.json` (ignored by `.wingbox/.gitignore`'s `cache*` rule).
Unchanged files on warm runs are served directly from cache; any file whose content
SHA-256 changes invalidates only its own entry.
"""
from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
import hashlib
import importlib.metadata
import json
import multiprocessing
import os
import stat
import sys
import threading
import time
from typing import AbstractSet, Any, Callable, Mapping, Optional, Sequence

if __package__:
    from . import portable as _portable
else:
    import portable as _portable  # type: ignore[no-redef]

GATE_CACHE_VERSION = 6
GATE_CACHE_REL_PATH = os.path.join(".wingbox", "cache.gate.json")
GATE_SNAPSHOT_REL_PATH = os.path.join(".wingbox", "cache.gate-snapshot.json")
DEFAULT_MAX_WORKERS = 8
# Files modified within the last 2 seconds always re-hash content bytes to eliminate any mtime race.
_MTIME_SAFETY_WINDOW_NS = 2_000_000_000
_TOOL_VERSION_TAG: Optional[str] = None


def tool_version_tag() -> str:
    """Return installed Wingbox package version once per process for cache schema isolation."""
    global _TOOL_VERSION_TAG
    if _TOOL_VERSION_TAG is None:
        try:
            _TOOL_VERSION_TAG = importlib.metadata.version("wingbox")
        except importlib.metadata.PackageNotFoundError:
            _TOOL_VERSION_TAG = "0+unknown"
    return _TOOL_VERSION_TAG


# Directories always skipped at every depth during Merkle tree walks.
_MERKLE_SKIP_DIRS: frozenset[str] = frozenset({
    ".git",
    ".hg",
    ".svn",
    ".wingbox",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".next",
    ".nuxt",
    ".svelte-kit",
    ".turbo",
    ".cache",
    ".runtime",
    ".test-tmp",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
})

# Generic build/output folder names skipped only at workspace root (unless listed in `.gitignore`).
_MERKLE_ROOT_ONLY_SKIP_DIRS: frozenset[str] = frozenset({
    "target",
    "vendor",
    "dist",
    "build",
    "out",
    "coverage",
})

_MERKLE_WINGBOX_CONTROL_FILES: tuple[str, ...] = (
    "index.sexp",
    "index.uses.sexp",
    "config.yaml",
    "baseline.sexp",
    "decisions.sexp",
    "learned.sexp",
)


def _is_single_threaded_linux() -> bool:
    """Return True only when both Python and Linux /proc/self/status report exactly 1 thread."""
    if threading.active_count() != 1:
        return False
    try:
        with open("/proc/self/status", "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if line.startswith("Threads:"):
                    return line.split(":", 1)[1].strip() == "1"
    except OSError:
        return False
    return False


def make_process_pool(max_workers: int) -> ProcessPoolExecutor:
    """Create a `ProcessPoolExecutor` using `fork` on single-threaded Linux, default context elsewhere.

    macOS uses `spawn` because XNU copy-on-write page faults on Python refcounts hurt `fork`
    throughput; pair with `SharedProcessPool` to pay worker startup at most once per run.
    """
    wanted = os.environ.get("WINGBOX_START_METHOD", "")
    if wanted:
        try:
            ctx = multiprocessing.get_context(wanted)
            return ProcessPoolExecutor(max_workers=max_workers, mp_context=ctx)
        except (ValueError, RuntimeError, OSError):
            pass
    elif sys.platform.startswith("linux") and _is_single_threaded_linux():
        try:
            ctx = multiprocessing.get_context("fork")
            return ProcessPoolExecutor(max_workers=max_workers, mp_context=ctx)
        except (ValueError, RuntimeError, OSError):
            pass
    return ProcessPoolExecutor(max_workers=max_workers)


class SharedProcessPool:
    """Lazily instantiated process pool shared across all gate families in one run.

    Zero startup cost when every file hits cache or when `jobs <= 1`.
    """

    def __init__(self, max_workers: int) -> None:
        self.max_workers = max(1, int(max_workers))
        self._pool: Optional[ProcessPoolExecutor] = None
        self._failed = False

    def map_batches(self, fn: Callable[[Any], Any], batches: Sequence[Any]) -> Optional[list[Any]]:
        """Run `fn` across `batches` in the shared pool; return None if pool unavailable."""
        if self.max_workers <= 1 or self._failed or len(batches) <= 1:
            return None
        try:
            if self._pool is None:
                self._pool = make_process_pool(self.max_workers)
            return list(self._pool.map(fn, batches))
        except (OSError, RuntimeError, PermissionError):
            self._failed = True
            self.close()
            return None

    def close(self) -> None:
        if self._pool is not None:
            try:
                self._pool.shutdown(wait=True)
            except Exception:
                pass
            self._pool = None

    def __enter__(self) -> "SharedProcessPool":
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        self.close()


def resolve_jobs(jobs: Optional[int] = None) -> int:
    """Resolve effective worker count for parallel gate checks.

    - `None` or `<= 0`: auto (`min(portable.worker_count(), DEFAULT_MAX_WORKERS)`).
    - `>= 1`: explicit worker count (`1` runs strictly sequentially).
    """
    if jobs is None or jobs <= 0:
        return max(1, min(_portable.worker_count(), DEFAULT_MAX_WORKERS))
    return int(jobs)


def sha256_bytes(data: bytes) -> str:
    """Return hex SHA-256 digest of raw bytes."""
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    """Return hex SHA-256 digest of UTF-8 encoded text."""
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def config_digest(payload: Any) -> str:
    """Return short deterministic SHA-256 digest of a JSON-serializable config object."""
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _atomic_write_wingbox_json(abs_root: str, target_path: str, prefix: str, payload: dict[str, Any]) -> bool:
    """Atomically write JSON into `.wingbox/`, refusing symlinks/junctions (including TOCTOU re-check)."""
    wingbox_dir = os.path.join(abs_root, ".wingbox")
    try:
        _portable.refuse_links(wingbox_dir)
        _portable.refuse_links(target_path)
    except _portable.LinkRefused:
        return False
    if not os.path.isdir(wingbox_dir):
        return False

    tmp_path: Optional[str] = None
    try:
        pid = os.getpid()
        tid = threading.get_ident()
        for attempt in range(32):
            candidate = os.path.join(
                wingbox_dir, f"{prefix}{pid}.{tid}.{time.time_ns()}.{attempt}.tmp"
            )
            try:
                with _portable.open_unlinked(candidate, "x", encoding="utf-8", newline="\n") as handle:
                    tmp_path = candidate
                    json.dump(
                        payload,
                        handle,
                        separators=(",", ":"),
                        sort_keys=False,
                        check_circular=False,
                    )
                break
            except FileExistsError:
                continue
        if tmp_path is None:
            return False
        # TOCTOU re-check immediately before atomic rename
        _portable.refuse_links(target_path)
        _portable.replace(tmp_path, target_path)
        return True
    except (_portable.LinkRefused, OSError):
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        return False


class GateCache:
    """Per-file SHA-256 cache stored at `<root>/.wingbox/cache.gate.json`."""

    def __init__(self, abs_root: str, enabled: bool = True) -> None:
        self.abs_root = os.path.abspath(abs_root)
        self.cache_path = os.path.join(self.abs_root, GATE_CACHE_REL_PATH)
        self.enabled = enabled
        self._entries: dict[str, dict[str, Any]] = {}
        self._meta: dict[str, Any] = {}
        self._run_sha256: dict[str, Optional[str]] = {}
        self._run_stat: dict[str, tuple[int, int]] = {}
        self._now_ns = time.time_ns()
        self._dirty = False
        self._shared_pool: Optional[SharedProcessPool] = None

    def map_batches(
        self,
        fn: Callable[[Any], Any],
        batches: Sequence[Any],
        jobs: int,
    ) -> Optional[list[Any]]:
        """Execute `fn` across `batches` using one lazily-created shared process pool."""
        if jobs <= 1 or len(batches) <= 1:
            return None
        if self._shared_pool is None:
            self._shared_pool = SharedProcessPool(jobs)
        return self._shared_pool.map_batches(fn, batches)

    def close(self) -> None:
        if self._shared_pool is not None:
            self._shared_pool.close()
            self._shared_pool = None

    @classmethod
    def load(cls, abs_root: str, *, enabled: bool = True) -> "GateCache":
        """Load `.wingbox/cache.gate.json` if present and matching schema & tool version."""
        inst = cls(abs_root, enabled=enabled)
        if not enabled:
            return inst
        try:
            raw = _portable.read_text(inst.cache_path)
            if raw is None:
                return inst
            data = json.loads(raw)
        except (OSError, ValueError):
            return inst
        if (
            not isinstance(data, dict)
            or data.get("schema") != GATE_CACHE_VERSION
            or data.get("version") != tool_version_tag()
        ):
            return inst
        files = data.get("files")
        if isinstance(files, dict):
            for rel, entry in files.items():
                if (
                    isinstance(rel, str)
                    and isinstance(entry, dict)
                    and isinstance(entry.get("sha256"), str)
                    and isinstance(entry.get("sections"), dict)
                ):
                    inst._entries[rel] = entry
        meta = data.get("meta")
        if isinstance(meta, dict):
            inst._meta = meta
        return inst

    def reset_run_cache(self) -> None:
        """Clear per-run memoized SHA-256 and stat caches before starting a new evaluation."""
        self._run_sha256.clear()
        self._run_stat.clear()
        self._now_ns = time.time_ns()

    def get_meta(self, key: str) -> Any:
        if not self.enabled:
            return None
        return self._meta.get(key)

    def put_meta(self, key: str, value: Any) -> None:
        if not self.enabled:
            return
        if self._meta.get(key) != value:
            self._meta[key] = value
            self._dirty = True

    def evict_meta_prefix(self, prefix: str, keep: int = 1) -> None:
        """Evict older `_meta` entries matching `prefix`, retaining at most `keep` most recent keys."""
        if not self.enabled or not self._meta:
            return
        limit = max(0, int(keep))
        matching = [k for k in self._meta if k.startswith(prefix)]
        if len(matching) <= limit:
            return
        to_drop = matching[: len(matching) - limit] if limit > 0 else matching
        for k in to_drop:
            del self._meta[k]
        self._dirty = True

    def file_sha256(
        self,
        rel_path: str,
        *,
        text_cache: Optional[dict[str, Optional[str]]] = None,
    ) -> Optional[str]:
        """Return content SHA-256 of `rel_path` (memoized once per run).

        Returns `None` immediately when cache is disabled. Uses `(st_size, st_mtime_ns)`
        fast-path for files older than 2 seconds whose stat matches the cached entry;
        otherwise hashes raw file bytes directly via SHA-256 and only seals non-zero
        `mtime_ns` when outside the 2-second safety window.
        """
        if not self.enabled:
            return None
        norm = rel_path.replace("\\", "/")
        if norm in self._run_sha256:
            return self._run_sha256[norm]
        full = os.path.join(self.abs_root, norm)
        try:
            st = os.stat(full)
        except OSError:
            self._run_sha256[norm] = None
            return None
        if not stat.S_ISREG(st.st_mode):
            self._run_sha256[norm] = None
            return None
        fsize = st.st_size
        fmtime = st.st_mtime_ns
        now_ns = time.time_ns()
        outside_window = (now_ns - fmtime) >= _MTIME_SAFETY_WINDOW_NS
        safe_mtime = fmtime if outside_window else 0
        self._run_stat[norm] = (fsize, safe_mtime)

        entry = self._entries.get(norm)
        if (
            entry is not None
            and entry.get("size") == fsize
            and entry.get("mtime_ns") == fmtime
            and fmtime != 0
            and outside_window
        ):
            cached_sha = entry["sha256"]
            self._run_sha256[norm] = cached_sha
            return cached_sha

        try:
            with open(full, "rb") as handle:
                raw = handle.read()
        except OSError:
            self._run_sha256[norm] = None
            return None
        digest = sha256_bytes(raw)
        self._run_sha256[norm] = digest
        if entry is not None and entry.get("sha256") == digest:
            if entry.get("size") != fsize or entry.get("mtime_ns") != safe_mtime:
                entry["size"] = fsize
                entry["mtime_ns"] = safe_mtime
                self._dirty = True
        return digest

    def get_section(self, rel_path: str, sha256: Optional[str], section_key: str) -> Any:
        """Return cached section payload if `rel_path`'s SHA-256 matches, else None."""
        if not self.enabled or not sha256:
            return None
        norm = rel_path.replace("\\", "/")
        entry = self._entries.get(norm)
        if not entry or entry.get("sha256") != sha256:
            return None
        sections = entry.get("sections")
        if not isinstance(sections, dict):
            return None
        return sections.get(section_key)

    def put_section(self, rel_path: str, sha256: Optional[str], section_key: str, value: Any) -> None:
        """Store cached section payload for `(rel_path, sha256, section_key)`."""
        if not self.enabled or not sha256:
            return
        norm = rel_path.replace("\\", "/")
        st_info = self._run_stat.get(norm)
        entry = self._entries.get(norm)
        if entry is None or entry.get("sha256") != sha256:
            entry = {"sha256": sha256, "sections": {}}
            if st_info is not None:
                entry["size"] = st_info[0]
                entry["mtime_ns"] = st_info[1]
            self._entries[norm] = entry
        elif st_info is not None and (entry.get("size") != st_info[0] or entry.get("mtime_ns") != st_info[1]):
            entry["size"] = st_info[0]
            entry["mtime_ns"] = st_info[1]
            self._dirty = True
        sections = entry["sections"]
        if sections.get(section_key) != value:
            sections[section_key] = value
            self._dirty = True

    def merkle_prev_files(self) -> dict[str, tuple[str, int, int]]:
        """Stat hints `rel -> (sha256, size, mtime_ns)` that let `build_merkle_tree` skip re-reading unchanged files."""
        if not self.enabled:
            return {}
        return {
            rel: (entry["sha256"], int(entry.get("size") or 0), int(entry.get("mtime_ns") or 0))
            for rel, entry in self._entries.items()
            if entry.get("mtime_ns")
        }

    def seed_from_merkle(self, tree: "MerkleTree") -> None:
        """Pre-populate in-memory run SHA-256 and stat maps from an already-walked MerkleTree."""
        for rel, (sha, size, mtime_ns) in tree.files.items():
            self._run_sha256[rel] = sha
            self._run_stat[rel] = (size, mtime_ns)

    def prune(self, valid_files: AbstractSet[str]) -> None:
        """Remove entries for files that no longer exist in the repository."""
        if not self.enabled or not self._entries:
            return
        stale = [k for k in self._entries if k not in valid_files]
        if stale:
            for k in stale:
                del self._entries[k]
            self._dirty = True

    def save(self) -> bool:
        """Atomically persist `.wingbox/cache.gate.json` if dirty and `.wingbox/` is a safe non-symlink dir."""
        if not self.enabled or not self._dirty:
            return False
        payload = {
            "schema": GATE_CACHE_VERSION,
            "version": tool_version_tag(),
            "meta": self._meta,
            "files": self._entries,
        }
        if _atomic_write_wingbox_json(self.abs_root, self.cache_path, "cache.gate.", payload):
            self._dirty = False
            return True
        return False


@dataclass(frozen=True)
class MerkleTree:
    """Hierarchical content-addressed Merkle tree of a workspace + `.wingbox` control files."""

    root_hash: str
    dir_hashes: dict[str, str]
    # rel_path -> (sha256_hex, st_size, st_mtime_ns)
    files: dict[str, tuple[str, int, int]]


@dataclass(frozen=True)
class MerkleDiff:
    """Exact file-level delta derived by comparing two Merkle trees top-down."""

    added: tuple[str, ...]
    modified: tuple[str, ...]
    deleted: tuple[str, ...]
    changed_dirs: tuple[str, ...]

    @property
    def is_empty(self) -> bool:
        return not (self.added or self.modified or self.deleted)


def _gitignore_skip_dir_names(abs_root: str) -> tuple[frozenset[str], frozenset[str]]:
    """Extract explicit trailing-slash directory ignores from root `.gitignore`.

    Returns `(all_depth_skip_dirs, root_only_skip_dirs)`, separating unanchored `dir/`
    patterns from root-anchored `/dir/` patterns and never skipping non-directory files.
    """
    gi_path = os.path.join(abs_root, ".gitignore")
    extra_all: set[str] = set()
    extra_root: set[str] = set()
    try:
        with open(gi_path, "r", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#") or line.startswith("!"):
                    continue
                if any(ch in line for ch in "*?[]"):
                    continue
                if not line.endswith("/"):
                    continue
                if line.startswith("/"):
                    cleaned = line[1:-1]
                    if cleaned and "/" not in cleaned:
                        extra_root.add(cleaned)
                else:
                    cleaned = line[:-1]
                    if cleaned and "/" not in cleaned:
                        extra_all.add(cleaned)
    except OSError:
        pass
    return (
        _MERKLE_SKIP_DIRS | frozenset(extra_all),
        _MERKLE_ROOT_ONLY_SKIP_DIRS | frozenset(extra_root),
    )


def _hash_leaf_file(
    full_path: str,
    st_size: int,
    st_mtime_ns: int,
    prev_entry: Optional[tuple[str, int, int]],
    now_ns: int,
) -> Optional[str]:
    """Return content SHA-256 for a leaf file, using stat-hint if older than 2s and unchanged."""
    if (
        prev_entry is not None
        and prev_entry[1] == st_size
        and prev_entry[2] == st_mtime_ns
        and prev_entry[2] != 0
        and (now_ns - st_mtime_ns) >= _MTIME_SAFETY_WINDOW_NS
    ):
        return prev_entry[0]
    try:
        with open(full_path, "rb") as fh:
            return sha256_bytes(fh.read())
    except OSError:
        return None


def _is_regular_file(path: str) -> bool:
    try:
        return stat.S_ISREG(os.stat(path).st_mode)
    except OSError:
        return False


def _read_git_head_marker(abs_root: str) -> Optional[str]:
    """Read `.git/HEAD` (and its target ref if symbolic) without spawning `git`."""
    git_dir = os.path.join(abs_root, ".git")
    if _is_regular_file(git_dir):
        try:
            with open(git_dir, "r", encoding="utf-8", errors="replace") as fh:
                line = fh.readline().strip()
            if line.startswith("gitdir:"):
                raw = line[len("gitdir:"):].strip()
                git_dir = raw if os.path.isabs(raw) else os.path.normpath(os.path.join(abs_root, raw))
        except OSError:
            return None
    if not os.path.isdir(git_dir):
        return None
    head_path = os.path.join(git_dir, "HEAD")
    if not _is_regular_file(head_path):
        return None
    try:
        with open(head_path, "r", encoding="utf-8", errors="replace") as fh:
            head_val = fh.read().strip()
    except OSError:
        return None
    if head_val.startswith("ref:"):
        ref_rel = head_val[4:].strip()
        ref_parts = ref_rel.split("/")
        if (
            not ref_rel.startswith("refs/")
            or "\\" in ref_rel
            or os.path.isabs(ref_rel)
            or ".." in ref_parts
        ):
            return head_val
        ref_path = os.path.join(git_dir, *ref_parts)
        if _is_regular_file(ref_path):
            try:
                with open(ref_path, "r", encoding="utf-8", errors="replace") as fh:
                    return f"{ref_rel}:{fh.read().strip()}"
            except OSError:
                pass
        packed = os.path.join(git_dir, "packed-refs")
        if _is_regular_file(packed):
            try:
                with open(packed, "r", encoding="utf-8", errors="replace") as fh:
                    for pline in fh:
                        if pline.startswith("#") or pline.startswith("^"):
                            continue
                        parts = pline.strip().split(" ", 1)
                        if len(parts) == 2 and parts[1] == ref_rel:
                            return f"{ref_rel}:{parts[0]}"
            except OSError:
                pass
    return head_val


def build_merkle_tree(
    abs_root: str,
    prev_files: Optional[Mapping[str, tuple[str, int, int]]] = None,
) -> MerkleTree:
    """Build a deterministic bottom-up SHA-256 Merkle tree of `abs_root`.

    Tracks all non-ignored repository files plus `.wingbox/` control files (`index.sexp`,
    `index.uses.sexp`, `config.yaml`, `baseline.sexp`, `decisions.sexp`, `learned.sexp`,
    and any extra `*.sexp` baseline files), excluding cache/lock/tmp artifacts so cache
    writes never self-invalidate the root hash.
    """
    abs_root = os.path.abspath(abs_root)
    skip_all_dirs, skip_root_dirs = _gitignore_skip_dir_names(abs_root)
    prev = prev_files or {}
    now_ns = time.time_ns()

    files_out: dict[str, tuple[str, int, int]] = {}
    dir_hashes: dict[str, str] = {}

    def _walk_dir(dir_abs: str, dir_rel: str) -> str:
        child_files: list[tuple[str, str]] = []
        child_dirs: list[tuple[str, str]] = []
        try:
            with os.scandir(dir_abs) as it:
                entries = list(it)
        except OSError:
            entries = []

        sub_dirs: list[tuple[str, str]] = []
        for entry in entries:
            name = entry.name
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                continue
            if is_dir:
                if name in skip_all_dirs or (not dir_rel and name in skip_root_dirs):
                    continue
                sub_rel = f"{dir_rel}/{name}" if dir_rel else name
                sub_dirs.append((name, sub_rel))
                continue
            try:
                is_file = entry.is_file(follow_symlinks=False)
                if not is_file:
                    continue
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            file_rel = f"{dir_rel}/{name}" if dir_rel else name
            sha = _hash_leaf_file(entry.path, st.st_size, st.st_mtime_ns, prev.get(file_rel), now_ns)
            if sha is None:
                continue
            safe_mtime = st.st_mtime_ns if (now_ns - st.st_mtime_ns) >= _MTIME_SAFETY_WINDOW_NS else 0
            files_out[file_rel] = (sha, st.st_size, safe_mtime)
            child_files.append((name, sha))

        for name, sub_rel in sorted(sub_dirs):
            sub_hash = _walk_dir(os.path.join(dir_abs, name), sub_rel)
            child_dirs.append((name, sub_hash))

        # At workspace root, also hash `.wingbox/` control files into a synthetic `.wingbox` subtree
        if not dir_rel:
            wb_dir = os.path.join(abs_root, ".wingbox")
            if os.path.isdir(wb_dir) and not _portable._is_link(wb_dir):
                control_names: set[str] = set(_MERKLE_WINGBOX_CONTROL_FILES)
                try:
                    with os.scandir(wb_dir) as wb_it:
                        for wb_entry in wb_it:
                            wname = wb_entry.name
                            if not wname.endswith(".sexp"):
                                continue
                            if (
                                wname == "graph-runtime.sexp"  # Observations never change source identity.
                                or wname.startswith("index")
                                or wname.startswith("cache")
                                or wname.endswith(".tmp")
                                or wname.endswith(".lock")
                            ):
                                continue
                            control_names.add(wname)
                except OSError:
                    pass
                wb_children: list[tuple[str, str]] = []
                for cname in sorted(control_names):
                    cfull = os.path.join(wb_dir, cname)
                    try:
                        st = os.lstat(cfull)
                        if not stat.S_ISREG(st.st_mode):
                            continue
                    except OSError:
                        continue
                    crel = f".wingbox/{cname}"
                    csha = _hash_leaf_file(cfull, st.st_size, st.st_mtime_ns, prev.get(crel), now_ns)
                    if csha is None:
                        continue
                    safe_cmtime = st.st_mtime_ns if (now_ns - st.st_mtime_ns) >= _MTIME_SAFETY_WINDOW_NS else 0
                    files_out[crel] = (csha, st.st_size, safe_cmtime)
                    wb_children.append((cname, csha))
                if wb_children:
                    wb_payload = "\n".join(f"F\t{n}\t{h}" for n, h in sorted(wb_children)).encode(
                        "utf-8", errors="surrogatepass"
                    )
                    wb_hash = sha256_bytes(wb_payload)
                    dir_hashes[".wingbox"] = wb_hash
                    child_dirs.append((".wingbox", wb_hash))
            head_marker = _read_git_head_marker(abs_root)
            if head_marker is not None:
                child_files.append(
                    (".git/HEAD", sha256_bytes(head_marker.encode("utf-8", errors="surrogatepass")))
                )

        lines = [f"F\t{n}\t{h}" for n, h in sorted(child_files)]
        lines.extend(f"D\t{n}\t{h}" for n, h in sorted(child_dirs))
        d_hash = sha256_bytes("\n".join(lines).encode("utf-8", errors="surrogatepass"))
        dir_hashes[dir_rel] = d_hash
        return d_hash

    root_hash = _walk_dir(abs_root, "")
    return MerkleTree(root_hash=root_hash, dir_hashes=dir_hashes, files=files_out)


def diff_merkle_trees(old_tree: MerkleTree, new_tree: MerkleTree) -> MerkleDiff:
    """Compute exact `(added, modified, deleted, changed_dirs)` via Merkle subtree pruning."""
    if old_tree.root_hash == new_tree.root_hash:
        return MerkleDiff(added=(), modified=(), deleted=(), changed_dirs=())

    changed_dirs = sorted(
        d
        for d in (set(old_tree.dir_hashes) | set(new_tree.dir_hashes))
        if old_tree.dir_hashes.get(d) != new_tree.dir_hashes.get(d)
    )
    changed_dir_set = set(changed_dirs)

    def _parent_dir(rel: str) -> str:
        return rel.rpartition("/")[0]

    # Only inspect files whose immediate parent directory hash changed!
    old_candidates = {f for f in old_tree.files if _parent_dir(f) in changed_dir_set}
    new_candidates = {f for f in new_tree.files if _parent_dir(f) in changed_dir_set}

    added = tuple(sorted(new_candidates - old_candidates))
    deleted = tuple(sorted(old_candidates - new_candidates))
    modified = tuple(
        sorted(
            f
            for f in (old_candidates & new_candidates)
            if old_tree.files[f][0] != new_tree.files[f][0]
        )
    )
    return MerkleDiff(
        added=added,
        modified=modified,
        deleted=deleted,
        changed_dirs=tuple(changed_dirs),
    )


def load_verified_snapshot(
    abs_root: str,
    opts_key: str,
) -> tuple[Optional[dict[str, Any]], Optional[MerkleTree]]:
    """Verify full-repo gate snapshot via Merkle root hash (works in git and non-git repos).

    Returns `(cached_result_dict, current_merkle_tree)`:
    - `(result, tree)` on exact Merkle root hit (zero files added/modified/deleted).
    - `(None, tree)` on miss, returning the already-walked `tree` so the caller can reuse
      leaf SHA-256 digests without re-walking disk.
    """
    snap_path = os.path.join(abs_root, GATE_SNAPSHOT_REL_PATH)
    try:
        raw = _portable.read_text(snap_path)
        if raw is None:
            return None, None
        data = json.loads(raw)
    except (OSError, ValueError):
        return None, None
    if (
        not isinstance(data, dict)
        or data.get("schema") != GATE_CACHE_VERSION
        or data.get("version") != tool_version_tag()
    ):
        return None, None

    raw_files = data.get("merkle_files")
    prev_files: dict[str, tuple[str, int, int]] = {}
    if isinstance(raw_files, dict):
        for rel, row in raw_files.items():
            if isinstance(rel, str) and isinstance(row, list) and len(row) == 3:
                prev_files[rel] = (str(row[0]), int(row[1]), int(row[2]))

    current_tree = build_merkle_tree(abs_root, prev_files=prev_files)
    if data.get("merkle_root") != current_tree.root_hash:
        return None, current_tree

    snapshots = data.get("snapshots")
    if not isinstance(snapshots, dict):
        return None, current_tree
    snap = snapshots.get(opts_key)
    if not isinstance(snap, dict):
        return None, current_tree
    res = snap.get("result")
    return (res if isinstance(res, dict) else None), current_tree


def save_verified_snapshot(
    abs_root: str,
    opts_key: str,
    gcache: GateCache,
    checked_files: Sequence[str],
    result_payload: dict[str, Any],
    *,
    merkle_tree: Optional[MerkleTree] = None,
) -> bool:
    """Persist full-repo gate snapshot keyed by the workspace Merkle tree root hash."""
    _ = checked_files
    snap_path = os.path.join(abs_root, GATE_SNAPSHOT_REL_PATH)
    wingbox_dir = os.path.join(abs_root, ".wingbox")
    try:
        _portable.refuse_links(wingbox_dir)
        _portable.refuse_links(snap_path)
    except _portable.LinkRefused:
        return False
    if not os.path.isdir(wingbox_dir):
        return False

    if merkle_tree is None:
        prev_map: dict[str, tuple[str, int, int]] = {}
        for rel, sha in gcache._run_sha256.items():
            st_info = gcache._run_stat.get(rel)
            if sha and st_info is not None:
                prev_map[rel] = (sha, st_info[0], st_info[1])
        merkle_tree = build_merkle_tree(abs_root, prev_files=prev_map)

    existing_snaps: dict[str, Any] = {}
    try:
        raw = _portable.read_text(snap_path)
        if raw is not None:
            loaded = json.loads(raw)
            if (
                isinstance(loaded, dict)
                and loaded.get("schema") == GATE_CACHE_VERSION
                and loaded.get("version") == tool_version_tag()
                and loaded.get("merkle_root") == merkle_tree.root_hash
                and isinstance(loaded.get("snapshots"), dict)
            ):
                existing_snaps = loaded["snapshots"]
    except (OSError, ValueError):
        pass

    # Keep at most 4 option variants for the current Merkle root
    if len(existing_snaps) >= 4 and opts_key not in existing_snaps:
        existing_snaps.clear()
    existing_snaps[opts_key] = {"result": result_payload}

    payload = {
        "schema": GATE_CACHE_VERSION,
        "version": tool_version_tag(),
        "merkle_root": merkle_tree.root_hash,
        "merkle_dirs": merkle_tree.dir_hashes,
        "merkle_files": {
            rel: [sha, size, mtime_ns]
            for rel, (sha, size, mtime_ns) in merkle_tree.files.items()
        },
        "snapshots": existing_snaps,
    }
    return _atomic_write_wingbox_json(abs_root, snap_path, "cache.gate-snap.", payload)
