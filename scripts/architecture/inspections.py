"""Static code-graph inspections (`wingbox inspect` and `wingbox affected-tests`).

Implements two high-SNR, language-agnostic static inspections built on the
Wingbox code graph:

1. Barrel / Sibling Export Inspection (`INSP001`, `barrel-export`):
   Detects source files in a directory where sibling files are re-exported by
   a barrel/facade file (`index.ts`/`index.tsx`/`index.js`/..., `__init__.py`,
   `mod.rs`) that are not themselves re-exported from that barrel.
   Applies strict signal-to-noise guards:
   - Ignores test/spec/mock/fixture/story/declaration/config files and test folders.
   - Ignores Python private modules (`_*.py`, `__main__.py`, `conftest.py`).
   - Ignores non-barrel entrypoints (e.g. `index.ts` with no exports, empty `__init__.py`).
   - Ignores selective facades below `min_coverage` (default 0.5).

2. Affected-Test Inspection (`wingbox affected-tests`):
   Given one or more edited source files (or `--diff [REF]`), traverses reverse
   dependencies in the code graph (with C/C++ paired-header expansion) and
   returns all affected test files sorted deterministically into `direct`
   (distance 1) and `transitive` (distance >= 2).
"""
from __future__ import annotations

import json
import os
import re
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

from .arch_engine import (
    GraphEdge,
    _edges_from_graph,
    _git_diff_files,
    _load_code_graph,
    _strip_c_comments_preserve_lines,
)
from .sexp import q
from .surfaces import SurfaceFinding, format_surface_finding_sexp, run_surfaces

# ---------------------------------------------------------------------------
# Constants and language barrel definitions
# ---------------------------------------------------------------------------

INSPECTION_BARREL_EXPORT = "barrel-export"
INSPECTION_SURFACES = "surfaces"
KNOWN_INSPECTIONS: frozenset[str] = frozenset({INSPECTION_BARREL_EXPORT, INSPECTION_SURFACES})

_TS_EXTENSIONS: tuple[str, ...] = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs", ".vue")
_TS_BARREL_PRIORITY: tuple[str, ...] = (
    "index.ts",
    "index.tsx",
    "index.mts",
    "index.cts",
    "index.js",
    "index.jsx",
    "index.mjs",
    "index.cjs",
)
_TS_BARREL_SET: frozenset[str] = frozenset(_TS_BARREL_PRIORITY)
_TS_DECLARATION_SUFFIXES: tuple[str, ...] = (".d.ts", ".d.mts", ".d.cts")
_TS_IGNORED_MARKERS: tuple[str, ...] = (
    ".stories.",
    ".story.",
    ".bench.",
    ".benchmark.",
    ".mock.",
    ".mocks.",
    ".fixture.",
    ".fixtures.",
    ".config.",
    ".test-helpers.",
    ".test-helper.",
    ".test-data.",
    ".test-utils.",
    ".spec-helpers.",
    ".spec-utils.",
)

_PY_EXCLUDED_NAMES: frozenset[str] = frozenset({"__init__.py", "__main__.py", "conftest.py", "setup.py"})
_RS_EXCLUDED_NAMES: frozenset[str] = frozenset({"mod.rs", "main.rs", "lib.rs", "build.rs", "tests.rs"})

_TEST_DIR_EXACT: frozenset[str] = frozenset({
    "test",
    "tests",
    "__tests__",
    "spec",
    "specs",
    "e2e",
    "integration_test",
    "integration_tests",
})
_TEST_DIR_PREFIXES: frozenset[str] = frozenset({"test", "tests", "spec", "specs", "e2e"})
_NON_TEST_SUPPORT_DIRS: frozenset[str] = frozenset({
    "__mocks__",
    "mocks",
    "fixtures",
    "testdata",
    "__snapshots__",
    "snapshots",
    "benchmarks",
})
_NON_TEST_SUPPORT_BASENAMES: frozenset[str] = frozenset({
    "__init__.py",
    "conftest.py",
    "mod.rs",
    "index.ts",
    "index.tsx",
    "index.mts",
    "index.cts",
    "index.js",
    "index.jsx",
    "index.mjs",
    "index.cjs",
    "setuptests.ts",
    "setuptests.tsx",
    "setuptests.js",
    "setuptests.jsx",
    "setup.ts",
    "setup.js",
})
_TEST_EXACT_FILENAMES: frozenset[str] = frozenset({
    "tests.py",
    "test.py",
    "tests.rs",
    "test.ts",
    "test.tsx",
    "test.js",
    "test.jsx",
    "spec.ts",
    "spec.tsx",
    "spec.js",
    "spec.jsx",
})
_TEST_STEM_SUFFIXES: tuple[str, ...] = (
    ".test",
    ".tests",
    ".spec",
    ".specs",
    "_test",
    "_tests",
    "_spec",
    "_specs",
    "-test",
    "-tests",
    "-spec",
    "-specs",
    ".e2e-spec",
    ".e2e-test",
)
_TEST_STEM_PREFIXES: tuple[str, ...] = ("test_", "tests_", "spec_", "test-", "spec-")
_CAMEL_TEST_SUFFIX_RE = re.compile(r"[a-z0-9](?:Test|Tests|Spec|Specs)$")

# Regexes for fast on-disk barrel analysis (comments already stripped for TS/Rust)
_TS_HAS_EXPORT_RE = re.compile(
    r"(?:^|[;\n])\s*(?:export(?:\s+(?:default\b|type\b|\w+)|\s*[\*{])|module\.exports\b|exports\.[A-Za-z_$])",
    re.MULTILINE,
)
_TS_REEXPORT_FROM_RE = re.compile(
    r"""(?:^|[;\n])\s*export(?:\s+|\s*(?=[*{]))(?:type\s+)?[^;'"]*?\s+from\s+['"](?P<spec>\.[^'"]+)['"]""",
    re.MULTILINE | re.DOTALL,
)
_TS_IMPORT_FROM_RE = re.compile(
    r"""(?:^|[;\n])\s*import\s+(?:type\s+)?(?P<clause>[^;'"]*?)\s+from\s+['"](?P<spec>\.[^'"]+)['"]""",
    re.MULTILINE | re.DOTALL,
)
_TS_EXPORT_BRACE_RE = re.compile(
    r"(?:^|[;\n])\s*export\s*(?:type\s+)?\{(?P<body>[^}]*)\}(?!\s*from\b)",
    re.MULTILINE | re.DOTALL,
)
_TS_EXPORT_DEFAULT_ID_RE = re.compile(
    r"(?:^|[;\n])\s*export\s+default\s+(?P<ident>[A-Za-z_$][A-Za-z0-9_$]*)\s*(?:;|$|\n)",
    re.MULTILINE,
)
_TS_REQUIRE_SPEC_RE = re.compile(r"""\brequire\s*\(\s*['"](?P<spec>\.[^'"]+)['"]\s*\)""")
_TS_CJS_EXPORT_RE = re.compile(r"(?:^|[;\n])\s*(?:module\.exports\b|exports\.[A-Za-z_$]|Object\.assign\s*\(\s*exports\b)", re.MULTILINE)

_PY_TOP_FROM_REL_MODULE_RE = re.compile(r"^from\s+\.(?P<mod>[A-Za-z_][A-Za-z0-9_]*)\b", re.MULTILINE)
_PY_TOP_FROM_DOT_IMPORT_RE = re.compile(
    r"^from\s+\.\s+import\s+(?:\((?P<paren>[^)]*)\)|(?P<inline>[^\n#]+))",
    re.MULTILINE | re.DOTALL,
)
_PY_TOP_ABS_FROM_RE = re.compile(
    r"^from\s+(?P<pkg>[A-Za-z_][A-Za-z0-9_.]*)\s+import\s+(?:\((?P<paren>[^)]*)\)|(?P<inline>[^\n#]+))",
    re.MULTILINE | re.DOTALL,
)
_PY_TOP_ABS_IMPORT_RE = re.compile(r"^import\s+(?P<mods>[^\n#]+)", re.MULTILINE)
_PY_TOP_DEF_OR_CLASS_RE = re.compile(r"^(?:async\s+def|def|class)\s+[A-Za-z_]", re.MULTILINE)
_PY_TOP_ALL_RE = re.compile(r"^__all__\s*(?::[^=]+)?=", re.MULTILINE)

_RS_MOD_RE = re.compile(
    r"(?:^|[;\n])\s*(?P<vis>pub(?:\s*\([^)]*\))?\s+)?mod\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*;",
    re.MULTILINE,
)
_RS_PUB_USE_RE = re.compile(
    r"(?:^|[;\n])\s*pub(?:\s*\([^)]*\))?\s+use\s+(?:self::)?(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?:::|;|\s+as\b)",
    re.MULTILINE,
)

ReadText = Callable[[str], Optional[str]]


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class BarrelExportFinding:
    code: str
    inspection: str
    severity: str
    file: str
    directory: str
    barrel: str
    language: str
    reexported_siblings: tuple[str, ...]
    total_siblings: int
    coverage: float
    message: str
    hint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "inspection": self.inspection,
            "severity": self.severity,
            "file": self.file,
            "directory": self.directory,
            "barrel": self.barrel,
            "language": self.language,
            "reexportedSiblings": list(self.reexported_siblings),
            "reexportedCount": len(self.reexported_siblings),
            "totalSiblings": self.total_siblings,
            "coverage": self.coverage,
            "message": self.message,
            "hint": self.hint,
        }


@dataclass(frozen=True)
class InspectResult:
    status: str  # clean | findings | error
    workspace_root: str
    checked_files: tuple[str, ...]
    checks: tuple[str, ...]
    findings: tuple[BarrelExportFinding | SurfaceFinding, ...]
    elapsed_ms: float
    exit_code: int
    error: str = ""


@dataclass(frozen=True)
class AffectedTestEntry:
    file: str
    kind: str  # direct | transitive
    distance: int
    via: str
    sources: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "file": self.file,
            "kind": self.kind,
            "distance": self.distance,
            "via": self.via,
            "sources": list(self.sources),
        }


@dataclass(frozen=True)
class AffectedTestsResult:
    status: str  # ok | error
    workspace_root: str
    input_files: tuple[str, ...]
    missing_files: tuple[str, ...]
    max_depth: int
    entries: tuple[AffectedTestEntry, ...]
    elapsed_ms: float
    exit_code: int
    error: str = ""

    @property
    def direct(self) -> tuple[str, ...]:
        return tuple(e.file for e in self.entries if e.kind == "direct")

    @property
    def transitive(self) -> tuple[str, ...]:
        return tuple(e.file for e in self.entries if e.kind == "transitive")

    @property
    def tests(self) -> tuple[str, ...]:
        return tuple(e.file for e in self.entries)


# ---------------------------------------------------------------------------
# Pure path & test-file classification helpers
# ---------------------------------------------------------------------------

def _norm_rel(path: str) -> str:
    cleaned = path.replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def _split_dir_base(rel_path: str) -> tuple[str, str]:
    folder, sep, base = rel_path.rpartition("/")
    return (folder if sep else "", base)


def _dir_segments(rel_path: str) -> tuple[str, ...]:
    folder, _ = _split_dir_base(rel_path)
    if not folder:
        return ()
    return tuple(seg for seg in folder.split("/") if seg)


def _is_test_or_support_directory(rel_path: str) -> bool:
    """True when `rel_path` sits inside a test, mock, fixture, or benchmark folder."""
    for seg in _dir_segments(rel_path):
        low = seg.lower()
        if low in _TEST_DIR_EXACT or low in _NON_TEST_SUPPORT_DIRS:
            return True
        head = re.split(r"[-_.]", low, maxsplit=1)[0]
        if head in _TEST_DIR_PREFIXES:
            return True
    return False


def is_affected_test_file(rel_path: str) -> bool:
    """Return True when `rel_path` is a runnable test/spec file (high SNR).

    Matches standard test conventions across TS/JS, Python, Rust, Go, Java,
    C#, Ruby, PHP, Dart, and C/C++ (`*test*`, `*spec*`, `__tests__/*`, `tests/*`),
    while excluding non-test support files (`__init__.py`, `conftest.py`,
    `index.ts`, `*.d.ts`, mocks/fixtures) and avoiding false substring matches
    like `latest.ts`, `inspector.ts`, or `contest.py`.
    """
    norm = _norm_rel(rel_path)
    if not norm:
        return False
    segs = _dir_segments(norm)
    base = norm.rpartition("/")[2]
    low_base = base.lower()

    # Never classify declarations, mocks, fixtures, snapshots, or barrel/conftest support files as tests.
    if low_base.endswith(_TS_DECLARATION_SUFFIXES):
        return False
    if low_base in _NON_TEST_SUPPORT_BASENAMES:
        return False
    if any(marker in low_base for marker in _TS_IGNORED_MARKERS):
        return False
    if any(seg.lower() in _NON_TEST_SUPPORT_DIRS for seg in segs):
        return False

    # Explicit filename match
    if low_base in _TEST_EXACT_FILENAMES:
        return True
    stem = base.rsplit(".", 1)[0] if "." in base else base
    low_stem = stem.lower()
    if low_stem.endswith(_TEST_STEM_SUFFIXES) or low_stem.startswith(_TEST_STEM_PREFIXES):
        return True
    if _CAMEL_TEST_SUFFIX_RE.search(stem):
        return True

    # Directory match (`tests/*`, `__tests__/*`, `spec/*`, `test-*/*`, `e2e/*`, etc.)
    for seg in segs:
        low_seg = seg.lower()
        if low_seg in _TEST_DIR_EXACT:
            return True
        head = re.split(r"[-_.]", low_seg, maxsplit=1)[0]
        if head in _TEST_DIR_PREFIXES:
            return True

    return False


def _is_candidate_sibling(rel_path: str, family: str) -> bool:
    """True if `rel_path` is a non-test, non-barrel sibling source file for `family`."""
    base = rel_path.rpartition("/")[2]
    low = base.lower()
    if is_affected_test_file(rel_path):
        return False

    if family == "ts":
        if low in _TS_BARREL_SET:
            return False
        if low.endswith(_TS_DECLARATION_SUFFIXES):
            return False
        if not any(low.endswith(ext) for ext in _TS_EXTENSIONS):
            return False
        if any(marker in low for marker in _TS_IGNORED_MARKERS):
            return False
        return True

    if family == "py":
        if not low.endswith(".py"):
            return False
        if low in _PY_EXCLUDED_NAMES:
            return False
        if base.startswith("_"):
            return False
        return True

    if family == "rs":
        if not low.endswith(".rs"):
            return False
        if low in _RS_EXCLUDED_NAMES:
            return False
        return True

    return False


def _ts_file_has_exports(text: str) -> bool:
    cleaned = _strip_c_comments_preserve_lines(text)
    return _TS_HAS_EXPORT_RE.search(cleaned) is not None


def _resolve_ts_sibling_spec(spec: str, sibling_by_stem: Mapping[str, str]) -> Optional[str]:
    """Resolve a relative `./foo` or `./foo.js` specifier to a direct sibling path."""
    if not spec.startswith("./"):
        return None
    tail = spec[2:]
    if not tail or "/" in tail:
        return None
    stem = tail
    low = tail.lower()
    for ext in _TS_EXTENSIONS:
        if low.endswith(ext):
            stem = tail[: -len(ext)]
            break
    return sibling_by_stem.get(stem)


def _ts_imported_identifiers(clause: str) -> set[str]:
    """Extract locally bound identifier names from an ES `import <clause> from ...` clause."""
    bound: set[str] = set()
    # Namespace import: `* as foo`
    for m in re.finditer(r"\*\s+as\s+([A-Za-z_$][A-Za-z0-9_$]*)", clause):
        bound.add(m.group(1))
    # Named imports: `{ a, b as c, type d }`
    for m in re.finditer(r"\{([^}]*)\}", clause, re.DOTALL):
        for part in m.group(1).split(","):
            tok = part.strip()
            if not tok:
                continue
            if tok.startswith("type "):
                tok = tok[5:].strip()
            if " as " in tok:
                bound.add(tok.split(" as ", 1)[1].strip())
            else:
                ident = tok.split()[0].strip()
                if ident:
                    bound.add(ident)
    # Default import before `{` or `,` or end: `import Foo from ...` / `import Foo, { Bar } from ...`
    without_braces = re.sub(r"\{[^}]*\}", "", clause, flags=re.DOTALL)
    without_ns = re.sub(r"\*\s+as\s+[A-Za-z_$][A-Za-z0-9_$]*", "", without_braces)
    for tok in without_ns.split(","):
        ident = tok.strip()
        if re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", ident):
            bound.add(ident)
    return bound


def _ts_exported_local_identifiers(cleaned: str) -> set[str]:
    """Identifiers exported via `export { A, B as C }` or `export default A`."""
    exported: set[str] = set()
    for m in _TS_EXPORT_BRACE_RE.finditer(cleaned):
        for part in m.group("body").split(","):
            tok = part.strip()
            if not tok:
                continue
            if tok.startswith("type "):
                tok = tok[5:].strip()
            local = tok.split(" as ", 1)[0].strip()
            if local:
                exported.add(local)
    for m in _TS_EXPORT_DEFAULT_ID_RE.finditer(cleaned):
        exported.add(m.group("ident"))
    return exported


def _ts_barrel_reexported_siblings(
    barrel_text: str,
    sibling_by_stem: Mapping[str, str],
) -> tuple[bool, set[str]]:
    """Return `(is_barrel, reexported_sibling_paths)` from a TS/JS barrel's source text.

    A sibling counts as re-exported when:
    - Directly re-exported via `export ... from './<sibling>'`, OR
    - Imported via `import ... from './<sibling>'` and one of its bound names is
      re-exported via `export { ... }` / `export default <name>`, OR
    - Required via CommonJS `require('./<sibling>')` in a file using `module.exports`/`exports.`.
    """
    cleaned = _strip_c_comments_preserve_lines(barrel_text)
    if not _TS_HAS_EXPORT_RE.search(cleaned):
        return False, set()

    reexported: set[str] = set()
    for match in _TS_REEXPORT_FROM_RE.finditer(cleaned):
        resolved = _resolve_ts_sibling_spec(match.group("spec"), sibling_by_stem)
        if resolved is not None:
            reexported.add(resolved)

    exported_locals = _ts_exported_local_identifiers(cleaned)
    if exported_locals:
        for match in _TS_IMPORT_FROM_RE.finditer(cleaned):
            resolved = _resolve_ts_sibling_spec(match.group("spec"), sibling_by_stem)
            if resolved is not None and (_ts_imported_identifiers(match.group("clause")) & exported_locals):
                reexported.add(resolved)

    if _TS_CJS_EXPORT_RE.search(cleaned):
        for match in _TS_REQUIRE_SPEC_RE.finditer(cleaned):
            resolved = _resolve_ts_sibling_spec(match.group("spec"), sibling_by_stem)
            if resolved is not None:
                reexported.add(resolved)

    return bool(reexported), reexported


def _parse_py_import_names(chunk: str) -> list[str]:
    names: list[str] = []
    for raw in chunk.split(","):
        token = raw.strip().split("#", 1)[0].strip()
        if not token:
            continue
        name = token.split()[0].strip()
        if name and name != "*":
            names.append(name)
    return names


def _py_barrel_reexported_siblings(
    barrel_path: str,
    barrel_text: str,
    sibling_by_stem: Mapping[str, str],
) -> tuple[bool, set[str]]:
    """Return `(is_barrel, reexported_sibling_paths)` for a Python `__init__.py`.

    Counts only top-level (indent 0) sibling imports. If `__init__.py` defines
    top-level functions or classes without an explicit `__all__`, it is treated
    as an implementation module rather than a pure re-export barrel.
    """
    lines_no_comments = "\n".join(line.split("#", 1)[0] for line in barrel_text.splitlines())
    if _PY_TOP_DEF_OR_CLASS_RE.search(lines_no_comments) and not _PY_TOP_ALL_RE.search(lines_no_comments):
        return False, set()

    reexported: set[str] = set()

    for match in _PY_TOP_FROM_REL_MODULE_RE.finditer(lines_no_comments):
        mod = match.group("mod")
        if mod in sibling_by_stem:
            reexported.add(sibling_by_stem[mod])

    for match in _PY_TOP_FROM_DOT_IMPORT_RE.finditer(lines_no_comments):
        chunk = match.group("paren") if match.group("paren") is not None else (match.group("inline") or "")
        for name in _parse_py_import_names(chunk):
            if name in sibling_by_stem:
                reexported.add(sibling_by_stem[name])

    folder, _ = _split_dir_base(barrel_path)
    pkg_dotted = folder.replace("/", ".") if folder else ""
    if pkg_dotted:
        pkg_suffixes = {pkg_dotted}
        parts = pkg_dotted.split(".")
        for i in range(1, len(parts)):
            pkg_suffixes.add(".".join(parts[i:]))

        for match in _PY_TOP_ABS_FROM_RE.finditer(lines_no_comments):
            pkg = match.group("pkg")
            if pkg in pkg_suffixes:
                chunk = match.group("paren") if match.group("paren") is not None else (match.group("inline") or "")
                for name in _parse_py_import_names(chunk):
                    if name in sibling_by_stem:
                        reexported.add(sibling_by_stem[name])
            else:
                for suffix in pkg_suffixes:
                    prefix = suffix + "."
                    if pkg.startswith(prefix):
                        sub = pkg[len(prefix):].split(".", 1)[0]
                        if sub in sibling_by_stem:
                            reexported.add(sibling_by_stem[sub])

        for match in _PY_TOP_ABS_IMPORT_RE.finditer(lines_no_comments):
            for entry in _parse_py_import_names(match.group("mods")):
                for suffix in pkg_suffixes:
                    prefix = suffix + "."
                    if entry.startswith(prefix):
                        sub = entry[len(prefix):].split(".", 1)[0]
                        if sub in sibling_by_stem:
                            reexported.add(sibling_by_stem[sub])

    return bool(reexported), reexported


def _rs_barrel_reexported_siblings(
    barrel_text: str,
    sibling_by_stem: Mapping[str, str],
) -> tuple[bool, set[str]]:
    """Return `(is_public_barrel, wired_siblings)` from a Rust `mod.rs`."""
    cleaned = _strip_c_comments_preserve_lines(
        barrel_text,
        single_quote_char_literal=True,
        backtick_escapes=False,
        rust_raw_strings=True,
    )
    has_pub = False
    wired: set[str] = set()
    for match in _RS_MOD_RE.finditer(cleaned):
        name = match.group("name")
        if match.group("vis"):
            has_pub = True
        if name in sibling_by_stem:
            wired.add(sibling_by_stem[name])
    for match in _RS_PUB_USE_RE.finditer(cleaned):
        has_pub = True
        name = match.group("name")
        if name in sibling_by_stem:
            wired.add(sibling_by_stem[name])
    return has_pub, wired


# ---------------------------------------------------------------------------
# Pure Inspection 1: Barrel / Sibling Export Inspection
# ---------------------------------------------------------------------------

def inspect_barrel_exports(
    files: Sequence[str],
    edges: Sequence[GraphEdge],
    *,
    target_files: Optional[Sequence[str]] = None,
    min_coverage: float = 0.5,
    read_text: Optional[ReadText] = None,
) -> tuple[BarrelExportFinding, ...]:
    """Pure Barrel / Sibling Export Inspection over file paths and graph edges.

    Parameters
    ----------
    files:
        All known repo-relative POSIX file paths.
    edges:
        Directed file-level dependency edges from the code graph.
    target_files:
        Optional subset of files to filter findings for (matches when either
        the missing sibling `file` or its `barrel` is in `target_files`).
    min_coverage:
        Minimum ratio `reexported / total_siblings` in `(0.0, 1.0]` required
        for a directory's barrel to be considered an exhaustive sibling barrel.
        Defaults to `0.5` for high SNR.
    read_text:
        Optional callback `rel_path -> text | None` for refining barrel exports
        and checking whether TS/JS siblings actually export symbols.
    """
    norm_files = sorted({_norm_rel(f) for f in files if f})
    target_set = {_norm_rel(f) for f in target_files if f} if target_files is not None else None

    by_dir: dict[str, list[str]] = defaultdict(list)
    for f in norm_files:
        folder, _ = _split_dir_base(f)
        by_dir[folder].append(f)

    # Index outgoing import/re-export edges by source file
    outgoing: dict[str, set[str]] = defaultdict(set)
    for e in edges:
        if e.kind in ("import", "re-export", "type"):
            outgoing[_norm_rel(e.source)].add(_norm_rel(e.target))

    findings: list[BarrelExportFinding] = []

    for folder in sorted(by_dir):
        dir_files = by_dir[folder]
        # Skip test, mock, fixture, or benchmark directories altogether
        sample_path = f"{folder}/_probe" if folder else "_probe"
        if _is_test_or_support_directory(sample_path):
            continue

        by_base_lower: dict[str, str] = {f.rpartition("/")[2].lower(): f for f in dir_files}
        barrels_for_dir: list[tuple[str, str]] = []  # (family, barrel_path)

        # TS/JS barrel (highest priority match if multiple index.* exist)
        for candidate in _TS_BARREL_PRIORITY:
            if candidate in by_base_lower:
                barrels_for_dir.append(("ts", by_base_lower[candidate]))
                break
        if "__init__.py" in by_base_lower:
            barrels_for_dir.append(("py", by_base_lower["__init__.py"]))
        if "mod.rs" in by_base_lower:
            barrels_for_dir.append(("rs", by_base_lower["mod.rs"]))

        if not barrels_for_dir:
            continue

        for family, barrel_path in barrels_for_dir:
            siblings = sorted(f for f in dir_files if f != barrel_path and _is_candidate_sibling(f, family))
            if len(siblings) < 2:
                # Need at least 1 re-exported sibling and 1 potentially missing sibling
                continue

            # For TS/JS, skip siblings on disk that export nothing at all (side-effect scripts).
            if family == "ts" and read_text is not None:
                filtered_siblings: list[str] = []
                for sib in siblings:
                    sib_text = read_text(sib)
                    if sib_text is None or _ts_file_has_exports(sib_text):
                        filtered_siblings.append(sib)
                siblings = filtered_siblings
                if len(siblings) < 2:
                    continue

            sibling_set = set(siblings)
            sibling_by_stem: dict[str, str] = {}
            for sib in siblings:
                base = sib.rpartition("/")[2]
                stem = base.rsplit(".", 1)[0] if "." in base else base
                sibling_by_stem[stem] = sib

            graph_reexported = outgoing.get(barrel_path, set()) & sibling_set
            barrel_text = read_text(barrel_path) if read_text is not None else None

            if barrel_text is not None:
                if family == "ts":
                    is_barrel, disk_reexported = _ts_barrel_reexported_siblings(barrel_text, sibling_by_stem)
                    if not is_barrel:
                        continue
                    reexported = disk_reexported
                elif family == "py":
                    is_py_barrel, reexported = _py_barrel_reexported_siblings(
                        barrel_path, barrel_text, sibling_by_stem
                    )
                    if not is_py_barrel:
                        continue
                else:  # family == "rs"
                    is_pub_barrel, disk_wired = _rs_barrel_reexported_siblings(barrel_text, sibling_by_stem)
                    if not is_pub_barrel:
                        continue
                    reexported = disk_wired
            else:
                reexported = graph_reexported

            if not reexported:
                continue

            missing = sorted(sibling_set - reexported)
            if not missing:
                continue

            total = len(siblings)
            coverage = len(reexported) / total
            if coverage + 1e-9 < min_coverage:
                continue

            reexported_sorted = tuple(sorted(reexported))
            sibling_preview = ", ".join(p.rpartition("/")[2] for p in reexported_sorted[:3])
            if len(reexported_sorted) > 3:
                sibling_preview += f", +{len(reexported_sorted) - 3} more"

            display_dir = folder or "."
            for missing_file in missing:
                if target_set is not None and missing_file not in target_set and barrel_path not in target_set:
                    continue
                stem = missing_file.rpartition("/")[2].rsplit(".", 1)[0]
                message = (
                    f"File '{missing_file}' is not re-exported from barrel '{barrel_path}' "
                    f"({len(reexported_sorted)}/{total} siblings are re-exported)"
                )
                hint = (
                    f"Re-export '{stem}' from '{barrel_path}' "
                    f"(siblings {sibling_preview} are re-exported)"
                )
                findings.append(BarrelExportFinding(
                    code="INSP001",
                    inspection=INSPECTION_BARREL_EXPORT,
                    severity="warning",
                    file=missing_file,
                    directory=display_dir,
                    barrel=barrel_path,
                    language=family,
                    reexported_siblings=reexported_sorted,
                    total_siblings=total,
                    coverage=round(coverage, 4),
                    message=message,
                    hint=hint,
                ))

    findings.sort(key=lambda item: (item.file, item.barrel, item.code))
    return tuple(findings)


# ---------------------------------------------------------------------------
# Pure Inspection 2: Affected-Test Reverse-Dependency Query
# ---------------------------------------------------------------------------

def compute_affected_tests(
    input_files: Sequence[str],
    reverse_adj: Mapping[str, Sequence[str] | set[str]],
    *,
    max_depth: int = 0,
    paired_starts: Optional[Mapping[str, Sequence[str]]] = None,
    test_predicate: Callable[[str], bool] = is_affected_test_file,
) -> tuple[AffectedTestEntry, ...]:
    """Compute affected test files via deterministic BFS over reverse dependencies.

    Parameters
    ----------
    input_files:
        Repo-relative POSIX paths of edited source files.
    reverse_adj:
        Mapping `target_file -> iterable of dependent_files` (files that depend on `target_file`).
    max_depth:
        Maximum reverse hop distance (`0` means unlimited transitive closure;
        `1` returns direct tests only).
    paired_starts:
        Optional mapping `source_file -> extra starting files` at distance 0
        (e.g. C/C++ paired header files whose includers count as distance 1).
    test_predicate:
        Function deciding whether a file path is a runnable test file.
    """
    norm_inputs = sorted({_norm_rel(f) for f in input_files if f})
    if not norm_inputs:
        return ()

    # Normalize adjacency once with sorted neighbor lists for strict determinism.
    sorted_rev: dict[str, tuple[str, ...]] = {}
    for target, dependents in reverse_adj.items():
        nt = _norm_rel(target)
        sorted_rev[nt] = tuple(sorted({_norm_rel(d) for d in dependents if d}))

    # Per-test aggregate: best_distance, best_via, all reaching input sources.
    best_dist: dict[str, int] = {}
    best_via: dict[str, str] = {}
    reaching_sources: dict[str, set[str]] = defaultdict(set)

    for src in norm_inputs:
        starts = [src]
        if paired_starts and src in paired_starts:
            for extra in sorted({_norm_rel(p) for p in paired_starts[src] if p}):
                if extra not in starts:
                    starts.append(extra)

        visited: dict[str, int] = {node: 0 for node in starts}
        parent_via: dict[str, str] = {node: "" for node in starts}
        queue: deque[str] = deque(starts)

        while queue:
            current = queue.popleft()
            dist = visited[current]
            if max_depth > 0 and dist >= max_depth:
                continue
            next_dist = dist + 1
            for dep in sorted_rev.get(current, ()):
                if dep in visited:
                    continue
                visited[dep] = next_dist
                # Distance 1 has no intermediate hop; distance >= 2 records immediate predecessor.
                via_node = "" if next_dist == 1 else current
                parent_via[dep] = via_node
                queue.append(dep)

        for node, dist in visited.items():
            if dist == 0:
                continue
            if not test_predicate(node):
                continue
            reaching_sources[node].add(src)
            prev = best_dist.get(node)
            via_node = parent_via[node]
            if prev is None or dist < prev or (dist == prev and via_node < best_via[node]):
                best_dist[node] = dist
                best_via[node] = via_node

    entries = [
        AffectedTestEntry(
            file=test_file,
            kind="direct" if dist == 1 else "transitive",
            distance=dist,
            via=best_via[test_file],
            sources=tuple(sorted(reaching_sources[test_file])),
        )
        for test_file, dist in best_dist.items()
    ]
    # Direct tests first (distance 1, lexicographical), then transitive by (distance, file).
    entries.sort(key=lambda item: (0 if item.kind == "direct" else 1, item.distance, item.file))
    return tuple(entries)


# ---------------------------------------------------------------------------
# Graph-backed entry points
# ---------------------------------------------------------------------------

def _to_repo_relative(abs_root: str, path_arg: str, cwd: Optional[str] = None) -> str:
    """Resolve `path_arg` (repo-relative, cwd-relative, or absolute) to repo-relative POSIX path."""
    if os.path.isabs(path_arg):
        return _norm_rel(os.path.relpath(os.path.realpath(path_arg), os.path.realpath(abs_root)))
    # Try relative to root first; fall back to cwd if it exists there.
    root_candidate = os.path.normpath(os.path.join(abs_root, path_arg))
    if os.path.exists(root_candidate) or cwd is None:
        return _norm_rel(os.path.relpath(root_candidate, abs_root))
    cwd_candidate = os.path.normpath(os.path.join(cwd, path_arg))
    if os.path.exists(cwd_candidate):
        return _norm_rel(os.path.relpath(os.path.realpath(cwd_candidate), os.path.realpath(abs_root)))
    return _norm_rel(path_arg)


def _disk_text_reader(abs_root: str) -> ReadText:
    def _read(rel_path: str) -> Optional[str]:
        full = os.path.join(abs_root, rel_path)
        if not os.path.isfile(full):
            return None
        try:
            return Path(full).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None

    return _read


def run_inspect(
    root: str,
    *,
    files: Optional[Sequence[str]] = None,
    diff_ref: Optional[str] = None,
    checks: Optional[Sequence[str]] = None,
    min_coverage: float = 0.5,
    strict: bool = False,
    cwd: Optional[str] = None,
) -> InspectResult:
    """Run static inspections against the Wingbox code graph of `root`."""
    t0 = time.perf_counter()
    abs_root = os.path.abspath(root)

    selected_checks = tuple(dict.fromkeys(checks)) if checks else (INSPECTION_BARREL_EXPORT,)
    unknown = [c for c in selected_checks if c not in KNOWN_INSPECTIONS]
    if unknown:
        return InspectResult(
            status="error",
            workspace_root=abs_root,
            checked_files=(),
            checks=selected_checks,
            findings=(),
            elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            exit_code=2,
            error=f"unknown inspection(s): {', '.join(unknown)} (available: {', '.join(sorted(KNOWN_INSPECTIONS))})",
        )

    if not (0.0 < min_coverage <= 1.0):
        return InspectResult(
            status="error",
            workspace_root=abs_root,
            checked_files=(),
            checks=selected_checks,
            findings=(),
            elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            exit_code=2,
            error=f"--min-coverage must be in (0.0, 1.0], got {min_coverage}",
        )

    needs_graph = INSPECTION_BARREL_EXPORT in selected_checks
    graph: Any = None
    graph_err = ""
    if needs_graph:
        graph, graph_err = _load_code_graph(abs_root)
        if graph is None:
            return InspectResult(
                status="error",
                workspace_root=abs_root,
                checked_files=(),
                checks=selected_checks,
                findings=(),
                elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                exit_code=3,
                error=graph_err,
            )
    elif os.path.isfile(os.path.join(abs_root, ".wingbox", "index.sexp")):
        graph, _ = _load_code_graph(abs_root)

    file_list: list[str] = []
    edges: list[GraphEdge] = []
    if graph is not None:
        file_list, edges, _caps = _edges_from_graph(graph)
    known_files: set[str] = set(file_list)

    target_files: Optional[list[str]] = None
    if files is not None or diff_ref is not None:
        resolved_targets: set[str] = set()
        if files:
            for raw in files:
                resolved_targets.add(_to_repo_relative(abs_root, raw, cwd=cwd))
        if diff_ref is not None:
            for diff_file in _git_diff_files(abs_root, diff_ref):
                resolved_targets.add(_norm_rel(diff_file))
        target_files = sorted(resolved_targets)
        # Include newly created on-disk files even before a full graph rebuild.
        for tf in target_files:
            full = os.path.join(abs_root, tf)
            if os.path.isfile(full):
                known_files.add(tf)
                # Also make sure the sibling barrel (if newly created on disk) is known.
                folder, _ = _split_dir_base(tf)
                dir_abs = os.path.join(abs_root, folder) if folder else abs_root
                for barrel_name in (*_TS_BARREL_PRIORITY, "__init__.py", "mod.rs"):
                    barrel_abs = os.path.join(dir_abs, barrel_name)
                    if os.path.isfile(barrel_abs):
                        barrel_rel = f"{folder}/{barrel_name}" if folder else barrel_name
                        known_files.add(barrel_rel)

    findings: list[BarrelExportFinding | SurfaceFinding] = []
    if INSPECTION_BARREL_EXPORT in selected_checks:
        findings.extend(
            inspect_barrel_exports(
                sorted(known_files),
                edges,
                target_files=target_files,
                min_coverage=min_coverage,
                read_text=_disk_text_reader(abs_root),
            )
        )
    if INSPECTION_SURFACES in selected_checks:
        surf_result = run_surfaces(
            abs_root,
            files=files,
            diff_ref=diff_ref,
            strict=strict,
            cwd=cwd,
            graph=graph,
        )
        if surf_result.error:
            return InspectResult(
                status="error",
                workspace_root=abs_root,
                checked_files=tuple(target_files) if target_files is not None else (),
                checks=selected_checks,
                findings=(),
                elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                exit_code=surf_result.exit_code,
                error=surf_result.error,
            )
        findings.extend(surf_result.findings)

    status = "findings" if findings else "clean"
    exit_code = 1 if (strict and findings) else 0
    return InspectResult(
        status=status,
        workspace_root=abs_root,
        checked_files=tuple(target_files) if target_files is not None else (),
        checks=selected_checks,
        findings=tuple(findings),
        elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        exit_code=exit_code,
    )


def _reverse_adjacency_from_graph(graph: Any) -> tuple[dict[str, str], dict[str, set[str]], dict[str, list[str]]]:
    """Build `(nid_to_file, file_reverse_adj, file_paired_headers)` from a loaded `CodeGraph`."""
    import code_graph_search as _cgs  # type: ignore

    nid_to_file: dict[str, str] = {}
    for nid in graph.nodes:
        nid_to_file[nid] = _norm_rel(_cgs.module_file(graph, nid))

    rev_adj: dict[str, set[str]] = defaultdict(set)
    for nid in graph.nodes:
        target_file = nid_to_file[nid]
        for dep_nid in _cgs._collect_rdep_mods(graph, nid):
            dep_file = nid_to_file.get(dep_nid)
            if dep_file and dep_file != target_file:
                rev_adj[target_file].add(dep_file)

    paired: dict[str, list[str]] = {}
    for nid in graph.nodes:
        headers = _cgs.paired_headers(graph, nid)
        interfaces = _cgs.implemented_interfaces(graph, nid)
        extra = [*headers, *interfaces]
        if extra:
            src_file = nid_to_file[nid]
            paired[src_file] = [nid_to_file[h] for h in extra if h in nid_to_file]

    return nid_to_file, rev_adj, paired


def run_affected_tests(
    root: str,
    *,
    files: Optional[Sequence[str]] = None,
    diff_ref: Optional[str] = None,
    max_depth: int = 0,
    cwd: Optional[str] = None,
) -> AffectedTestsResult:
    """Query reverse dependencies in the Wingbox code graph to find all affected test files."""
    t0 = time.perf_counter()
    abs_root = os.path.abspath(root)

    if max_depth < 0:
        return AffectedTestsResult(
            status="error",
            workspace_root=abs_root,
            input_files=(),
            missing_files=(),
            max_depth=max_depth,
            entries=(),
            elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            exit_code=2,
            error=f"--depth must be >= 0 (0 = unlimited), got {max_depth}",
        )

    raw_inputs: list[str] = []
    if files:
        raw_inputs.extend(files)
    if diff_ref is not None:
        raw_inputs.extend(_git_diff_files(abs_root, diff_ref))

    if not raw_inputs and diff_ref is None:
        return AffectedTestsResult(
            status="error",
            workspace_root=abs_root,
            input_files=(),
            missing_files=(),
            max_depth=max_depth,
            entries=(),
            elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            exit_code=2,
            error="provide one or more file paths or --diff [REF]",
        )

    graph, graph_err = _load_code_graph(abs_root)
    if graph is None:
        return AffectedTestsResult(
            status="error",
            workspace_root=abs_root,
            input_files=(),
            missing_files=(),
            max_depth=max_depth,
            entries=(),
            elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            exit_code=3,
            error=graph_err,
        )

    import code_graph_search as _cgs  # type: ignore

    nid_to_file, rev_adj, paired = _reverse_adjacency_from_graph(graph)
    file_to_nid: dict[str, str] = {fpath: nid for nid, fpath in nid_to_file.items()}

    resolved_inputs: list[str] = []
    missing_inputs: list[str] = []
    seen_inputs: set[str] = set()

    for raw in raw_inputs:
        rel = _to_repo_relative(abs_root, raw, cwd=cwd)
        matched_file: Optional[str] = None
        if rel in file_to_nid:
            matched_file = rel
        else:
            exact_nid = _cgs._exact_module(graph, raw) or _cgs._exact_module(graph, rel)
            if exact_nid is not None and exact_nid in nid_to_file:
                matched_file = nid_to_file[exact_nid]

        if matched_file is not None:
            if matched_file not in seen_inputs:
                seen_inputs.add(matched_file)
                resolved_inputs.append(matched_file)
        else:
            if rel not in missing_inputs:
                missing_inputs.append(rel)

    resolved_inputs.sort()
    missing_inputs.sort()

    entries = compute_affected_tests(
        resolved_inputs,
        rev_adj,
        max_depth=max_depth,
        paired_starts=paired,
        test_predicate=is_affected_test_file,
    )

    return AffectedTestsResult(
        status="ok",
        workspace_root=abs_root,
        input_files=tuple(resolved_inputs),
        missing_files=tuple(missing_inputs),
        max_depth=max_depth,
        entries=entries,
        elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        exit_code=0,
    )


# ---------------------------------------------------------------------------
# Output formatters (json, sexp, human)
# ---------------------------------------------------------------------------

def format_inspect_json(result: InspectResult) -> str:
    barrel_count = sum(1 for f in result.findings if isinstance(f, BarrelExportFinding))
    surface_count = sum(1 for f in result.findings if isinstance(f, SurfaceFinding))
    counts: dict[str, int] = {
        "total": len(result.findings),
        "barrelExport": barrel_count,
    }
    if surface_count or INSPECTION_SURFACES in result.checks:
        counts["surfaces"] = surface_count
    payload: dict[str, Any] = {
        "status": result.status,
        "workspaceRoot": result.workspace_root,
        "checkedFiles": list(result.checked_files),
        "checks": list(result.checks),
        "counts": counts,
        "elapsedMs": result.elapsed_ms,
        "findings": [f.to_dict() for f in result.findings],
    }
    if result.error:
        payload["error"] = result.error
    return json.dumps(payload, indent=2)


def format_inspect_sexp(result: InspectResult) -> str:
    if result.error:
        return f"(inspect :status error :error {q(result.error)})"
    checked = " ".join(q(f) for f in result.checked_files)
    barrel_count = sum(1 for f in result.findings if isinstance(f, BarrelExportFinding))
    surface_count = sum(1 for f in result.findings if isinstance(f, SurfaceFinding))
    surface_part = f" :surfaces {surface_count}" if (surface_count or INSPECTION_SURFACES in result.checks) else ""
    lines = [
        f"(inspect :status {result.status} :checked-files ({checked}) "
        f":total {len(result.findings)} :barrel-export {barrel_count}{surface_part} "
        f":elapsed-ms {result.elapsed_ms})"
    ]
    for f in result.findings:
        if isinstance(f, SurfaceFinding):
            lines.append(format_surface_finding_sexp(f, head="inspect-finding"))
        else:
            lines.append(
                f"(inspect-finding {f.code} {q(f.file)} :inspection {f.inspection} "
                f":severity {f.severity} :barrel {q(f.barrel)} :dir {q(f.directory)} "
                f":lang {f.language} :reexported {len(f.reexported_siblings)} "
                f":total-siblings {f.total_siblings} :coverage {f.coverage} "
                f":message {q(f.message)} :hint {q(f.hint)})"
            )
    return "\n".join(lines)


def format_inspect_human(result: InspectResult) -> str:
    if result.error:
        return f"[wingbox inspect] ERROR: {result.error}"
    if not result.findings:
        scope = ", ".join(result.checked_files) if result.checked_files else "workspace"
        return f"[wingbox inspect] CLEAN ({scope}): 0 findings ({result.elapsed_ms}ms)"
    barrel_count = sum(1 for f in result.findings if isinstance(f, BarrelExportFinding))
    surface_count = sum(1 for f in result.findings if isinstance(f, SurfaceFinding))
    noun = "finding" if len(result.findings) == 1 else "findings"
    breakdown = [f"{barrel_count} barrel-export"] if barrel_count or not surface_count else []
    if surface_count:
        breakdown.append(f"{surface_count} surfaces")
    lines = [
        f"[wingbox inspect] {len(result.findings)} {noun} "
        f"({', '.join(breakdown)}, {result.elapsed_ms}ms)"
    ]
    for f in result.findings:
        if isinstance(f, SurfaceFinding):
            lines.append(f"- {f.code} [{f.inspection}] {f.file}:{f.line}: {f.message}")
            if f.dependents:
                lines.append(f"  Dependents: {', '.join(f.dependents)}")
            lines.append(f"  Hint: {f.hint}")
        else:
            lines.append(
                f"- {f.code} [{f.inspection}] {f.file}: not re-exported from {f.barrel} "
                f"({len(f.reexported_siblings)}/{f.total_siblings} siblings are re-exported)"
            )
            lines.append(f"  Hint: {f.hint}")
    return "\n".join(lines)


def format_affected_tests_json(result: AffectedTestsResult) -> str:
    direct = list(result.direct)
    transitive = list(result.transitive)
    payload: dict[str, Any] = {
        "status": result.status,
        "workspaceRoot": result.workspace_root,
        "inputFiles": list(result.input_files),
        "missingFiles": list(result.missing_files),
        "maxDepth": result.max_depth,
        "counts": {
            "total": len(result.entries),
            "direct": len(direct),
            "transitive": len(transitive),
        },
        "direct": direct,
        "transitive": transitive,
        "tests": list(result.tests),
        "entries": [e.to_dict() for e in result.entries],
        "elapsedMs": result.elapsed_ms,
    }
    if result.error:
        payload["error"] = result.error
    return json.dumps(payload, indent=2)


def format_affected_tests_sexp(result: AffectedTestsResult) -> str:
    if result.error:
        return f"(affected-tests :status error :error {q(result.error)})"
    inputs = " ".join(q(f) for f in result.input_files)
    missing = " ".join(q(f) for f in result.missing_files)
    direct_count = len(result.direct)
    trans_count = len(result.transitive)
    header = (
        f"(affected-tests :status {result.status} :inputs ({inputs}) "
        f":total {len(result.entries)} :direct {direct_count} :transitive {trans_count}"
    )
    if result.missing_files:
        header += f" :missing ({missing})"
    header += f" :elapsed-ms {result.elapsed_ms})"
    lines = [header]
    for e in result.entries:
        srcs = " ".join(q(s) for s in e.sources)
        via_part = f" :via {q(e.via)}" if e.via else ""
        lines.append(
            f"(affected-test {q(e.file)} :kind {e.kind} :distance {e.distance}{via_part} :sources ({srcs}))"
        )
    return "\n".join(lines)


def format_affected_tests_human(result: AffectedTestsResult) -> str:
    if result.error:
        return f"[wingbox affected-tests] ERROR: {result.error}"
    scope = ", ".join(result.input_files) if result.input_files else "no resolved files"
    if not result.entries:
        msg = f"[wingbox affected-tests] 0 affected tests for {scope} ({result.elapsed_ms}ms)"
        if result.missing_files:
            msg += f"\n  missing from graph: {', '.join(result.missing_files)}"
        return msg
    direct_entries = [e for e in result.entries if e.kind == "direct"]
    trans_entries = [e for e in result.entries if e.kind == "transitive"]
    noun = "test" if len(result.entries) == 1 else "tests"
    lines = [
        f"[wingbox affected-tests] {len(result.entries)} affected {noun} "
        f"({len(direct_entries)} direct, {len(trans_entries)} transitive) for {scope} ({result.elapsed_ms}ms)"
    ]
    if direct_entries:
        lines.append(f"  direct ({len(direct_entries)}):")
        for e in direct_entries:
            lines.append(f"    - {e.file}")
    if trans_entries:
        lines.append(f"  transitive ({len(trans_entries)}):")
        for e in trans_entries:
            via_note = f", via {e.via}" if e.via else ""
            lines.append(f"    - {e.file} (depth {e.distance}{via_note})")
    if result.missing_files:
        lines.append(f"  missing from graph: {', '.join(result.missing_files)}")
    return "\n".join(lines)
