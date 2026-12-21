"""Resolve cross-file resource references after every file has been indexed."""
from collections import defaultdict
from fnmatch import fnmatchcase
import os
from pathlib import Path
from typing import Mapping

from ..interface import FileResult


def resource_edges(index: Mapping[str, FileResult]) -> list[dict]:
    definitions = defaultdict(set)
    sources = {}
    folders = defaultdict(list)
    for node, source in index.items():
        path = Path(source.path)
        folders[path.parent].append((path.name, node))
        if source.language not in ("infra", "terraform", "sql"):
            continue
        scope = path.parent if source.language == "terraform" else source.repo
        sources[node] = (scope, source)
        for key in source.exported_names:
            definitions[scope, source.language, key].add(node)
    edges = defaultdict(set)
    for node, (scope, source) in sources.items():
        for ref, lines in source.import_lines.items():
            if ref.startswith("@"):
                targets = definitions[scope, source.language, ref[1:]]
                if len(targets) != 1:
                    continue
            elif "*" in ref:
                pattern = Path(os.path.normpath(Path(source.path).parent / ref))
                targets = {target for name, target in folders[pattern.parent] if fnmatchcase(name, pattern.name)}
            else:
                continue
            for target in targets - {node}:
                edges[node, target].update(lines)
    return [{"type": "IMPORTS", "source": src, "target": dst, "via_base": False,
             "relations": [], "lines": sorted(lines)} for (src, dst), lines in sorted(edges.items())]
