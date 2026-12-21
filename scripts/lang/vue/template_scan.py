"""Linear-time HTML5/Vue SFC block tokenizer and `<template>` tag/mustache scanner."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Optional, Sequence

from .ast_utils import offset_to_line_col

HTML_VOID_ELEMENTS: frozenset[str] = frozenset(
    {
        "area", "base", "br", "col", "embed", "hr", "img", "input",
        "link", "meta", "param", "source", "track", "wbr",
    }
)

_ATTR_RE = re.compile(
    r"""([:@#A-Za-z_][A-Za-z0-9_:.\-\[\]]*)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+)))?""",
    re.S,
)
_TAG_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_:\-]*")
_VFOR_SPLIT_RE = re.compile(r"\s+(?:in|of)\s+", re.S)
_IDENT_RE = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")


@dataclass(frozen=True)
class AttrToken:
    name: str
    value: Optional[str]
    name_offset: int
    value_offset: int


@dataclass(frozen=True)
class SfcBlock:
    tag: str
    attrs: dict[str, Optional[str]]
    open_offset: int
    content_start: int
    content_end: int
    closed: bool


@dataclass(frozen=True)
class TemplateTag:
    name: str
    offset: int
    attrs: tuple[AttrToken, ...]
    scoped_vars: frozenset[str]


@dataclass(frozen=True)
class TemplateInterpolation:
    expr: str
    offset: int
    scoped_vars: frozenset[str]


def vfor_bound_vars(expr: str) -> tuple[frozenset[str], Optional[tuple[str, int]]]:
    """Split `lhs in rhs` / `lhs of rhs` -> `(bound_var_names, (rhs_expr, rhs_offset_in_expr))`."""
    match = _VFOR_SPLIT_RE.search(expr)
    if match is None:
        return frozenset(), None
    lhs = expr[: match.start()]
    rhs_start = match.end()
    names = frozenset(m.group(0) for m in _IDENT_RE.finditer(lhs) if m.group(0) not in ("const", "let", "var"))
    return names, (expr[rhs_start:], rhs_start)


def _vslot_bound_vars(expr: str) -> frozenset[str]:
    return frozenset(m.group(0) for m in _IDENT_RE.finditer(expr) if m.group(0) not in ("true", "false", "null"))


def _diag(starts: Sequence[int], offset: int, message: str) -> dict[str, Any]:
    line, col = offset_to_line_col(starts, offset)
    return {"kind": "template-parse-error", "message": message, "line": line, "column": col}


def _read_tag_end(content: str, start: int) -> tuple[int, bool]:
    """Find closing `>` of an opening tag starting after `<tagName`, respecting attribute quotes."""
    idx = start
    quote = ""
    n = len(content)
    while idx < n:
        ch = content[idx]
        if quote:
            if ch == quote:
                quote = ""
        elif ch in ("'", '"'):
            quote = ch
        elif ch == ">":
            k = idx - 1
            while k >= start and content[k].isspace():
                k -= 1
            return idx, (k >= start and content[k] == "/")
        idx += 1
    return -1, False


def _parse_attrs(content: str, start: int, end: int) -> tuple[AttrToken, ...]:
    raw = content[start:end].rstrip()
    if raw.endswith("/"):
        raw = raw[:-1]
    tokens: list[AttrToken] = []
    for match in _ATTR_RE.finditer(raw):
        val, val_offset = _matched_attr_value(match, start)
        tokens.append(AttrToken(match.group(1), val, start + match.start(1), val_offset))
    return tuple(tokens)


def _matched_attr_value(match: re.Match[str], base: int) -> tuple[Optional[str], int]:
    for group_idx in (2, 3, 4):
        group_val = match.group(group_idx)
        if group_val is not None:
            return group_val, base + match.start(group_idx)
    return None, base + match.start(1)


def _find_raw_block_close(content: str, start: int, tag_lower: str) -> tuple[int, int]:
    """Find `</script>` or `</style>` using the HTML5 / Vue SFC rawtext end-tag rule."""
    n = len(content)
    match = re.compile(rf"</{re.escape(tag_lower)}(?=[\s>/])", re.I).search(content, start)
    if match is None:
        return n, -1
    gt = content.find(">", match.end())
    return (n, -1) if gt == -1 else (match.start(), gt + 1)


def _next_lt_outside_mustache(content: str, start: int, end: int) -> int:
    """Next `<` before `end` that does not lie inside a `{{ ... }}` mustache interpolation."""
    cursor = start
    while cursor < end:
        lt_pos = content.find("<", cursor, end)
        if lt_pos == -1:
            return -1
        m_open = content.find("{{", cursor, lt_pos)
        if m_open == -1:
            return lt_pos
        m_close = content.find("}}", m_open + 2, end)
        if m_close == -1:
            return -1
        if m_close + 2 <= lt_pos:
            return lt_pos
        cursor = m_close + 2
    return -1


def _find_nested_block_close(content: str, start: int, tag_lower: str) -> tuple[int, int, bool]:
    """Scan nested `<template>` or custom block until matching closing tag."""
    n = len(content)
    depth = 1
    scan = start
    while scan < n:
        lt = _next_lt_outside_mustache(content, scan, n)
        if lt == -1:
            break
        if content.startswith("<!--", lt):
            end_c = content.find("-->", lt + 4)
            scan = n if end_c == -1 else end_c + 3
            continue
        if lt + 1 < n and content[lt + 1] == "/":
            depth, scan, closed_at = _step_nested_close(content, lt, tag_lower, depth)
            if closed_at != -1:
                return lt, closed_at, True
            continue
        depth, scan, ok = _step_nested_open(content, lt, tag_lower, depth)
        if not ok:
            break
    return n, n, False


def _step_nested_close(content: str, lt: int, tag_lower: str, depth: int) -> tuple[int, int, int]:
    cm = _TAG_NAME_RE.match(content, lt + 2)
    if cm and cm.group(0).lower() == tag_lower:
        end_gt = content.find(">", cm.end())
        if end_gt != -1:
            new_depth = depth - 1
            return (new_depth, end_gt + 1, end_gt + 1 if new_depth == 0 else -1)
    return depth, lt + 2, -1


def _step_nested_open(content: str, lt: int, tag_lower: str, depth: int) -> tuple[int, int, bool]:
    om = _TAG_NAME_RE.match(content, lt + 1)
    if om is None:
        return depth, lt + 1, True
    inner_gt, inner_self = _read_tag_end(content, om.end())
    if inner_gt == -1:
        return depth, inner_gt, False
    next_depth = depth + 1 if (om.group(0).lower() == tag_lower and not inner_self) else depth
    return next_depth, inner_gt + 1, True


def scan_sfc(content: str, starts: Sequence[int]) -> tuple[list[SfcBlock], list[dict[str, Any]]]:
    """Scan top-level SFC blocks and report top-level tag diagnostics."""
    blocks: list[SfcBlock] = []
    diagnostics: list[dict[str, Any]] = []
    idx = 0
    n = len(content)

    while idx < n:
        if content[idx].isspace():
            idx += 1
            continue
        if content.startswith("<!--", idx):
            end_c = content.find("-->", idx + 4)
            if end_c == -1:
                diagnostics.append(_diag(starts, idx, "Unclosed HTML comment."))
                break
            idx = end_c + 3
            continue
        if content[idx] != "<":
            nxt = content.find("<", idx)
            idx = n if nxt == -1 else nxt
            continue
        if idx + 1 < n and content[idx + 1] == "/":
            diagnostics.append(_diag(starts, idx, "Invalid end tag."))
            gt = content.find(">", idx + 2)
            idx = n if gt == -1 else gt + 1
            continue
        idx = _read_sfc_open_block(content, idx, starts, blocks, diagnostics)
    return blocks, diagnostics


def _read_sfc_open_block(
    content: str,
    idx: int,
    starts: Sequence[int],
    blocks: list[SfcBlock],
    diagnostics: list[dict[str, Any]],
) -> int:
    n = len(content)
    tag_match = _TAG_NAME_RE.match(content, idx + 1)
    if tag_match is None:
        return idx + 1
    tag_lower = tag_match.group(0).lower()
    gt_pos, self_closing = _read_tag_end(content, tag_match.end())
    if gt_pos == -1:
        diagnostics.append(_diag(starts, idx, "Unclosed start tag."))
        return n
    attr_map = {tok.name.lower(): tok.value for tok in _parse_attrs(content, tag_match.end(), gt_pos)}
    c_start = gt_pos + 1
    if self_closing:
        blocks.append(SfcBlock(tag_lower, attr_map, idx, c_start, c_start, True))
        return c_start
    if tag_lower in ("script", "style"):
        c_end, next_idx = _find_raw_block_close(content, c_start, tag_lower)
        closed = next_idx != -1
        if not closed:
            diagnostics.append(_diag(starts, idx, "Element is missing end tag."))
        blocks.append(SfcBlock(tag_lower, attr_map, idx, c_start, c_end, closed))
        return n if not closed else next_idx

    c_end, next_idx, closed = _find_nested_block_close(content, c_start, tag_lower)
    if not closed:
        diagnostics.append(_diag(starts, idx, "Element is missing end tag."))
    blocks.append(SfcBlock(tag_lower, attr_map, idx, c_start, c_end, closed))
    return next_idx


def _scan_mustaches(
    content: str,
    text_start: int,
    text_end: int,
    scope: frozenset[str],
    out: list[TemplateInterpolation],
) -> None:
    cursor = text_start
    while cursor < text_end:
        open_m = content.find("{{", cursor, text_end)
        if open_m == -1:
            break
        close_m = content.find("}}", open_m + 2, text_end)
        if close_m == -1:
            break
        raw_expr = content[open_m + 2 : close_m]
        lead = len(raw_expr) - len(raw_expr.lstrip())
        expr = raw_expr.strip()
        if expr:
            out.append(TemplateInterpolation(expr, open_m + 2 + lead, scope))
        cursor = close_m + 2


def _extend_scope_from_attrs(base_scope: frozenset[str], attrs: Sequence[AttrToken]) -> frozenset[str]:
    scope = set(base_scope)
    for attr in attrs:
        aname = attr.name
        if (aname == "v-for" or aname.startswith("v-for.")) and attr.value:
            vvars, _ = vfor_bound_vars(attr.value)
            scope.update(vvars)
        elif (aname == "v-slot" or aname.startswith(("v-slot:", "#")) or aname == "slot-scope") and attr.value:
            scope.update(_vslot_bound_vars(attr.value))
    return frozenset(scope)


def _handle_template_close_tag(
    content: str,
    lt: int,
    end: int,
    starts: Sequence[int],
    stack: list[tuple[str, int, frozenset[str]]],
    diagnostics: list[dict[str, Any]],
) -> int:
    cm = _TAG_NAME_RE.match(content, lt + 2)
    gt = content.find(">", lt + 2, end)
    if cm is None or gt == -1:
        diagnostics.append(_diag(starts, lt, "Invalid end tag."))
        return end if gt == -1 else gt + 1
    close_name = cm.group(0)
    close_lower = close_name.lower()
    if close_lower in HTML_VOID_ELEMENTS:
        diagnostics.append(_diag(starts, lt, "Invalid end tag."))
        return gt + 1
    if stack and (stack[-1][0] == close_name or stack[-1][0].lower() == close_lower):
        stack.pop()
        return gt + 1
    diagnostics.append(_diag(starts, lt, "Invalid end tag."))
    for s_idx in range(len(stack) - 1, -1, -1):
        if stack[s_idx][0] == close_name or stack[s_idx][0].lower() == close_lower:
            del stack[s_idx:]
            break
    return gt + 1


def scan_template(
    content: str,
    start: int,
    end: int,
    starts: Sequence[int],
) -> tuple[list[TemplateTag], list[TemplateInterpolation], list[dict[str, Any]]]:
    """Scan `<template>` inner HTML/Vue tags, interpolations, scoped vars, and tag-balance diagnostics."""
    tags: list[TemplateTag] = []
    interpolations: list[TemplateInterpolation] = []
    diagnostics: list[dict[str, Any]] = []
    stack: list[tuple[str, int, frozenset[str]]] = []
    idx = start

    while idx < end:
        cur_scope = stack[-1][2] if stack else frozenset()
        lt = _next_lt_outside_mustache(content, idx, end)
        if lt == -1:
            _scan_mustaches(content, idx, end, cur_scope, interpolations)
            break
        if lt > idx:
            _scan_mustaches(content, idx, lt, cur_scope, interpolations)
        if content.startswith("<!--", lt):
            end_c = content.find("-->", lt + 4, end)
            if end_c == -1:
                diagnostics.append(_diag(starts, lt, "Unclosed HTML comment."))
                break
            idx = end_c + 3
            continue
        if lt + 1 < end and content[lt + 1] == "/":
            idx = _handle_template_close_tag(content, lt, end, starts, stack, diagnostics)
            continue
        idx = _handle_template_open_tag(content, lt, end, starts, cur_scope, stack, tags, diagnostics)

    for unclosed_tag, open_offset, _ in reversed(stack):
        diagnostics.append(_diag(starts, open_offset, f"Element <{unclosed_tag}> is missing end tag."))
    return tags, interpolations, diagnostics


def _handle_template_open_tag(
    content: str,
    lt: int,
    end: int,
    starts: Sequence[int],
    cur_scope: frozenset[str],
    stack: list[tuple[str, int, frozenset[str]]],
    tags: list[TemplateTag],
    diagnostics: list[dict[str, Any]],
) -> int:
    om = _TAG_NAME_RE.match(content, lt + 1)
    if om is None:
        return lt + 1
    tag_name = om.group(0)
    tag_lower = tag_name.lower()
    gt_pos, self_closing = _read_tag_end(content, om.end())
    if gt_pos == -1 or gt_pos >= end:
        diagnostics.append(_diag(starts, lt, "Unclosed start tag."))
        return end
    attrs = _parse_attrs(content, om.end(), gt_pos)
    frozen_scope = _extend_scope_from_attrs(cur_scope, attrs)
    tags.append(TemplateTag(tag_name, lt + 1, attrs, frozen_scope))

    if tag_lower in ("textarea", "script", "style") and not self_closing:
        _c_end, next_pos = _find_raw_block_close(content[:end], gt_pos + 1, tag_lower)
        if next_pos == -1:
            diagnostics.append(_diag(starts, lt, "Element is missing end tag."))
            return end
        return next_pos
    if not self_closing and tag_lower not in HTML_VOID_ELEMENTS:
        stack.append((tag_name, lt, frozen_scope))
    return gt_pos + 1
