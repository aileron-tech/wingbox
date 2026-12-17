"""Fast pure-Python polyglot overlay import extractor (zero tree-sitter import).

Used by `wingbox arch check --files / --diff` to recompute outgoing dependency
edges for touched files directly from disk in milliseconds across all
Wingbox-supported languages:
TypeScript/JavaScript, Python, Go, Rust, C/C++/Objective-C, Java, C#, Ruby,
PHP, Dart, and Pascal.
"""
from __future__ import annotations

import json
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional

# ---------------------------------------------------------------------------
# Shared edge model & extension constants
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class GraphEdge:
    source: str
    target: str
    line: int = 1
    column: int = 1
    end_line: int = 1
    end_column: int = 1
    specifier: str = ""
    kind: str = "import"  # import | type | re-export
    type_only: bool = False
    is_mock: bool = False


_TS_EXTENSIONS: tuple[str, ...] = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
_PY_EXTENSIONS: tuple[str, ...] = (".py", ".pyi")
_CPP_EXTENSIONS: tuple[str, ...] = (
    ".c", ".h", ".cc", ".cpp", ".cxx", ".hh", ".hpp", ".hxx", ".inl", ".ipp", ".tpp", ".m", ".mm",
)
_RUBY_EXTENSIONS: tuple[str, ...] = (".rb", ".rake")
_PASCAL_EXTENSIONS: tuple[str, ...] = (".pas", ".pp", ".dpr", ".lpr", ".inc")

_BARREL_NAMES: tuple[str, ...] = (
    "src/index.ts",
    "src/index.tsx",
    "src/index.js",
    "src/public-api.ts",
    "index.ts",
    "index.tsx",
    "index.js",
    "src/lib.rs",
    "src/mod.rs",
    "mod.rs",
    "__init__.py",
)

_SKIP_WALK_DIRS: frozenset[str] = frozenset({
    ".git",
    ".hg",
    ".svn",
    ".wingbox",
    "node_modules",
    "target",
    "vendor",
    ".venv",
    "venv",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "dist",
    "build",
    "out",
    ".next",
    ".nuxt",
    ".cache",
    ".tox",
    ".gradle",
    "bin",
    "obj",
    ".dart_tool",
})

_C_STDLIB_HEADERS: frozenset[str] = frozenset(
    name + ".h" for name in (
        "assert", "complex", "ctype", "errno", "fenv", "float", "inttypes", "iso646",
        "limits", "locale", "math", "setjmp", "signal", "stdalign", "stdarg",
        "stdatomic", "stdbit", "stdbool", "stdckdint", "stddef", "stdint", "stdio",
        "stdlib", "stdnoreturn", "string", "tgmath", "threads", "time", "uchar",
        "wchar", "wctype", "dirent", "dlfcn", "fcntl", "getopt", "glob", "grp",
        "libgen", "netdb", "poll", "pthread", "pwd", "regex", "sched", "semaphore",
        "strings", "syslog", "termios", "unistd", "utime", "malloc", "memory", "io",
        "process", "direct", "conio", "windows",
    )
)

# ---------------------------------------------------------------------------
# Comment stripping & line/col helpers
# ---------------------------------------------------------------------------

_CHAR_LITERAL_RE = re.compile(
    r"'(?:[^'\\\n]|\\(?:u\{[0-9a-fA-F_]{1,6}\}|x[0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8}|[0-7]{1,3}|[^\n]))'"
)


def strip_c_comments_preserve_lines(
    text: str,
    *,
    single_quote_char_literal: bool = False,
    backtick_escapes: bool = True,
    rust_raw_strings: bool = False,
    hash_comments: bool = False,
) -> str:
    """Replace comments with spaces while keeping line/col offsets exact."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_str: Optional[str] = None
    while i < n:
        ch = text[i]
        if in_str is not None:
            out.append(ch)
            if ch == "\\" and i + 1 < n and (in_str != "`" or backtick_escapes):
                out.append(text[i + 1])
                i += 2
                continue
            if ch == in_str:
                in_str = None
            i += 1
            continue

        # Rust raw string literals: r"...", r#"..."#, br#"..."#, cr#"..."#
        if rust_raw_strings and ch in ("r", "b", "c"):
            prev_is_ident = i > 0 and (text[i - 1].isalnum() or text[i - 1] == "_")
            if not prev_is_ident:
                j = i
                if ch in ("b", "c") and j + 1 < n and text[j + 1] == "r":
                    j += 1
                if text[j] == "r":
                    k = j + 1
                    while k < n and text[k] == "#":
                        k += 1
                    if k < n and text[k] == '"':
                        hashes = k - (j + 1)
                        closing = '"' + ("#" * hashes)
                        end_idx = text.find(closing, k + 1)
                        if end_idx != -1:
                            end_idx += len(closing)
                            out.append(text[i:end_idx])
                            i = end_idx
                            continue
                        out.append(text[i:])
                        break

        if ch == '"':
            in_str = '"'
            out.append(ch)
            i += 1
            continue

        if ch == "`":
            in_str = "`"
            out.append(ch)
            i += 1
            continue

        if ch == "'":
            if single_quote_char_literal:
                m_char = _CHAR_LITERAL_RE.match(text, i)
                if m_char is not None:
                    out.append(m_char.group(0))
                    i = m_char.end()
                    continue
                # Lifetime ('a, 'static) or digit separator (1'000): emit verbatim
                out.append(ch)
                i += 1
                continue
            in_str = "'"
            out.append(ch)
            i += 1
            continue

        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                out.append(" ")
                i += 1
            continue

        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            out.append("  ")
            i += 2
            while i < n and not (text[i] == "*" and i + 1 < n and text[i + 1] == "/"):
                out.append("\n" if text[i] == "\n" else " ")
                i += 1
            if i < n:
                out.append("  ")
                i += 2
            continue

        if hash_comments and ch == "#":
            # In PHP, #[Attribute] is not a comment
            if i + 1 < n and text[i + 1] == "[":
                out.append(ch)
                i += 1
                continue
            while i < n and text[i] != "\n":
                out.append(" ")
                i += 1
            continue

        out.append(ch)
        i += 1
    return "".join(out)


def _line_col_at(text: str, offset: int) -> tuple[int, int]:
    line = text.count("\n", 0, offset) + 1
    last_nl = text.rfind("\n", 0, offset)
    col = offset - last_nl
    return line, col


def _norm_rel(path: str) -> str:
    cleaned = path.replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def _walk_repo_files(root: str, target_filenames: frozenset[str]) -> list[tuple[str, str]]:
    """Walk `root` skipping vendor/cache dirs and return `(rel_dir, full_path)` for matching files."""
    found: list[tuple[str, str]] = []
    abs_root = os.path.abspath(root)
    for dirpath, dirnames, filenames in os.walk(abs_root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_WALK_DIRS)
        for name in filenames:
            if name in target_filenames:
                rel_dir = os.path.relpath(dirpath, abs_root).replace(os.sep, "/")
                if rel_dir == ".":
                    rel_dir = ""
                found.append((rel_dir, os.path.join(dirpath, name)))
    return found


# ---------------------------------------------------------------------------
# Project metadata structures & lazy OverlayContext
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _TsConfigInfo:
    rel_dir: str
    base_url_dir: str  # repo-relative dir for baseUrl ("" if none)
    paths: tuple[tuple[str, tuple[str, ...]], ...]  # (pattern, targets relative to base_url_dir or rel_dir)


@dataclass(frozen=True)
class _GoModule:
    import_path: str
    rel_dir: str  # "" for root


@dataclass(frozen=True)
class _RustPackage:
    crate_name: str
    rel_dir: str  # "" for root
    src_dir: str  # e.g. "src" or "crates/foo/src"
    library_root: str  # e.g. "src/lib.rs" or ""
    crate_roots: tuple[str, ...]
    local_dependencies: Mapping[str, str]  # dep_crate_name -> target package rel_dir
    foreign_dependencies: frozenset[str]


@dataclass(frozen=True)
class _DartPackage:
    name: str
    rel_dir: str
    lib_dir: str


@dataclass(frozen=True)
class _JavaIndex:
    type_to_file: Mapping[str, str]
    pkg_to_files: Mapping[str, tuple[str, ...]]


@dataclass(frozen=True)
class _CSharpIndex:
    type_to_files: Mapping[str, tuple[str, ...]]
    ns_to_files: Mapping[str, tuple[str, ...]]


def discover_workspace_packages(root: str) -> dict[str, tuple[str, str]]:
    """Map npm package name -> (package_dir_rel, main_entry_rel)."""
    mapping: dict[str, tuple[str, str]] = {}
    root_path = Path(root)
    candidates = [root_path / "package.json"]
    for sub in ("packages", "apps", "applications", "services", "libs", "modules"):
        sub_dir = root_path / sub
        if sub_dir.is_dir():
            for child in sorted(sub_dir.iterdir()):
                pj = child / "package.json"
                if pj.is_file():
                    candidates.append(pj)
    for pj in candidates:
        if not pj.is_file():
            continue
        try:
            data = json.loads(pj.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        name = data.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        rel_dir = os.path.relpath(str(pj.parent), root).replace(os.sep, "/")
        if rel_dir == ".":
            rel_dir = ""
        entry = ""
        for field_name in ("source", "main", "module", "types"):
            val = data.get(field_name)
            if isinstance(val, str) and val.strip():
                cand = os.path.normpath(os.path.join(rel_dir, val)).replace(os.sep, "/")
                if (root_path / cand).is_file():
                    entry = cand
                    break
        if not entry:
            for barrel in _BARREL_NAMES:
                cand = f"{rel_dir}/{barrel}" if rel_dir else barrel
                if (root_path / cand).is_file():
                    entry = cand
                    break
        mapping[name] = (rel_dir, entry)
    return mapping


def _parse_jsonc(text: str) -> Any:
    cleaned = strip_c_comments_preserve_lines(text)
    cleaned = re.sub(r",(\s*[}\]])", r"\1", cleaned)
    return json.loads(cleaned)


def _discover_ts_configs(root: str) -> tuple[_TsConfigInfo, ...]:
    configs: list[_TsConfigInfo] = []
    for rel_dir, full_path in _walk_repo_files(root, frozenset({"tsconfig.json", "jsconfig.json"})):
        try:
            data = _parse_jsonc(Path(full_path).read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        opts = data.get("compilerOptions")
        if not isinstance(opts, dict):
            continue
        base_url = opts.get("baseUrl")
        base_url_dir = ""
        if isinstance(base_url, str) and base_url.strip():
            joined = os.path.normpath(os.path.join(rel_dir, base_url)).replace(os.sep, "/")
            base_url_dir = "" if joined == "." else joined.lstrip("./")
        raw_paths = opts.get("paths")
        parsed_paths: list[tuple[str, tuple[str, ...]]] = []
        if isinstance(raw_paths, dict):
            for pat, targets in raw_paths.items():
                if isinstance(pat, str) and isinstance(targets, list):
                    t_list = tuple(t for t in targets if isinstance(t, str) and t.strip())
                    if t_list:
                        parsed_paths.append((pat, t_list))
        if base_url_dir or parsed_paths:
            configs.append(_TsConfigInfo(rel_dir=rel_dir, base_url_dir=base_url_dir, paths=tuple(parsed_paths)))
    configs.sort(key=lambda c: (-len(c.rel_dir), c.rel_dir))
    return tuple(configs)


def _parse_go_module_path(content: str) -> str:
    """Extract `module <import_path>` from go.mod content."""
    in_block = False
    for line in content.splitlines():
        words = line.split("//", 1)[0].replace("(", " ( ").replace(")", " ) ").split()
        if not words:
            continue
        if not in_block:
            if words[0] != "module":
                continue
            words = words[1:]
        for word in words:
            if word == "(":
                in_block = True
            elif word == ")":
                return ""
            else:
                return word.strip('"`')
        if not in_block:
            return ""
    return ""


def _discover_go_modules(root: str) -> tuple[_GoModule, ...]:
    modules: list[_GoModule] = []
    for rel_dir, full_path in _walk_repo_files(root, frozenset({"go.mod"})):
        try:
            content = Path(full_path).read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        mod_path = _parse_go_module_path(content)
        if mod_path:
            modules.append(_GoModule(import_path=mod_path, rel_dir=rel_dir))
    modules.sort(key=lambda m: (-len(m.import_path), m.rel_dir))
    return tuple(modules)


def _discover_rust_packages(root: str) -> tuple[_RustPackage, ...]:
    abs_root = os.path.abspath(root)
    manifests: dict[str, dict[str, Any]] = {}
    for rel_dir, full_path in _walk_repo_files(abs_root, frozenset({"Cargo.toml"})):
        try:
            text = Path(full_path).read_text(encoding="utf-8-sig")
            parsed = tomllib.loads(text)
        except (OSError, ValueError, RecursionError):
            continue
        if isinstance(parsed, dict):
            manifests[rel_dir] = parsed

    def _workspace_deps(rel_dir: str) -> tuple[str, dict[str, Any]]:
        cur = rel_dir
        while True:
            ws = manifests.get(cur, {}).get("workspace")
            if isinstance(ws, dict):
                deps = ws.get("dependencies")
                return cur, deps if isinstance(deps, dict) else {}
            if not cur:
                return rel_dir, {}
            cur = cur.rpartition("/")[0]

    packages: list[_RustPackage] = []
    for rel_dir, manifest in manifests.items():
        pkg = manifest.get("package")
        if not isinstance(pkg, dict):
            continue
        pkg_name = pkg.get("name")
        if not isinstance(pkg_name, str) or not pkg_name.strip():
            continue
        lib_tbl = manifest.get("lib") if isinstance(manifest.get("lib"), dict) else {}
        lib_name = lib_tbl.get("name") if isinstance(lib_tbl.get("name"), str) else ""
        crate_name = (lib_name.strip() or pkg_name.strip()).replace("-", "_")

        # Library root and src dir
        lib_path_val = lib_tbl.get("path") if isinstance(lib_tbl.get("path"), str) else ""
        if lib_path_val:
            cand_lib = _norm_rel(os.path.normpath(os.path.join(rel_dir, lib_path_val)))
            library_root = cand_lib if os.path.isfile(os.path.join(abs_root, cand_lib)) else ""
            src_dir = os.path.dirname(cand_lib).replace("\\", "/")
        else:
            src_dir = f"{rel_dir}/src" if rel_dir else "src"
            cand_lib = f"{src_dir}/lib.rs"
            library_root = cand_lib if os.path.isfile(os.path.join(abs_root, cand_lib)) else ""

        roots: list[str] = []
        if library_root:
            roots.append(library_root)
        main_rs = f"{src_dir}/main.rs" if src_dir else "main.rs"
        if os.path.isfile(os.path.join(abs_root, main_rs)):
            roots.append(main_rs)
        for extra_dir in ("src/bin", "tests", "examples", "benches"):
            target_dir = os.path.join(abs_root, rel_dir, extra_dir) if rel_dir else os.path.join(abs_root, extra_dir)
            if os.path.isdir(target_dir):
                try:
                    for entry in sorted(os.listdir(target_dir)):
                        epath = os.path.join(target_dir, entry)
                        if entry.endswith(".rs") and os.path.isfile(epath):
                            roots.append(_norm_rel(os.path.relpath(epath, abs_root)))
                        elif os.path.isfile(os.path.join(epath, "main.rs")):
                            roots.append(_norm_rel(os.path.relpath(os.path.join(epath, "main.rs"), abs_root)))
                except OSError:
                    pass

        # Dependencies
        ws_dir, ws_deps = _workspace_deps(rel_dir)
        local_deps: dict[str, str] = {}
        foreign_deps: set[str] = set()
        dep_tables: list[dict[str, Any]] = []
        for key in ("dependencies", "dev-dependencies", "build-dependencies"):
            tbl = manifest.get(key)
            if isinstance(tbl, dict):
                dep_tables.append(tbl)
        target_tbl = manifest.get("target")
        if isinstance(target_tbl, dict):
            for tval in target_tbl.values():
                if isinstance(tval, dict):
                    for key in ("dependencies", "dev-dependencies", "build-dependencies"):
                        tbl = tval.get(key)
                        if isinstance(tbl, dict):
                            dep_tables.append(tbl)
        for tbl in dep_tables:
            for dep_name, dep_val in tbl.items():
                base_dir = rel_dir
                entry = dep_val if isinstance(dep_val, dict) else {}
                if entry.get("workspace") is True:
                    base_dir = ws_dir
                    shared_val = ws_deps.get(dep_name)
                    entry = shared_val if isinstance(shared_val, dict) else {}
                norm_dep = dep_name.replace("-", "_")
                rel_path = entry.get("path")
                if isinstance(rel_path, str) and rel_path.strip():
                    joined = os.path.normpath(os.path.join(base_dir, rel_path)).replace(os.sep, "/")
                    if joined == ".":
                        joined = ""
                    local_deps.setdefault(norm_dep, _norm_rel(joined))
                else:
                    foreign_deps.add(norm_dep)

        packages.append(_RustPackage(
            crate_name=crate_name,
            rel_dir=rel_dir,
            src_dir=src_dir,
            library_root=library_root,
            crate_roots=tuple(dict.fromkeys(roots)),
            local_dependencies=local_deps,
            foreign_dependencies=frozenset(foreign_deps - set(local_deps)),
        ))

    packages.sort(key=lambda p: (-len(p.rel_dir.split("/")) if p.rel_dir else 0, -len(p.rel_dir), p.rel_dir))
    return tuple(packages)


def _discover_dart_packages(root: str) -> tuple[_DartPackage, ...]:
    packages: list[_DartPackage] = []
    for rel_dir, full_path in _walk_repo_files(root, frozenset({"pubspec.yaml"})):
        try:
            content = Path(full_path).read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        pkg_name = ""
        for line in content.splitlines():
            if not line.startswith("name"):
                continue
            rest = line[len("name"):].lstrip()
            if not rest.startswith(":"):
                continue
            val = rest[1:].strip().split(" #", 1)[0].strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            if val:
                pkg_name = val
                break
        if pkg_name:
            lib_dir = f"{rel_dir}/lib" if rel_dir else "lib"
            packages.append(_DartPackage(name=pkg_name, rel_dir=rel_dir, lib_dir=lib_dir))
    packages.sort(key=lambda p: (-len(p.rel_dir), p.rel_dir))
    return tuple(packages)


def _discover_php_psr4(root: str) -> tuple[tuple[str, str], ...]:
    prefixes: list[tuple[str, str]] = []
    for rel_dir, full_path in _walk_repo_files(root, frozenset({"composer.json"})):
        try:
            data = json.loads(Path(full_path).read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        for section in ("autoload", "autoload-dev"):
            sec = data.get(section)
            if not isinstance(sec, dict):
                continue
            psr4 = sec.get("psr-4")
            if not isinstance(psr4, dict):
                continue
            for ns_prefix, raw_dirs in psr4.items():
                if not isinstance(ns_prefix, str):
                    continue
                norm_prefix = ns_prefix.lstrip("\\")
                if norm_prefix and not norm_prefix.endswith("\\"):
                    norm_prefix += "\\"
                dir_list = raw_dirs if isinstance(raw_dirs, list) else [raw_dirs]
                for d in dir_list:
                    if not isinstance(d, str):
                        continue
                    joined = os.path.normpath(os.path.join(rel_dir, d)).replace(os.sep, "/").strip("/")
                    if joined == ".":
                        joined = ""
                    prefixes.append((norm_prefix, joined))
    prefixes.sort(key=lambda item: (-len(item[0]), item[0], item[1]))
    return tuple(prefixes)


_CMAKE_INC_CALL_RE = re.compile(r"\b(?:target_include_directories|include_directories)\s*\(([^()]*)\)", re.IGNORECASE)
_CMAKE_KEYWORDS = frozenset({"PUBLIC", "PRIVATE", "INTERFACE", "SYSTEM", "BEFORE", "AFTER"})


def _discover_cpp_include_dirs(root: str) -> tuple[str, ...]:
    abs_root = os.path.abspath(root)
    dirs: list[str] = ["", "include", "src"]
    for rel_dir, full_path in _walk_repo_files(abs_root, frozenset({"CMakeLists.txt"})):
        try:
            text = Path(full_path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for m in _CMAKE_INC_CALL_RE.finditer(text):
            body = m.group(1)
            tokens = re.findall(r'"[^"]+"|\S+', body)
            for idx, tok in enumerate(tokens):
                clean = tok.strip('"')
                if clean.upper() in _CMAKE_KEYWORDS:
                    continue
                if idx == 0 and m.group(0).lower().startswith("target_"):
                    continue
                clean = clean.replace("${CMAKE_CURRENT_SOURCE_DIR}", rel_dir or ".")
                clean = clean.replace("${CMAKE_CURRENT_LIST_DIR}", rel_dir or ".")
                clean = clean.replace("${PROJECT_SOURCE_DIR}", ".")
                clean = clean.replace("${CMAKE_SOURCE_DIR}", ".")
                if "${" in clean or "$<" in clean:
                    continue
                joined = os.path.normpath(os.path.join(rel_dir, clean)).replace(os.sep, "/").strip("/")
                if joined == ".":
                    joined = ""
                if not joined.startswith("..") and os.path.isdir(os.path.join(abs_root, joined)):
                    if joined not in dirs:
                        dirs.append(joined)
    return tuple(dirs)


_JAVA_PACKAGE_RE = re.compile(r"^[ \t]*package\s+([A-Za-z_][A-Za-z0-9_.]*)\s*;", re.MULTILINE)
_CS_NAMESPACE_RE = re.compile(r"^[ \t]*namespace\s+([A-Za-z_][A-Za-z0-9_.]*)\s*[;{]", re.MULTILINE)
_CS_TYPE_DECL_RE = re.compile(
    r"\b(?:class|interface|struct|enum|record)\s+([A-Za-z_][A-Za-z0-9_]*)\b"
)


def _build_java_index(root: str, known_files: set[str]) -> _JavaIndex:
    type_to_file: dict[str, str] = {}
    pkg_to_files: dict[str, list[str]] = {}
    root_path = Path(root)
    for rel in sorted(known_files):
        if not rel.endswith(".java"):
            continue
        stem = os.path.splitext(os.path.basename(rel))[0]
        pkg = ""
        full = root_path / rel
        if full.is_file():
            try:
                head = full.read_text(encoding="utf-8", errors="replace")[:4096]
                m = _JAVA_PACKAGE_RE.search(strip_c_comments_preserve_lines(head, single_quote_char_literal=True))
                if m:
                    pkg = m.group(1)
            except OSError:
                pass
        if not pkg:
            # Infer package from standard Java source roots
            for marker in ("src/main/java/", "src/test/java/", "src/java/", "src/", "java/"):
                idx = rel.find(marker)
                if idx != -1:
                    sub = os.path.dirname(rel[idx + len(marker):])
                    if sub:
                        pkg = sub.replace("/", ".")
                    break
        full_name = f"{pkg}.{stem}" if pkg else stem
        type_to_file.setdefault(full_name, rel)
        if pkg:
            pkg_to_files.setdefault(pkg, []).append(rel)
    return _JavaIndex(
        type_to_file=type_to_file,
        pkg_to_files={k: tuple(sorted(v)) for k, v in pkg_to_files.items()},
    )


def _build_csharp_index(root: str, known_files: set[str]) -> _CSharpIndex:
    type_to_files: dict[str, set[str]] = {}
    ns_to_files: dict[str, set[str]] = {}
    root_path = Path(root)
    for rel in sorted(known_files):
        if not rel.endswith(".cs"):
            continue
        full = root_path / rel
        namespaces: list[str] = []
        types: list[str] = []
        if full.is_file():
            try:
                content = strip_c_comments_preserve_lines(
                    full.read_text(encoding="utf-8", errors="replace"),
                    single_quote_char_literal=True,
                )
                namespaces = [m.group(1) for m in _CS_NAMESPACE_RE.finditer(content)]
                types = [m.group(1) for m in _CS_TYPE_DECL_RE.finditer(content)]
            except OSError:
                pass
        stem = os.path.splitext(os.path.basename(rel))[0]
        if stem not in types:
            types.append(stem)
        for ns in namespaces:
            ns_to_files.setdefault(ns, set()).add(rel)
            for t in types:
                type_to_files.setdefault(f"{ns}.{t}", set()).add(rel)
        if not namespaces:
            for t in types:
                type_to_files.setdefault(t, set()).add(rel)
    return _CSharpIndex(
        type_to_files={k: tuple(sorted(v)) for k, v in type_to_files.items()},
        ns_to_files={k: tuple(sorted(v)) for k, v in ns_to_files.items()},
    )


@dataclass
class OverlayContext:
    """Lazy-cached per-repository resolution metadata shared across `--files` overlay checks."""

    root: str
    known_files: set[str]
    ws_packages: Optional[Mapping[str, tuple[str, str]]] = None
    _ts_packages: Optional[dict[str, tuple[str, str]]] = field(default=None, init=False, repr=False)
    _ts_configs: Optional[tuple[_TsConfigInfo, ...]] = field(default=None, init=False, repr=False)
    _go_modules: Optional[tuple[_GoModule, ...]] = field(default=None, init=False, repr=False)
    _go_dir_files: Optional[dict[str, tuple[str, ...]]] = field(default=None, init=False, repr=False)
    _rust_packages: Optional[tuple[_RustPackage, ...]] = field(default=None, init=False, repr=False)
    _dart_packages: Optional[tuple[_DartPackage, ...]] = field(default=None, init=False, repr=False)
    _php_psr4: Optional[tuple[tuple[str, str], ...]] = field(default=None, init=False, repr=False)
    _cpp_inc_dirs: Optional[tuple[str, ...]] = field(default=None, init=False, repr=False)
    _java_index: Optional[_JavaIndex] = field(default=None, init=False, repr=False)
    _csharp_index: Optional[_CSharpIndex] = field(default=None, init=False, repr=False)

    def get_ts_packages(self) -> Mapping[str, tuple[str, str]]:
        if self.ws_packages is not None:
            return self.ws_packages
        if self._ts_packages is None:
            self._ts_packages = discover_workspace_packages(self.root)
        return self._ts_packages

    def get_ts_configs(self) -> tuple[_TsConfigInfo, ...]:
        if self._ts_configs is None:
            self._ts_configs = _discover_ts_configs(self.root)
        return self._ts_configs

    def get_go_modules(self) -> tuple[_GoModule, ...]:
        if self._go_modules is None:
            self._go_modules = _discover_go_modules(self.root)
        return self._go_modules

    def get_go_package_files(self, pkg_dir: str) -> tuple[str, ...]:
        if self._go_dir_files is None:
            by_dir: dict[str, set[str]] = {}
            for rel in self.known_files:
                if rel.endswith(".go") and not rel.endswith("_test.go"):
                    d = os.path.dirname(rel).replace("\\", "/")
                    by_dir.setdefault(d, set()).add(rel)
            self._go_dir_files = {d: tuple(sorted(fs)) for d, fs in by_dir.items()}
        norm_dir = pkg_dir.strip("/")
        found: set[str] = set(self._go_dir_files.get(norm_dir, ()))
        # Also include any non-test .go files present on disk (e.g. newly created before rebuild)
        abs_dir = os.path.join(self.root, norm_dir) if norm_dir else self.root
        if os.path.isdir(abs_dir):
            try:
                for entry in os.listdir(abs_dir):
                    if entry.endswith(".go") and not entry.endswith("_test.go"):
                        epath = os.path.join(abs_dir, entry)
                        if os.path.isfile(epath):
                            rel = f"{norm_dir}/{entry}" if norm_dir else entry
                            found.add(rel)
            except OSError:
                pass
        return tuple(sorted(found))

    def get_rust_packages(self) -> tuple[_RustPackage, ...]:
        if self._rust_packages is None:
            self._rust_packages = _discover_rust_packages(self.root)
        return self._rust_packages

    def get_dart_packages(self) -> tuple[_DartPackage, ...]:
        if self._dart_packages is None:
            self._dart_packages = _discover_dart_packages(self.root)
        return self._dart_packages

    def get_php_psr4(self) -> tuple[tuple[str, str], ...]:
        if self._php_psr4 is None:
            self._php_psr4 = _discover_php_psr4(self.root)
        return self._php_psr4

    def get_cpp_include_dirs(self) -> tuple[str, ...]:
        if self._cpp_inc_dirs is None:
            self._cpp_inc_dirs = _discover_cpp_include_dirs(self.root)
        return self._cpp_inc_dirs

    def get_java_index(self) -> _JavaIndex:
        if self._java_index is None:
            self._java_index = _build_java_index(self.root, self.known_files)
        return self._java_index

    def get_csharp_index(self) -> _CSharpIndex:
        if self._csharp_index is None:
            self._csharp_index = _build_csharp_index(self.root, self.known_files)
        return self._csharp_index

    def file_exists(self, rel: str) -> bool:
        norm = _norm_rel(rel)
        return norm in self.known_files or os.path.isfile(os.path.join(self.root, norm))


# ---------------------------------------------------------------------------
# Language 1: TypeScript / JavaScript
# ---------------------------------------------------------------------------

_TS_IMPORT_RE = re.compile(
    r"""^[ \t]*(?P<kind>import|export)\s+(?:(?P<type>type)\s+)?(?:[^'"]*?\s+from\s+)?['"](?P<spec>[^'"]+)['"]""",
    re.MULTILINE,
)
_TS_REQUIRE_RE = re.compile(r"""\brequire\s*\(\s*['"](?P<spec>[^'"]+)['"]\s*\)""")
_TS_DYNAMIC_IMPORT_RE = re.compile(r"""\bimport\s*\(\s*['"](?P<spec>[^'"]+)['"]\s*\)""")
_TS_MOCK_RE = re.compile(r"""\b(?:vi|jest)\.mock\s*\(\s*['"](?P<spec>[^'"]+)['"]""")


def _resolve_ts_specifier(
    ctx: OverlayContext,
    source_file: str,
    specifier: str,
) -> str:
    """Resolve a TS/JS import specifier to a repo-relative path or `pkg:npm/<name>`."""
    def _probe(base_rel: str) -> Optional[str]:
        norm = _norm_rel(os.path.normpath(base_rel).replace(os.sep, "/"))
        if norm.startswith(".."):
            return None
        candidates = [norm]
        if norm.endswith(".js"):
            stem = norm[:-3]
            candidates.extend([stem + ".ts", stem + ".tsx"])
        elif norm.endswith(".mjs"):
            candidates.append(norm[:-4] + ".mts")
        elif norm.endswith(".cjs"):
            candidates.append(norm[:-4] + ".cts")
        for ext in _TS_EXTENSIONS:
            candidates.append(norm + ext)
        for ext in _TS_EXTENSIONS:
            candidates.append(f"{norm}/index{ext}")
        for cand in candidates:
            if ctx.file_exists(cand):
                return cand
        return None

    if specifier.startswith("."):
        src_dir = os.path.dirname(source_file)
        hit = _probe(os.path.join(src_dir, specifier))
        if hit:
            return hit
        return _norm_rel(os.path.normpath(os.path.join(src_dir, specifier)).replace(os.sep, "/"))

    ws_packages = ctx.get_ts_packages()
    for pkg_name, (pkg_dir, pkg_entry) in sorted(ws_packages.items(), key=lambda kv: -len(kv[0])):
        if specifier == pkg_name:
            return pkg_entry or (f"{pkg_dir}/src/index.ts" if pkg_dir else "src/index.ts")
        if specifier.startswith(pkg_name + "/"):
            sub = specifier[len(pkg_name) + 1:]
            for base in (f"{pkg_dir}/{sub}", f"{pkg_dir}/src/{sub}"):
                hit = _probe(base.lstrip("/"))
                if hit:
                    return hit
            return f"{pkg_dir}/{sub}".lstrip("/")

    # Check tsconfig.json / jsconfig.json paths & baseUrl
    for cfg in ctx.get_ts_configs():
        if cfg.rel_dir and not (source_file == cfg.rel_dir or source_file.startswith(cfg.rel_dir + "/")):
            continue
        base_dir = cfg.base_url_dir or cfg.rel_dir
        for pat, targets in cfg.paths:
            if "*" in pat:
                pre, _, suf = pat.partition("*")
                if specifier.startswith(pre) and specifier.endswith(suf):
                    matched = specifier[len(pre): len(specifier) - len(suf) if suf else len(specifier)]
                    for target_pat in targets:
                        replaced = target_pat.replace("*", matched)
                        cand_base = os.path.join(base_dir, replaced) if base_dir else replaced
                        hit = _probe(cand_base)
                        if hit:
                            return hit
            elif specifier == pat:
                for target_pat in targets:
                    cand_base = os.path.join(base_dir, target_pat) if base_dir else target_pat
                    hit = _probe(cand_base)
                    if hit:
                        return hit
        if cfg.base_url_dir:
            hit = _probe(os.path.join(cfg.base_url_dir, specifier))
            if hit:
                return hit
        break  # Nearest enclosing tsconfig checked

    parts = specifier.split("/")
    if specifier.startswith("@") and len(parts) >= 2:
        pkg_id = f"{parts[0]}/{parts[1]}"
    else:
        pkg_id = parts[0]
    return f"pkg:npm/{pkg_id}"


def _extract_ts_edges(ctx: OverlayContext, source_file: str, text: str) -> list[GraphEdge]:
    edges: list[GraphEdge] = []
    cleaned = strip_c_comments_preserve_lines(text)
    mocked_specs = {m.group("spec") for m in _TS_MOCK_RE.finditer(cleaned)}
    for m in _TS_IMPORT_RE.finditer(cleaned):
        spec = m.group("spec")
        line, col = _line_col_at(cleaned, m.start())
        end_line, end_col = _line_col_at(cleaned, m.end())
        is_type = bool(m.group("type"))
        ekind = "re-export" if m.group("kind") == "export" else ("type" if is_type else "import")
        target = _resolve_ts_specifier(ctx, source_file, spec)
        edges.append(GraphEdge(
            source=source_file, target=target, line=line, column=col,
            end_line=end_line, end_column=end_col, specifier=spec,
            kind=ekind, type_only=is_type, is_mock=spec in mocked_specs,
        ))
    for rx in (_TS_REQUIRE_RE, _TS_DYNAMIC_IMPORT_RE):
        for m in rx.finditer(cleaned):
            spec = m.group("spec")
            line, col = _line_col_at(cleaned, m.start())
            end_line, end_col = _line_col_at(cleaned, m.end())
            target = _resolve_ts_specifier(ctx, source_file, spec)
            edges.append(GraphEdge(
                source=source_file, target=target, line=line, column=col,
                end_line=end_line, end_column=end_col, specifier=spec,
                kind="import", type_only=False, is_mock=spec in mocked_specs,
            ))
    return edges


# ---------------------------------------------------------------------------
# Language 2: Python
# ---------------------------------------------------------------------------

_PY_FROM_RE = re.compile(r"""^\s*from\s+(?P<mod>\.+[A-Za-z0-9_.]*|[A-Za-z0-9_.]+)\s+import\s+(?P<names>[^\n#]+)""")
_PY_IMPORT_RE = re.compile(r"""^\s*import\s+(?P<mods>[^\n#]+)""")


def _py_candidate_roots(source_file: str) -> list[str]:
    roots = ["", "src/"]
    # Also consider ancestor folders (e.g. `services/api/` in a monorepo)
    parts = os.path.dirname(source_file).split("/")
    for idx in range(len(parts)):
        prefix = "/".join(parts[: idx + 1]) + "/"
        if prefix not in roots:
            roots.append(prefix)
    return roots


def _resolve_py_file(ctx: OverlayContext, source_file: str, mod_spec: str) -> Optional[str]:
    """Resolve a Python module spec to a local repo-relative `.py` / `.pyi` path, or None."""
    if mod_spec.startswith("."):
        dots = len(mod_spec) - len(mod_spec.lstrip("."))
        rest = mod_spec[dots:]
        base = os.path.dirname(source_file)
        for _ in range(dots - 1):
            base = os.path.dirname(base)
        rel = os.path.join(base, *rest.split(".")) if rest else base
        for cand in (f"{rel}.py", f"{rel}.pyi", f"{rel}/__init__.py"):
            norm = _norm_rel(os.path.normpath(cand).replace(os.sep, "/"))
            if not norm.startswith("..") and ctx.file_exists(norm):
                return norm
        return None

    rel = mod_spec.replace(".", "/")
    for prefix in _py_candidate_roots(source_file):
        for cand in (f"{prefix}{rel}.py", f"{prefix}{rel}.pyi", f"{prefix}{rel}/__init__.py"):
            norm = _norm_rel(cand)
            if ctx.file_exists(norm):
                return norm
    return None


def _parse_py_imported_names(names_str: str) -> list[str]:
    out: list[str] = []
    cleaned = names_str.replace("(", " ").replace(")", " ")
    for chunk in cleaned.split(","):
        tok = chunk.strip().split("#", 1)[0].strip()
        if not tok:
            continue
        name = tok.split()[0].strip()
        if name and name != "*":
            out.append(name)
    return out


def _extract_py_edges(ctx: OverlayContext, source_file: str, text: str) -> list[GraphEdge]:
    edges: list[GraphEdge] = []
    lines = text.splitlines()
    in_type_checking = False
    tc_indent = -1
    i = 0
    n = len(lines)
    while i < n:
        raw_line = lines[i]
        lineno = i + 1
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        if re.match(r"^if\s+(?:typing\.)?TYPE_CHECKING\s*:", stripped):
            in_type_checking = True
            tc_indent = indent
            i += 1
            continue
        if in_type_checking and indent <= tc_indent:
            in_type_checking = False

        m_from = _PY_FROM_RE.match(raw_line)
        if m_from:
            spec = m_from.group("mod")
            names_buf = m_from.group("names")
            end_lineno = lineno
            if "(" in names_buf and ")" not in names_buf:
                while i + 1 < n and ")" not in names_buf:
                    i += 1
                    end_lineno = i + 1
                    names_buf += " " + lines[i].split("#", 1)[0]
            names = _parse_py_imported_names(names_buf)
            sub_hits: list[tuple[str, str]] = []
            for name in names:
                child_spec = f"{spec}{name}" if spec.endswith(".") else f"{spec}.{name}"
                hit = _resolve_py_file(ctx, source_file, child_spec)
                if hit is not None:
                    sub_hits.append((child_spec, hit))
            mod_hit = _resolve_py_file(ctx, source_file, spec)
            if sub_hits:
                for child_spec, hit in sub_hits:
                    edges.append(GraphEdge(
                        source=source_file, target=hit, line=lineno, column=indent + 1,
                        end_line=end_lineno, end_column=len(raw_line) + 1, specifier=child_spec,
                        kind="type" if in_type_checking else "import", type_only=in_type_checking,
                    ))
                # If other imported names were symbols inside `mod_hit`, include `mod_hit` too
                if mod_hit is not None and len(sub_hits) < len(names):
                    edges.append(GraphEdge(
                        source=source_file, target=mod_hit, line=lineno, column=indent + 1,
                        end_line=end_lineno, end_column=len(raw_line) + 1, specifier=spec,
                        kind="type" if in_type_checking else "import", type_only=in_type_checking,
                    ))
            else:
                if mod_hit is not None:
                    target = mod_hit
                elif spec.startswith("."):
                    dots = len(spec) - len(spec.lstrip("."))
                    rest = spec[dots:]
                    base = os.path.dirname(source_file)
                    for _ in range(dots - 1):
                        base = os.path.dirname(base)
                    rel = os.path.join(base, *rest.split(".")) if rest else base
                    target = _norm_rel(os.path.normpath(rel).replace(os.sep, "/"))
                else:
                    target = f"pkg:pypi/{spec.split('.', 1)[0]}"
                edges.append(GraphEdge(
                    source=source_file, target=target, line=lineno, column=indent + 1,
                    end_line=end_lineno, end_column=len(raw_line) + 1, specifier=spec,
                    kind="type" if in_type_checking else "import", type_only=in_type_checking,
                ))
            i += 1
            continue

        m_imp = _PY_IMPORT_RE.match(raw_line)
        if m_imp:
            for item in m_imp.group("mods").split(","):
                tok = item.strip()
                if not tok:
                    continue
                mod_name = tok.split()[0].strip()
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", mod_name):
                    continue
                hit = _resolve_py_file(ctx, source_file, mod_name)
                target = hit if hit is not None else f"pkg:pypi/{mod_name.split('.', 1)[0]}"
                edges.append(GraphEdge(
                    source=source_file, target=target, line=lineno, column=indent + 1,
                    end_line=lineno, end_column=len(raw_line) + 1, specifier=mod_name,
                    kind="type" if in_type_checking else "import", type_only=in_type_checking,
                ))
        i += 1
    return edges


# ---------------------------------------------------------------------------
# Language 3: Go
# ---------------------------------------------------------------------------

_GO_IMPORT_SINGLE_RE = re.compile(
    r"""^[ \t]*import[ \t]+(?:[A-Za-z0-9_.]+[ \t]+)?(?:"(?P<dq>[^"]+)"|`(?P<bq>[^`]+)`)""",
    re.MULTILINE,
)
_GO_IMPORT_BLOCK_RE = re.compile(r"""\bimport\s*\((?P<body>[^)]*)\)""", re.MULTILINE | re.DOTALL)
_GO_IMPORT_SPEC_RE = re.compile(r'"([^"]+)"|`([^`]+)`')


def _resolve_go_targets(ctx: OverlayContext, source_file: str, spec: str) -> list[str]:
    """Resolve a Go import path to repo-relative `.go` files (or `[pkg:go/<spec>]`)."""
    # Relative import (rare/legacy)
    if spec.startswith("./") or spec.startswith("../"):
        src_dir = os.path.dirname(source_file)
        pkg_dir = _norm_rel(os.path.normpath(os.path.join(src_dir, spec)).replace(os.sep, "/"))
        if not pkg_dir.startswith(".."):
            files = [f for f in ctx.get_go_package_files(pkg_dir) if f != source_file]
            if files:
                return files

    for mod in ctx.get_go_modules():
        if spec == mod.import_path or spec.startswith(mod.import_path + "/"):
            sub = spec[len(mod.import_path):].lstrip("/")
            if mod.rel_dir and sub:
                pkg_dir = f"{mod.rel_dir}/{sub}"
            else:
                pkg_dir = mod.rel_dir or sub
            files = [f for f in ctx.get_go_package_files(pkg_dir) if f != source_file]
            if files:
                return files
    return [f"pkg:go/{spec}"]


def _extract_go_edges(ctx: OverlayContext, source_file: str, text: str) -> list[GraphEdge]:
    edges: list[GraphEdge] = []
    cleaned = strip_c_comments_preserve_lines(
        text, single_quote_char_literal=True, backtick_escapes=False,
    )
    for m in _GO_IMPORT_SINGLE_RE.finditer(cleaned):
        spec = m.group("dq") or m.group("bq") or ""
        if not spec:
            continue
        line, col = _line_col_at(cleaned, m.start())
        for target in _resolve_go_targets(ctx, source_file, spec):
            edges.append(GraphEdge(
                source=source_file, target=target, line=line, column=col,
                end_line=line, end_column=col + len(spec), specifier=spec,
            ))
    for m in _GO_IMPORT_BLOCK_RE.finditer(cleaned):
        body = m.group("body")
        base_offset = m.start("body")
        for sm in _GO_IMPORT_SPEC_RE.finditer(body):
            spec = sm.group(1) or sm.group(2) or ""
            if not spec:
                continue
            line, col = _line_col_at(cleaned, base_offset + sm.start())
            for target in _resolve_go_targets(ctx, source_file, spec):
                edges.append(GraphEdge(
                    source=source_file, target=target, line=line, column=col,
                    end_line=line, end_column=col + len(spec), specifier=spec,
                ))
    return edges


# ---------------------------------------------------------------------------
# Language 4: Rust
# ---------------------------------------------------------------------------

_RS_USE_STMT_RE = re.compile(
    r"(?:^|[;{\n])\s*(?P<vis>pub(?:\s*\([^)]*\))?\s+)?use\s+(?P<tree>[^;{}]*(?:\{[^;]*\}[^;]*)?);",
    re.MULTILINE | re.DOTALL,
)
_RS_MOD_DECL_RE = re.compile(
    r"(?:(?P<path_attr>#\s*\[\s*path\s*=\s*\"(?P<attr_path>[^\"]+)\"\s*\]\s*))?"
    r"(?:^|[;{\n])\s*(?P<vis>pub(?:\s*\([^)]*\))?\s+)?mod\s+(?:r#)?(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*;",
    re.MULTILINE,
)
_RS_INLINE_MOD_RE = re.compile(
    r"(?:^|[;{\n])\s*(?:pub(?:\s*\([^)]*\))?\s+)?mod\s+(?:r#)?[A-Za-z_][A-Za-z0-9_]*\s*\{"
)
_RS_EXTERN_CRATE_RE = re.compile(
    r"(?:^|[;{\n])\s*(?:pub(?:\s*\([^)]*\))?\s+)?extern\s+crate\s+(?:r#)?(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?:\s+as\s+[A-Za-z_][A-Za-z0-9_]*)?\s*;",
    re.MULTILINE,
)
_RS_INLINE_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_:])(?:crate|super)(?:\s*::\s*(?:r#)?[A-Za-z_][A-Za-z0-9_]*)+"
)


def _split_top_level_commas(text: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    start = 0
    for idx, ch in enumerate(text):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth = max(0, depth - 1)
        elif ch == "," and depth == 0:
            parts.append(text[start:idx])
            start = idx + 1
    parts.append(text[start:])
    return parts


def _expand_rust_use_tree(prefix: tuple[str, ...], body: str, leading_colons: bool = False) -> list[tuple[tuple[str, ...], bool]]:
    """Expand a Rust use tree into `[(segments, had_leading_colons), ...]`."""
    results: list[tuple[tuple[str, ...], bool]] = []
    for raw_item in _split_top_level_commas(body):
        item = raw_item.strip()
        if not item:
            continue
        item_leading = leading_colons
        if not prefix and item.startswith("::"):
            item_leading = True
            item = item[2:].strip()

        brace_idx = item.find("{")
        if brace_idx != -1:
            end_brace = item.rfind("}")
            if end_brace <= brace_idx:
                continue
            head = item[:brace_idx].strip().rstrip(":").strip()
            inner = item[brace_idx + 1: end_brace]
            head_segs = tuple(s.strip().removeprefix("r#") for s in head.split("::") if s.strip())
            results.extend(_expand_rust_use_tree(prefix + head_segs, inner, item_leading))
            continue

        # Strip `as <alias>`
        item = re.split(r"\s+as\s+", item, maxsplit=1)[0].strip()
        if item == "*":
            if prefix:
                results.append((prefix, item_leading))
            continue
        if item.endswith("::*"):
            item = item[:-3].strip()
        if item == "self":
            if prefix:
                results.append((prefix, item_leading))
            continue
        segs = tuple(s.strip().removeprefix("r#") for s in item.split("::") if s.strip() and s.strip() != "*")
        full = prefix + segs
        if full:
            results.append((full, item_leading))
    return results


def _rust_inline_mod_spans(cleaned: str) -> list[tuple[int, int]]:
    """Find character offset spans `(open_brace, close_brace)` of inline `mod foo { ... }` blocks."""
    spans: list[tuple[int, int]] = []
    n = len(cleaned)
    for m in _RS_INLINE_MOD_RE.finditer(cleaned):
        open_idx = m.end() - 1
        depth = 1
        i = open_idx + 1
        while i < n and depth > 0:
            ch = cleaned[i]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
            i += 1
        spans.append((open_idx, i))
    return spans


def _rust_inline_depth_at(offset: int, spans: list[tuple[int, int]]) -> int:
    return sum(1 for lo, hi in spans if lo < offset < hi)


def _rewrite_rust_inline_segments(segments: tuple[str, ...], inline_depth: int) -> Optional[tuple[str, ...]]:
    """Mirror `scripts/lang/rust/parser.py:_path_seen_from_file` for inline `mod` blocks."""
    if inline_depth == 0 or not segments or segments[0] not in ("self", "super"):
        return segments
    if segments[0] == "self":
        return None
    parents = 0
    while parents < len(segments) and segments[parents] == "super":
        parents += 1
    if parents < inline_depth:
        return None
    rest = ("super",) * (parents - inline_depth) + segments[parents:]
    if not rest:
        return None
    return rest if rest[0] == "super" else ("self", *rest)


def _rust_owning_package(source_file: str, packages: tuple[_RustPackage, ...]) -> Optional[_RustPackage]:
    for pkg in packages:
        if not pkg.rel_dir or source_file == pkg.rel_dir or source_file.startswith(pkg.rel_dir + "/"):
            return pkg
    return None


def _rust_module_dirs(source_file: str, crate_roots: frozenset[str]) -> tuple[str, str]:
    """Return `(module_dir, parent_dir)` for a Rust source file."""
    base = os.path.basename(source_file)
    folder = os.path.dirname(source_file).replace("\\", "/")
    if base in ("lib.rs", "main.rs", "mod.rs") or source_file in crate_roots:
        mod_dir = folder
        parent_dir = os.path.dirname(folder).replace("\\", "/") if folder else ""
    else:
        mod_dir = source_file[:-3] if source_file.endswith(".rs") else source_file
        parent_dir = folder
    return mod_dir, parent_dir


def _resolve_rust_below(
    ctx: OverlayContext,
    base_dir: str,
    segments: tuple[str, ...],
    fallbacks: tuple[str, ...] = (),
) -> Optional[str]:
    """Resolve the deepest existing Rust module file for `segments` below `base_dir`."""
    for seg_count in range(len(segments), 0, -1):
        sub = "/".join(segments[:seg_count])
        prefix = f"{base_dir}/{sub}" if base_dir else sub
        for cand in (f"{prefix}.rs", f"{prefix}/mod.rs"):
            norm = _norm_rel(cand)
            if ctx.file_exists(norm):
                return norm
    for fb in fallbacks:
        norm = _norm_rel(fb)
        if norm and ctx.file_exists(norm):
            return norm
    return None


def _resolve_rust_crate_root_dir(source_file: str, owner: Optional[_RustPackage]) -> tuple[str, tuple[str, ...]]:
    if owner is not None:
        # Check if source_file belongs to a specific crate root dir (e.g. src/bin/...)
        best_root = ""
        for cr in owner.crate_roots:
            cr_dir = os.path.dirname(cr).replace("\\", "/")
            if source_file == cr or (cr_dir and source_file.startswith(cr_dir + "/")) or not cr_dir:
                if len(cr_dir) >= len(os.path.dirname(best_root).replace("\\", "/")):
                    best_root = cr
        if best_root:
            bdir = os.path.dirname(best_root).replace("\\", "/")
            fbs = tuple(dict.fromkeys((best_root, *(r for r in owner.crate_roots if os.path.dirname(r).replace("\\", "/") == bdir))))
            return bdir, fbs
        fbs = (f"{owner.src_dir}/lib.rs", f"{owner.src_dir}/main.rs")
        return owner.src_dir, fbs

    # No Cargo.toml: find nearest ancestor named `src`
    parts = source_file.split("/")
    for idx in range(len(parts) - 2, -1, -1):
        if parts[idx] == "src":
            sdir = "/".join(parts[: idx + 1])
            return sdir, (f"{sdir}/lib.rs", f"{sdir}/main.rs")
    folder = os.path.dirname(source_file).replace("\\", "/")
    return folder, (source_file,)


def _find_rust_crate_named(
    name: str,
    owner: Optional[_RustPackage],
    packages: tuple[_RustPackage, ...],
) -> Optional[_RustPackage]:
    if owner is not None and owner.crate_name == name:
        return owner
    if owner is not None:
        dep_dir = owner.local_dependencies.get(name)
        if dep_dir is not None:
            for pkg in packages:
                if pkg.rel_dir == dep_dir:
                    return pkg
        if name in owner.foreign_dependencies:
            return None
    named = [pkg for pkg in packages if pkg.crate_name == name]
    return named[0] if len(named) == 1 else None


def _resolve_rust_segments(
    ctx: OverlayContext,
    source_file: str,
    segments: tuple[str, ...],
    *,
    leading_colons: bool = False,
) -> Optional[str]:
    if not segments:
        return None
    packages = ctx.get_rust_packages()
    owner = _rust_owning_package(source_file, packages)
    all_crate_roots = frozenset(r for pkg in packages for r in pkg.crate_roots)
    mod_dir, parent_dir = _rust_module_dirs(source_file, all_crate_roots)
    first = segments[0]

    if first == "crate":
        crate_dir, fallbacks = _resolve_rust_crate_root_dir(source_file, owner)
        hit = _resolve_rust_below(ctx, crate_dir, segments[1:], fallbacks=fallbacks)
        return hit if hit is not None else f"pkg:cargo/{'::'.join(segments)}"

    if first in ("self", "super"):
        cur_dir = mod_dir
        idx = 0
        traversed_parent = False
        while idx < len(segments) and segments[idx] in ("self", "super"):
            if segments[idx] == "super":
                cur_dir = os.path.dirname(cur_dir).replace("\\", "/") if traversed_parent else parent_dir
                traversed_parent = True
            idx += 1
        rem = segments[idx:]
        fbs: tuple[str, ...] = ()
        if traversed_parent:
            fbs = (
                f"{cur_dir}.rs" if cur_dir else "",
                f"{cur_dir}/mod.rs" if cur_dir else "mod.rs",
                f"{cur_dir}/lib.rs" if cur_dir else "lib.rs",
                f"{cur_dir}/main.rs" if cur_dir else "main.rs",
            )
        hit = _resolve_rust_below(ctx, cur_dir, rem, fallbacks=fbs)
        return hit if hit is not None else f"pkg:cargo/{'::'.join(segments)}"

    target_pkg = _find_rust_crate_named(first, owner, packages)
    if target_pkg is not None:
        if target_pkg.library_root:
            t_dir = os.path.dirname(target_pkg.library_root).replace("\\", "/")
            t_fbs: tuple[str, ...] = (target_pkg.library_root,)
        else:
            t_dir = target_pkg.src_dir
            t_fbs = (f"{t_dir}/lib.rs", f"{t_dir}/main.rs")
        hit = _resolve_rust_below(ctx, t_dir, segments[1:], fallbacks=t_fbs)
        if hit is not None:
            return hit

    if not leading_colons:
        # Relative path starting at a child module of `source_file`
        rel_hit = _resolve_rust_below(ctx, mod_dir, segments)
        if rel_hit is not None:
            return rel_hit

    return f"pkg:cargo/{first}"


def _extract_rust_edges(ctx: OverlayContext, source_file: str, text: str) -> list[GraphEdge]:
    edges: list[GraphEdge] = []
    cleaned = strip_c_comments_preserve_lines(
        text, single_quote_char_literal=True, backtick_escapes=False, rust_raw_strings=True,
    )
    inline_spans = _rust_inline_mod_spans(cleaned)
    use_spans: list[tuple[int, int]] = []

    for m in _RS_USE_STMT_RE.finditer(cleaned):
        use_spans.append((m.start(), m.end()))
        tree = m.group("tree").strip()
        is_pub = bool(m.group("vis"))
        ekind = "re-export" if is_pub else "import"
        line, col = _line_col_at(cleaned, m.start("tree"))
        end_line, end_col = _line_col_at(cleaned, m.end())
        inline_depth = _rust_inline_depth_at(m.start("tree"), inline_spans)

        for segs, leading_colons in _expand_rust_use_tree((), tree):
            rewritten = _rewrite_rust_inline_segments(segs, inline_depth)
            if rewritten is None:
                continue
            target = _resolve_rust_segments(ctx, source_file, rewritten, leading_colons=leading_colons)
            if target is None or target == source_file:
                continue
            spec = "::".join(segs)
            edges.append(GraphEdge(
                source=source_file, target=target, line=line, column=col,
                end_line=end_line, end_column=end_col, specifier=spec, kind=ekind,
            ))

    # Out-of-line `mod foo;` declarations (including `#[path = "..."] mod foo;`)
    packages = ctx.get_rust_packages()
    all_crate_roots = frozenset(r for pkg in packages for r in pkg.crate_roots)
    mod_dir, _parent_dir = _rust_module_dirs(source_file, all_crate_roots)
    src_folder = os.path.dirname(source_file).replace("\\", "/")
    for m in _RS_MOD_DECL_RE.finditer(cleaned):
        name = m.group("name")
        attr_path = m.group("attr_path")
        line, col = _line_col_at(cleaned, m.start("name"))
        if attr_path:
            cand = _norm_rel(os.path.normpath(os.path.join(src_folder, attr_path)).replace(os.sep, "/"))
            target = cand if ctx.file_exists(cand) else None
        else:
            target = _resolve_rust_below(ctx, mod_dir, (name,))
        if target and target != source_file:
            edges.append(GraphEdge(
                source=source_file, target=target, line=line, column=col,
                end_line=line, end_column=col + len(name), specifier=f"mod {name}",
                kind="re-export" if m.group("vis") else "import",
            ))

    # `extern crate foo;`
    for m in _RS_EXTERN_CRATE_RE.finditer(cleaned):
        name = m.group("name")
        line, col = _line_col_at(cleaned, m.start("name"))
        target = _resolve_rust_segments(ctx, source_file, (name,), leading_colons=True)
        if target and target != source_file:
            edges.append(GraphEdge(
                source=source_file, target=target, line=line, column=col,
                end_line=line, end_column=col + len(name), specifier=name,
            ))

    # Inline qualified paths (`crate::infra::repo::Repo::new()`, `super::infra::init()`)
    for m in _RS_INLINE_PATH_RE.finditer(cleaned):
        if any(lo <= m.start() < hi for lo, hi in use_spans):
            continue
        raw_path = m.group(0)
        segs = tuple(s.strip().removeprefix("r#") for s in raw_path.split("::") if s.strip())
        inline_depth = _rust_inline_depth_at(m.start(), inline_spans)
        rewritten = _rewrite_rust_inline_segments(segs, inline_depth)
        if rewritten is None:
            continue
        target = _resolve_rust_segments(ctx, source_file, rewritten)
        if target and not target.startswith("pkg:") and target != source_file:
            line, col = _line_col_at(cleaned, m.start())
            edges.append(GraphEdge(
                source=source_file, target=target, line=line, column=col,
                end_line=line, end_column=col + len(raw_path), specifier="::".join(segs),
            ))

    return edges


# ---------------------------------------------------------------------------
# Language 5: C / C++ / Objective-C
# ---------------------------------------------------------------------------

_CPP_INCLUDE_RE = re.compile(
    r'^[ \t]*#[ \t]*(?:include|import)[ \t]*(?P<delim>["<])(?P<spec>[^">\n]+)[">]',
    re.MULTILINE,
)


def _resolve_cpp_include(ctx: OverlayContext, source_file: str, spec: str, is_quoted: bool) -> str:
    norm_spec = spec.replace("\\", "/").lstrip("./")
    src_dir = os.path.dirname(source_file).replace("\\", "/")

    # 1. Beside the including file (quoted only)
    if is_quoted:
        cand = _norm_rel(os.path.normpath(os.path.join(src_dir, norm_spec)).replace(os.sep, "/"))
        if not cand.startswith("..") and ctx.file_exists(cand):
            return cand

    # 2. Project include folders (CMake + common include/src + nearest package include/src)
    inc_dirs = list(ctx.get_cpp_include_dirs())
    parts = src_dir.split("/") if src_dir else []
    for idx in range(len(parts), 0, -1):
        prefix = "/".join(parts[:idx])
        for extra in (prefix, f"{prefix}/include", f"{prefix}/src"):
            if extra not in inc_dirs:
                inc_dirs.append(extra)
    for idir in inc_dirs:
        cand = _norm_rel(os.path.normpath(os.path.join(idir, norm_spec)).replace(os.sep, "/"))
        if not cand.startswith("..") and ctx.file_exists(cand):
            return cand

    # 3. Unique suffix match in known_files for quoted non-stdlib headers
    if is_quoted and norm_spec not in _C_STDLIB_HEADERS:
        suffix = "/" + norm_spec
        hits = [f for f in ctx.known_files if f == norm_spec or f.endswith(suffix)]
        if len(hits) == 1:
            return hits[0]

    return f"pkg:cpp/{norm_spec}"


def _extract_cpp_edges(ctx: OverlayContext, source_file: str, text: str) -> list[GraphEdge]:
    edges: list[GraphEdge] = []
    cleaned = strip_c_comments_preserve_lines(text, single_quote_char_literal=True)
    for m in _CPP_INCLUDE_RE.finditer(cleaned):
        spec = m.group("spec").strip()
        is_quoted = m.group("delim") == '"'
        line, col = _line_col_at(cleaned, m.start())
        target = _resolve_cpp_include(ctx, source_file, spec, is_quoted)
        if target != source_file:
            edges.append(GraphEdge(
                source=source_file, target=target, line=line, column=col,
                end_line=line, end_column=col + len(spec), specifier=spec,
            ))
    return edges


# ---------------------------------------------------------------------------
# Language 6: Java
# ---------------------------------------------------------------------------

_JAVA_IMPORT_RE = re.compile(
    r"^[ \t]*import[ \t]+(?:static[ \t]+)?(?P<spec>[A-Za-z_][A-Za-z0-9_.*]*)[ \t]*;",
    re.MULTILINE,
)


def _extract_java_edges(ctx: OverlayContext, source_file: str, text: str) -> list[GraphEdge]:
    edges: list[GraphEdge] = []
    cleaned = strip_c_comments_preserve_lines(text, single_quote_char_literal=True)
    jidx = ctx.get_java_index()
    for m in _JAVA_IMPORT_RE.finditer(cleaned):
        spec = m.group("spec")
        line, col = _line_col_at(cleaned, m.start())
        targets: list[str] = []
        if spec.endswith(".*"):
            pkg = spec[:-2]
            if pkg in jidx.pkg_to_files:
                targets = [f for f in jidx.pkg_to_files[pkg] if f != source_file]
            elif pkg in jidx.type_to_file:
                targets = [jidx.type_to_file[pkg]]
        else:
            cand = spec
            while cand:
                if cand in jidx.type_to_file:
                    targets = [jidx.type_to_file[cand]]
                    break
                cand, sep, _ = cand.rpartition(".")
                if not sep:
                    break
        if not targets:
            targets = [f"pkg:java/{spec}"]
        for target in targets:
            if target != source_file:
                edges.append(GraphEdge(
                    source=source_file, target=target, line=line, column=col,
                    end_line=line, end_column=col + len(spec), specifier=spec,
                ))
    return edges


# ---------------------------------------------------------------------------
# Language 7: C#
# ---------------------------------------------------------------------------

_CS_USING_RE = re.compile(
    r"^[ \t]*(?:global[ \t]+)?using[ \t]+(?:static[ \t]+)?(?:[A-Za-z_][A-Za-z0-9_]*[ \t]*=[ \t]*)?(?P<spec>[A-Za-z_][A-Za-z0-9_.]*)[ \t]*;",
    re.MULTILINE,
)


def _extract_csharp_edges(ctx: OverlayContext, source_file: str, text: str) -> list[GraphEdge]:
    edges: list[GraphEdge] = []
    cleaned = strip_c_comments_preserve_lines(text, single_quote_char_literal=True)
    cs_idx = ctx.get_csharp_index()
    for m in _CS_USING_RE.finditer(cleaned):
        spec = m.group("spec")
        line, col = _line_col_at(cleaned, m.start())
        targets: list[str] = []
        if spec in cs_idx.type_to_files:
            targets = [f for f in cs_idx.type_to_files[spec] if f != source_file]
        elif spec in cs_idx.ns_to_files:
            targets = [f for f in cs_idx.ns_to_files[spec] if f != source_file]
        else:
            cand = spec
            while cand:
                cand, sep, _ = cand.rpartition(".")
                if not sep:
                    break
                if cand in cs_idx.type_to_files:
                    targets = [f for f in cs_idx.type_to_files[cand] if f != source_file]
                    break
        if not targets:
            targets = [f"pkg:dotnet/{spec}"]
        for target in targets:
            edges.append(GraphEdge(
                source=source_file, target=target, line=line, column=col,
                end_line=line, end_column=col + len(spec), specifier=spec,
            ))
    return edges


# ---------------------------------------------------------------------------
# Language 8: Ruby
# ---------------------------------------------------------------------------

_RB_REQUIRE_REL_RE = re.compile(r"""^[ \t]*require_relative[ \t]*(?:\([ \t]*)?['"](?P<spec>[^'"]+)['"]""", re.MULTILINE)
_RB_REQUIRE_RE = re.compile(r"""^[ \t]*require[ \t]*(?:\([ \t]*)?['"](?P<spec>[^'"]+)['"]""", re.MULTILINE)


def _extract_ruby_edges(ctx: OverlayContext, source_file: str, text: str) -> list[GraphEdge]:
    edges: list[GraphEdge] = []
    # Strip `#` line comments simply per line
    cleaned = "\n".join(line.split("#", 1)[0] for line in text.splitlines())
    src_dir = os.path.dirname(source_file).replace("\\", "/")

    for m in _RB_REQUIRE_REL_RE.finditer(cleaned):
        spec = m.group("spec")
        line, col = _line_col_at(cleaned, m.start())
        base = _norm_rel(os.path.normpath(os.path.join(src_dir, spec)).replace(os.sep, "/"))
        cands = [base] if base.endswith(".rb") else [f"{base}.rb", base]
        target = next((c for c in cands if not c.startswith("..") and ctx.file_exists(c)), cands[0])
        if target != source_file:
            edges.append(GraphEdge(
                source=source_file, target=target, line=line, column=col,
                end_line=line, end_column=col + len(spec), specifier=spec,
            ))

    for m in _RB_REQUIRE_RE.finditer(cleaned):
        spec = m.group("spec")
        line, col = _line_col_at(cleaned, m.start())
        target: Optional[str] = None
        for prefix in ("", "lib/", "app/", "src/"):
            base = f"{prefix}{spec}"
            cands = [base] if base.endswith(".rb") else [f"{base}.rb", base]
            hit = next((c for c in cands if ctx.file_exists(c)), None)
            if hit is not None:
                target = hit
                break
        if target is None:
            target = f"pkg:rubygems/{spec.split('/', 1)[0]}"
        if target != source_file:
            edges.append(GraphEdge(
                source=source_file, target=target, line=line, column=col,
                end_line=line, end_column=col + len(spec), specifier=spec,
            ))
    return edges


# ---------------------------------------------------------------------------
# Language 9: PHP
# ---------------------------------------------------------------------------

_PHP_USE_RE = re.compile(
    r"^[ \t]*use[ \t]+(?:(?:function|const)[ \t]+)?(?P<body>[^;]+);",
    re.MULTILINE | re.DOTALL,
)
_PHP_REQ_RE = re.compile(
    r"""\b(?:require|require_once|include|include_once)\s*\(?\s*(?P<dir>__DIR__\s*\.\s*)?['"](?P<spec>[^'"]+)['"]"""
)


def _expand_php_use(body: str) -> list[str]:
    out: list[str] = []
    # Grouped use: `App\Infra\{Repo, Db as Database}`
    brace_idx = body.find("{")
    if brace_idx != -1:
        end_brace = body.rfind("}")
        if end_brace > brace_idx:
            prefix = body[:brace_idx].strip().lstrip("\\")
            if prefix and not prefix.endswith("\\"):
                prefix += "\\"
            for item in body[brace_idx + 1: end_brace].split(","):
                tok = re.split(r"\s+as\s+", item.strip(), maxsplit=1, flags=re.IGNORECASE)[0].strip().lstrip("\\")
                if tok:
                    out.append(prefix + tok)
            return out
    for item in body.split(","):
        tok = re.split(r"\s+as\s+", item.strip(), maxsplit=1, flags=re.IGNORECASE)[0].strip().lstrip("\\")
        if tok:
            out.append(tok)
    return out


def _resolve_php_class(ctx: OverlayContext, fqn: str) -> str:
    norm_fqn = fqn.lstrip("\\")
    for prefix, target_dir in ctx.get_php_psr4():
        if norm_fqn.startswith(prefix):
            rest = norm_fqn[len(prefix):].replace("\\", "/")
            cand = f"{target_dir}/{rest}.php" if target_dir else f"{rest}.php"
            if ctx.file_exists(cand):
                return cand
    rel_path = norm_fqn.replace("\\", "/")
    candidates = [
        f"{rel_path}.php",
        f"src/{rel_path}.php",
        f"app/{rel_path}.php",
    ]
    if "/" in rel_path:
        head, tail = rel_path.split("/", 1)
        candidates.append(f"{head.lower()}/{tail}.php")
        candidates.append(f"src/{tail}.php")
    for cand in candidates:
        if ctx.file_exists(cand):
            return cand
    vendor = norm_fqn.split("\\", 1)[0]
    return f"pkg:composer/{vendor}"


def _extract_php_edges(ctx: OverlayContext, source_file: str, text: str) -> list[GraphEdge]:
    edges: list[GraphEdge] = []
    cleaned = strip_c_comments_preserve_lines(text, hash_comments=True)
    src_dir = os.path.dirname(source_file).replace("\\", "/")

    for m in _PHP_USE_RE.finditer(cleaned):
        body = m.group("body")
        # Skip closure `function () use ($x)` which starts with `(`
        if body.lstrip().startswith("("):
            continue
        line, col = _line_col_at(cleaned, m.start())
        for fqn in _expand_php_use(body):
            target = _resolve_php_class(ctx, fqn)
            if target != source_file:
                edges.append(GraphEdge(
                    source=source_file, target=target, line=line, column=col,
                    end_line=line, end_column=col + len(fqn), specifier=fqn,
                ))

    for m in _PHP_REQ_RE.finditer(cleaned):
        spec = m.group("spec").lstrip("/") if m.group("dir") else m.group("spec")
        line, col = _line_col_at(cleaned, m.start())
        if m.group("dir") or spec.startswith("."):
            cand = _norm_rel(os.path.normpath(os.path.join(src_dir, spec)).replace(os.sep, "/"))
        else:
            cand = _norm_rel(spec)
        target = cand if (not cand.startswith("..") and ctx.file_exists(cand)) else f"pkg:composer/{spec}"
        if target != source_file:
            edges.append(GraphEdge(
                source=source_file, target=target, line=line, column=col,
                end_line=line, end_column=col + len(spec), specifier=spec,
            ))
    return edges


# ---------------------------------------------------------------------------
# Language 10: Dart
# ---------------------------------------------------------------------------

_DART_DIRECTIVE_RE = re.compile(
    r"""^[ \t]*(?P<kind>import|export|part)[ \t]+['"](?P<spec>[^'"]+)['"]""",
    re.MULTILINE,
)


def _resolve_dart_specifier(ctx: OverlayContext, source_file: str, spec: str) -> str:
    if spec.startswith("dart:"):
        return f"pkg:dart/{spec[5:]}"
    if spec.startswith("package:"):
        tail = spec[len("package:"):]
        pkg_name, _, rest = tail.partition("/")
        if pkg_name and rest:
            candidates = [p for p in ctx.get_dart_packages() if p.name == pkg_name]
            # Prefer owning package first
            ordered = [p for p in candidates if not p.rel_dir or source_file.startswith(p.rel_dir + "/")] + [
                p for p in candidates if p.rel_dir and not source_file.startswith(p.rel_dir + "/")
            ]
            for pkg in ordered:
                base = f"{pkg.lib_dir}/{rest}"
                for cand in (base, base + ".dart"):
                    norm = _norm_rel(os.path.normpath(cand).replace(os.sep, "/"))
                    if ctx.file_exists(norm):
                        return norm
        return f"pkg:pub/{pkg_name or tail}"

    src_dir = os.path.dirname(source_file).replace("\\", "/")
    base = _norm_rel(os.path.normpath(os.path.join(src_dir, spec)).replace(os.sep, "/"))
    for cand in (base, base + ".dart"):
        if not cand.startswith("..") and ctx.file_exists(cand):
            return cand
    return base


def _extract_dart_edges(ctx: OverlayContext, source_file: str, text: str) -> list[GraphEdge]:
    edges: list[GraphEdge] = []
    cleaned = strip_c_comments_preserve_lines(text)
    for m in _DART_DIRECTIVE_RE.finditer(cleaned):
        spec = m.group("spec")
        kind = "re-export" if m.group("kind") == "export" else "import"
        line, col = _line_col_at(cleaned, m.start())
        target = _resolve_dart_specifier(ctx, source_file, spec)
        if target != source_file:
            edges.append(GraphEdge(
                source=source_file, target=target, line=line, column=col,
                end_line=line, end_column=col + len(spec), specifier=spec, kind=kind,
            ))
    return edges


# ---------------------------------------------------------------------------
# Language 11: Pascal
# ---------------------------------------------------------------------------

_PAS_USES_RE = re.compile(r"\buses\s+(?P<body>[^;]+);", re.IGNORECASE | re.DOTALL)


def _extract_pascal_edges(ctx: OverlayContext, source_file: str, text: str) -> list[GraphEdge]:
    edges: list[GraphEdge] = []
    # Strip // comments and { ... } / (* ... *) comments preserving newlines
    cleaned = re.sub(r"\{[^}]*\}|\(\*[\s\S]*?\*\)", lambda m: re.sub(r"[^\n]", " ", m.group(0)), text)
    cleaned = strip_c_comments_preserve_lines(cleaned, single_quote_char_literal=False)
    by_stem: dict[str, str] = {}
    for rel in sorted(ctx.known_files):
        if os.path.splitext(rel)[1].lower() in _PASCAL_EXTENSIONS:
            stem = os.path.splitext(os.path.basename(rel))[0].lower()
            by_stem.setdefault(stem, rel)
    for m in _PAS_USES_RE.finditer(cleaned):
        line, col = _line_col_at(cleaned, m.start())
        for item in m.group("body").split(","):
            unit = item.strip().split()[0] if item.strip() else ""
            if not unit:
                continue
            target = by_stem.get(unit.lower(), f"pkg:pascal/{unit}")
            if target != source_file:
                edges.append(GraphEdge(
                    source=source_file, target=target, line=line, column=col,
                    end_line=line, end_column=col + len(unit), specifier=unit,
                ))
    return edges


# ---------------------------------------------------------------------------
# Public polyglot entrypoint
# ---------------------------------------------------------------------------

def extract_overlay_edges(
    root: str,
    source_file: str,
    known_files: set[str],
    ws_packages: Optional[Mapping[str, tuple[str, str]]] = None,
    *,
    context: Optional[OverlayContext] = None,
) -> list[GraphEdge]:
    """Fast pure-Python polyglot import extractor for a single file on disk (with line/col)."""
    norm_src = _norm_rel(source_file)
    full = os.path.join(root, norm_src)
    try:
        text = Path(full).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    ctx = context if context is not None else OverlayContext(
        root=os.path.abspath(root),
        known_files=known_files,
        ws_packages=ws_packages,
    )

    ext = os.path.splitext(norm_src)[1].lower()
    raw_edges: list[GraphEdge]
    if ext in _TS_EXTENSIONS:
        raw_edges = _extract_ts_edges(ctx, norm_src, text)
    elif ext in _PY_EXTENSIONS:
        raw_edges = _extract_py_edges(ctx, norm_src, text)
    elif ext == ".go":
        raw_edges = _extract_go_edges(ctx, norm_src, text)
    elif ext == ".rs":
        raw_edges = _extract_rust_edges(ctx, norm_src, text)
    elif ext in _CPP_EXTENSIONS:
        raw_edges = _extract_cpp_edges(ctx, norm_src, text)
    elif ext == ".java":
        raw_edges = _extract_java_edges(ctx, norm_src, text)
    elif ext == ".cs":
        raw_edges = _extract_csharp_edges(ctx, norm_src, text)
    elif ext in _RUBY_EXTENSIONS:
        raw_edges = _extract_ruby_edges(ctx, norm_src, text)
    elif ext == ".php":
        raw_edges = _extract_php_edges(ctx, norm_src, text)
    elif ext == ".dart":
        raw_edges = _extract_dart_edges(ctx, norm_src, text)
    elif ext in _PASCAL_EXTENSIONS:
        raw_edges = _extract_pascal_edges(ctx, norm_src, text)
    else:
        raw_edges = []

    # Deduplicate while preserving deterministic source order
    seen: set[tuple[str, str, int, str]] = set()
    deduped: list[GraphEdge] = []
    for edge in raw_edges:
        key = (edge.source, edge.target, edge.line, edge.kind)
        if key not in seen:
            seen.add(key)
            deduped.append(edge)
    return deduped


__all__ = [
    "GraphEdge",
    "OverlayContext",
    "discover_workspace_packages",
    "extract_overlay_edges",
    "strip_c_comments_preserve_lines",
]
