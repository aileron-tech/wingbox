"""Collect impact trees once per project, with optional search or Git selection."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from wingbox import cli, freshness

SCHEMA = "wingbox.impact-audit/1"


def _parser(report: bool) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wingbox impact-report" if report else "wingbox impact-audit",
        description=(
            "Write offline HTML from an audit or a fresh query."
            if report
            else "Print structural impact for explicit files, search candidates or a Git diff."
        ),
        allow_abbrev=False,
    )
    parser.add_argument(
        "files",
        metavar="FILE",
        nargs="*",
        help="source paths across indexed projects"
        + (", one audit.json or - for JSON on stdin" if report else ""),
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--search", metavar="TEXT", help="find candidates with Wingbox grep syntax")
    mode.add_argument("--diff", metavar="BASE", help="tracked changes against this Git revision")
    parser.add_argument("--repo", action="append", metavar="PATH", help="search or diff project (repeatable)")
    parser.add_argument("--depth", type=int, help="maximum dependent depth (default 24)")
    if report:
        parser.add_argument(
            "--output",
            metavar="PATH",
            help="default .wingbox/impact.html in the first project or the current folder for saved JSON",
        )
        parser.add_argument("--open", action="store_true", help="open the saved page in the default browser")
    else:
        fmt = parser.add_mutually_exclusive_group()
        fmt.add_argument("--sexp", action="store_true", help="compact S-expressions (default)")
        fmt.add_argument("--json", action="store_true", help="JSON snapshot for impact-report")
    return parser


def _groups(args: argparse.Namespace, cwd: str) -> dict[str, list[str]]:
    auto = args.search is not None or args.diff is not None
    if auto == bool(args.files) or (args.repo and not auto):
        raise ValueError("choose FILE... or (--search TEXT | --diff BASE) [--repo PATH ...]")
    groups: dict[str, list[str]] = {}
    for value in (args.repo or [cwd]) if auto else args.files:
        path = Path(cwd, value).absolute()
        start = str(path if auto else path.parent)
        root = freshness.find_project(start)
        if not root:
            raise ValueError(freshness.no_project_message(start))
        names = groups.setdefault(root, [])
        if not auto:
            relative = Path(os.path.relpath(path, root)).as_posix()
            if relative not in names:
                names.append(relative)
    return groups


def _matches(search, graph, text: str) -> tuple[dict[str, list[int]], int]:
    pattern = search.parse_search_pattern(text, text=True)
    if isinstance(pattern, search.SearchPatternErr) or not any(pattern.value.segments):
        raise ValueError("invalid or empty search pattern")
    found, seen, unread = {}, set(), 0
    for module in sorted(graph.nodes):
        location = search._source_file(graph, module)
        if location is None:
            unread += 1
            continue
        path, name = location
        if path in seen:
            continue
        seen.add(path)
        try:
            lines = search._read_source_lines(path)
        except OSError:
            unread += 1
            continue
        numbers = [i for i, line in enumerate(lines, 1) if search.search_pattern_matches(pattern.value, line)]
        if numbers:
            found[name] = numbers
    return found, unread


def _project(root, files, args, depth, sexp):
    search = cli.load_script("code_graph_search")
    forms = search.impact_forms
    stale = cli._refresh_before_query(["impact"], root)
    graph = cli._load_graph_or_error(root, "impact-audit")
    if graph is None:
        raise ValueError(f"cannot load graph in {root}")
    matches, unread, changed, removed = {}, 0, None, []
    if args.search is not None:
        matches, unread = _matches(search, graph, args.search)
        files = sorted(matches)
    elif args.diff is not None:
        result = search.diff_changes(graph, args.diff)
        if isinstance(result, str):
            raise ValueError(f"{root}: {result}")
        files, changed, removed = result
    answers = search._impact_answers(graph, files, depth)
    if args.diff is None:
        for answer in answers:
            if isinstance(answer, forms.ImpactMissing):
                raise ValueError(f"{root}: {forms.missing_fact(answer)}")
    header = search.graph_header(graph, stale)
    relevant = set(files)
    for answer in answers:
        if isinstance(answer, forms.ImpactFound):
            relevant.update(row.file for level in answer.levels for row in level)
    tests = sorted(
        name
        for name in relevant
        if (module := search._exact_module(graph, name)) is not None
        and search.module_layer(graph, module) == "test"
    )
    if sexp:
        atom = forms.atom
        parts = [f"(project {atom(root)} :unread {unread}", forms.impact_sexp(answers, header).rstrip()]
        parts += [f"(match {atom(path)} {' '.join(map(str, lines))})" for path, lines in matches.items()]
        parts += [forms.changed_fact(item) for item in changed or ()]
        parts += [forms.changed_file_fact(item) for item in removed]
        parts.append("(test-files " + " ".join(map(atom, tests)) + "))")
        return "\n".join(parts)
    doc = forms.impact_json(answers, header, changed)
    if removed:
        doc["removed"] = [forms.changed_file_json(item) for item in removed]
    return {"root": root, "document": doc, "tests": tests, "matches": matches, "unread": unread}


def _collect(args, cwd, sexp):
    depth = args.depth if args.depth is not None else 24
    if depth < 1:
        raise ValueError("--depth must be positive")
    groups = _groups(args, cwd)
    projects = [_project(root, files, args, depth, sexp) for root, files in groups.items()]
    mode, value = (
        ("search", args.search)
        if args.search is not None
        else (("diff", args.diff) if args.diff is not None else ("files", ""))
    )
    version = cli._version()
    if sexp:
        atom = cli.load_script("fact_json").atom
        return (
            f"(impact-audit :version {atom(version)} :depth {depth} :mode {mode} :query {atom(value)}\n"
            + "\n".join(projects)
            + ")"
        )
    return {
        "schema": SCHEMA,
        "version": version,
        "depth": depth,
        "mode": mode,
        "query": value,
        "projects": projects,
    }


def main(command: str, rest: list[str], cwd: str) -> int:
    report = command == "impact-report"
    try:
        args = _parser(report).parse_intermixed_args(rest)
    except SystemExit as exit_status:
        return int(exit_status.code)
    try:
        if not report:
            result = _collect(args, cwd, not args.json)
            print(json.dumps(result, separators=(",", ":")) if args.json else result)
            return 0
        from wingbox import impact_report

        if len(args.files) == 1 and (args.files[0] == "-" or args.files[0].lower().endswith(".json")):
            if args.repo or args.search is not None or args.diff is not None or args.depth is not None:
                raise ValueError("a saved audit already defines the files and depth")
            source = args.files[0]
            text = sys.stdin.read() if source == "-" else Path(cwd, source).read_text(encoding="utf-8-sig")
            audit = impact_report.read_snapshot(text)
            base = Path(cwd)
        else:
            audit = _collect(args, cwd, False)
            base = Path(audit["projects"][0]["root"])
        destination = Path(cwd, args.output) if args.output else base / ".wingbox/impact.html"
        impact_report.write(audit, Path(os.path.abspath(destination)), args.open)
        return 0
    except (OSError, ValueError, RecursionError) as error:
        print(f"[wingbox {command}] {error}", file=sys.stderr)
        return 1
