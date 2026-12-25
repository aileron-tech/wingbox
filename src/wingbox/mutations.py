"""Static memory access and local call summaries. Class cells describe a receiver type."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass

from tree_sitter import Node

from ._ts_syntax import flow, name, nodes, parse_ts_root, scopes, text
from .state_merkle import local_parts

_MUTATORS = frozenset(
    "push pop shift unshift splice sort reverse fill copyWithin set add delete clear".split()
)
Edge = tuple[int, str, str, str]


def _path(n: Node | None) -> str:
    pieces = []
    while n is not None:
        if n.type in {"this", "identifier"}:
            return text(n) + "".join(reversed(pieces))
        if n.type in {"parenthesized_expression", "non_null_expression", "as_expression"} and n.named_children:
            n = n.named_children[0]
            continue
        if n.type == "member_expression":
            pieces.append("." + text(n.child_by_field_name("property")))
        elif n.type == "subscript_expression":
            key = n.child_by_field_name("index")
            pieces.append("." + text(key).strip("'\"") if key and key.type in {"string", "number"} else "[*]")
        else:
            break
        n = n.child_by_field_name("object")
    return ""


def _class(scope: Node, path: str) -> str:
    parent = scope.parent
    if parent and parent.type == "class_body" and parent.parent:
        cls = parent.parent
        return f"{path}:{cls.start_point.row + 1}:{cls.start_point.column + 1}#{text(cls.child_by_field_name('name'))}"
    return path + "#module"


def _inputs(expr: Node | None) -> Iterator[str]:
    pending = [expr] if expr is not None else []
    while pending:
        node = pending.pop()
        if node.type in {"function_expression", "arrow_function", "class", "method_definition"}:
            continue
        value = _path(node)
        if value:
            yield value
            if node.type == "subscript_expression" and (index := node.child_by_field_name("index")):
                pending.append(index)
            continue
        callee = node.child_by_field_name("function") if node.type == "call_expression" else None
        pending.extend(part for part in reversed(node.named_children) if part != callee)


def _guards(n: Node, scope: Node) -> Iterator[str]:
    while n.parent and n != scope:
        child, n = n, n.parent
        condition = n.child_by_field_name("condition")
        if condition and condition != child:
            yield from _inputs(condition)
        if n.type == "binary_expression" and text(
            n.child_by_field_name("operator")
        ) in {"&&", "||", "??"}:
            if child == n.child_by_field_name("right"):
                yield from _inputs(n.child_by_field_name("left"))


@dataclass(frozen=True)
class Invocation:
    line: int
    caller: str
    callee: str
    args: tuple[str, ...]
    guards: tuple[str, ...]
    result: str
    node_id: int
    column: int
    callback: bool


def _in_callback(node: Node, scope: Node) -> bool:
    while node != scope and node.parent:
        node = node.parent
        if node.type in {"arrow_function", "function_expression"}:
            return True
    return False


def _writes(node: Node) -> tuple[Node | None, Node | None, bool]:
    if node.type in {"assignment_expression", "augmented_assignment_expression"}:
        return (
            node.child_by_field_name("left"),
            node.child_by_field_name("right"),
            node.type.startswith("augmented"),
        )
    if node.type == "variable_declarator":
        return (
            node.child_by_field_name("name"),
            node.child_by_field_name("value"),
            False,
        )
    if node.type == "update_expression":
        return node.child_by_field_name("argument"), None, True
    if node.type == "unary_expression" and text(node.children[0]) == "delete":
        return node.child_by_field_name("argument"), None, False
    if node.type == "call_expression":
        fn = node.child_by_field_name("function")
        args = node.child_by_field_name("arguments")
        if fn and name(node) in _MUTATORS:
            return fn.child_by_field_name("object"), args, True
        if _path(fn) == "Object.assign" and args and args.named_children:
            return args.named_children[0], args, True
    return None, None, False


def direct_edges(root: Node) -> list[Edge]:
    """Module-local endpoints, qualified by the containing file at query time."""

    def anchor(n: Node) -> str:
        n_name = text(n.child_by_field_name("name")) or "<module>"
        return f":{n.start_point.row + 1}:{n.start_point.column + 1}#{n_name}"

    edges = list(dict.fromkeys(memory_edges("", [(n, anchor(n)) for n in scopes(root)], direct=True)))
    if edges:
        edges.extend(local_parts(root))
    elif any(c.type == "export_statement" for c in root.named_children):
        edges.extend(
            part
            for part in local_parts(root)
            if part[3] in {"export-type", "export-value", "export-both", "local-value", "local-type"}
        )
    return edges


def memory_edges(path: str, methods: list[tuple[Node, str]], *, direct: bool = False) -> Iterator[Edge]:
    owners: dict[tuple[str, str], list[str]] = defaultdict(list)
    params: dict[str, list[str]] = {}
    calls: list[Invocation] = []
    conditions: dict[int, set[str]] = defaultdict(set)
    observed: set[str] = set()
    effects: dict[str, set[tuple[str, str]]] = defaultdict(set)
    globals_: set[str] = set()
    for scope, anchor in methods:
        owners[_class(scope, path), text(scope.child_by_field_name("name"))].append(
            anchor
        )
        formals = scope.child_by_field_name("parameters")
        params[anchor] = (
            [text(p.child_by_field_name("pattern")) for p in formals.named_children]
            if formals
            else []
        )
        if scope.type == "program":
            globals_.update(
                text(n.child_by_field_name("name"))
                for n in nodes(scope)
                if n.type == "variable_declarator"
                and n.parent
                and n.parent.parent == scope
            )
    for scope, anchor in methods:
        cls = _class(scope, path)
        body = list(nodes(scope))
        locals_ = set(params[anchor])
        locals_.update(
            text(n.child_by_field_name("name"))
            for n in body
            if n.type == "variable_declarator"
        )
        aliases: dict[str, list[tuple[Node, str]]] = defaultdict(list)

        def resolve(value: str, at: Node, dereference: bool = True) -> str:
            base = value.split(".")[0].split("[")[0]
            if not base:
                return ""
            if dereference or value != base:
                for block, target in reversed(aliases[base]):
                    if block.start_byte <= at.start_byte < block.end_byte:
                        return target + value[len(base) :]
            prefix = cls if base == "this" else anchor
            if base in globals_ and (base not in locals_ or scope.type == "program"):
                prefix = path + "#module"
            return prefix + "::" + value

        incoming = flow(scope)
        # Repeated prefixes of an else-if ladder describe the same direct edges.
        # With aliases the same condition can bind differently at another site.
        emitted: dict[tuple[Node, str, str], str] = {}

        def control(n: Node, destination: str, action: str) -> Iterator[Edge]:
            previous = ""
            arms = incoming(n)
            reuse = direct and not any(aliases.values())
            if reuse:
                for i in range(len(arms) - 1, -1, -1):
                    if arms[i] in emitted:
                        previous = emitted[arms[i]]
                        arms = arms[i + 1 :]
                        break
            for condition, kind, token in arms:
                line = condition.start_point.row + 1
                branch = f"{anchor}>{line}:{condition.start_point.column + 1}"
                arm = branch + "/" + kind + token
                if branch not in observed:
                    for part in nodes(condition):
                        if part.type == "call_expression":
                            conditions[part.id].add(branch)
                    observed.add(branch)
                for field in _inputs(condition):
                    yield line, resolve(field, n), branch, "branch-input"
                if previous:
                    yield line, previous, branch, "controls-branch"
                yield line, branch, arm, "branch-" + kind
                if reuse:
                    emitted[condition, kind, token] = arm
                previous = arm
            if previous:
                yield n.start_point.row + 1, previous, destination, action

        for n in body:
            line = n.start_point.row + 1
            if n.type in {"return_statement", "throw_statement"}:
                terminal = (
                    f"{anchor}>{line}:{n.start_point.column + 1}#"
                    + n.type.split("_")[0]
                )
                yield from control(n, terminal, "controls-return")
                for read in _inputs(n):
                    yield line, resolve(read, n), terminal, "return-input"
            if n.type == "call_expression":
                fn = _path(n.child_by_field_name("function"))
                args = n.child_by_field_name("arguments")
                if fn:
                    site = f"{anchor}>{line}:{n.start_point.column + 1}#{fn}"
                    yield from control(n, site, "controls-call")
                    for read in _inputs(args):
                        yield line, resolve(read, n), site, "effect-input"
                target = owners.get(
                    (cls if fn.startswith("this.") else path + "#module", name(n)), []
                )
                if fn in {name(n), "this." + name(n)} and len(target) == 1 and args:
                    expression = (
                        n.parent
                        if n.parent and n.parent.type == "await_expression"
                        else n
                    )
                    binding = expression.parent
                    result = ""
                    if binding and binding.type in {
                        "variable_declarator",
                        "assignment_expression",
                    }:
                        lhs, rhs, _ = _writes(binding)
                        if rhs == expression:
                            result = resolve(_path(lhs), binding, False)
                    calls.append(
                        Invocation(
                            line,
                            anchor,
                            target[0],
                            tuple(resolve(_path(a), n) for a in args.named_children),
                            tuple(resolve(g, n) for g in _guards(n, scope)),
                            result,
                            n.id,
                            n.start_point.column + 1,
                            _in_callback(n, scope),
                        )
                    )
                    yield line, anchor, target[0], "invokes"
                    # A resolved this.set() need not be a collection update.
                    continue
            if (
                n.type in {"member_expression", "subscript_expression", "identifier"}
                and n.parent
            ):
                parent = n.parent
                if parent.type in {
                    "member_expression",
                    "subscript_expression",
                } and n == parent.child_by_field_name("object"):
                    continue
                if n in (
                    parent.child_by_field_name("name"),
                    parent.child_by_field_name("function"),
                    parent.child_by_field_name("pattern"),
                    parent.child_by_field_name("left")
                    if parent.type == "assignment_expression"
                    else None,
                    parent.child_by_field_name("key"),
                ):
                    continue
                if n.type == "identifier" and text(n) not in locals_ | globals_:
                    continue
                if value := resolve(_path(n), n):
                    effects[anchor].add(("reads", value))
                    yield line, anchor, value, "reads"
            lhs, rhs, prior = _writes(n)
            raw = _path(lhs)
            if not lhs or not raw:
                continue
            cell = resolve(raw, n, n.type == "call_expression")
            kind = "may-mutate" if "[*]" in cell else "mutates"
            if n.type == "variable_declarator":
                kind = "initializes"
            else:
                effects[anchor].add((kind, cell))
            yield line, anchor, cell, kind
            yield from control(n, cell, "controls-write")
            if prior:
                effects[anchor].add(("reads", cell))
                yield line, anchor, cell, "reads"
            for value in _inputs(rhs):
                yield line, cell, resolve(value, n), "value-from"
            for value in _guards(n, scope):
                yield line, cell, resolve(value, n), "guarded-by"
            if lhs.type == "subscript_expression":
                for value in _inputs(lhs.child_by_field_name("index")):
                    yield line, cell, resolve(value, n), "indexed-by"
            if (
                n.type == "variable_declarator"
                and n.parent
                and n.parent.parent
                and _path(rhs)
            ):
                if text(n.parent.children[0]) == "const":
                    target = resolve(_path(rhs), n)
                    aliases[raw].append((n.parent.parent, target))
                    yield line, cell, target, "alias-of"

    if direct:
        for call in calls:
            site = f"{call.caller}>{call.line}:{call.column}"
            yield call.line, site, call.callee, "call-target"
            for index, (formal, actual) in enumerate(zip(params[call.callee], call.args)):
                if formal and actual:
                    yield call.line, site + f"/{index}", actual, "argument"
                    yield call.line, site + f"/{index}", call.callee + "::" + formal, "parameter"
            for condition in sorted(conditions.get(call.node_id, ())):
                yield call.line, site, condition, "predicate"
            if call.result:
                yield call.line, site, call.result, "call-result"
            for guard in call.guards:
                yield call.line, site, guard, "call-guard"
        return

    # Project formal writes onto the caller's actual object. Cycles stop
    # at the first repeated method. No equation equates distinct receivers.
    outgoing: dict[str, list[Invocation]] = defaultdict(list)
    for call in calls:
        outgoing[call.caller].append(call)

    cell_set = set[tuple[str, str]]
    closed: dict[str, cell_set] = {}
    cycles: dict[frozenset[str], Edge] = {}

    def project(call: Invocation, touched: cell_set) -> cell_set:
        target = call.callee
        result: cell_set = set()
        for kind, cell in touched:
            if not cell.startswith(target + "::"):
                result.add((kind, cell))
                continue
            for formal, actual in zip(params[target], call.args):
                prefix = target + "::" + formal
                if actual and formal and cell.startswith((prefix + ".", prefix + "[")):
                    result.add((kind, actual + cell[len(prefix) :]))
        return result

    def through(first: Invocation) -> cell_set:
        # Cache the callee before substituting arguments. Never share a cycle cut.
        active = {first.caller: 0}
        stack: list[tuple[Invocation, Iterator[Invocation], cell_set]] = []
        pending: Invocation | None = first
        cut = 0
        result: cell_set = set()
        while pending or stack:
            if pending:
                call = pending
                target = call.callee
                if target in active:
                    begin = active[target]
                    loop = [frame[0] for frame in stack[begin:]] + [call]
                    if not any(step.callback for step in loop):
                        names = [step.caller for step in loop] + [target]
                        cycles.setdefault(
                            frozenset(names),
                            (
                                call.line,
                                call.caller,
                                " -> ".join(n.rsplit("#", 1)[-1] for n in names),
                                "recursion",
                            ),
                        )
                    cut = len(stack)
                elif target in closed:
                    result.update(project(call, closed[target]))
                else:
                    active[target] = len(stack) + 1
                    result = set(effects[target])
                    stack.append((call, iter(outgoing[target]), result))
            if stack:
                call, children, touched = stack[-1]
                pending = next(children, None)
                if pending:
                    continue
                if len(stack) > cut:
                    closed[call.callee] = touched
                stack.pop()
                del active[call.callee]
                cut = min(len(stack), cut)
                result = stack[-1][2] if stack else set()
                result.update(project(call, touched))
            else:
                pending = None
        return result

    for call in calls:
        for kind, cell in sorted(through(call)):
            yield call.line, call.caller, cell, kind + "-via"
            if kind == "reads":
                for condition in sorted(conditions.get(call.node_id, ())):
                    yield call.line, cell, condition, "branch-input"
            if kind == "reads" and call.result:
                yield call.line, call.result, cell, "value-from"
            if kind in {"mutates", "may-mutate"}:
                for guard in call.guards:
                    yield call.line, cell, guard, "guarded-by"
    yield from cycles.values()


def extract_mutation_edges(path: str, source: str, *, direct: bool = False) -> list[dict[str, object]]:
    """Extract static memory mutation/read/branch edges for a TS/JS source buffer."""
    root = parse_ts_root(path, source)
    if direct:
        raw = direct_edges(root)
    else:
        methods = [
            (
                scope,
                f"{path}:{scope.start_point.row + 1}:{scope.start_point.column + 1}#"
                + (text(scope.child_by_field_name("name")) or "<module>"),
            )
            for scope in scopes(root)
        ]
        raw = list(dict.fromkeys(memory_edges(path, methods, direct=False)))
    return [
        {"file": path, "line": line, "source": src, "target": tgt, "kind": kind}
        for line, src, tgt, kind in raw
    ]
