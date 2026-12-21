"""Vue Single-File Component (.vue) `<script>` / `<script setup>` / `<template>` orchestrator."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Mapping, Optional, Sequence

if TYPE_CHECKING:
    from tree_sitter import Node

from ..interface import (
    BindingPayload, Entity, EntityPayload, FileResult,
    ImportedNamePayload, SourceRelationPayload, UsePayload,
)
from ..purpose import infer_purpose
from ..source import add_import_line, detect_naming, file_hash
from ..typescript.parser import (
    _node_text, _ts_lang, _tsx_lang, parse_typescript_treesitter, typescript_use_positions,
)
from .ast_utils import blank_preserving_newlines, call_args, call_callee_name, line_starts, offset_to_line_col, unwrap_expr
from .template_expr import TemplateAnalysisSink, analyze_tag_directives, analyze_template_expression, resolve_tag_or_dynamic_is
from .template_scan import SfcBlock, scan_sfc, scan_template
from .vuex_calls import extract_vuex_file_facts


@dataclass
class _SfcAccumulator:
    imports: list[str] = field(default_factory=list)
    import_lines: dict[str, list[int]] = field(default_factory=dict)
    import_forms: dict[str, str] = field(default_factory=dict)
    exports_abstract: list[str] = field(default_factory=list)
    implements_list: list[str] = field(default_factory=list)
    extends_list: list[str] = field(default_factory=list)
    entities: list[EntityPayload] = field(default_factory=list)
    imported_names: list[ImportedNamePayload] = field(default_factory=list)
    exported_names: list[str] = field(default_factory=list)
    bindings: list[BindingPayload] = field(default_factory=list)
    uses: list[UsePayload] = field(default_factory=list)
    full_position_uses: list[UsePayload] = field(default_factory=list)
    relations: list[SourceRelationPayload] = field(default_factory=list)
    registered_components: dict[str, tuple[str, int, int]] = field(default_factory=dict)
    setup_bindings: set[str] = field(default_factory=set)
    vuex: dict[str, Any] = field(default_factory=dict)
    has_validation: bool = False
    validation_ev: str = ""
    any_ts: bool = False


def _virtual_script_path(vue_path: str, lang_attr: Optional[str]) -> str:
    stem = vue_path[: -len(".vue")] if vue_path.endswith(".vue") else vue_path
    lang = (lang_attr or "js").strip().lower()
    if lang == "tsx":
        return stem + ".tsx"
    if lang in ("ts", "typescript"):
        return stem + ".ts"
    if lang == "jsx":
        return stem + ".jsx"
    return stem + ".js"


def _options_from_expr(expr: "Node | None", local_objects: Mapping[str, "Node"]) -> Optional["Node"]:
    e = unwrap_expr(expr)
    if e is None:
        return None
    if e.type == "object":
        return e
    if e.type == "identifier" and _node_text(e) in local_objects:
        return local_objects[_node_text(e)]
    if e.type == "call_expression" and call_callee_name(e) in ("defineComponent", "Vue.extend"):
        args = call_args(e)
        if args and args[0].type == "object":
            return args[0]
    return None


def _find_options_object(root: "Node") -> tuple[Optional["Node"], int]:
    local_objects: dict[str, "Node"] = {}
    for stmt in root.named_children:
        if stmt.type in ("lexical_declaration", "variable_declaration"):
            _collect_local_options_vars(stmt, local_objects)
        elif stmt.type == "export_statement" and any(c.type == "default" for c in stmt.children):
            found = _default_export_options(stmt, local_objects)
            if found is not None:
                return found, stmt.start_point[0] + 1
    return None, 0


def _collect_local_options_vars(stmt: "Node", local_objects: dict[str, "Node"]) -> None:
    for decl in stmt.named_children:
        if decl.type != "variable_declarator":
            continue
        n_node = decl.child_by_field_name("name")
        v_node = _options_from_expr(decl.child_by_field_name("value"), local_objects)
        if n_node is not None and n_node.type == "identifier" and v_node is not None:
            local_objects[_node_text(n_node)] = v_node


def _default_export_options(stmt: "Node", local_objects: Mapping[str, "Node"]) -> Optional["Node"]:
    for child in stmt.named_children:
        if child.type == "comment":
            continue
        found = _options_from_expr(child, local_objects)
        if found is not None:
            return found
    return None


def _collect_component_registrations(val_node: "Node") -> dict[str, tuple[str, int, int]]:
    regs: dict[str, tuple[str, int, int]] = {}
    for c_item in val_node.named_children:
        if c_item.type == "shorthand_property_identifier":
            ident = _node_text(c_item)
            if ident:
                regs[ident] = (ident, c_item.start_point[0] + 1, c_item.start_point[1] + 1)
        elif c_item.type == "pair":
            ck = c_item.child_by_field_name("key")
            cv = unwrap_expr(c_item.child_by_field_name("value"))
            if ck is not None and cv is not None and cv.type == "identifier":
                reg_tag = _node_text(ck).strip("'\"")
                ident = _node_text(cv)
                if reg_tag and ident:
                    regs[reg_tag] = (ident, c_item.start_point[0] + 1, c_item.start_point[1] + 1)
    return regs


def _collect_options_methods(val_node: "Node") -> tuple[list[str], list[EntityPayload]]:
    names: list[str] = []
    entities: list[EntityPayload] = []
    for m_item in val_node.named_children:
        mname = _options_method_name(m_item)
        if mname:
            names.append(mname)
            entities.append({"name": mname, "kind": "function", "line": m_item.start_point[0] + 1})
    return names, entities


def _options_method_name(m_item: "Node") -> str:
    if m_item.type == "method_definition":
        mn = m_item.child_by_field_name("name")
        return _node_text(mn).strip("'\"") if mn is not None else ""
    if m_item.type == "pair":
        mk = m_item.child_by_field_name("key")
        mv = unwrap_expr(m_item.child_by_field_name("value"))
        if mk is not None and mv is not None and mv.type in ("arrow_function", "function_expression", "function"):
            return _node_text(mk).strip("'\"")
    return ""


def extract_options_api_facts(
    root: "Node", default_stem: str,
) -> tuple[list[EntityPayload], dict[str, tuple[str, int, int]]]:
    """Extract Options API component/method entities and `components: { ... }` registrations."""
    options_obj, export_line = _find_options_object(root)
    if options_obj is None:
        return [], {}

    comp_name = default_stem
    comp_line = export_line or (options_obj.start_point[0] + 1)
    method_entities: list[EntityPayload] = []
    method_names: list[str] = []
    registrations: dict[str, tuple[str, int, int]] = {}

    for child in options_obj.named_children:
        if child.type != "pair":
            continue
        key_node = child.child_by_field_name("key")
        val_node = unwrap_expr(child.child_by_field_name("value"))
        if key_node is None or val_node is None:
            continue
        key = _node_text(key_node).strip("'\"")
        if key == "name" and val_node.type == "string":
            raw = _node_text(val_node).strip("'\"")
            if raw:
                comp_name = raw
                comp_line = child.start_point[0] + 1
        elif key == "components" and val_node.type == "object":
            registrations.update(_collect_component_registrations(val_node))
        elif key == "methods" and val_node.type == "object":
            m_names, m_ents = _collect_options_methods(val_node)
            method_names.extend(m_names)
            method_entities.extend(m_ents)

    comp_entity = Entity(comp_name, "class", comp_line, method_names, [], []).to_dict()
    return [comp_entity, *method_entities], registrations


def _append_unique(target: list[str], items: Sequence[str]) -> None:
    seen = set(target)
    for item in items:
        if item not in seen:
            seen.add(item)
            target.append(item)


def _merge_import_metadata(acc: _SfcAccumulator, sub: FileResult) -> None:
    _append_unique(acc.imports, sub.imports)
    for spec, lines in sub.import_lines.items():
        for ln in lines:
            add_import_line(acc.import_lines, spec, ln)
    for spec, form in sub.import_forms.items():
        if spec in acc.import_forms and acc.import_forms[spec] != form:
            acc.import_forms.pop(spec, None)
        elif spec not in acc.import_forms:
            acc.import_forms[spec] = form


def _merge_sub_result(acc: _SfcAccumulator, sub: FileResult) -> None:
    _merge_import_metadata(acc, sub)
    _append_unique(acc.exports_abstract, sub.exports_abstract)
    _append_unique(acc.exported_names, sub.exported_names)
    acc.implements_list.extend(sub.implements)
    acc.extends_list.extend(sub.extends)
    acc.entities.extend(sub.entities)
    acc.imported_names.extend(sub.imported_names)
    acc.bindings.extend(sub.bindings)
    acc.uses.extend(sub.uses)
    if sub.has_validation and sub.validation_evidence:
        acc.has_validation = True
        acc.validation_ev = sub.validation_evidence


def _merge_vuex_payload(target: dict[str, Any], incoming: Mapping[str, Any]) -> None:
    for key in ("stores", "calls"):
        if key in incoming:
            target.setdefault(key, []).extend(incoming[key])
    for key in ("modules", "objects"):
        if key in incoming:
            target.setdefault(key, {}).update(incoming[key])


def _process_script_block(
    block: SfcBlock, path: str, content: str, repo: str, mtime: float,
    starts: Sequence[int], file_stem: str, full_uses: bool, acc: _SfcAccumulator,
) -> None:
    from tree_sitter import Parser as _TsParser

    src_attr = block.attrs.get("src")
    if src_attr:
        line_no, _ = offset_to_line_col(starts, block.open_offset)
        if src_attr not in acc.imports:
            acc.imports.append(src_attr)
        add_import_line(acc.import_lines, src_attr, line_no)
    if block.content_end <= block.content_start:
        return

    lang_attr = block.attrs.get("lang")
    if (lang_attr or "").lower() in ("ts", "tsx", "typescript"):
        acc.any_ts = True
    vpath = _virtual_script_path(path, lang_attr)
    masked = (
        blank_preserving_newlines(content[: block.content_start])
        + content[block.content_start : block.content_end]
        + blank_preserving_newlines(content[block.content_end :])
    )
    sub = parse_typescript_treesitter(vpath, masked, repo, mtime, content_hash="")
    _merge_sub_result(acc, sub)
    if full_uses:
        acc.full_position_uses.extend(typescript_use_positions(vpath, masked))

    ts_lang = _tsx_lang() if vpath.endswith((".tsx", ".jsx", ".js")) else _ts_lang()
    root = _TsParser(ts_lang).parse(masked.encode("utf-8")).root_node
    if "setup" in block.attrs:
        acc.setup_bindings.update(imp["local"] for imp in sub.imported_names)
        acc.setup_bindings.update(ent["name"] for ent in sub.entities)
    else:
        _apply_options_api(root, file_stem, acc)
    _merge_vuex_payload(acc.vuex, extract_vuex_file_facts(root, masked))


def _apply_options_api(root: "Node", file_stem: str, acc: _SfcAccumulator) -> None:
    opt_entities, opt_regs = extract_options_api_facts(root, file_stem)
    existing_names = {e["name"] for e in acc.entities}
    for oe in opt_entities:
        if oe["name"] not in existing_names:
            acc.entities.append(oe)
            existing_names.add(oe["name"])
    if opt_entities and opt_entities[0]["name"] not in acc.exported_names:
        acc.exported_names.insert(0, opt_entities[0]["name"])
    acc.registered_components.update(opt_regs)


def _process_template_blocks(
    blocks: Sequence[SfcBlock], content: str, starts: Sequence[int],
    imported_by_local: Mapping[str, ImportedNamePayload],
    acc: _SfcAccumulator, diagnostics: list[dict[str, Any]],
) -> TemplateAnalysisSink:
    sink = TemplateAnalysisSink(binds=[], uses=[], vuex_calls=[])
    expr_lang = _ts_lang() if acc.any_ts else _tsx_lang()
    setup_frozen = frozenset(acc.setup_bindings)

    for block in blocks:
        if block.tag != "template":
            continue
        t_tags, t_interps, t_diags = scan_template(content, block.content_start, block.content_end, starts)
        diagnostics.extend(t_diags)
        for t_tag in t_tags:
            tag_line, tag_col = offset_to_line_col(starts, t_tag.offset)
            resolved = resolve_tag_or_dynamic_is(t_tag, acc.registered_components, setup_frozen, imported_by_local)
            if resolved is not None:
                local_ident, mod_spec, _ = resolved
                acc.import_forms.pop(mod_spec, None)
                acc.relations.append({"target": mod_spec, "relation": "renders", "line": tag_line, "symbol": local_ident})
                sink.uses.append({"path": [local_ident], "at": [[tag_line, tag_col]], "kind": "render"})
            analyze_tag_directives(t_tag, starts, expr_lang, sink)
        for interp in t_interps:
            analyze_template_expression(
                interp.expr, interp.offset, "interpolation", interp.scoped_vars, starts, expr_lang, sink
            )
    return sink


def _deduplicate_diagnostics(diagnostics: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    unique: list[dict[str, Any]] = []
    seen: set[tuple[int, str]] = set()
    for d in diagnostics:
        key = (int(d["line"]), str(d["message"]))
        if key not in seen:
            seen.add(key)
            unique.append(d)
    return unique


def _parse_sfc_core(
    path: str, content: str, repo: str, mtime: float, full_uses: bool,
) -> tuple[FileResult, list[UsePayload]]:
    starts = line_starts(content)
    blocks, diagnostics = scan_sfc(content, starts)
    acc = _SfcAccumulator()
    file_stem = os.path.splitext(os.path.basename(path))[0]

    for block in blocks:
        if block.tag == "script":
            _process_script_block(block, path, content, repo, mtime, starts, file_stem, full_uses, acc)

    if not any(e["kind"] == "class" for e in acc.entities):
        acc.entities.insert(0, Entity(file_stem, "class", 1, [], [], []).to_dict())
        if file_stem not in acc.exported_names:
            acc.exported_names.insert(0, file_stem)

    imported_by_local = {imp["local"]: imp for imp in acc.imported_names}
    for _reg_tag, (local_ident, reg_line, _reg_col) in sorted(acc.registered_components.items()):
        imp = imported_by_local.get(local_ident)
        if imp is not None:
            acc.import_forms.pop(imp["module"], None)
            acc.relations.append({"target": imp["module"], "relation": "registers", "line": reg_line, "symbol": local_ident})

    sink = _process_template_blocks(blocks, content, starts, imported_by_local, acc, diagnostics)
    if sink.vuex_calls:
        acc.vuex.setdefault("calls", []).extend(sink.vuex_calls)
    acc.uses.extend(sink.uses)
    if full_uses:
        acc.full_position_uses.extend(sink.uses)

    unique_diags = _deduplicate_diagnostics(diagnostics)
    purpose = infer_purpose(path, content, "tsx", acc.entities)
    result = FileResult(
        path=path, language="vue", repo=repo, mtime=mtime, content_hash=file_hash(path),
        imports=acc.imports, exports_abstract=acc.exports_abstract,
        implements=acc.implements_list, extends=acc.extends_list,
        purpose="UI component" if purpose == "general module" else purpose,
        naming_convention=detect_naming(path), has_validation=acc.has_validation,
        entities=acc.entities, imported_names=acc.imported_names,
        exported_names=acc.exported_names, relations=acc.relations,
        import_lines=acc.import_lines, import_forms=acc.import_forms,
        bindings=acc.bindings, uses=acc.uses, validation_evidence=acc.validation_ev,
        template_binds=sink.binds, diagnostics=unique_diags,
        incomplete="template-parse-error" if unique_diags else "", vuex=acc.vuex,
    )
    return result, acc.full_position_uses


def parse_vue_sfc(path: str, content: str, repo: str, mtime: float) -> FileResult:
    """Parse one Vue Single-File Component into the shared `FileResult` contract."""
    result, _ = _parse_sfc_core(path, content, repo, mtime, full_uses=False)
    return result


def vue_use_positions(path: str, content: str) -> list[UsePayload]:
    """Return every script and template symbol use site with 1-based `(line, col)` positions."""
    _, full_uses = _parse_sfc_core(path, content, "", 0.0, full_uses=True)
    return full_uses
