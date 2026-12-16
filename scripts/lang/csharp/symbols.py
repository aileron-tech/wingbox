"""C# symbol table of one file: alias/static `using` bindings and use sites.

A use site is a type reference (`IIdentityService`, `Demo.Domain.Money`, `LookupDto.Mapping`),
a static/member chain rooted at a type (`Clock.Now()`, `Demo.Shared.Clock.Now()`, `Status.Active`),
an instance method call (`_identityService.GetUserNameAsync(id)`, `_svc?.IsInRoleAsync(...)`),
an extension method call (`builder.AddApplicationServices()`, `result.ToApplicationResult()`),
or an implicit `this` method call inside a class.

Parameters, local variables, type parameters and declaration names are not bare type uses;
fields, properties, primary constructor parameters, method parameters, local declarations,
`new T()`, `Mock<T>`, and `this` supply receiver types for method calls.

The tree walk is iterative so deeply nested expressions never overflow Python's call stack.
"""
from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tree_sitter import Node

from ..interface import BindingPayload, UsePayload

Segment = tuple[str, int, int]
TypePath = tuple[str, ...]

_TYPE_DECLARATIONS = frozenset({
    "class_declaration",
    "interface_declaration",
    "struct_declaration",
    "record_declaration",
    "record_struct_declaration",
    "enum_declaration",
    "delegate_declaration",
})
_FUNCTION_LIKE = frozenset({
    "method_declaration",
    "constructor_declaration",
    "destructor_declaration",
    "operator_declaration",
    "conversion_operator_declaration",
    "accessor_declaration",
    "local_function_statement",
    "lambda_expression",
    "anonymous_method_expression",
})
_DECLARATION_NAME_PARENTS = frozenset({
    *_TYPE_DECLARATIONS,
    "method_declaration",
    "local_function_statement",
    "constructor_declaration",
    "destructor_declaration",
    "operator_declaration",
    "conversion_operator_declaration",
    "property_declaration",
    "event_declaration",
    "event_field_declaration",
    "indexer_declaration",
    "variable_declarator",
    "parameter",
    "type_parameter",
    "enum_member_declaration",
    "labeled_statement",
    "goto_statement",
    "namespace_declaration",
    "file_scoped_namespace_declaration",
    "extern_alias_directive",
    "from_clause",
    "let_clause",
    "join_clause",
    "query_continuation",
})
_SKIPPED_SUBTREES = frozenset({
    "using_directive",
    "comment",
    "string_literal",
    "verbatim_string_literal",
    "raw_string_literal",
    "character_literal",
    "preproc_if",
    "preproc_elif",
    "preproc_else",
    "preproc_endif",
    "preproc_region",
    "preproc_endregion",
    "preproc_define",
    "preproc_undef",
    "preproc_pragma",
    "preproc_error",
    "preproc_warning",
    "preproc_line",
    "preproc_nullable",
})
_TYPE_WRAPPERS = frozenset({
    "generic_name",
    "nullable_type",
    "array_type",
    "pointer_type",
    "ref_type",
    "scoped_type",
    "tuple_type",
    "tuple_element",
    "type_argument_list",
})
_TYPE_CONTEXT_PARENTS = frozenset({
    "parameter",
    "variable_declaration",
    "property_declaration",
    "event_declaration",
    "event_field_declaration",
    "indexer_declaration",
    "method_declaration",
    "local_function_statement",
    "delegate_declaration",
    "operator_declaration",
    "conversion_operator_declaration",
    "cast_expression",
    "as_expression",
    "is_expression",
    "declaration_pattern",
    "type_pattern",
    "recursive_pattern",
    "typeof_expression",
    "sizeof_expression",
    "default_expression",
    "catch_declaration",
    "type_parameter_constraint",
    "type_argument_list",
    "generic_name",
    "nullable_type",
    "array_type",
    "pointer_type",
    "tuple_element",
    "explicit_interface_specifier",
    "for_each_statement",
    "foreach_statement",
    "declaration_expression",
})
_LITERAL_RECEIVERS = frozenset({
    "string_literal",
    "verbatim_string_literal",
    "raw_string_literal",
    "interpolated_string_expression",
    "character_literal",
    "integer_literal",
    "real_literal",
    "boolean_literal",
    "null_literal",
})


def _text(node: Node | None) -> str:
    if node is None or node.text is None:
        return ""
    return node.text.decode("utf-8", "replace")


def _segment(node: Node) -> Segment:
    return (_text(node), node.start_point[0] + 1, node.start_point[1] + 1)


def _name_node(node: Node | None) -> Node | None:
    """Identifier node of a plain name or generic_name (e.g. `Task<int>` -> `Task`)."""
    if node is None:
        return None
    if node.type == "identifier":
        return node
    if node.type == "generic_name":
        for child in node.named_children:
            if child.type == "identifier":
                return child
    return None


def _qualified_segments(node: Node) -> list[Segment] | None:
    """Segments of a qualified_name or alias_qualified_name (stripping `global::` and generic args)."""
    segments: list[Segment] = []
    current: Node | None = node
    while current is not None:
        if current.type == "qualified_name":
            name = _name_node(current.child_by_field_name("name"))
            if name is None:
                return None
            segments.append(_segment(name))
            current = current.child_by_field_name("qualifier")
        elif current.type == "alias_qualified_name":
            name = _name_node(current.child_by_field_name("name"))
            if name is None:
                return None
            segments.append(_segment(name))
            alias = current.child_by_field_name("alias")
            alias_text = _text(alias)
            if alias is not None and alias_text and alias_text != "global":
                segments.append(_segment(alias))
            break
        elif current.type in ("identifier", "generic_name"):
            name = _name_node(current)
            if name is None:
                return None
            segments.append(_segment(name))
            break
        else:
            return None
    segments.reverse()
    return segments if segments else None


def _type_path(node: Node | None) -> TypePath | None:
    """Extract a type path from a type AST node (`IIdentityService?`, `Demo.Domain.Money`, `Task<T>`)."""
    while node is not None and node.type in ("nullable_type", "ref_type", "scoped_type"):
        inner = node.child_by_field_name("type")
        if inner is None:
            inner = next((c for c in node.named_children if c.type != "modifier"), None)
        node = inner
    if node is None:
        return None
    if node.type in ("qualified_name", "alias_qualified_name"):
        segments = _qualified_segments(node)
        return tuple(seg[0] for seg in segments) if segments else None
    name = _name_node(node)
    if name is not None:
        text = _text(name)
        return (text,) if text else None
    return None


def _mock_inner_type(node: Node | None) -> TypePath | None:
    """When a type node is `Mock<IIdentityService>` (or similar 1-arg mock wrapper), return `("IIdentityService",)`."""
    while node is not None and node.type in ("nullable_type", "ref_type", "scoped_type"):
        inner = node.child_by_field_name("type")
        node = inner if inner is not None else next((c for c in node.named_children if c.type != "modifier"), None)
    if node is None or node.type != "generic_name":
        return None
    base = _name_node(node)
    if base is None or _text(base) != "Mock":
        return None
    args = next((c for c in node.named_children if c.type == "type_argument_list"), None)
    if args is None or len(args.named_children) != 1:
        return None
    return _type_path(args.named_children[0])


def _expression_type(
    expr: Node | None,
    known_types: dict[str, TypePath | None],
    mock_types: dict[str, TypePath | None],
    enclosing_class: str,
) -> tuple[TypePath | None, TypePath | None]:
    """Infer `(type_path, mock_inner_type)` of an initializer expression when directly visible."""
    if expr is None:
        return None, None
    while expr.type in ("parenthesized_expression", "await_expression", "postfix_unary_expression"):
        if expr.named_children:
            expr = expr.named_children[0]
        else:
            return None, None
    if expr.type == "object_creation_expression":
        type_node = expr.child_by_field_name("type")
        return _type_path(type_node), _mock_inner_type(type_node)
    if expr.type == "cast_expression":
        type_node = expr.child_by_field_name("type")
        return _type_path(type_node), _mock_inner_type(type_node)
    if expr.type == "as_expression":
        type_node = expr.child_by_field_name("right")
        return _type_path(type_node), _mock_inner_type(type_node)
    if expr.type == "this_expression":
        return ((enclosing_class,) if enclosing_class else None), None
    if expr.type == "identifier":
        name = _text(expr)
        return known_types.get(name), mock_types.get(name)
    if expr.type == "member_access_expression":
        inner = expr.child_by_field_name("expression")
        member = _text(expr.child_by_field_name("name"))
        if member == "Object" and inner is not None:
            if inner.type == "identifier":
                target = mock_types.get(_text(inner))
                if target is not None:
                    return target, None
            elif inner.type == "member_access_expression":
                lhs = inner.child_by_field_name("expression")
                rhs = _text(inner.child_by_field_name("name"))
                if lhs is not None and lhs.type == "this_expression":
                    target = mock_types.get(rhs)
                    if target is not None:
                        return target, None
        if inner is not None and inner.type == "this_expression":
            return known_types.get(member), mock_types.get(member)
    return None, None


def _class_member_types(type_node: Node) -> tuple[dict[str, TypePath | None], dict[str, TypePath | None], set[str]]:
    """Fields, properties, primary constructor parameters, and method names of one C# type declaration."""
    types: dict[str, TypePath | None] = {}
    mocks: dict[str, TypePath | None] = {}
    methods: set[str] = set()

    # C# 12 primary constructor parameters: `public class Foo(IIdentityService svc)`
    for child in type_node.named_children:
        if child.type == "parameter_list":
            for param in child.named_children:
                if param.type == "parameter":
                    pname = _text(param.child_by_field_name("name"))
                    ptype = param.child_by_field_name("type")
                    if pname:
                        types[pname] = _type_path(ptype)
                        mock_t = _mock_inner_type(ptype)
                        if mock_t is not None:
                            mocks[pname] = mock_t

    body = type_node.child_by_field_name("body")
    if body is None:
        return types, mocks, methods

    for child in body.named_children:
        if child.type == "field_declaration":
            decl = next((c for c in child.named_children if c.type == "variable_declaration"), None)
            if decl is None:
                continue
            type_field = decl.child_by_field_name("type")
            tpath = _type_path(type_field)
            mock_t = _mock_inner_type(type_field)
            for part in decl.named_children:
                if part.type == "variable_declarator":
                    fname = _text(part.child_by_field_name("name"))
                    if fname:
                        types[fname] = tpath
                        if mock_t is not None:
                            mocks[fname] = mock_t
        elif child.type == "property_declaration":
            pname = _text(child.child_by_field_name("name"))
            type_field = child.child_by_field_name("type")
            if pname:
                types[pname] = _type_path(type_field)
                mock_t = _mock_inner_type(type_field)
                if mock_t is not None:
                    mocks[pname] = mock_t
        elif child.type in ("method_declaration", "operator_declaration", "conversion_operator_declaration"):
            mname = _text(child.child_by_field_name("name"))
            if mname:
                methods.add(mname)
    return types, mocks, methods


def _function_local_types(
    func_node: Node,
    outer_types: dict[str, TypePath | None],
    outer_mocks: dict[str, TypePath | None],
    enclosing_class: str,
) -> tuple[dict[str, TypePath | None], dict[str, TypePath | None], set[str]]:
    """Parameters and local variables declared in a method/constructor/accessor/lambda."""
    types = dict(outer_types)
    mocks = dict(outer_mocks)
    locals_set: set[str] = set()

    params = func_node.child_by_field_name("parameters")
    if params is not None:
        if params.type == "implicit_parameter":
            pname = _text(params)
            if pname:
                locals_set.add(pname)
        else:
            for param in params.named_children:
                if param.type in ("parameter", "implicit_parameter"):
                    pname = _text(param.child_by_field_name("name") if param.type == "parameter" else param)
                    if pname:
                        locals_set.add(pname)
                        ptype = param.child_by_field_name("type") if param.type == "parameter" else None
                        tpath = _type_path(ptype)
                        if tpath is not None:
                            types[pname] = tpath
                            mock_t = _mock_inner_type(ptype)
                            if mock_t is not None:
                                mocks[pname] = mock_t

    body = func_node.child_by_field_name("body")
    todo = [body] if body is not None else []
    while todo:
        current = todo.pop()
        if current is not func_node and (current.type in _TYPE_DECLARATIONS or current.type in _FUNCTION_LIKE):
            continue
        if current.type == "variable_declaration":
            type_field = current.child_by_field_name("type")
            is_var = type_field is not None and type_field.type == "implicit_type"
            explicit_t = None if is_var else _type_path(type_field)
            explicit_mock = None if is_var else _mock_inner_type(type_field)
            for part in current.named_children:
                if part.type == "variable_declarator":
                    vname = _text(part.child_by_field_name("name"))
                    if not vname:
                        continue
                    locals_set.add(vname)
                    if explicit_t is not None:
                        types[vname] = explicit_t
                        if explicit_mock is not None:
                            mocks[vname] = explicit_mock
                    else:
                        # Look for initializer expression inside variable_declarator
                        init = next(
                            (c for c in part.named_children if c != part.child_by_field_name("name")),
                            None,
                        )
                        if init is not None and init.type == "equals_value_clause" and init.named_children:
                            init = init.named_children[0]
                        inferred_t, inferred_mock = _expression_type(init, types, mocks, enclosing_class)
                        if inferred_t is not None:
                            types[vname] = inferred_t
                        if inferred_mock is not None:
                            mocks[vname] = inferred_mock
        elif current.type == "declaration_pattern":
            vname = _text(current.child_by_field_name("name"))
            if vname:
                locals_set.add(vname)
                tpath = _type_path(current.child_by_field_name("type"))
                if tpath is not None:
                    types[vname] = tpath
        elif current.type == "catch_declaration":
            vname = _text(current.child_by_field_name("name"))
            if vname:
                locals_set.add(vname)
                tpath = _type_path(current.child_by_field_name("type"))
                if tpath is not None:
                    types[vname] = tpath
        elif current.type in ("for_each_statement", "foreach_statement"):
            vname = _text(current.child_by_field_name("left"))
            if vname:
                locals_set.add(vname)
                tpath = _type_path(current.child_by_field_name("type"))
                if tpath is not None:
                    types[vname] = tpath
        elif current.type == "assignment_expression":
            left = current.child_by_field_name("left")
            right = current.child_by_field_name("right")
            if left is not None and left.type == "identifier" and right is not None:
                vname = _text(left)
                if vname and types.get(vname) is None:
                    inferred_t, inferred_mock = _expression_type(right, types, mocks, enclosing_class)
                    if inferred_t is not None:
                        types[vname] = inferred_t
                    if inferred_mock is not None:
                        mocks[vname] = inferred_mock
        todo.extend(reversed(current.named_children))
    return types, mocks, locals_set


def _mock_lambda_param_type(
    lambda_node: Node,
    outer_mocks: dict[str, TypePath | None],
) -> tuple[str, TypePath] | None:
    """For `_mock.Setup(x => x.GetUserNameAsync(...))` or `.Verify(x => ...)`, infer `x`'s type from `Mock<T>`."""
    parent = lambda_node.parent
    if parent is not None and parent.type == "argument":
        parent = parent.parent
    if parent is not None and parent.type == "argument_list":
        parent = parent.parent
    if parent is None or parent.type != "invocation_expression":
        return None
    func = parent.child_by_field_name("function")
    if func is None or func.type != "member_access_expression":
        return None
    method = _text(_name_node(func.child_by_field_name("name")))
    if method not in ("Setup", "SetupGet", "SetupSet", "SetupSequence", "Verify", "VerifyGet", "VerifySet", "VerifyNoOtherCalls"):
        return None
    recv = func.child_by_field_name("expression")
    mock_target: TypePath | None = None
    if recv is not None and recv.type == "identifier":
        mock_target = outer_mocks.get(_text(recv))
    elif recv is not None and recv.type == "member_access_expression":
        lhs = recv.child_by_field_name("expression")
        rhs = _text(recv.child_by_field_name("name"))
        if lhs is not None and lhs.type == "this_expression":
            mock_target = outer_mocks.get(rhs)
    if mock_target is None:
        return None
    params = lambda_node.child_by_field_name("parameters")
    if params is None:
        return None
    if params.type == "implicit_parameter":
        pname = _text(params)
        return (pname, mock_target) if pname else None
    if params.type == "parameter_list" and len(params.named_children) == 1:
        p = params.named_children[0]
        pname = _text(p.child_by_field_name("name") if p.type == "parameter" else p)
        return (pname, mock_target) if pname else None
    return None


def _type_parameters(node: Node) -> set[str]:
    params = node.child_by_field_name("type_parameters")
    if params is None:
        params = next((c for c in node.named_children if c.type == "type_parameter_list"), None)
    if params is None:
        return set()
    names: set[str] = set()
    for child in params.named_children:
        if child.type == "type_parameter":
            name = _text(child.child_by_field_name("name"))
            if name:
                names.add(name)
    return names


def _is_declaration_name(node: Node) -> bool:
    parent = node.parent
    if parent is None:
        return False
    if parent.type in _DECLARATION_NAME_PARENTS and parent.child_by_field_name("name") == node:
        return True
    if parent.type == "name_colon":
        return True
    if parent.type == "member_binding_expression" and parent.child_by_field_name("name") == node:
        return True
    if parent.type == "assignment_expression" and parent.child_by_field_name("left") == node:
        grand = parent.parent
        if grand is not None and grand.type == "initializer_expression":
            return True
    if parent.type == "for_each_statement" and parent.child_by_field_name("left") == node:
        return True
    if parent.type == "foreach_statement" and parent.child_by_field_name("left") == node:
        return True
    return False


def _use_kind(node: Node) -> str:
    """How a type/name or qualified path is used: extends, call, type, or ""."""
    outer = node
    while outer.parent is not None and outer.parent.type in _TYPE_WRAPPERS:
        if outer.parent.type == "type_argument_list":
            return "type"
        outer = outer.parent
    parent = outer.parent
    if parent is None:
        return ""
    if parent.type == "base_list":
        return "extends"
    if parent.type == "object_creation_expression" and parent.child_by_field_name("type") == outer:
        return "call"
    if parent.type == "invocation_expression" and parent.child_by_field_name("function") == outer:
        return "call"
    if parent.type == "attribute" and parent.child_by_field_name("name") == outer:
        return "type"
    if parent.type in _TYPE_CONTEXT_PARENTS:
        # Exclude value expressions inside variable_declaration/property_declaration/etc.
        if parent.type in ("variable_declaration", "property_declaration", "parameter", "catch_declaration",
                           "declaration_pattern", "cast_expression", "event_declaration", "event_field_declaration",
                           "indexer_declaration", "for_each_statement", "foreach_statement", "declaration_expression"):
            if parent.child_by_field_name("type") == outer:
                return "type"
            return ""
        if parent.type in ("method_declaration", "local_function_statement", "delegate_declaration",
                           "operator_declaration", "conversion_operator_declaration"):
            if parent.child_by_field_name("returns") == outer or parent.child_by_field_name("type") == outer:
                return "type"
            return ""
        if parent.type in ("as_expression", "is_expression"):
            if parent.child_by_field_name("right") == outer:
                return "type"
            return ""
        return "type"
    return ""


def _member_access_chain(node: Node) -> tuple[Node, list[Segment]] | None:
    """When node is the outermost member_access_expression of a chain `A.B.C` rooted at an identifier,
    return `(root_ident, [seg_A, seg_B, seg_C])`; None otherwise."""
    segments: list[Segment] = []
    current: Node | None = node
    while current is not None and current.type == "member_access_expression":
        rhs = _name_node(current.child_by_field_name("name"))
        if rhs is None:
            return None
        segments.append(_segment(rhs))
        current = current.child_by_field_name("expression")
    if current is None or current.type not in ("identifier", "generic_name"):
        return None
    root_ident = _name_node(current)
    if root_ident is None:
        return None
    segments.append(_segment(root_ident))
    segments.reverse()
    return root_ident, segments


def module_bindings(root: Node) -> list[BindingPayload]:
    """Alias and static `using` bindings of a C# file."""
    bindings: list[BindingPayload] = []
    todo = [root]
    while todo:
        current = todo.pop()
        for child in reversed(current.named_children):
            if child.type == "using_directive":
                named = list(child.named_children)
                if not named:
                    continue
                target = _text(named[-1])
                alias_node = child.child_by_field_name("name")
                alias = _text(alias_node) or None
                is_static = bool(re.search(r"\busing\s+static\b", _text(child)))
                if not target:
                    continue
                original = target.rsplit(".", 1)[-1]
                if alias is not None:
                    bindings.append({
                        "local": alias,
                        "module": target,
                        "name": original,
                        "export": False,
                        "scope": True,
                    })  # type: ignore[typeddict-unknown-key]
                elif is_static:
                    bindings.append({
                        "local": original,
                        "module": target,
                        "name": original,
                        "export": False,
                        "scope": True,
                    })  # type: ignore[typeddict-unknown-key]
            elif child.type == "namespace_declaration":
                body = child.child_by_field_name("body")
                if body is not None:
                    todo.append(body)
    return bindings


def use_sites(root: Node) -> list[UsePayload]:
    """Every type reference, qualified reference, and method call use site in a C# file."""
    uses: list[UsePayload] = []

    def add_use(segments: list[Segment], kind: str = "") -> None:
        if not segments:
            return
        use: UsePayload = {
            "path": [name for name, _l, _c in segments],
            "at": [[line, col] for _name, line, col in segments],
        }
        if kind:
            use["kind"] = kind
        uses.append(use)

    def add_member_call(receiver_type: TypePath | None, receiver_node: Node, member_node: Node) -> None:
        member_name = _text(member_node)
        if not member_name:
            return
        start = [receiver_node.start_point[0] + 1, receiver_node.start_point[1] + 1]
        end = [member_node.start_point[0] + 1, member_node.start_point[1] + 1]
        path = list(receiver_type) if receiver_type is not None else []
        uses.append({
            "path": path,
            "at": [start for _ in path] + [end],
            "member": member_name,
            "kind": "call",
        })

    # Scope stacks (pushed/popped iteratively via enter/leave actions)
    class_stack: list[tuple[str, set[str]]] = []  # (qualified_class_name, method_names)
    types_stack: list[dict[str, TypePath | None]] = [{}]
    mocks_stack: list[dict[str, TypePath | None]] = [{}]
    locals_stack: list[frozenset[str]] = [frozenset()]
    tparams_stack: list[frozenset[str]] = [frozenset()]

    def is_shadowed(name: str) -> bool:
        return any(name in s for s in locals_stack) or any(name in s for s in tparams_stack)

    def resolve_receiver_type(receiver: Node) -> TypePath | None:
        if receiver.type == "this_expression":
            return (class_stack[-1][0],) if class_stack else None
        if receiver.type == "identifier":
            rname = _text(receiver)
            return types_stack[-1].get(rname)
        if receiver.type == "member_access_expression":
            lhs = receiver.child_by_field_name("expression")
            rhs = _text(receiver.child_by_field_name("name"))
            if rhs == "Object" and lhs is not None:
                if lhs.type == "identifier":
                    return mocks_stack[-1].get(_text(lhs))
                if lhs.type == "member_access_expression":
                    llhs = lhs.child_by_field_name("expression")
                    lrhs = _text(lhs.child_by_field_name("name"))
                    if llhs is not None and llhs.type == "this_expression":
                        return mocks_stack[-1].get(lrhs)
            if lhs is not None and lhs.type == "this_expression":
                return types_stack[-1].get(rhs)
        if receiver.type == "object_creation_expression":
            return _type_path(receiver.child_by_field_name("type"))
        if receiver.type == "parenthesized_expression" and receiver.named_children:
            return resolve_receiver_type(receiver.named_children[0])
        if receiver.type == "cast_expression":
            return _type_path(receiver.child_by_field_name("type"))
        if receiver.type == "as_expression":
            return _type_path(receiver.child_by_field_name("right"))
        return None

    VISIT, LEAVE_TYPE, LEAVE_FUNC = 0, 1, 2
    todo: list[tuple[int, Node]] = [(VISIT, child) for child in reversed(root.named_children)]
    handled_member_access: set[int] = set()

    while todo:
        action, node = todo.pop()
        if action == LEAVE_TYPE:
            class_stack.pop()
            types_stack.pop()
            mocks_stack.pop()
            tparams_stack.pop()
            continue
        if action == LEAVE_FUNC:
            types_stack.pop()
            mocks_stack.pop()
            locals_stack.pop()
            tparams_stack.pop()
            continue

        kind = node.type
        if kind in _SKIPPED_SUBTREES:
            continue

        if kind in ("namespace_declaration", "file_scoped_namespace_declaration"):
            name_child = node.child_by_field_name("name")
            for child in reversed(node.named_children):
                if child != name_child:
                    todo.append((VISIT, child))
            continue

        if kind in _TYPE_DECLARATIONS:
            tname = _text(node.child_by_field_name("name"))
            full_cls = f"{class_stack[-1][0]}.{tname}" if class_stack and tname else tname
            mtypes, mmocks, mmethods = _class_member_types(node)
            merged_types = {**types_stack[-1], **mtypes}
            merged_mocks = {**mocks_stack[-1], **mmocks}
            class_stack.append((full_cls, mmethods))
            types_stack.append(merged_types)
            mocks_stack.append(merged_mocks)
            tparams_stack.append(frozenset(_type_parameters(node)))
            todo.append((LEAVE_TYPE, node))
            name_child = node.child_by_field_name("name")
            for child in reversed(node.named_children):
                if child != name_child:
                    todo.append((VISIT, child))
            continue

        if kind in _FUNCTION_LIKE:
            enclosing_cls = class_stack[-1][0] if class_stack else ""
            ftypes, fmocks, flocals = _function_local_types(
                node, types_stack[-1], mocks_stack[-1], enclosing_cls,
            )
            if kind == "lambda_expression":
                inferred = _mock_lambda_param_type(node, mocks_stack[-1])
                if inferred is not None:
                    pname, ptype = inferred
                    ftypes[pname] = ptype
                    flocals.add(pname)
            types_stack.append(ftypes)
            mocks_stack.append(fmocks)
            locals_stack.append(frozenset(flocals))
            tparams_stack.append(frozenset(_type_parameters(node)))
            todo.append((LEAVE_FUNC, node))
            name_child = node.child_by_field_name("name")
            for child in reversed(node.named_children):
                if child != name_child:
                    todo.append((VISIT, child))
            continue

        # Invocation: handle `receiver.Method(...)`, `receiver?.Method(...)`, `Type.StaticMethod(...)`, or `OwnMethod(...)`
        if kind == "invocation_expression":
            func = node.child_by_field_name("function")
            if func is not None and func.type == "member_access_expression":
                receiver = func.child_by_field_name("expression")
                member_node = _name_node(func.child_by_field_name("name"))
                if receiver is not None and member_node is not None and receiver.type not in _LITERAL_RECEIVERS:
                    # Check whether this is a type-rooted static/qualified call like `Clock.Now()` or `Demo.Shared.Clock.Now()`
                    chain = _member_access_chain(func)
                    if chain is not None:
                        root_ident, segments = chain
                        head_name = segments[0][0]
                        is_known_var = head_name in types_stack[-1] or is_shadowed(head_name)
                        if not is_known_var and head_name[:1].isupper():
                            # Type-rooted static call: `Clock.Now()`, `Demo.Shared.Clock.Now()`, `Result.Success()`
                            add_use(segments, "call")
                            # Mark all member_access_expression nodes in this chain as handled,
                            # but still visit any type_argument_list (e.g. `Foo.Bar<Baz>()`) and arguments.
                            cur: Node | None = func
                            while cur is not None and cur.type == "member_access_expression":
                                handled_member_access.add(cur.id)
                                rhs = cur.child_by_field_name("name")
                                if rhs is not None and rhs.type == "generic_name":
                                    for gc in reversed(rhs.named_children):
                                        if gc.type == "type_argument_list":
                                            todo.append((VISIT, gc))
                                cur = cur.child_by_field_name("expression")
                            args = node.child_by_field_name("arguments")
                            if args is not None:
                                todo.append((VISIT, args))
                            continue
                    # Instance or extension method call
                    recv_type = resolve_receiver_type(receiver)
                    add_member_call(recv_type, receiver, member_node)
                    handled_member_access.add(func.id)
                    # Visit receiver, any generic type arguments on the method name, and call arguments
                    args = node.child_by_field_name("arguments")
                    if args is not None:
                        todo.append((VISIT, args))
                    rhs = func.child_by_field_name("name")
                    if rhs is not None and rhs.type == "generic_name":
                        for gc in reversed(rhs.named_children):
                            if gc.type == "type_argument_list":
                                todo.append((VISIT, gc))
                    todo.append((VISIT, receiver))
                    continue
            elif func is not None and func.type == "conditional_access_expression":
                receiver = func.child_by_field_name("condition")
                binding = next((c for c in func.named_children if c.type == "member_binding_expression"), None)
                member_node = _name_node(binding.child_by_field_name("name")) if binding is not None else None
                if receiver is not None and member_node is not None and receiver.type not in _LITERAL_RECEIVERS:
                    recv_type = resolve_receiver_type(receiver)
                    add_member_call(recv_type, receiver, member_node)
            elif func is not None and func.type in ("identifier", "generic_name"):
                # Implicit `this.Method(...)` inside a class
                member_node = _name_node(func)
                if member_node is not None and class_stack:
                    mname = _text(member_node)
                    if mname and mname in class_stack[-1][1]:
                        add_member_call((class_stack[-1][0],), member_node, member_node)
            for child in reversed(node.named_children):
                todo.append((VISIT, child))
            continue

        # Qualified names in type/expression positions: `Demo.Domain.Money`, `LookupDto.Mapping`, `global::Demo.Domain.Money`
        if kind in ("qualified_name", "alias_qualified_name"):
            segments = _qualified_segments(node)
            if segments is not None:
                add_use(segments, _use_kind(node))
                # Still visit type_argument_list inside any generic_name component (e.g. `Demo.Result<Order>`)
                cur = node
                while cur is not None:
                    rhs = cur.child_by_field_name("name")
                    if rhs is not None and rhs.type == "generic_name":
                        for gc in reversed(rhs.named_children):
                            if gc.type == "type_argument_list":
                                todo.append((VISIT, gc))
                    cur = cur.child_by_field_name("qualifier")
                continue

        # Non-invocation member access: e.g. `TodoStatus.Done`, `Outer.Inner`, `Demo.Domain.Constants.Max`
        if kind == "member_access_expression":
            if node.id not in handled_member_access:
                parent = node.parent
                if parent is None or parent.type != "member_access_expression" or parent.child_by_field_name("expression") != node:
                    chain = _member_access_chain(node)
                    if chain is not None:
                        _root_ident, segments = chain
                        head_name = segments[0][0]
                        is_known_var = head_name in types_stack[-1] or is_shadowed(head_name)
                        if not is_known_var and head_name[:1].isupper():
                            add_use(segments, _use_kind(node))
                            # Mark chain handled, still visit generic args if any
                            cur = node
                            while cur is not None and cur.type == "member_access_expression":
                                handled_member_access.add(cur.id)
                                rhs = cur.child_by_field_name("name")
                                if rhs is not None and rhs.type == "generic_name":
                                    for gc in reversed(rhs.named_children):
                                        if gc.type == "type_argument_list":
                                            todo.append((VISIT, gc))
                                cur = cur.child_by_field_name("expression")
                            continue
                # Otherwise visit only the expression side (and type_argument_list of RHS if generic_name),
                # never emitting the RHS member identifier as a standalone type use.
                rhs = node.child_by_field_name("name")
                if rhs is not None and rhs.type == "generic_name":
                    for gc in reversed(rhs.named_children):
                        if gc.type == "type_argument_list":
                            todo.append((VISIT, gc))
                expr_child = node.child_by_field_name("expression")
                if expr_child is not None:
                    todo.append((VISIT, expr_child))
                continue

        if kind == "identifier":
            if _is_declaration_name(node):
                continue
            name = _text(node)
            if not name or not name[0].isupper():
                continue
            # Do not treat a known local/field/property variable or generic type parameter as a type reference,
            # unless it appears in an explicit type position (e.g. `public Foo Foo { get; }`).
            use_kind = _use_kind(node)
            if use_kind not in ("type", "extends", "call") and (name in types_stack[-1] or is_shadowed(name)):
                continue
            if name in tparams_stack[-1] or any(name in tp for tp in tparams_stack):
                continue
            add_use([_segment(node)], use_kind)
            continue

        for child in reversed(node.named_children):
            todo.append((VISIT, child))

    return uses


__all__ = ["module_bindings", "use_sites"]
