"""Vue Single-File Component (.vue) `<script>` / `<script setup>` / `<template>` orchestrator."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Mapping, Optional, Sequence

from ..interface import (
    BindingPayload, Entity, EntityPayload, FileResult,
    ImportedNamePayload, SourceRelationPayload, UsePayload,
)
from ..purpose import infer_purpose
from ..source import add_import_line, detect_naming, file_hash
from ..typescript.parser import (
    _ts_lang, _tsx_lang, parse_typescript_treesitter, typescript_use_positions,
)
from .ast_utils import blank_preserving_newlines, line_starts, offset_to_line_col
from .options_calls import extract_options_api_facts
from .template_expr import (
    _NATIVE_HTML_SVG_TAGS,
    TemplateAnalysisSink,
    analyze_tag_directives,
    analyze_template_expression,
    resolve_tag_or_dynamic_is,
)

_VUE_BUILTIN_TAGS: frozenset[str] = frozenset(
    {
        "component",
        "slot",
        "template",
        "transition",
        "transition-group",
        "transitiongroup",
        "keep-alive",
        "keepalive",
        "teleport",
        "suspense",
    }
)


def _is_unresolved_component_tag(tag_name: str) -> bool:
    if not tag_name:
        return False
    lowered = tag_name.lower()
    if lowered in _VUE_BUILTIN_TAGS:
        return False
    if lowered in _NATIVE_HTML_SVG_TAGS and tag_name == lowered:
        return False
    return True
from .template_scan import SfcBlock, scan_sfc, scan_template
from .vuex_calls import extract_vuex_file_facts

if TYPE_CHECKING:
    from tree_sitter import Node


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
    first_script_line: int = 0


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


def _append_unique(target: list[str], items: Sequence[str]) -> None:
    seen = set(target)
    for item in items:
        if item not in seen:
            seen.add(item)
            target.append(item)


def _clamp_entities_to_script(entities: Sequence[EntityPayload], max_end_line: int) -> list[EntityPayload]:
    clamped: list[EntityPayload] = []
    for ent in entities:
        copy = dict(ent)
        start_ln = int(copy.get("line", 1) or 1)
        raw_end = int(copy.get("end_line", start_ln) or start_ln)
        copy["end_line"] = max(start_ln, min(max_end_line, raw_end))
        clamped.append(copy)  # type: ignore[arg-type]
    return clamped


def _filter_resolved_this_uses(
    uses: Sequence[UsePayload], resolved_sites: set[tuple[str, int, int]],
) -> list[UsePayload]:
    if not resolved_sites:
        return list(uses)
    kept: list[UsePayload] = []
    for use in uses:
        member = use.get("member")
        at = use.get("at")
        if member and at and (member, at[-1][0], at[-1][1]) in resolved_sites:
            continue
        kept.append(use)
    return kept


def _upgrade_registration_uses(
    uses: list[UsePayload], reg_sites: Mapping[tuple[str, int, int], None],
) -> None:
    if not reg_sites:
        return
    seen_reg: set[tuple[str, int, int]] = set()
    for use in uses:
        path = use.get("path") or []
        at = use.get("at") or []
        if len(path) == 1 and len(at) == 1 and not use.get("member"):
            key = (path[0], at[0][0], at[0][1])
            if key in reg_sites and not use.get("kind"):
                use["kind"] = "register"
                seen_reg.add(key)
    for ident, ln, col in reg_sites:
        if (ident, ln, col) not in seen_reg:
            uses.append({"path": [ident], "at": [[ln, col]], "kind": "register"})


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


def _merge_sub_result(acc: _SfcAccumulator, sub: FileResult, script_end_line: int) -> None:
    _merge_import_metadata(acc, sub)
    _append_unique(acc.exports_abstract, sub.exports_abstract)
    _append_unique(acc.exported_names, sub.exported_names)
    acc.implements_list.extend(sub.implements)
    acc.extends_list.extend(sub.extends)
    acc.entities.extend(_clamp_entities_to_script(sub.entities, script_end_line))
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

    open_line, _ = offset_to_line_col(starts, block.open_offset)
    if not acc.first_script_line:
        acc.first_script_line = open_line
    src_attr = block.attrs.get("src")
    if src_attr:
        if src_attr not in acc.imports:
            acc.imports.append(src_attr)
        add_import_line(acc.import_lines, src_attr, open_line)
    if block.content_end <= block.content_start:
        return

    script_end_line, _ = offset_to_line_col(starts, max(block.content_start, block.content_end - 1))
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
    _merge_sub_result(acc, sub, script_end_line)
    if full_uses:
        acc.full_position_uses.extend(typescript_use_positions(vpath, masked))

    ts_lang = _tsx_lang() if vpath.endswith((".tsx", ".jsx", ".js")) else _ts_lang()
    root = _TsParser(ts_lang).parse(masked.encode("utf-8")).root_node
    if "setup" in block.attrs:
        acc.setup_bindings.update(imp["local"] for imp in sub.imported_names)
        acc.setup_bindings.update(ent["name"] for ent in sub.entities)
    else:
        _apply_options_api(root, path, file_stem, script_end_line, full_uses, acc)
    _merge_vuex_payload(acc.vuex, extract_vuex_file_facts(root, masked))


def _apply_options_api(
    root: "Node", path: str, file_stem: str, script_end_line: int, full_uses: bool, acc: _SfcAccumulator,
) -> None:
    opt = extract_options_api_facts(root, file_stem, script_end_line)
    existing_names = {e["name"] for e in acc.entities}
    for oe in opt.entities:
        if oe["name"] not in existing_names:
            acc.entities.append(oe)
            existing_names.add(oe["name"])
    if opt.entities and opt.entities[0]["name"] not in acc.exported_names:
        acc.exported_names.insert(0, opt.entities[0]["name"])
    acc.registered_components.update(opt.registrations)
    if opt.resolved_this_sites:
        acc.uses = _filter_resolved_this_uses(acc.uses, opt.resolved_this_sites)
        if full_uses:
            acc.full_position_uses = _filter_resolved_this_uses(acc.full_position_uses, opt.resolved_this_sites)
    acc.uses.extend(opt.local_uses)
    if full_uses:
        acc.full_position_uses.extend(opt.local_uses)
    for caller, callee, ln in opt.local_calls:
        acc.relations.append(
            {"target": path, "relation": "calls", "source_entity": caller, "target_entity": callee, "line": ln}
        )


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
            name_off = min(t_tag.offset + 1, max(0, len(content) - 1))
            tag_line, tag_col = offset_to_line_col(starts, name_off)
            resolved = resolve_tag_or_dynamic_is(t_tag, acc.registered_components, setup_frozen, imported_by_local)
            if resolved is not None:
                local_ident, mod_spec, _ = resolved
                acc.import_forms.pop(mod_spec, None)
                acc.relations.append({"target": mod_spec, "relation": "renders", "line": tag_line, "symbol": local_ident})
                sink.uses.append({"path": [local_ident], "at": [[tag_line, tag_col]], "kind": "render"})
            elif _is_unresolved_component_tag(t_tag.name):
                acc.relations.append(
                    {
                        "target": f"__vue_unresolved_tag__:{t_tag.name}",
                        "relation": "unresolved-template-tag",
                        "line": tag_line,
                        "symbol": t_tag.name,
                    }
                )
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


def _ensure_component_default_export(acc: _SfcAccumulator, file_stem: str) -> None:
    comp_ent = next((e for e in acc.entities if e["kind"] == "class"), None)
    if comp_ent is None:
        anchor_ln = acc.first_script_line or 1
        comp_ent = Entity(file_stem, "class", anchor_ln, [], [], [], end_line=anchor_ln, synthetic=True).to_dict()
        acc.entities.insert(0, comp_ent)
    comp_name = comp_ent["name"]
    if comp_name not in acc.exported_names:
        acc.exported_names.insert(0, comp_name)
    if not any(b.get("local") == "default" and b.get("export") for b in acc.bindings):
        acc.bindings.append({"local": "default", "module": "", "name": comp_name, "export": True, "scope": False})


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

    _ensure_component_default_export(acc, file_stem)
    imported_by_local = {imp["local"]: imp for imp in acc.imported_names}
    reg_sites: dict[tuple[str, int, int], None] = {}
    for _reg_tag, (local_ident, reg_line, reg_col) in sorted(acc.registered_components.items()):
        imp = imported_by_local.get(local_ident)
        if imp is not None:
            acc.import_forms.pop(imp["module"], None)
            acc.relations.append({"target": imp["module"], "relation": "registers", "line": reg_line, "symbol": local_ident})
            reg_sites[(local_ident, reg_line, reg_col)] = None
    _upgrade_registration_uses(acc.uses, reg_sites)
    if full_uses:
        _upgrade_registration_uses(acc.full_position_uses, reg_sites)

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
