"""Check each command's write scope, including the project .gitignore exception for init.

Each user-facing command runs in a temporary git repository with a temporary home folder and a temporary
folder for temporary files; afterwards every path that changed (created, modified or deleted) must lie under
<project>/.wingbox/ or under the home folder, except for init's .gitignore update.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from wingbox import freshness  # noqa: E402
FILES = {
    "shop/__init__.py": "",
    "shop/pricing.py": "class Pricer:\n    def total(self, items):\n        return sum(items)\n",
    "shop/cart.py": "from shop.pricing import Pricer\n\n\ndef pay(items):\n    return Pricer().total(items)\n",
}
def _state(folder: Path) -> dict[str, tuple[int, int]]:
    found = {}
    for path in folder.rglob("*"):
        if ".git" in path.relative_to(folder).parts[:1]:
            continue
        try:
            status = path.lstat()
        except FileNotFoundError:   # a temporary file renamed away while the folder was listed
            continue
        found[str(path)] = (status.st_size, status.st_mtime_ns) if path.is_file() else (-1, 0)
    return found


class WriteZonesTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(os.path.realpath(tmp.name))
        self.project, self.home, self.temp = self.base / "project", self.base / "home", self.base / "tmp"
        for folder in (self.project, self.home, self.temp, self.home / ".claude", self.home / ".codex"):
            folder.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        for name, text in FILES.items():
            (self.project / name).parent.mkdir(parents=True, exist_ok=True)
            (self.project / name).write_text(text, encoding="utf-8")
        self.environment = dict(
            os.environ, HOME=str(self.home), USERPROFILE=str(self.home), TMPDIR=str(self.temp), TEMP=str(self.temp),
            TMP=str(self.temp), PYTHONDONTWRITEBYTECODE="1", NO_COLOR="1", WINGBOX_HOOK_WAIT="30",
            PYTHONPATH=os.pathsep.join(filter(None, (str(REPO / "src"), os.environ.get("PYTHONPATH", "")))),
        )

    def run_command(self, *args: str, stdin: str = "") -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-m", "wingbox.cli", *args], cwd=self.project, env=self.environment,
                              input=stdin, capture_output=True, text=True, encoding="utf-8", timeout=600)

    def wait_for_background_refresh(self) -> None:
        """A hook may start a refresh that goes on after it returns: its writes count for that step."""
        deadline = time.monotonic() + 300
        while freshness.refresh_running(str(self.project)) and time.monotonic() < deadline:
            time.sleep(0.1)

    def outside(self, before: dict, after: dict, command: str) -> list[str]:
        changed = {path for path in before.keys() | after.keys() if before.get(path) != after.get(path)}
        if command == "init":
            changed.discard(str(self.project / ".gitignore"))
        allowed = (str(self.project / ".wingbox"), str(self.home))
        return sorted(
            path for path in changed
            if not any(path == root or path.startswith(root + os.sep) for root in allowed)
        )

    def test_every_command_writes_only_into_wingbox_and_the_home_folder(self) -> None:
        """/* REQ-ZONE-001: build, init, learn, align (and --learn), place, advice, compare, boundaries, impact, usages, gate, quality, watch --once, plain install, update --check, uninstall, the MCP server with --build-missing and quality_gate, and every hook (with its background refresh) write only below <project>/.wingbox/ and the user's home folder. Only init also updates the project's .gitignore. */"""
        def read(path: str) -> dict:
            return {"session_id": "s", "cwd": str(self.project), "tool_name": "Read", "tool_input": {"file_path": path}}

        mcp_lines = "".join(json.dumps(line) + "\n" for line in (
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "analyze_impact", "arguments": {"target": "shop/pricing.py"}}},
        ))
        mcp_gate_lines = "".join(json.dumps(line) + "\n" for line in (
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "quality_gate", "arguments": {"format": "json"}}},
        ))
        steps = [
            ("mcp --build-missing", ["mcp", "--root", str(self.project), "--build-missing"], mcp_lines),
            ("hook pre-search without a graph", ["hook", "pre-search"], json.dumps(read(str(self.project / "shop/cart.py")))),
            ("build", ["build", str(self.project)], ""),
            ("init", ["init", str(self.project), "--yes"], ""),
            ("learn", ["learn", "--agent", "--sexp"], ""),
            ("align", ["align", "--sexp"], ""),
            ("align --learn", ["align", "--learn", "--sexp"], ""),
            ("place", ["place", "a pricing rule", "--sexp"], ""),
            ("advice", ["advice", "--sexp"], ""),
            ("compare", ["compare", "--sexp"], ""),
            ("boundaries", ["boundaries"], ""),
            ("impact", ["impact", "shop/pricing.py"], ""),
            ("usages", ["usages", "Pricer"], ""),
            ("gate", ["gate", "--root", str(self.project), "--json"], ""),
            ("quality", ["quality", "--root", str(self.project), "--json"], ""),
            ("watch --once", ["watch", str(self.project), "--format", "ndjson", "--once"], ""),
            ("mcp quality_gate", ["mcp", "--root", str(self.project)], mcp_gate_lines),
            ("hook pre-search", ["hook", "pre-search"], json.dumps(read(str(self.project / "shop/cart.py")))),
            ("hook dirty", ["hook", "dirty"], json.dumps({
                "cwd": str(self.project), "tool_name": "Edit", "tool_input": {"file_path": str(self.project / "shop/cart.py")},
                "tool_response": {"success": True}})),
            ("hook session-start", ["hook", "session-start"], json.dumps({"cwd": str(self.project), "hook_event_name": "SessionStart"})),
            ("hook git", ["hook", "git"], json.dumps({
                "cwd": str(self.project), "tool_name": "Bash", "tool_input": {"command": "git switch main"}})),
            ("install", ["install", "--yes"], ""),
            ("update --check", ["update", "--check"], ""),
            ("uninstall", ["uninstall"], ""),
        ]
        problems = []
        for name, args, stdin in steps:
            before = {**_state(self.project), **_state(self.home), **_state(self.temp)}
            done = self.run_command(*args, stdin=stdin)
            self.wait_for_background_refresh()
            after = {**_state(self.project), **_state(self.home), **_state(self.temp)}
            self.assertNotIn("Traceback", done.stderr, f"{name}: {done.stderr[-2000:]}")
            problems += [f"{name}: {path}" for path in self.outside(before, after, name)]
        self.assertEqual([], problems)

    def test_the_types_family_writes_only_below_wingbox(self) -> None:
        """/* REQ-ZONE-020: `gate --checks types` and `watch --once --checks types`, with a checker on PATH that reports an error, find the diagnostic, start the checker in the project folder, and write only below <project>/.wingbox/ and the home folder; the checker is the one on PATH, found with PATH entries inside the project dropped. */"""
        bin_folder = self.base / "bin"
        bin_folder.mkdir()
        report = json.dumps({"generalDiagnostics": [{
            "file": str(self.project / "shop" / "cart.py"), "severity": "error", "message": "bad",
            "range": {"start": {"line": 3, "character": 4}, "end": {"line": 3, "character": 9}}, "rule": "reportCallIssue"}]})
        calls_file = self.base / "pyright.calls"
        if os.name == "nt":
            helper = bin_folder / "pyright_fake.py"
            helper.write_text(
                "import os, sys\n"
                f"with open({str(calls_file)!r}, 'a', encoding='utf-8') as fh:\n"
                "    fh.write('pwd=' + os.getcwd() + '\\n')\n"
                f"sys.stdout.write({report!r} + '\\n')\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            checker = bin_folder / "pyright.cmd"
            checker.write_text(f'@echo off\n"{sys.executable}" "{helper}" %*\nexit /b %ERRORLEVEL%\n', encoding="utf-8")
        else:
            checker = bin_folder / "pyright"
            checker.write_text(
                f"#!/bin/sh\necho 'pwd='\"$PWD\" >> \"{calls_file}\"\ncat <<'JSON'\n{report}\nJSON\nexit 1\n",
                encoding="utf-8",
            )
            checker.chmod(0o755)
        self.environment["PATH"] = os.pathsep.join([str(bin_folder), self.environment.get("PATH", "")])
        self.assertEqual(0, self.run_command("build", str(self.project)).returncode)
        problems = []
        for name, args in (
            ("gate types", ["gate", "--root", str(self.project), "--checks", "types", "--json"]),
            ("watch types", ["watch", str(self.project), "--format", "ndjson", "--once", "--checks", "types"]),
        ):
            before = {**_state(self.project), **_state(self.home), **_state(self.temp)}
            done = self.run_command(*args)
            after = {**_state(self.project), **_state(self.home), **_state(self.temp)}
            self.assertNotIn("Traceback", done.stderr, done.stderr[-2000:])
            self.assertIn("TYPE001", done.stdout, name)
            self.assertIn("reportCallIssue", done.stdout, name)
            problems += [f"{name}: {path}" for path in self.outside(before, after, name)]
        self.assertEqual([], problems)
        calls = calls_file.read_text(encoding="utf-8").splitlines()
        self.assertTrue(calls and all(os.path.normcase(line) == os.path.normcase(f"pwd={self.project}") for line in calls), calls)

    def test_audit_writes_only_into_its_out_folder(self) -> None:
        """/* REQ-ZONE-021: `wingbox audit PROJECT --out DIR` (with the types family) changes nothing below PROJECT, the Git directory included, nothing in the home folder and nothing in the folder for temporary files: it writes only into DIR, and leaves no work folder there. */"""
        for command in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "first"]):
            subprocess.run(["git", "-c", "maintenance.auto=false", *command], cwd=self.project, check=True, capture_output=True, env=self.environment)
        out = self.base / "out"

        def full_state() -> dict:
            found = {}
            for folder in (self.project, self.home, self.temp):
                for path in folder.rglob("*"):
                    status = path.lstat()
                    found[str(path)] = (status.st_size, status.st_mtime_ns) if path.is_file() else (-1, 0)
            return found

        before = full_state()
        done = self.run_command("audit", str(self.project), "--out", str(out))
        self.assertEqual(0, done.returncode, done.stderr[-2000:])
        self.assertEqual(before, full_state())
        self.assertEqual(["audit-summary.json", "gate.json", "index.html", "map.html"], sorted(path.name for path in out.iterdir()))


if __name__ == "__main__":
    unittest.main()
