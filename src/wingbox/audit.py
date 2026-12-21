"""`wingbox audit [PATH] --out DIR`: an offline, read-only evaluation report of a repository.

PATH is only read (it may be mounted read-only). The sources are copied into a work folder inside DIR, the code graph
and every cache are built there, and the folder is removed at the end. DIR receives index.html (the Executive Audit
Report), map.html, gate.json and audit-summary.json.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from wingbox import audit_collect, audit_report

USAGE = """usage: wingbox audit [PATH] --out DIR [--name TEXT] [--history N] [--commits N] [--ci-minutes M] [--no-types] [--jobs N]

Read-only evaluation of the repository at PATH (default: the current directory). Nothing is written to PATH and
no network is used. Writes into DIR:

  index.html          the Executive Audit Report: priority risk queue, gate summary by family with rule titles
                      and sample findings, top 10 blast radius, hot-spot coverage gaps from git log, estimated CI
                      saving from affected tests, next CLI commands, and the architecture map
  map.html            the interactive architecture map
  gate.json           the complete output of `wingbox gate` (every family, including types)
  audit-summary.json  the numbers of the report

Options:
  --out DIR           where the report goes (required; must not lie inside PATH)
  --name TEXT         project label shown in index.html and map.html (default: git remote owner/repo or folder name)
  --history N         commits of the history read for hot spots (default 200)
  --commits N         recent commits that touch source files used for the CI estimate (default 20)
  --ci-minutes M      duration of the full test suite in minutes; adds the saved minutes per run
  --no-types          skip the `types` family (it starts the checker of the project's language on this machine)
  --jobs N            parallel queries (default: up to 4)"""

DEFAULT_HISTORY = 200
DEFAULT_COMMITS = 20
SCHEMA = "wingbox-audit/1"


@dataclass(frozen=True)
class AuditOptions:
    path: str
    out: str
    name: str = ""
    history: int = DEFAULT_HISTORY
    commits: int = DEFAULT_COMMITS
    ci_minutes: Optional[float] = None
    with_types: bool = True
    jobs: int = 4


def parse_arguments(args: list[str], cwd: str) -> "AuditOptions | str":
    """The options of `wingbox audit`, or the error text."""
    path: Optional[str] = None
    out: Optional[str] = None
    name = ""
    numbers: dict[str, float] = {}
    with_types = True
    index = 0
    value_options = ("--out", "--name", "--history", "--commits", "--ci-minutes", "--jobs")
    while index < len(args):
        token = args[index]
        if token == "--no-types":
            with_types = False
            index += 1
        elif token in value_options:
            if index + 1 >= len(args):
                return f"{token} requires a value"
            if token == "--out":
                out = args[index + 1]
            elif token == "--name":
                name = args[index + 1]
            else:
                try:
                    number = float(args[index + 1])
                except ValueError:
                    return f"{token} requires a number, got {args[index + 1]!r}"
                if number <= 0 or (token != "--ci-minutes" and number != int(number)):
                    return f"{token} requires a positive {'number' if token == '--ci-minutes' else 'integer'}"
                numbers[token] = number
            index += 2
        elif token.startswith("-"):
            return f"unknown option {token!r}"
        elif path is None:
            path = token
            index += 1
        else:
            return f"unexpected argument {token!r}: one PATH only"
    if out is None:
        return "--out DIR is required"
    return AuditOptions(
        path=os.path.realpath(os.path.join(cwd, path or ".")),
        out=os.path.realpath(os.path.join(cwd, out)),
        name=name,
        history=int(numbers.get("--history", DEFAULT_HISTORY)),
        commits=int(numbers.get("--commits", DEFAULT_COMMITS)),
        ci_minutes=numbers.get("--ci-minutes"),
        with_types=with_types,
        jobs=int(numbers.get("--jobs", 4)),
    )


def _inside(folder: str, parent: str) -> bool:
    return folder == parent or folder.startswith(parent.rstrip(os.sep) + os.sep)


def _version() -> str:
    from wingbox.cli import _version

    return _version()


def _write(path: str, text: str) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def _summary(
    options: AuditOptions,
    project_name: str,
    snapshot: audit_collect.Snapshot,
    collected: audit_collect.Collected,
    generated: str,
) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "wingbox_version": _version(),
        "generated": generated,
        "project": project_name,
        "revision": snapshot.revision,
        "snapshot": {
            "files_copied": snapshot.files, "files_skipped_large": snapshot.skipped_large,
            "git_history": snapshot.history,
        },
        "graph": collected.graph,
        "gate": collected.gate,
        "priority_queue": collected.priority_queue,
        "blast_radius": collected.blast_radius,
        "hot_spots": collected.hot_spots,
        "ci_savings": collected.ci_savings,
        "guarantees": {"audited_folder_written": False, "network_used": False},
        "errors": collected.errors,
    }


def collect(
    options: AuditOptions, work: str, generated: str,
) -> tuple[str, audit_collect.Snapshot, audit_collect.Collected, str, int]:
    """Run every analysis in `work`. Returns (project_name, snapshot, facts, raw gate JSON, exit status)."""
    home, temp, neutral = (os.path.join(work, name) for name in ("home", "tmp", "cwd"))
    for folder in (home, temp, neutral):
        os.makedirs(folder)
    environment = audit_collect.child_environment(home, temp)
    project_name = audit_collect.detect_project_name(options.path, options.name, environment)
    snapshot = audit_collect.take_snapshot(options.path, os.path.join(work, "project"), environment)
    collected = audit_collect.Collected()
    if snapshot.files == 0:
        collected.errors.append("The folder holds no readable file.")
        return project_name, snapshot, collected, "", 3
    failure = audit_collect.build_graph(snapshot, environment, neutral)
    if failure:
        collected.errors.append(f"The code graph could not be built: {failure}")
        return project_name, snapshot, collected, "", 3
    view, graph, search = audit_collect.load_graph_and_overview(snapshot.root, project_name)
    audit_collect.write_named_map(
        snapshot.root, view, graph, search, os.path.join(work, "map.html"), generated[:10],
    )
    collected.graph = {
        "modules": len(view.modules),
        "test_modules": sum(1 for module in view.modules if module.layer == "test"),
        "languages": [[name, count] for name, count in view.languages],
        "entities": view.entity_count,
    }
    gate_document: dict[str, Any] = {}
    raw_gate, gate_error = audit_collect.run_gate(snapshot, options.with_types, environment, neutral)
    if gate_error:
        collected.errors.append(f"The quality gate failed: {gate_error}")
    else:
        gate_document = json.loads(raw_gate)
        collected.gate = audit_collect.summarize_gate(gate_document)
    collected.blast_radius = audit_collect.top_blast_radius(view, snapshot, environment, neutral)
    commits = audit_collect.read_commits(snapshot, options.history, environment)
    if not snapshot.history:
        collected.errors.append("The folder has no git history: hot spots and the CI estimate are empty.")
    collected.hot_spots = audit_collect.hot_spot_gaps(view, commits, snapshot, environment, neutral, options.jobs)
    collected.priority_queue = audit_collect.build_priority_queue(view, commits, collected.hot_spots, gate_document)
    collected.ci_savings = audit_collect.ci_savings(
        view, commits, options.commits, options.ci_minutes, snapshot, environment, neutral, options.jobs,
    )
    if snapshot.skipped_large:
        collected.errors.append(f"{snapshot.skipped_large} file(s) over 4 MiB were left out of the graph.")
    return project_name, snapshot, collected, raw_gate, 0


def run(options: AuditOptions) -> int:
    if not os.path.isdir(options.path):
        print(f"[wingbox audit] ERROR: {options.path} is not a folder", file=sys.stderr)
        return 2
    if _inside(options.out, options.path):
        print(
            f"[wingbox audit] ERROR: --out {options.out} lies inside {options.path}: the audited folder is never written; "
            "choose a folder outside it", file=sys.stderr,
        )
        return 2
    try:
        os.makedirs(options.out, exist_ok=True)
        work = tempfile.mkdtemp(prefix=".audit-work-", dir=options.out)
    except OSError as error:
        print(f"[wingbox audit] ERROR: cannot write {options.out}: {error}", file=sys.stderr)
        return 2
    try:
        generated = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        project_name, snapshot, collected, raw_gate, status = collect(options, work, generated)
        summary = _summary(options, project_name, snapshot, collected, generated)
        if status != 0:
            for message in collected.errors:
                print(f"[wingbox audit] ERROR: {message}", file=sys.stderr)
            return status
        shutil.copyfile(os.path.join(work, "map.html"), os.path.join(options.out, "map.html"))
        _write(os.path.join(options.out, "gate.json"), raw_gate if raw_gate else "{}\n")
        _write(os.path.join(options.out, "audit-summary.json"), json.dumps(summary, indent=2, sort_keys=True) + "\n")
        _write(os.path.join(options.out, "index.html"), audit_report.render_index(summary))
    except OSError as error:
        print(f"[wingbox audit] ERROR: {error}", file=sys.stderr)
        return 1
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print(f"[wingbox audit] Report  {os.path.join(options.out, 'index.html')}")
    print(f"[wingbox audit] Map     {os.path.join(options.out, 'map.html')}")
    return 0


def main(rest: list[str], cwd: str) -> int:
    if any(argument in ("-h", "--help", "help") for argument in rest):
        print(USAGE)
        return 0
    options = parse_arguments(rest, cwd)
    if isinstance(options, str):
        print(f"[wingbox audit] ERROR: {options}\n{USAGE}", file=sys.stderr)
        return 2
    return run(options)
