from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tree_sitter import Language as _TreeSitterLanguage
    from tree_sitter import Node

from ..interface import Entity, FileResult, ImportedName, UsePayload
from ..purpose import infer_purpose
from ..source import add_import_line, detect_naming, file_hash
from ..treesitter import node_text, unique_strings
from .symbols import module_bindings, use_sites
from .validation import validation_evidence


@lru_cache(maxsize=1)
def _csharp_language() -> _TreeSitterLanguage:
    import tree_sitter_c_sharp as _tsc
    from tree_sitter import Language as _TreeSitterLanguage

    return _TreeSitterLanguage(_tsc.language())


_TYPE_NODES = frozenset({
    "class_declaration",
    "interface_declaration",
    "struct_declaration",
    "record_declaration",
    "record_struct_declaration",
    "enum_declaration",
    "delegate_declaration",
})
_KIND_BY_NODE = {
    "class_declaration": "class",
    "interface_declaration": "interface",
    "struct_declaration": "class",
    "record_declaration": "class",
    "record_struct_declaration": "class",
    "enum_declaration": "enum",
    "delegate_declaration": "type",
}
_METHOD_NODES = frozenset({
    "method_declaration",
    "operator_declaration",
    "conversion_operator_declaration",
})
_DECLARATION_NAME_PARENTS = frozenset({
    *_TYPE_NODES,
    *_METHOD_NODES,
    "local_function_statement",
    "constructor_declaration",
    "destructor_declaration",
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
})
_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


@dataclass(frozen=True)
class CSharpUsing:
    target: str
    alias: str | None
    is_static: bool
    line: int = 0   # the 1-based line of the using directive
    is_global: bool = False   # `global using`: it holds for every file of the project
    inner: bool = False   # written in a namespace: in its block, or after a file-scoped namespace declaration


@dataclass(frozen=True)
class CSharpFileScope:
    """What decides which type or extension method a name written in a file binds to.

    declared: (full type name, declared `partial`) of every type of the file (including nested types).
    levels: the namespaces the compiler searches, nearest first (the own namespace, the usings written in it,
    each enclosing namespace, the global namespace, the usings of the file); a name binds in the first level
    that has it. ordered is false for a file that declares types in several namespaces: its names are searched
    in every namespace of `levels` alike. global_usings: the namespaces of its `global using` directives.
    explicit: the targets of alias, static usings, and fully-qualified references, which name a type in full.
    referenced: the simple capitalized type identifiers referenced by the file.
    qualified: dotted qualified references (e.g. `Demo.Domain.Money`, `LookupDto.Mapping`).
    extension_methods: (namespace, declaring class name, method name) declared as `this T` extension methods.
    invoked_members: (method name, (lines...)) called via `receiver.Method(...)` or `receiver?.Method(...)`.
    """

    declared: tuple[tuple[str, bool], ...]
    levels: tuple[tuple[str, ...], ...]
    ordered: bool
    global_usings: tuple[str, ...]
    explicit: frozenset[str]
    referenced: frozenset[str]
    qualified: frozenset[str] = frozenset()
    extension_methods: tuple[tuple[str, str, str], ...] = ()
    invoked_members: tuple[tuple[str, tuple[int, ...]], ...] = ()


def _simple_type_name(node: Node) -> str:
    text = re.sub(r"<.*>", "", node_text(node))
    names = _IDENTIFIER_RE.findall(text)
    return names[-1] if names else ""


def _namespace_name(node: Node) -> str:
    return node_text(node.child_by_field_name("name"))


def _join_namespace(parent: str, child: str) -> str:
    if not parent or child.startswith(parent + "."):
        return child
    return f"{parent}.{child}" if child else parent


def _declarations(
    node: Node,
    inherited_namespace: str = "",
    enclosing_types: tuple[str, ...] = (),
) -> Iterator[tuple[str, tuple[str, ...], Node]]:
    file_namespace = inherited_namespace
    for child in node.named_children:
        if child.type == "file_scoped_namespace_declaration":
            file_namespace = _join_namespace(
                inherited_namespace,
                _namespace_name(child),
            )

    for child in node.named_children:
        if child.type == "namespace_declaration":
            namespace = _join_namespace(
                inherited_namespace,
                _namespace_name(child),
            )
            body = child.child_by_field_name("body")
            if body is not None:
                yield from _declarations(body, namespace, enclosing_types)
        elif child.type in _TYPE_NODES:
            yield file_namespace, enclosing_types, child
            type_name = node_text(child.child_by_field_name("name"))
            body = child.child_by_field_name("body")
            if type_name and body is not None:
                yield from _declarations(body, file_namespace, (*enclosing_types, type_name))


def _full_type_name(namespace: str, enclosing_types: tuple[str, ...], name: str) -> str:
    parts = [part for part in (namespace, *enclosing_types, name) if part]
    return ".".join(parts)


def _entity_type_name(enclosing_types: tuple[str, ...], name: str) -> str:
    return ".".join((*enclosing_types, name)) if enclosing_types else name


def declared_csharp_types(content: str) -> tuple[str, ...]:
    from tree_sitter import Parser

    root = Parser(_csharp_language()).parse(content.encode("utf-8")).root_node
    return tuple(
        _full_type_name(namespace, enclosing, name)
        for namespace, enclosing, node in _declarations(root)
        if (name := node_text(node.child_by_field_name("name")))
    )


def _attributes(node: Node) -> list[str]:
    return unique_strings(
        node_text(attribute.child_by_field_name("name"))
        for child in node.named_children
        if child.type == "attribute_list"
        for attribute in child.named_children
        if attribute.type == "attribute"
    )


def _base_names(node: Node) -> list[str]:
    base_list = next(
        (child for child in node.named_children if child.type == "base_list"),
        None,
    )
    if base_list is None:
        return []
    return unique_strings(
        _simple_type_name(child) for child in base_list.named_children
    )


def _method_nodes(node: Node) -> list[tuple[str, Node]]:
    body = node.child_by_field_name("body")
    if body is None:
        return []
    found: list[tuple[str, Node]] = []
    for child in body.named_children:
        if child.type in _METHOD_NODES:
            mname = node_text(child.child_by_field_name("name"))
            if mname:
                found.append((mname, child))
    return found


def _method_names(node: Node) -> list[str]:
    return unique_strings(name for name, _child in _method_nodes(node))


def _enum_members(node: Node) -> list[str]:
    body = node.child_by_field_name("body")
    if body is None:
        return []
    return unique_strings(
        node_text(child.child_by_field_name("name"))
        for child in body.named_children
        if child.type == "enum_member_declaration"
    )


def _entity(node: Node, enclosing_types: tuple[str, ...] = ()) -> Entity | None:
    name = node_text(node.child_by_field_name("name"))
    kind = _KIND_BY_NODE.get(node.type)
    if not name or kind is None:
        return None
    full_entity_name = _entity_type_name(enclosing_types, name)
    methods = _enum_members(node) if kind == "enum" else _method_names(node)
    return Entity(
        name=full_entity_name,
        kind=kind,
        line=node.start_point[0] + 1,
        methods=methods,
        decorators=_attributes(node),
        bases=_base_names(node),
    )


def _method_entities(node: Node, owner_name: str) -> list[Entity]:
    """Individual function entities for every method declared inside a type (including interfaces)."""
    if _KIND_BY_NODE.get(node.type) == "enum":
        return []
    found: list[Entity] = []
    for mname, mnode in _method_nodes(node):
        found.append(Entity(
            name=f"{owner_name}.{mname}",
            kind="function",
            line=mnode.start_point[0] + 1,
            methods=[],
            decorators=_attributes(mnode),
            bases=[],
        ))
    return found


def _has_modifier(node: Node, modifier: str) -> bool:
    return any(
        child.type == "modifier" and node_text(child) == modifier
        for child in node.named_children
    )


def _extension_methods(
    declarations: list[tuple[str, tuple[str, ...], Node]],
) -> tuple[tuple[str, str, str], ...]:
    """Every `(namespace, class_name, method_name)` declared as a C# extension method (`this T ...`)."""
    found: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for namespace, enclosing, node in declarations:
        if node.type != "class_declaration" or not _has_modifier(node, "static"):
            continue
        cls_name = node_text(node.child_by_field_name("name"))
        if not cls_name:
            continue
        owner_name = _entity_type_name(enclosing, cls_name)
        body = node.child_by_field_name("body")
        if body is None:
            continue
        for child in body.named_children:
            if child.type != "method_declaration" or not _has_modifier(child, "static"):
                continue
            params = child.child_by_field_name("parameters")
            if params is None:
                continue
            first_param = next((p for p in params.named_children if p.type == "parameter"), None)
            if first_param is None or not _has_modifier(first_param, "this"):
                continue
            mname = node_text(child.child_by_field_name("name"))
            if not mname:
                continue
            entry = (namespace, owner_name, mname)
            if entry not in seen:
                seen.add(entry)
                found.append(entry)
    return tuple(found)


def _name_identifier(node: Node | None) -> Node | None:
    if node is None:
        return None
    if node.type == "identifier":
        return node
    if node.type == "generic_name":
        for child in node.named_children:
            if child.type == "identifier":
                return child
    return None


def _invoked_members(root: Node) -> tuple[tuple[str, tuple[int, ...]], ...]:
    """Every method name invoked on a receiver (`receiver.Method(...)` / `receiver?.Method(...)`) with its lines."""
    lines_by_name: dict[str, set[int]] = {}
    todo = [root]
    while todo:
        current = todo.pop()
        if current.type in _SKIPPED_SUBTREES:
            continue
        if current.type == "invocation_expression":
            func = current.child_by_field_name("function")
            member_node: Node | None = None
            if func is not None and func.type == "member_access_expression":
                member_node = _name_identifier(func.child_by_field_name("name"))
            elif func is not None and func.type == "conditional_access_expression":
                binding = next((c for c in func.named_children if c.type == "member_binding_expression"), None)
                if binding is not None:
                    member_node = _name_identifier(binding.child_by_field_name("name"))
            if member_node is not None:
                mname = node_text(member_node)
                if mname:
                    lines_by_name.setdefault(mname, set()).add(member_node.start_point[0] + 1)
        todo.extend(reversed(current.named_children))
    return tuple((name, tuple(sorted(lines))) for name, lines in sorted(lines_by_name.items()))


def _parse_using(node: Node, inner: bool = False) -> CSharpUsing | None:
    named_children = list(node.named_children)
    if not named_children:
        return None
    target = node_text(named_children[-1])
    alias_node = node.child_by_field_name("name")
    alias = node_text(alias_node) or None
    text = node_text(node)
    return CSharpUsing(
        target=target,
        alias=alias,
        is_static=bool(re.search(r"\busing\s+static\b", text)),
        line=node.start_point[0] + 1,
        is_global=any(child.type == "global" for child in node.children),
        inner=inner,
    )


def _usings(root: Node) -> list[CSharpUsing]:
    """Every using directive of the file: those of the file itself and those written in a namespace."""
    usings: list[CSharpUsing] = []
    pending: list[tuple[Node, bool]] = [(root, False)]
    while pending:
        node, inner = pending.pop(0)
        for child in node.named_children:
            if child.type == "file_scoped_namespace_declaration":
                inner = True
            elif child.type == "using_directive":
                using = _parse_using(child, inner)
                if using is not None:
                    usings.append(using)
            elif child.type == "namespace_declaration":
                body = child.child_by_field_name("body")
                if body is not None:
                    pending.append((body, True))
    return usings


def _is_partial(node: Node) -> bool:
    return _has_modifier(node, "partial")


def _namespace_chain(namespace: str) -> list[str]:
    """The namespace, each namespace that encloses it and the global namespace (""), nearest first."""
    chain = [namespace] if namespace else []
    while chain and "." in chain[-1]:
        chain.append(chain[-1].rpartition(".")[0])
    return [*chain, ""]


def _is_non_type_identifier(node: Node) -> bool:
    """True when an identifier stands in a declaration or member-only position, never naming a type."""
    parent = node.parent
    if parent is None:
        return False
    if parent.type in _DECLARATION_NAME_PARENTS and parent.child_by_field_name("name") == node:
        return True
    if parent.type == "name_colon":
        return True
    if parent.type == "member_binding_expression" and parent.child_by_field_name("name") == node:
        return True
    if parent.type == "member_access_expression" and parent.child_by_field_name("name") == node:
        return True
    if parent.type == "generic_name":
        grand = parent.parent
        if grand is not None and grand.type == "member_access_expression" and grand.child_by_field_name("name") == parent:
            return True
        if grand is not None and grand.type == "member_binding_expression" and grand.child_by_field_name("name") == parent:
            return True
    if parent.type == "assignment_expression" and parent.child_by_field_name("left") == node:
        grand = parent.parent
        if grand is not None and grand.type == "initializer_expression":
            return True
    if parent.type in ("for_each_statement", "foreach_statement") and parent.child_by_field_name("left") == node:
        return True
    return False


def _qualified_dotted(node: Node) -> str:
    """Dotted path of a `qualified_name` or `alias_qualified_name`, stripping `global::` and generic args."""
    parts: list[str] = []
    current: Node | None = node
    while current is not None:
        if current.type == "qualified_name":
            name_node = _name_identifier(current.child_by_field_name("name"))
            if name_node is None:
                return ""
            parts.append(node_text(name_node))
            current = current.child_by_field_name("qualifier")
        elif current.type == "alias_qualified_name":
            name_node = _name_identifier(current.child_by_field_name("name"))
            if name_node is None:
                return ""
            parts.append(node_text(name_node))
            alias = node_text(current.child_by_field_name("alias"))
            if alias and alias != "global":
                parts.append(alias)
            break
        elif current.type in ("identifier", "generic_name"):
            name_node = _name_identifier(current)
            if name_node is None:
                return ""
            parts.append(node_text(name_node))
            break
        else:
            return ""
    parts.reverse()
    return ".".join(parts)


def _member_chain_dotted(node: Node) -> str:
    """Dotted path of a `member_access_expression` chain rooted at a capitalized identifier, else ''."""
    parts: list[str] = []
    current: Node | None = node
    while current is not None and current.type == "member_access_expression":
        rhs = _name_identifier(current.child_by_field_name("name"))
        if rhs is None:
            return ""
        parts.append(node_text(rhs))
        current = current.child_by_field_name("expression")
    if current is None or current.type not in ("identifier", "generic_name"):
        return ""
    root_ident = _name_identifier(current)
    if root_ident is None:
        return ""
    head = node_text(root_ident)
    if not head or not head[0].isupper():
        return ""
    parts.append(head)
    parts.reverse()
    return ".".join(parts) if len(parts) >= 2 else ""


def _type_references(root: Node) -> tuple[list[str], list[tuple[str, int]]]:
    """`(simple_names, [(qualified_name, line), ...])` referenced as types in the file.

    Excludes `using_directive` identifiers, namespace declarations, declaration names (types, methods,
    properties, fields, parameters, type parameters, enum members, object initializer properties), and
    non-type RHS of member accesses.
    """
    simple: list[str] = []
    qualified: list[tuple[str, int]] = []
    type_params: set[str] = set()

    # Collect generic type parameters declared in the file so e.g. `TRequest` is not confused with a type.
    scan = [root]
    while scan:
        cur = scan.pop()
        if cur.type == "type_parameter":
            tp = node_text(cur.child_by_field_name("name"))
            if tp:
                type_params.add(tp)
        scan.extend(cur.named_children)

    todo = [root]
    while todo:
        node = todo.pop()
        kind = node.type
        if kind in _SKIPPED_SUBTREES:
            continue
        if kind in ("namespace_declaration", "file_scoped_namespace_declaration"):
            name_child = node.child_by_field_name("name")
            for child in reversed(node.named_children):
                if child != name_child:
                    todo.append(child)
            continue
        if kind in ("qualified_name", "alias_qualified_name"):
            dotted = _qualified_dotted(node)
            if dotted and "." in dotted:
                qualified.append((dotted, node.start_point[0] + 1))
            elif dotted and dotted[0].isupper() and dotted not in type_params:
                simple.append(dotted)
            # Still inspect generic type arguments inside any `generic_name` segment (e.g. `Demo.Result<Order>`).
            cur: Node | None = node
            while cur is not None:
                rhs = cur.child_by_field_name("name")
                if rhs is not None and rhs.type == "generic_name":
                    for gc in reversed(rhs.named_children):
                        if gc.type == "type_argument_list":
                            todo.append(gc)
                cur = cur.child_by_field_name("qualifier")
            continue
        if kind == "member_access_expression":
            parent = node.parent
            if parent is None or parent.type != "member_access_expression" or parent.child_by_field_name("expression") != node:
                dotted = _member_chain_dotted(node)
                if dotted:
                    # Emit the chain as a qualified candidate (handles `Demo.Shared.Clock.Now()` and `Outer.Inner.Foo`).
                    qualified.append((dotted, node.start_point[0] + 1))
            # Only descend into `expression` (left side) and any `type_argument_list` on the right side,
            # never the bare RHS member identifier.
            rhs = node.child_by_field_name("name")
            if rhs is not None and rhs.type == "generic_name":
                for gc in reversed(rhs.named_children):
                    if gc.type == "type_argument_list":
                        todo.append(gc)
            expr = node.child_by_field_name("expression")
            if expr is not None:
                todo.append(expr)
            continue
        if kind == "identifier":
            if _is_non_type_identifier(node):
                continue
            value = node_text(node)
            if value and value[0].isupper() and value not in type_params:
                simple.append(value)
            continue
        todo.extend(reversed(node.named_children))

    return unique_strings(iter(simple)), qualified


def _referenced_type_names(root: Node) -> list[str]:
    return _type_references(root)[0]


def _expand_aliases(
    qualified: list[tuple[str, int]],
    usings: list[CSharpUsing],
) -> list[tuple[str, int]]:
    aliases = {u.alias: u.target for u in usings if u.alias is not None}
    if not aliases:
        return qualified
    expanded: list[tuple[str, int]] = []
    for dotted, line in qualified:
        head, sep, rest = dotted.partition(".")
        if sep and head in aliases:
            expanded.append((f"{aliases[head]}.{rest}", line))
        else:
            expanded.append((dotted, line))
    return expanded


def csharp_file_scope(content: str) -> CSharpFileScope:
    from tree_sitter import Parser

    root = Parser(_csharp_language()).parse(content.encode("utf-8")).root_node
    raw_declarations = list(_declarations(root))
    declarations = [
        (namespace, enclosing, name, _is_partial(node))
        for namespace, enclosing, node in raw_declarations
        if (name := node_text(node.child_by_field_name("name")))
    ]
    namespaces = unique_strings(namespace or "." for namespace, _enclosing, _name, _partial in declarations)
    usings = _usings(root)
    plain = [using for using in usings if using.alias is None and not using.is_static]
    inner = tuple(unique_strings(using.target for using in plain if using.inner))
    outer = tuple(unique_strings(using.target for using in plain if not using.inner))
    chains = [_namespace_chain("" if namespace == "." else namespace) for namespace in namespaces or ["."]]
    ordered = len(chains) == 1
    if ordered:
        own, *enclosing_ns = chains[0]
        levels = [(own,), inner, *((namespace,) for namespace in enclosing_ns), outer]
    else:
        levels = [tuple(dict.fromkeys(name for chain in chains for name in chain)), inner, outer]
    simple_refs, raw_qualified = _type_references(root)
    qualified_refs = _expand_aliases(raw_qualified, usings)
    qualified_set = frozenset(name for name, _line in qualified_refs)
    declared_short = {name for _ns, _enc, name, _partial in declarations}
    declared_entity_names = {_entity_type_name(enc, name) for _ns, enc, name, _partial in declarations}
    return CSharpFileScope(
        declared=tuple(
            (_full_type_name(namespace, enclosing, name), partial)
            for namespace, enclosing, name, partial in declarations
        ),
        levels=tuple(level for level in levels if level),
        ordered=ordered,
        global_usings=tuple(unique_strings(using.target for using in plain if using.is_global)),
        explicit=frozenset(
            {using.target for using in usings if using.alias is not None or using.is_static} | qualified_set
        ),
        referenced=frozenset(simple_refs) - declared_short,
        qualified=qualified_set - declared_entity_names,
        extension_methods=_extension_methods(raw_declarations),
        invoked_members=_invoked_members(root),
    )


def csharp_use_positions(path: str, content: str) -> list[UsePayload]:
    """Every use site of a C# file, for the positions `usages` and `entity --positions` list."""
    del path
    from tree_sitter import Parser

    root = Parser(_csharp_language()).parse(content.encode("utf-8")).root_node
    return use_sites(root)


def parse_csharp_treesitter(
    path: str,
    content: str,
    repo: str,
    mtime: float,
) -> FileResult:
    from tree_sitter import Parser

    root = Parser(_csharp_language()).parse(content.encode("utf-8")).root_node
    declarations = list(_declarations(root))
    type_entity_nodes: list[tuple[Entity, Node]] = []
    entities: list[Entity] = []
    declared_names: set[str] = set()
    for _namespace, enclosing, node in declarations:
        entity = _entity(node, enclosing)
        if entity is None:
            continue
        type_entity_nodes.append((entity, node))
        entities.append(entity)
        declared_names.add(entity.name)
        short = node_text(node.child_by_field_name("name"))
        if short:
            declared_names.add(short)
        entities.extend(_method_entities(node, entity.name))

    namespace = declarations[0][0] if declarations else ""
    usings = _usings(root)
    simple_refs, raw_qualified = _type_references(root)
    qualified_refs = _expand_aliases(raw_qualified, usings)
    referenced_types = [
        name
        for name in simple_refs
        if name not in declared_names
    ]

    imports: list[str] = []
    imported_names: list[ImportedName] = []
    import_lines: dict[str, list[int]] = {}
    for using in usings:
        imports.append(using.target)
        add_import_line(import_lines, using.target, using.line)
        if using.alias is not None or using.is_static:
            original = using.target.rsplit(".", 1)[-1]
            imported_names.append(ImportedName(
                local_name=using.alias or original,
                original_name=original,
                module=using.target,
                line=using.line,
            ))
            continue
        for type_name in referenced_types:
            candidate = f"{using.target}.{type_name}"
            imports.append(candidate)
            add_import_line(import_lines, candidate, using.line)
            imported_names.append(ImportedName(
                local_name=type_name,
                original_name=type_name,
                module=candidate,
                line=using.line,
            ))

    # Fully-qualified type references (e.g. `Demo.Domain.Money`, `Demo.Shared.Clock.Now`)
    # and nested type references (`Outer.Inner`) with or without a `using`.
    seen_qualified: set[str] = set()
    for qname, qline in qualified_refs:
        if qname in declared_names:
            continue
        imports.append(qname)
        add_import_line(import_lines, qname, qline)
        if qname not in seen_qualified:
            seen_qualified.add(qname)
            short_q = qname.rsplit(".", 1)[-1]
            imported_names.append(ImportedName(
                local_name=short_q,
                original_name=short_q,
                module=qname,
                line=qline,
            ))
            # Also pair with in-scope namespaces for `Outer.Inner` nested types.
            for using in usings:
                if using.alias is not None or using.is_static:
                    continue
                candidate = f"{using.target}.{qname}"
                imports.append(candidate)
                add_import_line(import_lines, candidate, using.line)
            for enclosing in _namespace_chain(namespace):
                if enclosing:
                    imports.append(f"{enclosing}.{qname}")

    # The own namespace, the namespaces that enclose it and the global one: which of them a name binds to is
    # decided where the declarations of every file are known (BoundCSharpLanguage).
    for enclosing in _namespace_chain(namespace):
        for type_name in referenced_types:
            candidate = f"{enclosing}.{type_name}" if enclosing else type_name
            imports.append(candidate)
            imported_names.append(ImportedName(
                local_name=type_name,
                original_name=type_name,
                module=candidate,
            ))

    entity_payloads = [entity.to_dict() for entity in entities]
    exports_abstract = [
        entity.name
        for entity, node in type_entity_nodes
        if entity.kind == "interface"
        or _has_modifier(node, "abstract")
    ]
    bases = unique_strings(
        base for entity, _node in type_entity_nodes for base in entity.bases
    )
    validation = validation_evidence(
        root,
        content,
        frozenset(using.target for using in usings if using.alias is None and not using.is_static),
        {using.alias: using.target for using in usings if using.alias is not None},
    )
    return FileResult(
        path=path,
        language="csharp",
        repo=repo,
        mtime=mtime,
        content_hash=file_hash(path),
        imports=unique_strings(iter(imports)),
        exports_abstract=exports_abstract,
        implements=bases,
        extends=bases,
        purpose=infer_purpose(path, content, "csharp", entity_payloads),
        naming_convention=detect_naming(path),
        has_validation=bool(validation),
        entities=entity_payloads,
        imported_names=[item.to_dict() for item in imported_names],
        exported_names=[entity.name for entity, _node in type_entity_nodes],
        import_lines=import_lines,
        bindings=module_bindings(root),
        uses=use_sites(root),
        validation_evidence=validation,
    )
