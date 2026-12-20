"""Native type-checker adapter for the opt-in `types` gate family (`TYPE001`-`TYPE003`).

`wingbox gate --checks types` and `wingbox watch --checks types` run the fast native checker the project already
uses, parse its diagnostics and hand them to the gate engine as ordinary findings:

- TypeScript: `tsgo --noEmit` (preferred), else `tsc --noEmit`, once per directory that holds a `tsconfig.json`;
- Python: `pyright --outputjson` (preferred), else `mypy`;
- Rust: `cargo check --message-format=json --offline --locked`;
- Go: `go vet ./...`.

Guarantees, in the order a reviewer asks about them:

- Nothing is downloaded. Every checker is started in its offline mode (`--offline`, `GOPROXY=off`,
  `GOTOOLCHAIN=local`, `RUSTUP_AUTO_INSTALL=0`).
- Nothing is written into the project. TypeScript runs with `--noEmit --composite false --incremental false
  --emitDeclarationOnly false` (so no `.tsbuildinfo`), mypy keeps its cache and cargo its target folder under
  `.wingbox/cache.types/`, `--locked` stops cargo from writing `Cargo.lock`, pyright and `go vet` write nothing in
  the project.
- The checker is a program of the machine, never of the repository: it is looked up on `PATH` only (entries that are
  relative or lie inside the project are dropped). A checker that can run code the repository holds (a
  `node_modules/.bin` binary, `cargo check` with its build scripts and procedural macros, mypy with `plugins`) runs
  only when the person who starts Wingbox allows it with `WINGBOX_TYPES_TRUST_PROJECT=1`. A repository cannot allow
  it for itself: the variable is read from the environment, not from `.wingbox/config.yaml`.
- Every run has a time limit (`types.timeout`, default 180 s for the whole family); a checker that is still running
  then is killed with its whole process group and reported as `TYPE003`, never as a pass.

Pure parsing lives in `parse_*`; processes are started by `run_process` alone. Standard library and `portable` only.
"""
from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import signal
import subprocess
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional, Sequence

if __package__:
    from . import portable as _portable
else:
    import portable as _portable  # type: ignore[no-redef]

TYPES_FAMILY = "types"
TRUST_ENV = "WINGBOX_TYPES_TRUST_PROJECT"
CACHE_FOLDER = ".wingbox/cache.types"

TYPE_RULE_CATALOG: dict[str, dict[str, str]] = {
    "TYPE001": {
        "family": TYPES_FAMILY,
        "severity": "error",
        "title": "Type error",
        "description": "The project's native type checker (tsgo, tsc, pyright, mypy, cargo check, go vet) reports an error.",
    },
    "TYPE002": {
        "family": TYPES_FAMILY,
        "severity": "warning",
        "title": "Type checker warning",
        "description": "The project's native type checker reports a warning (compiler lint, pyright warning).",
    },
    "TYPE003": {
        "family": TYPES_FAMILY,
        "severity": "warning",
        "title": "Type check did not run to completion",
        "description": (
            "No checker is installed or allowed for a detected project, or the checker timed out, crashed or "
            "could not run offline: the result for that project is unknown, not clean."
        ),
    },
}

DEFAULT_TIMEOUT_SECONDS = 180.0
MAX_TIMEOUT_SECONDS = 1800.0
DEFAULT_MAX_FINDINGS = 500
DEFAULT_MAX_PROJECTS = 8
_MAX_MESSAGE_CHARS = 600
_TAIL_CHARS = 400

LANGUAGES: tuple[str, ...] = ("typescript", "python", "rust", "go")
DEFAULT_CHECKERS: dict[str, tuple[str, ...]] = {
    "typescript": ("tsgo", "tsc"),
    "python": ("pyright", "mypy"),
    "rust": ("cargo",),
    "go": ("go-vet",),
}
_CHECKER_LANGUAGE: dict[str, str] = {
    name: language for language, names in DEFAULT_CHECKERS.items() for name in names
}
_EXECUTABLE: dict[str, str] = {
    "tsgo": "tsgo", "tsc": "tsc", "pyright": "pyright", "mypy": "mypy", "cargo": "cargo", "go-vet": "go",
}
# Files whose content decides a language's diagnostics: the key of the cache is made of them.
_RELEVANT_SUFFIXES: dict[str, tuple[str, ...]] = {
    "typescript": (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs", ".json"),
    "python": (".py", ".pyi", ".toml", ".cfg", ".ini"),
    "rust": (".rs", ".toml"),
    "go": (".go",),
}
_RELEVANT_NAMES: dict[str, frozenset[str]] = {
    "typescript": frozenset(),
    "python": frozenset({"pyrightconfig.json"}),
    "rust": frozenset({"Cargo.lock", "rust-toolchain"}),
    "go": frozenset({"go.mod", "go.sum", "go.work", "go.work.sum"}),
}
# Installed dependencies live outside the content tree: their install stamps are part of the cache key.
_ENVIRONMENT_STAMPS: dict[str, tuple[str, ...]] = {
    "typescript": ("node_modules/.package-lock.json", "node_modules/.yarn-state.yml", "node_modules/.modules.yaml"),
    "python": (),
    "rust": (),
    "go": (),
}
_MYPY_CONFIG_FILES = ("mypy.ini", ".mypy.ini", "setup.cfg", "pyproject.toml")
_MYPY_PLUGINS_RE = re.compile(r"^\s*plugins\s*=", re.MULTILINE)


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TypeDiagnostic:
    """One compiler diagnostic, located in a file of the repository (1-based line and column)."""

    file: str
    line: int
    column: int
    end_line: int
    end_column: int  # 0 when the checker gives no end position
    severity: str  # "error" | "warning"
    code: str
    message: str
    checker: str

    def to_row(self) -> list[Any]:
        return [self.file, self.line, self.column, self.end_line, self.end_column, self.severity, self.code,
                self.message, self.checker]

    @classmethod
    def from_row(cls, row: Sequence[Any]) -> "TypeDiagnostic":
        return cls(str(row[0]), int(row[1]), int(row[2]), int(row[3]), int(row[4]), str(row[5]), str(row[6]),
                   str(row[7]), str(row[8]))


@dataclass(frozen=True)
class ProjectUnit:
    """One project a checker runs for: a language and the folder (relative to the root, "" for the root)."""

    language: str
    directory: str
    marker: str  # repository-relative file that names the project ("" when none)

    @property
    def unit_id(self) -> str:
        return f"{self.language}:{self.directory or '.'}"


@dataclass(frozen=True)
class TypesConfig:
    """The `types:` section of `.wingbox/config.yaml`; every field has a default."""

    enabled: bool = False
    timeout: float = DEFAULT_TIMEOUT_SECONDS
    max_findings: int = DEFAULT_MAX_FINDINGS
    max_projects: int = DEFAULT_MAX_PROJECTS
    checkers: Mapping[str, tuple[str, ...]] = field(default_factory=lambda: dict(DEFAULT_CHECKERS))
    problems: tuple[str, ...] = ()  # entries of the section that were ignored, each with the reason

    def digest_payload(self) -> dict[str, Any]:
        return {
            "timeout": self.timeout, "max_findings": self.max_findings, "max_projects": self.max_projects,
            "checkers": {k: list(v) for k, v in sorted(self.checkers.items())},
        }


@dataclass(frozen=True)
class UnitResult:
    """What happened for one project: `status` is ok | unavailable | untrusted | failed | timeout."""

    unit: ProjectUnit
    checker: str
    status: str
    note: str
    diagnostics: tuple[TypeDiagnostic, ...] = ()
    command: str = ""
    cached: bool = False


@dataclass(frozen=True)
class ProcessOutput:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False
    error: str = ""


@dataclass(frozen=True)
class ParsedOutput:
    diagnostics: tuple[TypeDiagnostic, ...]
    problem: str = ""  # non-empty: the run did not produce a usable answer
    benign: bool = False  # a non-zero exit is expected: the checker found nothing to check


Runner = Callable[[Sequence[str], str, Mapping[str, str], float], ProcessOutput]


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

def parse_types_config(raw: Any) -> TypesConfig:
    """Read the `types:` mapping; a value of the wrong type falls back to the default for that key."""
    if not isinstance(raw, Mapping):
        return TypesConfig()
    enabled = raw.get("enabled") is True
    timeout = DEFAULT_TIMEOUT_SECONDS
    raw_timeout = raw.get("timeout")
    if isinstance(raw_timeout, (int, float)) and not isinstance(raw_timeout, bool) and raw_timeout > 0:
        timeout = min(float(raw_timeout), MAX_TIMEOUT_SECONDS)
    max_findings = raw.get("max_findings")
    if not (isinstance(max_findings, int) and not isinstance(max_findings, bool) and max_findings >= 1):
        max_findings = DEFAULT_MAX_FINDINGS
    max_projects = raw.get("max_projects")
    if not (isinstance(max_projects, int) and not isinstance(max_projects, bool) and max_projects >= 1):
        max_projects = DEFAULT_MAX_PROJECTS
    checkers = dict(DEFAULT_CHECKERS)
    problems: list[str] = []
    for language in LANGUAGES:
        if language not in raw:
            continue
        value = raw[language]
        if value is False or (isinstance(value, str) and value.strip().lower() in ("off", "false", "none")):
            checkers[language] = ()
            continue
        names = [value] if isinstance(value, str) else list(value) if isinstance(value, list) else []
        picked: list[str] = []
        for name in names:
            key = name.strip().lower() if isinstance(name, str) else ""
            if _CHECKER_LANGUAGE.get(key) == language:
                if key not in picked:
                    picked.append(key)
            else:
                problems.append(
                    f"types.{language}: {name!r} is not a {language} checker (known: {', '.join(DEFAULT_CHECKERS[language])}, off)"
                )
        if picked:
            checkers[language] = tuple(picked)
    return TypesConfig(
        enabled=enabled, timeout=timeout, max_findings=int(max_findings), max_projects=int(max_projects),
        checkers=checkers, problems=tuple(problems),
    )


def project_code_trusted(environ: Optional[Mapping[str, str]] = None) -> bool:
    env = os.environ if environ is None else environ
    return str(env.get(TRUST_ENV, "")).strip().lower() in ("1", "true", "yes")


# ---------------------------------------------------------------------------
# Project detection
# ---------------------------------------------------------------------------

def _in_ignored_tree(rel: str) -> bool:
    parts = rel.split("/")
    return any(p in ("node_modules", ".wingbox", ".git") for p in parts[:-1])


def detect_units(files: Sequence[str], config: TypesConfig) -> tuple[ProjectUnit, ...]:
    """Projects found in the repository file list (repository-relative, `/`-separated).

    TypeScript: one per folder with a `tsconfig.json`; Python: the root, when a `.py`/`.pyi` file exists; Rust: the
    shallowest `Cargo.toml` folders (a workspace member is checked through its workspace); Go: one per `go.mod`.
    At most `max_projects` TypeScript projects are kept, shallowest first.
    """
    present = {f for f in files if not _in_ignored_tree(f)}
    units: list[ProjectUnit] = []

    if config.checkers.get("typescript"):
        ts = sorted(
            (posixpath.dirname(f) for f in present if posixpath.basename(f) == "tsconfig.json"),
            key=lambda d: (d.count("/") + (1 if d else 0), d),
        )
        for directory in ts[: config.max_projects]:
            units.append(ProjectUnit("typescript", directory, posixpath.join(directory, "tsconfig.json")))

    if config.checkers.get("python") and any(f.endswith((".py", ".pyi")) for f in present):
        marker = next((m for m in ("pyrightconfig.json", "pyproject.toml", "mypy.ini", "setup.cfg") if m in present), "")
        units.append(ProjectUnit("python", "", marker))

    if config.checkers.get("rust"):
        cargo_dirs = sorted({posixpath.dirname(f) for f in present if posixpath.basename(f) == "Cargo.toml"},
                            key=lambda d: (d.count("/"), d))
        kept: list[str] = []
        for directory in cargo_dirs:
            if not any(k == "" or directory == k or directory.startswith(k + "/") for k in kept):
                kept.append(directory)
        for directory in kept:
            units.append(ProjectUnit("rust", directory, posixpath.join(directory, "Cargo.toml")))

    if config.checkers.get("go"):
        for directory in sorted({posixpath.dirname(f) for f in present if posixpath.basename(f) == "go.mod"}):
            units.append(ProjectUnit("go", directory, posixpath.join(directory, "go.mod")))
    return tuple(units)


# ---------------------------------------------------------------------------
# Checker lookup (a program of the machine, never of the repository)
# ---------------------------------------------------------------------------

def _is_inside(path: str, root: str) -> bool:
    real, real_root = os.path.realpath(path), os.path.realpath(root)
    return real == real_root or real.startswith(real_root + os.sep)


def trusted_path_entries(root: str, path_value: Optional[str] = None) -> list[str]:
    """`PATH` without empty and relative entries and without folders inside the project."""
    value = os.environ.get("PATH", "") if path_value is None else path_value
    entries: list[str] = []
    for entry in value.split(os.pathsep):
        if not entry or not os.path.isabs(entry) or _is_inside(entry, root):
            continue
        entries.append(entry)
    return entries


def _candidate_names(name: str) -> list[str]:
    if os.name != "nt":
        return [name]
    exts = [e for e in os.environ.get("PATHEXT", ".EXE;.CMD;.BAT").split(";") if e]
    return [name + e.lower() for e in exts] + [name]


def _executable_file(path: str) -> bool:
    return os.path.isfile(path) and os.access(path, os.X_OK)


def find_on_path(name: str, root: str, path_value: Optional[str] = None) -> Optional[str]:
    for entry in trusted_path_entries(root, path_value):
        for candidate in _candidate_names(name):
            full = os.path.join(entry, candidate)
            if _executable_file(full):
                return full
    return None


def find_project_binary(name: str, unit_dir: str, root: str) -> Optional[str]:
    """`node_modules/.bin/<name>` from the project folder up to the root: a program the repository's install put there."""
    current = os.path.abspath(unit_dir)
    stop = os.path.abspath(root)
    while True:
        for candidate in _candidate_names(name):
            full = os.path.join(current, "node_modules", ".bin", candidate)
            if _executable_file(full):
                return full
        if current == stop or os.path.dirname(current) == current:
            return None
        current = os.path.dirname(current)


@dataclass(frozen=True)
class CheckerChoice:
    name: str
    executable: str
    runs_project_code: bool


def mypy_config_loads_plugins(unit_dir: str) -> bool:
    for name in _MYPY_CONFIG_FILES:
        try:
            text = _portable.read_text(os.path.join(unit_dir, name))
        except OSError:
            continue
        if text and _MYPY_PLUGINS_RE.search(text):
            return True
    return False


def select_checker(
    unit: ProjectUnit,
    config: TypesConfig,
    root: str,
    *,
    trusted: bool,
    path_value: Optional[str] = None,
) -> tuple[Optional[CheckerChoice], str, str]:
    """`(choice, status, note)`: the checker to run, or why there is none (`unavailable` or `untrusted`)."""
    unit_dir = os.path.join(root, unit.directory) if unit.directory else root
    wanted = config.checkers.get(unit.language, ())
    skipped_untrusted: list[str] = []
    for name in wanted:
        if name == "cargo":
            found = find_on_path("cargo", root, path_value)
            if found is None:
                continue
            if not trusted:
                skipped_untrusted.append("cargo check runs the build scripts and procedural macros of the project")
                continue
            return CheckerChoice(name, found, True), "ok", ""
        if name == "mypy" and mypy_config_loads_plugins(unit_dir):
            found = find_on_path("mypy", root, path_value)
            if found is None:
                continue
            if not trusted:
                skipped_untrusted.append("the mypy configuration loads plugins, which are code of the project")
                continue
            return CheckerChoice(name, found, True), "ok", ""
        executable = _EXECUTABLE[name]
        if trusted and unit.language == "typescript":
            local = find_project_binary(executable, unit_dir, root)
            if local is not None:
                return CheckerChoice(name, local, True), "ok", ""
        found = find_on_path(executable, root, path_value)
        if found is not None:
            return CheckerChoice(name, found, False), "ok", ""
        if unit.language == "typescript" and not trusted and find_project_binary(executable, unit_dir, root):
            skipped_untrusted.append(f"{executable} is installed only in the project's node_modules/.bin")
    if skipped_untrusted:
        return None, "untrusted", (
            "; ".join(skipped_untrusted) + f". Set {TRUST_ENV}=1 in the environment that starts Wingbox to allow it."
        )
    if not wanted:
        return None, "unavailable", f"the {unit.language} checker is switched off in .wingbox/config.yaml"
    return None, "unavailable", (
        f"no {unit.language} checker found on PATH (looked for: {', '.join(_EXECUTABLE[n] for n in wanted)})"
    )


# ---------------------------------------------------------------------------
# Command lines and environment
# ---------------------------------------------------------------------------

def build_command(choice: CheckerChoice, unit: ProjectUnit, cache_dir: Optional[str]) -> Optional[list[str]]:
    """The argument list of one run (the program is `choice.executable`); None when it needs a cache folder."""
    name = choice.name
    if name in ("tsgo", "tsc"):
        return [choice.executable, "--noEmit", "-p", "tsconfig.json", "--pretty", "false", "--composite", "false",
                "--incremental", "false", "--emitDeclarationOnly", "false"]
    if name == "pyright":
        return [choice.executable, "--outputjson"]
    if name == "mypy":
        if cache_dir is None:
            return None
        return [choice.executable, "--show-column-numbers", "--show-error-codes", "--no-error-summary",
                "--no-color-output", "--no-pretty", "--cache-dir", os.path.join(cache_dir, "mypy"), "."]
    if name == "cargo":
        if cache_dir is None:
            return None
        return [choice.executable, "check", "--message-format=json", "--offline", "--locked"]
    if name == "go-vet":
        return [choice.executable, "vet", "./..."]
    return None


def build_environment(choice: CheckerChoice, unit: ProjectUnit, cache_dir: Optional[str],
                      base: Optional[Mapping[str, str]] = None) -> dict[str, str]:
    env = dict(os.environ if base is None else base)
    env.update({"NO_COLOR": "1", "FORCE_COLOR": "0", "TERM": "dumb"})
    if choice.name == "cargo":
        env.update({"CARGO_NET_OFFLINE": "true", "CARGO_TERM_COLOR": "never", "RUSTUP_AUTO_INSTALL": "0"})
        if cache_dir is not None:
            env["CARGO_TARGET_DIR"] = os.path.join(cache_dir, "cargo-target")
    elif choice.name == "go-vet":
        env.update({"GOPROXY": "off", "GOTOOLCHAIN": "local", "GOFLAGS": "-mod=readonly", "GOSUMDB": "off",
                    "GOTELEMETRY": "off"})
    return env


def display_command(choice: CheckerChoice, command: Sequence[str]) -> str:
    return " ".join([os.path.basename(choice.executable), *command[1:]])


def cache_directory(root: str) -> Optional[str]:
    """`.wingbox/cache.types` (created), or None when `.wingbox` or the folder is a symbolic link."""
    path = os.path.join(root, *CACHE_FOLDER.split("/"))
    try:
        _portable.make_folder(path)
    except OSError:
        return None
    return path


# ---------------------------------------------------------------------------
# Process execution with a hard time limit
# ---------------------------------------------------------------------------

def _kill_process_tree(process: "subprocess.Popen[bytes]") -> None:
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], capture_output=True, timeout=10,
                           check=False)
        else:
            os.killpg(process.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        process.kill()
    except OSError:
        pass


def run_process(argv: Sequence[str], cwd: str, env: Mapping[str, str], timeout: float) -> ProcessOutput:
    """Run argv with output captured; after `timeout` seconds the process and its children are killed."""
    options: dict[str, Any] = dict(_portable.hidden_process_options())
    if os.name != "nt":
        options["start_new_session"] = True
    try:
        process = subprocess.Popen(
            list(argv), cwd=cwd, env=dict(env), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, **options,
        )
    except OSError as exc:
        return ProcessOutput(-1, "", "", error=f"could not start {os.path.basename(argv[0])}: {exc}")
    timed_out = False
    try:
        out, err = process.communicate(timeout=max(timeout, 0.1))
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_process_tree(process)
        try:
            out, err = process.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            out, err = b"", b""
    return ProcessOutput(
        process.returncode if process.returncode is not None else -1,
        (out or b"").decode("utf-8", errors="replace"),
        (err or b"").decode("utf-8", errors="replace"),
        timed_out=timed_out,
    )


# ---------------------------------------------------------------------------
# Output parsers (pure)
# ---------------------------------------------------------------------------

def _tail(text: str) -> str:
    flat = " ".join(text.split())
    return flat[-_TAIL_CHARS:]


def _clip(message: str) -> str:
    flat = " ".join(message.split())
    return flat if len(flat) <= _MAX_MESSAGE_CHARS else flat[: _MAX_MESSAGE_CHARS - 3] + "..."


def normalize_path(path: str, unit_dir: str, root: str) -> Optional[str]:
    """Repository-relative `/` path of a diagnostic's file; None outside the repository or under node_modules."""
    raw = path.strip().strip('"')
    if not raw:
        return None
    raw = raw.replace("\\", "/") if os.name == "nt" else raw
    if os.path.isabs(raw) or re.match(r"^[A-Za-z]:/", raw):
        rel = _portable.relative_posix(raw, root)
        if rel is None:
            return None
    else:
        rel = posixpath.normpath(posixpath.join(unit_dir, raw)) if unit_dir else posixpath.normpath(raw)
    if rel.startswith("../") or rel in ("", ".", "..") or "node_modules/" in f"/{rel}":
        return None
    return rel


_TSC_RE = re.compile(
    r"^(?P<file>.+?)\((?P<line>\d+),(?P<col>\d+)\): (?P<sev>error|warning) (?P<code>TS\d+): (?P<msg>.*)$"
)
_TSC_GLOBAL_RE = re.compile(r"^(?P<sev>error|warning) (?P<code>TS\d+): (?P<msg>.*)$")
_TSC_NOTHING_TO_CHECK = frozenset({"TS18002", "TS18003"})


def parse_tsc(text: str, unit_dir: str, root: str, checker: str) -> ParsedOutput:
    diags: list[TypeDiagnostic] = []
    problems: list[str] = []
    nothing_to_check = False
    current: Optional[dict[str, Any]] = None

    def flush() -> None:
        nonlocal current
        if current is None:
            return
        rel = normalize_path(current["file"], unit_dir, root)
        if rel is not None:
            diags.append(TypeDiagnostic(rel, current["line"], current["col"], current["line"], 0,
                                        current["sev"], current["code"], _clip(" ".join(current["msg"])), checker))
        current = None

    for raw_line in text.splitlines():
        match = _TSC_RE.match(raw_line)
        if match:
            flush()
            current = {"file": match["file"], "line": int(match["line"]), "col": int(match["col"]),
                       "sev": match["sev"], "code": match["code"], "msg": [match["msg"]]}
            continue
        if raw_line[:1] in (" ", "\t") and current is not None:
            current["msg"].append(raw_line.strip())
            continue
        flush()
        glob = _TSC_GLOBAL_RE.match(raw_line)
        if glob and glob["code"] in _TSC_NOTHING_TO_CHECK:
            nothing_to_check = True
        elif glob:
            problems.append(f"{glob['code']}: {glob['msg']}")
    flush()
    return ParsedOutput(tuple(diags), "; ".join(problems[:3]), benign=nothing_to_check)


def parse_pyright(text: str, unit_dir: str, root: str, checker: str) -> ParsedOutput:
    start = text.find("{")
    if start < 0:
        return ParsedOutput((), f"pyright printed no JSON: {_tail(text)}")
    try:
        data, _ = json.JSONDecoder().raw_decode(text[start:])
    except ValueError:
        return ParsedOutput((), f"pyright printed invalid JSON: {_tail(text[start:])}")
    if not isinstance(data, dict) or not isinstance(data.get("generalDiagnostics"), list):
        return ParsedOutput((), "pyright JSON has no generalDiagnostics")
    diags: list[TypeDiagnostic] = []
    for item in data["generalDiagnostics"]:
        if not isinstance(item, dict) or item.get("severity") not in ("error", "warning"):
            continue
        rel = normalize_path(str(item.get("file", "")), unit_dir, root)
        rng = item.get("range") if isinstance(item.get("range"), dict) else {}
        start_pos = rng.get("start", {}) if isinstance(rng.get("start"), dict) else {}
        end_pos = rng.get("end", {}) if isinstance(rng.get("end"), dict) else {}
        if rel is None:
            continue
        line = int(start_pos.get("line", 0)) + 1
        col = int(start_pos.get("character", 0)) + 1
        diags.append(TypeDiagnostic(
            rel, line, col, int(end_pos.get("line", line - 1)) + 1, int(end_pos.get("character", col - 1)) + 1,
            str(item["severity"]), str(item.get("rule") or "pyright"), _clip(str(item.get("message", ""))), checker,
        ))
    return ParsedOutput(tuple(diags))


_MYPY_RE = re.compile(
    r"^(?P<file>.+?):(?P<line>\d+):(?:(?P<col>\d+):)? (?P<sev>error|warning|note): (?P<msg>.*?)(?:  \[(?P<code>[\w-]+)\])?$"
)


def parse_mypy(text: str, unit_dir: str, root: str, checker: str) -> ParsedOutput:
    diags: list[TypeDiagnostic] = []
    for raw_line in text.splitlines():
        match = _MYPY_RE.match(raw_line)
        if not match or match["sev"] == "note":
            continue
        rel = normalize_path(match["file"], unit_dir, root)
        if rel is None:
            continue
        line = int(match["line"])
        col = int(match["col"]) if match["col"] else 1
        diags.append(TypeDiagnostic(rel, line, col, line, 0, match["sev"], match["code"] or "mypy",
                                    _clip(match["msg"]), checker))
    return ParsedOutput(tuple(diags))


def parse_cargo(text: str, unit_dir: str, root: str, checker: str) -> ParsedOutput:
    diags: list[TypeDiagnostic] = []
    for raw_line in text.splitlines():
        if not raw_line.startswith("{"):
            continue
        try:
            record = json.loads(raw_line)
        except ValueError:
            continue
        if not isinstance(record, dict) or record.get("reason") != "compiler-message":
            continue
        message = record.get("message")
        if not isinstance(message, dict):
            continue
        level = str(message.get("level", ""))
        if level.startswith("error"):
            severity = "error"
        elif level == "warning":
            severity = "warning"
        else:
            continue
        spans = [s for s in message.get("spans") or [] if isinstance(s, dict)]
        primary = next((s for s in spans if s.get("is_primary")), spans[0] if spans else None)
        if primary is None:
            continue
        rel = normalize_path(str(primary.get("file_name", "")), unit_dir, root)
        if rel is None:
            continue
        code_obj = message.get("code")
        code = str(code_obj.get("code")) if isinstance(code_obj, dict) and code_obj.get("code") else "rustc"
        line = int(primary.get("line_start", 1))
        col = int(primary.get("column_start", 1))
        diags.append(TypeDiagnostic(
            rel, line, col, int(primary.get("line_end", line)), int(primary.get("column_end", col)), severity, code,
            _clip(str(message.get("message", ""))), checker,
        ))
    return ParsedOutput(tuple(diags))


_GO_RE = re.compile(r"^(?P<vet>vet: )?(?P<file>[^\s:][^:]*\.go):(?P<line>\d+)(?::(?P<col>\d+))?: (?P<msg>.*)$")


def parse_go_vet(text: str, unit_dir: str, root: str, checker: str) -> ParsedOutput:
    diags: list[TypeDiagnostic] = []
    for raw_line in text.splitlines():
        match = _GO_RE.match(raw_line.strip())
        if not match:
            continue
        rel = normalize_path(match["file"], unit_dir, root)
        if rel is None:
            continue
        line = int(match["line"])
        col = int(match["col"]) if match["col"] else 1
        is_type_error = bool(match["vet"])
        diags.append(TypeDiagnostic(
            rel, line, col, line, 0, "error" if is_type_error else "warning", "go-vet" if not is_type_error else "go-types",
            _clip(match["msg"]), checker,
        ))
    return ParsedOutput(tuple(diags))


_PARSERS: dict[str, Callable[[str, str, str, str], ParsedOutput]] = {
    "tsgo": parse_tsc, "tsc": parse_tsc, "pyright": parse_pyright, "mypy": parse_mypy, "cargo": parse_cargo,
    "go-vet": parse_go_vet,
}


def interpret_output(
    choice: CheckerChoice, output: ProcessOutput, unit: ProjectUnit, root: str,
) -> tuple[str, str, tuple[TypeDiagnostic, ...]]:
    """`(status, note, diagnostics)` of one finished run."""
    if output.timed_out:
        return "timeout", "", ()
    if output.error:
        return "failed", output.error, ()
    text = output.stderr + "\n" + output.stdout if choice.name == "go-vet" else output.stdout
    parsed = _PARSERS[choice.name](text, unit.directory, root, choice.name)
    if parsed.problem:
        return "failed", parsed.problem, parsed.diagnostics
    if output.returncode != 0 and not parsed.diagnostics and not parsed.benign:
        # A checker that exits non-zero and reports nothing did not check: a missing lock file, a broken
        # configuration, a crash, a command that is not there. That is "unknown", never "clean".
        return "failed", f"exit {output.returncode}: {_tail(output.stderr or output.stdout)}", ()
    return "ok", "", parsed.diagnostics


# ---------------------------------------------------------------------------
# Cache key
# ---------------------------------------------------------------------------

def _is_relevant(language: str, rel: str) -> bool:
    base = posixpath.basename(rel)
    return rel.lower().endswith(_RELEVANT_SUFFIXES[language]) or base in _RELEVANT_NAMES[language]


def language_digest(language: str, tree_files: Mapping[str, tuple[str, int, int]]) -> str:
    """SHA-256 over the (path, content hash) pairs of every file that can change a diagnostic of `language`."""
    digest = hashlib.sha256()
    for rel in sorted(tree_files):
        if rel.startswith(".wingbox/") or _in_ignored_tree(rel) or not _is_relevant(language, rel):
            continue
        digest.update(f"{rel}\0{tree_files[rel][0]}\n".encode("utf-8", errors="surrogatepass"))
    return digest.hexdigest()


def _stamp(path: str) -> str:
    try:
        st = os.stat(path)
    except OSError:
        return "-"
    return f"{st.st_mtime_ns}:{st.st_size}"


def run_key(choice: CheckerChoice, command: Sequence[str], unit: ProjectUnit, root: str, lang_digest: str,
            config: TypesConfig) -> str:
    """Identity of a run: the same key means the same diagnostics (programs, arguments, content, install stamps)."""
    stamps = [_stamp(os.path.join(root, s)) for s in _ENVIRONMENT_STAMPS[unit.language]]
    payload = json.dumps({
        "unit": unit.unit_id, "checker": choice.name, "program": [choice.executable, _stamp(choice.executable)],
        "argv": list(command[1:]), "content": lang_digest, "stamps": stamps, "config": config.digest_payload(),
        "tool": 1,
    }, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def environment_digest(root: str, config: TypesConfig, *, trusted: bool, path_value: Optional[str] = None) -> str:
    """A digest of what decides *which* checker would run (installed programs, trust, configuration): it joins the
    options key of the full-repository snapshot so a snapshot never outlives a checker that was installed or removed."""
    seen: list[list[str]] = []
    for language in LANGUAGES:
        for name in config.checkers.get(language, ()):
            exe = _EXECUTABLE[name]
            found = find_on_path(exe, root, path_value)
            seen.append([name, found or "-", _stamp(found) if found else "-"])
    payload = json.dumps({"seen": seen, "trusted": trusted, "config": config.digest_payload()}, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Family entry point
# ---------------------------------------------------------------------------

def run_types_check(
    root: str,
    tree_files: Mapping[str, tuple[str, int, int]],
    config: TypesConfig,
    *,
    cache_get: Optional[Callable[[str], Any]] = None,
    cache_put: Optional[Callable[[str, Any], None]] = None,
    trusted: Optional[bool] = None,
    runner: Runner = run_process,
    clock: Callable[[], float] = time.monotonic,
    path_value: Optional[str] = None,
    base_environment: Optional[Mapping[str, str]] = None,
) -> tuple[UnitResult, ...]:
    """Run the checker of every detected project within `config.timeout` seconds in total.

    `tree_files` is the Merkle file map (`rel -> (sha256, size, mtime_ns)`); with `cache_get`/`cache_put` an
    unchanged language skips its checker. The runs go one after the other: each checker is already parallel.
    """
    abs_root = os.path.abspath(root)
    is_trusted = project_code_trusted() if trusted is None else trusted
    units = detect_units(sorted(tree_files), config)
    deadline = clock() + config.timeout
    results: list[UnitResult] = []
    digests: dict[str, str] = {}
    cache_dir: Optional[str] = None
    cache_dir_tried = False

    for unit in units:
        choice, status, note = select_checker(unit, config, abs_root, trusted=is_trusted, path_value=path_value)
        if choice is None:
            results.append(UnitResult(unit, "", status, note))
            continue
        needs_cache_dir = choice.name in ("mypy", "cargo")
        if needs_cache_dir and not cache_dir_tried:
            cache_dir = cache_directory(abs_root)
            cache_dir_tried = True
        command = build_command(choice, unit, cache_dir)
        if command is None:
            results.append(UnitResult(unit, choice.name, "failed",
                                      ".wingbox is a symbolic link or not writable: no folder for the checker's cache"))
            continue
        shown = display_command(choice, command)
        if unit.language not in digests:
            digests[unit.language] = language_digest(unit.language, tree_files)
        key = run_key(choice, command, unit, abs_root, digests[unit.language], config)
        slot = f"types:{unit.unit_id}"
        cached = cache_get(slot) if cache_get is not None else None
        if isinstance(cached, dict) and cached.get("key") == key and isinstance(cached.get("rows"), list):
            try:
                rows = tuple(TypeDiagnostic.from_row(r) for r in cached["rows"])
            except (IndexError, TypeError, ValueError):
                rows = None  # type: ignore[assignment]
            if rows is not None:
                results.append(UnitResult(unit, choice.name, "ok", "", rows, shown, cached=True))
                continue
        remaining = deadline - clock()
        if remaining <= 0.5:
            results.append(UnitResult(unit, choice.name, "timeout", "the time budget of the types check was used up",
                                      (), shown))
            continue
        unit_dir = os.path.join(abs_root, unit.directory) if unit.directory else abs_root
        env = build_environment(choice, unit, cache_dir, base_environment)
        output = runner(command, unit_dir, env, remaining)
        run_status, run_note, diagnostics = interpret_output(choice, output, unit, abs_root)
        if run_status == "timeout":
            run_note = f"{shown} was still running after {config.timeout:g} s and was killed"
        results.append(UnitResult(unit, choice.name, run_status, run_note, diagnostics, shown))
        if run_status == "ok" and cache_put is not None:
            cache_put(slot, {"key": key, "rows": [d.to_row() for d in diagnostics]})
    return tuple(results)


def unique_diagnostics(results: Sequence[UnitResult]) -> list[TypeDiagnostic]:
    """Diagnostics of every project, one per (file, line, column, code, message), in file and line order."""
    seen: dict[tuple[str, int, int, str, str], TypeDiagnostic] = {}
    for result in results:
        for diag in result.diagnostics:
            seen.setdefault((diag.file, diag.line, diag.column, diag.code, diag.message), diag)
    return sorted(seen.values(), key=lambda d: (d.file, d.line, d.column, d.code, d.message))


__all__ = [
    "TYPES_FAMILY", "TYPE_RULE_CATALOG", "TRUST_ENV", "TypeDiagnostic", "TypesConfig", "UnitResult", "ProjectUnit",
    "parse_types_config", "project_code_trusted", "detect_units", "run_types_check", "unique_diagnostics",
    "environment_digest", "language_digest", "parse_tsc", "parse_pyright", "parse_mypy", "parse_cargo",
    "parse_go_vet", "run_process",
]
