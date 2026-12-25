"""Static polyglot Behavioral Graph IR extractor (Python, Go, TypeScript).

Pure offline AST / tree-sitter lowering. NEVER executes user source code.
"""

from __future__ import annotations

import ast
import json
import os
import pathlib
import re
import signal
import sys
import threading
import time
from typing import Any

from tree_sitter import Language, Node, Parser
import tree_sitter_go
import tree_sitter_typescript

_GO_LANG = Language(tree_sitter_go.language())
_TS_LANG = Language(tree_sitter_typescript.language_typescript())
_TSX_LANG = Language(tree_sitter_typescript.language_tsx())

_THREAD_PARSERS = threading.local()


def _go_parser() -> Parser:
    p = getattr(_THREAD_PARSERS, "go", None)
    if p is None:
        p = Parser(_GO_LANG)
        _THREAD_PARSERS.go = p
    return p


def _ts_parser() -> Parser:
    p = getattr(_THREAD_PARSERS, "ts", None)
    if p is None:
        p = Parser(_TS_LANG)
        _THREAD_PARSERS.ts = p
    return p


def _tsx_parser() -> Parser:
    p = getattr(_THREAD_PARSERS, "tsx", None)
    if p is None:
        p = Parser(_TSX_LANG)
        _THREAD_PARSERS.tsx = p
    return p


class _ParserProxy:
    def __init__(self, getter: Any) -> None:
        self._getter = getter

    def parse(self, data: bytes) -> Any:
        return self._getter().parse(data)


_GO_PARSER: Any = _ParserProxy(_go_parser)
_TS_PARSER: Any = _ParserProxy(_ts_parser)
_TSX_PARSER: Any = _ParserProxy(_tsx_parser)


class _Builder:
    def __init__(self) -> None:
        self.nodes: dict[str, dict[str, Any]] = {}
        self._counter = 0
        self.loop_depth = 0
        self.retry_loop_depth = 0
        self.timeout_depth = 0
        self.closure_fields: set[str] = set()
        self.owner_procs: set[str] = set()
        self.regex_consts: dict[str, tuple[str, str]] = {}
        self.set_consts: dict[str, list[Any]] = {}

    def fresh(self, prefix: str = "n") -> str:
        self._counter += 1
        return f"{prefix}{self._counter}"

    def add(self, node: dict[str, Any]) -> str:
        if node.get("kind") in {"call_external", "call_internal"}:
            if self.loop_depth > 0:
                node = {**node, "inLoop": True}
            if self.retry_loop_depth > 0:
                node = {**node, "inRetryLoop": True}
        if node.get("kind") == "call_external" and self.timeout_depth > 0:
            hint = str(node.get("argHint", ""))
            if "timeout" not in hint.lower():
                node = {**node, "argHint": _arg_hint(f"{hint}, Effect.timeoutOption" if hint else "Effect.timeoutOption")}
        nid = node["id"]
        self.nodes[nid] = node
        return nid


_RETRY_LOOP_IDENT_RE = re.compile(r"\b(?:attempt|attempts|retry|retries|tries|tryCount)\b", re.IGNORECASE)


def _py_is_retry_loop(stmt: ast.For | ast.AsyncFor | ast.While) -> bool:
    if isinstance(stmt, (ast.For, ast.AsyncFor)):
        if isinstance(stmt.target, ast.Name) and _RETRY_LOOP_IDENT_RE.search(stmt.target.id):
            return True
    elif isinstance(stmt, ast.While):
        if _RETRY_LOOP_IDENT_RE.search(ast.dump(stmt.test)):
            return True
    for child in stmt.body:
        if isinstance(child, ast.Try) and any(isinstance(n, ast.Return) for n in child.body):
            return True
    return False


def _ts_is_retry_loop(st: Node) -> bool:
    body = st.child_by_field_name("body")
    header_parts: list[str] = []
    for child in st.children:
        if body is not None and child.id == body.id:
            continue
        header_parts.append(_txt(child))
    if _RETRY_LOOP_IDENT_RE.search(" ".join(header_parts)):
        return True
    for sub in _ts_block_stmts(body):
        if sub.type == "try_statement":
            try_body = sub.child_by_field_name("body")
            if any(x.type == "return_statement" for x in _ts_block_stmts(try_body)):
                return True
    return False


def _go_is_retry_loop(st: Node) -> bool:
    body = st.child_by_field_name("body")
    header_parts: list[str] = []
    for child in st.children:
        if body is not None and child.id == body.id:
            continue
        header_parts.append(_txt(child))
    if _RETRY_LOOP_IDENT_RE.search(" ".join(header_parts)):
        return True
    for sub in _go_block_stmts(body):
        if sub.type == "if_statement":
            cond_txt = _txt(sub.child_by_field_name("condition"))
            if "err == nil" in cond_txt or "nil == err" in cond_txt:
                conseq = sub.child_by_field_name("consequence")
                if any(x.type == "return_statement" for x in _go_block_stmts(conseq)):
                    return True
    return False


def _lit(val: Any) -> dict[str, Any]:
    return {"op": "lit", "value": val}


def _field(name: str) -> dict[str, Any]:
    return {"op": "field", "name": name}


def _local(name: str) -> dict[str, Any]:
    return {"op": "local", "name": name}


def _ext_prop(path: str) -> dict[str, Any]:
    return {"op": "ext_prop", "path": path}


def _bin(kind: str, left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    return {"op": "bin", "kind": kind, "left": left, "right": right}


def _not(arg: dict[str, Any]) -> dict[str, Any]:
    return {"op": "not", "arg": arg}


def _prop(base: dict[str, Any], name: str) -> dict[str, Any]:
    return {"op": "prop", "base": base, "name": name}


# ============================================================================
# PYTHON LOWERING (stdlib ast -- 100% static, zero exec/eval)
# ============================================================================

def _py_scalar(node: ast.AST | None) -> tuple[bool, Any]:
    if isinstance(node, ast.Constant) and (
        node.value is None or isinstance(node.value, (bool, int, float, str))
    ):
        return True, node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        ok, v = _py_scalar(node.operand)
        if ok and isinstance(v, (int, float)) and not isinstance(v, bool):
            return True, -v
    return False, None


def _py_self_attr(node: ast.AST, self_name: str) -> str | None:
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == self_name
    ):
        return node.attr
    return None


def _py_attr_chain(node: ast.AST) -> list[str] | None:
    parts: list[str] = []
    cur: ast.AST = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return list(reversed(parts))
    return None


_PY_STR_OP_MAP: dict[str, str] = {
    "split": "split",
    "replace": "replace",
    "strip": "trim",
    "lstrip": "trimStart",
    "rstrip": "trimEnd",
    "startswith": "startsWith",
    "endswith": "endsWith",
    "lower": "toLowerCase",
    "upper": "toUpperCase",
    "join": "join",
}

_PY_IO_CLIENT_GET_RE = re.compile(
    r"(?:^|[._])(?:_?http|http_?client|requests|httpx|aiohttp|urllib|session|client|api|redis|cache|store|repo|repository|db|secrets|vault|s3|gcs|kv)$",
    re.IGNORECASE,
)


def _py_is_dict_get_expr(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call) or node.keywords:
        return False
    if not isinstance(node.func, ast.Attribute) or node.func.attr != "get":
        return False
    if not (1 <= len(node.args) <= 2):
        return False
    chain = _py_attr_chain(node.func.value)
    if chain and _PY_IO_CLIENT_GET_RE.search(".".join(chain)):
        return False
    # Treat as dict.get when key is a string literal OR explicit 2-arg default is provided
    if isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
        return True
    if len(node.args) == 2 and chain and not _PY_IO_CLIENT_GET_RE.search(chain[-1]):
        return True
    return False


def _py_is_str_op_call(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and not node.keywords
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _PY_STR_OP_MAP
        and len(node.args) <= 2
    )


def _py_is_super_call(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "super"
    )


def _py_expr(node: ast.AST, self_name: str, state_fields: set[str]) -> dict[str, Any]:
    ok, val = _py_scalar(node)
    if ok:
        return _lit(val)
    if isinstance(node, ast.Name):
        return _local(node.id)
    attr = _py_self_attr(node, self_name)
    if attr is not None:
        return _field(attr)
    chain = _py_attr_chain(node)
    if chain:
        if chain[0] == self_name and len(chain) >= 3 and chain[1] not in state_fields:
            return _ext_prop(".".join(chain[1:]))
        base: dict[str, Any] = _field(chain[1]) if chain[0] == self_name else _local(chain[0])
        start = 2 if chain[0] == self_name else 1
        for p in chain[start:]:
            base = _prop(base, p)
        return base
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return _not(_py_expr(node.operand, self_name, state_fields))
    if isinstance(node, ast.BoolOp):
        op = "&&" if isinstance(node.op, ast.And) else "||"
        cur = _py_expr(node.values[0], self_name, state_fields)
        for v in node.values[1:]:
            cur = _bin(op, cur, _py_expr(v, self_name, state_fields))
        return cur
    if isinstance(node, ast.Compare) and len(node.ops) == 1 and len(node.comparators) == 1:
        op_node = node.ops[0]
        if isinstance(op_node, (ast.In, ast.NotIn)):
            comp = node.comparators[0]
            if isinstance(comp, (ast.Tuple, ast.List, ast.Set)) and comp.elts:
                lhs_expr = _py_expr(node.left, self_name, state_fields)
                eq_op = "==" if isinstance(op_node, ast.In) else "!="
                join_op = "||" if isinstance(op_node, ast.In) else "&&"
                cur_cmp = _bin(eq_op, lhs_expr, _py_expr(comp.elts[0], self_name, state_fields))
                for elt in comp.elts[1:]:
                    cur_cmp = _bin(join_op, cur_cmp, _bin(eq_op, lhs_expr, _py_expr(elt, self_name, state_fields)))
                return cur_cmp
        op_map = {
            ast.Eq: "==",
            ast.NotEq: "!=",
            ast.Is: "==",
            ast.IsNot: "!=",
            ast.Lt: "<",
            ast.LtE: "<=",
            ast.Gt: ">",
            ast.GtE: ">=",
        }
        op = op_map.get(type(op_node))
        if op:
            return _bin(
                op,
                _py_expr(node.left, self_name, state_fields),
                _py_expr(node.comparators[0], self_name, state_fields),
            )
    if isinstance(node, ast.IfExp):
        return {
            "op": "str_op",
            "method": "ternary",
            "target": _py_expr(node.test, self_name, state_fields),
            "args": [
                _py_expr(node.body, self_name, state_fields),
                _py_expr(node.orelse, self_name, state_fields),
            ],
        }
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Name) and node.func.id == "len" and len(node.args) == 1:
            return _prop(_py_expr(node.args[0], self_name, state_fields), "length")
        if isinstance(node.func, ast.Name) and node.func.id == "dict" and node.keywords:
            d_fields: dict[str, dict[str, Any]] = {}
            for kw in node.keywords[:16]:
                if kw.arg is not None:
                    d_fields[kw.arg] = _py_expr(kw.value, self_name, state_fields)
            if d_fields:
                return {"op": "obj", "fields": d_fields}
        if _py_is_shallow_copy_call(node) and isinstance(node.func, ast.Attribute):
            return _py_expr(node.func.value, self_name, state_fields)
        if _py_is_dict_get_expr(node) and isinstance(node.func, ast.Attribute):
            return {
                "op": "subscript",
                "obj": _py_expr(node.func.value, self_name, state_fields),
                "key": _py_expr(node.args[0], self_name, state_fields),
                "strict": False,
                "default": _py_expr(node.args[1], self_name, state_fields) if len(node.args) >= 2 else _lit(None),
            }
        if _py_is_str_op_call(node) and isinstance(node.func, ast.Attribute):
            canon = _PY_STR_OP_MAP[node.func.attr]
            if canon == "join" and len(node.args) == 1:
                return {
                    "op": "str_op",
                    "method": "join",
                    "target": _py_expr(node.args[0], self_name, state_fields),
                    "args": [_py_expr(node.func.value, self_name, state_fields)],
                }
            return {
                "op": "str_op",
                "method": canon,
                "target": _py_expr(node.func.value, self_name, state_fields),
                "args": [_py_expr(a, self_name, state_fields) for a in node.args],
            }
        # Preserve nested Python calls (e.g. `not self.is_netmask()`, `int(x)`, `super().fn()`)
        # as structured `str_op` calls instead of collapsing to `lit(None)`.
        call_args = [_py_expr(a, self_name, state_fields) for a in node.args[:8]]
        if node.keywords:
            kw_obj: dict[str, dict[str, Any]] = {}
            for kw in node.keywords[:16]:
                k = kw.arg if kw.arg is not None else "**kwargs"
                kw_obj[k] = _py_expr(kw.value, self_name, state_fields)
            if kw_obj:
                call_args.append({"op": "obj", "fields": kw_obj})
        if isinstance(node.func, ast.Name):
            return {
                "op": "str_op",
                "method": "call",
                "target": _lit(node.func.id),
                "args": call_args,
            }
        if isinstance(node.func, ast.Attribute):
            if _py_is_super_call(node.func.value):
                return {
                    "op": "str_op",
                    "method": f"call:{node.func.attr}",
                    "target": _local("super"),
                    "args": call_args,
                }
            return {
                "op": "str_op",
                "method": f"call:{node.func.attr}",
                "target": _py_expr(node.func.value, self_name, state_fields),
                "args": call_args,
            }
    if isinstance(node, ast.JoinedStr):
        parts: list[dict[str, Any]] = []
        for val_node in node.values:
            if isinstance(val_node, ast.Constant) and isinstance(val_node.value, str):
                if val_node.value:
                    parts.append(_lit(val_node.value))
            elif isinstance(val_node, ast.FormattedValue):
                parts.append(_py_expr(val_node.value, self_name, state_fields))
        if not parts:
            return _lit("")
        cur_s = parts[0]
        for part in parts[1:]:
            cur_s = _bin("+", cur_s, part)
        return cur_s
    if isinstance(node, ast.BinOp):
        if isinstance(node.op, (ast.Add, ast.Sub)):
            op = "+" if isinstance(node.op, ast.Add) else "-"
            return _bin(
                op,
                _py_expr(node.left, self_name, state_fields),
                _py_expr(node.right, self_name, state_fields),
            )
        if isinstance(
            node.op,
            (ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.BitAnd, ast.BitOr, ast.BitXor, ast.LShift, ast.RShift),
        ):
            return {
                "op": "str_op",
                "method": f"op:{type(node.op).__name__}",
                "target": _py_expr(node.left, self_name, state_fields),
                "args": [_py_expr(node.right, self_name, state_fields)],
            }
    if isinstance(node, ast.Dict):
        if not node.keys:
            return {"op": "obj", "fields": {}}
        fields: dict[str, dict[str, Any]] = {}
        for k_node, v_node in zip(node.keys, node.values):
            if len(fields) >= 16:
                break
            if isinstance(k_node, ast.Constant) and isinstance(k_node.value, str) and v_node is not None:
                fields[k_node.value] = _py_expr(v_node, self_name, state_fields)
        if fields:
            return {"op": "obj", "fields": fields}
    if isinstance(node, (ast.List, ast.Tuple)):
        return {"op": "arr", "items": [_py_expr(elt, self_name, state_fields) for elt in node.elts[:32]]}
    if isinstance(node, ast.Subscript) and not isinstance(node.slice, ast.Slice):
        obj_e = _py_expr(node.value, self_name, state_fields)
        key_e = _py_expr(node.slice, self_name, state_fields)
        # Strict KeyError applies to direct string-key dictionary lookups (d["key"]).
        # Dynamic/numeric sequence indexing (arr[i], matrix[i][0]) stays non-strict
        # so unseeded symbolic/null containers do not trigger spurious TypeError aborts.
        is_strict = (
            key_e.get("op") == "lit"
            and isinstance(key_e.get("value"), str)
            and obj_e.get("op") != "subscript"
        )
        return {
            "op": "subscript",
            "obj": obj_e,
            "key": key_e,
            "strict": is_strict,
        }
    return _lit(None)


def _py_is_shallow_copy_call(node: ast.Call) -> bool:
    return (
        isinstance(node.func, ast.Attribute)
        and node.func.attr == "copy"
        and len(node.args) == 0
        and not node.keywords
    )


_PY_BUILTINS = {
    "len", "str", "int", "float", "bool", "list", "dict", "set", "tuple", "range",
    "enumerate", "isinstance", "issubclass", "type", "min", "max", "sum", "sorted",
    "reversed", "zip", "map", "filter", "any", "all", "print", "super", "repr",
    "abs", "round", "chr", "ord", "id", "hash", "hasattr", "getattr", "setattr",
    "Exception", "ValueError", "RuntimeError", "TypeError", "KeyError", "IndexError",
    "OSError", "FileNotFoundError", "NotImplementedError", "AssertionError",
}

_GO_BUILTINS = {
    "len", "cap", "make", "new", "append", "delete", "copy", "close", "panic",
    "recover", "print", "println", "string", "int", "int64", "int32", "uint",
    "float64", "float32", "bool", "byte", "rune", "error", "any",
}

_TS_BUILTINS = {
    "Error", "TypeError", "RangeError", "SyntaxError", "Number", "String", "Boolean",
    "Array", "Object", "Set", "Map", "WeakMap", "WeakSet", "Promise", "Date", "RegExp",
    "Symbol", "BigInt", "parseInt", "parseFloat", "isNaN", "isFinite", "encodeURIComponent",
    "decodeURIComponent", "JSON", "Math", "console", "setTimeout", "clearTimeout",
    "setInterval", "clearInterval", "trace", "logInfo", "logDebug", "logWarn", "logError",
    "logSuccess",
}

_PRIMITIVE_TYPES = {
    "str", "int", "float", "bool", "bytes", "None", "Any", "dict", "list", "set", "tuple",
    "string", "number", "boolean", "void", "null", "undefined", "unknown", "any", "never",
    "int64", "int32", "uint", "uint64", "float64", "float32", "byte", "rune", "error",
}


def _record_prop_write(written_props: dict[str, list[Any]], prop: str, val: Any) -> None:
    if not isinstance(val, (str, int, float)) or isinstance(val, bool):
        return
    bucket = written_props.setdefault(prop, [])
    if val not in bucket:
        bucket.append(val)


def _py_alias_target(expr: ast.AST, self_name: str, aliases: dict[str, str]) -> str | None:
    if isinstance(expr, ast.BoolOp) and isinstance(expr.op, ast.Or):
        for v in reversed(expr.values):
            t = _py_alias_target(v, self_name, aliases)
            if t:
                return t
    if isinstance(expr, ast.IfExp):
        return _py_alias_target(expr.orelse, self_name, aliases) or _py_alias_target(expr.body, self_name, aliases)
    chain = _py_attr_chain(expr)
    if chain and self_name and chain[0] == self_name and len(chain) >= 2:
        return ".".join(chain[1:])
    if isinstance(expr, ast.Name) and expr.id in aliases:
        return aliases[expr.id]
    return None


def _ext_call_node(
    nid: str,
    boundary: str,
    recv: str,
    meth: str,
    args: list[dict[str, Any]],
    normal_next: str,
    error_next: str,
    arg_hint: str = "",
    result_local: str | None = None,
    error_local: str | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": nid,
        "kind": "call_external",
        "boundary": boundary,
        "receiver": recv,
        "method": meth,
        "args": args,
        "normalNext": normal_next,
        "errorNext": error_next,
    }
    if arg_hint:
        out["argHint"] = arg_hint
    if result_local:
        out["resultLocal"] = result_local
    if error_local:
        out["errorLocal"] = error_local
    return out


def _arg_hint(raw: str) -> str:
    compact = " ".join(raw.split())
    return compact[:512]


def _py_extract_call(
    expr: ast.AST,
    self_name: str,
    state_fields: set[str],
    aliases: dict[str, str] | None = None,
) -> tuple[str, str, str, list[dict[str, Any]], bool, str] | None:
    if isinstance(expr, ast.Await):
        expr = expr.value
    if not isinstance(expr, ast.Call):
        return None
    if _py_is_dict_get_expr(expr) or _py_is_str_op_call(expr) or _py_is_shallow_copy_call(expr):
        return None
    args = [_py_expr(a, self_name, state_fields) for a in expr.args]
    if expr.keywords:
        kw_fields: dict[str, dict[str, Any]] = {}
        for kw in expr.keywords[:16]:
            key = kw.arg if kw.arg is not None else "**kwargs"
            kw_fields[key] = _py_expr(kw.value, self_name, state_fields)
        if kw_fields:
            args.append({"op": "obj", "fields": kw_fields})
    hint_parts: list[str] = []
    for a in expr.args:
        try:
            hint_parts.append(ast.unparse(a))
        except Exception:
            pass
    for kw in expr.keywords:
        try:
            if kw.arg is None:
                hint_parts.append(f"**{ast.unparse(kw.value)}")
            else:
                hint_parts.append(f"{kw.arg}={ast.unparse(kw.value)}")
        except Exception:
            pass
    arg_hint = _arg_hint(", ".join(hint_parts))
    if isinstance(expr.func, ast.Name):
        fn_name = expr.func.id
        if fn_name in _PY_BUILTINS:
            return None
        return (fn_name, "", fn_name, args, False, arg_hint)
    if isinstance(expr.func, ast.Attribute):
        super_parts: list[str] = []
        cur_f: ast.AST = expr.func
        while isinstance(cur_f, ast.Attribute):
            super_parts.append(cur_f.attr)
            cur_f = cur_f.value
        if _py_is_super_call(cur_f) and super_parts:
            super_parts.reverse()
            meth = super_parts[-1]
            recv = ".".join(["super", *super_parts[:-1]])
            return (f"{recv}.{meth}", recv, meth, args, False, arg_hint)
    chain = _py_attr_chain(expr.func)
    if not chain or len(chain) < 2:
        return None
    if self_name and chain[0] == self_name and len(chain) == 2:
        return (chain[1], self_name, chain[1], args, True, arg_hint)
    if self_name and chain[0] == self_name and len(chain) >= 3:
        recv = ".".join(chain[1:-1])
        meth = chain[-1]
        return (f"{recv}.{meth}", recv, meth, args, False, arg_hint)
    if aliases and chain[0] in aliases:
        head = aliases[chain[0]]
        rest = chain[1:-1]
        recv = ".".join([head, *rest]) if rest else head
        meth = chain[-1]
        return (f"{recv}.{meth}", recv, meth, args, False, arg_hint)
    recv = ".".join(chain[:-1])
    meth = chain[-1]
    return (f"{recv}.{meth}", recv, meth, args, False, arg_hint)


def _py_lift_kwarg_calls(
    call_expr: ast.AST,
    args: list[dict[str, Any]],
    b: _Builder,
    self_name: str,
    state_fields: set[str],
    outer_nid: str,
    error_next: str,
    aliases: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Lift nested calls/awaits inside Python keyword arguments into preceding CFG calls."""
    inner = call_expr.value if isinstance(call_expr, ast.Await) else call_expr
    if not isinstance(inner, ast.Call) or not inner.keywords or not args or args[-1].get("op") != "obj":
        return args, outer_nid
    kw_fields = dict(args[-1]["fields"])
    lifted: list[tuple[str, tuple[str, str, str, list[dict[str, Any]], bool, str]]] = []
    for kw in inner.keywords[:16]:
        if kw.arg is None:
            continue
        sub = _py_extract_call(kw.value, self_name, state_fields, aliases)
        if sub is not None:
            tmp = b.fresh("_kw")
            kw_fields[kw.arg] = _local(tmp)
            lifted.append((tmp, sub))
    if not lifted:
        return args, outer_nid
    updated_args = [*args[:-1], {"op": "obj", "fields": kw_fields}]
    cur = outer_nid
    for tmp, (boundary, recv, meth, sub_args, is_internal, sub_hint) in reversed(lifted):
        if not is_internal and recv == "" and meth in b.owner_procs:
            is_internal = True
        sub_nid = b.fresh("call")
        if is_internal:
            cur = b.add({
                "id": sub_nid,
                "kind": "call_internal",
                "proc": meth,
                "args": sub_args,
                "resultLocal": tmp,
                "normalNext": cur,
                "errorNext": error_next,
            })
        else:
            cur = b.add(_ext_call_node(sub_nid, boundary, recv, meth, sub_args, cur, error_next, sub_hint, tmp))
    return updated_args, cur


def _py_collect_aliases(stmts: list[ast.stmt], self_name: str) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for st in stmts:
        if isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name):
            tgt = _py_alias_target(st.value, self_name, aliases)
            if tgt:
                aliases[st.targets[0].id] = tgt
    return aliases


def _py_while_has_exit_or_counter(stmts: list[ast.stmt]) -> bool:
    stack: list[ast.AST] = list(stmts)
    while stack:
        cur = stack.pop()
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(cur, (ast.Break, ast.Raise, ast.Return, ast.AugAssign)):
            return True
        for ch in ast.iter_child_nodes(cur):
            stack.append(ch)
    return False


def _lower_py_stmts(
    stmts: list[ast.stmt],
    b: _Builder,
    self_name: str,
    state_fields: set[str],
    normal_next: str,
    error_next: str,
    return_next_factory: Any,
    aliases: dict[str, str] | None = None,
    written_props: dict[str, list[Any]] | None = None,
    break_next: str | None = None,
    continue_next: str | None = None,
) -> str:
    local_aliases = dict(aliases or {})
    local_aliases.update(_py_collect_aliases(stmts, self_name))
    cur = normal_next
    for stmt in reversed(stmts):
        cur = _lower_py_stmt(
            stmt, b, self_name, state_fields, cur, error_next, return_next_factory, local_aliases, written_props,
            break_next, continue_next,
        )
    return cur


def _lower_py_stmt(
    stmt: ast.stmt,
    b: _Builder,
    self_name: str,
    state_fields: set[str],
    normal_next: str,
    error_next: str,
    return_next_factory: Any,
    aliases: dict[str, str] | None = None,
    written_props: dict[str, list[Any]] | None = None,
    break_next: str | None = None,
    continue_next: str | None = None,
) -> str:
    if isinstance(stmt, ast.Pass):
        return normal_next
    if isinstance(stmt, ast.Break):
        return break_next if break_next is not None else normal_next
    if isinstance(stmt, ast.Continue):
        return continue_next if continue_next is not None else normal_next
    if isinstance(stmt, (ast.For, ast.AsyncFor)):
        is_retry = _py_is_retry_loop(stmt)
        b.loop_depth += 1
        if is_retry:
            b.retry_loop_depth += 1
        try:
            body_entry = _lower_py_stmts(
                stmt.body, b, self_name, state_fields, normal_next, error_next, return_next_factory, aliases, written_props,
                normal_next, normal_next,
            )
        finally:
            b.loop_depth -= 1
            if is_retry:
                b.retry_loop_depth -= 1
        if isinstance(stmt.target, ast.Name) and stmt.target.id:
            loop_iter = _py_expr(stmt.iter, self_name, state_fields)
            return b.add({
                "id": b.fresh("asg"),
                "kind": "assign",
                "scope": "local",
                "target": b.fresh("__loop_iter"),
                "expr": _lit(None),
                "next": body_entry,
                "loopVar": stmt.target.id,
                "loopIterable": loop_iter,
                "loopExit": normal_next,
            })
        return body_entry
    if isinstance(stmt, ast.While):
        is_retry = _py_is_retry_loop(stmt)
        br_id = b.fresh("br")
        has_loop_exit = _py_while_has_exit_or_counter(stmt.body)
        loop_cont = br_id if has_loop_exit else normal_next
        b.loop_depth += 1
        if is_retry:
            b.retry_loop_depth += 1
        try:
            body_entry = _lower_py_stmts(
                stmt.body, b, self_name, state_fields, loop_cont, error_next, return_next_factory, aliases, written_props,
                normal_next, loop_cont,
            )
        finally:
            b.loop_depth -= 1
            if is_retry:
                b.retry_loop_depth -= 1
        return b.add({
            "id": br_id,
            "kind": "branch",
            "cond": _py_expr(stmt.test, self_name, state_fields),
            "trueNext": body_entry,
            "falseNext": normal_next,
            "site": f"L{stmt.lineno}",
        })
    if isinstance(stmt, ast.Return):
        if stmt.value is not None:
            call = _py_extract_call(stmt.value, self_name, state_fields, aliases)
            if call is not None:
                boundary, recv, meth, args, is_internal, arg_hint = call
                if not is_internal and recv == "" and meth in b.owner_procs:
                    is_internal = True
                res_local = b.fresh("_ret")
                ret_node = return_next_factory(_local(res_local))
                nid = b.fresh("call")
                args, entry_id = _py_lift_kwarg_calls(stmt.value, args, b, self_name, state_fields, nid, error_next, aliases)
                if is_internal:
                    b.add({
                        "id": nid,
                        "kind": "call_internal",
                        "proc": meth,
                        "args": args,
                        "resultLocal": res_local,
                        "normalNext": ret_node,
                        "errorNext": error_next,
                    })
                else:
                    b.add(_ext_call_node(nid, boundary, recv, meth, args, ret_node, error_next, arg_hint, res_local))
                return entry_id
        val = _py_expr(stmt.value, self_name, state_fields) if stmt.value is not None else None
        return return_next_factory(val)
    if isinstance(stmt, ast.Raise):
        reason = "raise"
        if isinstance(stmt.exc, ast.Call) and stmt.exc.args:
            ok, v = _py_scalar(stmt.exc.args[0])
            if ok and isinstance(v, str):
                reason = v
        if error_next:
            return error_next
        nid = b.fresh("err")
        return b.add({"id": nid, "kind": "exit_error", "reason": reason})
    if isinstance(stmt, ast.If):
        t_entry = _lower_py_stmts(stmt.body, b, self_name, state_fields, normal_next, error_next, return_next_factory, aliases, written_props, break_next, continue_next)
        f_entry = _lower_py_stmts(stmt.orelse, b, self_name, state_fields, normal_next, error_next, return_next_factory, aliases, written_props, break_next, continue_next)
        negated = isinstance(stmt.test, ast.UnaryOp) and isinstance(stmt.test.op, ast.Not)
        call_node = stmt.test.operand if negated else stmt.test
        call = _py_extract_call(call_node, self_name, state_fields, aliases)
        if call is not None:
            boundary, recv, meth, args, is_internal, arg_hint = call
            if not is_internal and recv == "" and meth in b.owner_procs:
                is_internal = True
            cond_local = b.fresh("_cond")
            cond_expr = _not(_local(cond_local)) if negated else _local(cond_local)
            br_id = b.add({
                "id": b.fresh("br"),
                "kind": "branch",
                "cond": cond_expr,
                "trueNext": t_entry,
                "falseNext": f_entry,
                "site": f"L{stmt.lineno}",
            })
            cid = b.fresh("call")
            if is_internal:
                return b.add({
                    "id": cid,
                    "kind": "call_internal",
                    "proc": meth,
                    "args": args,
                    "resultLocal": cond_local,
                    "normalNext": br_id,
                    "errorNext": error_next,
                })
            return b.add(_ext_call_node(cid, boundary, recv, meth, args, br_id, error_next, arg_hint, cond_local))
        nid = b.fresh("br")
        return b.add({
            "id": nid,
            "kind": "branch",
            "cond": _py_expr(stmt.test, self_name, state_fields),
            "trueNext": t_entry,
            "falseNext": f_entry,
            "site": f"L{stmt.lineno}",
        })
    if isinstance(stmt, ast.Match):
        subj = _py_expr(stmt.subject, self_name, state_fields)
        default_entry = normal_next
        cases: list[tuple[list[dict[str, Any]], list[ast.stmt]]] = []
        for mc in stmt.cases:
            pat = mc.pattern
            if isinstance(pat, ast.MatchAs) and pat.pattern is None:
                default_entry = _lower_py_stmts(mc.body, b, self_name, state_fields, normal_next, error_next, return_next_factory, aliases, written_props)
                continue
            vals: list[dict[str, Any]] = []
            if isinstance(pat, ast.MatchValue):
                vals.append(_py_expr(pat.value, self_name, state_fields))
            elif isinstance(pat, ast.MatchSingleton):
                vals.append(_lit(pat.value))
            elif isinstance(pat, ast.MatchOr):
                for sub in pat.patterns:
                    if isinstance(sub, ast.MatchValue):
                        vals.append(_py_expr(sub.value, self_name, state_fields))
                    elif isinstance(sub, ast.MatchSingleton):
                        vals.append(_lit(sub.value))
            if vals:
                cases.append((vals, mc.body))
        cur = default_entry
        for vals, body in reversed(cases):
            c_entry = _lower_py_stmts(body, b, self_name, state_fields, normal_next, error_next, return_next_factory, aliases, written_props)
            cond = _bin("==", subj, vals[0])
            for v in vals[1:]:
                cond = _bin("||", cond, _bin("==", subj, v))
            cur = b.add({
                "id": b.fresh("br"),
                "kind": "branch",
                "cond": cond,
                "trueNext": c_entry,
                "falseNext": cur,
                "site": f"switch:L{stmt.lineno}",
            })
        return cur
    if isinstance(stmt, (ast.With, ast.AsyncWith)):
        cur = _lower_py_stmts(
            stmt.body, b, self_name, state_fields, normal_next, error_next, return_next_factory, aliases, written_props
        )
        for item in reversed(stmt.items):
            call = _py_extract_call(item.context_expr, self_name, state_fields, aliases)
            if call is not None:
                boundary, recv, meth, args, is_internal, arg_hint = call
                res_local = item.optional_vars.id if isinstance(item.optional_vars, ast.Name) else b.fresh("_ctx")
                nid = b.fresh("call")
                if is_internal:
                    cur = b.add({
                        "id": nid,
                        "kind": "call_internal",
                        "proc": meth,
                        "args": args,
                        "resultLocal": res_local,
                        "normalNext": cur,
                        "errorNext": error_next,
                    })
                else:
                    cur = b.add(_ext_call_node(nid, boundary, recv, meth, args, cur, error_next, arg_hint, res_local))
        return cur
    if isinstance(stmt, ast.Try):
        fin_stmts = stmt.finalbody
        # Build finally-wrapped continuations for normal, error, and return exits.
        if fin_stmts:
            fin_normal = _lower_py_stmts(fin_stmts, b, self_name, state_fields, normal_next, error_next, return_next_factory, aliases, written_props)
            fin_error = _lower_py_stmts(fin_stmts, b, self_name, state_fields, error_next, error_next, return_next_factory, aliases, written_props)

            def fin_return(val: dict[str, Any] | None) -> str:
                ret_target = return_next_factory(val)
                return _lower_py_stmts(fin_stmts, b, self_name, state_fields, ret_target, error_next, return_next_factory, aliases, written_props)
        else:
            fin_normal = normal_next
            fin_error = error_next
            fin_return = return_next_factory

        if stmt.handlers:
            handler = stmt.handlers[0]
            catch_entry = _lower_py_stmts(
                handler.body, b, self_name, state_fields, fin_normal, fin_error, fin_return, aliases, written_props
            )
            try_err = catch_entry
        else:
            try_err = fin_error
        return _lower_py_stmts(stmt.body, b, self_name, state_fields, fin_normal, try_err, fin_return, aliases, written_props)
    if isinstance(stmt, ast.AugAssign):
        op = "+" if isinstance(stmt.op, ast.Add) else "-" if isinstance(stmt.op, ast.Sub) else None
        if op:
            attr = _py_self_attr(stmt.target, self_name)
            rhs = _py_expr(stmt.value, self_name, state_fields)
            if attr is not None:
                nid = b.fresh("asg")
                return b.add({
                    "id": nid,
                    "kind": "assign",
                    "scope": "field",
                    "target": attr,
                    "expr": _bin(op, _field(attr), rhs),
                    "next": normal_next,
                })
            if isinstance(stmt.target, ast.Name):
                nid = b.fresh("asg")
                return b.add({
                    "id": nid,
                    "kind": "assign",
                    "scope": "local",
                    "target": stmt.target.id,
                    "expr": _bin(op, _local(stmt.target.id), rhs),
                    "next": normal_next,
                })
        return normal_next
    if isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
        synth = ast.Assign(targets=[stmt.target], value=stmt.value)
        ast.copy_location(synth, stmt)
        return _lower_py_stmt(
            synth, b, self_name, state_fields, normal_next, error_next, return_next_factory, aliases, written_props,
            break_next, continue_next,
        )
    if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
        tgt = stmt.targets[0]
        call = _py_extract_call(stmt.value, self_name, state_fields, aliases)
        if call is not None:
            boundary, recv, meth, args, is_internal, arg_hint = call
            if not is_internal and recv == "" and meth in b.owner_procs:
                is_internal = True
            attr = _py_self_attr(tgt, self_name)
            res_local = tgt.id if isinstance(tgt, ast.Name) else b.fresh("_r")
            cont = normal_next
            if attr is not None:
                asg_id = b.fresh("asg")
                cont = b.add({
                    "id": asg_id,
                    "kind": "assign",
                    "scope": "field",
                    "target": attr,
                    "expr": _local(res_local),
                    "next": normal_next,
                })
            nid = b.fresh("call")
            args, entry_id = _py_lift_kwarg_calls(stmt.value, args, b, self_name, state_fields, nid, error_next, aliases)
            if is_internal:
                b.add({
                    "id": nid,
                    "kind": "call_internal",
                    "proc": meth,
                    "args": args,
                    "resultLocal": res_local,
                    "normalNext": cont,
                    "errorNext": error_next,
                })
            else:
                b.add(_ext_call_node(nid, boundary, recv, meth, args, cont, error_next, arg_hint, res_local))
            return entry_id
        expr = _py_expr(stmt.value, self_name, state_fields)
        pre_calls: list[tuple[str, str, str, list[dict[str, Any]], bool, str, str]] = []
        if isinstance(stmt.value, ast.BinOp):
            for operand in (stmt.value.left, stmt.value.right):
                op_call = _py_extract_call(operand, self_name, state_fields, aliases)
                if op_call is not None:
                    b_name, c_recv, c_meth, c_args, c_int, c_hint = op_call
                    if not c_int and c_recv == "" and c_meth in b.owner_procs:
                        c_int = True
                    pre_calls.append((b_name, c_recv, c_meth, c_args, c_int, c_hint, b.fresh("_op")))

        def _wrap_pre_calls(after_id: str) -> str:
            cur_id = after_id
            for b_name, c_recv, c_meth, c_args, c_int, c_hint, r_loc in reversed(pre_calls):
                cid = b.fresh("call")
                if c_int:
                    cur_id = b.add({
                        "id": cid,
                        "kind": "call_internal",
                        "proc": c_meth,
                        "args": c_args,
                        "resultLocal": r_loc,
                        "normalNext": cur_id,
                        "errorNext": error_next,
                    })
                else:
                    cur_id = b.add(_ext_call_node(cid, b_name, c_recv, c_meth, c_args, cur_id, error_next, c_hint, r_loc))
            return cur_id

        attr = _py_self_attr(tgt, self_name)
        if attr is not None:
            if written_props is not None:
                ok_s, s_val = _py_scalar(stmt.value)
                if ok_s:
                    _record_prop_write(written_props, attr, s_val)
            nid = b.fresh("asg")
            return _wrap_pre_calls(b.add({"id": nid, "kind": "assign", "scope": "field", "target": attr, "expr": expr, "next": normal_next}))
        if isinstance(tgt, ast.Name):
            nid = b.fresh("asg")
            return _wrap_pre_calls(b.add({"id": nid, "kind": "assign", "scope": "local", "target": tgt.id, "expr": expr, "next": normal_next}))
        t_chain = _py_attr_chain(tgt)
        if t_chain and len(t_chain) >= 2:
            if written_props is not None:
                ok_s, s_val = _py_scalar(stmt.value)
                if ok_s:
                    _record_prop_write(written_props, t_chain[-1], s_val)
            nid = b.fresh("asg")
            return _wrap_pre_calls(b.add({"id": nid, "kind": "assign", "scope": "prop", "target": ".".join(t_chain), "expr": expr, "next": normal_next}))
        return _wrap_pre_calls(normal_next)
    if isinstance(stmt, ast.Expr):
        call = _py_extract_call(stmt.value, self_name, state_fields, aliases)
        if call is not None:
            boundary, recv, meth, args, is_internal, arg_hint = call
            if not is_internal and recv == "" and meth in b.owner_procs:
                is_internal = True
            nid = b.fresh("call")
            args, entry_id = _py_lift_kwarg_calls(stmt.value, args, b, self_name, state_fields, nid, error_next, aliases)
            if is_internal:
                b.add({
                    "id": nid,
                    "kind": "call_internal",
                    "proc": meth,
                    "args": args,
                    "normalNext": normal_next,
                    "errorNext": error_next,
                })
            else:
                b.add(_ext_call_node(nid, boundary, recv, meth, args, normal_next, error_next, arg_hint))
            return entry_id
    return normal_next


def _py_collect_nested_procs(
    stmts: list[ast.stmt],
    out_procs: dict[str, dict[str, Any]],
    parent_name: str,
    owner: str,
    self_name: str,
    state_fields: set[str],
    written_props: dict[str, list[Any]],
    owner_procs: set[str],
) -> None:
    """Lower nested Python `def` / `async def` functions inside a function or method body."""
    for st in stmts:
        if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
            proc_name = f"{parent_name}.{st.name}"
            if proc_name not in out_procs:
                params = [a.arg for a in st.args.args]
                nb = _Builder()
                nb.owner_procs = set(owner_procs) - {st.name}
                ok_exit = nb.add({"id": nb.fresh("ok"), "kind": "exit_ok"})
                err_exit = nb.add({"id": nb.fresh("err"), "kind": "exit_error", "reason": "exception"})

                def make_nested_ret(val: dict[str, Any] | None, _b: _Builder = nb) -> str:
                    rid = _b.fresh("ret")
                    out_n: dict[str, Any] = {"id": rid, "kind": "exit_ok"}
                    if val is not None:
                        out_n["value"] = val
                    return _b.add(out_n)

                entry = _lower_py_stmts(
                    st.body, nb, self_name, state_fields, ok_exit, err_exit, make_nested_ret, None, written_props
                )
                out_procs[proc_name] = {
                    "name": proc_name,
                    "owner": owner,
                    "params": params,
                    "entry": entry,
                    "nodes": nb.nodes,
                }
                _py_collect_nested_procs(
                    st.body, out_procs, proc_name, owner, self_name, state_fields, written_props, owner_procs
                )
        elif isinstance(st, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith)):
            _py_collect_nested_procs(st.body, out_procs, parent_name, owner, self_name, state_fields, written_props, owner_procs)
            orelse = getattr(st, "orelse", None)
            if orelse:
                _py_collect_nested_procs(orelse, out_procs, parent_name, owner, self_name, state_fields, written_props, owner_procs)
        elif isinstance(st, ast.Try):
            _py_collect_nested_procs(st.body, out_procs, parent_name, owner, self_name, state_fields, written_props, owner_procs)
            for h in st.handlers:
                _py_collect_nested_procs(h.body, out_procs, parent_name, owner, self_name, state_fields, written_props, owner_procs)
            _py_collect_nested_procs(st.finalbody, out_procs, parent_name, owner, self_name, state_fields, written_props, owner_procs)


def _py_ann_name(ann: ast.AST | None) -> str | None:
    if ann is None:
        return None
    if isinstance(ann, ast.Name):
        return ann.id if ann.id not in _PRIMITIVE_TYPES else None
    if isinstance(ann, ast.Attribute):
        return ann.attr if ann.attr not in _PRIMITIVE_TYPES else None
    if isinstance(ann, ast.Constant) and isinstance(ann.value, str):
        base = ann.value.split(".")[-1]
        return base if base not in _PRIMITIVE_TYPES else None
    if isinstance(ann, ast.Subscript):
        return _py_ann_name(ann.value)
    return None


_PY_CHANNEL_DECORATORS = {
    "get", "post", "put", "delete", "patch", "route", "add_url_rule",
    "subscribe", "consume", "on", "listen", "handler",
}


def _py_lower_channel_decorators(
    decorators: list[ast.expr],
    b: _Builder,
    self_name: str,
    state_fields: set[str],
    entry: str,
    error_next: str,
) -> str:
    cur = entry
    for dec in reversed(decorators):
        call = _py_extract_call(dec, self_name, state_fields, None)
        if call is None:
            continue
        boundary, recv, meth, args, is_internal, arg_hint = call
        if is_internal or meth.lower() not in _PY_CHANNEL_DECORATORS:
            continue
        cur = b.add(_ext_call_node(b.fresh("call"), boundary, recv, meth, args, cur, error_next, arg_hint))
    return cur


def extract_python_ir(file_path: str, source: str) -> list[dict[str, Any]]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    imports: list[dict[str, Any]] = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            for al in node.names:
                imports.append({"source": al.name, "names": [al.asname or al.name.split(".")[-1]]})
        elif isinstance(node, ast.ImportFrom):
            src_mod = ("." * node.level) + (node.module or "")
            imports.append({"source": src_mod, "names": [al.asname or al.name for al in node.names]})

    modules: list[dict[str, Any]] = []
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        initial_state: dict[str, Any] = {}
        field_types: dict[str, str] = {}
        written_props: dict[str, list[Any]] = {}
        methods: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
        init_fn: ast.FunctionDef | ast.AsyncFunctionDef | None = None
        class_field_items: list[tuple[str, ast.expr, ast.stmt]] = []
        for item in node.body:
            if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                fname = item.target.id
                tn = _py_ann_name(item.annotation)
                if tn:
                    field_types[fname] = tn
                if item.value is not None:
                    ok, val = _py_scalar(item.value)
                    if ok:
                        initial_state[fname] = val
                    if not (fname.startswith("__") and fname.endswith("__")):
                        class_field_items.append((fname, item.value, item))
            elif isinstance(item, ast.Assign) and len(item.targets) == 1 and isinstance(item.targets[0], ast.Name):
                fname = item.targets[0].id
                if not (fname.startswith("__") and fname.endswith("__")):
                    ok, val = _py_scalar(item.value)
                    if ok:
                        initial_state.setdefault(fname, val)
                    class_field_items.append((fname, item.value, item))
            elif isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if item.name == "__init__":
                    init_fn = item
                    self_name = item.args.args[0].arg if item.args.args else "self"
                    param_types: dict[str, str] = {}
                    for arg in item.args.args[1:]:
                        tn = _py_ann_name(arg.annotation)
                        if tn:
                            param_types[arg.arg] = tn
                    for st in item.body:
                        if isinstance(st, ast.Assign) and len(st.targets) == 1:
                            attr = _py_self_attr(st.targets[0], self_name)
                            if attr is not None:
                                ok, val = _py_scalar(st.value)
                                if ok:
                                    initial_state[attr] = val
                                elif isinstance(st.value, ast.Name) and st.value.id in param_types:
                                    field_types[attr] = param_types[st.value.id]
                        elif isinstance(st, ast.AnnAssign) and st.value is not None:
                            attr = _py_self_attr(st.target, self_name)
                            if attr is not None:
                                ok, val = _py_scalar(st.value)
                                if ok:
                                    initial_state[attr] = val
                else:
                    methods.append(item)
        state_fields = set(initial_state.keys())
        procs: dict[str, dict[str, Any]] = {}
        if class_field_items:
            cb = _Builder()
            cf_names = [fn for fn, _, _ in class_field_items[:16]]
            cf_ret = cb.add({
                "id": cb.fresh("ok"),
                "kind": "exit_ok",
                "value": {"op": "obj", "fields": {fn: _field(fn) for fn in cf_names}},
            })
            cf_err = cb.add({"id": cb.fresh("err"), "kind": "exit_error", "reason": "exception"})

            def make_cf_ret(val: dict[str, Any] | None, _b: _Builder = cb) -> str:
                rid = _b.fresh("ret")
                out: dict[str, Any] = {"id": rid, "kind": "exit_ok"}
                if val is not None:
                    out["value"] = val
                return _b.add(out)

            cf_stmts: list[ast.stmt] = []
            for fname, val_expr, orig_item in class_field_items:
                synth_asg = ast.Assign(
                    targets=[ast.Attribute(value=ast.Name(id="self", ctx=ast.Load()), attr=fname, ctx=ast.Store())],
                    value=val_expr,
                )
                ast.copy_location(synth_asg, orig_item)
                cf_stmts.append(synth_asg)
            cf_entry = _lower_py_stmts(
                cf_stmts, cb, "self", state_fields | set(cf_names), cf_ret, cf_err, make_cf_ret, None, written_props
            )
            procs["__class_fields__"] = {
                "name": "__class_fields__",
                "owner": node.name,
                "params": [],
                "entry": cf_entry,
                "nodes": cb.nodes,
            }
        if init_fn is not None:
            init_self = init_fn.args.args[0].arg if init_fn.args.args else "self"
            init_params = [a.arg for a in init_fn.args.args[1:]]
            ib = _Builder()
            i_ok = ib.add({"id": ib.fresh("ok"), "kind": "exit_ok"})
            i_err = ib.add({"id": ib.fresh("err"), "kind": "exit_error", "reason": "exception"})

            def make_init_ret(val: dict[str, Any] | None, _b: _Builder = ib) -> str:
                rid = _b.fresh("ret")
                out: dict[str, Any] = {"id": rid, "kind": "exit_ok"}
                if val is not None:
                    out["value"] = val
                return _b.add(out)

            i_entry = _lower_py_stmts(
                init_fn.body, ib, init_self, state_fields, i_ok, i_err, make_init_ret, None, written_props
            )
            if any(
                n.get("kind") in {"call_external", "call_internal", "branch"}
                for n in ib.nodes.values()
            ):
                procs["__init__"] = {
                    "name": "__init__",
                    "owner": node.name,
                    "params": init_params,
                    "entry": i_entry,
                    "nodes": ib.nodes,
                }
        for fn in methods:
            self_name = fn.args.args[0].arg if fn.args.args else "self"
            params = [a.arg for a in fn.args.args[1:]]
            b = _Builder()
            ok_exit = b.add({"id": b.fresh("ok"), "kind": "exit_ok"})
            err_exit = b.add({"id": b.fresh("err"), "kind": "exit_error", "reason": "exception"})

            def make_ret(val: dict[str, Any] | None) -> str:
                rid = b.fresh("ret")
                out: dict[str, Any] = {"id": rid, "kind": "exit_ok"}
                if val is not None:
                    out["value"] = val
                return b.add(out)

            entry = _lower_py_stmts(
                fn.body, b, self_name, state_fields, ok_exit, err_exit, make_ret, None, written_props
            )
            if fn.decorator_list:
                entry = _py_lower_channel_decorators(
                    fn.decorator_list, b, self_name, state_fields, entry, err_exit
                )
            procs[fn.name] = {
                "name": fn.name,
                "owner": node.name,
                "params": params,
                "entry": entry,
                "nodes": b.nodes,
            }
            _py_collect_nested_procs(
                fn.body, procs, fn.name, node.name, self_name, state_fields, written_props, set()
            )
        modules.append({
            "version": "behavior-ir-v1",
            "language": "py",
            "file": file_path,
            "owner": node.name,
            "initialState": initial_state,
            "fieldTypes": field_types,
            "imports": imports,
            "writtenProps": written_props,
            "procs": procs,
        })
    # Also lower top-level Python functions into a module-level IR unit.
    top_procs: dict[str, dict[str, Any]] = {}
    top_written: dict[str, list[Any]] = {}
    top_fn_names = {
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        params = [a.arg for a in node.args.args]
        b = _Builder()
        b.owner_procs = set(top_fn_names) - {node.name}
        ok_exit = b.add({"id": b.fresh("ok"), "kind": "exit_ok"})
        err_exit = b.add({"id": b.fresh("err"), "kind": "exit_error", "reason": "exception"})

        def make_top_ret(val: dict[str, Any] | None) -> str:
            rid = b.fresh("ret")
            out: dict[str, Any] = {"id": rid, "kind": "exit_ok"}
            if val is not None:
                out["value"] = val
            return b.add(out)

        entry = _lower_py_stmts(
            node.body, b, "", set(), ok_exit, err_exit, make_top_ret, None, top_written
        )
        if node.decorator_list:
            entry = _py_lower_channel_decorators(
                node.decorator_list, b, "", set(), entry, err_exit
            )
        top_procs[node.name] = {
            "name": node.name,
            "owner": "<module>",
            "params": params,
            "entry": entry,
            "nodes": b.nodes,
        }
        _py_collect_nested_procs(
            node.body, top_procs, node.name, "<module>", "", set(), top_written, top_fn_names
        )
    if top_procs:
        modules.append({
            "version": "behavior-ir-v1",
            "language": "py",
            "file": file_path,
            "owner": "<module>",
            "initialState": {},
            "fieldTypes": {},
            "imports": imports,
            "writtenProps": top_written,
            "procs": top_procs,
        })
    return modules


# ============================================================================
# GO LOWERING (tree-sitter-go -- 100% static, zero execution)
# ============================================================================

def _txt(node: Node | None) -> str:
    return (node.text or b"").decode("utf-8", "replace") if node else ""


def _go_scalar(node: Node | None) -> tuple[bool, Any]:
    if node is None:
        return False, None
    t = node.type
    s = _txt(node)
    if t == "true":
        return True, True
    if t == "false":
        return True, False
    if t == "nil":
        return True, None
    if t == "int_literal":
        try:
            return True, int(s)
        except ValueError:
            return False, None
    if t == "float_literal":
        try:
            return True, float(s)
        except ValueError:
            return False, None
    if t in {"interpreted_string_literal", "raw_string_literal"}:
        try:
            return True, json.loads(s) if t == "interpreted_string_literal" else s[1:-1]
        except Exception:
            return True, s[1:-1]
    if t == "unary_expression" and s.startswith("-"):
        ok, v = _go_scalar(node.child_by_field_name("operand"))
        if ok and isinstance(v, (int, float)) and not isinstance(v, bool):
            return True, -v
    return False, None


def _go_selector_chain(node: Node | None) -> list[str] | None:
    if node is None:
        return None
    if node.type == "identifier":
        return [_txt(node)]
    if node.type == "selector_expression":
        left = _go_selector_chain(node.child_by_field_name("operand"))
        field = _txt(node.child_by_field_name("field"))
        if left and field:
            return [*left, field]
    return None


_GO_STR_OP_MAP: dict[str, str] = {
    "strings.Split": "split",
    "strings.Replace": "replace",
    "strings.ReplaceAll": "replace",
    "strings.TrimSpace": "trim",
    "strings.Trim": "trim",
    "strings.TrimLeft": "trimStart",
    "strings.TrimPrefix": "trimStart",
    "strings.TrimRight": "trimEnd",
    "strings.TrimSuffix": "trimEnd",
    "strings.HasPrefix": "startsWith",
    "strings.HasSuffix": "endsWith",
    "strings.ToLower": "toLowerCase",
    "strings.ToUpper": "toUpperCase",
    "strings.Join": "join",
}


def _go_expr(node: Node | None, recv: str, state_fields: set[str]) -> dict[str, Any]:
    if node is None:
        return _lit(None)
    if node.type == "parenthesized_expression" and node.named_children:
        return _go_expr(node.named_children[0], recv, state_fields)
    ok, val = _go_scalar(node)
    if ok:
        return _lit(val)
    if node.type == "identifier":
        return _local(_txt(node))
    chain = _go_selector_chain(node)
    if chain:
        if chain[0] == recv and len(chain) == 2:
            return _field(chain[1])
        if chain[0] == recv and len(chain) >= 3 and chain[1] not in state_fields:
            return _ext_prop(".".join(chain[1:]))
        base: dict[str, Any] = _field(chain[1]) if chain[0] == recv else _local(chain[0])
        start = 2 if chain[0] == recv else 1
        for p in chain[start:]:
            base = _prop(base, p)
        return base
    if node.type == "unary_expression":
        op = _txt(node.child_by_field_name("operator"))
        if op == "!":
            return _not(_go_expr(node.child_by_field_name("operand"), recv, state_fields))
    if node.type == "binary_expression":
        op = _txt(node.child_by_field_name("operator"))
        if op in {"==", "!=", "<", "<=", ">", ">=", "&&", "||", "+", "-"}:
            return _bin(
                op,
                _go_expr(node.child_by_field_name("left"), recv, state_fields),
                _go_expr(node.child_by_field_name("right"), recv, state_fields),
            )
    if node.type == "call_expression":
        fn = node.child_by_field_name("function")
        cargs = node.child_by_field_name("arguments")
        fn_txt = _txt(fn) if fn else ""
        if fn_txt == "len" and cargs and len(cargs.named_children) == 1:
            return _prop(_go_expr(cargs.named_children[0], recv, state_fields), "length")
        if fn_txt == "append" and cargs and len(cargs.named_children) >= 2:
            return {"op": "arr", "items": [_go_expr(c, recv, state_fields) for c in cargs.named_children[:32]]}
        if fn_txt in _GO_STR_OP_MAP and cargs and cargs.named_children:
            arg_nodes = list(cargs.named_children)
            return {
                "op": "str_op",
                "method": _GO_STR_OP_MAP[fn_txt],
                "target": _go_expr(arg_nodes[0], recv, state_fields),
                "args": [_go_expr(a, recv, state_fields) for a in arg_nodes[1:]],
            }
    if node.type == "composite_literal":
        body = node.child_by_field_name("body")
        if body is not None:
            fields: dict[str, dict[str, Any]] = {}
            for el in body.named_children:
                if len(fields) >= 16:
                    break
                if el.type == "keyed_element" and len(el.named_children) >= 2:
                    k_txt = _txt(el.named_children[0]).strip('"')
                    val_wrap = el.named_children[1]
                    val_node = val_wrap.named_children[0] if val_wrap.type == "literal_element" and val_wrap.named_children else val_wrap
                    if k_txt:
                        fields[k_txt] = _go_expr(val_node, recv, state_fields)
            if fields:
                return {"op": "obj", "fields": fields}
    return _lit(None)


def _go_extract_call(
    node: Node | None,
    recv: str,
    state_fields: set[str],
    aliases: dict[str, str] | None = None,
) -> tuple[str, str, str, list[dict[str, Any]], bool, str] | None:
    if node is None or node.type != "call_expression":
        return None
    fn = node.child_by_field_name("function")
    if fn is not None and _txt(fn) in _GO_STR_OP_MAP:
        return None
    args_node = node.child_by_field_name("arguments")
    args = [_go_expr(c, recv, state_fields) for c in (args_node.named_children if args_node else ())]
    arg_hint = _arg_hint(_txt(args_node)[1:-1] if args_node else "")
    if fn and fn.type == "identifier":
        fn_name = _txt(fn)
        if fn_name in _GO_BUILTINS:
            return None
        return (fn_name, "", fn_name, args, False, arg_hint)
    chain = _go_selector_chain(fn)
    if chain and len(chain) >= 2:
        if recv and chain[0] == recv and len(chain) == 2:
            return (chain[1], recv, chain[1], args, True, arg_hint)
        if recv and chain[0] == recv and len(chain) >= 3:
            r = ".".join(chain[1:-1])
            m = chain[-1]
            return (f"{r}.{m}", r, m, args, False, arg_hint)
        if aliases and chain[0] in aliases:
            head = aliases[chain[0]]
            rest = chain[1:-1]
            r = ".".join([head, *rest]) if rest else head
            m = chain[-1]
            return (f"{r}.{m}", r, m, args, False, arg_hint)
        r = ".".join(chain[:-1])
        m = chain[-1]
        return (f"{r}.{m}", r, m, args, False, arg_hint)
    # Chained call like exec.Command(...).Run()
    if fn and fn.type == "selector_expression":
        inner = fn.child_by_field_name("operand")
        meth = _txt(fn.child_by_field_name("field"))
        if inner and inner.type == "call_expression":
            inner_call = _go_extract_call(inner, recv, state_fields, aliases)
            if inner_call:
                return (f"{inner_call[0]}.{meth}", inner_call[0], meth, args, False, arg_hint)
    return None


def _go_collect_aliases(stmts: list[Node], recv: str) -> dict[str, str]:
    aliases: dict[str, str] = {}
    if not recv:
        return aliases
    for st in stmts:
        if st.type in {"short_var_declaration", "assignment_statement"}:
            lhs = st.child_by_field_name("left")
            rhs = st.child_by_field_name("right")
            l_list = list(lhs.named_children) if lhs else []
            r_list = list(rhs.named_children) if rhs else []
            if len(l_list) == 1 and len(r_list) == 1 and l_list[0].type == "identifier":
                chain = _go_selector_chain(r_list[0])
                if chain and chain[0] == recv and len(chain) >= 2:
                    aliases[_txt(l_list[0])] = ".".join(chain[1:])
    return aliases


def _go_block_stmts(block: Node | None) -> list[Node]:
    if block is None:
        return []
    out: list[Node] = []
    for ch in block.named_children:
        if ch.type == "statement_list":
            out.extend(ch.named_children)
        else:
            out.append(ch)
    return out


def _go_collect_defers(block: Node) -> list[Node]:
    defers: list[Node] = []
    for st in _go_block_stmts(block):
        if st.type == "defer_statement":
            for child in st.named_children:
                if child.type == "call_expression":
                    fn = child.child_by_field_name("function")
                    if fn and fn.type == "func_literal":
                        body = fn.child_by_field_name("body")
                        if body:
                            defers.extend(_go_block_stmts(body))
                    else:
                        defers.append(child)
    return defers


def _lower_go_stmts(
    stmts: list[Node],
    b: _Builder,
    recv: str,
    state_fields: set[str],
    normal_next: str,
    error_next: str,
    return_factory: Any,
    aliases: dict[str, str] | None = None,
    written_props: dict[str, list[Any]] | None = None,
    continue_next: str | None = None,
) -> str:
    local_aliases = dict(aliases or {})
    local_aliases.update(_go_collect_aliases(stmts, recv))
    cur = normal_next
    for st in reversed(stmts):
        cur = _lower_go_stmt(
            st, b, recv, state_fields, cur, error_next, return_factory, local_aliases, written_props, continue_next
        )
    return cur


def _lower_go_stmt(
    st: Node,
    b: _Builder,
    recv: str,
    state_fields: set[str],
    normal_next: str,
    error_next: str,
    return_factory: Any,
    aliases: dict[str, str] | None = None,
    written_props: dict[str, list[Any]] | None = None,
    continue_next: str | None = None,
) -> str:
    if st.type == "defer_statement":
        return normal_next
    if st.type in {"continue_statement", "break_statement"}:
        return continue_next if continue_next is not None else normal_next
    if st.type == "expression_statement" and st.named_children:
        return _lower_go_stmt(
            st.named_children[0], b, recv, state_fields, normal_next, error_next, return_factory, aliases, written_props, continue_next
        )
    if st.type == "for_statement":
        body = st.child_by_field_name("body")
        if not body:
            return normal_next
        is_retry = _go_is_retry_loop(st)
        b.loop_depth += 1
        if is_retry:
            b.retry_loop_depth += 1
        try:
            body_entry = _lower_go_stmts(
                _go_block_stmts(body), b, recv, state_fields, normal_next, error_next, return_factory, aliases, written_props, normal_next
            )
        finally:
            b.loop_depth -= 1
            if is_retry:
                b.retry_loop_depth -= 1
        range_clause = next((c for c in st.named_children if c.type == "range_clause"), None)
        if range_clause is not None:
            r_left = range_clause.child_by_field_name("left")
            r_right = range_clause.child_by_field_name("right")
            loop_var: str | None = None
            if r_left is not None:
                idents = [_txt(ch) for ch in r_left.named_children if ch.type == "identifier" and _txt(ch) != "_"]
                if idents:
                    loop_var = idents[-1]
            if loop_var and r_right is not None:
                loop_iter = _go_expr(r_right, recv, state_fields)
                return b.add({
                    "id": b.fresh("asg"),
                    "kind": "assign",
                    "scope": "local",
                    "target": b.fresh("__loop_iter"),
                    "expr": _lit(None),
                    "next": body_entry,
                    "loopVar": loop_var,
                    "loopIterable": loop_iter,
                    "loopExit": normal_next,
                })
        return body_entry
    if st.type == "return_statement":
        exprs = [c for c in st.named_children if c.type == "expression_list"]
        vals = exprs[0].named_children if exprs else []
        if not vals:
            return return_factory(False, None)
        last = vals[-1]
        last_txt = _txt(last)
        is_err = (
            last_txt == "err"
            or "errors.New" in last_txt
            or "fmt.Errorf" in last_txt
        )
        if not is_err and len(vals) == 1:
            call = _go_extract_call(last, recv, state_fields, aliases)
            if call is not None:
                boundary, c_recv, meth, args, is_internal, arg_hint = call
                if not is_internal and c_recv == "" and meth in b.owner_procs:
                    is_internal = True
                res_local = b.fresh("_ret")
                ret_node = return_factory(False, _local(res_local))
                cid = b.fresh("call")
                if is_internal:
                    return b.add({
                        "id": cid,
                        "kind": "call_internal",
                        "proc": meth,
                        "args": args,
                        "resultLocal": res_local,
                        "normalNext": ret_node,
                        "errorNext": error_next,
                    })
                return b.add(_ext_call_node(cid, boundary, c_recv, meth, args, ret_node, error_next, arg_hint, res_local))
        if not is_err and len(vals) == 2 and last_txt == "nil":
            return return_factory(False, _go_expr(vals[0], recv, state_fields))
        if is_err and len(vals) > 1:
            return return_factory(True, {"op": "arr", "items": [_go_expr(v, recv, state_fields) for v in vals]})
        return return_factory(is_err, _go_expr(last, recv, state_fields))
    if st.type == "if_statement":
        init = st.child_by_field_name("initializer")
        cond_node = st.child_by_field_name("condition")
        cons = st.child_by_field_name("consequence")
        alt = st.child_by_field_name("alternative")
        t_stmts = _go_block_stmts(cons)
        f_stmts = _go_block_stmts(alt) if alt and alt.type == "block" else ([alt] if alt else [])
        t_entry = _lower_go_stmts(t_stmts, b, recv, state_fields, normal_next, error_next, return_factory, aliases, written_props, continue_next)
        f_entry = _lower_go_stmts(f_stmts, b, recv, state_fields, normal_next, error_next, return_factory, aliases, written_props, continue_next)
        negated = bool(cond_node and cond_node.type == "unary_expression" and _txt(cond_node.child_by_field_name("operator")) == "!")
        inner_cond = cond_node.child_by_field_name("operand") if negated and cond_node else cond_node
        cond_call = _go_extract_call(inner_cond, recv, state_fields, aliases)
        if cond_call is not None:
            boundary, c_recv, meth, args, is_internal, arg_hint = cond_call
            if not is_internal and c_recv == "" and meth in b.owner_procs:
                is_internal = True
            cond_local = b.fresh("_cond")
            br_id = b.add({
                "id": b.fresh("br"),
                "kind": "branch",
                "cond": _not(_local(cond_local)) if negated else _local(cond_local),
                "trueNext": t_entry,
                "falseNext": f_entry,
                "site": f"L{st.start_point.row + 1}",
            })
            cid = b.fresh("call")
            entry_node = b.add(
                {
                    "id": cid,
                    "kind": "call_internal",
                    "proc": meth,
                    "args": args,
                    "resultLocal": cond_local,
                    "normalNext": br_id,
                    "errorNext": error_next,
                }
                if is_internal
                else _ext_call_node(cid, boundary, c_recv, meth, args, br_id, error_next, arg_hint, cond_local)
            )
            if init:
                return _lower_go_stmt(init, b, recv, state_fields, entry_node, error_next, return_factory, aliases, written_props)
            return entry_node
        cond = _go_expr(cond_node, recv, state_fields)
        br_id = b.add({
            "id": b.fresh("br"),
            "kind": "branch",
            "cond": cond,
            "trueNext": t_entry,
            "falseNext": f_entry,
            "site": f"L{st.start_point.row + 1}",
        })
        if init:
            return _lower_go_stmt(init, b, recv, state_fields, br_id, error_next, return_factory, aliases, written_props)
        return br_id
    if st.type == "expression_switch_statement":
        disc_node = st.child_by_field_name("value")
        disc_expr = _go_expr(disc_node, recv, state_fields) if disc_node is not None else None
        default_entry = normal_next
        cases: list[tuple[list[dict[str, Any]], list[Node]]] = []
        for ch in st.named_children:
            if ch.type == "default_case":
                d_stmts: list[Node] = []
                for dc in ch.named_children:
                    if dc.type == "statement_list":
                        d_stmts.extend(dc.named_children)
                default_entry = _lower_go_stmts(d_stmts, b, recv, state_fields, normal_next, error_next, return_factory, aliases, written_props)
            elif ch.type == "expression_case":
                val_list = ch.child_by_field_name("value")
                c_vals = [_go_expr(e, recv, state_fields) for e in (val_list.named_children if val_list else ())]
                c_stmts: list[Node] = []
                for cc in ch.named_children:
                    if cc.type == "statement_list":
                        c_stmts.extend(cc.named_children)
                if c_vals:
                    cases.append((c_vals, c_stmts))
        cur = default_entry
        for c_vals, c_stmts in reversed(cases):
            c_entry = _lower_go_stmts(c_stmts, b, recv, state_fields, normal_next, error_next, return_factory, aliases, written_props)
            if disc_expr is not None:
                cond = _bin("==", disc_expr, c_vals[0])
                for v in c_vals[1:]:
                    cond = _bin("||", cond, _bin("==", disc_expr, v))
            else:
                cond = c_vals[0]
                for v in c_vals[1:]:
                    cond = _bin("||", cond, v)
            cur = b.add({
                "id": b.fresh("br"),
                "kind": "branch",
                "cond": cond,
                "trueNext": c_entry,
                "falseNext": cur,
                "site": f"switch:L{st.start_point.row + 1}",
            })
        return cur
    if st.type in {"inc_statement", "dec_statement"}:
        op = "+" if st.type == "inc_statement" else "-"
        target = st.named_children[0] if st.named_children else None
        chain = _go_selector_chain(target)
        if chain and chain[0] == recv and len(chain) == 2:
            return b.add({
                "id": b.fresh("asg"),
                "kind": "assign",
                "scope": "field",
                "target": chain[1],
                "expr": _bin(op, _field(chain[1]), _lit(1)),
                "next": normal_next,
            })
        return normal_next
    if st.type in {"short_var_declaration", "assignment_statement"}:
        lhs_node = st.child_by_field_name("left")
        rhs_node = st.child_by_field_name("right")
        lhs_list = list(lhs_node.named_children) if lhs_node else []
        rhs_list = list(rhs_node.named_children) if rhs_node else []
        op_txt = _txt(st.child_by_field_name("operator")) if st.type == "assignment_statement" else ":="
        if len(rhs_list) == 1:
            call = _go_extract_call(rhs_list[0], recv, state_fields, aliases)
            if call is not None:
                boundary, c_recv, meth, args, is_internal, arg_hint = call
                if not is_internal and c_recv == "" and meth in b.owner_procs:
                    is_internal = True
                names = [_txt(x) for x in lhs_list]
                res_local: str | None = None
                err_local: str | None = None
                if len(names) == 2:
                    if names[0] != "_":
                        res_local = names[0]
                    if names[1] != "_":
                        err_local = names[1]
                elif len(names) == 1:
                    if names[0] == "err" or names[0].startswith("err"):
                        err_local = names[0]
                    elif names[0] != "_":
                        res_local = names[0]
                nid = b.fresh("call")
                if is_internal:
                    return b.add({
                        "id": nid,
                        "kind": "call_internal",
                        "proc": meth,
                        "args": args,
                        **({"resultLocal": res_local} if res_local else {}),
                        "normalNext": normal_next,
                        "errorNext": error_next,
                    })
                return b.add(
                    _ext_call_node(
                        nid,
                        boundary,
                        c_recv,
                        meth,
                        args,
                        normal_next,
                        error_next if err_local else normal_next,
                        arg_hint,
                        res_local,
                        err_local,
                    )
                )
        if len(lhs_list) == 1 and len(rhs_list) == 1:
            tgt = lhs_list[0]
            rhs_expr = _go_expr(rhs_list[0], recv, state_fields)
            chain = _go_selector_chain(tgt)
            if chain and recv and chain[0] == recv and len(chain) == 2:
                if written_props is not None:
                    ok_s, s_val = _go_scalar(rhs_list[0])
                    if ok_s:
                        _record_prop_write(written_props, chain[1], s_val)
                expr = rhs_expr
                if op_txt in {"+=", "-="}:
                    expr = _bin(op_txt[0], _field(chain[1]), rhs_expr)
                return b.add({
                    "id": b.fresh("asg"),
                    "kind": "assign",
                    "scope": "field",
                    "target": chain[1],
                    "expr": expr,
                    "next": normal_next,
                })
            if chain and len(chain) >= 2:
                if written_props is not None:
                    ok_s, s_val = _go_scalar(rhs_list[0])
                    if ok_s:
                        _record_prop_write(written_props, chain[-1], s_val)
                return b.add({
                    "id": b.fresh("asg"),
                    "kind": "assign",
                    "scope": "prop",
                    "target": ".".join(chain),
                    "expr": rhs_expr,
                    "next": normal_next,
                })
            if tgt.type == "identifier" and _txt(tgt) != "_":
                name = _txt(tgt)
                expr = rhs_expr
                if op_txt in {"+=", "-="}:
                    expr = _bin(op_txt[0], _local(name), rhs_expr)
                return b.add({
                    "id": b.fresh("asg"),
                    "kind": "assign",
                    "scope": "local",
                    "target": name,
                    "expr": expr,
                    "next": normal_next,
                })
        return normal_next
    if st.type == "call_expression":
        call = _go_extract_call(st, recv, state_fields, aliases)
        if call is not None:
            boundary, c_recv, meth, args, is_internal, arg_hint = call
            if not is_internal and c_recv == "" and meth in b.owner_procs:
                is_internal = True
            nid = b.fresh("call")
            if is_internal:
                return b.add({
                    "id": nid,
                    "kind": "call_internal",
                    "proc": meth,
                    "args": args,
                    "normalNext": normal_next,
                    "errorNext": error_next,
                })
            return b.add(_ext_call_node(nid, boundary, c_recv, meth, args, normal_next, normal_next, arg_hint))
    return normal_next


def extract_go_ir(file_path: str, source: str) -> list[dict[str, Any]]:
    tree = _GO_PARSER.parse(source.encode("utf-8"))
    root = tree.root_node
    imports: list[dict[str, Any]] = []
    for top in root.named_children:
        if top.type == "import_declaration":
            stack = [top]
            while stack:
                cur = stack.pop()
                if cur.type == "import_spec":
                    p_txt = _txt(cur.child_by_field_name("path")).strip('"')
                    if p_txt:
                        imports.append({"source": p_txt, "names": [p_txt.split("/")[-1]]})
                else:
                    stack.extend(cur.named_children)

    structs: dict[str, dict[str, Any]] = {}
    struct_field_types: dict[str, dict[str, str]] = {}
    for top in root.named_children:
        if top.type == "type_declaration":
            for spec in top.named_children:
                if spec.type == "type_spec":
                    name = _txt(spec.child_by_field_name("name"))
                    t_node = spec.child_by_field_name("type")
                    if name and t_node and t_node.type == "struct_type":
                        fields: dict[str, Any] = {}
                        ftypes: dict[str, str] = {}
                        for fl in t_node.named_children:
                            if fl.type == "field_declaration_list":
                                for fd in fl.named_children:
                                    if fd.type == "field_declaration":
                                        ft_raw = _txt(fd.child_by_field_name("type"))
                                        ft_clean = ft_raw.lstrip("*").split(".")[-1]
                                        default = False if ft_raw == "bool" else 0 if ft_raw in {"int", "int64", "float64"} else "" if ft_raw == "string" else None
                                        for ch in fd.named_children:
                                            if ch.type == "field_identifier":
                                                fname = _txt(ch)
                                                if default is not None:
                                                    fields[fname] = default
                                                elif ft_clean and ft_clean not in _PRIMITIVE_TYPES and "[" not in ft_raw and "map" not in ft_raw:
                                                    ftypes[fname] = ft_clean
                        structs[name] = fields
                        struct_field_types[name] = ftypes
    # Check New<Struct> functions for explicit initial scalar values (e.g. balance: 1000)
    for top in root.named_children:
        if top.type == "function_declaration":
            body = top.child_by_field_name("body")
            if not body:
                continue
            stack = [body]
            while stack:
                cur = stack.pop()
                if cur.type == "composite_literal":
                    t_name = _txt(cur.child_by_field_name("type")).lstrip("*")
                    if t_name in structs:
                        val_node = cur.child_by_field_name("body")
                        if val_node:
                            for el in val_node.named_children:
                                if el.type == "keyed_element" and len(el.named_children) >= 2:
                                    k = _txt(el.named_children[0])
                                    ok, v = _go_scalar(el.named_children[1].named_children[0] if el.named_children[1].named_children else el.named_children[1])
                                    if ok and k in structs[t_name]:
                                        structs[t_name][k] = v
                stack.extend(cur.named_children)

    procs_by_owner: dict[str, dict[str, dict[str, Any]]] = {k: {} for k in structs}
    written_by_owner: dict[str, dict[str, list[Any]]] = {k: {} for k in structs}
    for top in root.named_children:
        if top.type != "method_declaration":
            continue
        recv_list = top.child_by_field_name("receiver")
        if not recv_list or not recv_list.named_children:
            continue
        rdecl = recv_list.named_children[0]
        recv_name = _txt(rdecl.child_by_field_name("name"))
        recv_type = _txt(rdecl.child_by_field_name("type")).lstrip("*").split("[", 1)[0].strip()
        if not recv_type:
            continue
        if recv_type not in structs:
            structs[recv_type] = {}
            struct_field_types[recv_type] = {}
            procs_by_owner[recv_type] = {}
            written_by_owner[recv_type] = {}
        m_name = _txt(top.child_by_field_name("name"))
        params_node = top.child_by_field_name("parameters")
        params: list[str] = []
        if params_node:
            for pd in params_node.named_children:
                if pd.type == "parameter_declaration":
                    for ch in pd.named_children:
                        if ch.type == "identifier":
                            params.append(_txt(ch))
        body = top.child_by_field_name("body")
        if not body:
            continue
        state_fields = set(structs[recv_type].keys())
        b = _Builder()
        defer_stmts = _go_collect_defers(body)
        ok_exit = b.add({"id": b.fresh("ok"), "kind": "exit_ok"})
        err_exit = b.add({"id": b.fresh("err"), "kind": "exit_error", "reason": "go-error"})

        def wrap_defer(target: str) -> str:
            if not defer_stmts:
                return target
            return _lower_go_stmts(defer_stmts, b, recv_name, state_fields, target, target, lambda _e, _v: target)

        def make_ret(is_err: bool, val: dict[str, Any] | None) -> str:
            if is_err:
                eid = b.add({"id": b.fresh("err"), "kind": "exit_error", "reason": "return-err", **({"value": val} if val is not None else {})})
                return wrap_defer(eid)
            rid = b.add({"id": b.fresh("ret"), "kind": "exit_ok", **({"value": val} if val is not None else {})})
            return wrap_defer(rid)

        end_ok = wrap_defer(ok_exit)
        end_err = wrap_defer(err_exit)
        entry = _lower_go_stmts(
            _go_block_stmts(body), b, recv_name, state_fields, end_ok, end_err, make_ret, None, written_by_owner[recv_type]
        )
        procs_by_owner[recv_type][m_name] = {
            "name": m_name,
            "owner": recv_type,
            "params": params,
            "entry": entry,
            "nodes": b.nodes,
        }

    top_procs: dict[str, dict[str, Any]] = {}
    top_written: dict[str, list[Any]] = {}
    top_go_fn_names = {
        _txt(top.child_by_field_name("name"))
        for top in root.named_children
        if top.type == "function_declaration" and _txt(top.child_by_field_name("name"))
    }
    for top in root.named_children:
        if top.type != "function_declaration":
            continue
        f_name = _txt(top.child_by_field_name("name"))
        body = top.child_by_field_name("body")
        if not f_name or not body:
            continue
        params_node = top.child_by_field_name("parameters")
        params: list[str] = []
        if params_node:
            for pd in params_node.named_children:
                if pd.type == "parameter_declaration":
                    for ch in pd.named_children:
                        if ch.type == "identifier":
                            params.append(_txt(ch))
        b = _Builder()
        b.owner_procs = set(top_go_fn_names) - {f_name}
        defer_stmts = _go_collect_defers(body)
        ok_exit = b.add({"id": b.fresh("ok"), "kind": "exit_ok"})
        err_exit = b.add({"id": b.fresh("err"), "kind": "exit_error", "reason": "go-error"})

        def wrap_top_defer(target: str) -> str:
            if not defer_stmts:
                return target
            return _lower_go_stmts(defer_stmts, b, "", set(), target, target, lambda _e, _v: target)

        def make_top_ret(is_err: bool, val: dict[str, Any] | None) -> str:
            if is_err:
                eid = b.add({"id": b.fresh("err"), "kind": "exit_error", "reason": "return-err", **({"value": val} if val is not None else {})})
                return wrap_top_defer(eid)
            rid = b.add({"id": b.fresh("ret"), "kind": "exit_ok", **({"value": val} if val is not None else {})})
            return wrap_top_defer(rid)

        end_ok = wrap_top_defer(ok_exit)
        end_err = wrap_top_defer(err_exit)
        entry = _lower_go_stmts(
            _go_block_stmts(body), b, "", set(), end_ok, end_err, make_top_ret, None, top_written
        )
        top_procs[f_name] = {
            "name": f_name,
            "owner": "<module>",
            "params": params,
            "entry": entry,
            "nodes": b.nodes,
        }

    out_mods = [
        {
            "version": "behavior-ir-v1",
            "language": "go",
            "file": file_path,
            "owner": owner,
            "initialState": fields,
            "fieldTypes": struct_field_types.get(owner, {}),
            "imports": imports,
            "writtenProps": written_by_owner.get(owner, {}),
            "procs": procs_by_owner[owner],
        }
        for owner, fields in structs.items()
    ]
    if top_procs:
        out_mods.append({
            "version": "behavior-ir-v1",
            "language": "go",
            "file": file_path,
            "owner": "<module>",
            "initialState": {},
            "fieldTypes": {},
            "imports": imports,
            "writtenProps": top_written,
            "procs": top_procs,
        })
    return out_mods


# ============================================================================
# TYPESCRIPT LOWERING (tree-sitter-typescript -- 100% static, zero execution)
# ============================================================================

def _ts_unwrap_casts(node: Node | None) -> Node | None:
    while node is not None and node.type in {
        "as_expression",
        "satisfies_expression",
        "non_null_expression",
        "parenthesized_expression",
        "type_assertion",
        "instantiation_expression",
    }:
        if not node.named_children:
            break
        node = node.named_children[0]
    return node


def _ts_scalar(node: Node | None) -> tuple[bool, Any]:
    node = _ts_unwrap_casts(node)
    if node is None:
        return False, None
    t = node.type
    s = _txt(node)
    if t == "true":
        return True, True
    if t == "false":
        return True, False
    if t == "null":
        return True, None
    if t == "number":
        try:
            return True, int(s) if "." not in s else float(s)
        except ValueError:
            return False, None
    if t == "string":
        try:
            return True, json.loads(s) if s.startswith('"') else s[1:-1]
        except Exception:
            return True, s[1:-1]
    if t == "unary_expression" and s.startswith("-"):
        ok, v = _ts_scalar(node.child_by_field_name("argument"))
        if ok and isinstance(v, (int, float)) and not isinstance(v, bool):
            return True, -v
    return False, None


def _ts_member_chain(node: Node | None) -> list[str] | None:
    node = _ts_unwrap_casts(node)
    if node is None:
        return None
    if node.type in {"identifier", "this"}:
        return [_txt(node)]
    if node.type == "call_expression":
        fn = _ts_unwrap_casts(node.child_by_field_name("function"))
        if fn is not None and fn.type == "identifier":
            cargs = node.child_by_field_name("arguments")
            first_arg = cargs.named_children[0] if cargs and cargs.named_children else None
            if first_arg is not None:
                arg_chain = _ts_member_chain(first_arg)
                if arg_chain and arg_chain[0] == "this" and len(arg_chain) == 2:
                    return arg_chain
            return [_txt(fn)]
        return None
    if node.type == "member_expression":
        left = _ts_member_chain(node.child_by_field_name("object"))
        prop = _txt(node.child_by_field_name("property"))
        if left and prop:
            return [*left, prop]
    return None


def _ts_extract_regex_literal(
    node: Node | None,
    regex_consts: dict[str, tuple[str, str]] | None = None,
) -> tuple[str, str] | None:
    """Extract (pattern, flags) from a JS/TS regex literal, `new RegExp(...)`, or module-level regex constant."""
    node = _ts_unwrap_casts(node)
    if node is None:
        return None
    if node.type == "regex":
        pat_node = node.child_by_field_name("pattern")
        flags_node = node.child_by_field_name("flags")
        pat = _txt(pat_node) if pat_node is not None else ""
        flags = _txt(flags_node) if flags_node is not None else ""
        if pat and len(pat) <= 256:
            return (pat, flags)
        return None
    if node.type == "new_expression":
        ctor = _txt(node.child_by_field_name("constructor"))
        if ctor == "RegExp":
            cargs = node.child_by_field_name("arguments")
            arg_list = list(cargs.named_children) if cargs else []
            if arg_list:
                ok_p, pat = _ts_scalar(arg_list[0])
                if ok_p and isinstance(pat, str) and pat and len(pat) <= 256:
                    flags = ""
                    if len(arg_list) >= 2:
                        ok_f, f_val = _ts_scalar(arg_list[1])
                        if ok_f and isinstance(f_val, str):
                            flags = f_val
                    return (pat, flags)
        return None
    if node.type == "identifier" and regex_consts:
        hit = regex_consts.get(_txt(node))
        if hit is not None:
            return hit
    return None


def _ts_is_regex_test_call(
    node: Node | None,
    regex_consts: dict[str, tuple[str, str]] | None = None,
) -> bool:
    cur = _ts_unwrap_await(node)
    if cur is None or cur.type != "call_expression":
        return False
    fn = _ts_unwrap_casts(cur.child_by_field_name("function"))
    if fn is None or fn.type != "member_expression":
        return False
    if _txt(fn.child_by_field_name("property")) not in {"test", "exec"}:
        return False
    return _ts_extract_regex_literal(fn.child_by_field_name("object"), regex_consts) is not None


_TS_STR_OP_MAP: dict[str, str] = {
    "split": "split",
    "replace": "replace",
    "replaceAll": "replace",
    "trim": "trim",
    "trimStart": "trimStart",
    "trimEnd": "trimEnd",
    "startsWith": "startsWith",
    "endsWith": "endsWith",
    "toLowerCase": "toLowerCase",
    "toUpperCase": "toUpperCase",
    "join": "join",
    "slice": "slice",
}

_TS_PURE_ARRAY_OPS = {"filter", "map", "some", "every"}

_JSX_VISUAL_ATTRS = {"class", "className", "style", "classList", "data-testid"}


def _ts_decode_template_escape(esc: str) -> str:
    table = {
        "\\n": "\n",
        "\\r": "\r",
        "\\t": "\t",
        "\\\\": "\\",
        "\\`": "`",
        "\\$": "$",
        '\\"': '"',
        "\\'": "'",
    }
    return table.get(esc, esc[1:] if esc.startswith("\\") and len(esc) == 2 else esc)


def _ts_extract_set_literal(
    node: Node | None,
    set_consts: dict[str, list[Any]] | None = None,
) -> list[Any] | None:
    """Extract a bounded scalar literal list from `new Set([...])`, `[...]`, or a known const Set/Array identifier."""
    node = _ts_unwrap_casts(node)
    if node is None:
        return None
    if node.type == "identifier" and set_consts:
        hit = set_consts.get(_txt(node))
        if hit is not None:
            return hit
        return None
    arr_node: Node | None = None
    if node.type == "new_expression":
        ctor = _txt(node.child_by_field_name("constructor"))
        if ctor == "Set":
            cargs = node.child_by_field_name("arguments")
            arg_list = list(cargs.named_children) if cargs and cargs.type == "arguments" else []
            if not arg_list:
                return []
            first = _ts_unwrap_casts(arg_list[0])
            if first is not None and first.type == "array":
                arr_node = first
    elif node.type == "array":
        arr_node = node
    if arr_node is None:
        return None
    if len(arr_node.named_children) > 32:
        return None
    vals: list[Any] = []
    for ch in arr_node.named_children:
        ok, sval = _ts_scalar(ch)
        if not ok or sval is None:
            return None
        vals.append(sval)
    return vals


def _ts_is_set_has_call(
    node: Node | None,
    set_consts: dict[str, list[Any]] | None = None,
) -> bool:
    cur = _ts_unwrap_await(node)
    if cur is None or cur.type != "call_expression":
        return False
    fn = _ts_unwrap_casts(cur.child_by_field_name("function"))
    if fn is None or fn.type != "member_expression":
        return False
    if _txt(fn.child_by_field_name("property")) not in {"has", "includes"}:
        return False
    cargs = cur.child_by_field_name("arguments")
    arg_list = list(cargs.named_children) if cargs and cargs.type == "arguments" else []
    if len(arg_list) != 1:
        return False
    elts = _ts_extract_set_literal(fn.child_by_field_name("object"), set_consts)
    return elts is not None and len(elts) > 0


def _ts_cb_has_imperative_effect(node: Node) -> bool:
    """Return True if callback AST contains async/await, yield, throw, try, loops, or mutations."""
    stack = [node]
    seen = 0
    while stack and seen < 120:
        cur = stack.pop()
        seen += 1
        if cur.type in {
            "await_expression",
            "yield_expression",
            "throw_statement",
            "try_statement",
            "for_statement",
            "for_in_statement",
            "while_statement",
            "do_statement",
            "switch_statement",
            "assignment_expression",
            "augmented_assignment_expression",
            "update_expression",
        }:
            return True
        if cur.type in {"arrow_function", "function_expression", "generator_function"} and cur != node:
            continue
        stack.extend(cur.named_children)
    return False


def _ts_is_this_dep_call(node: Node | None) -> bool:
    cur = _ts_unwrap_casts(node)
    if cur is None or cur.type != "call_expression":
        return False
    chain = _ts_member_chain(cur.child_by_field_name("function"))
    return bool(chain and chain[0] == "this" and len(chain) >= 3)


def _ts_can_lower_pure_block_stmts(stmts: list[Node], depth: int = 0) -> bool:
    if not stmts or len(stmts) > 8 or depth > 4:
        return False
    for idx, st in enumerate(stmts):
        if st.type in {"lexical_declaration", "variable_declaration"}:
            has_decl = False
            for decl in st.named_children:
                if decl.type != "variable_declarator":
                    continue
                name_n = decl.child_by_field_name("name")
                val_n = decl.child_by_field_name("value")
                if name_n is None or name_n.type != "identifier" or val_n is None:
                    return False
                has_decl = True
            if not has_decl:
                return False
            continue
        if st.type == "return_statement":
            return True
        if st.type == "if_statement":
            cons_stmts = _ts_block_stmts(st.child_by_field_name("consequence"))
            if not _ts_can_lower_pure_block_stmts(cons_stmts, depth + 1):
                return False
            alt_node = st.child_by_field_name("alternative")
            if alt_node is not None:
                alt_stmts = _ts_block_stmts(alt_node)
                return _ts_can_lower_pure_block_stmts(alt_stmts, depth + 1)
            return _ts_can_lower_pure_block_stmts(stmts[idx + 1 :], depth + 1)
        return False
    return False


def _ts_extract_pure_array_cb(
    cb_node: Node | None,
) -> tuple[str, Node, str | None] | None:
    """Extract `(param_name, body_node, idx_param)` for pure arrow/function callbacks (.map/.filter/.some/.every)."""
    cb = _ts_unwrap_casts(cb_node)
    if cb is None or cb.type not in {"arrow_function", "function_expression"}:
        return None
    if _txt(cb).lstrip().startswith("async"):
        return None
    body = cb.child_by_field_name("body")
    if body is None:
        return None
    if _ts_cb_has_imperative_effect(body):
        return None
    param_name = ""
    idx_param: str | None = None
    param_node = cb.child_by_field_name("parameter")
    if param_node is not None and param_node.type == "identifier":
        param_name = _txt(param_node)
    else:
        params = cb.child_by_field_name("parameters")
        if params and 1 <= len(params.named_children) <= 2:
            p0 = params.named_children[0]
            pat0 = p0.child_by_field_name("pattern")
            if pat0 is not None and pat0.type == "identifier":
                param_name = _txt(pat0)
            elif p0.type == "identifier":
                param_name = _txt(p0)
            if len(params.named_children) == 2:
                p1 = params.named_children[1]
                pat1 = p1.child_by_field_name("pattern")
                if pat1 is not None and pat1.type == "identifier":
                    idx_param = _txt(pat1)
                elif p1.type == "identifier":
                    idx_param = _txt(p1)
                else:
                    return None
    if not param_name:
        return None
    if body.type == "statement_block":
        if not _ts_can_lower_pure_block_stmts(list(body.named_children)):
            return None
        return (param_name, body, idx_param)
    # Reject direct `this.<dep>.<meth>(...)` I/O calls so `Promise.all(xs.map(x => this.client.send(x)))` keeps inLoop CFG lowering
    if _ts_is_this_dep_call(body):
        return None
    return (param_name, body, idx_param)


def _ts_lower_pure_block_stmts(
    stmts: list[Node],
    state_fields: set[str],
    closure_fields: set[str] | None,
    regex_consts: dict[str, tuple[str, str]] | None,
    set_consts: dict[str, list[Any]] | None,
    bindings: dict[str, dict[str, Any]],
    depth: int = 0,
) -> dict[str, Any] | None:
    if not stmts or depth > 4:
        return None
    cur_bindings = dict(bindings)
    for idx, st in enumerate(stmts):
        if st.type in {"lexical_declaration", "variable_declaration"}:
            for decl in st.named_children:
                if decl.type != "variable_declarator":
                    continue
                name_n = decl.child_by_field_name("name")
                val_n = decl.child_by_field_name("value")
                if name_n is None or name_n.type != "identifier" or val_n is None:
                    return None
                cur_bindings[_txt(name_n)] = _ts_expr(
                    val_n, state_fields, closure_fields, regex_consts, set_consts, cur_bindings
                )
            continue
        if st.type == "return_statement":
            if not st.named_children:
                return _lit(None)
            return _ts_expr(
                st.named_children[0], state_fields, closure_fields, regex_consts, set_consts, cur_bindings
            )
        if st.type == "if_statement":
            cond_n = st.child_by_field_name("condition")
            if cond_n is not None and cond_n.type == "parenthesized_expression" and cond_n.named_children:
                cond_n = cond_n.named_children[0]
            cond_e = _ts_expr(cond_n, state_fields, closure_fields, regex_consts, set_consts, cur_bindings)
            cons_e = _ts_lower_pure_block_stmts(
                _ts_block_stmts(st.child_by_field_name("consequence")),
                state_fields, closure_fields, regex_consts, set_consts, cur_bindings, depth + 1,
            )
            if cons_e is None:
                return None
            alt_node = st.child_by_field_name("alternative")
            if alt_node is not None:
                alt_e = _ts_lower_pure_block_stmts(
                    _ts_block_stmts(alt_node),
                    state_fields, closure_fields, regex_consts, set_consts, cur_bindings, depth + 1,
                )
            else:
                alt_e = _ts_lower_pure_block_stmts(
                    stmts[idx + 1 :],
                    state_fields, closure_fields, regex_consts, set_consts, cur_bindings, depth + 1,
                )
            if alt_e is None:
                return None
            return {
                "op": "str_op",
                "method": "ternary",
                "target": cond_e,
                "args": [cons_e, alt_e],
            }
        return None
    return None


def _ts_is_str_op_call(node: Node | None) -> bool:
    cur = _ts_unwrap_await(node)
    if cur is None or cur.type != "call_expression":
        return False
    fn = _ts_unwrap_casts(cur.child_by_field_name("function"))
    if fn is None or fn.type != "member_expression":
        return False
    prop = _txt(fn.child_by_field_name("property"))
    cargs = cur.child_by_field_name("arguments")
    arg_list = list(cargs.named_children) if cargs and cargs.type == "arguments" else []
    if prop in _TS_STR_OP_MAP:
        return len(arg_list) <= 2
    if prop in _TS_PURE_ARRAY_OPS and len(arg_list) == 1:
        return _ts_extract_pure_array_cb(arg_list[0]) is not None
    return False


def _ts_jsx_expr(
    node: Node,
    state_fields: set[str],
    closure_fields: set[str] | None,
    regex_consts: dict[str, tuple[str, str]] | None,
) -> dict[str, Any]:
    """Lower a JSX element/fragment into a compact deterministic IR object preserving tag, dynamic logic props, and conditional children (ignoring purely visual styling props)."""
    tag = "Fragment"
    fields: dict[str, dict[str, Any]] = {}
    opening: Node | None = None
    if node.type == "jsx_self_closing_element":
        opening = node
    elif node.type == "jsx_element":
        for ch in node.named_children:
            if ch.type == "jsx_opening_element":
                opening = ch
                break
    if opening is not None:
        nm = opening.child_by_field_name("name")
        if nm is not None:
            tag = _txt(nm)
        for ch in opening.named_children:
            if len(fields) >= 8:
                break
            if ch.type == "jsx_attribute":
                an = ch.named_children[0] if ch.named_children else None
                av = ch.named_children[1] if len(ch.named_children) >= 2 else None
                aname = _txt(an) if an is not None else ""
                if not aname or aname in _JSX_VISUAL_ATTRS or aname.startswith("aria-"):
                    continue
                if av is None:
                    fields[aname] = _lit(True)
                elif av.type == "jsx_expression" and av.named_children:
                    inner = _ts_unwrap_casts(av.named_children[0])
                    if inner is not None and inner.type not in {"arrow_function", "function_expression"}:
                        fields[aname] = _ts_expr(inner, state_fields, closure_fields, regex_consts)
                elif av.type == "string":
                    ok_s, sv = _ts_scalar(av)
                    if ok_s:
                        fields[aname] = _lit(sv)
    fields["__jsx__"] = _lit(tag)
    cond_idx = 0
    for ch in node.named_children:
        if cond_idx >= 4:
            break
        if ch.type == "jsx_expression" and ch.named_children:
            inner = _ts_unwrap_casts(ch.named_children[0])
            if inner is not None and inner.type in {"ternary_expression", "binary_expression"}:
                fields[f"__child{cond_idx}__"] = _ts_expr(inner, state_fields, closure_fields, regex_consts)
                cond_idx += 1
    return {"op": "obj", "fields": fields}


def _ts_expr(
    node: Node | None,
    state_fields: set[str],
    closure_fields: set[str] | None = None,
    regex_consts: dict[str, tuple[str, str]] | None = None,
    set_consts: dict[str, list[Any]] | None = None,
    bindings: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    node = _ts_unwrap_casts(node)
    if node is None:
        return _lit(None)
    if node.type == "await_expression" and node.named_children:
        return _ts_expr(node.named_children[0], state_fields, closure_fields, regex_consts, set_consts, bindings)
    if node.type == "template_string":
        parts: list[dict[str, Any]] = []
        buf: list[str] = []
        for ch in node.children:
            if ch.type == "string_fragment":
                buf.append(_txt(ch))
            elif ch.type == "escape_sequence":
                buf.append(_ts_decode_template_escape(_txt(ch)))
            elif ch.type == "template_substitution":
                if buf:
                    parts.append(_lit("".join(buf)))
                    buf = []
                if ch.named_children:
                    parts.append(_ts_expr(ch.named_children[0], state_fields, closure_fields, regex_consts, set_consts, bindings))
        if buf:
            parts.append(_lit("".join(buf)))
        if not parts:
            return _lit("")
        cur_t = parts[0]
        for part in parts[1:]:
            cur_t = _bin("+", cur_t, part)
        return cur_t
    ok, val = _ts_scalar(node)
    if ok:
        return _lit(val)
    if node.type == "identifier":
        name = _txt(node)
        if name == "undefined":
            return _lit(None)
        if bindings and name in bindings:
            return bindings[name]
        if closure_fields and name in closure_fields:
            return _field(name)
        return _local(name)
    if node.type == "subscript_expression":
        obj_n = node.child_by_field_name("object")
        idx_n = node.child_by_field_name("index")
        if obj_n is not None and idx_n is not None:
            return {
                "op": "subscript",
                "obj": _ts_expr(obj_n, state_fields, closure_fields, regex_consts, set_consts, bindings),
                "key": _ts_expr(idx_n, state_fields, closure_fields, regex_consts, set_consts, bindings),
                "strict": False,
            }
    if node.type in {"jsx_element", "jsx_self_closing_element", "jsx_fragment"}:
        return _ts_jsx_expr(node, state_fields, closure_fields, regex_consts)
    if node.type == "ternary_expression":
        cond_e = _ts_expr(node.child_by_field_name("condition"), state_fields, closure_fields, regex_consts, set_consts, bindings)
        cons_e = _ts_expr(node.child_by_field_name("consequence"), state_fields, closure_fields, regex_consts, set_consts, bindings)
        alt_e = _ts_expr(node.child_by_field_name("alternative"), state_fields, closure_fields, regex_consts, set_consts, bindings)
        return {
            "op": "str_op",
            "method": "ternary",
            "target": cond_e,
            "args": [cons_e, alt_e],
        }
    if node.type == "member_expression" and _txt(node.child_by_field_name("property")) == "length":
        obj = _ts_unwrap_casts(node.child_by_field_name("object"))
        if obj and obj.type == "call_expression":
            ofn = _ts_unwrap_casts(obj.child_by_field_name("function"))
            oargs = obj.child_by_field_name("arguments")
            if ofn and _txt(ofn) in {"Object.keys", "Object.values", "Object.entries"} and oargs and oargs.named_children:
                return _prop(_ts_expr(oargs.named_children[0], state_fields, closure_fields, regex_consts, set_consts, bindings), "length")
    if node.type == "call_expression":
        cfn = _ts_unwrap_casts(node.child_by_field_name("function"))
        cargs = node.child_by_field_name("arguments")
        if cfn and _txt(cfn) == "Array.isArray" and cargs and cargs.named_children:
            return _prop(_ts_expr(cargs.named_children[0], state_fields, closure_fields, regex_consts, set_consts, bindings), "isArray")
        arg_nodes = list(cargs.named_children) if cargs and cargs.type == "arguments" else []
        if cfn and cfn.type == "member_expression":
            prop_txt = _txt(cfn.child_by_field_name("property"))
            if prop_txt in {"test", "exec"} and arg_nodes:
                rx = _ts_extract_regex_literal(cfn.child_by_field_name("object"), regex_consts)
                if rx is not None:
                    return {
                        "op": "regex_test",
                        "pattern": rx[0],
                        "flags": rx[1],
                        "arg": _ts_expr(arg_nodes[0], state_fields, closure_fields, regex_consts, set_consts, bindings),
                    }
            if prop_txt in {"has", "includes"} and len(arg_nodes) == 1:
                set_elts = _ts_extract_set_literal(cfn.child_by_field_name("object"), set_consts)
                if set_elts is not None and len(set_elts) > 0:
                    lhs_e = _ts_expr(arg_nodes[0], state_fields, closure_fields, regex_consts, set_consts, bindings)
                    cur_cmp = _bin("==", lhs_e, _lit(set_elts[0]))
                    for elt_val in set_elts[1:]:
                        cur_cmp = _bin("||", cur_cmp, _bin("==", lhs_e, _lit(elt_val)))
                    return cur_cmp
            if prop_txt in _TS_STR_OP_MAP and len(arg_nodes) <= 2:
                return {
                    "op": "str_op",
                    "method": _TS_STR_OP_MAP[prop_txt],
                    "target": _ts_expr(cfn.child_by_field_name("object"), state_fields, closure_fields, regex_consts, set_consts, bindings),
                    "args": [_ts_expr(a, state_fields, closure_fields, regex_consts, set_consts, bindings) for a in arg_nodes],
                }
            if prop_txt in _TS_PURE_ARRAY_OPS and len(arg_nodes) == 1:
                cb_info = _ts_extract_pure_array_cb(arg_nodes[0])
                if cb_info is not None:
                    cb_param, cb_body, cb_idx = cb_info
                    cb_bindings: dict[str, dict[str, Any]] = dict(bindings or {})
                    cb_bindings.pop(cb_param, None)
                    if cb_idx is not None:
                        cb_bindings[cb_idx] = _local("__idx__")
                    if cb_body.type == "statement_block":
                        lowered_body = _ts_lower_pure_block_stmts(
                            list(cb_body.named_children),
                            state_fields, closure_fields, regex_consts, set_consts, cb_bindings,
                        )
                    else:
                        lowered_body = _ts_expr(
                            cb_body, state_fields, closure_fields, regex_consts, set_consts, cb_bindings
                        )
                    if lowered_body is not None:
                        return {
                            "op": "str_op",
                            "method": f"arr_{prop_txt}",
                            "target": _ts_expr(cfn.child_by_field_name("object"), state_fields, closure_fields, regex_consts, set_consts, bindings),
                            "args": [_lit(cb_param), lowered_body],
                        }
            # Preserve nested member calls (e.g. `JSON.stringify(obj)`, `crypto.randomUUID()`, `Bun.file(p)`)
            if prop_txt:
                return {
                    "op": "str_op",
                    "method": f"call:{prop_txt}",
                    "target": _ts_expr(cfn.child_by_field_name("object"), state_fields, closure_fields, regex_consts, set_consts, bindings),
                    "args": [_ts_expr(a, state_fields, closure_fields, regex_consts, set_consts, bindings) for a in arg_nodes[:8]],
                }
        if cfn and cfn.type == "identifier":
            return {
                "op": "str_op",
                "method": "call",
                "target": _lit(_txt(cfn)),
                "args": [_ts_expr(a, state_fields, closure_fields, regex_consts, set_consts, bindings) for a in arg_nodes[:8]],
            }
    chain = _ts_member_chain(node)
    if chain:
        if chain[0] == "this" and len(chain) == 1:
            return _local("this")
        if chain[0] == "this" and len(chain) == 2:
            return _field(chain[1])
        if chain[0] == "this" and len(chain) >= 3 and chain[1] not in state_fields:
            return _ext_prop(".".join(chain[1:]))
        if chain[0] != "this" and bindings and chain[0] in bindings:
            base = bindings[chain[0]]
            start = 1
        elif chain[0] != "this" and closure_fields and chain[0] in closure_fields:
            base = _field(chain[0])
            start = 1
        else:
            base = _field(chain[1]) if chain[0] == "this" else _local(chain[0])
            start = 2 if chain[0] == "this" else 1
        for p in chain[start:]:
            base = _prop(base, p)
        return base
    if node.type == "unary_expression":
        op = _txt(node.child_by_field_name("operator"))
        if op == "!":
            return _not(_ts_expr(node.child_by_field_name("argument"), state_fields, closure_fields, regex_consts, set_consts, bindings))
    if node.type == "binary_expression":
        op = _txt(node.child_by_field_name("operator"))
        op_map = {"===": "==", "!==": "!=", "==": "==", "!=": "!=", "<": "<", "<=": "<=", ">": ">", ">=": ">=", "&&": "&&", "||": "||", "??": "||", "+": "+", "-": "-"}
        mapped = op_map.get(op)
        if mapped:
            return _bin(
                mapped,
                _ts_expr(node.child_by_field_name("left"), state_fields, closure_fields, regex_consts, set_consts, bindings),
                _ts_expr(node.child_by_field_name("right"), state_fields, closure_fields, regex_consts, set_consts, bindings),
            )
    if node.type == "new_expression":
        ctor = _txt(node.child_by_field_name("constructor"))
        cargs = node.child_by_field_name("arguments")
        arg_nodes = list(cargs.named_children) if cargs and cargs.type == "arguments" else []
        if ctor == "URL" and arg_nodes:
            return {
                "op": "str_op",
                "method": "new_url",
                "target": _ts_expr(arg_nodes[0], state_fields, closure_fields, regex_consts, set_consts, bindings),
                "args": [_ts_expr(arg_nodes[1], state_fields, closure_fields, regex_consts, set_consts, bindings)] if len(arg_nodes) >= 2 else [],
            }
        if ctor == "Set":
            if arg_nodes:
                first = _ts_unwrap_casts(arg_nodes[0])
                if first is not None and first.type == "array":
                    return _ts_expr(first, state_fields, closure_fields, regex_consts, set_consts, bindings)
                return _ts_expr(arg_nodes[0], state_fields, closure_fields, regex_consts, set_consts, bindings)
            return {"op": "arr", "items": []}
        if ctor and ctor[0].isupper() and ctor not in _TS_BUILTINS:
            return _local(ctor)
    if node.type == "object":
        if not node.named_children:
            return {"op": "obj", "fields": {}}
        fields: dict[str, dict[str, Any]] = {}
        spread_idx = 0
        for ch in node.named_children:
            if len(fields) >= 16:
                break
            if ch.type == "pair":
                k_node = ch.child_by_field_name("key")
                v_node = ch.child_by_field_name("value")
                k = _txt(k_node).strip("'\"`") if k_node else ""
                if k and v_node is not None:
                    fields[k] = _ts_expr(v_node, state_fields, closure_fields, regex_consts, set_consts, bindings)
            elif ch.type == "shorthand_property_identifier":
                k = _txt(ch)
                if k:
                    if bindings and k in bindings:
                        fields[k] = bindings[k]
                    else:
                        fields[k] = _field(k) if (closure_fields and k in closure_fields) else _local(k)
            elif ch.type == "spread_element" and ch.named_children:
                spread_e = _ts_expr(ch.named_children[0], state_fields, closure_fields, regex_consts, set_consts, bindings)
                if spread_e.get("op") == "obj" and isinstance(spread_e.get("fields"), dict):
                    for sk, sv in spread_e["fields"].items():
                        if len(fields) >= 16:
                            break
                        fields[sk] = sv
                else:
                    skey = "__spread__" if spread_idx == 0 else f"__spread_{spread_idx}__"
                    spread_idx += 1
                    fields[skey] = spread_e
        if fields:
            return {"op": "obj", "fields": fields}
    if node.type == "array":
        if not node.named_children:
            return {"op": "arr", "items": []}
        # Preserve capitalized-identifier-only arrays (e.g. `return [CourseCreatedDomainEvent]`) as JSON string literal
        if all(ch.type == "identifier" and _txt(ch)[:1].isupper() for ch in node.named_children):
            return _lit(json.dumps([_txt(ch) for ch in node.named_children], separators=(",", ":")))
        items: list[dict[str, Any]] = []
        for ch in node.named_children[:32]:
            if len(items) >= 32:
                break
            if ch.type == "spread_element" and ch.named_children:
                spread_e = _ts_expr(ch.named_children[0], state_fields, closure_fields, regex_consts, set_consts, bindings)
                if spread_e.get("op") == "arr" and isinstance(spread_e.get("items"), list):
                    for s_item in spread_e["items"]:
                        if len(items) >= 32:
                            break
                        items.append(s_item)
                else:
                    items.append(spread_e)
            else:
                items.append(_ts_expr(ch, state_fields, closure_fields, regex_consts, set_consts, bindings))
        if items:
            return {"op": "arr", "items": items}
    return _lit(None)


def _ts_unwrap_await(node: Node | None) -> Node | None:
    while node is not None:
        node = _ts_unwrap_casts(node)
        if node and node.type in {"await_expression", "yield_expression"} and node.named_children:
            node = node.named_children[0]
            continue
        break
    return node


def _ts_alias_target(
    node: Node | None, aliases: dict[str, str], receiver_helpers: dict[str, str]
) -> str | None:
    node = _ts_unwrap_await(node)
    if node is None:
        return None
    if node.type == "binary_expression" and _txt(node.child_by_field_name("operator")) in {"??", "||"}:
        return (
            _ts_alias_target(node.child_by_field_name("right"), aliases, receiver_helpers)
            or _ts_alias_target(node.child_by_field_name("left"), aliases, receiver_helpers)
        )
    if node.type == "ternary_expression":
        return (
            _ts_alias_target(node.child_by_field_name("alternative"), aliases, receiver_helpers)
            or _ts_alias_target(node.child_by_field_name("consequence"), aliases, receiver_helpers)
        )
    if node.type == "call_expression":
        chain = _ts_member_chain(node.child_by_field_name("function"))
        if chain and chain[0] == "this" and len(chain) == 2 and chain[1] in receiver_helpers:
            return receiver_helpers[chain[1]]
    chain = _ts_member_chain(node)
    if chain and chain[0] == "this" and len(chain) >= 2:
        return ".".join(chain[1:])
    if node.type == "identifier" and _txt(node) in aliases:
        return aliases[_txt(node)]
    return None


def _ts_collect_aliases(
    stmts: list[Node], receiver_helpers: dict[str, str]
) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for st in stmts:
        if st.type in {"lexical_declaration", "variable_declaration"}:
            for decl in st.named_children:
                if decl.type == "variable_declarator":
                    name = _txt(decl.child_by_field_name("name"))
                    tgt = _ts_alias_target(decl.child_by_field_name("value"), aliases, receiver_helpers)
                    if name and tgt:
                        aliases[name] = tgt
    return aliases


def _ts_extract_promise_callback_call(
    node: Node | None,
    state_fields: set[str],
    aliases: dict[str, str] | None = None,
) -> tuple[str, str, str, list[dict[str, Any]], str | None, bool, int, bool] | None:
    """Detect `new Promise((ok, fail) => { ... this.sink.send(..., (err, ...) => ...) })`
    and stream completion promises `new Promise((ok) => { req.on("end", () => ok(...)) })`."""
    node = _ts_unwrap_await(node)
    if not node or node.type != "new_expression":
        return None
    if _txt(node.child_by_field_name("constructor")) != "Promise":
        return None
    args = node.child_by_field_name("arguments")
    if not args or not args.named_children:
        return None
    exec_fn = args.named_children[0]
    if exec_fn.type not in {"arrow_function", "function_expression"}:
        return None
    exec_params = [
        _txt(p.child_by_field_name("pattern") or p)
        for p in (exec_fn.child_by_field_name("parameters").named_children if exec_fn.child_by_field_name("parameters") else ())
    ]
    ok_name = exec_params[0] if len(exec_params) >= 1 else None
    fail_name = exec_params[1] if len(exec_params) >= 2 else None
    body = exec_fn.child_by_field_name("body")
    if not body:
        return None
    body_txt = _txt(body)
    has_close_guard = any(
        tok in body_txt
        for tok in (
            '"close"',
            "'close'",
            '"offline"',
            "'offline'",
            '"disconnect"',
            "'disconnect'",
            '"aborted"',
            "'aborted'",
            '"abort"',
            "'abort'",
            "setTimeout",
        )
    )
    has_stream_guard = any(
        tok in body_txt
        for tok in (
            '"close"',
            "'close'",
            '"aborted"',
            "'aborted'",
            '"abort"',
            "'abort'",
            "setTimeout",
        )
    )

    candidate_calls: list[Node] = []

    def _collect_calls(stmt_node: Node) -> None:
        if stmt_node.type == "call_expression":
            candidate_calls.append(stmt_node)
            return
        if stmt_node.type == "expression_statement" and stmt_node.named_children:
            if stmt_node.named_children[0].type == "call_expression":
                candidate_calls.append(stmt_node.named_children[0])
            return
        if stmt_node.type in {"statement_block", "if_statement", "else_clause", "try_statement"}:
            for ch in stmt_node.named_children:
                if ch.type not in {"arrow_function", "function_expression"}:
                    _collect_calls(ch)

    _collect_calls(body)

    for call_node in reversed(candidate_calls):
        chain = _ts_member_chain(call_node.child_by_field_name("function"))
        if not chain or len(chain) < 2:
            continue
        cargs_node = call_node.child_by_field_name("arguments")
        cargs = list(cargs_node.named_children) if cargs_node else []
        if not cargs:
            continue
        cb = cargs[-1]
        cb_is_resolver = bool((ok_name and _txt(cb) == ok_name) or (fail_name and _txt(cb) == fail_name))
        if cb.type not in {"arrow_function", "function_expression"} and not cb_is_resolver:
            continue
        expr_args = [_ts_expr(a, state_fields) for a in cargs[:-1]]
        handles_err = False
        cb_param_count = 0
        if cb.type in {"arrow_function", "function_expression"}:
            cb_params = cb.child_by_field_name("parameters")
            if cb_params:
                cb_param_count = len(cb_params.named_children)
            elif cb.child_by_field_name("parameter") is not None:
                cb_param_count = 1
            cb_body_txt = _txt(cb.child_by_field_name("body"))
            handles_err = bool(fail_name and f"{fail_name}(" in cb_body_txt)
        elif cb_is_resolver:
            handles_err = bool(fail_name and _txt(cb) == fail_name)
            cb_param_count = 1
        if chain[0] == "this" and len(chain) >= 3:
            r = ".".join(chain[1:-1])
            m = chain[-1]
        elif aliases and chain[0] in aliases:
            head = aliases[chain[0]]
            rest = chain[1:-1]
            r = ".".join([head, *rest]) if rest else head
            m = chain[-1]
        else:
            r = ".".join(chain[:-1])
            m = chain[-1]

        # Stream completion listener inside Promise: e.g., req.on("end", () => resolve(body))
        if m in {"on", "once", "addListener", "prependOnceListener"} and len(cargs) >= 2:
            ev_txt = _txt(cargs[0]).strip("\"'`")
            if ev_txt in {"end", "finish"}:
                m_stream = f"on_{ev_txt}"
                return (f"{r}.{m_stream}", r, m_stream, expr_args, None, handles_err, cb_param_count, has_stream_guard)
            continue

        return (f"{r}.{m}", r, m, expr_args, None, handles_err, cb_param_count, has_close_guard)
    return None


def _ts_split_fluent_chain(
    node: Node | None,
) -> tuple[Node | None, list[tuple[str, list[Node]]]]:
    """Decompose fluent `.pipe(...)`, `.then(...)`, `.catch(...)`, `.finally(...)` chains into (base, stages)."""
    cur = _ts_unwrap_await(node)
    stages: list[tuple[str, list[Node]]] = []
    while cur is not None and cur.type == "call_expression":
        fn = _ts_unwrap_casts(cur.child_by_field_name("function"))
        if fn and fn.type == "member_expression":
            prop = _txt(fn.child_by_field_name("property"))
            if prop in {"pipe", "then", "catch", "finally"}:
                cargs = cur.child_by_field_name("arguments")
                stage_args = list(cargs.named_children) if cargs and cargs.type == "arguments" else []
                stages.append((prop, stage_args))
                cur = _ts_unwrap_await(fn.child_by_field_name("object"))
                continue
        break
    stages.reverse()
    return cur, stages


_TS_PIPE_OPS = {
    "tapError", "onError", "onInterrupt", "tapDefect", "tapErrorCause", "tapCause",
    "flatMap", "andThen", "tap", "map",
    "catch", "catchAll", "catchCause", "catchIf", "catchTag", "catchTags",
    "catchDecoding", "catchAllDefect", "catchAllCause",
    "orElse", "orElseSucceed",
    "ensuring", "onExit",
    "retry", "result", "either", "exit",
    "timeout", "timeoutOption", "timeoutFail", "timeoutFailCause", "timeoutTo", "timeoutOrElse",
}

_TS_TIMEOUT_PIPE_OPS = {"timeout", "timeoutOption", "timeoutFail", "timeoutFailCause", "timeoutTo", "timeoutOrElse"}

_TS_ROUTE_RECEIVERS = {
    "app", "router", "api", "server", "fastify", "hono", "routes", "v1", "v2", "express", "group",
}

_TS_ROUTE_METHODS = {"get", "post", "put", "delete", "patch", "del", "all"}


def _ts_pipe_op_info(op_node: Node) -> tuple[str, list[Node], str] | None:
    """Identify Effect-TS / Schema pipe operator calls like `Effect.tapError(...)`, `Effect.onInterrupt(...)`, `Effect.retry(...)`, `Schema.catchDecoding(...)`."""
    op_node = _ts_unwrap_await(op_node)
    if not op_node:
        return None
    if op_node.type == "member_expression":
        obj_txt = _txt(op_node.child_by_field_name("object"))
        meth = _txt(op_node.child_by_field_name("property"))
        if obj_txt in {"Effect", "Stream", "Schema"} and meth in {"result", "either", "exit"}:
            return (meth, [], f"{obj_txt}.{meth}")
        return None
    if op_node.type in {"arrow_function", "function_expression"}:
        op_body = _ts_unwrap_await(op_node.child_by_field_name("body"))
        if op_body is not None:
            body_info = _ts_pipe_op_info(op_body)
            if body_info is not None and body_info[0] in _TS_TIMEOUT_PIPE_OPS:
                return body_info
            _, body_stages = _ts_split_fluent_chain(op_body)
            for sk, sargs in body_stages:
                if sk == "pipe":
                    for sa in sargs:
                        sa_info = _ts_pipe_op_info(sa)
                        if sa_info is not None and sa_info[0] in _TS_TIMEOUT_PIPE_OPS:
                            return sa_info
        return None
    if op_node.type != "call_expression":
        return None
    fn = _ts_unwrap_casts(op_node.child_by_field_name("function"))
    cargs = op_node.child_by_field_name("arguments")
    op_args = list(cargs.named_children) if cargs and cargs.type == "arguments" else []
    if not fn:
        return None
    if fn.type == "member_expression":
        obj_txt = _txt(fn.child_by_field_name("object"))
        meth = _txt(fn.child_by_field_name("property"))
        if obj_txt in {"Effect", "Stream", "Schema"} or meth in _TS_PIPE_OPS:
            return (meth, op_args, f"{obj_txt}.{meth}")
    elif fn.type == "identifier":
        meth = _txt(fn)
        if meth in _TS_PIPE_OPS:
            return (meth, op_args, meth)
    return None


def _ts_cb_has_action(cb: Node) -> bool:
    """Return True if an inline callback contains a call, assignment, throw, or branch worth lowering."""
    body = cb.child_by_field_name("body")
    if body is None:
        return False
    stack = [body]
    seen = 0
    while stack and seen < 80:
        cur = stack.pop()
        seen += 1
        if cur.type in {"call_expression", "assignment_expression", "augmented_assignment_expression", "throw_statement", "if_statement", "try_statement"}:
            return True
        if cur.type in {"arrow_function", "function_expression", "generator_function"} and cur != body:
            continue
        stack.extend(cur.named_children)
    return False


def _ts_collect_route_handlers(
    root_node: Node | None,
    out_procs: dict[str, dict[str, Any]],
    owner: str,
    state_fields: set[str],
    receiver_helpers: dict[str, str] | None = None,
    written_props: dict[str, list[Any]] | None = None,
    closure_fields: set[str] | None = None,
) -> None:
    """Extract Express/Fastify/Hono route handler callback bodies into lowered procedures."""
    if root_node is None:
        return
    stack = [root_node]
    while stack:
        cur = stack.pop()
        if cur.type == "call_expression":
            fn = _ts_unwrap_casts(cur.child_by_field_name("function"))
            if fn and fn.type == "member_expression":
                meth = _txt(fn.child_by_field_name("property")).lower()
                obj_chain = _ts_member_chain(fn.child_by_field_name("object"))
                if meth in _TS_ROUTE_METHODS and obj_chain and obj_chain[-1].lower() in _TS_ROUTE_RECEIVERS:
                    cargs = cur.child_by_field_name("arguments")
                    arg_list = list(cargs.named_children) if cargs and cargs.type == "arguments" else []
                    if len(arg_list) >= 2:
                        ok_s, route_str = _ts_scalar(arg_list[0])
                        if ok_s and isinstance(route_str, str) and route_str.startswith("/"):
                            handler_node: Node | None = None
                            for cand in reversed(arg_list[1:]):
                                cand_u = _ts_unwrap_casts(cand)
                                if cand_u and cand_u.type in {"arrow_function", "function_expression"}:
                                    cb_body = cand_u.child_by_field_name("body")
                                    if cb_body and cb_body.type == "statement_block":
                                        handler_node = cand_u
                                        break
                            if handler_node is not None:
                                verb = "DELETE" if meth == "del" else meth.upper()
                                clean_route = re.sub(r"[^A-Za-z0-9_/:.-]+", "_", route_str)
                                proc_name = f"route_{verb}_{clean_route}"
                                if proc_name in out_procs:
                                    proc_name = f"{proc_name}_L{cur.start_point.row + 1}"
                                h_body = handler_node.child_by_field_name("body")
                                if h_body is not None:
                                    out_procs[proc_name] = _ts_lower_proc(
                                        proc_name,
                                        owner,
                                        handler_node.child_by_field_name("parameters"),
                                        h_body,
                                        state_fields,
                                        receiver_helpers,
                                        written_props,
                                        closure_fields,
                                    )
                                continue
        for ch in reversed(cur.named_children):
            stack.append(ch)


_TS_NON_CALL_IDENTS = {"undefined", "null", "true", "false", "this", "void", "NaN", "Infinity"}


def _ts_cb_param_names(cb: Node) -> set[str]:
    names: set[str] = set()
    p_single = cb.child_by_field_name("parameter")
    if p_single is not None:
        names.add(_txt(p_single))
    params_node = cb.child_by_field_name("parameters")
    if params_node is not None:
        for p in params_node.named_children:
            pat = p.child_by_field_name("pattern")
            if pat is not None:
                names.add(_txt(pat))
            elif p.type == "identifier":
                names.add(_txt(p))
    return names


def _ts_lower_fluent_operand(
    op_node: Node | None,
    b: _Builder,
    state_fields: set[str],
    normal_next: str,
    error_next: str,
    return_factory: Any,
    aliases: dict[str, str] | None,
    receiver_helpers: dict[str, str] | None,
    written_props: dict[str, list[Any]] | None,
    depth: int,
    bound_params: set[str] | None = None,
) -> str:
    if op_node is None or depth > 6:
        return normal_next
    op_node = _ts_unwrap_await(op_node)
    if op_node is None:
        return normal_next
    if op_node.type in {"arrow_function", "function_expression", "generator_function"}:
        cb_body = op_node.child_by_field_name("body")
        if cb_body is None:
            return normal_next
        if cb_body.type == "statement_block":
            return _lower_ts_stmts(
                list(cb_body.named_children),
                b,
                state_fields,
                normal_next,
                error_next,
                lambda _v: normal_next,
                aliases,
                receiver_helpers,
                written_props,
            )
        next_bound = set(bound_params or ()) | _ts_cb_param_names(op_node)
        return _ts_lower_fluent_operand(
            cb_body, b, state_fields, normal_next, error_next, return_factory,
            aliases, receiver_helpers, written_props, depth + 1, next_bound,
        )
    if op_node.type == "ternary_expression":
        cond = _ts_expr(op_node.child_by_field_name("condition"), state_fields, b.closure_fields)
        t_entry = _ts_lower_fluent_operand(
            op_node.child_by_field_name("consequence"),
            b, state_fields, normal_next, error_next, return_factory,
            aliases, receiver_helpers, written_props, depth + 1, bound_params,
        )
        f_entry = _ts_lower_fluent_operand(
            op_node.child_by_field_name("alternative"),
            b, state_fields, normal_next, error_next, return_factory,
            aliases, receiver_helpers, written_props, depth + 1, bound_params,
        )
        if t_entry == normal_next and f_entry == normal_next:
            return normal_next
        return b.add({
            "id": b.fresh("br"),
            "kind": "branch",
            "cond": cond,
            "trueNext": t_entry,
            "falseNext": f_entry,
            "site": f"L{op_node.start_point.row + 1}",
        })
    if op_node.type == "call_expression":
        lowered = _ts_lower_call_chain(
            op_node, b, state_fields, normal_next, error_next, return_factory,
            None, aliases, receiver_helpers, written_props, depth + 1,
        )
        return lowered if lowered is not None else normal_next
    if op_node.type == "identifier":
        ident = _txt(op_node)
        if ident and ident in b.owner_procs:
            return b.add({
                "id": b.fresh("call"),
                "kind": "call_internal",
                "proc": ident,
                "args": [],
                "normalNext": normal_next,
                "errorNext": error_next,
            })
        if (
            ident
            and ident not in _TS_NON_CALL_IDENTS
            and ident not in _TS_BUILTINS
            and ident not in (bound_params or set())
            and ident not in b.closure_fields
        ):
            return b.add(_ext_call_node(b.fresh("call"), ident, "", ident, [], normal_next, error_next))
    return normal_next


def _ts_apply_pipe_ops(
    pipe_ops: list[Node],
    b: _Builder,
    state_fields: set[str],
    cur_normal: str,
    cur_error: str,
    error_next: str,
    return_factory: Any,
    aliases: dict[str, str] | None,
    receiver_helpers: dict[str, str] | None,
    written_props: dict[str, list[Any]] | None,
    depth: int,
) -> tuple[str, str, bool]:
    """Apply a list of Effect/Schema pipe combinator nodes in reverse; returns (normal, error, has_timeout)."""
    has_timeout = False
    for op in reversed(pipe_ops):
        info = _ts_pipe_op_info(op)
        if info is None:
            continue
        op_name, op_args, op_boundary = info
        if op_name in _TS_TIMEOUT_PIPE_OPS:
            has_timeout = True
            continue
        if op_name in {"result", "either", "exit"}:
            cur_error = cur_normal
            continue
        if not op_args:
            continue
        if op_name in {"ensuring", "onExit"}:
            cur_normal = _ts_lower_fluent_operand(
                op_args[0], b, state_fields, cur_normal, cur_error, return_factory,
                aliases, receiver_helpers, written_props, depth + 1,
            )
            cur_error = _ts_lower_fluent_operand(
                op_args[0], b, state_fields, cur_error, cur_error, return_factory,
                aliases, receiver_helpers, written_props, depth + 1,
            )
        elif op_name in {"tapError", "onError", "onInterrupt", "tapDefect", "tapErrorCause", "tapCause"}:
            cur_error = _ts_lower_fluent_operand(
                op_args[0], b, state_fields, cur_error, cur_error, return_factory,
                aliases, receiver_helpers, written_props, depth + 1,
            )
        elif op_name in {"catch", "catchAll", "catchCause", "catchDecoding", "catchAllDefect", "catchAllCause", "orElse", "orElseSucceed"}:
            cur_error = _ts_lower_fluent_operand(
                op_args[0], b, state_fields, cur_normal, error_next, return_factory,
                aliases, receiver_helpers, written_props, depth + 1,
            )
        elif op_name in {"catchIf", "catchTag"} and len(op_args) >= 2:
            cur_error = _ts_lower_fluent_operand(
                op_args[-1], b, state_fields, cur_error, cur_error, return_factory,
                aliases, receiver_helpers, written_props, depth + 1,
            )
        elif op_name == "catchTags":
            obj_arg = _ts_unwrap_casts(op_args[0])
            if obj_arg and obj_arg.type == "object":
                for prop in reversed(obj_arg.named_children):
                    if prop.type == "pair":
                        cur_error = _ts_lower_fluent_operand(
                            prop.child_by_field_name("value"), b, state_fields, cur_normal, cur_error, return_factory,
                            aliases, receiver_helpers, written_props, depth + 1,
                        )
        elif op_name == "retry":
            retry_args = [_ts_expr(a, state_fields, b.closure_fields) for a in op_args]
            retry_hint = _arg_hint(", ".join(_txt(a) for a in op_args))
            r_recv = op_boundary.rsplit(".", 1)[0] if "." in op_boundary else "Effect"
            cur_error = b.add(
                _ext_call_node(b.fresh("call"), op_boundary, r_recv, "retry", retry_args, cur_normal, cur_error, retry_hint)
            )
        elif op_name in {"flatMap", "andThen", "tap", "map"}:
            cur_normal = _ts_lower_fluent_operand(
                op_args[0], b, state_fields, cur_normal, cur_error, return_factory,
                aliases, receiver_helpers, written_props, depth + 1,
            )
    return cur_normal, cur_error, has_timeout


def _ts_lift_nested_yield_args(
    call_node: Node | None,
    args_exprs: list[dict[str, Any]],
    b: _Builder,
    state_fields: set[str],
    outer_entry: str,
    error_next: str,
    return_factory: Any,
    aliases: dict[str, str] | None,
    receiver_helpers: dict[str, str] | None,
    written_props: dict[str, list[Any]] | None,
    depth: int,
) -> tuple[list[dict[str, Any]], str]:
    """Lift nested `yield* fn(...)` / `await fn(...)` call arguments into preceding CFG calls."""
    if call_node is None or call_node.type != "call_expression" or depth > 6:
        return args_exprs, outer_entry
    cargs = call_node.child_by_field_name("arguments")
    if not cargs or cargs.type != "arguments":
        return args_exprs, outer_entry
    raw_args = list(cargs.named_children)
    if len(raw_args) != len(args_exprs):
        return args_exprs, outer_entry
    lifted: list[tuple[int, Node, str]] = []
    updated = list(args_exprs)
    for idx, raw_arg in enumerate(raw_args):
        unwrapped = _ts_unwrap_casts(raw_arg)
        if unwrapped and unwrapped.type in {"yield_expression", "await_expression"} and unwrapped.named_children:
            inner = _ts_unwrap_await(unwrapped.named_children[0])
            if inner and inner.type == "call_expression":
                tmp = b.fresh("_arg")
                updated[idx] = _local(tmp)
                lifted.append((idx, inner, tmp))
    cur = outer_entry
    for _, inner, tmp in reversed(lifted):
        lowered = _ts_lower_call_chain(
            inner, b, state_fields, cur, error_next, return_factory,
            tmp, aliases, receiver_helpers, written_props, depth + 1,
        )
        if lowered is not None:
            cur = lowered
    return updated, cur


def _ts_split_chained_member_calls(
    node: Node | None,
    state_fields: set[str],
    aliases: dict[str, str] | None,
    closure_fields: set[str] | None,
) -> tuple[str, list[tuple[str, list[dict[str, Any]], str]]] | None:
    """Decompose chained fluent method calls like `res.status(500).json(body)` or `res.sendStatus(500).end()` into (receiver, [(method, args, arg_hint), ...])."""
    cur = _ts_unwrap_await(node)
    steps: list[tuple[str, list[dict[str, Any]], str]] = []
    while cur is not None and cur.type == "call_expression":
        fn = _ts_unwrap_casts(cur.child_by_field_name("function"))
        if fn is None or fn.type != "member_expression":
            return None
        meth = _txt(fn.child_by_field_name("property"))
        if not meth or meth in {"pipe", "then", "catch", "finally"}:
            return None
        cargs = cur.child_by_field_name("arguments")
        if cargs and cargs.type == "template_string":
            args = [_lit(_txt(cargs))]
            arg_hint = _arg_hint(_txt(cargs))
        else:
            args = [_ts_expr(a, state_fields, closure_fields) for a in (cargs.named_children if cargs else ())]
            raw_args = _txt(cargs) if cargs else ""
            arg_hint = _arg_hint(raw_args[1:-1] if raw_args.startswith("(") and raw_args.endswith(")") else raw_args)
        steps.append((meth, args, arg_hint))
        obj = _ts_unwrap_await(fn.child_by_field_name("object"))
        if obj is not None and obj.type == "call_expression":
            cur = obj
            continue
        chain = _ts_member_chain(obj)
        if chain and len(steps) >= 2:
            if chain[0] == "this" and len(chain) >= 2:
                recv = ".".join(chain[1:])
            elif aliases and chain[0] in aliases:
                head = aliases[chain[0]]
                rest = chain[1:]
                recv = ".".join([head, *rest]) if rest else head
            else:
                recv = ".".join(chain)
            if recv:
                steps.reverse()
                return (recv, steps)
        return None
    return None


def _ts_lower_call_chain(
    node: Node | None,
    b: _Builder,
    state_fields: set[str],
    normal_next: str,
    error_next: str,
    return_factory: Any,
    result_local: str | None = None,
    aliases: dict[str, str] | None = None,
    receiver_helpers: dict[str, str] | None = None,
    written_props: dict[str, list[Any]] | None = None,
    depth: int = 0,
) -> str | None:
    """Lower a TS/JS call expression including fluent `.pipe(...)`, `.then(...)`, `.catch(...)`, `.finally(...)`, `.map(...)`/`.forEach(...)`, Effect combinators, and IIFEs."""
    if node is None or depth > 8:
        return None
    if _ts_is_regex_test_call(node, b.regex_consts) or _ts_is_set_has_call(node, b.set_consts) or _ts_is_str_op_call(node):
        return None
    base, stages = _ts_split_fluent_chain(node)
    if base is not None and base.type == "ternary_expression" and not stages:
        cond = _ts_expr(base.child_by_field_name("condition"), state_fields, b.closure_fields, b.regex_consts, b.set_consts)
        t_node = base.child_by_field_name("consequence")
        f_node = base.child_by_field_name("alternative")
        t_entry = _ts_lower_call_chain(
            t_node, b, state_fields, normal_next, error_next, return_factory,
            result_local, aliases, receiver_helpers, written_props, depth + 1,
        )
        f_entry = _ts_lower_call_chain(
            f_node, b, state_fields, normal_next, error_next, return_factory,
            result_local, aliases, receiver_helpers, written_props, depth + 1,
        )
        if t_entry is not None or f_entry is not None:
            t_final = t_entry if t_entry is not None else (
                b.add({"id": b.fresh("asg"), "kind": "assign", "scope": "local", "target": result_local, "expr": _ts_expr(t_node, state_fields, b.closure_fields, b.regex_consts, b.set_consts), "next": normal_next})
                if result_local else normal_next
            )
            f_final = f_entry if f_entry is not None else (
                b.add({"id": b.fresh("asg"), "kind": "assign", "scope": "local", "target": result_local, "expr": _ts_expr(f_node, state_fields, b.closure_fields, b.regex_consts, b.set_consts), "next": normal_next})
                if result_local else normal_next
            )
            return b.add({
                "id": b.fresh("br"),
                "kind": "branch",
                "cond": cond,
                "trueNext": t_final,
                "falseNext": f_final,
                "site": f"L{base.start_point.row + 1}",
            })
        return None
    cur_normal = normal_next
    cur_error = error_next
    pipe_has_timeout = False
    for stage_kind, stage_args in reversed(stages):
        if stage_kind == "finally":
            if stage_args:
                fin = stage_args[0]
                cur_normal = _ts_lower_fluent_operand(
                    fin, b, state_fields, cur_normal, cur_error, return_factory,
                    aliases, receiver_helpers, written_props, depth + 1,
                )
                cur_error = _ts_lower_fluent_operand(
                    fin, b, state_fields, cur_error, cur_error, return_factory,
                    aliases, receiver_helpers, written_props, depth + 1,
                )
        elif stage_kind == "catch":
            if stage_args:
                cur_error = _ts_lower_fluent_operand(
                    stage_args[0], b, state_fields, cur_normal, error_next, return_factory,
                    aliases, receiver_helpers, written_props, depth + 1,
                )
        elif stage_kind == "then":
            if len(stage_args) >= 2:
                cur_error = _ts_lower_fluent_operand(
                    stage_args[1], b, state_fields, cur_normal, error_next, return_factory,
                    aliases, receiver_helpers, written_props, depth + 1,
                )
            if len(stage_args) >= 1:
                cur_normal = _ts_lower_fluent_operand(
                    stage_args[0], b, state_fields, cur_normal, cur_error, return_factory,
                    aliases, receiver_helpers, written_props, depth + 1,
                )
        elif stage_kind == "pipe":
            cur_normal, cur_error, has_to = _ts_apply_pipe_ops(
                stage_args, b, state_fields, cur_normal, cur_error, error_next,
                return_factory, aliases, receiver_helpers, written_props, depth,
            )
            if has_to:
                pipe_has_timeout = True

    if pipe_has_timeout:
        b.timeout_depth += 1
    try:
        if base is not None and base.type == "call_expression":
            bfn = _ts_unwrap_casts(base.child_by_field_name("function"))
            bargs = base.child_by_field_name("arguments")
            arg_nodes = list(bargs.named_children) if bargs and bargs.type == "arguments" else []

            # Inline IIFE: `(async () => { ... })()` or `((x) => { ... })(a)`
            if bfn is not None and bfn.type in {"arrow_function", "function_expression", "generator_function"}:
                return _ts_lower_fluent_operand(
                    bfn, b, state_fields, cur_normal, cur_error, return_factory,
                    aliases, receiver_helpers, written_props, depth + 1,
                )

            if bfn and bfn.type == "member_expression":
                bfn_txt = _txt(bfn)
                bprop = _txt(bfn.child_by_field_name("property"))

                # `Promise.all(items.map(...))` / `Promise.allSettled(...)` / `Promise.race(...)`
                if bfn_txt in {"Promise.all", "Promise.allSettled", "Promise.race"} and len(arg_nodes) == 1:
                    inner_arg = _ts_unwrap_await(arg_nodes[0])
                    if inner_arg and inner_arg.type == "call_expression":
                        lowered_inner = _ts_lower_call_chain(
                            inner_arg, b, state_fields, cur_normal, cur_error, return_factory,
                            result_local, aliases, receiver_helpers, written_props, depth + 1,
                        )
                        if lowered_inner is not None:
                            return lowered_inner

                # `Effect.acquireRelease(acquire, release)` and `Effect.acquireUseRelease(acquire, use, release)`
                if bfn_txt == "Effect.acquireRelease" and len(arg_nodes) >= 2:
                    rel_normal = _ts_lower_fluent_operand(
                        arg_nodes[1], b, state_fields, cur_normal, cur_error, return_factory,
                        aliases, receiver_helpers, written_props, depth + 1,
                    )
                    rel_error = _ts_lower_fluent_operand(
                        arg_nodes[1], b, state_fields, cur_error, cur_error, return_factory,
                        aliases, receiver_helpers, written_props, depth + 1,
                    )
                    return _ts_lower_fluent_operand(
                        arg_nodes[0], b, state_fields, rel_normal, rel_error, return_factory,
                        aliases, receiver_helpers, written_props, depth + 1,
                    )
                if bfn_txt == "Effect.acquireUseRelease" and len(arg_nodes) >= 3:
                    rel_normal = _ts_lower_fluent_operand(
                        arg_nodes[2], b, state_fields, cur_normal, cur_error, return_factory,
                        aliases, receiver_helpers, written_props, depth + 1,
                    )
                    rel_error = _ts_lower_fluent_operand(
                        arg_nodes[2], b, state_fields, cur_error, cur_error, return_factory,
                        aliases, receiver_helpers, written_props, depth + 1,
                    )
                    use_entry = _ts_lower_fluent_operand(
                        arg_nodes[1], b, state_fields, rel_normal, rel_error, return_factory,
                        aliases, receiver_helpers, written_props, depth + 1,
                    )
                    return _ts_lower_fluent_operand(
                        arg_nodes[0], b, state_fields, use_entry, cur_error, return_factory,
                        aliases, receiver_helpers, written_props, depth + 1,
                    )

                # Inline `Effect.gen(function* () { ... })` / `Effect.suspend(() => ...)` / `Effect.try(() => ...)` / `Effect.tryPromise(() => ...)`
                if bfn_txt in {"Effect.gen", "Effect.suspend", "Effect.try", "Effect.tryPromise"} and arg_nodes:
                    gen_arg = _ts_unwrap_casts(arg_nodes[0])
                    if gen_arg and gen_arg.type in {"generator_function", "arrow_function", "function_expression"}:
                        return _ts_lower_fluent_operand(
                            gen_arg, b, state_fields, cur_normal, cur_error, return_factory,
                            aliases, receiver_helpers, written_props, depth + 1,
                        )

                # `Effect.exit(inner)` / `Effect.result(inner)` / `Effect.either(inner)`
                if bfn_txt in {"Effect.exit", "Effect.result", "Effect.either"} and len(arg_nodes) >= 1:
                    lowered_inner = _ts_lower_call_chain(
                        arg_nodes[0], b, state_fields, cur_normal, cur_normal, return_factory,
                        result_local, aliases, receiver_helpers, written_props, depth + 1,
                    )
                    if lowered_inner is not None:
                        return lowered_inner

                # Single-argument Effect wrappers: `Effect.uninterruptible(...)`, `Effect.interruptible(...)`, `Effect.scoped(...)`, `Effect.sync(...)`
                if bfn_txt in {"Effect.uninterruptible", "Effect.interruptible", "Effect.scoped", "Effect.sync"} and len(arg_nodes) >= 1:
                    inner_arg = _ts_unwrap_casts(arg_nodes[0])
                    if inner_arg is not None and inner_arg.type in {"arrow_function", "function_expression", "generator_function"}:
                        return _ts_lower_fluent_operand(
                            inner_arg, b, state_fields, cur_normal, cur_error, return_factory,
                            aliases, receiver_helpers, written_props, depth + 1,
                        )
                    lowered_inner = _ts_lower_call_chain(
                        arg_nodes[0], b, state_fields, cur_normal, cur_error, return_factory,
                        result_local, aliases, receiver_helpers, written_props, depth + 1,
                    )
                    if lowered_inner is not None:
                        return lowered_inner

                # `sql.withTransaction(Effect.gen(...))` / `*.withTransaction(fn)`
                if bprop in {"withTransaction", "transaction"} and arg_nodes:
                    cur_normal = _ts_lower_fluent_operand(
                        arg_nodes[0], b, state_fields, cur_normal, cur_error, return_factory,
                        aliases, receiver_helpers, written_props, depth + 1,
                    )
                # `Effect.forEach(items, (item) => ...)` / `Stream.mapEffect(...)`
                elif bfn_txt in {"Effect.forEach", "Stream.mapEffect"} and len(arg_nodes) >= 2:
                    cur_normal = _ts_lower_fluent_operand(
                        arg_nodes[1], b, state_fields, cur_normal, cur_error, return_factory,
                        aliases, receiver_helpers, written_props, depth + 1,
                    )
                # Inline `.map(cb)` / `.forEach(cb)` with side effects or calls (marked inLoop=True)
                elif bprop in {"map", "forEach"} and arg_nodes and _txt(bfn.child_by_field_name("object")) not in {"Effect", "Stream", "Option"}:
                    cb_arg = _ts_unwrap_casts(arg_nodes[0])
                    if cb_arg and cb_arg.type in {"arrow_function", "function_expression"} and _ts_cb_has_action(cb_arg):
                        b.loop_depth += 1
                        try:
                            cur_normal = _ts_lower_fluent_operand(
                                cb_arg, b, state_fields, cur_normal, cur_error, return_factory,
                                aliases, receiver_helpers, written_props, depth + 1,
                            )
                        finally:
                            b.loop_depth -= 1

        call = _ts_extract_call(base, state_fields, aliases, b.closure_fields)
        if call is not None:
            boundary, recv, meth, args, is_internal, arg_hint = call
            if not is_internal and recv == "" and meth in b.owner_procs:
                is_internal = True
            nid = b.fresh("call")
            # Temporarily reserve updated args via lifted nested yield*/await call args
            updated_args, prefix_entry = _ts_lift_nested_yield_args(
                base, args, b, state_fields, nid, cur_error, return_factory,
                aliases, receiver_helpers, written_props, depth,
            )
            if is_internal:
                node_out: dict[str, Any] = {
                    "id": nid,
                    "kind": "call_internal",
                    "proc": meth,
                    "args": updated_args,
                    "normalNext": cur_normal,
                    "errorNext": cur_error,
                }
                if result_local:
                    node_out["resultLocal"] = result_local
                b.add(node_out)
            else:
                b.add(_ext_call_node(nid, boundary, recv, meth, updated_args, cur_normal, cur_error, arg_hint, result_local))
            return prefix_entry
        chained = _ts_split_chained_member_calls(base, state_fields, aliases, b.closure_fields)
        if chained is not None:
            c_recv, c_steps = chained
            next_id = cur_normal
            for idx in range(len(c_steps) - 1, -1, -1):
                c_meth, c_args, c_hint = c_steps[idx]
                c_res = result_local if idx == len(c_steps) - 1 else None
                next_id = b.add(
                    _ext_call_node(
                        b.fresh("call"),
                        f"{c_recv}.{c_meth}",
                        c_recv,
                        c_meth,
                        c_args,
                        next_id,
                        cur_error,
                        c_hint,
                        c_res,
                    )
                )
            return next_id
        if stages and (cur_normal != normal_next or cur_error != error_next):
            return cur_normal
        return None
    finally:
        if pipe_has_timeout:
            b.timeout_depth -= 1


def _ts_unwrap_dynamic_callee(fn: Node | None) -> Node | None:
    """Resolve the primary callable target from dynamic callees like `(a ?? b)(...)`, `(a || b)(...)`, `(c ? a : b)(...)`, or `makeFn()(...)`."""
    cur = _ts_unwrap_await(fn)
    depth = 0
    while cur is not None and depth < 6:
        depth += 1
        if cur.type == "binary_expression" and _txt(cur.child_by_field_name("operator")) in {"??", "||"}:
            left = _ts_unwrap_await(cur.child_by_field_name("left"))
            right = _ts_unwrap_await(cur.child_by_field_name("right"))
            if left is not None and (left.type in {"identifier", "member_expression"} or _ts_member_chain(left)):
                return left
            cur = right
            continue
        if cur.type == "ternary_expression":
            cons = _ts_unwrap_await(cur.child_by_field_name("consequence"))
            alt = _ts_unwrap_await(cur.child_by_field_name("alternative"))
            if cons is not None and (cons.type in {"identifier", "member_expression"} or _ts_member_chain(cons)):
                return cons
            cur = alt
            continue
        if cur.type == "call_expression":
            cur = _ts_unwrap_await(cur.child_by_field_name("function"))
            continue
        break
    return cur


def _ts_extract_call(
    node: Node | None,
    state_fields: set[str],
    aliases: dict[str, str] | None = None,
    closure_fields: set[str] | None = None,
) -> tuple[str, str, str, list[dict[str, Any]], bool, str] | None:
    node = _ts_unwrap_await(node)
    if not node or node.type != "call_expression":
        return None
    fn = _ts_unwrap_await(node.child_by_field_name("function"))
    # Unwrap fluent `.pipe(...)` / `.then(...)` / `.catch(...)` / `.finally(...)` chains
    if fn and fn.type == "member_expression" and _txt(fn.child_by_field_name("property")) in {"pipe", "then", "catch", "finally"}:
        inner = _ts_unwrap_await(fn.child_by_field_name("object"))
        if inner and inner.type == "call_expression":
            return _ts_extract_call(inner, state_fields, aliases, closure_fields)
    cargs = node.child_by_field_name("arguments")
    if cargs and cargs.type == "template_string":
        args = [_lit(_txt(cargs))]
        arg_hint = _arg_hint(_txt(cargs))
    else:
        args = [_ts_expr(a, state_fields, closure_fields) for a in (cargs.named_children if cargs else ())]
        raw_args = _txt(cargs) if cargs else ""
        arg_hint = _arg_hint(raw_args[1:-1] if raw_args.startswith("(") and raw_args.endswith(")") else raw_args)
    if fn and fn.type in {"binary_expression", "ternary_expression", "call_expression"}:
        fn = _ts_unwrap_dynamic_callee(fn)
    if fn and fn.type == "identifier":
        fn_name = _txt(fn)
        if fn_name in _TS_BUILTINS:
            return None
        return (fn_name, "", fn_name, args, False, arg_hint)
    chain = _ts_member_chain(fn)
    if not chain or len(chain) < 2:
        return None
    if chain[0] == "this" and len(chain) == 2:
        return (chain[1], "this", chain[1], args, True, arg_hint)
    if chain[0] == "this" and len(chain) >= 3:
        r = ".".join(chain[1:-1])
        m = chain[-1]
        return (f"{r}.{m}", r, m, args, False, arg_hint)
    if aliases and chain[0] in aliases:
        head = aliases[chain[0]]
        rest = chain[1:-1]
        r = ".".join([head, *rest]) if rest else head
        m = chain[-1]
        return (f"{r}.{m}", r, m, args, False, arg_hint)
    r = ".".join(chain[:-1])
    m = chain[-1]
    return (f"{r}.{m}", r, m, args, False, arg_hint)


def _ts_is_error_expr(node: Node | None, error_vars: set[str] | None = None) -> str | None:
    """Return error reason if `node` is `new *Error(...)`, `Effect.fail(...)`, or a known error local."""
    cur = _ts_unwrap_casts(node)
    if cur is None:
        return None
    if cur.type == "yield_expression" and cur.named_children:
        inner = _ts_unwrap_casts(cur.named_children[0])
        if inner is not None:
            if inner.type == "identifier" and error_vars and _txt(inner) in error_vars:
                return _txt(inner)
            cur = inner
    if cur.type == "new_expression":
        ctor = _txt(cur.child_by_field_name("constructor"))
        if ctor and (ctor.endswith("Error") or ctor == "Error"):
            return ctor
    if cur.type == "call_expression":
        fn = _ts_unwrap_casts(cur.child_by_field_name("function"))
        if fn and _txt(fn) in {"Effect.fail", "Effect.failCause", "Effect.die", "Effect.dieMessage"}:
            cargs = cur.child_by_field_name("arguments")
            if cargs and cargs.named_children:
                sub = _ts_is_error_expr(cargs.named_children[0], error_vars)
                if sub:
                    return sub
            return _txt(fn)
    return None


def _ts_collect_error_vars(stmts: list[Node]) -> set[str]:
    out: set[str] = set()
    for st in stmts:
        if st.type in {"lexical_declaration", "variable_declaration"}:
            for vd in st.named_children:
                if vd.type == "variable_declarator":
                    nm = _txt(vd.child_by_field_name("name"))
                    if nm and _ts_is_error_expr(vd.child_by_field_name("value")) is not None:
                        out.add(nm)
    return out


def _ts_lower_coalesce_call(
    val_node: Node | None,
    b: _Builder,
    state_fields: set[str],
    normal_next: str,
    error_next: str,
    return_factory: Any,
    target_scope: str,
    target_name: str,
    aliases: dict[str, str] | None,
    receiver_helpers: dict[str, str] | None,
    written_props: dict[str, list[Any]] | None,
) -> str | None:
    """Lift LHS call in `const x = someCall(...) ?? fallback` or `someCall(...) || fallback`."""
    unwrapped = _ts_unwrap_casts(val_node)
    if unwrapped is None or unwrapped.type != "binary_expression":
        return None
    op_txt = _txt(unwrapped.child_by_field_name("operator"))
    if op_txt not in {"??", "||"}:
        return None
    lhs = unwrapped.child_by_field_name("left")
    rhs = unwrapped.child_by_field_name("right")
    base_lhs, stages_lhs = _ts_split_fluent_chain(lhs)
    if not (stages_lhs or (base_lhs is not None and base_lhs.type == "call_expression")):
        return None
    tmp = b.fresh("_lhs")
    rhs_expr = _ts_expr(rhs, state_fields, b.closure_fields)
    asg_id = b.add({
        "id": b.fresh("asg"),
        "kind": "assign",
        "scope": target_scope,
        "target": target_name,
        "expr": _bin("||", _local(tmp), rhs_expr),
        "next": normal_next,
    })
    return _ts_lower_call_chain(
        lhs, b, state_fields, asg_id, error_next, return_factory,
        tmp, aliases, receiver_helpers, written_props,
    )


def _lower_ts_stmts(
    stmts: list[Node],
    b: _Builder,
    state_fields: set[str],
    normal_next: str,
    error_next: str,
    return_factory: Any,
    aliases: dict[str, str] | None = None,
    receiver_helpers: dict[str, str] | None = None,
    written_props: dict[str, list[Any]] | None = None,
    error_vars: set[str] | None = None,
    break_next: str | None = None,
    continue_next: str | None = None,
) -> str:
    local_aliases = dict(aliases or {})
    local_aliases.update(_ts_collect_aliases(stmts, receiver_helpers or {}))
    local_errors = set(error_vars or ())
    local_errors.update(_ts_collect_error_vars(stmts))
    cur = normal_next
    for st in reversed(stmts):
        cur = _lower_ts_stmt(
            st, b, state_fields, cur, error_next, return_factory, local_aliases, receiver_helpers, written_props, local_errors, break_next, continue_next
        )
    return cur


def _ts_block_stmts(node: Node | None) -> list[Node]:
    if node is None:
        return []
    if node.type == "statement_block":
        return list(node.named_children)
    if node.type == "else_clause" and node.named_children:
        return _ts_block_stmts(node.named_children[0])
    return [node]


def _lower_ts_stmt(
    st: Node,
    b: _Builder,
    state_fields: set[str],
    normal_next: str,
    error_next: str,
    return_factory: Any,
    aliases: dict[str, str] | None = None,
    receiver_helpers: dict[str, str] | None = None,
    written_props: dict[str, list[Any]] | None = None,
    error_vars: set[str] | None = None,
    break_next: str | None = None,
    continue_next: str | None = None,
) -> str:
    if st.type == "break_statement":
        return break_next if break_next is not None else normal_next
    if st.type == "continue_statement":
        return continue_next if continue_next is not None else normal_next
    if st.type == "statement_block":
        return _lower_ts_stmts(
            list(st.named_children), b, state_fields, normal_next, error_next, return_factory, aliases, receiver_helpers, written_props, error_vars, break_next, continue_next
        )
    if st.type in {"for_in_statement", "for_statement"}:
        body = st.child_by_field_name("body")
        is_retry = _ts_is_retry_loop(st)
        b.loop_depth += 1
        if is_retry:
            b.retry_loop_depth += 1
        try:
            body_entry = _lower_ts_stmts(
                _ts_block_stmts(body), b, state_fields, normal_next, error_next, return_factory, aliases, receiver_helpers, written_props, error_vars, normal_next, normal_next
            )
        finally:
            b.loop_depth -= 1
            if is_retry:
                b.retry_loop_depth -= 1
        if st.type == "for_in_statement":
            left_n = st.child_by_field_name("left")
            right_n = st.child_by_field_name("right")
            loop_var: str | None = None
            if left_n is not None:
                if left_n.type == "identifier":
                    loop_var = _txt(left_n)
                elif left_n.named_children and left_n.named_children[0].type == "identifier":
                    loop_var = _txt(left_n.named_children[0])
            if loop_var and right_n is not None:
                loop_iter = _ts_expr(right_n, state_fields, b.closure_fields, b.regex_consts, b.set_consts)
                return b.add({
                    "id": b.fresh("asg"),
                    "kind": "assign",
                    "scope": "local",
                    "target": b.fresh("__loop_iter"),
                    "expr": _lit(None),
                    "next": body_entry,
                    "loopVar": loop_var,
                    "loopIterable": loop_iter,
                    "loopExit": normal_next,
                })
        return body_entry
    if st.type == "while_statement":
        body = st.child_by_field_name("body")
        is_retry = _ts_is_retry_loop(st)
        b.loop_depth += 1
        if is_retry:
            b.retry_loop_depth += 1
        try:
            body_entry = _lower_ts_stmts(
                _ts_block_stmts(body), b, state_fields, normal_next, error_next, return_factory, aliases, receiver_helpers, written_props, error_vars, normal_next, normal_next
            )
        finally:
            b.loop_depth -= 1
            if is_retry:
                b.retry_loop_depth -= 1
        return b.add({
            "id": b.fresh("br"),
            "kind": "branch",
            "cond": _ts_expr(st.child_by_field_name("condition"), state_fields, b.closure_fields, b.regex_consts, b.set_consts),
            "trueNext": body_entry,
            "falseNext": normal_next,
            "site": f"L{st.start_point.row + 1}",
        })
    if st.type == "return_statement":
        if st.named_children:
            ret_expr = st.named_children[0]
            err_reason = _ts_is_error_expr(ret_expr, error_vars)
            if err_reason is not None:
                err_val: dict[str, Any] | None = None
                inner_err = _ts_unwrap_await(ret_expr)
                if inner_err is not None and inner_err.type in {"new_expression", "call_expression"}:
                    ea = inner_err.child_by_field_name("arguments")
                    if ea is not None and ea.named_children:
                        err_val = _ts_expr(ea.named_children[0], state_fields, b.closure_fields, b.regex_consts, b.set_consts)
                return b.add({"id": b.fresh("err"), "kind": "exit_error", "reason": err_reason, **({"value": err_val} if err_val is not None else {})})
            ret_unw = _ts_unwrap_casts(ret_expr)
            if ret_unw and ret_unw.type == "yield_expression" and ret_unw.named_children:
                y_inner = _ts_unwrap_casts(ret_unw.named_children[0])
                if y_inner and y_inner.type == "identifier" and _txt(y_inner) in b.owner_procs:
                    res_local = b.fresh("_ret")
                    return b.add({
                        "id": b.fresh("call"),
                        "kind": "call_internal",
                        "proc": _txt(y_inner),
                        "args": [],
                        "resultLocal": res_local,
                        "normalNext": return_factory(_local(res_local)),
                        "errorNext": error_next,
                    })
            pcall = _ts_extract_promise_callback_call(ret_expr, state_fields, aliases)
            if pcall is not None:
                boundary, recv, meth, args, _, handles_err, cb_params, has_close = pcall
                ret_ok = return_factory(None)
                return b.add({
                    "id": b.fresh("call"),
                    "kind": "call_external",
                    "boundary": boundary,
                    "receiver": recv,
                    "method": meth,
                    "args": args,
                    "cbParamCount": cb_params,
                    "hasCloseGuard": has_close,
                    "normalNext": ret_ok,
                    "errorNext": error_next if handles_err else ret_ok,
                })
            base_ret, stages_ret = _ts_split_fluent_chain(ret_expr)
            if base_ret is not None and base_ret.type == "ternary_expression" and not stages_ret:
                cond_e = _ts_expr(base_ret.child_by_field_name("condition"), state_fields, b.closure_fields, b.regex_consts)
                t_ex = base_ret.child_by_field_name("consequence")
                f_ex = base_ret.child_by_field_name("alternative")
                t_ret_local = b.fresh("_ret")
                f_ret_local = b.fresh("_ret")
                t_call = _ts_lower_call_chain(
                    t_ex, b, state_fields, return_factory(_local(t_ret_local)), error_next, return_factory,
                    t_ret_local, aliases, receiver_helpers, written_props,
                )
                f_call = _ts_lower_call_chain(
                    f_ex, b, state_fields, return_factory(_local(f_ret_local)), error_next, return_factory,
                    f_ret_local, aliases, receiver_helpers, written_props,
                )
                return b.add({
                    "id": b.fresh("br"),
                    "kind": "branch",
                    "cond": cond_e,
                    "trueNext": t_call if t_call is not None else return_factory(_ts_expr(t_ex, state_fields, b.closure_fields, b.regex_consts)),
                    "falseNext": f_call if f_call is not None else return_factory(_ts_expr(f_ex, state_fields, b.closure_fields, b.regex_consts)),
                    "site": f"L{base_ret.start_point.row + 1}",
                })
            if (
                not _ts_is_regex_test_call(ret_expr, b.regex_consts)
                and not _ts_is_set_has_call(ret_expr, b.set_consts)
                and not _ts_is_str_op_call(ret_expr)
                and (stages_ret or (base_ret is not None and base_ret.type == "call_expression"))
            ):
                res_local = b.fresh("_ret")
                ret_node = return_factory(_local(res_local))
                lowered_ret = _ts_lower_call_chain(
                    ret_expr, b, state_fields, ret_node, error_next, return_factory,
                    res_local, aliases, receiver_helpers, written_props,
                )
                if lowered_ret is not None:
                    return lowered_ret
        val = _ts_expr(st.named_children[0], state_fields, b.closure_fields, b.regex_consts, b.set_consts) if st.named_children else None
        return return_factory(val)
    if st.type == "throw_statement":
        return error_next
    if st.type == "if_statement":
        cond_node = st.child_by_field_name("condition")
        if cond_node and cond_node.type == "parenthesized_expression" and cond_node.named_children:
            cond_node = cond_node.named_children[0]
        t_entry = _lower_ts_stmts(_ts_block_stmts(st.child_by_field_name("consequence")), b, state_fields, normal_next, error_next, return_factory, aliases, receiver_helpers, written_props, error_vars, break_next, continue_next)
        f_entry = _lower_ts_stmts(_ts_block_stmts(st.child_by_field_name("alternative")), b, state_fields, normal_next, error_next, return_factory, aliases, receiver_helpers, written_props, error_vars, break_next, continue_next)
        negated = bool(cond_node and cond_node.type == "unary_expression" and _txt(cond_node.child_by_field_name("operator")) == "!")
        inner_cond = cond_node.child_by_field_name("argument") if negated and cond_node else cond_node
        if inner_cond and inner_cond.type == "parenthesized_expression" and inner_cond.named_children:
            inner_cond = inner_cond.named_children[0]
        cond_call = None if (_ts_is_regex_test_call(inner_cond, b.regex_consts) or _ts_is_set_has_call(inner_cond, b.set_consts) or _ts_is_str_op_call(inner_cond)) else _ts_extract_call(inner_cond, state_fields, aliases, b.closure_fields)
        if cond_call is not None:
            boundary, recv, meth, args, is_internal, arg_hint = cond_call
            if not is_internal and recv == "" and meth in b.owner_procs:
                is_internal = True
            cond_local = b.fresh("_cond")
            br_id = b.add({
                "id": b.fresh("br"),
                "kind": "branch",
                "cond": _not(_local(cond_local)) if negated else _local(cond_local),
                "trueNext": t_entry,
                "falseNext": f_entry,
                "site": f"L{st.start_point.row + 1}",
            })
            cid = b.fresh("call")
            cond_base, _ = _ts_split_fluent_chain(inner_cond)
            updated_args, prefix_entry = _ts_lift_nested_yield_args(
                cond_base, args, b, state_fields, cid, error_next, return_factory,
                aliases, receiver_helpers, written_props, 0,
            )
            if is_internal:
                b.add({
                    "id": cid,
                    "kind": "call_internal",
                    "proc": meth,
                    "args": updated_args,
                    "resultLocal": cond_local,
                    "normalNext": br_id,
                    "errorNext": error_next,
                })
            else:
                b.add(_ext_call_node(cid, boundary, recv, meth, updated_args, br_id, error_next, arg_hint, cond_local))
            return prefix_entry
        cond = _ts_expr(cond_node, state_fields, b.closure_fields, b.regex_consts, b.set_consts)
        return b.add({
            "id": b.fresh("br"),
            "kind": "branch",
            "cond": cond,
            "trueNext": t_entry,
            "falseNext": f_entry,
            "site": f"L{st.start_point.row + 1}",
        })
    if st.type == "switch_statement":
        disc_expr = _ts_expr(st.child_by_field_name("value"), state_fields, b.closure_fields)
        body = st.child_by_field_name("body")
        default_entry = normal_next
        grouped: list[tuple[list[dict[str, Any]], list[Node]]] = []
        pending_vals: list[dict[str, Any]] = []
        if body:
            for ch in body.named_children:
                if ch.type == "switch_case":
                    val_node = ch.child_by_field_name("value")
                    if val_node is not None:
                        pending_vals.append(_ts_expr(val_node, state_fields, b.closure_fields))
                    c_stmts = [
                        s for s in ch.named_children
                        if s != val_node and s.type != "break_statement"
                    ]
                    if c_stmts:
                        grouped.append((pending_vals, c_stmts))
                        pending_vals = []
                elif ch.type == "switch_default":
                    d_stmts = [s for s in ch.named_children if s.type != "break_statement"]
                    default_entry = _lower_ts_stmts(d_stmts, b, state_fields, normal_next, error_next, return_factory, aliases, receiver_helpers, written_props)
                    if pending_vals:
                        grouped.append((pending_vals, d_stmts))
                        pending_vals = []
        cur = default_entry
        for c_vals, c_stmts in reversed(grouped):
            c_entry = _lower_ts_stmts(c_stmts, b, state_fields, normal_next, error_next, return_factory, aliases, receiver_helpers, written_props)
            cond = _bin("==", disc_expr, c_vals[0])
            for v in c_vals[1:]:
                cond = _bin("||", cond, _bin("==", disc_expr, v))
            cur = b.add({
                "id": b.fresh("br"),
                "kind": "branch",
                "cond": cond,
                "trueNext": c_entry,
                "falseNext": cur,
                "site": f"switch:L{st.start_point.row + 1}",
            })
        return cur
    if st.type == "try_statement":
        body_node = st.child_by_field_name("body")
        handler_node = st.child_by_field_name("handler")
        finalizer_node = st.child_by_field_name("finalizer")
        fin_stmts = _ts_block_stmts(finalizer_node.child_by_field_name("body") if finalizer_node else None)
        if fin_stmts:
            fin_normal = _lower_ts_stmts(fin_stmts, b, state_fields, normal_next, error_next, return_factory, aliases, receiver_helpers, written_props)
            fin_error = _lower_ts_stmts(fin_stmts, b, state_fields, error_next, error_next, return_factory, aliases, receiver_helpers, written_props)

            def fin_return(val: dict[str, Any] | None) -> str:
                ret_target = return_factory(val)
                return _lower_ts_stmts(fin_stmts, b, state_fields, ret_target, error_next, return_factory, aliases, receiver_helpers, written_props)
        else:
            fin_normal = normal_next
            fin_error = error_next
            fin_return = return_factory

        if handler_node:
            catch_body = _ts_block_stmts(handler_node.child_by_field_name("body"))
            try_err = _lower_ts_stmts(catch_body, b, state_fields, fin_normal, fin_error, fin_return, aliases, receiver_helpers, written_props, error_vars, break_next, continue_next)
        else:
            try_err = fin_error
        return _lower_ts_stmts(_ts_block_stmts(body_node), b, state_fields, fin_normal, try_err, fin_return, aliases, receiver_helpers, written_props, error_vars, break_next, continue_next)
    if st.type in {"lexical_declaration", "variable_declaration"}:
        cur = normal_next
        for decl in reversed(st.named_children):
            if decl.type != "variable_declarator":
                continue
            name = _txt(decl.child_by_field_name("name"))
            val_node = decl.child_by_field_name("value")
            val_unw = _ts_unwrap_casts(val_node)
            if val_unw and val_unw.type == "yield_expression" and val_unw.named_children:
                y_in = _ts_unwrap_casts(val_unw.named_children[0])
                if y_in and y_in.type == "identifier" and _txt(y_in) in b.owner_procs:
                    cur = b.add({
                        "id": b.fresh("call"),
                        "kind": "call_internal",
                        "proc": _txt(y_in),
                        "args": [],
                        "resultLocal": name,
                        "normalNext": cur,
                        "errorNext": error_next,
                    })
                    continue
            lowered_coal = _ts_lower_coalesce_call(
                val_node, b, state_fields, cur, error_next, return_factory,
                "local", name, aliases, receiver_helpers, written_props,
            )
            if lowered_coal is not None:
                cur = lowered_coal
                continue
            lowered_decl = _ts_lower_call_chain(
                val_node, b, state_fields, cur, error_next, return_factory,
                name, aliases, receiver_helpers, written_props,
            )
            if lowered_decl is not None:
                cur = lowered_decl
            else:
                rx_local = _ts_extract_regex_literal(val_node, b.regex_consts)
                if rx_local is not None and name:
                    b.regex_consts[name] = rx_local
                set_local = _ts_extract_set_literal(val_node, b.set_consts)
                if set_local is not None and name:
                    b.set_consts[name] = set_local
                cur = b.add({"id": b.fresh("asg"), "kind": "assign", "scope": "local", "target": name, "expr": _ts_expr(val_node, state_fields, b.closure_fields, b.regex_consts, b.set_consts), "next": cur})
        return cur
    if st.type == "expression_statement" and st.named_children:
        expr = st.named_children[0]
        if expr.type == "update_expression":
            op = "+" if "++" in _txt(expr) else "-"
            arg = expr.child_by_field_name("argument")
            chain = _ts_member_chain(arg)
            if chain and chain[0] == "this" and len(chain) == 2:
                return b.add({"id": b.fresh("asg"), "kind": "assign", "scope": "field", "target": chain[1], "expr": _bin(op, _field(chain[1]), _lit(1)), "next": normal_next})
            if arg and arg.type == "identifier" and _txt(arg) in b.closure_fields:
                cname = _txt(arg)
                return b.add({"id": b.fresh("asg"), "kind": "assign", "scope": "field", "target": cname, "expr": _bin(op, _field(cname), _lit(1)), "next": normal_next})
            return normal_next
        if expr.type in {"assignment_expression", "augmented_assignment_expression"}:
            lhs = expr.child_by_field_name("left")
            rhs = expr.child_by_field_name("right")
            op_txt = _txt(expr.child_by_field_name("operator")) if expr.type == "augmented_assignment_expression" else "="
            chain = _ts_member_chain(lhs)
            is_closure_target = bool(lhs and lhs.type == "identifier" and _txt(lhs) in b.closure_fields)
            if op_txt == "=":
                target_scope = "field" if ((chain and chain[0] == "this" and len(chain) == 2) or is_closure_target) else "local"
                target_name = chain[1] if (chain and chain[0] == "this" and len(chain) == 2) else (_txt(lhs) if lhs and lhs.type == "identifier" else "")
                if target_name:
                    lowered_coal = _ts_lower_coalesce_call(
                        rhs, b, state_fields, normal_next, error_next, return_factory,
                        target_scope, target_name, aliases, receiver_helpers, written_props,
                    )
                    if lowered_coal is not None:
                        return lowered_coal
                res_local = _txt(lhs) if (lhs and lhs.type == "identifier" and not is_closure_target) else b.fresh("_r")
                cont = normal_next
                if chain and chain[0] == "this" and len(chain) == 2:
                    cont = b.add({"id": b.fresh("asg"), "kind": "assign", "scope": "field", "target": chain[1], "expr": _local(res_local), "next": normal_next})
                elif is_closure_target and lhs is not None:
                    cont = b.add({"id": b.fresh("asg"), "kind": "assign", "scope": "field", "target": _txt(lhs), "expr": _local(res_local), "next": normal_next})
                lowered_rhs = _ts_lower_call_chain(
                    rhs, b, state_fields, cont, error_next, return_factory,
                    res_local, aliases, receiver_helpers, written_props,
                )
                if lowered_rhs is not None:
                    return lowered_rhs
            rhs_expr = _ts_expr(rhs, state_fields, b.closure_fields)
            if chain and chain[0] == "this" and len(chain) == 2:
                if written_props is not None:
                    ok_s, s_val = _ts_scalar(rhs)
                    if ok_s:
                        _record_prop_write(written_props, chain[1], s_val)
                val = _bin(op_txt[0], _field(chain[1]), rhs_expr) if op_txt in {"+=", "-="} else rhs_expr
                return b.add({"id": b.fresh("asg"), "kind": "assign", "scope": "field", "target": chain[1], "expr": val, "next": normal_next})
            if chain and len(chain) >= 2:
                if written_props is not None:
                    ok_s, s_val = _ts_scalar(rhs)
                    if ok_s:
                        _record_prop_write(written_props, chain[-1], s_val)
                return b.add({"id": b.fresh("asg"), "kind": "assign", "scope": "prop", "target": ".".join(chain), "expr": rhs_expr, "next": normal_next})
            if lhs and lhs.type == "identifier":
                name = _txt(lhs)
                if name in b.closure_fields:
                    if written_props is not None:
                        ok_s, s_val = _ts_scalar(rhs)
                        if ok_s:
                            _record_prop_write(written_props, name, s_val)
                    val = _bin(op_txt[0], _field(name), rhs_expr) if op_txt in {"+=", "-="} else rhs_expr
                    return b.add({"id": b.fresh("asg"), "kind": "assign", "scope": "field", "target": name, "expr": val, "next": normal_next})
                val = _bin(op_txt[0], _local(name), rhs_expr) if op_txt in {"+=", "-="} else rhs_expr
                return b.add({"id": b.fresh("asg"), "kind": "assign", "scope": "local", "target": name, "expr": val, "next": normal_next})
            return normal_next
        pcall = _ts_extract_promise_callback_call(expr, state_fields, aliases)
        if pcall is not None:
            boundary, recv, meth, args, _, handles_err, cb_params, has_close = pcall
            return b.add({
                "id": b.fresh("call"),
                "kind": "call_external",
                "boundary": boundary,
                "receiver": recv,
                "method": meth,
                "args": args,
                "cbParamCount": cb_params,
                "hasCloseGuard": has_close,
                "normalNext": normal_next,
                # Swallowed callback error routes back to normalNext instead of error_next!
                "errorNext": error_next if handles_err else normal_next,
            })
        expr_unw = _ts_unwrap_casts(expr)
        err_reason = _ts_is_error_expr(expr_unw, error_vars)
        if err_reason is not None and expr_unw and expr_unw.type == "yield_expression":
            return b.add({"id": b.fresh("err"), "kind": "exit_error", "reason": err_reason})
        if expr_unw and expr_unw.type == "yield_expression" and expr_unw.named_children:
            y_in = _ts_unwrap_casts(expr_unw.named_children[0])
            if y_in and y_in.type == "identifier" and _txt(y_in) in b.owner_procs:
                return b.add({
                    "id": b.fresh("call"),
                    "kind": "call_internal",
                    "proc": _txt(y_in),
                    "args": [],
                    "normalNext": normal_next,
                    "errorNext": error_next,
                })
        lowered_expr = _ts_lower_call_chain(
            expr, b, state_fields, normal_next, error_next, return_factory,
            None, aliases, receiver_helpers, written_props,
        )
        if lowered_expr is not None:
            return lowered_expr
    return normal_next


def _ts_type_name(type_ann: Node | None) -> str | None:
    if type_ann is None:
        return None
    inner = type_ann.named_children[0] if type_ann.type == "type_annotation" and type_ann.named_children else type_ann
    if inner is None:
        return None
    if inner.type == "union_type":
        for ch in inner.named_children:
            tn = _ts_type_name(ch)
            if tn:
                return tn
        return None
    if inner.type in {"type_identifier", "identifier"}:
        name = _txt(inner)
        return name if name not in _PRIMITIVE_TYPES else None
    if inner.type == "generic_type":
        return _ts_type_name(inner.child_by_field_name("name"))
    return None


def _ts_lower_proc(
    name: str,
    owner: str,
    params_node: Node | None,
    body: Node,
    state_fields: set[str],
    receiver_helpers: dict[str, str] | None = None,
    written_props: dict[str, list[Any]] | None = None,
    closure_fields: set[str] | None = None,
    owner_procs: set[str] | None = None,
    trailing_pipes: list[Node] | None = None,
    regex_consts: dict[str, tuple[str, str]] | None = None,
    set_consts: dict[str, list[Any]] | None = None,
) -> dict[str, Any]:
    params: list[str] = []
    if params_node:
        for p in params_node.named_children:
            pat = p.child_by_field_name("pattern")
            if pat:
                params.append(_txt(pat))
            elif p.type == "identifier":
                params.append(_txt(p))
    b = _Builder()
    if regex_consts:
        b.regex_consts = dict(regex_consts)
    if set_consts:
        b.set_consts = dict(set_consts)
    if owner_procs:
        b.owner_procs = set(owner_procs)
    if closure_fields:
        shadowed = set(params)
        if body.type in {"statement_block", "program"}:
            for st in body.named_children:
                if st.type in {"lexical_declaration", "variable_declaration"}:
                    for vd in st.named_children:
                        if vd.type == "variable_declarator":
                            vn = _txt(vd.child_by_field_name("name"))
                            if vn:
                                shadowed.add(vn)
        b.closure_fields = set(closure_fields) - shadowed
    ok_exit = b.add({"id": b.fresh("ok"), "kind": "exit_ok"})
    err_exit = b.add({"id": b.fresh("err"), "kind": "exit_error", "reason": "throw"})

    def make_ret(val: dict[str, Any] | None) -> str:
        return b.add({"id": b.fresh("ret"), "kind": "exit_ok", **({"value": val} if val is not None else {})})

    eff_ok = ok_exit
    eff_err = err_exit
    has_pipe_to = False
    if trailing_pipes:
        eff_ok, eff_err, has_pipe_to = _ts_apply_pipe_ops(
            trailing_pipes, b, state_fields, ok_exit, err_exit, err_exit,
            make_ret, None, receiver_helpers, written_props, 0,
        )

    if has_pipe_to:
        b.timeout_depth += 1
    try:
        stmts = list(body.named_children) if body.type in {"statement_block", "program"} else [body]
        if body.type not in {"statement_block", "program"}:
            ret_local = b.fresh("_ret")
            ret_node = make_ret(_local(ret_local))
            lowered_body = _ts_lower_call_chain(
                body, b, state_fields, ret_node, eff_err, make_ret,
                ret_local, None, receiver_helpers, written_props,
            )
            entry = lowered_body if lowered_body is not None else make_ret(_ts_expr(body, state_fields, b.closure_fields, b.regex_consts))
        else:
            entry = _lower_ts_stmts(
                stmts, b, state_fields, eff_ok, eff_err, make_ret, None, receiver_helpers, written_props
            )
    finally:
        if has_pipe_to:
            b.timeout_depth -= 1
    return {
        "name": name,
        "owner": owner,
        "params": params,
        "entry": entry,
        "nodes": b.nodes,
    }


def _ts_extract_require_import(vd: Node) -> dict[str, Any] | None:
    """Extract CommonJS `const X = require('./x')` or `const { A, B } = require('./x')`."""
    val = _ts_unwrap_casts(vd.child_by_field_name("value"))
    if not val or val.type != "call_expression":
        return None
    fn = val.child_by_field_name("function")
    if not fn or _txt(fn) != "require":
        return None
    cargs = val.child_by_field_name("arguments")
    if not cargs or not cargs.named_children:
        return None
    src = _txt(cargs.named_children[0]).strip("'\"`")
    if not src:
        return None
    lhs = vd.child_by_field_name("name")
    if not lhs:
        return None
    names: list[str] = []
    if lhs.type == "identifier":
        names.append(_txt(lhs))
    elif lhs.type == "object_pattern":
        for ch in lhs.named_children:
            if ch.type == "shorthand_property_identifier_pattern":
                names.append(_txt(ch))
            elif ch.type == "pair_pattern":
                v = ch.child_by_field_name("value")
                k = ch.child_by_field_name("key")
                nm = _txt(v or k)
                if nm:
                    names.append(nm)
    return {"source": src, "names": sorted(set(names))} if names else None


def _ts_find_gen_body(val: Node | None, depth: int = 0) -> Node | None:
    if val is None or depth > 4:
        return None
    val = _ts_unwrap_casts(val)
    if val is None:
        return None
    if val.type in {"arrow_function", "function_expression", "generator_function"}:
        bd = val.child_by_field_name("body")
        if bd and bd.type == "call_expression":
            return _ts_find_gen_body(bd, depth + 1)
        if bd and bd.type == "statement_block":
            # Arrow returning `Layer.effect(...)` / `Effect.gen(...)`: `() => { return Layer.effect(...); }`
            for st in bd.named_children:
                if st.type == "return_statement" and st.named_children:
                    ret_ex = _ts_unwrap_casts(st.named_children[0])
                    if ret_ex and ret_ex.type == "call_expression" and _ts_contains_layer_call(ret_ex):
                        sub = _ts_find_gen_body(ret_ex, depth + 1)
                        if sub is not None:
                            return sub
        return bd
    if val.type == "call_expression":
        cargs = val.child_by_field_name("arguments")
        if cargs:
            for arg in cargs.named_children:
                if arg.type in {"generator_function", "function_expression", "arrow_function"}:
                    bd = arg.child_by_field_name("body")
                    if bd:
                        return bd
            for arg in cargs.named_children:
                if arg.type == "call_expression":
                    bd = _ts_find_gen_body(arg, depth + 1)
                    if bd:
                        return bd
    return None


def _ts_contains_layer_call(val: Node | None, depth: int = 0) -> bool:
    if val is None or depth > 3:
        return False
    val = _ts_unwrap_casts(val)
    if val is None:
        return False
    if val.type in {"arrow_function", "function_expression"}:
        bd = val.child_by_field_name("body")
        if bd and bd.type == "call_expression":
            return _ts_contains_layer_call(bd, depth + 1)
        if bd and bd.type == "statement_block":
            for st in bd.named_children:
                if st.type == "return_statement" and st.named_children:
                    if _ts_contains_layer_call(st.named_children[0], depth + 1):
                        return True
        return False
    if val.type == "call_expression":
        fn = _ts_unwrap_casts(val.child_by_field_name("function"))
        if fn and fn.type == "member_expression":
            if _txt(fn.child_by_field_name("object")) == "Layer" and _txt(fn.child_by_field_name("property")) in {
                "effect", "scoped", "effectDiscard", "sync", "succeed", "effectContext",
            }:
                return True
            if _txt(fn.child_by_field_name("property")) == "pipe":
                return _ts_contains_layer_call(fn.child_by_field_name("object"), depth + 1)
    return False


def _ts_body_returns_service_object(gen_body: Node) -> bool:
    """Return True if a generator/factory body returns a service object (`return { ... }`, `return Svc.of({...})`, or an object-literal var)."""
    obj_vars: set[str] = set()
    for st in gen_body.named_children:
        if st.type in {"lexical_declaration", "variable_declaration"}:
            for vd in st.named_children:
                if vd.type == "variable_declarator":
                    vn = _txt(vd.child_by_field_name("name"))
                    vv = _ts_unwrap_casts(vd.child_by_field_name("value"))
                    if vn and vv and vv.type == "object":
                        obj_vars.add(vn)
        elif st.type == "return_statement" and st.named_children:
            rv = _ts_unwrap_casts(st.named_children[0])
            if rv is None:
                continue
            if rv.type == "object":
                return True
            if rv.type == "identifier" and _txt(rv) in obj_vars:
                return True
            if rv.type == "call_expression":
                rfn = _ts_unwrap_casts(rv.child_by_field_name("function"))
                if rfn and rfn.type == "member_expression" and _txt(rfn.child_by_field_name("property")) == "of":
                    return True
    return False


def _ts_is_effect_fn_call(val: Node | None) -> bool:
    val = _ts_unwrap_casts(val)
    if val is None or val.type != "call_expression":
        return False
    fn = _ts_unwrap_casts(val.child_by_field_name("function"))
    if fn is None:
        return False
    if fn.type == "member_expression" and _txt(fn) in {"Effect.fn", "Effect.fnUntraced"}:
        return True
    if fn.type == "call_expression":
        inner_fn = _ts_unwrap_casts(fn.child_by_field_name("function"))
        if inner_fn and _txt(inner_fn) in {"Effect.fn", "Effect.fnUntraced"}:
            return True
    return False


def _ts_extract_effect_fn_with_pipes(
    v_val: Node | None,
) -> tuple[Node | None, Node, list[Node]] | None:
    """Extract `(params, body, trailing_pipes)` from arrow/function or `Effect.fn(...)(gen, ...pipes)`."""
    v_val = _ts_unwrap_casts(v_val)
    if not v_val:
        return None
    if v_val.type in {"arrow_function", "function_expression", "generator_function"}:
        bd = v_val.child_by_field_name("body")
        return (v_val.child_by_field_name("parameters"), bd, []) if bd else None
    if v_val.type == "call_expression":
        base_c, stages_c = _ts_split_fluent_chain(v_val)
        trailing: list[Node] = []
        for sk, sargs in stages_c:
            if sk == "pipe":
                trailing.extend(sargs)
        target = base_c if base_c is not None and base_c.type == "call_expression" else v_val
        cargs = target.child_by_field_name("arguments")
        if cargs:
            args_list = list(cargs.named_children)
            for idx, arg in enumerate(args_list):
                if arg.type in {"generator_function", "function_expression", "arrow_function"}:
                    bd = arg.child_by_field_name("body")
                    if bd:
                        all_pipes = [*args_list[idx + 1 :], *trailing]
                        return (arg.child_by_field_name("parameters"), bd, all_pipes)
    return None


def _ts_extract_effect_fn(v_val: Node | None) -> tuple[Node | None, Node] | None:
    res = _ts_extract_effect_fn_with_pipes(v_val)
    return (res[0], res[1]) if res is not None else None


def _ts_is_service_factory(val: Node | None) -> bool:
    """True only when `val` is a `Layer.effect/scoped/effectDiscard` (or arrow returning one), or an `Effect.gen`/factory returning a service object."""
    if val is None:
        return False
    if _ts_contains_layer_call(val):
        return True
    if _ts_is_effect_fn_call(val):
        gen_body = _ts_find_gen_body(val)
        return bool(gen_body and gen_body.type == "statement_block" and _ts_body_returns_service_object(gen_body))
    gen_body = _ts_find_gen_body(val)
    if gen_body and gen_body.type == "statement_block" and _ts_body_returns_service_object(gen_body):
        return True
    return False


_TS_SKIP_CB_CALLEES = {
    "map", "filter", "some", "every", "find", "findIndex", "reduce", "reduceRight",
    "flatMap", "forEach", "sort", "describe", "it", "test", "beforeEach", "afterEach",
    "beforeAll", "afterAll", "get", "post", "put", "delete", "patch", "del", "all",
    "use", "route", "addHook",
}


def _ts_find_call_callback_arg(call_node: Node) -> Node | None:
    """Return the first arrow/function/generator callback argument of a higher-order call or constructor (e.g. createMemo, createEffect, useEffect, memo, forwardRef, bootstrap, new ResizeObserver), skipping pure array ops and route registrars."""
    fn_field = "constructor" if call_node.type == "new_expression" else "function"
    fn_node = _ts_unwrap_casts(call_node.child_by_field_name(fn_field))
    chain = _ts_member_chain(fn_node) if fn_node is not None else None
    callee_leaf = chain[-1] if chain else ""
    if callee_leaf in _TS_SKIP_CB_CALLEES:
        return None
    if chain and chain[0] in {"console", "log", "logger"}:
        return None
    cargs = call_node.child_by_field_name("arguments")
    if not cargs or cargs.type != "arguments":
        return None
    for arg in cargs.named_children:
        u = _ts_unwrap_casts(arg)
        if u is not None and u.type in {"arrow_function", "function_expression", "generator_function"}:
            return u
    return None


def _ts_extract_object_literal_methods(
    obj_node: Node,
    prefix: str,
    seen_names: set[str],
    out_nested: list[tuple[str, Node | None, Node, list[Node]]],
) -> None:
    """Extract method definitions and function/arrow/Effect.fn property pairs from an object literal into `out_nested`."""
    for prop in obj_node.named_children:
        if prop.type == "method_definition":
            pm_name = _txt(prop.child_by_field_name("name"))
            pm_body = prop.child_by_field_name("body")
            if pm_name and pm_body:
                nm = f"{prefix}.{pm_name}" if prefix else pm_name
                if nm not in seen_names:
                    seen_names.add(nm)
                    out_nested.append((nm, prop.child_by_field_name("parameters"), pm_body, []))
        elif prop.type == "pair":
            pk = _txt(prop.child_by_field_name("key")).strip("'\"")
            pv = _ts_unwrap_casts(prop.child_by_field_name("value"))
            if not pk or pv is None:
                continue
            nm = f"{prefix}.{pk}" if prefix else pk
            if nm in seen_names:
                continue
            if pv.type in {"arrow_function", "function_expression", "generator_function"}:
                pv_body = pv.child_by_field_name("body")
                if pv_body is not None and (
                    pv_body.type == "statement_block"
                    or pv_body.type in {"binary_expression", "ternary_expression", "call_expression", "unary_expression", "object"}
                ):
                    seen_names.add(nm)
                    out_nested.append((nm, pv.child_by_field_name("parameters"), pv_body, []))
            elif _ts_is_effect_fn_call(pv):
                ef_p = _ts_extract_effect_fn_with_pipes(pv)
                if ef_p and ef_p[1].type == "statement_block":
                    seen_names.add(nm)
                    out_nested.append((nm, ef_p[0], ef_p[1], ef_p[2]))


def _ts_decl_name_prefix(name_node: Node | None) -> str:
    """Return a clean identifier prefix for a variable declarator name, including destructuring patterns like `const { use: useFoo, provider } = ...`."""
    if name_node is None:
        return ""
    if name_node.type == "identifier":
        return _txt(name_node)
    if name_node.type in {"object_pattern", "array_pattern"}:
        parts: list[str] = []
        for ch in name_node.named_children:
            if ch.type == "pair_pattern":
                val = ch.child_by_field_name("value")
                key = ch.child_by_field_name("key")
                tok = _txt(val or key)
                if tok and tok.isidentifier():
                    parts.append(tok)
            elif ch.type in {"shorthand_property_identifier_pattern", "identifier"}:
                tok = _txt(ch)
                if tok and tok.isidentifier():
                    parts.append(tok)
            if len(parts) >= 2:
                break
        if parts:
            return "_".join(parts)
    return _txt(name_node)


def _ts_collect_nested_local_procs(
    body: Node | None,
    out_procs: dict[str, dict[str, Any]],
    parent_name: str,
    owner: str,
    state_fields: set[str],
    receiver_helpers: dict[str, str] | None = None,
    written_props: dict[str, list[Any]] | None = None,
    regex_consts: dict[str, tuple[str, str]] | None = None,
    set_consts: dict[str, list[Any]] | None = None,
) -> None:
    """Lower nested local arrow/function declarations, higher-order hook/memo/effect callbacks, and property-assigned event handlers inside a function or method body."""
    if body is None or body.type != "statement_block":
        return
    closure_vars: set[str] = set()
    nested: list[tuple[str, Node | None, Node, list[Node]]] = []
    seen_names: set[str] = set()
    callee_cb_counts: dict[str, int] = {}

    def _visit_block(block_node: Node | None, depth: int) -> None:
        if block_node is None or depth > 5:
            return
        stmts = list(block_node.named_children) if block_node.type == "statement_block" else [block_node]
        for st in stmts:
            if st.type == "function_declaration":
                nm = _txt(st.child_by_field_name("name"))
                bd = st.child_by_field_name("body")
                if nm and bd and bd.type == "statement_block" and nm not in seen_names:
                    seen_names.add(nm)
                    nested.append((nm, st.child_by_field_name("parameters"), bd, []))
                continue
            if st.type in {"lexical_declaration", "variable_declaration"}:
                is_let = _txt(st).lstrip().startswith("let ")
                for vd in st.named_children:
                    if vd.type != "variable_declarator":
                        continue
                    vn = _ts_decl_name_prefix(vd.child_by_field_name("name"))
                    vv = _ts_unwrap_await(vd.child_by_field_name("value"))
                    if not vn:
                        continue
                    if is_let:
                        closure_vars.add(vn)
                    if vv is None or vn in seen_names:
                        continue
                    if vv.type in {"arrow_function", "function_expression", "generator_function"}:
                        bd = vv.child_by_field_name("body")
                        if bd is not None and (
                            bd.type == "statement_block"
                            or bd.type in {"binary_expression", "ternary_expression", "call_expression", "unary_expression", "object"}
                        ):
                            seen_names.add(vn)
                            nested.append((vn, vv.child_by_field_name("parameters"), bd, []))
                    elif _ts_is_effect_fn_call(vv):
                        ef_p = _ts_extract_effect_fn_with_pipes(vv)
                        if ef_p and ef_p[1].type == "statement_block":
                            seen_names.add(vn)
                            nested.append((vn, ef_p[0], ef_p[1], ef_p[2]))
                    elif vv.type == "object":
                        _ts_extract_object_literal_methods(vv, vn, seen_names, nested)
                    elif vv.type in {"call_expression", "new_expression"}:
                        cb = _ts_find_call_callback_arg(vv)
                        if cb is not None:
                            bd = cb.child_by_field_name("body")
                            if bd is not None and (
                                bd.type == "statement_block"
                                or bd.type in {"binary_expression", "ternary_expression", "call_expression", "unary_expression", "object"}
                            ):
                                seen_names.add(vn)
                                nested.append((vn, cb.child_by_field_name("parameters"), bd, []))
                continue
            if st.type == "return_statement" and st.named_children:
                ret_expr = _ts_unwrap_await(st.named_children[0])
                if ret_expr is not None and ret_expr.type == "object":
                    _ts_extract_object_literal_methods(ret_expr, "", seen_names, nested)
                continue
            if st.type == "expression_statement" and st.named_children:
                ex = _ts_unwrap_await(st.named_children[0])
                if ex is not None and ex.type == "assignment_expression":
                    lhs = ex.child_by_field_name("left")
                    rhs = _ts_unwrap_await(ex.child_by_field_name("right"))
                    chain = _ts_member_chain(lhs)
                    if (
                        chain
                        and len(chain) >= 2
                        and chain[-1].startswith("on")
                        and rhs is not None
                        and rhs.type in {"arrow_function", "function_expression"}
                    ):
                        bd = rhs.child_by_field_name("body")
                        if bd and bd.type == "statement_block":
                            handler_nm = "_".join(chain[-2:])
                            if handler_nm not in seen_names:
                                seen_names.add(handler_nm)
                                nested.append((handler_nm, rhs.child_by_field_name("parameters"), bd, []))
                    elif rhs is not None and rhs.type == "object":
                        lhs_prefix = chain[-1] if chain else "assign"
                        _ts_extract_object_literal_methods(rhs, lhs_prefix, seen_names, nested)
                elif ex is not None and ex.type in {"call_expression", "new_expression"}:
                    cb = _ts_find_call_callback_arg(ex)
                    if cb is not None:
                        bd = cb.child_by_field_name("body")
                        if bd is not None and bd.type == "statement_block" and _ts_cb_has_action(cb):
                            fn_field = "constructor" if ex.type == "new_expression" else "function"
                            fn_node = _ts_unwrap_casts(ex.child_by_field_name(fn_field))
                            chain = _ts_member_chain(fn_node) if fn_node is not None else None
                            leaf = chain[-1] if chain else "cb"
                            idx = callee_cb_counts.get(leaf, 0)
                            callee_cb_counts[leaf] = idx + 1
                            cb_nm = f"{leaf}_cb{idx}"
                            if cb_nm not in seen_names:
                                seen_names.add(cb_nm)
                                nested.append((cb_nm, cb.child_by_field_name("parameters"), bd, []))
                continue
            if st.type in {
                "if_statement", "try_statement", "for_statement", "for_in_statement", "while_statement",
                "else_clause", "statement_block", "catch_clause", "finally_clause",
                "switch_statement", "switch_body", "switch_case", "switch_default",
            }:
                for ch in st.named_children:
                    if ch.type in {
                        "statement_block", "else_clause", "if_statement", "try_statement",
                        "catch_clause", "finally_clause", "for_statement", "for_in_statement",
                        "while_statement", "switch_statement", "switch_body", "switch_case",
                        "switch_default", "expression_statement", "lexical_declaration",
                        "variable_declaration", "return_statement", "function_declaration",
                    }:
                        _visit_block(ch, depth + 1)

    _visit_block(body, 0)
    # Also collect JSX callback props (`onClick={() => ...}`, `onSubmit={...}`) inside returned JSX trees
    jsx_stack = [body]
    jsx_seen = 0
    jsx_attr_counts: dict[str, int] = {}
    while jsx_stack and jsx_seen < 400:
        cur_j = jsx_stack.pop()
        jsx_seen += 1
        if cur_j.type in {"arrow_function", "function_expression", "generator_function"} and cur_j != body:
            continue
        if cur_j.type == "jsx_attribute" and len(cur_j.named_children) >= 2:
            an = _txt(cur_j.named_children[0])
            av = cur_j.named_children[1]
            if an.startswith("on") and av.type == "jsx_expression" and av.named_children:
                cb = _ts_unwrap_casts(av.named_children[0])
                if cb is not None and cb.type in {"arrow_function", "function_expression"} and _ts_cb_has_action(cb):
                    cb_body = cb.child_by_field_name("body")
                    if cb_body is not None:
                        cnt = jsx_attr_counts.get(an, 0)
                        jsx_attr_counts[an] = cnt + 1
                        cb_nm = f"jsx_{an}" if cnt == 0 else f"jsx_{an}_{cnt}"
                        if cb_nm not in seen_names:
                            seen_names.add(cb_nm)
                            nested.append((cb_nm, cb.child_by_field_name("parameters"), cb_body, []))
            continue
        jsx_stack.extend(cur_j.named_children)

    sibling_names = {nm for nm, _, _, _ in nested}
    for nm, params_node, bd, pipes in nested:
        proc_name = f"{parent_name}.{nm}"
        if proc_name in out_procs:
            continue
        lowered = _ts_lower_proc(
            proc_name, owner, params_node, bd, state_fields | closure_vars,
            receiver_helpers, written_props, closure_vars, sibling_names, pipes,
            regex_consts, set_consts,
        )
        has_action = any(
            n.get("kind") in {"call_external", "call_internal", "branch"}
            for n in lowered["nodes"].values()
        )
        has_expr_return = (
            bd.type != "statement_block"
            and any(
                n.get("kind") == "exit_ok"
                and isinstance(n.get("value"), dict)
                and n["value"].get("op") in {"bin", "not", "obj", "str_op", "regex_test", "subscript", "prop"}
                for n in lowered["nodes"].values()
            )
        )
        if has_action or has_expr_return:
            out_procs[proc_name] = lowered
        if bd.type == "statement_block":
            _ts_collect_nested_local_procs(
                bd, out_procs, proc_name, owner, state_fields | closure_vars,
                receiver_helpers, written_props, regex_consts, set_consts,
            )


def _ts_extract_effect_factory(
    val: Node | None,
) -> tuple[dict[str, str], dict[str, tuple[Node | None, Node, list[Node]]], dict[str, Any]] | None:
    """Extract DI bindings (`const x = yield* Ns.Svc`), closure `let` state vars, and nested methods (`Effect.fn(...)`, arrows, functions, service objects) inside a factory/Effect.gen body."""
    if not _ts_is_service_factory(val):
        return None
    gen_body = _ts_find_gen_body(val)
    if not gen_body or gen_body.type != "statement_block":
        return None
    di_types: dict[str, str] = {}
    nested_procs: dict[str, tuple[Node | None, Node, list[Node]]] = {}
    closure_state: dict[str, Any] = {}
    for st in gen_body.named_children:
        if st.type == "function_declaration":
            nm = _txt(st.child_by_field_name("name"))
            bd = st.child_by_field_name("body")
            if nm and bd:
                nested_procs[nm] = (st.child_by_field_name("parameters"), bd, [])
            continue
        if st.type not in {"lexical_declaration", "variable_declaration"}:
            continue
        is_let = _txt(st).lstrip().startswith("let ")
        for vd in st.named_children:
            if vd.type != "variable_declarator":
                continue
            v_name = _txt(vd.child_by_field_name("name"))
            v_val = _ts_unwrap_casts(vd.child_by_field_name("value"))
            if not v_name:
                continue
            if is_let and (v_val is None or _txt(v_val) == "undefined"):
                closure_state[v_name] = None
                continue
            if not v_val:
                continue
            if is_let:
                ok_s, s_val = _ts_scalar(v_val)
                if ok_s:
                    closure_state[v_name] = s_val
                    continue
            # DI injection: `const engine = yield* Orchestrator.OrchestratorV2` or `yield* ProjectService`
            if v_val.type == "yield_expression" and v_val.named_children:
                chain = _ts_member_chain(v_val.named_children[0])
                if chain and len(chain) >= 1 and chain[-1] and chain[-1][0].isupper():
                    di_types[v_name] = chain[-1]
                    continue
            # Nested service object literal (`const service = { enqueue: Effect.fn(...)(...), ... }`)
            if v_val.type == "object":
                for prop in v_val.named_children:
                    if prop.type == "method_definition":
                        pm_name = _txt(prop.child_by_field_name("name"))
                        pm_body = prop.child_by_field_name("body")
                        if pm_name and pm_body:
                            nested_procs[pm_name] = (prop.child_by_field_name("parameters"), pm_body, [])
                    elif prop.type == "pair":
                        pk = _txt(prop.child_by_field_name("key")).strip("'\"")
                        pv = _ts_extract_effect_fn_with_pipes(prop.child_by_field_name("value"))
                        if pk and pv:
                            nested_procs[pk] = pv
                continue
            # Nested function / arrow / Effect.fn("...")(function* (...) { ... }, ...pipes)
            ef_fn = _ts_extract_effect_fn_with_pipes(v_val)
            if ef_fn:
                nested_procs[v_name] = ef_fn
                continue
            # Effect value binding with call chain (e.g., `const hasActiveRun = sql`SELECT ...`.pipe(...)`)
            if v_val.type == "call_expression":
                base_node, _ = _ts_split_fluent_chain(v_val)
                if base_node is not None and base_node.type == "call_expression":
                    nested_procs[v_name] = (None, v_val, [])
    if not di_types and not nested_procs and not closure_state:
        return None
    return (di_types, nested_procs, closure_state)


_TS_CONFIG_HANDLER_KEYS = {
    "handler", "execute", "run", "resolve", "action", "middleware",
    "builder", "setup", "load", "fetch", "onRequest", "onResponse", "validate", "init",
}


def _ts_extract_config_object_handlers(
    call_node: Node,
    prefix: str,
    owner: str,
    out_procs: dict[str, dict[str, Any]],
    written_props: dict[str, list[Any]],
    owner_procs: set[str],
    regex_consts: dict[str, tuple[str, str]],
    set_consts: dict[str, list[Any]] | None = None,
) -> bool:
    """Extract handler/callback methods from exported config-builder calls like `cmd({ handler: async () => ... })` or `defineTool({ execute() {} })`."""
    cargs = call_node.child_by_field_name("arguments")
    if not cargs or cargs.type != "arguments":
        return False
    found_any = False
    for arg in cargs.named_children:
        obj = _ts_unwrap_casts(arg)
        if obj is None or obj.type != "object":
            continue
        for prop in obj.named_children:
            if prop.type == "method_definition":
                pm_name = _txt(prop.child_by_field_name("name"))
                pm_body = prop.child_by_field_name("body")
                if pm_name and pm_body and (pm_name in _TS_CONFIG_HANDLER_KEYS or pm_body.type == "statement_block"):
                    proc_name = f"{prefix}.{pm_name}"
                    if proc_name not in out_procs:
                        out_procs[proc_name] = _ts_lower_proc(
                            proc_name, owner, prop.child_by_field_name("parameters"), pm_body,
                            set(), None, written_props, None, owner_procs, None, regex_consts, set_consts,
                        )
                        _ts_collect_nested_local_procs(pm_body, out_procs, proc_name, owner, set(), None, written_props, regex_consts, set_consts)
                        found_any = True
            elif prop.type == "pair":
                pk = _txt(prop.child_by_field_name("key")).strip("'\"")
                pv = _ts_unwrap_casts(prop.child_by_field_name("value"))
                if pk and pv and pv.type in {"arrow_function", "function_expression", "generator_function"}:
                    pv_body = pv.child_by_field_name("body")
                    if pv_body is not None and (pk in _TS_CONFIG_HANDLER_KEYS or (pv_body.type == "statement_block" and _ts_cb_has_action(pv))):
                        proc_name = f"{prefix}.{pk}"
                        if proc_name not in out_procs:
                            out_procs[proc_name] = _ts_lower_proc(
                                proc_name, owner, pv.child_by_field_name("parameters"), pv_body,
                                set(), None, written_props, None, owner_procs, None, regex_consts, set_consts,
                            )
                            _ts_collect_nested_local_procs(pv_body, out_procs, proc_name, owner, set(), None, written_props, regex_consts, set_consts)
                            found_any = True
    return found_any


def _ts_collect_es5_proto_and_fns(
    stmts: list[Node],
    proto_procs_by_owner: dict[str, dict[str, dict[str, Any]]],
    proto_state_by_owner: dict[str, dict[str, Any]],
    proto_written_by_owner: dict[str, dict[str, list[Any]]],
    top_procs: dict[str, dict[str, Any]],
    top_written: dict[str, list[Any]],
    top_fn_names: set[str],
    regex_consts: dict[str, tuple[str, str]],
    include_fn_decls: bool,
) -> None:
    """Collect ES5 `X.prototype.m = function(...)`, `X.m = function(...)`, `exports.m = function(...)`, and inner `function` declarations inside CJS IIFEs."""
    inner_fn_names = set(top_fn_names)
    if include_fn_decls:
        for st in stmts:
            if st.type == "function_declaration":
                nm = _txt(st.child_by_field_name("name"))
                if nm:
                    inner_fn_names.add(nm)
    # Harvest constructor `this.field = scalar` initial state from function declarations
    for st in stmts:
        if st.type == "function_declaration":
            fn_nm = _txt(st.child_by_field_name("name"))
            fn_body = st.child_by_field_name("body")
            if fn_nm and fn_nm[:1].isupper() and fn_body and fn_body.type == "statement_block":
                st_map = proto_state_by_owner.setdefault(fn_nm, {})
                for sub in fn_body.named_children:
                    if sub.type == "expression_statement" and sub.named_children:
                        ex = sub.named_children[0]
                        if ex.type == "assignment_expression":
                            ch = _ts_member_chain(ex.child_by_field_name("left"))
                            ok_s, sv = _ts_scalar(ex.child_by_field_name("right"))
                            if ch and ch[0] == "this" and len(ch) == 2 and ok_s:
                                st_map[ch[1]] = sv

    for st in stmts:
        if include_fn_decls and st.type == "function_declaration":
            fn_nm = _txt(st.child_by_field_name("name"))
            fn_body = st.child_by_field_name("body")
            if fn_nm and fn_body and fn_nm not in top_procs:
                top_procs[fn_nm] = _ts_lower_proc(
                    fn_nm, "<module>", st.child_by_field_name("parameters"), fn_body,
                    set(), None, top_written, None, inner_fn_names - {fn_nm}, None, regex_consts,
                )
                _ts_collect_nested_local_procs(fn_body, top_procs, fn_nm, "<module>", set(), None, top_written)
            continue
        # Collect chained assignments in `expression_statement` (`A.prototype.m = function() {}`,
        # `a = A.prototype.m = function() {}`) and `var x = A.m = function() {}`
        assign_chains: list[list[str]] = []
        rhs_fn: Node | None = None
        if st.type == "expression_statement" and st.named_children:
            cur_ex = _ts_unwrap_casts(st.named_children[0])
            while cur_ex is not None and cur_ex.type == "assignment_expression":
                ch = _ts_member_chain(cur_ex.child_by_field_name("left"))
                if ch:
                    assign_chains.append(ch)
                cur_ex = _ts_unwrap_casts(cur_ex.child_by_field_name("right"))
            if cur_ex is not None and cur_ex.type in {"function_expression", "arrow_function"}:
                rhs_fn = cur_ex
        elif st.type in {"variable_declaration", "lexical_declaration"}:
            for vd in st.named_children:
                if vd.type != "variable_declarator":
                    continue
                cur_ex = _ts_unwrap_casts(vd.child_by_field_name("value"))
                if cur_ex is not None and cur_ex.type == "assignment_expression":
                    while cur_ex is not None and cur_ex.type == "assignment_expression":
                        ch = _ts_member_chain(cur_ex.child_by_field_name("left"))
                        if ch:
                            assign_chains.append(ch)
                        cur_ex = _ts_unwrap_casts(cur_ex.child_by_field_name("right"))
                    if cur_ex is not None and cur_ex.type in {"function_expression", "arrow_function"}:
                        rhs_fn = cur_ex
                        break
        if rhs_fn is None or not assign_chains:
            continue
        rhs = rhs_fn
        rhs_body = rhs.child_by_field_name("body")
        if rhs_body is None:
            continue
        for chain in assign_chains:
            if not chain or len(chain) < 2:
                continue
            # `X.prototype.method = function(...)`
            if len(chain) == 3 and chain[1] == "prototype":
                owner_nm, meth_nm = chain[0], chain[2]
                if owner_nm and meth_nm:
                    st_fields = set(proto_state_by_owner.get(owner_nm, {}).keys())
                    w_map = proto_written_by_owner.setdefault(owner_nm, {})
                    p_map = proto_procs_by_owner.setdefault(owner_nm, {})
                    p_map[meth_nm] = _ts_lower_proc(
                        meth_nm, owner_nm, rhs.child_by_field_name("parameters"), rhs_body,
                        st_fields, None, w_map, None, inner_fn_names, None, regex_consts,
                    )
            # `exports.fn = function(...)`
            elif len(chain) == 2 and chain[0] == "exports":
                fn_nm = chain[1]
                if fn_nm and fn_nm not in top_procs:
                    top_procs[fn_nm] = _ts_lower_proc(
                        fn_nm, "<module>", rhs.child_by_field_name("parameters"), rhs_body,
                        set(), None, top_written, None, inner_fn_names - {fn_nm}, None, regex_consts,
                    )
            # `X.staticMethod = function(...)` (when X starts with uppercase, e.g. `Promise.delay = function(...)`)
            elif len(chain) == 2 and chain[0][:1].isupper():
                owner_nm, meth_nm = chain[0], chain[1]
                st_fields = set(proto_state_by_owner.get(owner_nm, {}).keys())
                w_map = proto_written_by_owner.setdefault(owner_nm, {})
                p_map = proto_procs_by_owner.setdefault(owner_nm, {})
                p_map[meth_nm] = _ts_lower_proc(
                    meth_nm, owner_nm, rhs.child_by_field_name("parameters"), rhs_body,
                    st_fields, None, w_map, None, inner_fn_names, None, regex_consts,
                )


def _ts_extract_namespace_module(
    ns_node: Node,
    ns_prefix: str,
    file_path: str,
    imports: list[dict[str, Any]],
    modules: list[dict[str, Any]],
    parent_regex_consts: dict[str, tuple[str, str]],
    parent_set_consts: dict[str, list[Any]] | None = None,
) -> None:
    """Recursively lower TypeScript `export namespace Foo { ... }` (`internal_module`) blocks into IRModule(s)."""
    ns_body = ns_node.child_by_field_name("body")
    if ns_body is None or ns_body.type != "statement_block":
        return
    ns_procs: dict[str, dict[str, Any]] = {}
    ns_written: dict[str, list[Any]] = {}
    ns_initial_state: dict[str, Any] = {}
    ns_regex_consts = dict(parent_regex_consts)
    ns_set_consts = dict(parent_set_consts) if parent_set_consts else {}
    ns_fn_names: set[str] = set()

    for ch in ns_body.named_children:
        d = ch.child_by_field_name("declaration") if ch.type == "export_statement" else ch
        if not d:
            continue
        if d.type == "function_declaration":
            nm = _txt(d.child_by_field_name("name"))
            if nm:
                ns_fn_names.add(nm)
        elif d.type in {"lexical_declaration", "variable_declaration"}:
            for vd in d.named_children:
                if vd.type != "variable_declarator":
                    continue
                vn = _txt(vd.child_by_field_name("name"))
                vv = _ts_unwrap_casts(vd.child_by_field_name("value"))
                if not vn or not vv:
                    continue
                rx = _ts_extract_regex_literal(vv, ns_regex_consts)
                if rx is not None:
                    ns_regex_consts[vn] = rx
                sl = _ts_extract_set_literal(vv, ns_set_consts)
                if sl is not None:
                    ns_set_consts[vn] = sl
                if vv.type in {"arrow_function", "function_expression"}:
                    ns_fn_names.add(vn)
                elif vv.type == "call_expression" and _ts_is_effect_fn_call(vv):
                    ns_fn_names.add(vn)

    for ch in ns_body.named_children:
        d = ch.child_by_field_name("declaration") if ch.type == "export_statement" else ch
        if not d:
            continue
        if d.type == "internal_module":
            sub_nm = _txt(d.child_by_field_name("name"))
            if sub_nm:
                _ts_extract_namespace_module(d, f"{ns_prefix}.{sub_nm}", file_path, imports, modules, ns_regex_consts, ns_set_consts)
            continue
        if d.type == "function_declaration":
            fn_nm = _txt(d.child_by_field_name("name"))
            fn_body = d.child_by_field_name("body")
            if fn_nm and fn_body:
                ns_procs[fn_nm] = _ts_lower_proc(
                    fn_nm, ns_prefix, d.child_by_field_name("parameters"), fn_body,
                    set(), None, ns_written, None, ns_fn_names - {fn_nm}, None, ns_regex_consts, ns_set_consts,
                )
                _ts_collect_route_handlers(fn_body, ns_procs, ns_prefix, set(), None, ns_written)
                _ts_collect_nested_local_procs(fn_body, ns_procs, fn_nm, ns_prefix, set(), None, ns_written, ns_regex_consts, ns_set_consts)
            continue
        if d.type in {"lexical_declaration", "variable_declaration"}:
            for vd in d.named_children:
                if vd.type != "variable_declarator":
                    continue
                vn = _txt(vd.child_by_field_name("name"))
                vv = _ts_unwrap_casts(vd.child_by_field_name("value"))
                if not vn or not vv:
                    continue
                if vv.type == "object":
                    # Object-literal member inside namespace (e.g. `export const TerraformLS: Info = { async spawn(root) { ... } }`)
                    for prop in vv.named_children:
                        if prop.type == "method_definition":
                            pm_name = _txt(prop.child_by_field_name("name"))
                            pm_body = prop.child_by_field_name("body")
                            if pm_name and pm_body:
                                pkey = f"{vn}.{pm_name}"
                                ns_procs[pkey] = _ts_lower_proc(
                                    pkey, ns_prefix, prop.child_by_field_name("parameters"), pm_body,
                                    set(), None, ns_written, None, ns_fn_names, None, ns_regex_consts, ns_set_consts,
                                )
                                _ts_collect_nested_local_procs(pm_body, ns_procs, pkey, ns_prefix, set(), None, ns_written, ns_regex_consts, ns_set_consts)
                        elif prop.type == "pair":
                            pk = _txt(prop.child_by_field_name("key")).strip("'\"")
                            pv = _ts_unwrap_casts(prop.child_by_field_name("value"))
                            if pk and pv and pv.type in {"function_expression", "arrow_function", "generator_function"}:
                                pv_body = pv.child_by_field_name("body")
                                if pv_body is not None:
                                    pkey = f"{vn}.{pk}"
                                    ns_procs[pkey] = _ts_lower_proc(
                                        pkey, ns_prefix, pv.child_by_field_name("parameters"), pv_body,
                                        set(), None, ns_written, None, ns_fn_names, None, ns_regex_consts, ns_set_consts,
                                    )
                                    _ts_collect_nested_local_procs(pv_body, ns_procs, pkey, ns_prefix, set(), None, ns_written, ns_regex_consts, ns_set_consts)
                elif vv.type in {"arrow_function", "function_expression"}:
                    v_body = vv.child_by_field_name("body")
                    if v_body:
                        ns_procs[vn] = _ts_lower_proc(
                            vn, ns_prefix, vv.child_by_field_name("parameters"), v_body,
                            set(), None, ns_written, None, ns_fn_names - {vn}, None, ns_regex_consts, ns_set_consts,
                        )
                        _ts_collect_nested_local_procs(v_body, ns_procs, vn, ns_prefix, set(), None, ns_written, ns_regex_consts, ns_set_consts)
                elif vv.type == "call_expression":
                    if _ts_is_effect_fn_call(vv):
                        ef_p = _ts_extract_effect_fn_with_pipes(vv)
                        if ef_p:
                            ns_procs[vn] = _ts_lower_proc(
                                vn, ns_prefix, ef_p[0], ef_p[1], set(), None, ns_written,
                                None, ns_fn_names - {vn}, ef_p[2], ns_regex_consts, ns_set_consts,
                            )
                            _ts_collect_nested_local_procs(ef_p[1], ns_procs, vn, ns_prefix, set(), None, ns_written, ns_regex_consts, ns_set_consts)
                    else:
                        _ts_extract_config_object_handlers(vv, vn, ns_prefix, ns_procs, ns_written, ns_fn_names, ns_regex_consts)
                        # Also lower direct `Instance.state(() => { ... })` / `lazy(() => { ... })` callback bodies inside namespaces!
                        cargs = vv.child_by_field_name("arguments")
                        if cargs and cargs.named_children:
                            first_cb = _ts_unwrap_casts(cargs.named_children[0])
                            if first_cb is not None and first_cb.type in {"arrow_function", "function_expression"}:
                                cb_body = first_cb.child_by_field_name("body")
                                if cb_body is not None and cb_body.type == "statement_block" and vn not in ns_procs:
                                    ns_procs[vn] = _ts_lower_proc(
                                        vn, ns_prefix, first_cb.child_by_field_name("parameters"), cb_body,
                                        set(), None, ns_written, None, ns_fn_names - {vn}, None, ns_regex_consts, ns_set_consts,
                                    )
                                    _ts_collect_nested_local_procs(cb_body, ns_procs, vn, ns_prefix, set(), None, ns_written, ns_regex_consts, ns_set_consts)

    if ns_procs:
        modules.append({
            "version": "behavior-ir-v1",
            "language": "ts",
            "file": file_path,
            "owner": ns_prefix,
            "initialState": ns_initial_state,
            "fieldTypes": {},
            "imports": imports,
            "writtenProps": ns_written,
            "procs": ns_procs,
        })


def extract_ts_ir(file_path: str, source: str) -> list[dict[str, Any]]:
    parser = _TSX_PARSER if file_path.endswith((".tsx", ".jsx")) else _TS_PARSER
    tree = parser.parse(source.encode("utf-8"))
    root = tree.root_node
    imports: list[dict[str, Any]] = []
    for top in root.named_children:
        if top.type == "import_statement":
            src_node = top.child_by_field_name("source")
            src = _txt(src_node).strip("'\"")
            names: list[str] = []
            stack = [top]
            while stack:
                cur = stack.pop()
                if cur.type == "import_specifier":
                    al = cur.child_by_field_name("alias")
                    nm = cur.child_by_field_name("name")
                    val = _txt(al or nm)
                    if val:
                        names.append(val)
                elif cur.type == "namespace_import":
                    for ch in cur.named_children:
                        if ch.type == "identifier":
                            names.append(_txt(ch))
                elif cur.type == "identifier" and cur.parent and cur.parent.type == "import_clause":
                    names.append(_txt(cur))
                else:
                    stack.extend(cur.named_children)
            if src:
                imports.append({"source": src, "names": sorted(set(names))})
        elif top.type in {"lexical_declaration", "variable_declaration"}:
            for vd in top.named_children:
                if vd.type == "variable_declarator":
                    req = _ts_extract_require_import(vd)
                    if req:
                        imports.append(req)

    modules: list[dict[str, Any]] = []
    top_procs: dict[str, dict[str, Any]] = {}
    top_written: dict[str, list[Any]] = {}
    top_field_types: dict[str, str] = {}
    service_tag_classes: list[str] = []
    used_owner_names: set[str] = set()
    proto_procs_by_owner: dict[str, dict[str, dict[str, Any]]] = {}
    proto_state_by_owner: dict[str, dict[str, Any]] = {}
    proto_written_by_owner: dict[str, dict[str, list[Any]]] = {}

    top_ts_fn_names: set[str] = set()
    top_regex_consts: dict[str, tuple[str, str]] = {}
    top_set_consts: dict[str, list[Any]] = {}
    for top in root.named_children:
        decl = top.child_by_field_name("declaration") if top.type == "export_statement" else top
        if not decl:
            continue
        if decl.type == "function_declaration":
            nm = _txt(decl.child_by_field_name("name"))
            if nm:
                top_ts_fn_names.add(nm)
        elif decl.type in {"lexical_declaration", "variable_declaration"}:
            for vd in decl.named_children:
                if vd.type != "variable_declarator":
                    continue
                vn = _txt(vd.child_by_field_name("name"))
                vv = _ts_unwrap_casts(vd.child_by_field_name("value"))
                if not vn or not vv:
                    continue
                rx = _ts_extract_regex_literal(vv, top_regex_consts)
                if rx is not None:
                    top_regex_consts[vn] = rx
                sl = _ts_extract_set_literal(vv, top_set_consts)
                if sl is not None:
                    top_set_consts[vn] = sl
                if vv.type in {"arrow_function", "function_expression"} and not _ts_is_service_factory(vv):
                    top_ts_fn_names.add(vn)
                elif vv.type == "call_expression" and _ts_is_effect_fn_call(vv) and not _ts_is_service_factory(vv):
                    top_ts_fn_names.add(vn)

    for top in root.named_children:
        if top.type == "export_statement" and top.child_by_field_name("declaration") is None:
            val_node = _ts_unwrap_casts(top.child_by_field_name("value"))
            if val_node is not None and val_node.type == "call_expression":
                _ts_extract_config_object_handlers(
                    val_node, "default", "<module>", top_procs, top_written, top_ts_fn_names, top_regex_consts
                )
            continue
        decl = top.child_by_field_name("declaration") if top.type == "export_statement" else top
        if not decl:
            continue
        if decl.type == "internal_module":
            ns_name = _txt(decl.child_by_field_name("name"))
            if ns_name:
                _ts_extract_namespace_module(decl, ns_name, file_path, imports, modules, top_regex_consts, top_set_consts)
            continue
        if decl.type == "function_declaration":
            f_name = _txt(decl.child_by_field_name("name"))
            f_body = decl.child_by_field_name("body")
            if f_name and f_body:
                # Extract parameter types for functional DI (e.g., `makeFoo(repo: RepoType)`)
                f_params = decl.child_by_field_name("parameters")
                if f_params:
                    for p in f_params.named_children:
                        pat = p.child_by_field_name("pattern")
                        pname = _txt(pat) if pat else ""
                        tn = _ts_type_name(p.child_by_field_name("type"))
                        if pname and tn:
                            top_field_types[pname] = tn
                top_procs[f_name] = _ts_lower_proc(
                    f_name, "<module>", f_params, f_body, set(), None, top_written, None, top_ts_fn_names - {f_name}, None, top_regex_consts, top_set_consts
                )
                _ts_collect_route_handlers(f_body, top_procs, "<module>", set(), None, top_written)
                _ts_collect_nested_local_procs(f_body, top_procs, f_name, "<module>", set(), None, top_written, top_regex_consts, top_set_consts)
            continue
        if decl.type == "expression_statement":
            _ts_collect_route_handlers(decl, top_procs, "<module>", set(), None, top_written)
            # Unwrap ES5 CommonJS IIFE factory `module.exports = function(...) { ... }` or `(function(...) { ... })()`
            if decl.named_children:
                expr0 = decl.named_children[0]
                iife_body: Node | None = None
                if expr0.type == "assignment_expression":
                    lhs_txt = _txt(expr0.child_by_field_name("left"))
                    rhs0 = _ts_unwrap_casts(expr0.child_by_field_name("right"))
                    if lhs_txt == "module.exports" and rhs0 is not None and rhs0.type in {"function_expression", "arrow_function"}:
                        iife_body = rhs0.child_by_field_name("body")
                elif expr0.type == "call_expression":
                    cfn0 = _ts_unwrap_casts(expr0.child_by_field_name("function"))
                    if cfn0 is not None and cfn0.type in {"function_expression", "arrow_function"}:
                        iife_body = cfn0.child_by_field_name("body")
                if iife_body is not None and iife_body.type == "statement_block":
                    _ts_collect_es5_proto_and_fns(
                        list(iife_body.named_children),
                        proto_procs_by_owner,
                        proto_state_by_owner,
                        proto_written_by_owner,
                        top_procs,
                        top_written,
                        top_ts_fn_names,
                        top_regex_consts,
                        True,
                    )
            continue
        if decl.type in {"lexical_declaration", "variable_declaration"}:
            for vd in decl.named_children:
                if vd.type != "variable_declarator":
                    continue
                v_name = _ts_decl_name_prefix(vd.child_by_field_name("name"))
                v_val = _ts_unwrap_await(vd.child_by_field_name("value"))
                if not v_name or not v_val:
                    continue
                # Object-literal module with methods: `const Workspace = { async new() {}, update: async function() {} }`
                if v_val.type == "object":
                    obj_state: dict[str, Any] = {}
                    obj_procs: dict[str, dict[str, Any]] = {}
                    obj_written: dict[str, list[Any]] = {}
                    for prop in v_val.named_children:
                        if prop.type == "method_definition":
                            pm_name = _txt(prop.child_by_field_name("name"))
                            pm_body = prop.child_by_field_name("body")
                            if pm_name and pm_body:
                                obj_procs[pm_name] = _ts_lower_proc(
                                    pm_name, v_name, prop.child_by_field_name("parameters"), pm_body, set(obj_state.keys()), None, obj_written,
                                    None, None, None, top_regex_consts, top_set_consts,
                                )
                                _ts_collect_nested_local_procs(
                                    pm_body, obj_procs, pm_name, v_name, set(obj_state.keys()), None, obj_written, top_regex_consts, top_set_consts,
                                )
                        elif prop.type == "pair":
                            pk = _txt(prop.child_by_field_name("key")).strip("'\"")
                            pv = _ts_unwrap_casts(prop.child_by_field_name("value"))
                            if pk and pv and pv.type in {"function_expression", "arrow_function", "generator_function"}:
                                pv_body = pv.child_by_field_name("body")
                                if pv_body:
                                    obj_procs[pk] = _ts_lower_proc(
                                        pk, v_name, pv.child_by_field_name("parameters"), pv_body, set(obj_state.keys()), None, obj_written,
                                        None, None, None, top_regex_consts, top_set_consts,
                                    )
                                    _ts_collect_nested_local_procs(
                                        pv_body, obj_procs, pk, v_name, set(obj_state.keys()), None, obj_written, top_regex_consts, top_set_consts,
                                    )
                            elif pk and pv:
                                ok, sval = _ts_scalar(pv)
                                if ok:
                                    obj_state[pk] = sval
                    if obj_procs:
                        modules.append({
                            "version": "behavior-ir-v1",
                            "language": "ts",
                            "file": file_path,
                            "owner": v_name,
                            "initialState": obj_state,
                            "fieldTypes": {},
                            "imports": imports,
                            "writtenProps": obj_written,
                            "procs": obj_procs,
                        })
                    continue
                # Service-factory module (`const make = Effect.gen(... return {...})`, `Layer.effect(...)`, `(opts) => Layer.effect(...)`)
                if v_val.type in {"call_expression", "arrow_function", "function_expression"} and _ts_is_service_factory(v_val):
                    ef = _ts_extract_effect_factory(v_val)
                    if ef:
                        ef_di, ef_procs, ef_state = ef
                        if ef_procs:
                            tag_candidate = service_tag_classes[-1] if service_tag_classes else None
                            use_tag = bool(tag_candidate and tag_candidate not in used_owner_names)
                            owner_name = tag_candidate if use_tag and tag_candidate else v_name
                            if owner_name in used_owner_names:
                                owner_name = f"{owner_name}_{v_name}"
                            used_owner_names.add(owner_name)
                            ef_lowered: dict[str, dict[str, Any]] = {}
                            ef_written: dict[str, list[Any]] = {}
                            ef_state_keys = set(ef_state.keys())
                            ef_proc_names = set(ef_procs.keys())
                            for pname, (pparams, pbody, ppipes) in ef_procs.items():
                                ef_lowered[pname] = _ts_lower_proc(
                                    pname, owner_name, pparams, pbody, ef_state_keys, None, ef_written,
                                    ef_state_keys, ef_proc_names, ppipes, top_regex_consts, top_set_consts,
                                )
                                _ts_collect_nested_local_procs(
                                    pbody, ef_lowered, pname, owner_name, ef_state_keys, None, ef_written, top_regex_consts, top_set_consts,
                                )
                            modules.append({
                                "version": "behavior-ir-v1",
                                "language": "ts",
                                "file": file_path,
                                "owner": owner_name,
                                "initialState": ef_state,
                                "fieldTypes": ef_di,
                                "imports": imports,
                                "writtenProps": ef_written,
                                "procs": ef_lowered,
                            })
                        elif ef_di:
                            top_field_types.update(ef_di)
                    continue
                # Regular `Effect.fn("...")(function* (...) { ... }, ...pipes)` top-level procedure (NOT a service factory)
                if v_val.type == "call_expression":
                    ef_proc = _ts_extract_effect_fn_with_pipes(v_val) if _ts_is_effect_fn_call(v_val) else None
                    if ef_proc:
                        pparams, pbody, ppipes = ef_proc
                        top_procs[v_name] = _ts_lower_proc(
                            v_name, "<module>", pparams, pbody, set(), None, top_written, None, top_ts_fn_names - {v_name}, ppipes, top_regex_consts, top_set_consts
                        )
                        _ts_collect_nested_local_procs(pbody, top_procs, v_name, "<module>", set(), None, top_written, top_regex_consts, top_set_consts)
                        continue
                    _, v_stages = _ts_split_fluent_chain(v_val)
                    if v_stages:
                        cand_proc = _ts_lower_proc(
                            v_name, "<module>", None, v_val, set(), None, top_written, None, top_ts_fn_names - {v_name}, None, top_regex_consts, top_set_consts
                        )
                        if any(
                            n.get("kind") in {"call_external", "call_internal", "branch"}
                            for n in cand_proc["nodes"].values()
                        ):
                            top_procs[v_name] = cand_proc
                    else:
                        found_cfg = _ts_extract_config_object_handlers(
                            v_val, v_name, "<module>", top_procs, top_written, top_ts_fn_names, top_regex_consts
                        )
                        if not found_cfg and v_name not in top_procs:
                            top_cb = _ts_find_call_callback_arg(v_val)
                            if top_cb is not None:
                                top_cb_body = top_cb.child_by_field_name("body")
                                if top_cb_body is not None and top_cb_body.type == "statement_block":
                                    top_procs[v_name] = _ts_lower_proc(
                                        v_name, "<module>", top_cb.child_by_field_name("parameters"), top_cb_body,
                                        set(), None, top_written, None, top_ts_fn_names - {v_name}, None, top_regex_consts, top_set_consts,
                                    )
                                    _ts_collect_nested_local_procs(
                                        top_cb_body, top_procs, v_name, "<module>", set(), None, top_written, top_regex_consts, top_set_consts,
                                    )
                    continue
                if v_val.type in {"arrow_function", "function_expression"}:
                    v_body = v_val.child_by_field_name("body")
                    if v_body:
                        top_procs[v_name] = _ts_lower_proc(
                            v_name, "<module>", v_val.child_by_field_name("parameters"), v_body, set(), None, top_written, None, top_ts_fn_names - {v_name}, None, top_regex_consts, top_set_consts
                        )
                        _ts_collect_route_handlers(v_body, top_procs, "<module>", set(), None, top_written)
                        _ts_collect_nested_local_procs(v_body, top_procs, v_name, "<module>", set(), None, top_written, top_regex_consts, top_set_consts)
            continue
        if decl.type != "class_declaration":
            continue
        cls_name = _txt(decl.child_by_field_name("name"))
        body = decl.child_by_field_name("body")
        if not cls_name or not body:
            continue
        # Track empty DI service tag classes (e.g. `class FooService extends Context.Service<...>()(...) {}`)
        if not any(m.type == "method_definition" for m in body.named_children):
            decl_txt = _txt(decl)
            if "TaggedError" not in decl_txt and not cls_name.endswith("Error"):
                service_tag_classes.append(cls_name)
            continue
        initial_state: dict[str, Any] = {}
        field_types: dict[str, str] = {}
        written_props: dict[str, list[Any]] = {}
        methods: list[Node] = []
        for member in body.named_children:
            if member.type == "public_field_definition":
                fname = _txt(member.child_by_field_name("name"))
                ok, val = _ts_scalar(member.child_by_field_name("value"))
                if fname and ok:
                    initial_state[fname] = val
                tn = _ts_type_name(member.child_by_field_name("type"))
                if fname and tn:
                    field_types[fname] = tn
            elif member.type == "method_definition":
                m_name = _txt(member.child_by_field_name("name"))
                if m_name == "constructor":
                    ctor_param_types: dict[str, str] = {}
                    c_params = member.child_by_field_name("parameters")
                    if c_params:
                        for p in c_params.named_children:
                            pat = p.child_by_field_name("pattern")
                            pname = _txt(pat) if pat else ""
                            tn = _ts_type_name(p.child_by_field_name("type"))
                            if pname and tn:
                                ctor_param_types[pname] = tn
                                has_mod = any(c.type == "accessibility_modifier" for c in p.named_children) or "readonly" in _txt(p)
                                if has_mod:
                                    field_types[pname] = tn
                    c_body = member.child_by_field_name("body")
                    if c_body:
                        for st in c_body.named_children:
                            if st.type == "expression_statement" and st.named_children:
                                ex = st.named_children[0]
                                if ex.type == "assignment_expression":
                                    chain = _ts_member_chain(ex.child_by_field_name("left"))
                                    rhs = ex.child_by_field_name("right")
                                    ok, val = _ts_scalar(rhs)
                                    if chain and chain[0] == "this" and len(chain) == 2:
                                        if ok:
                                            initial_state[chain[1]] = val
                                        elif rhs and rhs.type == "identifier" and _txt(rhs) in ctor_param_types:
                                            field_types[chain[1]] = ctor_param_types[_txt(rhs)]
                else:
                    methods.append(member)
        # Collect single-return receiver helper methods like `getClient(tx?) { return tx ?? this.prisma; }`
        receiver_helpers: dict[str, str] = {}
        for m in methods:
            m_name = _txt(m.child_by_field_name("name"))
            m_body = m.child_by_field_name("body")
            if m_name and m_body and len(m_body.named_children) == 1:
                only = m_body.named_children[0]
                if only.type == "return_statement" and only.named_children:
                    tgt = _ts_alias_target(only.named_children[0], {}, {})
                    if tgt:
                        receiver_helpers[m_name] = tgt

        state_fields = set(initial_state.keys())
        procs: dict[str, dict[str, Any]] = {}
        for m in methods:
            m_name = _txt(m.child_by_field_name("name"))
            m_body = m.child_by_field_name("body")
            if not m_body:
                continue
            procs[m_name] = _ts_lower_proc(
                m_name, cls_name, m.child_by_field_name("parameters"), m_body, state_fields, receiver_helpers, written_props, None, None, None, top_regex_consts, top_set_consts
            )
            _ts_collect_route_handlers(m_body, procs, cls_name, state_fields, receiver_helpers, written_props)
            _ts_collect_nested_local_procs(m_body, procs, m_name, cls_name, state_fields, receiver_helpers, written_props, top_regex_consts, top_set_consts)
        modules.append({
            "version": "behavior-ir-v1",
            "language": "ts",
            "file": file_path,
            "owner": cls_name,
            "initialState": initial_state,
            "fieldTypes": field_types,
            "imports": imports,
            "writtenProps": written_props,
            "procs": procs,
        })
    # Also collect top-level ES5 prototype/static assignments (`Foo.prototype.m = function() {}`, `Foo.m = function() {}`)
    _ts_collect_es5_proto_and_fns(
        list(root.named_children),
        proto_procs_by_owner,
        proto_state_by_owner,
        proto_written_by_owner,
        top_procs,
        top_written,
        top_ts_fn_names,
        top_regex_consts,
        False,
    )
    existing_owners = {m["owner"] for m in modules}
    for p_owner, p_procs in proto_procs_by_owner.items():
        if not p_procs:
            continue
        if p_owner in existing_owners:
            for m in modules:
                if m["owner"] == p_owner:
                    for k, v in p_procs.items():
                        m["procs"].setdefault(k, v)
                    break
        else:
            modules.append({
                "version": "behavior-ir-v1",
                "language": "ts",
                "file": file_path,
                "owner": p_owner,
                "initialState": proto_state_by_owner.get(p_owner, {}),
                "fieldTypes": {},
                "imports": imports,
                "writtenProps": proto_written_by_owner.get(p_owner, {}),
                "procs": p_procs,
            })
    if not modules and not top_procs:
        has_top_exec = any(
            ch.type in {
                "expression_statement", "if_statement", "for_statement", "for_in_statement",
                "while_statement", "try_statement", "switch_statement",
            }
            or (ch.type in {"lexical_declaration", "variable_declaration"} and "await " in _txt(ch))
            for ch in root.named_children
        )
        if has_top_exec:
            init_proc = _ts_lower_proc(
                "__module_init__", "<module>", None, root, set(), None, top_written,
                None, top_ts_fn_names, None, top_regex_consts, top_set_consts,
            )
            if any(n.get("kind") in {"call_external", "branch"} for n in init_proc["nodes"].values()):
                top_procs["__module_init__"] = init_proc
    if top_procs:
        modules.append({
            "version": "behavior-ir-v1",
            "language": "ts",
            "file": file_path,
            "owner": "<module>",
            "initialState": {},
            "fieldTypes": top_field_types,
            "imports": imports,
            "writtenProps": top_written,
            "procs": top_procs,
        })
    return modules


_CLIENT_TIMEOUT_CONFIG_RE = re.compile(
    r"(?:http\.Client\s*\{[^}]*\bTimeout\s*:|axios\.create\s*\([^)]*\btimeout\s*:|got\.extend\s*\([^)]*\btimeout\s*:|(?:httpx\.(?:Async)?Client|aiohttp\.ClientSession)\s*\([^)]*\btimeout\s*=)",
    re.DOTALL,
)


def extract_behavior_ir(file_path: str, source: str) -> list[dict[str, Any]]:
    if file_path.endswith(".py"):
        mods = extract_python_ir(file_path, source)
    elif file_path.endswith(".go"):
        mods = extract_go_ir(file_path, source)
    elif file_path.endswith((".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")):
        mods = extract_ts_ir(file_path, source)
    else:
        return []
    if mods and _CLIENT_TIMEOUT_CONFIG_RE.search(source):
        for m in mods:
            m["hasClientTimeout"] = True
    return mods


_LANG_EXT_MAP: dict[str, str] = {
    "py": ".py",
    "python": ".py",
    "go": ".go",
    "ts": ".ts",
    "typescript": ".ts",
    "tsx": ".tsx",
    "js": ".js",
    "javascript": ".js",
    "jsx": ".jsx",
}


BEHAVIOR_IR_USAGE = """Usage:
  wingbox behavior-ir --worker               Persistent stdin/stdout NDJSON JSON-RPC worker
  wingbox behavior-ir --stdin                Read JSON {path: source} from stdin -> JSON modules
  wingbox behavior-ir [FILE ...] [--format json]
                                             Extract BehaviorIR from FILEs (or stdin JSON if no FILE)
"""


def _collect_ts_targets(req: dict[str, Any]) -> tuple[list[tuple[str, str]] | None, str | None]:
    files = req.get("files")
    if isinstance(files, dict):
        items = [(p, s) for p, s in sorted(files.items()) if isinstance(p, str) and isinstance(s, str)]
        return items, None
    source = req.get("source")
    if isinstance(source, str):
        path = req.get("path")
        if not isinstance(path, str) or not path:
            lang = str(req.get("language", "ts")).lower()
            ext = _LANG_EXT_MAP.get(lang, ".ts")
            path = f"<source>{ext}"
        return [(path, source)], None
    return None, "requires string 'source' or dict 'files'"


def handle_ndjson_request(req: dict[str, Any]) -> dict[str, Any]:
    """Handle one structured --worker / --serve-ndjson RPC request using warm in-memory parsers."""
    t0 = time.perf_counter()
    req_id = str(req.get("id", ""))
    action = req.get("action")
    try:
        if action in {"ping", "shutdown"}:
            return {
                "id": req_id,
                "ok": True,
                "version": "behavior-ir-v1",
                "pid": os.getpid(),
                "bin": os.path.realpath(os.environ.get("WINGBOX_DAEMON_BIN") or sys.argv[0]),
                "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 3),
            }
        if action == "cli":
            from . import daemon

            return daemon.handle_cli_request(req, req_id, t0)
        if action in {"extract_source", "extract"}:
            source = req.get("source")
            if not isinstance(source, str):
                return {
                    "id": req_id,
                    "ok": False,
                    "version": "behavior-ir-v1",
                    "error": f"{action} requires string 'source'",
                    "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 3),
                }
            path = req.get("path")
            if not isinstance(path, str) or not path:
                lang = str(req.get("language", "ts")).lower()
                ext = _LANG_EXT_MAP.get(lang, ".ts")
                path = f"<source>{ext}"
            modules = extract_behavior_ir(path, source)
            return {
                "id": req_id,
                "ok": True,
                "version": "behavior-ir-v1",
                "modules": modules,
                "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 3),
            }
        if action in {"extract_files", "extract_batch"}:
            files = req.get("files")
            modules: list[dict[str, Any]] = []
            if isinstance(files, dict):
                for path, src in sorted(files.items()):
                    if isinstance(path, str) and isinstance(src, str):
                        modules.extend(extract_behavior_ir(path, src))
            elif isinstance(files, list):
                for item in files:
                    if isinstance(item, dict):
                        p = item.get("path")
                        s = item.get("source")
                        if isinstance(p, str) and isinstance(s, str):
                            modules.extend(extract_behavior_ir(p, s))
                    elif isinstance(item, str):
                        p_obj = pathlib.Path(item)
                        modules.extend(extract_behavior_ir(item, p_obj.read_text(encoding="utf-8")))
            else:
                return {
                    "id": req_id,
                    "ok": False,
                    "version": "behavior-ir-v1",
                    "error": f"{action} requires 'files' as dict or list",
                    "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 3),
                }
            return {
                "id": req_id,
                "ok": True,
                "version": "behavior-ir-v1",
                "modules": modules,
                "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 3),
            }
        if action == "mutate":
            targets, err = _collect_ts_targets(req)
            if err or targets is None:
                return {
                    "id": req_id,
                    "ok": False,
                    "version": "behavior-ir-v1",
                    "error": f"mutate {err}",
                    "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 3),
                }
            from .mutations import extract_mutation_edges

            direct = bool(req.get("direct", False))
            edges: list[dict[str, Any]] = []
            for p, s in targets:
                edges.extend(extract_mutation_edges(p, s, direct=direct))
            return {
                "id": req_id,
                "ok": True,
                "version": "behavior-ir-v1",
                "edges": edges,
                "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 3),
            }
        if action == "state_merkle":
            targets, err = _collect_ts_targets(req)
            if err or targets is None:
                return {
                    "id": req_id,
                    "ok": False,
                    "version": "behavior-ir-v1",
                    "error": f"state_merkle {err}",
                    "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 3),
                }
            from .state_merkle import extract_state_merkle

            parts: list[dict[str, Any]] = []
            for p, s in targets:
                parts.extend(extract_state_merkle(p, s))
            return {
                "id": req_id,
                "ok": True,
                "version": "behavior-ir-v1",
                "parts": parts,
                "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 3),
            }
        return {
            "id": req_id,
            "ok": False,
            "version": "behavior-ir-v1",
            "error": f"unknown action: {action!r}",
            "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 3),
        }
    except Exception as exc:
        return {
            "id": req_id,
            "ok": False,
            "version": "behavior-ir-v1",
            "error": f"{type(exc).__name__}: {exc}",
            "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 3),
        }


def _install_clean_signal_handlers() -> tuple[Any, Any]:
    if threading.current_thread() is not threading.main_thread():
        return None, None

    def _handle_stop(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt()

    prev_term = None
    prev_int = None
    try:
        prev_term = signal.signal(signal.SIGTERM, _handle_stop)
    except (ValueError, OSError, AttributeError):
        pass
    try:
        prev_int = signal.signal(signal.SIGINT, _handle_stop)
    except (ValueError, OSError, AttributeError):
        pass
    return prev_term, prev_int


def _restore_signal_handlers(prev_term: Any, prev_int: Any) -> None:
    if prev_term is not None:
        try:
            signal.signal(signal.SIGTERM, prev_term)
        except (ValueError, OSError, AttributeError):
            pass
    if prev_int is not None:
        try:
            signal.signal(signal.SIGINT, prev_int)
        except (ValueError, OSError, AttributeError):
            pass


def serve_ndjson_rpc(in_stream: Any = None, out_stream: Any = None) -> int:
    """Persistent --worker / --serve-ndjson RPC loop with request-ID multiplexing and clean shutdown."""
    src = sys.stdin if in_stream is None else in_stream
    dst = sys.stdout if out_stream is None else out_stream
    prev_term, prev_int = _install_clean_signal_handlers() if in_stream is None else (None, None)
    try:
        while True:
            raw_line = src.readline()
            if not raw_line:
                break
            stripped = raw_line.strip()
            if not stripped:
                continue
            t0 = time.perf_counter()
            should_shutdown = False
            try:
                req = json.loads(stripped)
            except Exception as exc:
                resp: dict[str, Any] = {
                    "id": "",
                    "ok": False,
                    "version": "behavior-ir-v1",
                    "error": f"JSONDecodeError: {exc}",
                    "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 3),
                }
            else:
                if not isinstance(req, dict):
                    resp = {
                        "id": "",
                        "ok": False,
                        "version": "behavior-ir-v1",
                        "error": "request must be a JSON object",
                        "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 3),
                    }
                else:
                    should_shutdown = req.get("action") == "shutdown"
                    resp = handle_ndjson_request(req)
            dst.write(json.dumps(resp, separators=(",", ":")) + "\n")
            dst.flush()
            if should_shutdown:
                break
    except (BrokenPipeError, KeyboardInterrupt):
        return 0
    finally:
        _restore_signal_handlers(prev_term, prev_int)
    return 0


def _serve_ndjson() -> int:
    """Persistent legacy NDJSON extraction server: reads one JSON object per line, flushes one response line."""
    prev_term, prev_int = _install_clean_signal_handlers()
    try:
        while True:
            raw_line = sys.stdin.readline()
            if not raw_line:
                break
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                payload = json.loads(stripped)
                if not isinstance(payload, dict):
                    raise ValueError("expected JSON object mapping file paths to source strings")
                out: list[dict[str, Any]] = []
                for path, src in sorted(payload.items()):
                    out.extend(extract_behavior_ir(path, src))
                resp: dict[str, Any] = {"version": "behavior-ir-v1", "modules": out}
            except Exception as exc:
                resp = {"version": "behavior-ir-v1", "error": str(exc), "modules": []}
            sys.stdout.write(json.dumps(resp, separators=(",", ":")) + "\n")
            sys.stdout.flush()
    except (BrokenPipeError, KeyboardInterrupt):
        return 0
    finally:
        _restore_signal_handlers(prev_term, prev_int)
    return 0


def main(argv: list[str] | None = None, cwd: str | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if any(a in ("-h", "--help", "help") for a in args):
        sys.stdout.write(BEHAVIOR_IR_USAGE)
        return 0
    if "--worker" in args or "--serve-ndjson" in args:
        return serve_ndjson_rpc()
    if "--server" in args:
        return _serve_ndjson()

    use_stdin = False
    fmt = "json"
    file_args: list[str] = []
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok in ("--stdin", "-"):
            use_stdin = True
            idx += 1
            continue
        if tok == "--json":
            fmt = "json"
            idx += 1
            continue
        if tok == "--format":
            if idx + 1 >= len(args):
                sys.stderr.write("[wingbox behavior-ir] ERROR: --format requires a value (json)\n")
                return 2
            fmt = args[idx + 1]
            idx += 2
            continue
        if tok.startswith("--format="):
            fmt = tok.split("=", 1)[1]
            idx += 1
            continue
        if tok.startswith("-"):
            sys.stderr.write(f"[wingbox behavior-ir] ERROR: unknown option {tok!r}\n")
            return 2
        file_args.append(tok)
        idx += 1

    if fmt != "json":
        sys.stderr.write(f"[wingbox behavior-ir] ERROR: unsupported format {fmt!r} (expected 'json')\n")
        return 2

    out: list[dict[str, Any]] = []
    if use_stdin or not file_args:
        raw = sys.stdin.read()
        try:
            payload = json.loads(raw)
        except Exception as exc:
            sys.stderr.write(f"[wingbox behavior-ir] ERROR: invalid JSON on stdin: {exc}\n")
            return 2
        if not isinstance(payload, dict):
            sys.stderr.write("[wingbox behavior-ir] ERROR: expected JSON object mapping file paths to source strings\n")
            return 2
        for path, src in sorted(payload.items()):
            if isinstance(path, str) and isinstance(src, str):
                out.extend(extract_behavior_ir(path, src))
    else:
        base = cwd or os.getcwd()
        for raw_path in file_args:
            resolved = pathlib.Path(raw_path)
            if not resolved.is_absolute():
                resolved = pathlib.Path(base) / resolved
            if not resolved.is_file():
                sys.stderr.write(f"[wingbox behavior-ir] ERROR: file not found: {raw_path}\n")
                return 2
            src = resolved.read_text(encoding="utf-8")
            out.extend(extract_behavior_ir(raw_path, src))

    sys.stdout.write(json.dumps({"version": "behavior-ir-v1", "modules": out}, separators=(",", ":")))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
