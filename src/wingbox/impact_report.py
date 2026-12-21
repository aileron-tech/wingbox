"""Render saved impact data locally. Snapshot paths are labels, never inputs to file operations."""

from __future__ import annotations

import json
import sys
import tempfile
import webbrowser
from pathlib import Path

from wingbox import cli, map_page
from wingbox.impact_audit import SCHEMA


def _check(condition: bool) -> None:
    if not condition:
        raise ValueError("invalid impact audit: expected JSON from wingbox impact-audit --json")


def _list(items: object) -> list:
    _check(isinstance(items, list))
    return items


def _path(name: object) -> bool:
    return isinstance(name, str) and bool(name)


def _tree(tree: dict, limit: int) -> None:
    _check(isinstance(tree, dict) and _path(tree.get("file")))
    if "error" in tree:
        _check(_path(tree["error"]))
        return
    levels = {tree["file"]: 0}
    rows = _list(tree["rows"])
    for row in rows:
        _check(isinstance(row, dict) and _path(row["file"]) and row["file"] not in levels)
        depth = row["depth"]
        _check(type(depth) is int and 1 <= depth <= limit and _path(row["via"]))
        _check((depth == 1 and row["through"] is None) or (depth > 1 and levels.get(row["through"]) == depth - 1))
        _check(all(isinstance(item, dict) for item in _list(row["reasons"])))
        levels[row["file"]] = depth
    _check(tree["total"] == len(rows) and tree["direct"] == sum(d == 1 for d in levels.values()))


def read_snapshot(text: str) -> dict:
    try:
        audit = json.loads(text)
        _check(isinstance(audit, dict) and audit["schema"] == SCHEMA)
        _check(type(audit["depth"]) is int and audit["depth"] > 0 and _path(audit["version"]))
        _check(audit["mode"] in ("diff", "search", "files") and isinstance(audit["query"], str))
        _check(bool(_list(audit["projects"])))
        for project in audit["projects"]:
            _check(_path(project["root"]) and all(map(_path, _list(project["tests"]))))
            _check(isinstance(project["matches"], dict))
            for lines in project["matches"].values():
                _check(all(type(n) is int and n > 0 for n in _list(lines)))
            document = project["document"]
            _check(isinstance(document["graph"], dict))
            for tree in _list(document["impact"]):
                _tree(tree, audit["depth"])
            for name in ("changed", "removed"):
                _check(all(isinstance(row, dict) for row in _list(document.get(name, []))))
        json.dumps(audit, allow_nan=False).encode("utf-8")
        return audit
    except (KeyError, TypeError, json.JSONDecodeError) as error:
        raise ValueError("invalid audit, supply the JSON from wingbox impact-audit --json") from error


def render(audit: dict) -> str:
    template = Path(__file__).with_name("assets") / "impact_template.html"
    return template.read_text(encoding="utf-8").replace("__SNAPSHOT__", map_page._json_for_script(audit), 1)


def write(audit: dict, path: Path, launch: bool) -> None:
    portable = cli._platform()
    portable.refuse_links(str(path))
    if path.is_symlink() or path.suffix.lower() not in (".html", ".htm"):
        raise ValueError("choose a regular .html output file")
    if path.exists():
        if not path.is_file():
            raise ValueError(f"not a regular file: {path}")
        with path.open("rb") as current:
            if b"<title>Wingbox / Impact report</title>" not in current.read(1024):
                raise ValueError(f"refusing to replace an unrelated file: {path}")
    html = render(audit)
    portable.make_folder(str(path.parent))
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as out:
        temporary = Path(out.name)
        try:
            out.write(html)
            out.close()
            portable.replace(str(temporary), str(path))
        finally:
            temporary.unlink(missing_ok=True)
    print(path)
    if launch:
        try:
            if not webbrowser.open(path.as_uri()):
                print("[wingbox] no browser available, open the printed path", file=sys.stderr)
        except (webbrowser.Error, OSError) as error:
            print(f"[wingbox] could not open report: {error}", file=sys.stderr)
