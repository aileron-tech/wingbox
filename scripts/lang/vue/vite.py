"""Static tree-sitter resolver configuration reader for Vite and Vue CLI projects."""
from __future__ import annotations

import os
import posixpath
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Optional
from urllib.parse import urlparse

if TYPE_CHECKING:
    from tree_sitter import Node

from ..typescript.parser import _node_text, _ts_lang, _tsx_lang
from .ast_utils import call_args, call_callee_name, object_prop, prop_key_name, string_literal, unwrap_expr

VITE_CONFIG_NAMES: tuple[str, ...] = (
    "vite.config.js", "vite.config.mjs", "vite.config.cjs",
    "vite.config.ts", "vite.config.mts", "vite.config.cts",
    "vue.config.js", "vue.config.mjs", "vue.config.cjs",
)

_INDEXED_VITE_EXTENSIONS: frozenset[str] = frozenset(
    {".mjs", ".js", ".mts", ".ts", ".jsx", ".tsx", ".cjs", ".cts", ".vue"}
)
_JOIN_CALLEES: frozenset[str] = frozenset({"join", "path.join", "posix.join"})
_RESOLVE_CALLEES: frozenset[str] = _JOIN_CALLEES | frozenset({"resolve", "path.resolve", "posix.resolve"})


@dataclass(frozen=True)
class ViteResolveOptions:
    config_directory: str
    aliases: tuple[tuple[str, tuple[str, ...]], ...]
    extensions: Optional[tuple[str, ...]] = None


@dataclass(frozen=True)
class _PathHelper:
    param: str
    body: "Node"


@dataclass
class _EvalState:
    config_dir: str
    consts: dict[str, str] = field(default_factory=dict)
    helpers: dict[str, _PathHelper] = field(default_factory=dict)
    local_objects: dict[str, "Node"] = field(default_factory=dict)
    config_obj: Optional["Node"] = None


def _returned_object(fn_or_body: "Node | None") -> "Node | None":
    target = unwrap_expr(fn_or_body)
    if target is None:
        return None
    if target.type == "object":
        return target
    if target.type in ("arrow_function", "function_expression", "function"):
        return _returned_object(target.child_by_field_name("body"))
    if target.type == "statement_block":
        return _returned_from_block(target)
    if target.type == "call_expression" and call_callee_name(target) in ("defineConfig", "mergeConfig"):
        return _returned_from_call_args(call_args(target))
    return None


def _returned_from_block(block: "Node") -> "Node | None":
    for stmt in block.named_children:
        if stmt.type == "return_statement":
            for child in stmt.named_children:
                obj = _returned_object(child)
                if obj is not None:
                    return obj
    return None

def _returned_from_call_args(args: list["Node"]) -> "Node | None":
    for arg in reversed(args):
        obj = _returned_object(arg)
        if obj is not None:
            return obj
    return None


def _eval_path_expr(
    node: "Node | None", state: _EvalState,
    bound_params: Optional[dict[str, str]] = None, depth: int = 0,
) -> Optional[str]:
    target = unwrap_expr(node)
    if target is None or depth > 8:
        return None
    lit = string_literal(target)
    if lit is not None:
        return lit
    if target.type == "identifier":
        return _eval_identifier(target, state, bound_params)
    if target.type == "member_expression":
        return _eval_member_path(target, state, bound_params, depth)
    if target.type == "new_expression":
        return _eval_new_url(target, state, bound_params, depth)
    if target.type == "binary_expression":
        return _eval_concat(target, state, bound_params, depth)
    if target.type == "call_expression":
        return _eval_call_path(target, state, bound_params, depth)
    return None


def _eval_identifier(
    node: "Node", state: _EvalState, bound_params: Optional[dict[str, str]],
) -> Optional[str]:
    ident = _node_text(node)
    if bound_params and ident in bound_params:
        return bound_params[ident]
    if ident == "__dirname":
        return state.config_dir
    return state.consts.get(ident)


def _eval_member_path(
    node: "Node", state: _EvalState, bound_params: Optional[dict[str, str]], depth: int,
) -> Optional[str]:
    if _node_text(node) == "import.meta.dirname":
        return state.config_dir
    obj = unwrap_expr(node.child_by_field_name("object"))
    prop = node.child_by_field_name("property")
    if obj is not None and prop is not None and _node_text(prop) == "pathname" and obj.type == "new_expression":
        return _eval_new_url(obj, state, bound_params, depth + 1)
    return None


def _eval_concat(
    node: "Node", state: _EvalState, bound_params: Optional[dict[str, str]], depth: int,
) -> Optional[str]:
    if not any(_node_text(c) == "+" for c in node.children):
        return None
    left = _eval_path_expr(node.child_by_field_name("left"), state, bound_params, depth + 1)
    right = _eval_path_expr(node.child_by_field_name("right"), state, bound_params, depth + 1)
    return (left + right) if left is not None and right is not None else None


def _eval_call_path(
    node: "Node", state: _EvalState, bound_params: Optional[dict[str, str]], depth: int,
) -> Optional[str]:
    callee = call_callee_name(node)
    args = call_args(node)
    if callee == "process.cwd":
        return state.config_dir
    if callee in ("fileURLToPath", "url.fileURLToPath") and len(args) == 1:
        return _eval_path_expr(args[0], state, bound_params, depth + 1)
    if callee in ("dirname", "path.dirname", "posix.dirname") and len(args) == 1:
        inner = _eval_path_expr(args[0], state, bound_params, depth + 1)
        return os.path.dirname(inner) if inner is not None else None
    if callee in state.helpers and len(args) == 1:
        return _eval_helper_call(state.helpers[callee], args[0], state, bound_params, depth)
    if callee in _RESOLVE_CALLEES and args:
        return _join_evaluated_args(callee, args, state, bound_params, depth)
    return None


def _eval_helper_call(
    helper: _PathHelper, arg_node: "Node", state: _EvalState,
    bound_params: Optional[dict[str, str]], depth: int,
) -> Optional[str]:
    arg_val = _eval_path_expr(arg_node, state, bound_params, depth + 1)
    if arg_val is None:
        return None
    merged = dict(bound_params or {})
    merged[helper.param] = arg_val
    return _eval_path_expr(helper.body, state, merged, depth + 1)


def _join_evaluated_args(
    callee: str, args: list["Node"], state: _EvalState,
    bound_params: Optional[dict[str, str]], depth: int,
) -> Optional[str]:
    current = state.config_dir
    for index, arg in enumerate(args):
        part = _eval_path_expr(arg, state, bound_params, depth + 1)
        if part is None:
            return None
        norm_part = part.replace("\\", "/")
        if os.path.isabs(part):
            current = os.path.normpath(part)
        elif index == 0 and callee in _JOIN_CALLEES:
            current = os.path.normpath(os.path.join(state.config_dir, *norm_part.split("/")))
        else:
            current = os.path.normpath(os.path.join(current, *norm_part.split("/")))
    return current


def _eval_new_url(
    new_node: "Node", state: _EvalState, bound_params: Optional[dict[str, str]], depth: int,
) -> Optional[str]:
    ctor = unwrap_expr(new_node.child_by_field_name("constructor"))
    if ctor is None or _node_text(ctor) != "URL":
        return None
    args_node = new_node.child_by_field_name("arguments")
    args = [unwrap_expr(c) or c for c in args_node.named_children if c.type != "comment"] if args_node else []
    if len(args) < 2 or "import.meta.url" not in _node_text(args[1]):
        return None
    rel = _eval_path_expr(args[0], state, bound_params, depth + 1)
    if rel is None:
        return None
    parsed = urlparse(rel)
    normalized = posixpath.normpath(parsed.path if parsed.scheme else rel)
    return os.path.normpath(os.path.join(state.config_dir, *normalized.split("/")))


def _to_absolute_target(raw_target: str, config_dir: str) -> str:
    if os.path.isabs(raw_target):
        return os.path.normpath(raw_target)
    return os.path.normpath(os.path.join(config_dir, *raw_target.replace("\\", "/").split("/")))

def _alias_entries_for_pair(find_key: str, abs_target: str) -> list[tuple[str, tuple[str, ...]]]:
    key = find_key.strip()
    if not key:
        return []
    if key.endswith("/*"):
        return [(key, (abs_target if abs_target.endswith("*") else os.path.join(abs_target, "*"),))]
    if key.endswith("/"):
        return [(f"{key}*", (os.path.join(abs_target, "*"),))]
    return [(f"{key}/*", (os.path.join(abs_target, "*"),)), (key, (abs_target,))]

def _extract_helper(fn_node: "Node") -> Optional[_PathHelper]:
    param_name = _single_param_name(fn_node)
    body = unwrap_expr(fn_node.child_by_field_name("body"))
    if param_name is None or body is None:
        return None
    if body.type != "statement_block":
        return _PathHelper(param_name, body)
    for stmt in body.named_children:
        if stmt.type == "return_statement" and stmt.named_children:
            return _PathHelper(param_name, unwrap_expr(stmt.named_children[0]) or stmt.named_children[0])
    return None


def _single_param_name(fn_node: "Node") -> Optional[str]:
    param_node = fn_node.child_by_field_name("parameter")
    if param_node is not None and param_node.type == "identifier":
        return _node_text(param_node)
    params_node = fn_node.child_by_field_name("parameters")
    if params_node is None:
        return None
    names: list[str] = []
    for child in params_node.named_children:
        if child.type == "identifier":
            names.append(_node_text(child))
        elif child.type in ("required_parameter", "optional_parameter"):
            pat = child.child_by_field_name("pattern")
            if pat is not None and pat.type == "identifier":
                names.append(_node_text(pat))
    return names[0] if len(names) == 1 else None


def _record_top_statement(stmt: "Node", state: _EvalState) -> None:
    target = stmt
    is_default = False
    if stmt.type == "export_statement":
        is_default = any(c.type == "default" for c in stmt.children)
        named = [c for c in stmt.named_children if c.type != "comment"]
        target = named[0] if named else stmt

    if target.type in ("lexical_declaration", "variable_declaration"):
        _record_variable_decls(target, state)
    elif target.type == "function_declaration":
        name_node = target.child_by_field_name("name")
        helper = _extract_helper(target)
        if name_node is not None and helper is not None:
            state.helpers[_node_text(name_node)] = helper

    if is_default:
        state.config_obj = _resolve_exported_config(target, state) or state.config_obj
    elif stmt.type == "expression_statement" and stmt.named_children:
        _record_cjs_export(unwrap_expr(stmt.named_children[0]), state)


def _record_variable_decls(decl_list: "Node", state: _EvalState) -> None:
    for decl in decl_list.named_children:
        if decl.type != "variable_declarator":
            continue
        name_node = decl.child_by_field_name("name")
        val_node = unwrap_expr(decl.child_by_field_name("value"))
        if name_node is None or name_node.type != "identifier" or val_node is None:
            continue
        ident = _node_text(name_node)
        if val_node.type in ("arrow_function", "function_expression", "function"):
            helper = _extract_helper(val_node)
            if helper is not None:
                state.helpers[ident] = helper
                continue
        obj_candidate = _returned_object(val_node)
        if obj_candidate is not None:
            state.local_objects[ident] = obj_candidate
            continue
        evaluated = _eval_path_expr(val_node, state)
        if evaluated is not None:
            state.consts[ident] = _to_absolute_target(evaluated, state.config_dir)


def _resolve_exported_config(target: "Node | None", state: _EvalState) -> Optional["Node"]:
    expr = unwrap_expr(target)
    if expr is None:
        return None
    if expr.type == "identifier" and _node_text(expr) in state.local_objects:
        return state.local_objects[_node_text(expr)]
    return _returned_object(expr)

def _record_cjs_export(expr: "Node | None", state: _EvalState) -> None:
    if expr is not None and expr.type == "assignment_expression":
        if _node_text(expr.child_by_field_name("left")).strip() in ("module.exports", "exports.default"):
            state.config_obj = _resolve_exported_config(expr.child_by_field_name("right"), state) or state.config_obj

def _find_resolve_object(config_obj: "Node") -> Optional["Node"]:
    resolve_obj = object_prop(config_obj, "resolve")
    if resolve_obj is not None and resolve_obj.type == "object":
        return resolve_obj
    webpack_body = _returned_object(object_prop(config_obj, "configureWebpack"))
    nested = object_prop(webpack_body, "resolve") if webpack_body is not None else None
    return nested if nested is not None and nested.type == "object" else None

def _read_alias_entries(alias_node: "Node | None", state: _EvalState) -> list[tuple[str, tuple[str, ...]]]:
    if alias_node is not None and alias_node.type == "object":
        return _read_object_aliases(alias_node, state)
    if alias_node is not None and alias_node.type == "array":
        return _read_array_aliases(alias_node, state)
    return []

def _read_object_aliases(obj_node: "Node", state: _EvalState) -> list[tuple[str, tuple[str, ...]]]:
    entries: list[tuple[str, tuple[str, ...]]] = []
    for child in obj_node.named_children:
        if child.type == "pair":
            key, val = prop_key_name(child), _eval_path_expr(child.child_by_field_name("value"), state)
            if key and val is not None:
                entries.extend(_alias_entries_for_pair(key, _to_absolute_target(val, state.config_dir)))
    return entries

def _read_array_aliases(arr_node: "Node", state: _EvalState) -> list[tuple[str, tuple[str, ...]]]:
    entries: list[tuple[str, tuple[str, ...]]] = []
    for item in arr_node.named_children:
        item_obj = unwrap_expr(item)
        if item_obj is not None and item_obj.type == "object":
            fk = _extract_find_key(object_prop(item_obj, "find"))
            val = _eval_path_expr(object_prop(item_obj, "replacement"), state)
            if fk and val is not None:
                entries.extend(_alias_entries_for_pair(fk, _to_absolute_target(val, state.config_dir)))
    return entries

def _extract_find_key(find_node: "Node | None") -> Optional[str]:
    lit = string_literal(find_node)
    if lit is not None or find_node is None or find_node.type != "regex":
        return lit
    raw_pat = _node_text(find_node.child_by_field_name("pattern")).strip()
    if raw_pat.startswith("^") and all(ch.isalnum() or ch in "@_-/\\." for ch in raw_pat[1:]):
        return raw_pat[1:].replace("\\/", "/")
    return None

def _read_extensions(ext_node: "Node | None") -> Optional[tuple[str, ...]]:
    if ext_node is None or ext_node.type != "array":
        return None
    parsed: list[str] = []
    for elem in ext_node.named_children:
        lit = string_literal(elem)
        if lit and lit.startswith(".") and lit in _INDEXED_VITE_EXTENSIONS and lit not in parsed:
            parsed.append(lit)
    return tuple(parsed) if parsed else None


def load_vite_resolve_options(config_path: str) -> Optional[ViteResolveOptions]:
    """Parse a Vite or Vue CLI config file statically and return its resolve options."""
    try:
        with open(config_path, "r", encoding="utf-8", errors="replace") as handle:
            content = handle.read()
    except OSError:
        return None
    if "resolve" not in content and "alias" not in content and "extensions" not in content:
        return None

    from tree_sitter import Parser as _TsParser

    config_dir = os.path.normpath(os.path.dirname(os.path.abspath(config_path)))
    lang = _ts_lang() if config_path.endswith((".ts", ".mts", ".cts")) else _tsx_lang()
    root = _TsParser(lang).parse(content.encode("utf-8")).root_node

    state = _EvalState(config_dir=config_dir, consts={"__dirname": config_dir})
    for stmt in root.named_children:
        _record_top_statement(stmt, state)
    if state.config_obj is None:
        return None
    resolve_obj = _find_resolve_object(state.config_obj)
    if resolve_obj is None:
        return None

    alias_entries = _read_alias_entries(object_prop(resolve_obj, "alias"), state)
    extensions = _read_extensions(object_prop(resolve_obj, "extensions"))
    if not alias_entries and extensions is None:
        return None
    return ViteResolveOptions(config_dir, tuple(alias_entries), extensions)
