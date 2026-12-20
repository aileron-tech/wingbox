"""Offline polyglot undeclared dependency import detector (`RISK006`).

Compares external package imports in changed production AND test files against
the repository's declared dependency manifests:
  - Python: `pyproject.toml`, `requirements*.txt`, `setup.cfg`
  - JavaScript / TypeScript: `package.json` (+ `tsconfig.json` path aliases)
  - Rust: `Cargo.toml`
  - Go: `go.mod`

Design invariants:
  - Pure stdlib (uses `tomllib`, `ast`, `json`, `re`, `sys.stdlib_module_names`).
  - Zero false positives on:
      * standard library / Node / Bun / Rust std builtins
      * optional Python imports guarded inside `try: ... except ImportError:`
      * local workspace packages, sibling modules, or `tsconfig.json` path aliases
      * well-known PyPI distribution-to-import aliases (e.g. `pyyaml` -> `yaml`)
      * repositories without a manifest for that language (graceful no-op)
"""
from __future__ import annotations

import ast
import json
import os
import re
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

_PY_EXTS = frozenset({".py"})
_JS_EXTS = frozenset({".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"})
_RS_EXTS = frozenset({".rs"})
_GO_EXTS = frozenset({".go"})

_SKIP_WALK_DIRS = frozenset(
    {
        ".git",
        ".wingbox",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        "dist",
        "build",
        "target",
        ".next",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
    }
)

# Common PyPI package name (normalized lowercase with hyphens) -> top-level import module(s).
_PYPI_IMPORT_ALIASES: Mapping[str, tuple[str, ...]] = {
    "pyyaml": ("yaml",),
    "ruamel-yaml": ("ruamel",),
    "pillow": ("pil",),
    "beautifulsoup4": ("bs4",),
    "scikit-learn": ("sklearn",),
    "opencv-python": ("cv2",),
    "opencv-python-headless": ("cv2",),
    "python-dotenv": ("dotenv",),
    "python-dateutil": ("dateutil",),
    "pyjwt": ("jwt",),
    "pycryptodome": ("crypto",),
    "pycryptodomex": ("cryptodome",),
    "pyopenssl": ("openssl",),
    "python-multipart": ("multipart",),
    "websocket-client": ("websocket",),
    "grpcio": ("grpc",),
    "protobuf": ("google",),
    "psycopg2-binary": ("psycopg2",),
    "mysqlclient": ("mysqldb",),
    "attrs": ("attr", "attrs"),
    "msgpack-python": ("msgpack",),
    "pygithub": ("github",),
    "google-genai": ("google",),
    "google-cloud-storage": ("google",),
    "google-auth": ("google",),
    "pymupdf": ("fitz",),
    "python-jose": ("jose",),
    "python-magic": ("magic",),
    "pydantic-settings": ("pydantic_settings",),
    "typing-extensions": ("typing_extensions",),
    "pytest-cov": ("pytest",),
    "pytest-asyncio": ("pytest",),
    "pytest-xdist": ("pytest",),
    "cyclonedx-bom": ("cyclonedx",),
}

_NODE_BUILTINS = frozenset(
    {
        "assert", "async_hooks", "buffer", "child_process", "cluster", "console",
        "constants", "crypto", "dgram", "diagnostics_channel", "dns", "domain",
        "events", "fs", "http", "http2", "https", "inspector", "module", "net",
        "os", "path", "perf_hooks", "process", "punycode", "querystring",
        "readline", "repl", "sqlite", "stream", "string_decoder", "sys", "test",
        "timers", "tls", "trace_events", "tty", "url", "util", "v8", "vm",
        "wasi", "worker_threads", "zlib", "bun", "deno",
    }
)

_RUST_BUILTINS = frozenset({"std", "core", "alloc", "proc_macro", "test", "crate", "self", "super"})

_REQ_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
_JS_IMPORT_RE = re.compile(
    r"""(?:^|[;\n])\s*(?:import\s+(?:type\s+)?(?:[^'"\n;]+\s+from\s+)?|export\s+(?:type\s+)?[^'"\n;]+\s+from\s+|require\s*\(\s*)(['"])([^'"\n]+)\1""",
    re.MULTILINE,
)
_RUST_USE_RE = re.compile(r"^\s*(?:pub\s+)?(?:extern\s+crate|use)\s+([A-Za-z_][A-Za-z0-9_]*)", re.MULTILINE)
_GO_IMPORT_SINGLE_RE = re.compile(r'^\s*import\s+(?:[A-Za-z_][A-Za-z0-9_]*\s+|_\s+|\.\s+)?"([^"]+)"', re.MULTILINE)
_GO_IMPORT_BLOCK_RE = re.compile(r"^\s*import\s*\(([\s\S]*?)\)", re.MULTILINE)
_GO_QUOTED_RE = re.compile(r'"([^"]+)"')
_CARGO_DEP_KEY_RE = re.compile(r"^\s*([A-Za-z0-9_-]+)\s*=", re.MULTILINE)


@dataclass(frozen=True)
class RepoManifests:
    """Declared dependencies and local workspace packages discovered in a repository."""

    has_python_manifest: bool
    python_declared: frozenset[str]  # normalized lowercase import-module roots
    python_local_roots: frozenset[str]
    has_js_manifest: bool
    js_declared: frozenset[str]  # package names (`lodash`, `@scope/pkg`)
    js_alias_prefixes: tuple[str, ...]
    has_rust_manifest: bool
    rust_declared: frozenset[str]  # crate names with `_`
    has_go_manifest: bool
    go_modules: tuple[str, ...]  # declared module prefixes


def _norm_py_name(raw: str) -> str:
    return re.sub(r"[-_.]+", "-", raw.strip().lower())


def _expand_py_dist_to_imports(dist_name: str) -> set[str]:
    norm = _norm_py_name(dist_name)
    if not norm:
        return set()
    out = {norm.replace("-", "_"), norm.split("-", 1)[0]}
    if norm in _PYPI_IMPORT_ALIASES:
        out.update(_PYPI_IMPORT_ALIASES[norm])
    return out


def _parse_req_line(line: str) -> Optional[str]:
    cleaned = line.split("#", 1)[0].strip()
    if not cleaned or cleaned.startswith(("-", "git+", "http://", "https://", ".")):
        return None
    m = _REQ_NAME_RE.match(cleaned)
    return m.group(1) if m else None


def _collect_python_manifests(root: Path) -> tuple[bool, frozenset[str], frozenset[str]]:
    has_manifest = False
    declared: set[str] = set()
    local_roots: set[str] = {"tests", "test", "scripts", "tools", "docs", "benchmarks"}

    # Discover top-level local Python packages/modules in repo root and src/
    for base in (root, root / "src"):
        if not base.is_dir():
            continue
        try:
            for child in base.iterdir():
                if child.name.startswith("."):
                    continue
                if child.is_dir() and (
                    (child / "__init__.py").is_file()
                    or any(child.glob("*.py"))
                ):
                    local_roots.add(child.name.lower())
                elif child.is_file() and child.suffix == ".py":
                    local_roots.add(child.stem.lower())
        except OSError:
            pass

    # Also inspect immediate subdirectories of `packages/` and `scripts/` for local modules
    for sub in (root / "scripts", root / "packages"):
        if not sub.is_dir():
            continue
        try:
            for child in sub.iterdir():
                if child.is_file() and child.suffix == ".py":
                    local_roots.add(child.stem.lower())
                elif child.is_dir() and not child.name.startswith("."):
                    local_roots.add(child.name.lower().replace("-", "_"))
                    src_dir = child / "src"
                    if src_dir.is_dir():
                        for pkg_child in src_dir.iterdir():
                            if pkg_child.is_dir() and not pkg_child.name.startswith("."):
                                local_roots.add(pkg_child.name.lower())
        except OSError:
            pass

    # Parse root and nested pyproject.toml (up to depth 3)
    pyprojects: list[Path] = []
    if (root / "pyproject.toml").is_file():
        pyprojects.append(root / "pyproject.toml")
    for sub_name in ("packages", "services", "apps"):
        sub_dir = root / sub_name
        if sub_dir.is_dir():
            try:
                for p in sub_dir.glob("*/pyproject.toml"):
                    if p.is_file():
                        pyprojects.append(p)
            except OSError:
                pass

    for pp in pyprojects:
        try:
            data = tomllib.loads(pp.read_text(encoding="utf-8", errors="replace"))
        except (OSError, tomllib.TOMLDecodeError, ValueError):
            continue
        has_manifest = True
        proj = data.get("project")
        if isinstance(proj, dict):
            if isinstance(proj.get("name"), str):
                declared.update(_expand_py_dist_to_imports(proj["name"]))
            deps = proj.get("dependencies")
            if isinstance(deps, list):
                for entry in deps:
                    if isinstance(entry, str):
                        pkg = _parse_req_line(entry)
                        if pkg:
                            declared.update(_expand_py_dist_to_imports(pkg))
            opt = proj.get("optional-dependencies")
            if isinstance(opt, dict):
                for group_deps in opt.values():
                    if isinstance(group_deps, list):
                        for entry in group_deps:
                            if isinstance(entry, str):
                                pkg = _parse_req_line(entry)
                                if pkg:
                                    declared.update(_expand_py_dist_to_imports(pkg))
        dep_groups = data.get("dependency-groups")
        if isinstance(dep_groups, dict):
            for group_deps in dep_groups.values():
                if isinstance(group_deps, list):
                    for entry in group_deps:
                        if isinstance(entry, str):
                            pkg = _parse_req_line(entry)
                            if pkg:
                                declared.update(_expand_py_dist_to_imports(pkg))
        tool = data.get("tool")
        if isinstance(tool, dict):
            poetry = tool.get("poetry")
            if isinstance(poetry, dict):
                for section in (poetry.get("dependencies"), poetry.get("dev-dependencies")):
                    if isinstance(section, dict):
                        for k in section:
                            declared.update(_expand_py_dist_to_imports(str(k)))
                groups = poetry.get("group")
                if isinstance(groups, dict):
                    for grp in groups.values():
                        if isinstance(grp, dict) and isinstance(grp.get("dependencies"), dict):
                            for k in grp["dependencies"]:
                                declared.update(_expand_py_dist_to_imports(str(k)))
            uv_cfg = tool.get("uv")
            if isinstance(uv_cfg, dict) and isinstance(uv_cfg.get("dev-dependencies"), list):
                for entry in uv_cfg["dev-dependencies"]:
                    if isinstance(entry, str):
                        pkg = _parse_req_line(entry)
                        if pkg:
                            declared.update(_expand_py_dist_to_imports(pkg))

    # Parse requirements*.txt and requirements/*.txt
    req_files: list[Path] = []
    try:
        for child in root.iterdir():
            if child.is_file() and child.name.startswith("requirements") and child.suffix == ".txt":
                req_files.append(child)
        req_dir = root / "requirements"
        if req_dir.is_dir():
            for child in req_dir.glob("*.txt"):
                if child.is_file():
                    req_files.append(child)
    except OSError:
        pass

    for rf in req_files:
        try:
            text = rf.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        has_manifest = True
        for line in text.splitlines():
            pkg = _parse_req_line(line)
            if pkg:
                declared.update(_expand_py_dist_to_imports(pkg))

    return has_manifest, frozenset(declared), frozenset(local_roots)


def _collect_js_manifests(root: Path) -> tuple[bool, frozenset[str], tuple[str, ...]]:
    has_manifest = False
    declared: set[str] = set()
    aliases: set[str] = set()

    pkg_files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_WALK_DIRS]
        rel_depth = Path(dirpath).relative_to(root).parts
        if len(rel_depth) > 3:
            dirnames[:] = []
            continue
        if "package.json" in filenames:
            pkg_files.append(Path(dirpath) / "package.json")
        if "tsconfig.json" in filenames:
            ts_path = Path(dirpath) / "tsconfig.json"
            try:
                raw = ts_path.read_text(encoding="utf-8", errors="replace")
                # Strip // comments cleanly for tsconfig JSONC
                raw_no_comments = re.sub(r"//[^\n]*", "", raw)
                ts_data = json.loads(raw_no_comments)
                paths_obj = ts_data.get("compilerOptions", {}).get("paths", {})
                if isinstance(paths_obj, dict):
                    for key in paths_obj:
                        prefix = str(key).rstrip("*").rstrip("/")
                        if prefix:
                            aliases.add(prefix)
            except (OSError, ValueError, TypeError):
                pass

    for pf in pkg_files:
        try:
            data = json.loads(pf.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        has_manifest = True
        if isinstance(data.get("name"), str) and data["name"].strip():
            declared.add(data["name"].strip())
        for sec in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
            deps = data.get(sec)
            if isinstance(deps, dict):
                for k in deps:
                    declared.add(str(k))
                    # @types/foo implies `foo` ambient/runtime availability in TS
                    if str(k).startswith("@types/"):
                        declared.add(str(k)[len("@types/"):])

    return has_manifest, frozenset(declared), tuple(sorted(aliases, key=len, reverse=True))


def _collect_rust_manifests(root: Path) -> tuple[bool, frozenset[str]]:
    cargo_files: list[Path] = []
    if (root / "Cargo.toml").is_file():
        cargo_files.append(root / "Cargo.toml")
    for sub in ("crates", "packages"):
        sub_dir = root / sub
        if sub_dir.is_dir():
            try:
                cargo_files.extend(p for p in sub_dir.glob("*/Cargo.toml") if p.is_file())
            except OSError:
                pass
    if not cargo_files:
        return False, frozenset()
    declared: set[str] = set()
    for cf in cargo_files:
        try:
            data = tomllib.loads(cf.read_text(encoding="utf-8", errors="replace"))
        except (OSError, tomllib.TOMLDecodeError, ValueError):
            continue
        pkg = data.get("package")
        if isinstance(pkg, dict) and isinstance(pkg.get("name"), str):
            declared.add(pkg["name"].replace("-", "_"))
        for sec in ("dependencies", "dev-dependencies", "build-dependencies"):
            deps = data.get(sec)
            if isinstance(deps, dict):
                for k in deps:
                    declared.add(str(k).replace("-", "_"))
        ws = data.get("workspace")
        if isinstance(ws, dict) and isinstance(ws.get("dependencies"), dict):
            for k in ws["dependencies"]:
                declared.add(str(k).replace("-", "_"))
    return True, frozenset(declared)


def _collect_go_manifests(root: Path) -> tuple[bool, tuple[str, ...]]:
    gomod = root / "go.mod"
    if not gomod.is_file():
        return False, ()
    try:
        text = gomod.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False, ()
    modules: set[str] = set()
    in_require = False
    for raw in text.splitlines():
        line = raw.split("//", 1)[0].strip()
        if not line:
            continue
        if line.startswith("module "):
            modules.add(line.split()[1].strip())
        elif line.startswith("require ("):
            in_require = True
        elif in_require and line == ")":
            in_require = False
        elif in_require:
            parts = line.split()
            if parts:
                modules.add(parts[0])
        elif line.startswith("require "):
            parts = line.split()
            if len(parts) >= 2:
                modules.add(parts[1])
    return True, tuple(sorted(modules, key=len, reverse=True))


def load_repo_manifests(abs_root: str) -> RepoManifests:
    """Discover and parse all dependency manifests under `abs_root`."""
    root = Path(abs_root)
    has_py, py_decl, py_local = _collect_python_manifests(root)
    has_js, js_decl, js_aliases = _collect_js_manifests(root)
    has_rs, rs_decl = _collect_rust_manifests(root)
    has_go, go_mods = _collect_go_manifests(root)
    return RepoManifests(
        has_python_manifest=has_py,
        python_declared=py_decl,
        python_local_roots=py_local,
        has_js_manifest=has_js,
        js_declared=js_decl,
        js_alias_prefixes=js_aliases,
        has_rust_manifest=has_rs,
        rust_declared=rs_decl,
        has_go_manifest=has_go,
        go_modules=go_mods,
    )


def _python_unconditional_imports(content: str) -> list[tuple[str, int]]:
    """Extract top-level module names imported outside `try:` blocks (ignores optional fallbacks)."""
    try:
        tree = ast.parse(content)
    except SyntaxError:
        return []

    found: list[tuple[str, int]] = []

    def _visit(node: ast.AST, in_try: bool) -> None:
        if isinstance(node, ast.Try):
            # Optional `try: import foo except ImportError:` is intentionally guarded -> skip body
            for handler in node.handlers:
                for stmt in handler.body:
                    _visit(stmt, True)
            for stmt in node.orelse:
                _visit(stmt, in_try)
            for stmt in node.finalbody:
                _visit(stmt, in_try)
            return
        if isinstance(node, ast.If):
            # Skip `if TYPE_CHECKING:` blocks
            test_src = ast.unparse(node.test) if hasattr(ast, "unparse") else ""
            if "TYPE_CHECKING" in test_src:
                return
        if not in_try:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    if top:
                        found.append((top, getattr(node, "lineno", 1)))
                return
            if isinstance(node, ast.ImportFrom):
                if node.level == 0 and node.module:
                    top = node.module.split(".", 1)[0]
                    if top:
                        found.append((top, getattr(node, "lineno", 1)))
                return
        for child in ast.iter_child_nodes(node):
            _visit(child, in_try)

    _visit(tree, False)
    return found


def _js_external_pkg(spec: str) -> Optional[str]:
    s = spec.strip()
    if not s or s.startswith((".", "/", "#", "~", "http:", "https:", "data:", "virtual:", "node:", "bun:")):
        return None
    if s.startswith("@"):
        parts = s.split("/")
        if len(parts) < 2:
            return None
        return f"{parts[0]}/{parts[1]}"
    return s.split("/", 1)[0]


def _scan_manifest_file(
    abs_root: str,
    rel: str,
    ext: str,
    content: str,
    m: RepoManifests,
    py_stdlib: frozenset[str],
) -> list[list[Any]]:
    """Pure single-file RISK006 scanner returning JSON-serializable rows."""
    file_rows: list[list[Any]] = []
    abs_path = os.path.join(abs_root, rel)

    if ext in _PY_EXTS and m.has_python_manifest:
        seen_pkgs: set[str] = set()
        for mod_name, line_no in _python_unconditional_imports(content):
            low = mod_name.lower()
            if low in seen_pkgs or low in py_stdlib or low in m.python_local_roots or low in m.python_declared:
                continue
            parent_dir = os.path.dirname(abs_path)
            if (
                os.path.isfile(os.path.join(parent_dir, f"{mod_name}.py"))
                or os.path.isdir(os.path.join(parent_dir, mod_name))
            ):
                continue
            seen_pkgs.add(low)
            msg = (
                f"Undeclared Python dependency '{mod_name}' imported in '{rel}' is not listed "
                f"in pyproject.toml or requirements*.txt (will fail with ModuleNotFoundError in clean CI)."
            )
            hint = (
                f"Declare '{mod_name}' in pyproject.toml / requirements.txt or replace it with "
                f"a Python standard-library equivalent (e.g. unittest instead of pytest)."
            )
            file_rows.append(["python", mod_name, line_no, msg, hint])
    elif ext in _JS_EXTS and m.has_js_manifest:
        seen_pkgs = set()
        scrubbed = re.sub(r"//[^\n]*|/\*[\s\S]*?\*/", lambda mt: "\n" * mt.group(0).count("\n"), content)
        for match in _JS_IMPORT_RE.finditer(scrubbed):
            spec = match.group(2)
            if any(spec == p or spec.startswith(p + "/") for p in m.js_alias_prefixes):
                continue
            pkg = _js_external_pkg(spec)
            if not pkg or pkg in seen_pkgs or pkg in _NODE_BUILTINS or pkg in m.js_declared:
                continue
            seen_pkgs.add(pkg)
            line_no = scrubbed.count("\n", 0, match.start()) + 1
            msg = f"Undeclared JS/TS dependency '{pkg}' imported in '{rel}' is not listed in package.json."
            hint = f"Add '{pkg}' to package.json dependencies/devDependencies or remove the unused import."
            file_rows.append(["npm", pkg, line_no, msg, hint])
    elif ext in _RS_EXTS and m.has_rust_manifest:
        seen_pkgs = set()
        for match in _RUST_USE_RE.finditer(content):
            crate = match.group(1)
            if crate in seen_pkgs or crate in _RUST_BUILTINS or crate in m.rust_declared:
                continue
            seen_pkgs.add(crate)
            line_no = content.count("\n", 0, match.start()) + 1
            msg = f"Undeclared Rust crate '{crate}' imported in '{rel}' is not listed in Cargo.toml."
            hint = f"Add '{crate}' to Cargo.toml [dependencies] or [dev-dependencies]."
            file_rows.append(["cargo", crate, line_no, msg, hint])
    elif ext in _GO_EXTS and m.has_go_manifest:
        seen_pkgs = set()
        specs: list[tuple[str, int]] = []
        for match in _GO_IMPORT_SINGLE_RE.finditer(content):
            specs.append((match.group(1), content.count("\n", 0, match.start()) + 1))
        for block in _GO_IMPORT_BLOCK_RE.finditer(content):
            base_line = content.count("\n", 0, block.start(1)) + 1
            for q in _GO_QUOTED_RE.finditer(block.group(1)):
                specs.append((q.group(1), base_line + block.group(1).count("\n", 0, q.start())))
        for imp_path, line_no in specs:
            first_seg = imp_path.split("/", 1)[0]
            if "." not in first_seg:
                continue
            if any(imp_path == mod or imp_path.startswith(mod + "/") for mod in m.go_modules):
                continue
            if imp_path in seen_pkgs:
                continue
            seen_pkgs.add(imp_path)
            msg = f"Undeclared Go module '{imp_path}' imported in '{rel}' is not listed in go.mod."
            hint = f"Run `go get {imp_path}` and commit the updated go.mod / go.sum."
            file_rows.append(["go", imp_path, line_no, msg, hint])
    return file_rows


def _risk006_batch_worker(
    args: tuple[str, list[tuple[str, str]], RepoManifests, frozenset[str]],
) -> list[tuple[str, list[list[Any]]]]:
    abs_root, items, m, py_stdlib = args
    out: list[tuple[str, list[list[Any]]]] = []
    for rel, ext in items:
        abs_path = os.path.join(abs_root, rel)
        try:
            content = Path(abs_path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rows = _scan_manifest_file(abs_root, rel, ext, content, m, py_stdlib) if content else []
        out.append((rel, rows))
    return out


def evaluate_undeclared_dependency_rules(
    *,
    abs_root: str,
    candidate_files: Sequence[str],
    manifests: Optional[RepoManifests],
    make_fingerprint: Callable[..., str],
    finding_cls: type[Any],
    text_cache: Optional[dict[str, Optional[str]]] = None,
    gate_cache: Optional[Any] = None,
    jobs: int = 1,
) -> list[Any]:
    """Emit `RISK006` for external package imports missing from the repository's manifests."""
    if not candidate_files:
        return []
    m = manifests if manifests is not None else load_repo_manifests(abs_root)
    if not (m.has_python_manifest or m.has_js_manifest or m.has_rust_manifest or m.has_go_manifest):
        return []

    py_stdlib = frozenset(name.lower() for name in getattr(sys, "stdlib_module_names", ())) | {
        "__future__",
        "builtins",
        "pkg_resources",
    }
    cache = text_cache if text_cache is not None else {}

    use_md_cache = gate_cache is not None and gate_cache.enabled
    manifest_sig = ""
    if use_md_cache:
        import hashlib
        sig_payload = json.dumps(
            {
                "py_ver": list(sys.version_info[:2]),
                "py": [m.has_python_manifest, sorted(m.python_declared), sorted(m.python_local_roots)],
                "js": [m.has_js_manifest, sorted(m.js_declared), sorted(m.js_alias_prefixes)],
                "rs": [m.has_rust_manifest, sorted(m.rust_declared)],
                "go": [m.has_go_manifest, sorted(m.go_modules)],
            },
            separators=(",", ":"),
        ).encode("utf-8")
        manifest_sig = f"risk006:{hashlib.sha256(sig_payload).hexdigest()[:12]}"

    py_dir_sig_cache: dict[str, str] = {}

    def _section_key_for(rel_path: str, file_ext: str) -> str:
        if not use_md_cache or file_ext not in _PY_EXTS:
            return manifest_sig
        parent_dir = os.path.dirname(os.path.join(abs_root, rel_path))
        dsig = py_dir_sig_cache.get(parent_dir)
        if dsig is None:
            import hashlib
            sibs: list[str] = []
            try:
                with os.scandir(parent_dir) as it:
                    for ent in it:
                        name = ent.name
                        if name.endswith(".py"):
                            sibs.append(name)
                        else:
                            try:
                                if ent.is_dir():
                                    sibs.append(name + "/")
                            except OSError:
                                pass
            except OSError:
                pass
            sibs.sort()
            dsig = hashlib.sha256("\0".join(sibs).encode("utf-8", errors="replace")).hexdigest()[:8]
            py_dir_sig_cache[parent_dir] = dsig
        return f"{manifest_sig}:{dsig}"

    rows_by_rel: dict[str, list[list[Any]]] = {}
    uncached: list[tuple[str, str]] = []
    sha_by_rel: dict[str, Optional[str]] = {}
    sec_key_by_rel: dict[str, str] = {}
    ordered_rels: list[str] = []

    for rel in sorted(set(candidate_files)):
        ext = os.path.splitext(rel)[1].lower()
        if not (
            (ext in _PY_EXTS and m.has_python_manifest)
            or (ext in _JS_EXTS and m.has_js_manifest)
            or (ext in _RS_EXTS and m.has_rust_manifest)
            or (ext in _GO_EXTS and m.has_go_manifest)
        ):
            continue
        ordered_rels.append(rel)
        if use_md_cache:
            sha = gate_cache.file_sha256(rel)
            if sha is None:
                continue
            sha_by_rel[rel] = sha
            sec_key = _section_key_for(rel, ext)
            sec_key_by_rel[rel] = sec_key
            cached_rows = gate_cache.get_section(rel, sha, sec_key)
            if isinstance(cached_rows, list):
                rows_by_rel[rel] = cached_rows
                continue
        uncached.append((rel, ext))

    if uncached:
        ran_parallel = False
        if jobs > 1 and len(uncached) >= 64:
            try:
                try:
                    from . import gate_cache as _gc_md
                except ImportError:
                    import gate_cache as _gc_md  # type: ignore[no-redef]
                chunk_count = min(len(uncached), jobs * 2)
                chunk_size = max(1, (len(uncached) + chunk_count - 1) // chunk_count)
                batches = [
                    (abs_root, uncached[i : i + chunk_size], m, py_stdlib)
                    for i in range(0, len(uncached), chunk_size)
                ]
                mapped_r6 = (
                    gate_cache.map_batches(_risk006_batch_worker, batches, jobs)
                    if gate_cache is not None and hasattr(gate_cache, "map_batches")
                    else None
                )
                if mapped_r6 is None:
                    with _gc_md.make_process_pool(jobs) as pool:
                        mapped_r6 = list(pool.map(_risk006_batch_worker, batches))
                for batch_res in mapped_r6:
                    for rel, file_rows in batch_res:
                        rows_by_rel[rel] = file_rows
                        if use_md_cache and sha_by_rel.get(rel):
                            gate_cache.put_section(rel, sha_by_rel[rel], sec_key_by_rel.get(rel, manifest_sig), file_rows)
                ran_parallel = True
            except (OSError, RuntimeError, PermissionError):
                ran_parallel = False

        if not ran_parallel:
            for rel, ext in uncached:
                abs_path = os.path.join(abs_root, rel)
                if not os.path.isfile(abs_path):
                    continue
                if rel in cache:
                    content = cache[rel]
                else:
                    try:
                        content = Path(abs_path).read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        content = None
                    cache[rel] = content
                file_rows = _scan_manifest_file(abs_root, rel, ext, content, m, py_stdlib) if content else []
                rows_by_rel[rel] = file_rows
                if use_md_cache and sha_by_rel.get(rel):
                    gate_cache.put_section(rel, sha_by_rel[rel], sec_key_by_rel.get(rel, manifest_sig), file_rows)

    findings: list[Any] = []
    for rel in ordered_rels:
        for row in rows_by_rel.get(rel, ()):
            eco, pkg, line_no, msg, hint = row
            findings.append(
                finding_cls(
                    rule_id="RISK006",
                    family="risk",
                    severity="warning",
                    file=rel,
                    line=int(line_no),
                    end_line=int(line_no),
                    symbol=pkg,
                    message=msg,
                    hint=hint,
                    fingerprint=make_fingerprint("RISK006", "risk", rel, pkg),
                    metadata={"package": pkg, "ecosystem": eco},
                )
            )
    return findings
