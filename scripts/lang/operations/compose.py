"""Compose services, local build files and explicitly named dependencies."""
import posixpath
import re
from collections.abc import Iterator

from .model import Item, line_at


def compose(doc: dict, text: str) -> Iterator[Item]:
    services = doc.get("services")
    if not isinstance(services, dict):
        return
    for name, spec in services.items():
        if not isinstance(name, str) or not isinstance(spec, dict):
            continue
        paths = []
        build = spec.get("build")
        if isinstance(build, str):
            build = {"context": build}
        if isinstance(build, dict) and "dockerfile_inline" not in build:
            directory = build.get("context", ".")
            dockerfile = build.get("dockerfile", "Dockerfile")
            if isinstance(directory, str) and isinstance(dockerfile, str):
                path = posixpath.join(directory, dockerfile)
                if "$" not in path and "://" not in path and not posixpath.isabs(path):
                    paths.append(path)
        deps = spec.get("depends_on", [])
        peers = [s for s in deps if isinstance(s, str)] if isinstance(deps, (list, dict)) else []
        links = spec.get("links")
        if isinstance(links, list):
            peers.extend(s.split(":")[0] for s in links if isinstance(s, str))
        match = re.search(r"(?m)^[ \t]+" + re.escape(name) + r"\s*:", text)
        yield Item("compose", name, line_at(text, match.start()) if match else 1,
                   tuple(sorted(set(peers))), tuple(paths), name)
