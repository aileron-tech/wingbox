"""Literal shell and PowerShell imports. Never run or expand a script."""
import re
from collections.abc import Iterator

from .model import Item


def scripts(text: str, powershell: bool) -> Iterator[Item]:
    function = (r"(?i)function\s+([\w-]+)" if powershell else
                r"(?:function\s+([\w-]+)|([\w-]+)\s*\(\s*\)\s*\{)")
    load = (r"(?i)(?:import-module(?:\s+-name)?|\.|&|using module)\s+" if powershell else
            r"(?:source|\.|sh|bash|zsh|fish|exec)\s+")
    for number, line in enumerate(text.splitlines(), 1):
        code = line.strip()
        found = re.match(function, code)
        if found:
            yield Item("function", found[1] or found[2], number)
        launch = re.match(load, code)
        target = code[launch.end():] if launch else code
        if not launch and not target.startswith(("./", "../", ".\\")):
            continue
        path = re.match(r"""(?:"([^"]+)"|'([^']+)'|([^;\s|&]+))""", target)
        if path:
            literal = next(v for v in path.groups() if v).replace("\\", "/")
            if powershell:
                literal = re.sub(r"(?i)^\$PSScriptRoot/", "", literal)
            if "$" not in literal and not literal.startswith(("/", "-")):
                yield Item("include", literal, number, paths=(literal,))
