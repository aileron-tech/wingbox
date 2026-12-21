"""SQL definitions, table reads and writes with source lines."""
import re
from collections.abc import Iterator

from .model import Item, line_at

_SKIP = re.compile(r"--[^\n]*|/\*.*?\*/|'(?:''|[^'])*'", re.S)
_IDENT = r'(?:\[[\w$]+\]|"\w+"|\x60\w+\x60|[\w$]+)'
_OBJECT = re.compile(
    rf"\b(create(?:\s+or\s+replace)?\s+(?:table|view|procedure|function)|from|join|update|insert\s+into|alter\s+table|exec(?:ute)?)"
    rf"\s+(?:if\s+not\s+exists\s+)?({_IDENT}(?:\.{_IDENT})*)", re.I)


def clean_sql(text: str) -> str:
    return _SKIP.sub(lambda m: re.sub(r"[^\n]", " ", m[0]), text)


def sql(text: str) -> Iterator[Item]:
    cleaned = clean_sql(text)
    for match in _OBJECT.finditer(cleaned):
        name = re.sub(r"[\[\]\"\x60]", "", match[2])
        key = "sql:" + name.casefold()
        line = line_at(text, match.start())
        if match[1].lower().startswith("create"):
            yield Item("definition", name, line, key=key)
        else:
            yield Item("query", name, line, (key,))
