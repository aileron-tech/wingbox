"""Static test-resource dependency extractor for JS and TS test files.

Detects literal local file reads such as `readFileSync(new URL('./fixture.vue', import.meta.url))`
and `readFileSync(path.resolve(__dirname, './fixture.vue'))` without creating runtime import edges,
guessing dynamic paths, or following external URLs.
"""
from __future__ import annotations

import os
import posixpath
from typing import TYPE_CHECKING, Mapping, Optional

if TYPE_CHECKING:
    from tree_sitter import Node

from ..typescript.parser import _node_text
from .ast_utils import call_args, call_callee_name, collect_const_strings, resolve_string_or_const, unwrap_expr

_TEST_EXT_MARKERS: tuple[str, ...] = (
    ".spec.js", ".spec.mjs", ".spec.cjs", ".spec.jsx", ".spec.ts", ".spec.mts", ".spec.cts", ".spec.tsx",
    ".test.js", ".test.mjs", ".test.cjs", ".test.jsx", ".test.ts", ".test.mts", ".test.cts", ".test.tsx",
)
_TEST_DIR_SEGMENTS: frozenset[str] = frozenset({"test", "tests", "__tests__", "spec", "specs"})
_READ_FILE_CALLEES: frozenset[str] = frozenset(
    {
        "readFileSync", "fs.readFileSync", "readFile", "fs.readFile",
        "promises.readFile", "fsPromises.readFile", "fs.promises.readFile",
    }
)
_JOIN_RESOLVE_CALLEES: frozenset[str] = frozenset(
    {"join", "path.join", "posix.join", "resolve", "path.resolve", "posix.resolve"}
)
_EXTERNAL_PREFIXES: tuple[str, ...] = (
    "http:", "https:", "data:", "blob:", "ftp:", "mailto:", "javascript:", "about:", "ws:", "wss:",
)


def is_js_ts_test_path(path: str) -> bool:
    """Return True when `path` is a JavaScript or TypeScript test file."""
    norm = path.replace("\\", "/")
    lower_base = os.path.basename(norm).lower()
    if lower_base.endswith(_TEST_EXT_MARKERS):
        return True
    segments = [seg.lower() for seg in norm.split("/")[:-1] if seg]
    return any(seg in _TEST_DIR_SEGMENTS for seg in segments)


def _is_safe_relative_literal(raw: str) -> bool:
    trimmed = raw.strip()
    if not trimmed or "://" in trimmed or trimmed.startswith("//"):
        return False
    lowered = trimmed.lower()
    if lowered.startswith(_EXTERNAL_PREFIXES) or lowered.startswith("file:"):
        return False
    if "?" in trimmed or "#" in trimmed:
        return False
    return not os.path.isabs(trimmed)


def _eval_new_url_literal(
    new_node: "Node", source_dir: str, const_strings: Mapping[str, str],
) -> Optional[str]:
    ctor = unwrap_expr(new_node.child_by_field_name("constructor"))
    if ctor is None or _node_text(ctor) != "URL":
        return None
    args_node = new_node.child_by_field_name("arguments")
    args = [unwrap_expr(c) or c for c in args_node.named_children if c.type != "comment"] if args_node else []
    if len(args) != 2 or _node_text(args[1]).strip() != "import.meta.url":
        return None
    rel_lit, _ = resolve_string_or_const(args[0], const_strings)
    if rel_lit is None or not _is_safe_relative_literal(rel_lit):
        return None
    norm_rel = posixpath.normpath(rel_lit.replace("\\", "/"))
    return os.path.normpath(os.path.join(source_dir, *norm_rel.split("/")))


def _eval_local_path_expr(
    expr: "Node | None",
    source_dir: str,
    const_strings: Mapping[str, str],
    const_paths: Mapping[str, str],
    depth: int = 0,
) -> Optional[str]:
    target = unwrap_expr(expr)
    if target is None or depth > 6:
        return None
    if target.type == "identifier":
        ident = _node_text(target)
        if ident == "__dirname":
            return source_dir
        return const_paths.get(ident)
    if target.type == "member_expression":
        if _node_text(target) == "import.meta.dirname":
            return source_dir
        obj = unwrap_expr(target.child_by_field_name("object"))
        prop = target.child_by_field_name("property")
        if obj is not None and prop is not None and _node_text(prop) == "pathname" and obj.type == "new_expression":
            return _eval_new_url_literal(obj, source_dir, const_strings)
        return None
    if target.type == "new_expression":
        return _eval_new_url_literal(target, source_dir, const_strings)
    if target.type == "call_expression":
        return _eval_call_resource(target, source_dir, const_strings, const_paths, depth)
    return None


def _eval_call_resource(
    call_node: "Node",
    source_dir: str,
    const_strings: Mapping[str, str],
    const_paths: Mapping[str, str],
    depth: int,
) -> Optional[str]:
    callee = call_callee_name(call_node)
    args = call_args(call_node)
    if callee in ("fileURLToPath", "url.fileURLToPath") and len(args) == 1:
        if _node_text(args[0]).strip() == "import.meta.url":
            return os.path.join(source_dir, "__self__")
        return _eval_local_path_expr(args[0], source_dir, const_strings, const_paths, depth + 1)
    if callee in ("dirname", "path.dirname", "posix.dirname") and len(args) == 1:
        inner = _eval_local_path_expr(args[0], source_dir, const_strings, const_paths, depth + 1)
        return os.path.dirname(inner) if inner is not None else None
    if callee in _JOIN_RESOLVE_CALLEES and len(args) >= 2:
        base = _eval_local_path_expr(args[0], source_dir, const_strings, const_paths, depth + 1)
        if base is None:
            return None
        current = base
        for seg_node in args[1:]:
            seg, _ = resolve_string_or_const(seg_node, const_strings)
            if seg is None or not _is_safe_relative_literal(seg):
                return None
            current = os.path.normpath(os.path.join(current, *seg.replace("\\", "/").split("/")))
        return current
    return None


def _collect_const_paths(root: "Node", source_dir: str, const_strings: Mapping[str, str]) -> dict[str, str]:
    paths: dict[str, str] = {}
    ambiguous: set[str] = set()
    todo = [root]
    while todo:
        node = todo.pop()
        if node.type == "lexical_declaration" and any(c.type == "const" for c in node.children):
            for decl in node.named_children:
                if decl.type != "variable_declarator":
                    continue
                name_n = decl.child_by_field_name("name")
                if name_n is None or name_n.type != "identifier":
                    continue
                vname = _node_text(name_n)
                if vname in ambiguous:
                    continue
                resolved = _eval_local_path_expr(decl.child_by_field_name("value"), source_dir, const_strings, paths)
                if resolved is None:
                    if vname in paths:
                        del paths[vname]
                        ambiguous.add(vname)
                elif vname in paths and paths[vname] != resolved:
                    del paths[vname]
                    ambiguous.add(vname)
                else:
                    paths[vname] = resolved
        todo.extend(reversed(node.named_children))
    return paths


def extract_static_test_resources(root: "Node", path: str) -> list[tuple[str, int]]:
    """Return `(resolved_abs_path, 1_based_line)` for static local file reads in a JS/TS test file."""
    if not path or not is_js_ts_test_path(path):
        return []
    source_dir = os.path.normpath(os.path.dirname(os.path.abspath(path)))
    const_strings = collect_const_strings(root)
    const_paths = _collect_const_paths(root, source_dir, const_strings)
    found: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()

    todo = [root]
    while todo:
        node = todo.pop()
        if node.type == "call_expression" and call_callee_name(node) in _READ_FILE_CALLEES:
            args = call_args(node)
            if args:
                resolved = _eval_local_path_expr(args[0], source_dir, const_strings, const_paths)
                if resolved is not None:
                    item = (resolved, node.start_point[0] + 1)
                    if item not in seen:
                        seen.add(item)
                        found.append(item)
        todo.extend(reversed(node.named_children))
    return found
