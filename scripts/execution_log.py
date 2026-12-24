"""Read the local execution stream. A rebuild never appends a source change."""

from __future__ import annotations

from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import stat
import sys

_HEADER = re.compile(r"\(built-from :tree ([0-9a-f]{32})(?: :commit [0-9a-f]+)?")
_FILE = re.compile(r'\(state-file (\S+) ([0-9a-f]{64}) (\d+) (".*")\)')
_EVENT = re.compile(
    r"\(execution ([0-9a-f]{32}) [0-9a-f]{40,64} ([0-9a-f]{64}) ([0-9a-f]{64}) "
    r"[0-9a-f-]{36} (control|variant) \d+ quickjs (?:resolved|rejected|pending) (.+)\)"
)
_STEP = re.compile(r"(?:branch:\d+:\d+:(?:true|false)|(?:invoke|read|write|rejected):[\w$]+|effect:[\w$.]+)")


_BRANCH = re.compile(r"branch:\d+:\d+:(true|false)~([\w$.]+):(\d+):(\d+)")
_ENTRY = re.compile(r"[\w$]+\.[\w$]+", re.ASCII)


def _digest(*values: object) -> str:
    return hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()


class Slice:
    """One indexed file. The ordered calls and reachable direct facts bind a pair of runs."""

    def __init__(self, path: str, expected: int):
        self.path = path
        self.expected = expected
        self.count = 0
        self.parts: dict[str, list[str]] = {}

    def root(self, key: str, calls: list[str], units: dict[str, list[str]]) -> tuple[str, set[str]]:
        if self.count != self.expected:
            return "", set()
        queue = list(calls)
        seen: set[str] = set()
        leaves: dict[str, str] = {}
        while queue:
            name = queue.pop()
            if name in seen:
                continue
            seen.add(name)
            leaf = units.get(name) if name.startswith("%") else self.parts.get(name, [])[4:]
            if not leaf or not re.fullmatch("[0-9a-f]{64}", leaf[0]):
                return "", set()
            leaves[name] = _digest("leaf", name, leaf)
            queue.extend(dep for dep in leaf[1:] if dep != "%" + key)
        level = [_digest("calls", key, calls), *(leaves[name] for name in sorted(leaves))]
        while len(level) > 1:
            level = [_digest("pair", *level[i:i+2]) for i in range(0, len(level), 2)]
        return _digest("tree", "execution-v1", level), seen

    def relocate(self, step: str, reachable: set[str]) -> str:
        if not step.startswith("branch:"):
            return step
        branch = _BRANCH.fullmatch(step)
        if not branch or branch[2] not in reachable or branch[2] not in self.parts:
            return ""
        start, first, end, last = map(int, self.parts[branch[2]][:4])
        row = start + int(branch[3])
        column = int(branch[4]) + (first if row == start else 0)
        if column < 1 or (row, column) >= (end, last):
            return ""
        return f"branch:{row}:{column}:{branch[1]}"


class Executions:
    """One local cursor. Replay on replacement of the index or log, tail on append."""

    def __init__(self, root: str):
        self.directory = Path(root) / ".wingbox"
        self.path = self.directory / "graph-runtime.sexp"
        self.index = self.directory / "index.sexp"
        self.identity: tuple[int, ...] = ()
        self.offset = 0
        self.tree = ""
        self.modules: dict[tuple[str, str], str] = {}
        self.slices: dict[str, Slice] = {}
        self.units: dict[str, list[str]] = {}
        self.roots: dict[tuple[str, str], tuple[str, set[str]]] = {}
        self.current = self.history = self.invalid = 0
        self.moves: Counter[tuple[str, str, str]] = Counter()

    def _bind(self, graph: str) -> None:
        self.offset = self.current = self.history = self.invalid = 0
        self.modules.clear()
        self.slices.clear()
        self.units.clear()
        self.roots.clear()
        by_id: dict[str, Slice] = {}
        self.moves.clear()
        self.tree = ""
        for line in graph.splitlines():
            if header := _HEADER.match(line):
                self.tree = header[1]
            if file := _FILE.fullmatch(line):
                path = json.loads(file[4])
                key = hashlib.sha256(path.encode()).hexdigest()
                self.modules[key, file[2]] = path
                by_id[file[1]] = self.slices[key] = Slice(path, int(file[3]))
            elif line.startswith("(state-") and line.endswith(")"):
                tokens = line[1:-1].split()
                if len(tokens) < 2:
                    continue
                head, sid, *fields = tokens
                if head == "state-unit":
                    self.units[sid] = fields
                if sid not in by_id:
                    continue
                section = by_id[sid]
                if head == "state-parts" and fields and fields[0].isdigit():
                    section.expected += int(fields[0])
                if head in {"state-edge", "state-part", "state-ambiguous"}:
                    section.count += 1
                if head == "state-part" and len(fields) >= 6 and all(v.isdigit() for v in fields[1:5]):
                    section.parts[fields[0]] = fields[1:] if fields[0] not in section.parts else []

    def _record(self, line: str) -> None:
        event = _EVENT.fullmatch(line)
        if not event:
            self.invalid += 1
            return
        steps = event[5].split()
        if steps[:1] == [":chain"]:
            if len(steps) < 4 or not re.fullmatch("[0-9a-f]{64}", steps[2]):
                self.invalid += 1
                return
            names, expected = steps[1:3]
            calls = names.split(",")
            if not all(_ENTRY.fullmatch(name) for name in calls):
                self.invalid += 1
                return
            section = self.slices.get(event[2])
            if not section:
                self.history += 1
                return
            pair = event[2], names
            if pair not in self.roots:
                self.roots[pair] = section.root(event[2], calls, self.units)
            actual, reachable = self.roots[pair]
            if actual != expected:
                self.history += 1
                return
            module = section.path
            steps = [section.relocate(s, reachable) for s in steps[3:]]
        else:
            module = self.modules.get((event[2], event[3]))
            if self.tree != event[1] or not module:
                self.history += 1
                return
        if not steps or not all(_STEP.fullmatch(s) for s in steps):
            self.invalid += 1
            return
        self.current += 1
        # The sequence ends with this sample, including when a callback never arrives.
        for start, end in zip(steps, steps[1:]):
            self.moves[module, start, end] += 1

    def poll(self, graph: str | None = None) -> bool:
        try:
            if self.directory.is_symlink():
                return False
            info = self.path.lstat()
            if not stat.S_ISREG(info.st_mode):
                return False
            index = self.index.stat()
            key = info.st_ino, index.st_ino, index.st_mtime_ns
            reset = key != self.identity or info.st_size < self.offset
            if reset:
                self._bind(self.index.read_text(encoding="utf-8") if graph is None else graph)
                self.identity = key
            if self.offset == info.st_size:
                return reset
            start = self.offset
            with self.path.open("rb") as stream:
                stream.seek(self.offset)
                for raw in stream:
                    if not raw.endswith(b"\n"):
                        break
                    self._record(raw[:-1].removesuffix(b"\r").decode("ascii", "replace"))
                    self.offset += len(raw)
            return reset or self.offset != start
        except FileNotFoundError:
            if not self.identity:
                return False
            self.identity = ()
            self._bind("")
            return True

    def summary(self) -> dict:
        return {
            "matched": self.current, "historical": self.history, "invalid": self.invalid,
            "movements": [
                {"file": file, "from": start, "to": end, "count": count}
                for (file, start, end), count in self.moves.items()
            ],
        }


def report_rebuild(root: str, content: str) -> None:
    log = Executions(root)
    try:
        if log.poll(content):
            print(f"[code-graph] QuickJS executions: {log.current} current, {log.history} historical, "
                  f"{log.invalid} invalid", file=sys.stderr)
    except OSError as error:
        print(f"[code-graph] Could not read executions: {error}", file=sys.stderr)
