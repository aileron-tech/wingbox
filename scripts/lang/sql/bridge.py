"""Schema-aware SQL dependency graph enrichment (SQL -> SQL and application code -> SQL)."""
from __future__ import annotations

import bisect
import re
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from .parser import extract_sql_references, unquote_sql_ident

_SQL_VERB_RE = re.compile(
    r"\b(?:SELECT\b[\s\S]*?\bFROM\b|INSERT\s+(?:OR\s+\w+\s+)?(?:IGNORE\s+)?INTO\b"
    r"|UPDATE\s+[\w\"`.\[\]]+\s+SET\b|DELETE\s+FROM\b)",
    re.I,
)

# Detects string literals in JS/TS/Py/Go/Rs/Java/PHP/Ruby/C# (single, double, template backtick, triple-quoted).
_STRING_LITERAL_RE = re.compile(
    r'"""(?P<tdq>[\s\S]*?)"""'
    r"|'''(?P<tsq>[\s\S]*?)'''"
    r'|"(?P<dq>(?:\\.|[^"\\\n])*)"'
    r"|'(?P<sq>(?:\\.|[^'\\\n])*)'"
    r"|`(?P<bt>(?:\\.|[^`\\])*)`",
)

# Dynamic SQL target indicators inside or adjacent to a SQL string literal.
# Require real SQL clause framing so plain English strings like `"new update %s found"` are not flagged.
_DYN_PLACEHOLDER = r"(?:\$\{[^}]+\}|\{[A-Za-z_][^}]*\}|%[sI])"
_DYNAMIC_TABLE_INSIDE_RE = re.compile(
    rf"(?:\bSELECT\b[\s\S]*?\b(?:FROM|JOIN)\s+(?:ONLY\s+)?{_DYN_PLACEHOLDER}"
    rf"|\bDELETE\s+FROM\s+(?:ONLY\s+)?{_DYN_PLACEHOLDER}"
    rf"|\bINSERT\s+(?:OR\s+\w+\s+)?(?:IGNORE\s+)?INTO\s+{_DYN_PLACEHOLDER}"
    rf"|\bUPDATE\s+(?:ONLY\s+)?{_DYN_PLACEHOLDER}\s+SET\b)",
    re.I,
)
_DYNAMIC_CONCAT_TAIL_RE = re.compile(
    r"(?:\bSELECT\b[\s\S]*?\b(?:FROM|JOIN)\s+(?:ONLY\s+)?(?:\w+\.)?$"
    r"|\bDELETE\s+FROM\s+(?:ONLY\s+)?(?:\w+\.)?$"
    r"|\bINSERT\s+(?:OR\s+\w+\s+)?(?:IGNORE\s+)?INTO\s+(?:\w+\.)?$"
    r"|\bUPDATE\s+(?:ONLY\s+)?(?:\w+\.)?$)",
    re.I,
)
_CONCAT_AFTER_RE = re.compile(r"^\s*(?:\+|\.|\|\|)")
_FSTRING_PREFIX_RE = re.compile(r"(?:[rRbBuU]?[fF]|[fF][rRbBuU]?)$")


@dataclass(frozen=True)
class SqlObjectEntry:
    node_id: str
    schema: str  # lowercased, "" for unqualified
    name: str  # lowercased
    display_name: str


@dataclass(frozen=True)
class SqlSchemaIndex:
    by_qualified: Mapping[tuple[str, str], tuple[SqlObjectEntry, ...]]
    by_bare: Mapping[str, tuple[SqlObjectEntry, ...]]


def _line_starts(text: str) -> list[int]:
    starts = [0]
    idx = text.find("\n")
    while idx != -1:
        starts.append(idx + 1)
        idx = text.find("\n", idx + 1)
    return starts


def _offset_to_line(starts: Sequence[int], offset: int) -> int:
    return bisect.bisect_right(starts, offset)


def _split_entity_name(entity_name: str) -> tuple[str, str]:
    if "." in entity_name:
        schema, name = entity_name.split(".", 1)
        return unquote_sql_ident(schema).casefold(), unquote_sql_ident(name).casefold()
    return "", unquote_sql_ident(entity_name).casefold()


def build_sql_schema_index(id_to_result: Mapping[str, Any]) -> Optional[SqlSchemaIndex]:
    """Index every table/view/function defined by `.sql` nodes."""
    by_qualified: dict[tuple[str, str], list[SqlObjectEntry]] = {}
    by_bare: dict[str, list[SqlObjectEntry]] = {}

    for node_id, res in sorted(id_to_result.items()):
        if getattr(res, "language", "") != "sql":
            continue
        for ent in getattr(res, "entities", ()):
            raw_name = str(ent.get("name") or "").strip()
            if not raw_name:
                continue
            schema, name = _split_entity_name(raw_name)
            if not name:
                continue
            entry = SqlObjectEntry(node_id=node_id, schema=schema, name=name, display_name=raw_name)
            q_bucket = by_qualified.setdefault((schema, name), [])
            if entry not in q_bucket:
                q_bucket.append(entry)
            b_bucket = by_bare.setdefault(name, [])
            if entry not in b_bucket:
                b_bucket.append(entry)

    if not by_bare:
        return None
    return SqlSchemaIndex(
        by_qualified={k: tuple(v) for k, v in by_qualified.items()},
        by_bare={k: tuple(v) for k, v in by_bare.items()},
    )


def _parse_search_path(raw: str) -> tuple[tuple[str, ...], bool]:
    """Parse `SET search_path TO a, b`; returns `(schemas, is_ambiguous)`."""
    parts = [unquote_sql_ident(p).strip().casefold() for p in raw.split(",") if p.strip()]
    if not parts:
        return (), True
    ambiguous = any(p.startswith("$") or p in ("default",) or " " in p for p in parts)
    return tuple(parts), ambiguous


def _resolve_sql_ref(
    index: SqlSchemaIndex,
    schema_raw: str,
    name_raw: str,
    search_paths: Sequence[tuple[tuple[str, ...], bool]] = (),
) -> tuple[str, tuple[SqlObjectEntry, ...], str]:
    """Resolve `(schema, name)` to `('resolved'|'ambiguous'|'none', entries, reason)`."""
    schema = schema_raw.casefold()
    name = name_raw.casefold()

    # 1. Explicitly qualified reference (`analytics.widgets`): NEVER match a different schema or bare name.
    if schema:
        exact = index.by_qualified.get((schema, name), ())
        if exact:
            return "resolved", exact, ""
        return "none", (), ""

    # 2. Unqualified reference (`widgets`):
    cands = index.by_bare.get(name, ())
    if not cands:
        return "none", (), ""

    # If the file sets `search_path`, follow it carefully or flag ambiguity.
    if search_paths:
        if len(search_paths) > 1 or any(is_amb for _, is_amb in search_paths):
            cand_names = ", ".join(sorted({c.display_name for c in cands}))
            return (
                "ambiguous",
                (),
                f"ambiguous SQL search_path for '{name_raw}' (candidates: {cand_names})",
            )
        schemas = search_paths[0][0]
        for sp_schema in schemas:
            if sp_schema == "public":
                matched = tuple(c for c in cands if c.schema in ("", "public"))
            else:
                matched = tuple(c for c in cands if c.schema == sp_schema)
            if matched:
                return "resolved", matched, ""
        cand_names = ", ".join(sorted({c.display_name for c in cands}))
        return (
            "ambiguous",
            (),
            f"unqualified SQL reference '{name_raw}' does not match active search_path (candidates: {cand_names})",
        )

    default_cands = tuple(c for c in cands if c.schema in ("", "public"))
    explicit_cands = tuple(c for c in cands if c.schema not in ("", "public"))

    if default_cands:
        return "resolved", default_cands, ""

    # Only non-default explicitly qualified schema(s) define this bare name, and search_path is unknown.
    # Never treat a bare name as a confirmed dependency on a different explicit schema.
    if explicit_cands:
        cand_names = ", ".join(sorted({c.display_name for c in explicit_cands}))
        return (
            "ambiguous",
            (),
            f"ambiguous SQL search_path for unqualified '{name_raw}': matches schema-qualified {cand_names}",
        )
    return "none", (), ""


def _append_sql_diagnostic(node: dict, line: int, message: str, incomplete_tag: str) -> None:
    diags = list(node.get("diagnostics", ()))
    if not any(int(d.get("line", 0)) == line and str(d.get("message", "")) == message for d in diags):
        diags.append({"line": line, "column": 1, "message": message})
        node["diagnostics"] = diags
    if not node.get("incomplete"):
        node["incomplete"] = incomplete_tag


def _extract_app_sql_facts(content: str) -> tuple[list[tuple[str, str, int]], list[tuple[int, str]]]:
    """Scan application source text for static SQL table refs and dynamic SQL diagnostics."""
    starts = _line_starts(content)
    refs: list[tuple[str, str, int]] = []
    seen_refs: set[tuple[str, str, int]] = set()
    dynamic_diags: list[tuple[int, str]] = []
    seen_dyn: set[int] = set()

    for match in _STRING_LITERAL_RE.finditer(content):
        body = (
            match.group("tdq")
            if match.group("tdq") is not None
            else match.group("tsq")
            if match.group("tsq") is not None
            else match.group("dq")
            if match.group("dq") is not None
            else match.group("sq")
            if match.group("sq") is not None
            else match.group("bt")
            if match.group("bt") is not None
            else ""
        )
        if not body:
            continue
        is_backtick = match.group("bt") is not None
        prefix_before = content[max(0, match.start() - 3) : match.start()]
        is_fstring = bool(_FSTRING_PREFIX_RE.search(prefix_before))
        tail_after = content[match.end() : match.end() + 24]
        lit_line = _offset_to_line(starts, match.start())

        # Check dynamic table name interpolation / concatenation before verb gate,
        # because `"SELECT id FROM " + tbl` ends right after `FROM `.
        has_sql_keyword = bool(re.search(r"\b(?:SELECT|INSERT|UPDATE|DELETE)\b", body, re.I))
        if has_sql_keyword:
            if _DYNAMIC_CONCAT_TAIL_RE.search(body.rstrip()) and _CONCAT_AFTER_RE.match(tail_after):
                if lit_line not in seen_dyn:
                    seen_dyn.add(lit_line)
                    dynamic_diags.append(
                        (lit_line, "dynamic SQL query: table reference built by string concatenation")
                    )
                continue
            if (is_backtick or is_fstring or "%s" in body or "%I" in body) and _DYNAMIC_TABLE_INSIDE_RE.search(body):
                if lit_line not in seen_dyn:
                    seen_dyn.add(lit_line)
                    dynamic_diags.append(
                        (lit_line, "dynamic SQL query: interpolated table reference cannot be resolved statically")
                    )
                continue

        if not _SQL_VERB_RE.search(body):
            continue

        for sql_ref in extract_sql_references(body, base_line=lit_line):
            key = (sql_ref.schema.casefold(), sql_ref.name.casefold(), sql_ref.line)
            if key not in seen_refs:
                seen_refs.add(key)
                refs.append((sql_ref.schema, sql_ref.name, sql_ref.line))

    return refs, dynamic_diags


def enrich_with_sql_dependencies(
    id_to_result: Mapping[str, Any],
    nodes: list[dict],
    existing_edges: Sequence[dict],
) -> list[dict]:
    """Emit SQL->SQL and application->SQL `REFERENCES` edges (`:queries`) and unresolved diagnostics."""
    index = build_sql_schema_index(id_to_result)
    if index is None:
        return []

    node_by_id = {node["id"]: node for node in nodes}
    existing_pairs = {
        (edge["source"].split("::")[0], edge["target"].split("::")[0], edge.get("type"))
        for edge in existing_edges
    }

    added_edges: list[dict] = []

    for node_id, res in sorted(id_to_result.items()):
        lang = getattr(res, "language", "")
        consumer_node = node_by_id.get(node_id)

        if lang == "sql":
            search_paths: list[tuple[tuple[str, ...], bool]] = []
            raw_refs: list[tuple[str, str, int]] = []
            for rel in getattr(res, "relations", ()):
                rkind = rel.get("relation")
                if rkind == "sql-search-path":
                    search_paths.append(_parse_search_path(str(rel.get("symbol") or "")))
                elif rkind == "sql-ref":
                    target_raw = str(rel.get("target") or "")
                    if target_raw.startswith("__sql_ref__:"):
                        rest = target_raw[len("__sql_ref__:") :]
                        schema, _, name = rest.partition(":")
                        raw_refs.append((schema, name, int(rel.get("line") or 0)))

            grouped: dict[str, tuple[set[int], set[str]]] = {}
            for schema, name, line in raw_refs:
                status, matched, reason = _resolve_sql_ref(index, schema, name, search_paths)
                if status == "resolved":
                    for entry in matched:
                        if entry.node_id == node_id:
                            continue
                        lns, syms = grouped.setdefault(entry.node_id, (set(), set()))
                        if line > 0:
                            lns.add(line)
                        syms.add(entry.display_name)
                elif status == "ambiguous" and consumer_node is not None:
                    _append_sql_diagnostic(consumer_node, line, reason, "ambiguous-sql")

            for target_id, (lns, syms) in sorted(grouped.items()):
                if (node_id, target_id, "REFERENCES") in existing_pairs:
                    continue
                ordered_syms = sorted(syms)
                edge: dict[str, Any] = {
                    "source": node_id,
                    "target": target_id,
                    "type": "REFERENCES",
                    "relations": ["queries"],
                    "names": [["queries", "", ordered_syms[:3], len(ordered_syms)]],
                }
                if lns:
                    edge["lines"] = sorted(lns)
                added_edges.append(edge)
            continue

        # Application source file: scan string literals for static SQL queries & dynamic SQL gaps.
        file_path = getattr(res, "path", "")
        if not file_path:
            continue
        try:
            content = open(file_path, encoding="utf-8", errors="replace").read()
        except OSError:
            continue

        app_refs, dyn_diags = _extract_app_sql_facts(content)
        if consumer_node is not None:
            for dline, dmsg in dyn_diags:
                _append_sql_diagnostic(consumer_node, dline, dmsg, "dynamic-sql")

        if not app_refs:
            continue

        grouped_app: dict[str, tuple[set[int], set[str]]] = {}
        for schema, name, line in app_refs:
            status, matched, reason = _resolve_sql_ref(index, schema, name)
            if status == "resolved":
                for entry in matched:
                    if entry.node_id == node_id:
                        continue
                    lns, syms = grouped_app.setdefault(entry.node_id, (set(), set()))
                    if line > 0:
                        lns.add(line)
                    syms.add(entry.display_name)
            elif status == "ambiguous" and consumer_node is not None:
                _append_sql_diagnostic(consumer_node, line, reason, "ambiguous-sql")

        for target_id, (lns, syms) in sorted(grouped_app.items()):
            if (node_id, target_id, "REFERENCES") in existing_pairs:
                continue
            ordered_syms = sorted(syms)
            edge = {
                "source": node_id,
                "target": target_id,
                "type": "REFERENCES",
                "relations": ["queries", "inferred"],
                "names": [["queries", "", ordered_syms[:3], len(ordered_syms)]],
            }
            if lns:
                edge["lines"] = sorted(lns)
            added_edges.append(edge)

    return added_edges


__all__ = [
    "SqlObjectEntry",
    "SqlSchemaIndex",
    "build_sql_schema_index",
    "enrich_with_sql_dependencies",
]
