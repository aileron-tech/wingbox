"""Source-level TypeScript calls, local effects and recursion diagnostics."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from pathlib import Path
import sys
from typing import Iterable

from tree_sitter import Node, Parser

from lang.typescript.parser import _node_text as text, _ts_lang, _tsx_lang, parse_tree
from . import inspections
from .mutations import memory_edges
from .behavior_syntax import calls_in, name, scopes


@dataclass(frozen=True)
class Relation:
    file: str
    line: int
    source: str
    target: str
    kind: str
    basis: str = "static"


@dataclass(frozen=True)
class Finding:
    file: str
    line: int
    owner: str
    code: str
    message: str


def _direct_await(call: Node) -> Node | None:
    node = call.parent
    if node is None or node.type != "await_expression":
        return None
    while node.parent and node.parent.type in {
        "expression_statement", "variable_declarator", "lexical_declaration", "return_statement"
    }:
        node = node.parent
    if node.parent and node.parent.type == "statement_block":
        return node
    return None


def _site(path: str, node: Node) -> str:
    return f"{path}:{node.start_point.row + 1}:{node.start_point.column + 1}"


def _inspect(path: str, source: str, relations: list[Relation], findings: list[Finding]) -> bool:
    language = _tsx_lang() if path.endswith(".tsx") else _ts_lang()
    parser = Parser(language)
    original = source.encode()
    tree = parse_tree(parser, original)
    functions = list(scopes(tree.root_node))
    groups = [(scope, list(calls_in(scope))) for scope in functions]
    anchors: list[tuple[Node, str]] = []
    for scope, calls in groups:
        owner = text(scope.child_by_field_name("name")) or "<module>"
        anchor = _site(path, scope) + "#" + owner
        anchors.append((scope, anchor))
        last: dict[int, tuple[int, str]] = {}
        for call in calls:
            symbol = name(call)
            if not symbol:
                continue
            point = _site(path, call) + "#" + symbol
            line = call.start_point.row + 1
            relations.append(Relation(path, line, anchor, point, "calls"))
            statement = _direct_await(call)
            if statement and statement.parent:
                key = statement.parent.id
                previous = last.get(key)
                if previous and previous[0] <= statement.start_byte:
                    relations.append(Relation(path, line, previous[1], point, "happens-before"))
                last[key] = (statement.end_byte, point)
    if not tree.root_node.has_error:
        for line, origin, destination, kind in dict.fromkeys(memory_edges(path, anchors)):
            relations.append(Relation(path, line, origin, destination, kind))
            if kind == "recursion":
                count = destination.count(" -> ")
                unit = "call" if count == 1 else "calls"
                findings.append(Finding(
                    path, line, origin.rsplit("#", 1)[-1], "recursion-depth",
                    f"Recursive path {destination} ({count} {unit} per cycle). "
                    "Maximum depth unknown. Unbounded synchronous recursion risks stack overflow."
                ))
    return not tree.root_node.has_error


def _eligible(path: str) -> bool:
    return (path.endswith((".ts", ".tsx")) and not path.endswith(".d.ts")
            and not inspections.is_affected_test_file(path)
            and not any(p.startswith(".") or p == "node_modules" for p in Path(path).parts))


def _sources(root: str, cwd: str, files: list[str] | None, diff: str | None) -> Iterable[tuple[str, str]]:
    if files == ["-"] and diff is None:
        raw = json.load(sys.stdin)
        if not isinstance(raw, dict):
            raise ValueError("expected a map of virtual paths to source")
        for path, content in sorted(raw.items()):
            if (not isinstance(content, str) or not path or Path(path).is_absolute()
                    or ".." in Path(path).parts or not _eligible(path)):
                raise ValueError("expected relative TypeScript production paths and text")
            yield path, content
        return
    if files is None and diff is None:
        graph, error = inspections._load_code_graph(root)
        if graph is None:
            raise ValueError(error)
        paths, _, _ = inspections._edges_from_graph(graph)
    else:
        paths = [inspections._to_repo_relative(root, item, cwd=cwd) for item in files or []]
        if diff is not None:
            paths.extend(inspections._git_diff_files(root, diff))
    for path in sorted(set(paths)):
        if not _eligible(path):
            continue
        target = (Path(root) / path).resolve()
        target.relative_to(Path(root).resolve())
        yield path, target.read_text(encoding="utf-8")


def run(root: str, cwd: str, files: list[str] | None, diff: str | None,
        fmt: str | None, strict: bool) -> int:
    relations: list[Relation] = []
    findings: list[Finding] = []
    checked: list[str] = []
    incomplete: list[str] = []
    try:
        for path, content in _sources(root, cwd, files, diff):
            if not _inspect(path, content, relations, findings):
                incomplete.append(path)
            checked.append(path)
    except (OSError, ValueError) as error:
        print(f"[wingbox inspect] {error}", file=sys.stderr)
        return 2
    report = {
        "checks": ["behavior"], "checkedFiles": checked, "incomplete": incomplete,
        "status": "partial" if incomplete or not checked else "inspected",
        "relations": [asdict(r) for r in relations], "findings": [asdict(f) for f in findings],
    }
    if fmt == "json":
        print(json.dumps(report, separators=(",", ":")))
    elif fmt == "human":
        for finding in findings:
            print(f"{finding.file}:{finding.line} {finding.code} {finding.message}")
        print(f"{len(checked)} files, {len(incomplete)} partial, {len(relations)} static relations")
    else:
        print("(behavior")
        for rel in relations:
            print(f"  ({rel.kind} {json.dumps(rel.source)} {json.dumps(rel.target)})")
        for warning in findings:
            print(f"  (warning {warning.code} {json.dumps(warning.file)} {warning.line} {json.dumps(warning.message)})")
        for file in incomplete:
            print(f"  (partial {json.dumps(file)})")
        print(")")
    return int(strict and bool(incomplete or not checked))
