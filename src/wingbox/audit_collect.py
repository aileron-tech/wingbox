"""Data collection of `wingbox audit`: a private copy of the project, the code graph of that copy, and the facts.

The audited folder is never written. Everything Wingbox creates (the graph, caches, the copy of the sources and
a Git directory that borrows the objects of the original) lives in a work folder the caller removes afterwards.
Every Git call goes through `git_safe.run`, so the configuration of the audited repository starts no program.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Sequence
from urllib.parse import urlsplit

MAX_COPIED_FILE_BYTES = 4 * 1024 * 1024
GATE_TIMEOUT_SECONDS = 1800
QUERY_TIMEOUT_SECONDS = 300
TOP_BLAST_RADIUS = 10
TOP_HOT_SPOTS = 10
TOP_RULES_PER_FAMILY = 3
TOP_PRIORITY_FILES = 8
TOP_ACTIONABLE_FINDINGS = 12
MAX_PER_RULE_FINDINGS = 2
MAX_FILES_PER_QUERY = 200
CHECK_FAMILIES = (
    "arch", "surfaces", "coverage", "wiring", "risk", "test-integrity", "security", "infra", "quality", "types",
)
# Higher-signal families appear before broader hygiene families in the actionable findings table.
_FAMILY_PRIORITY = {
    "security": 0, "arch": 1, "surfaces": 2, "infra": 3, "test-integrity": 4,
    "types": 5, "risk": 6, "wiring": 7, "quality": 8, "coverage": 9,
}
_SEVERITY_RANK = {"error": 0, "warning": 1, "info": 2}
PERF_RULES = ("PERF001", "PERF002")
_GIT_CONFIG = ("safe.directory=*",)
_RECORD = "\x1e"
_SCP_REMOTE = re.compile(r"^(?:[^@/\s]+@)?[^:/\s]+:([^/\s][^:\s]*)$")


@dataclass(frozen=True)
class Snapshot:
    """A private, writable copy of the audited project."""

    root: str
    files: int
    skipped_large: int
    revision: str          # short commit id of HEAD, "" without history
    history: bool          # the copy can answer `git log`


@dataclass(frozen=True)
class Commit:
    short: str
    subject: str
    files: tuple[str, ...]


@dataclass
class Collected:
    """What the audit found; `errors` holds one sentence per part that could not be collected."""

    gate: dict[str, Any] = field(default_factory=dict)
    graph: dict[str, Any] = field(default_factory=dict)
    blast_radius: list[dict[str, Any]] = field(default_factory=list)
    hot_spots: dict[str, Any] = field(default_factory=dict)
    priority_queue: list[dict[str, Any]] = field(default_factory=list)
    ci_savings: dict[str, Any] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


# --- processes ---------------------------------------------------------------------------------------------


def child_environment(home: str, temp: str) -> dict[str, str]:
    """The environment of every process the audit starts: home and temporary files inside the work folder."""
    environment = dict(os.environ)
    environment.update(
        HOME=home, USERPROFILE=home, TMPDIR=temp, TEMP=temp, TMP=temp,
        PYTHONDONTWRITEBYTECODE="1", NO_COLOR="1", GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0",
        WINGBOX_AUTO_REFRESH="0",
    )
    return environment


def run_wingbox(args: Sequence[str], environment: Mapping[str, str], cwd: str, timeout: int) -> tuple[int, str, str]:
    """(exit status, stdout, stderr) of one `wingbox` command; a timeout is status 124."""
    from wingbox.launch import module_command

    try:
        done = subprocess.run(
            [*module_command(sys.executable, "wingbox.cli"), *args], cwd=cwd, env=dict(environment), capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired:
        return 124, "", f"timed out after {timeout} s"
    return done.returncode, done.stdout, done.stderr


def _git(root: str, subcommand: str, arguments: Sequence[str], environment: Mapping[str, str]) -> Optional[str]:
    """stdout of a Git call below the safety switches of `git_safe`, or None when it failed."""
    from wingbox.cli import load_script

    git_safe = load_script("git_safe")
    try:
        done = git_safe.run(
            root, subcommand, arguments, config=_GIT_CONFIG, environment=environment, capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=300, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def _json(text: str) -> Optional[dict[str, Any]]:
    try:
        loaded = json.loads(text)
    except ValueError:
        return None
    return loaded if isinstance(loaded, dict) else None


def _remote_repo_name(url: str) -> str:
    """Extract `owner/repo` from a Git remote URL without leaking host credentials or tokens."""
    stripped = url.strip()
    if not stripped:
        return ""
    if "://" in stripped:
        path = urlsplit(stripped).path
    else:
        match = _SCP_REMOTE.match(stripped)
        path = match.group(1) if match else ""
    parts = [part for part in path.strip("/").split("/") if part and part not in (".", "..")]
    if not parts:
        return ""
    repo = parts[-1][:-4] if parts[-1].endswith(".git") else parts[-1]
    if not repo:
        return ""
    if len(parts) >= 2:
        return f"{parts[-2]}/{repo}"
    return repo


def detect_project_name(path: str, explicit: str, environment: Mapping[str, str]) -> str:
    """Human-readable repository name: `--name`, then git remote `owner/repo`, then folder basename."""
    if explicit.strip():
        return clean_text(explicit.strip())[:80]
    for remote in ("origin", "github"):
        url = (_git(path, "remote", ["get-url", remote], environment) or "").strip()
        if url:
            name = _remote_repo_name(url)
            if name:
                return clean_text(name)[:80]
    base = os.path.basename(os.path.normpath(path))
    return clean_text(base)[:80] if base and base not in ("/", ".") else "project"


# --- the private copy --------------------------------------------------------------------------------------


def _walked_files(path: str) -> list[str]:
    from wingbox.cli import load_script

    skipped = set(load_script("build_code_graph").SKIP_DIRS)
    found: list[str] = []
    for folder, names, files in os.walk(path, followlinks=False):
        names[:] = sorted(name for name in names if name not in skipped)
        base = os.path.relpath(folder, path)
        found += [name if base == "." else os.path.join(base, name) for name in sorted(files)]
    return found


def _listed_files(path: str, environment: Mapping[str, str]) -> list[str]:
    """The files of the project: tracked and untracked that Git does not ignore, or a walk without Git."""
    listed = _git(path, "ls-files", ["-z", "--cached", "--others", "--exclude-standard"], environment)
    if listed is None:
        return _walked_files(path)
    return sorted({name for name in listed.split("\0") if name})


def _copy_files(path: str, work: str, names: Sequence[str]) -> tuple[int, int]:
    copied = skipped = 0
    for name in names:
        source = os.path.join(path, name)
        if os.path.islink(source) or not os.path.isfile(source):
            continue
        if os.path.getsize(source) > MAX_COPIED_FILE_BYTES:
            skipped += 1
            continue
        target = os.path.join(work, name)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copyfile(source, target)
        copied += 1
    return copied, skipped


def _borrow_history(path: str, work: str, environment: Mapping[str, str]) -> str:
    """Give the copy a Git directory that reads the objects of the original through `objects/info/alternates`.

    Returns the short id of HEAD, or "" when the project has no history to borrow."""
    head = (_git(path, "rev-parse", ["--verify", "HEAD"], environment) or "").strip()
    objects = (_git(path, "rev-parse", ["--path-format=absolute", "--git-path", "objects"], environment) or "").strip()
    if not head or not objects or _git(work, "init", ["-q"], environment) is None:
        return ""
    git_directory = os.path.join(work, ".git")
    os.makedirs(os.path.join(git_directory, "objects", "info"), exist_ok=True)
    with open(os.path.join(git_directory, "objects", "info", "alternates"), "w", encoding="utf-8", newline="\n") as handle:
        handle.write(objects + "\n")
    shallow = (_git(path, "rev-parse", ["--path-format=absolute", "--git-path", "shallow"], environment) or "").strip()
    if shallow and os.path.isfile(shallow):
        shutil.copyfile(shallow, os.path.join(git_directory, "shallow"))
    if _git(work, "update-ref", ["refs/heads/audit", head], environment) is None:
        return ""
    if _git(work, "symbolic-ref", ["HEAD", "refs/heads/audit"], environment) is None:
        return ""
    _git(work, "reset", ["-q"], environment)
    return (_git(work, "rev-parse", ["--short", "HEAD"], environment) or "").strip()


def take_snapshot(path: str, work: str, environment: Mapping[str, str]) -> Snapshot:
    """Copy the sources of `path` into `work` (a folder that does not exist yet) and attach its history."""
    names = _listed_files(path, environment)
    os.makedirs(work)
    copied, skipped = _copy_files(path, work, names)
    revision = _borrow_history(path, work, environment)
    return Snapshot(root=work, files=copied, skipped_large=skipped, revision=revision, history=bool(revision))


# --- the graph and the gate --------------------------------------------------------------------------------


def build_graph(snapshot: Snapshot, environment: Mapping[str, str], cwd: str) -> Optional[str]:
    """Build the code graph of the copy; the error text, or None when it was built."""
    status, _, stderr = run_wingbox(["build", snapshot.root], environment, cwd, GATE_TIMEOUT_SECONDS)
    if status != 0 or not os.path.isfile(os.path.join(snapshot.root, ".wingbox", "index.sexp")):
        return (stderr.strip().splitlines() or [f"wingbox build exited {status}"])[-1]
    return None


def load_graph_and_overview(root: str, project_name: str) -> tuple[Any, Any, Any]:
    """Return `(overview.Overview, CodeGraph, code_graph_search)` for the built graph in `root`."""
    from wingbox import overview
    from wingbox.cli import load_script

    search = load_script("code_graph_search")
    graph = search.CodeGraph()
    loaded = graph.load(os.path.join(root, ".wingbox", "index.sexp"), root)
    if isinstance(loaded, search.MapLoadErr):
        raise ValueError(loaded.error)
    return overview.build_overview(graph, search, project_name), graph, search


def write_named_map(root: str, view: Any, graph: Any, search: Any, target: str, generated: str) -> None:
    """Render `map.html` with the real project name instead of the temporary work folder name."""
    from wingbox import cli, map_page

    surfaces_data = cli._extract_map_surfaces(root, view, graph, search)
    page = map_page.render_map(view, generated, cli._version(), map_page.read_assets(), surfaces=surfaces_data)
    with open(target, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(page)


def run_gate(snapshot: Snapshot, with_types: bool, environment: Mapping[str, str], cwd: str) -> tuple[str, Optional[str]]:
    """(raw JSON text of `wingbox gate`, error): every family, and `types` when asked for."""
    checks = "all,types" if with_types else "all"
    args = ["gate", "--root", snapshot.root, "--checks", checks, "--json", "--no-refresh"]
    status, stdout, stderr = run_wingbox(args, environment, cwd, GATE_TIMEOUT_SECONDS)
    if _json(stdout) is None:
        return "", (stderr.strip().splitlines() or [f"wingbox gate exited {status}"])[-1]
    return stdout, None


def _rule_catalog_titles() -> dict[str, str]:
    """Load plain-English rule titles from `scripts/quality_gates.py` without duplicating definitions."""
    from wingbox.cli import load_script

    try:
        catalog = load_script("quality_gates").RULE_CATALOG
    except Exception:
        return {}
    return {
        str(rule): str(meta.get("title", "")).strip()
        for rule, meta in catalog.items()
        if isinstance(meta, Mapping) and meta.get("title")
    }


def _truncate(text: str, limit: int = 180) -> str:
    cleaned = clean_text(text).strip()
    if len(cleaned) <= limit:
        return cleaned
    cut = cleaned.rfind(" ", 0, limit - 3)
    return (cleaned[:cut] if cut >= limit // 2 else cleaned[: limit - 3]).rstrip(" ,;") + "..."


def _select_top_findings(findings: Sequence[Mapping[str, Any]], titles: Mapping[str, str]) -> list[dict[str, Any]]:
    """Up to `TOP_ACTIONABLE_FINDINGS` concrete findings, ordered by severity and family signal."""
    ordered = sorted(
        (
            item for item in findings
            if str(item.get("file", "")) and str(item.get("rule_id", "")) != "TYPE003"
        ),
        key=lambda item: (
            _SEVERITY_RANK.get(str(item.get("severity", "warning")), 3),
            _FAMILY_PRIORITY.get(str(item.get("family", "")), 99),
            str(item.get("file", "")),
            int(item.get("line", 0) or 0),
            str(item.get("rule_id", "")),
        ),
    )
    selected: list[dict[str, Any]] = []
    per_rule: Counter[str] = Counter()
    for item in ordered:
        rule_id = str(item.get("rule_id", ""))
        if per_rule[rule_id] >= MAX_PER_RULE_FINDINGS:
            continue
        per_rule[rule_id] += 1
        selected.append({
            "rule_id": rule_id,
            "title": titles.get(rule_id, ""),
            "family": str(item.get("family", "")),
            "severity": str(item.get("severity", "warning")),
            "file": clean_text(str(item.get("file", ""))),
            "line": int(item.get("line", 0) or 0),
            "message": _truncate(str(item.get("message", "")), 180),
        })
        if len(selected) >= TOP_ACTIONABLE_FINDINGS:
            break
    return selected


def summarize_gate(document: Mapping[str, Any]) -> dict[str, Any]:
    """Findings per family and severity, top rules with titles, top concrete findings, and PERF rules."""
    findings = [item for item in document.get("findings", []) if isinstance(item, dict)]
    ran = [str(name) for name in document.get("checks_run", [])]
    titles = _rule_catalog_titles()
    by_family: dict[str, Counter[str]] = {name: Counter() for name in CHECK_FAMILIES}
    rules: dict[str, Counter[str]] = {name: Counter() for name in CHECK_FAMILIES}
    seen_rules: set[str] = set()
    for item in findings:
        family = str(item.get("family", ""))
        rule_id = str(item.get("rule_id", ""))
        by_family.setdefault(family, Counter())[str(item.get("severity", "warning"))] += 1
        rules.setdefault(family, Counter())[rule_id] += 1
        if rule_id:
            seen_rules.add(rule_id)
    families = []
    for name in [*CHECK_FAMILIES, *sorted(set(by_family) - set(CHECK_FAMILIES))]:
        counts = by_family.get(name, Counter())
        families.append({
            "family": name,
            "ran": name in ran,
            "findings": sum(counts.values()),
            "error": counts["error"], "warning": counts["warning"], "info": counts["info"],
            "top_rules": [[rule, count] for rule, count in rules.get(name, Counter()).most_common(TOP_RULES_PER_FAMILY)],
        })
    perf = Counter(str(item.get("rule_id")) for item in findings if str(item.get("rule_id")) in PERF_RULES)
    types_notes = [clean_text(str(item.get("message", ""))) for item in findings if item.get("rule_id") == "TYPE003"]
    metrics = document.get("metrics") if isinstance(document.get("metrics"), dict) else {}
    return {
        "status": str(document.get("status", "unknown")),
        "checked_files": len(document.get("checked_files", [])),
        "checks_run": ran,
        "total_findings": len(findings),
        "families": families,
        "rule_titles": {rule: titles[rule] for rule in sorted(seen_rules) if rule in titles},
        "top_findings": _select_top_findings(findings, titles),
        "perf": {rule: perf[rule] for rule in PERF_RULES},
        "types_notes": types_notes[:5],
        "elapsed_ms": round(float(metrics.get("elapsed_ms", 0.0)), 1),
    }


# --- blast radius ------------------------------------------------------------------------------------------


def top_blast_radius(view: Any, snapshot: Snapshot, environment: Mapping[str, str], cwd: str) -> list[dict[str, Any]]:
    """The modules whose change reaches the most modules within two hops; tests and generated files left out."""
    from wingbox import overview

    ranked = sorted(
        (m for m in view.modules if m.within_two_hops > 0 and m.layer != "test" and not overview._is_generated(m)),
        key=lambda m: (-m.within_two_hops, -m.fan_in, m.id),
    )[:TOP_BLAST_RADIUS]
    if not ranked:
        return []
    args = ["impact", *[m.file for m in ranked], "--summary", "--json", "--root", snapshot.root]
    _, stdout, _ = run_wingbox(args, environment, cwd, QUERY_TIMEOUT_SECONDS)
    by_file = {
        str(row.get("file")): row for row in (_json(stdout) or {}).get("impact", []) if isinstance(row, dict)
    }
    rows = []
    for module in ranked:
        row = by_file.get(module.file, {})
        kinds = row.get("kinds") if isinstance(row.get("kinds"), dict) else {}
        rows.append({
            "file": module.file, "layer": module.layer, "language": module.lang,
            "direct": module.fan_in, "within_two_hops": module.within_two_hops,
            "total_dependents": int(row.get("total", module.within_two_hops)),
            "dependent_tests": int(kinds.get("tests", 0)),
        })
    return rows


# --- history: hot spots, priority queue, and CI savings ----------------------------------------------------


def read_commits(snapshot: Snapshot, limit: int, environment: Mapping[str, str]) -> list[Commit]:
    """The last `limit` commits without merges, newest first, with the files each one touched."""
    if not snapshot.history or limit <= 0:
        return []
    out = _git(
        snapshot.root, "log",
        ["-n", str(limit), "--no-merges", "--name-only", f"--format={_RECORD}%h%x09%s"], environment,
    )
    commits = []
    for block in (out or "").split(_RECORD):
        lines = [line for line in block.splitlines() if line.strip()]
        if not lines or "\t" not in lines[0]:
            continue
        short, _, subject = lines[0].partition("\t")
        commits.append(Commit(short=short, subject=clean_text(subject)[:72], files=tuple(lines[1:])))
    return commits


def _gaps(file: str, snapshot: Snapshot, environment: Mapping[str, str], cwd: str) -> dict[str, Any]:
    args = ["coverage", "gaps", file, "--json", "--no-refresh", "--root", snapshot.root]
    _, stdout, _ = run_wingbox(args, environment, cwd, QUERY_TIMEOUT_SECONDS)
    body = (_json(stdout) or {}).get("coverage")
    body = body if isinstance(body, dict) else {}
    gaps = [item for item in body.get("gaps", []) if isinstance(item, dict)]
    # Prefer public-looking symbols in the short sample while keeping the full uncovered count unchanged.
    names = [str(item.get("symbol", "")) for item in gaps if item.get("symbol")]
    sample = sorted(names, key=lambda name: (name.startswith("_"), names.index(name)))[:5]
    symbols = int(body.get("total_checked", 0))
    uncovered = int(body.get("gap_count", 0))
    return {
        "symbols": symbols,
        "uncovered_symbols": uncovered,
        "uncovered_ratio": round(uncovered / symbols, 4) if symbols > 0 else 0.0,
        "uncovered_names": sample,
    }


def hot_spot_gaps(
    view: Any, commits: Sequence[Commit], snapshot: Snapshot, environment: Mapping[str, str], cwd: str, jobs: int,
) -> dict[str, Any]:
    """The most often changed source files of the last commits, each with its static test coverage gaps."""
    sources = {m.file: m for m in view.modules if m.layer != "test"}
    changes = Counter(name for commit in commits for name in set(commit.files) if name in sources)
    chosen = [name for name, _ in sorted(changes.items(), key=lambda pair: (-pair[1], pair[0]))[:TOP_HOT_SPOTS]]
    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        results = list(pool.map(lambda name: _gaps(name, snapshot, environment, cwd), chosen))
    items = []
    for name, gaps in zip(chosen, results):
        items.append({"file": name, "layer": sources[name].layer, "changes": changes[name], **gaps})
    return {"commits_scanned": len(commits), "basis": "static code graph", "items": items}


def build_priority_queue(
    view: Any,
    commits: Sequence[Commit],
    hot_spots: Mapping[str, Any],
    gate_document: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Rank production files to review/test first by combining churn, blast radius, coverage gaps, and gate findings.

    Heuristic: `score = churn * (1 + within_two_hops) * (1 + uncovered_ratio) + gate_errors * 100 + gate_warnings * 2`.
    """
    from wingbox import overview

    sources = {m.file: m for m in view.modules if m.layer != "test" and not overview._is_generated(m)}
    churn = Counter(name for commit in commits for name in set(commit.files) if name in sources)
    gaps_by_file = {
        str(item["file"]): item for item in hot_spots.get("items", []) if isinstance(item, Mapping) and "file" in item
    }
    errors_by_file: Counter[str] = Counter()
    warnings_by_file: Counter[str] = Counter()
    rules_by_file: dict[str, Counter[str]] = {}
    for item in gate_document.get("findings", []):
        if not isinstance(item, Mapping):
            continue
        file = str(item.get("file", ""))
        if file not in sources:
            continue
        severity = str(item.get("severity", "warning"))
        rule_id = str(item.get("rule_id", ""))
        if rule_id == "TYPE003":
            continue
        if severity == "error":
            errors_by_file[file] += 1
        elif severity == "warning":
            warnings_by_file[file] += 1
        if rule_id:
            rules_by_file.setdefault(file, Counter())[rule_id] += 1

    candidates = set(churn) | set(errors_by_file) | set(warnings_by_file)
    if not candidates:
        candidates = {m.file for m in sources.values() if m.within_two_hops > 0}

    rows: list[dict[str, Any]] = []
    for file in candidates:
        module = sources[file]
        commits_count = int(churn[file])
        gap = gaps_by_file.get(file)
        symbols = int(gap["symbols"]) if gap else 0
        uncovered = int(gap["uncovered_symbols"]) if gap else 0
        uncovered_ratio = float(gap["uncovered_ratio"]) if gap else 0.0
        err_count = int(errors_by_file[file])
        warn_count = int(warnings_by_file[file])
        top_rules = [[rule, count] for rule, count in rules_by_file.get(file, Counter()).most_common(3)]
        score = round(
            commits_count * (1 + module.within_two_hops) * (1.0 + uncovered_ratio)
            + err_count * 100
            + warn_count * 2,
            1,
        )
        if score <= 0:
            continue
        rows.append({
            "file": file,
            "score": score,
            "commits": commits_count,
            "direct": module.fan_in,
            "within_two_hops": module.within_two_hops,
            "symbols": symbols,
            "uncovered_symbols": uncovered,
            "uncovered_ratio": uncovered_ratio,
            "gate_errors": err_count,
            "gate_warnings": warn_count,
            "top_rules": top_rules,
            "command": f"wingbox impact {file}",
        })
    rows.sort(key=lambda row: (-row["score"], -row["gate_errors"], -row["within_two_hops"], row["file"]))
    return rows[:TOP_PRIORITY_FILES]


def _affected(
    commit: Commit, sources: Mapping[str, Any], tests: frozenset[str], snapshot: Snapshot,
    environment: Mapping[str, str], cwd: str,
) -> Optional[dict[str, Any]]:
    files = [name for name in commit.files if name in sources][:MAX_FILES_PER_QUERY]
    changed_tests = {name for name in commit.files if name in tests}
    if not files:
        return None
    args = ["affected-tests", *files, "--json", "--no-refresh", "--root", snapshot.root]
    _, stdout, _ = run_wingbox(args, environment, cwd, QUERY_TIMEOUT_SECONDS)
    document = _json(stdout)
    if document is None or document.get("status") != "ok":
        return None
    selected = {str(name) for key in ("direct", "transitive") for name in document.get(key, [])} | changed_tests
    return {
        "commit": commit.short, "subject": commit.subject, "changed_files": len(commit.files),
        "selected_tests": len(selected),
    }


def ci_savings(
    view: Any, commits: Sequence[Commit], sample: int, ci_minutes: Optional[float], snapshot: Snapshot,
    environment: Mapping[str, str], cwd: str, jobs: int,
) -> dict[str, Any]:
    """The share of test files `affected-tests` selects for recent commits, against running every test file."""
    sources = {m.file: m for m in view.modules if m.layer != "test"}
    tests = frozenset(m.file for m in view.modules if m.layer == "test")
    usable = [commit for commit in commits if any(name in sources for name in commit.files)][:max(0, sample)]
    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        rows = [row for row in pool.map(lambda c: _affected(c, sources, tests, snapshot, environment, cwd), usable) if row]
    total = len(tests)
    result: dict[str, Any] = {
        "total_tests": total, "commits_sampled": len(rows), "rows": [], "mean_selected_tests": 0.0,
        "mean_selected_share": None, "mean_saved_share": None, "ci_minutes_full_suite": ci_minutes,
        "saved_minutes_per_run": None,
        "assumption": "Every test file takes the same time; the saving is the share of test files not selected.",
    }
    if not rows or total == 0:
        return result
    for row in rows:
        row["selected_share"] = round(min(1.0, row["selected_tests"] / total), 4)
    mean_share = sum(row["selected_share"] for row in rows) / len(rows)
    result.update(
        rows=rows,
        mean_selected_tests=round(sum(row["selected_tests"] for row in rows) / len(rows), 1),
        mean_selected_share=round(mean_share, 4),
        mean_saved_share=round(1.0 - mean_share, 4),
    )
    if ci_minutes is not None:
        result["saved_minutes_per_run"] = round(ci_minutes * (1.0 - mean_share), 1)
    return result


_UNSAFE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def clean_text(text: str) -> str:
    """Text taken from a repository (a commit subject, a path) without control characters."""
    return _UNSAFE.sub("", text)
