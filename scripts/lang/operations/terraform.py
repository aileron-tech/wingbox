"""Literal Terraform resource and module references, scoped to one module."""
from collections.abc import Iterator
import re

from .model import Item, line_at

_BLOCK = re.compile(r'(?m)^[ \t]*(resource|data|module|variable|output)\s+"([\w-]+)"(?:\s+"([\w-]+)")?\s*\{')
_REFERENCE = re.compile(r'\b(?:data\.)?[\w-]+\.[\w-]+(?:\.[\w-]+)?')


def terraform(text: str) -> Iterator[Item]:
    text = re.sub(r'(?m)(?:#|//)[^\n]*|/\*[\s\S]*?\*/', lambda m: "\n" * m[0].count("\n"), text)
    blocks = list(_BLOCK.finditer(text))
    for i, block in enumerate(blocks):
        body = text[block.end():blocks[i+1].start() if i+1 < len(blocks) else len(text)]
        kind, first, second = block.groups()
        key = {"variable": "var", "module": "module", "output": "output"}.get(kind, first)
        target = ("data." if kind == "data" else "") + key + "." + (second or first)
        refs = set()
        for ref in _REFERENCE.findall(body):
            parts = ref.split(".")
            refs.add("tf:" + ".".join(parts[:3 if parts[0] == "data" else 2]))
        local = re.search(r'\bsource\s*=\s*"(\.\.?/[^"$]+)"', body) if kind == "module" else None
        yield Item("terraform-" + kind, target, line_at(text, block.start(1)),
                   tuple(sorted(refs)), (local[1] + "/*.tf",) if local else (), "tf:" + target)
