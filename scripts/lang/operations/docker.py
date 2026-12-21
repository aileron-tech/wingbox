"""Docker image stages and literal local build inputs."""
from collections.abc import Iterator
import json
import re
import shlex

from .model import Item


def instructions(text: str) -> Iterator[tuple[int, str, list[str]]]:
    pending = ""
    for line, raw in enumerate(text.splitlines(), 1):
        value = raw.strip()
        if not value or value.startswith("#"):
            continue
        if not pending:
            first = line
        pending += value
        if pending.endswith("\\"):
            pending = pending[:-1] + " "
            continue
        parts = pending.split(None, 1)
        pending = ""
        if len(parts) < 2:
            continue
        op, body = parts
        if op.upper() not in ("FROM", "COPY", "ADD", "USER", "ENTRYPOINT", "CMD"):
            continue
        body = re.sub(r"^(?:--(?!from=)\S+\s+)*", "", body)
        try:
            args = json.loads(body) if body.startswith("[") else shlex.split(body)
        except ValueError:
            continue
        if isinstance(args, list) and args and all(isinstance(s, str) for s in args):
            yield first, op.upper(), args


def docker(text: str) -> Iterator[Item]:
    stages = set()
    for line, op, args in instructions(text):
        if op == "FROM":
            alias = args[-1] if len(args) > 2 and args[-2].lower() == "as" else "stage-" + str(line)
            image = args[0].lower()
            yield Item("stage", alias, line, (image,) if image in stages else (), key=alias.lower())
            stages.add(alias.lower())
        elif op in ("COPY", "ADD") and not args[0].startswith("--from="):
            yield Item("copy", op, line, paths=tuple(p for p in args[:-1] if not p.startswith(("/", "http:", "https:")) and "$" not in p))


def floating_images(text: str) -> Iterator[int]:
    stages = {"scratch"}
    for line, op, args in instructions(text):
        if op != "FROM":
            continue
        image = args[0].lower()
        if image not in stages and "@" not in image and "$" not in image:
            if ":" not in image.split("/")[-1] or image.endswith(":latest"):
                yield line
        if len(args) >= 3 and args[-2].lower() == "as":
            stages.add(args[-1].lower())
