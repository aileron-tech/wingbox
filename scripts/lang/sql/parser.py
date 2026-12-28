"""Zero-dependency static SQL parser for DDL definitions, DML/DDL table references, and dynamic SQL checks."""
from __future__ import annotations

import bisect
import os
import re
from dataclasses import dataclass
from typing import Any, Sequence

from ..interface import Entity, FileResult, SourceRelationPayload
from ..source import detect_naming, file_hash

_IDENT_PART = r'(?:"[^"]+"|`[^`]+`|\[[^\]]+\]|[A-Za-z_][A-Za-z0-9_$]*)'
_QUAL_IDENT = rf"({_IDENT_PART})(?:\s*\.\s*({_IDENT_PART}))?"

_CREATE_OBJ_RE = re.compile(
    rf"\bCREATE\s+(?:OR\s+REPLACE\s+)?"
    rf"(?:(?:GLOBAL|LOCAL)\s+)?(?:TEMP|TEMPORARY|UNLOGGED)?\s*"
    rf"(?:MATERIALIZED\s+)?(TABLE|VIEW|FUNCTION|PROCEDURE)\s+"
    rf"(?:IF\s+NOT\s+EXISTS\s+)?{_QUAL_IDENT}",
    re.I,
)

_CTE_HEAD_RE = re.compile(
    rf"\bWITH\s+(?:RECURSIVE\s+)?({_IDENT_PART})\s*(?:\([^)]*\)\s*)?AS\s*\(",
    re.I,
)
_CTE_NEXT_RE = re.compile(
    rf"\)\s*,\s*({_IDENT_PART})\s*(?:\([^)]*\)\s*)?AS\s*\(",
    re.I,
)

_SQL_REF_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("from", re.compile(rf"\bFROM\s+(?:ONLY\s+)?{_QUAL_IDENT}", re.I)),
    ("join", re.compile(rf"\bJOIN\s+(?:ONLY\s+)?{_QUAL_IDENT}", re.I)),
    ("insert", re.compile(rf"\bINSERT\s+(?:OR\s+\w+\s+)?(?:IGNORE\s+)?INTO\s+{_QUAL_IDENT}", re.I)),
    ("update", re.compile(rf"\bUPDATE\s+(?:ONLY\s+)?{_QUAL_IDENT}", re.I)),
    ("delete", re.compile(rf"\bDELETE\s+FROM\s+(?:ONLY\s+)?{_QUAL_IDENT}", re.I)),
    ("references", re.compile(rf"\bREFERENCES\s+{_QUAL_IDENT}", re.I)),
    (
        "alter",
        re.compile(
            rf"\bALTER\s+(?:TABLE|VIEW|MATERIALIZED\s+VIEW)\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?{_QUAL_IDENT}",
            re.I,
        ),
    ),
)

_FROM_FUNC_PREFIX_RE = re.compile(r"\b(?:EXTRACT|TRIM|SUBSTRING|OVERLAY|POSITION)\s*\([^()]*$", re.I)

_DYNAMIC_SQL_RE = re.compile(
    r"\bEXECUTE\s+(?:IMMEDIATE\b|FORMAT\s*\(|['\"]|[A-Za-z_][A-Za-z0-9_]*\s*\|\|)"
    r"|\bsp_executesql\b"
    r"|\bEXEC\s*\(\s*@",
    re.I,
)

_SEARCH_PATH_RE = re.compile(
    r"\bSET\s+(?:LOCAL\s+|SESSION\s+)?search_path\s*(?:TO|=)\s*([^;\n]+)",
    re.I,
)

_SQL_RESERVED_WORDS: frozenset[str] = frozenset(
    {
        "all", "alter", "and", "any", "as", "begin", "between", "by", "case", "cast",
        "coalesce", "commit", "create", "cross", "current_date", "current_time",
        "current_timestamp", "current_user", "default", "delete", "distinct", "drop",
        "dual", "else", "end", "except", "exists", "extract", "false", "fetch", "for",
        "from", "full", "generate_series", "group", "having", "if", "in", "index",
        "inner", "insert", "intersect", "into", "is", "join", "json_each",
        "json_each_text", "json_to_recordset", "jsonb_each", "jsonb_each_text",
        "jsonb_to_recordset", "lateral", "left", "limit", "natural", "not", "null",
        "offset", "on", "only", "or", "order", "outer", "over", "position", "primary",
        "references", "returning", "right", "rollback", "select", "set", "some",
        "substring", "table", "then", "to", "trim", "true", "union", "unnest", "update",
        "using", "values", "view", "when", "where", "with",
    }
)


@dataclass(frozen=True)
class SqlDefinition:
    kind: str  # "table" | "view" | "function" | "procedure"
    schema: str
    name: str
    line: int

    @property
    def display_name(self) -> str:
        return f"{self.schema}.{self.name}" if self.schema else self.name


@dataclass(frozen=True)
class SqlReference:
    clause: str
    schema: str
    name: str
    line: int

    @property
    def display_name(self) -> str:
        return f"{self.schema}.{self.name}" if self.schema else self.name


def _line_starts(text: str) -> list[int]:
    starts = [0]
    idx = text.find("\n")
    while idx != -1:
        starts.append(idx + 1)
        idx = text.find("\n", idx + 1)
    return starts


def _offset_to_line(starts: Sequence[int], offset: int) -> int:
    return bisect.bisect_right(starts, offset)


def unquote_sql_ident(raw: str) -> str:
    text = raw.strip()
    if len(text) >= 2 and (
        (text[0] == '"' and text[-1] == '"')
        or (text[0] == "`" and text[-1] == "`")
        or (text[0] == "[" and text[-1] == "]")
    ):
        return text[1:-1].strip()
    return text


def _split_qualified(first: str, second: str | None) -> tuple[str, str]:
    if second:
        return unquote_sql_ident(first), unquote_sql_ident(second)
    return "", unquote_sql_ident(first)


def mask_sql_comments_and_strings(content: str, *, keep_strings: bool = False) -> str:
    """Replace SQL comments (and optionally single-quoted literals) with spaces, preserving newlines."""
    out: list[str] = []
    i = 0
    n = len(content)
    while i < n:
        ch = content[i]
        if ch == "-" and i + 1 < n and content[i + 1] == "-":
            end = content.find("\n", i + 2)
            if end == -1:
                out.append(" " * (n - i))
                break
            out.append(" " * (end - i))
            i = end
            continue
        if ch == "/" and i + 1 < n and content[i + 1] == "*":
            end = content.find("*/", i + 2)
            finish = n if end == -1 else end + 2
            segment = content[i:finish]
            out.append("".join("\n" if c == "\n" else " " for c in segment))
            i = finish
            continue
        if not keep_strings and ch == "'":
            j = i + 1
            while j < n:
                if content[j] == "'":
                    if j + 1 < n and content[j + 1] == "'":
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            segment = content[i:j]
            out.append("".join("\n" if c == "\n" else " " for c in segment))
            i = j
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def extract_sql_references(sql_text: str, *, base_line: int = 1) -> list[SqlReference]:
    """Extract static SQL table/view references from a SQL string or file."""
    cleaned = mask_sql_comments_and_strings(sql_text, keep_strings=False)
    starts = _line_starts(cleaned)

    ctes: set[str] = set()
    for pat in (_CTE_HEAD_RE, _CTE_NEXT_RE):
        for match in pat.finditer(cleaned):
            cte_name = unquote_sql_ident(match.group(1)).casefold()
            if cte_name:
                ctes.add(cte_name)

    refs: list[SqlReference] = []
    seen: set[tuple[str, str, int]] = set()
    for clause, pat in _SQL_REF_PATTERNS:
        for match in pat.finditer(cleaned):
            if clause == "from":
                prefix = cleaned[max(0, match.start() - 80) : match.start()]
                if _FROM_FUNC_PREFIX_RE.search(prefix):
                    continue
            schema, name = _split_qualified(match.group(1), match.group(2))
            if not name:
                continue
            low = name.casefold()
            if low in _SQL_RESERVED_WORDS:
                continue
            if not schema and low in ctes:
                continue
            # Skip table-valued function calls like `FROM my_func(x)` unless schema-qualified or known view/table
            tail = cleaned[match.end() : match.end() + 8].lstrip()
            if clause in ("from", "join") and tail.startswith("("):
                continue
            line = base_line + _offset_to_line(starts, match.start()) - 1
            key = (schema.casefold(), low, line)
            if key not in seen:
                seen.add(key)
                refs.append(SqlReference(clause=clause, schema=schema, name=name, line=line))
    return refs


def parse_sql(path: str, content: str, repo: str, mtime: float) -> FileResult:
    """Parse one `.sql` file into Wingbox's `FileResult` contract."""
    no_comments = mask_sql_comments_and_strings(content, keep_strings=True)
    cleaned = mask_sql_comments_and_strings(content, keep_strings=False)
    starts = _line_starts(content)

    defs: list[SqlDefinition] = []
    seen_defs: set[tuple[str, str]] = set()
    for match in _CREATE_OBJ_RE.finditer(cleaned):
        kind = match.group(1).casefold()
        schema, name = _split_qualified(match.group(2), match.group(3))
        if not name or name.casefold() in _SQL_RESERVED_WORDS:
            continue
        key = (schema.casefold(), name.casefold())
        if key in seen_defs:
            continue
        seen_defs.add(key)
        defs.append(SqlDefinition(kind=kind, schema=schema, name=name, line=_offset_to_line(starts, match.start())))

    entities = [
        Entity(
            name=d.display_name,
            kind="function" if d.kind in ("function", "procedure") else "type",
            line=d.line,
            methods=[],
            decorators=[],
            bases=[],
            end_line=d.line,
        ).to_dict()
        for d in defs
    ]
    exported_names = [d.display_name for d in defs]

    relations: list[SourceRelationPayload] = []
    for ref in extract_sql_references(content, base_line=1):
        relations.append(
            {
                "target": f"__sql_ref__:{ref.schema}:{ref.name}",
                "relation": "sql-ref",
                "line": ref.line,
                "symbol": ref.display_name,
            }
        )

    for sp_match in _SEARCH_PATH_RE.finditer(no_comments):
        sp_val = sp_match.group(1).strip()
        sp_line = _offset_to_line(starts, sp_match.start())
        relations.append(
            {
                "target": f"__sql_search_path__:{sp_val}",
                "relation": "sql-search-path",
                "line": sp_line,
                "symbol": sp_val,
            }
        )

    diagnostics: list[dict[str, Any]] = []
    for dyn_match in _DYNAMIC_SQL_RE.finditer(no_comments):
        ln = _offset_to_line(starts, dyn_match.start())
        diagnostics.append(
            {
                "line": ln,
                "column": 1,
                "message": "dynamic SQL: target relation cannot be resolved statically",
            }
        )

    low_path = path.replace("\\", "/").casefold()
    if "migration" in low_path:
        purpose = "SQL migration"
    elif defs:
        purpose = "SQL schema"
    else:
        purpose = "SQL queries"

    return FileResult(
        path=path,
        language="sql",
        repo=repo,
        mtime=mtime,
        content_hash=file_hash(path),
        imports=[],
        exports_abstract=[],
        implements=[],
        extends=[],
        purpose=purpose,
        naming_convention=detect_naming(os.path.basename(path)),
        has_validation=False,
        entities=entities,
        imported_names=[],
        exported_names=exported_names,
        relations=relations,
        diagnostics=diagnostics,
        incomplete="dynamic-sql" if diagnostics else "",
    )


__all__ = [
    "SqlDefinition",
    "SqlReference",
    "extract_sql_references",
    "mask_sql_comments_and_strings",
    "parse_sql",
    "unquote_sql_ident",
]
