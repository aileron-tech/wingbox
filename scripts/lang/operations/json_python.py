"""Resolve direct Python json loads and literal subscript chains."""
from __future__ import annotations

import ast

from .json_refs import Binding, Reader


def _name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        return node.value.id + "." + node.attr
    return ""


def _open(node: ast.expr) -> str:
    if isinstance(node, ast.Call) and node.args and _name(node.func) in ("open", "Path", "pathlib.Path"):
        arg = node.args[0]
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            return arg.value
    return ""


def _load(call: ast.Call, streams: dict[str, str]) -> str:
    if not call.args:
        return ""
    arg = call.args[0]
    if _name(call.func) == "json.load":
        return streams.get(arg.id, "") if isinstance(arg, ast.Name) else _open(arg)
    if _name(call.func) == "json.loads" and isinstance(arg, ast.Call):
        if isinstance(arg.func, ast.Attribute) and arg.func.attr == "read_text":
            return _open(arg.func.value)
    return ""


def _access(reader: Reader, scope: dict[str, Binding | None], value: ast.expr) -> Binding | None:
    chain = []
    while isinstance(value, ast.Subscript):
        if not isinstance(value.slice, ast.Constant) or type(value.slice.value) not in (str, int):
            return None
        chain.append((value.slice.value, value.slice.lineno))
        value = value.value
    if not isinstance(value, ast.Name):
        return None
    binding = scope.get(value.id)
    for key, line in reversed(chain):
        binding = reader.field(binding, key, line)
    return binding


def collect(reader: Reader, text: str) -> None:
    try:
        tree = ast.parse(text)
    except (ValueError, SyntaxError, RecursionError):
        return
    scope: dict[str, Binding | None] = {}
    streams: dict[str, str] = {}
    todo: list[tuple[ast.AST, dict[str, Binding | None], dict[str, str]]] = [(tree, scope, streams)]
    while todo:
        node, scope, streams = todo.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            scope, streams = scope.copy(), streams.copy()
            for arg in (*node.args.args, *node.args.kwonlyargs, *node.args.posonlyargs):
                scope.pop(arg.arg, None)
                streams.pop(arg.arg, None)
        elif isinstance(node, ast.withitem) and isinstance(node.optional_vars, ast.Name):
            streams[node.optional_vars.id] = _open(node.context_expr)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value:
            target = node.targets[0] if isinstance(node, ast.Assign) else node.target
            value = node.value
            if isinstance(target, ast.Name):
                if isinstance(value, ast.Call):
                    scope[target.id] = reader.load(_load(value, streams), value.lineno)
                else:
                    scope[target.id] = _access(reader, scope, value)
        elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load):
            _access(reader, scope, node)
            continue
        todo.extend((child, scope, streams) for child in reversed(list(ast.iter_child_nodes(node))))
