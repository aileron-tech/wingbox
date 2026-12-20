"""The opt-in `types` gate family: native type-checker diagnostics as TYPE001-TYPE003 findings."""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Optional
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for _folder in (ROOT / "src", ROOT / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

import build_code_graph  # noqa: E402
import gate_cache  # noqa: E402
import gate_watch  # noqa: E402
import quality_gate_formats as formats  # noqa: E402
import quality_gates  # noqa: E402
import type_gates  # noqa: E402
from wingbox import cli, mcp_server  # noqa: E402

ORIGINAL_PATH = os.environ.get("PATH", "")
POSIX_ONLY = unittest.skipIf(os.name == "nt", "the fake checkers are POSIX shell scripts")

TSCONFIG = '{"compilerOptions": {"strict": true, "noUncheckedIndexedAccess": true}, "include": ["src"]}\n'
TS_FILES = {
    "tsconfig.json": TSCONFIG,
    "src/lib.ts": "export function take(s: string): number { return s.length; }\n",
    "src/app.ts": "import { take } from './lib';\nconst xs: string[] = ['a'];\ntake(xs[0]);\n",
    "src/other.ts": "export const other = 1;\n",
}
TS2345 = (
    "src/app.ts(3,6): error TS2345: Argument of type 'string | undefined' is not assignable to parameter of type "
    "'string'.\n  Type 'undefined' is not assignable to type 'string'.\n"
)

# A checker that records every call and prints what a test put into $WB_OUTPUT, using shell built-ins only.
FAKE_CHECKER = """#!/bin/sh
echo "run" >> "$WB_COUNTER"
echo "cwd=$PWD args=$* target=$CARGO_TARGET_DIR offline=$CARGO_NET_OFFLINE goproxy=$GOPROXY" >> "$WB_CALLS"
while IFS= read -r line; do echo "$line"; done < "$WB_OUTPUT"
exit "${WB_RC:-2}"
"""


def make_repo(files: dict[str, str], *, build: bool = True) -> Path:
    folder = Path(os.path.realpath(tempfile.mkdtemp(prefix="wb-types-")))
    for rel, text in files.items():
        path = folder / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(folder)], check=True)
    subprocess.run(["git", "-C", str(folder), "add", "."], check=True)
    subprocess.run(["git", "-C", str(folder), "-c", "user.email=a@b.c", "-c", "user.name=t", "commit", "-q", "-m", "i"],
                   check=True)
    if build:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            assert build_code_graph.main(["--root", str(folder)]) == 0
    return folder


class FakeChecker:
    """A scratch folder with fake checker programs on a private PATH and the files that steer them."""

    def __init__(self, case: unittest.TestCase) -> None:
        self.base = Path(os.path.realpath(tempfile.mkdtemp(prefix="wb-fake-")))
        case.addCleanup(shutil.rmtree, self.base, True)
        self.bin = self.base / "bin"
        self.bin.mkdir()
        self.git_only = self.base / "git-only"
        self.git_only.mkdir()
        git = shutil.which("git", path=ORIGINAL_PATH)
        assert git is not None
        for folder in (self.bin, self.git_only):
            (folder / "git").symlink_to(git)
        self.counter = self.base / "counter"
        self.calls = self.base / "calls"
        self.output = self.base / "output"
        self.output.write_text("", encoding="utf-8")
        self.environment = {"PATH": str(self.bin), "WB_COUNTER": str(self.counter), "WB_CALLS": str(self.calls),
                            "WB_OUTPUT": str(self.output)}
        patcher = mock.patch.dict(os.environ, self.environment)
        patcher.start()
        os.environ.pop(type_gates.TRUST_ENV, None)
        case.addCleanup(patcher.stop)

    def install(self, name: str, folder: Optional[Path] = None, body: str = FAKE_CHECKER) -> Path:
        path = (folder or self.bin) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)
        return path

    def say(self, text: str, returncode: int = 2) -> None:
        self.output.write_text(text, encoding="utf-8")
        os.environ["WB_RC"] = str(returncode)

    @property
    def runs(self) -> int:
        return len(self.counter.read_text(encoding="utf-8").split()) if self.counter.exists() else 0

    def recorded_calls(self) -> list[str]:
        return self.calls.read_text(encoding="utf-8").splitlines() if self.calls.exists() else []


class ParserTest(unittest.TestCase):
    def test_tsc_output_becomes_located_diagnostics(self) -> None:
        """/* REQ-TYPES-001: the tsc/tsgo output (`file(line,col): error TSnnnn: message`, with its indented continuation lines) becomes one diagnostic per error with the exact file, line, column, severity and compiler code; a path is made relative to the repository, a file under node_modules is dropped, a global error such as TS5083 is a problem of the run, and "no inputs found" (TS18003) is not. */"""
        text = (TS2345 + "packages/a/src/x.ts(7,1): warning TS6133: 'y' is declared but its value is never read.\n"
                "node_modules/dep/index.d.ts(1,1): error TS2304: Cannot find name 'q'.\n")
        parsed = type_gates.parse_tsc(text, "", "/repo", "tsc")
        self.assertEqual("", parsed.problem)
        first, second = parsed.diagnostics
        self.assertEqual(("src/app.ts", 3, 6, "error", "TS2345"), (first.file, first.line, first.column, first.severity, first.code))
        self.assertIn("string | undefined", first.message)
        self.assertIn("Type 'undefined' is not assignable", first.message)
        self.assertEqual(("packages/a/src/x.ts", 7, 1, "warning", "TS6133"),
                         (second.file, second.line, second.column, second.severity, second.code))
        under_package = type_gates.parse_tsc("src/a.ts(2,3): error TS2322: bad.\n", "packages/web", "/repo", "tsc")
        self.assertEqual("packages/web/src/a.ts", under_package.diagnostics[0].file)
        self.assertEqual("TS5083: Cannot read file 'x'.",
                         type_gates.parse_tsc("error TS5083: Cannot read file 'x'.\n", "", "/repo", "tsc").problem)
        nothing = type_gates.parse_tsc("error TS18003: No inputs were found in config file.\n", "", "/repo", "tsc")
        self.assertEqual(("", True), (nothing.problem, nothing.benign))

    def test_pyright_mypy_cargo_and_go_output_are_parsed(self) -> None:
        """/* REQ-TYPES-002: pyright JSON (0-based positions, absolute paths, the rule as the code, information left out), mypy text (column optional, notes left out, `[code]` suffix), cargo's JSON lines (primary span, compiler code, spans-less messages left out) and go vet text (`vet:` lines are errors, analyzer lines warnings) each become diagnostics with 1-based line and column. */"""
        with tempfile.TemporaryDirectory() as folder:
            root = os.path.realpath(folder)
            pyright = json.dumps({"generalDiagnostics": [
                {"file": os.path.join(root, "pkg", "m.py"), "severity": "error", "message": "bad\n  detail",
                 "range": {"start": {"line": 1, "character": 11}, "end": {"line": 1, "character": 12}},
                 "rule": "reportReturnType"},
                {"file": os.path.join(root, "m.py"), "severity": "information", "message": "hint",
                 "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}}},
                {"file": os.path.join(root, "m.py"), "severity": "warning", "message": "w",
                 "range": {"start": {"line": 4, "character": 0}, "end": {"line": 4, "character": 3}}},
            ]})
            diags = type_gates.parse_pyright("Welcome\n" + pyright, "", root, "pyright").diagnostics
            self.assertEqual([("pkg/m.py", 2, 12, "error", "reportReturnType"), ("m.py", 5, 1, "warning", "pyright")],
                             [(d.file, d.line, d.column, d.severity, d.code) for d in diags])
            self.assertEqual("bad detail", diags[0].message)
            self.assertIn("no JSON", type_gates.parse_pyright("boom", "", root, "pyright").problem)

            mypy = ("m.py:2:12: error: Incompatible return value type (got \"int\", expected \"str\")  [return-value]\n"
                    "m.py:9: error: Missing named argument\nm.py:2: note: see docs\n")
            rows = type_gates.parse_mypy(mypy, "", root, "mypy").diagnostics
            self.assertEqual([("m.py", 2, 12, "return-value"), ("m.py", 9, 1, "mypy")],
                             [(d.file, d.line, d.column, d.code) for d in rows])

            cargo = "\n".join(json.dumps(x) for x in [
                {"reason": "compiler-message", "message": {
                    "message": "mismatched types", "level": "error", "code": {"code": "E0308"},
                    "spans": [{"file_name": "src/main.rs", "line_start": 1, "line_end": 1, "column_start": 24,
                               "column_end": 27, "is_primary": True}]}},
                {"reason": "compiler-message", "message": {"message": "aborting", "level": "error", "spans": []}},
                {"reason": "compiler-message", "message": {
                    "message": "unused variable", "level": "warning", "code": None,
                    "spans": [{"file_name": "src/main.rs", "line_start": 2, "line_end": 2, "column_start": 5,
                               "column_end": 6, "is_primary": True}]}},
                {"reason": "build-finished", "success": False},
            ])
            parsed = type_gates.parse_cargo(cargo, "crates/app", root, "cargo").diagnostics
            self.assertEqual([("crates/app/src/main.rs", 1, 24, 27, "error", "E0308"),
                              ("crates/app/src/main.rs", 2, 5, 6, "warning", "rustc")],
                             [(d.file, d.line, d.column, d.end_column, d.severity, d.code) for d in parsed])

            go = "# example.com/m\nvet: ./a.go:3:5: undefined: foo\n./b.go:8:2: fmt.Printf format %d has arg s\n"
            found = type_gates.parse_go_vet(go, "svc", root, "go-vet").diagnostics
            self.assertEqual([("svc/a.go", 3, 5, "error"), ("svc/b.go", 8, 2, "warning")],
                             [(d.file, d.line, d.column, d.severity) for d in found])

    def test_a_checker_that_fails_without_a_diagnostic_is_not_a_pass(self) -> None:
        """/* REQ-TYPES-003: a run that exits non-zero without one parsable diagnostic (a missing Cargo.lock, a broken configuration, a crash), that prints no pyright JSON, or that was killed by the time limit is `failed` or `timeout`, never `ok`; a clean exit and an exit that reports diagnostics are `ok`. */"""
        unit = type_gates.ProjectUnit("rust", "", "Cargo.toml")
        cargo = type_gates.CheckerChoice("cargo", "/bin/cargo", True)
        failed = type_gates.interpret_output(cargo, type_gates.ProcessOutput(101, "", "error: no lock file"), unit, "/r")
        self.assertEqual("failed", failed[0])
        self.assertIn("no lock file", failed[1])
        self.assertEqual("ok", type_gates.interpret_output(cargo, type_gates.ProcessOutput(0, "", ""), unit, "/r")[0])
        self.assertEqual("timeout", type_gates.interpret_output(
            cargo, type_gates.ProcessOutput(-9, "", "", timed_out=True), unit, "/r")[0])
        self.assertEqual("failed", type_gates.interpret_output(
            cargo, type_gates.ProcessOutput(-1, "", "", error="could not start cargo"), unit, "/r")[0])
        pyright = type_gates.CheckerChoice("pyright", "/bin/pyright", False)
        self.assertEqual("failed", type_gates.interpret_output(
            pyright, type_gates.ProcessOutput(0, "no json here", ""), unit, "/r")[0])


class DetectionAndConfigTest(unittest.TestCase):
    def test_projects_are_detected_from_the_file_list(self) -> None:
        """/* REQ-TYPES-004: projects are detected without running anything: one TypeScript project per folder with a tsconfig.json (shallowest first, at most `max_projects`), the root for Python when a .py file exists, only the shallowest Cargo.toml folders for Rust, one per go.mod for Go; node_modules and .wingbox are never searched. */"""
        files = ["tsconfig.json", "packages/a/tsconfig.json", "packages/a/src/x.ts", "node_modules/dep/tsconfig.json",
                 "tools/run.py", "Cargo.toml", "crates/inner/Cargo.toml", "svc/go.mod", "svc/main.go",
                 ".wingbox/tsconfig.json"]
        units = type_gates.detect_units(files, type_gates.TypesConfig())
        self.assertEqual(
            ["typescript:.", "typescript:packages/a", "python:.", "rust:.", "go:svc"], [u.unit_id for u in units])
        limited = type_gates.detect_units(files, type_gates.parse_types_config({"max_projects": 1}))
        self.assertEqual(1, sum(1 for u in limited if u.language == "typescript"))
        off = type_gates.parse_types_config({"typescript": "off", "python": False})
        self.assertEqual(["rust:.", "go:svc"], [u.unit_id for u in type_gates.detect_units(files, off)])

    def test_the_types_section_of_the_config_is_forgiving_and_bounded(self) -> None:
        """/* REQ-TYPES-005: the `types:` section sets `enabled`, `timeout` (capped at 1800 s), `max_findings`, `max_projects` and the checker order per language (`typescript: [tsc]`, `python: off`); a value of the wrong type or an unknown checker name falls back to the default, and the file still parses as an architecture config. */"""
        config = type_gates.parse_types_config({
            "enabled": True, "timeout": 99999, "max_findings": "many", "typescript": ["TSC", "pyright", "tsc"],
            "python": "off", "go": ["nonsense"],
        })
        self.assertEqual((True, type_gates.MAX_TIMEOUT_SECONDS, type_gates.DEFAULT_MAX_FINDINGS),
                         (config.enabled, config.timeout, config.max_findings))
        self.assertEqual(("tsc",), config.checkers["typescript"])
        self.assertEqual((), config.checkers["python"])
        self.assertEqual(("go-vet",), config.checkers["go"])
        self.assertEqual(2, len(config.problems), config.problems)      # pyright for typescript, nonsense for go
        self.assertEqual(type_gates.TypesConfig(), type_gates.parse_types_config("nonsense"))
        self.assertEqual(type_gates.TypesConfig(), type_gates.parse_types_config({"trust_project": True}))
        arch_config = quality_gates._arch_config
        library = quality_gates._arch_library.load_library()
        parsed = arch_config.parse_config("types:\n  enabled: true\n  timeout: 30\n", library)
        self.assertIsInstance(parsed, arch_config.ConfigOk)
        self.assertIsInstance(arch_config.parse_config("types: yes\n", library), arch_config.ConfigErr)


@POSIX_ONLY
class CheckerLookupTest(unittest.TestCase):
    def test_a_checker_is_a_program_of_the_machine_never_of_the_repository(self) -> None:
        """/* REQ-TYPES-006: the checker is looked up on PATH only, and PATH entries that are empty, relative or inside the project are dropped, so a `tsc` the repository ships (in its root, or in a folder it adds to PATH) is never started; tsgo is preferred to tsc. */"""
        repo = make_repo(TS_FILES, build=False)
        self.addCleanup(shutil.rmtree, repo, True)
        fake = FakeChecker(self)
        fake.install("tsc", folder=repo / "tools" / "bin")
        fake.install("tsc", folder=repo)
        unit = type_gates.ProjectUnit("typescript", "", "tsconfig.json")
        hostile = os.pathsep.join(["", ".", "tools/bin", str(repo / "tools" / "bin"), str(repo)])
        choice, status, _ = type_gates.select_checker(unit, type_gates.TypesConfig(), str(repo), trusted=False,
                                                      path_value=hostile)
        self.assertEqual(("unavailable", None), (status, choice))
        outside = fake.install("tsc")
        choice, _, _ = type_gates.select_checker(unit, type_gates.TypesConfig(), str(repo), trusted=False,
                                                 path_value=hostile + os.pathsep + str(fake.bin))
        self.assertEqual((str(outside), False), (choice.executable, choice.runs_project_code))
        fake.install("tsgo")
        choice, _, _ = type_gates.select_checker(unit, type_gates.TypesConfig(), str(repo), trusted=False,
                                                 path_value=str(fake.bin))
        self.assertEqual("tsgo", choice.name)

    def test_checkers_that_can_run_project_code_need_the_users_trust(self) -> None:
        """/* REQ-TYPES-007: a checker that can run code the repository holds is skipped, with a `untrusted` note naming WINGBOX_TYPES_TRUST_PROJECT, unless the environment of the person who starts Wingbox sets it: a `node_modules/.bin` binary, `cargo check` (build scripts and procedural macros) and mypy when its configuration lists `plugins`; `.wingbox/config.yaml` cannot grant it. */"""
        repo = make_repo({**TS_FILES, "Cargo.toml": "[package]\nname='x'\n", "src/main.rs": "fn main() {}\n",
                          "mypy.ini": "[mypy]\nplugins = tools/plugin.py\n", "tools/run.py": "x = 1\n"}, build=False)
        self.addCleanup(shutil.rmtree, repo, True)
        fake = FakeChecker(self)
        local = fake.install("tsc", folder=repo / "node_modules" / ".bin")
        fake.install("cargo")
        fake.install("mypy")
        config = type_gates.parse_types_config({"python": ["mypy"]})
        ts_unit = type_gates.ProjectUnit("typescript", "", "tsconfig.json")
        rust_unit = type_gates.ProjectUnit("rust", "", "Cargo.toml")
        py_unit = type_gates.ProjectUnit("python", "", "mypy.ini")
        for unit in (ts_unit, rust_unit, py_unit):
            choice, status, note = type_gates.select_checker(unit, config, str(repo), trusted=False)
            self.assertEqual((None, "untrusted"), (choice, status), unit)
            self.assertIn(type_gates.TRUST_ENV, note)
        choice, _, _ = type_gates.select_checker(ts_unit, config, str(repo), trusted=True)
        self.assertEqual(str(local), choice.executable)
        self.assertTrue(type_gates.select_checker(rust_unit, config, str(repo), trusted=True)[0].runs_project_code)
        self.assertEqual("mypy", type_gates.select_checker(py_unit, config, str(repo), trusted=True)[0].name)
        (repo / "mypy.ini").write_text("[mypy]\nstrict = True\n", encoding="utf-8")
        self.assertIsNotNone(type_gates.select_checker(py_unit, config, str(repo), trusted=False)[0])
        (repo / ".wingbox").mkdir(exist_ok=True)
        (repo / ".wingbox" / "config.yaml").write_text("types:\n  trust_project: true\n", encoding="utf-8")
        self.assertFalse(type_gates.project_code_trusted({}))
        self.assertTrue(type_gates.project_code_trusted({type_gates.TRUST_ENV: "1"}))

    def test_each_checker_runs_offline_and_writes_nothing_into_the_project(self) -> None:
        """/* REQ-TYPES-008: the command lines and environments keep the guarantees: tsc/tsgo get --noEmit --composite false --incremental false --emitDeclarationOnly false (no .tsbuildinfo), mypy gets a cache folder and cargo a target folder below .wingbox/cache.types, cargo gets --offline --locked and CARGO_NET_OFFLINE, go vet gets GOPROXY=off, GOTOOLCHAIN=local and -mod=readonly. */"""
        cache = "/repo/.wingbox/cache.types"
        unit = type_gates.ProjectUnit("typescript", "", "tsconfig.json")
        tsc = type_gates.build_command(type_gates.CheckerChoice("tsc", "/bin/tsc", False), unit, None)
        for flag in ("--noEmit", "--composite", "--incremental", "--emitDeclarationOnly"):
            self.assertIn(flag, tsc)
        self.assertEqual(["false"] * 3, [tsc[tsc.index(f) + 1] for f in ("--composite", "--incremental", "--emitDeclarationOnly")])
        mypy = type_gates.build_command(type_gates.CheckerChoice("mypy", "/bin/mypy", False), unit, cache)
        self.assertEqual(os.path.join(cache, "mypy"), mypy[mypy.index("--cache-dir") + 1])
        self.assertIsNone(type_gates.build_command(type_gates.CheckerChoice("mypy", "/bin/mypy", False), unit, None))
        cargo_choice = type_gates.CheckerChoice("cargo", "/bin/cargo", True)
        cargo = type_gates.build_command(cargo_choice, unit, cache)
        self.assertTrue({"--offline", "--locked", "--message-format=json"} <= set(cargo))
        env = type_gates.build_environment(cargo_choice, unit, cache, {"PATH": "/bin"})
        self.assertEqual((os.path.join(cache, "cargo-target"), "true"), (env["CARGO_TARGET_DIR"], env["CARGO_NET_OFFLINE"]))
        go_env = type_gates.build_environment(type_gates.CheckerChoice("go-vet", "/bin/go", False), unit, None, {})
        self.assertEqual(("off", "local", "-mod=readonly"), (go_env["GOPROXY"], go_env["GOTOOLCHAIN"], go_env["GOFLAGS"]))


@POSIX_ONLY
class ProcessTest(unittest.TestCase):
    def test_a_checker_that_runs_too_long_is_killed_with_its_children(self) -> None:
        """/* REQ-TYPES-009: the time limit is strict: after the timeout the checker and the processes it started are killed (its whole process group), the call returns at once with `timed_out`, and no child is left running. */"""
        with tempfile.TemporaryDirectory() as folder:
            pid_file = os.path.join(folder, "child.pid")
            script = f'import subprocess, sys, time\nchild = subprocess.Popen(["/bin/sleep", "60"])\nopen({pid_file!r}, "w").write(str(child.pid))\ntime.sleep(60)\n'
            started = time.monotonic()
            out = type_gates.run_process([sys.executable, "-c", script], folder, dict(os.environ), 1.5)
            self.assertLess(time.monotonic() - started, 20)
            self.assertTrue(out.timed_out)
            child = int(Path(pid_file).read_text(encoding="utf-8"))
            deadline = time.monotonic() + 5
            while _is_alive(child) and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertFalse(_is_alive(child))

    def test_a_program_that_cannot_start_is_reported_not_raised(self) -> None:
        """/* REQ-TYPES-010: a checker that cannot be started (removed after it was found, not executable) is reported in the output as an error text, never raised through the gate. */"""
        out = type_gates.run_process(["/nonexistent/checker"], tempfile.gettempdir(), dict(os.environ), 5)
        self.assertIn("could not start", out.error)


def _is_alive(pid: int) -> bool:
    done = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return bool(done.stdout.strip()) and not done.stdout.strip().startswith("Z")


@POSIX_ONLY
class FamilyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeChecker(self)
        self.repo = make_repo(TS_FILES)
        self.addCleanup(shutil.rmtree, self.repo, True)
        self.fake.install("tsc")
        self.fake.say(TS2345)

    def gate(self, **options: object) -> quality_gates.QualityGateResult:
        options.setdefault("checks", ["types"])
        return quality_gates.run_quality_gates(str(self.repo), **options)  # type: ignore[arg-type]

    def test_diagnostics_become_findings_with_compiler_code_and_column(self) -> None:
        """/* REQ-TYPES-011: `--checks types` reports each compiler error as a TYPE001 finding in the family `types` with the exact file, line, severity and message, the compiler code in the message and in the metadata (`code`, `column`, `checker`), a stable fingerprint, and a failing status; `--fail-on error` and `--block-rules TYPE001` turn it into exit code 1. */"""
        result = self.gate()
        self.assertEqual(("fail", ("types",)), (result.status, result.checks_run))
        (finding,) = result.findings
        self.assertEqual(("TYPE001", "types", "error", "src/app.ts", 3), (
            finding.rule_id, finding.family, finding.severity, finding.file, finding.line))
        self.assertTrue(finding.message.startswith("TS2345: Argument of type 'string | undefined'"))
        self.assertEqual({"checker": "tsc", "code": "TS2345", "column": 6}, dict(finding.metadata))
        self.assertEqual(finding.fingerprint, self.gate(use_cache=False).findings[0].fingerprint)
        self.assertEqual(0, result.exit_code)
        self.assertEqual(1, self.gate(fail_on="error").exit_code)
        self.assertEqual(1, self.gate(block_rules=["TYPE001"]).exit_code)
        self.assertEqual({"types": 1}, dict(result.metrics.findings_by_family))

    def test_types_is_opt_in(self) -> None:
        """/* REQ-TYPES-012: the checker never starts unless asked: the default set and `all` do not contain `types` (and start no program), `types` named in --checks does, and `types: {enabled: true}` in .wingbox/config.yaml adds it to the default set and to `all`. */"""
        self.assertEqual(quality_gates.ALL_GATE_FAMILIES, self.gate(checks=None).checks_run)
        self.assertEqual(quality_gates.ALL_GATE_FAMILIES, self.gate(checks=["all"]).checks_run)
        self.assertEqual(0, self.fake.runs)
        self.assertEqual(quality_gates.ALL_GATE_FAMILIES + ("types",), self.gate(checks=["all", "types"]).checks_run)
        self.assertEqual(1, self.fake.runs)
        (self.repo / ".wingbox").mkdir(exist_ok=True)
        (self.repo / ".wingbox" / "config.yaml").write_text("types:\n  enabled: true\n", encoding="utf-8")
        self.assertIn("types", self.gate(checks=None).checks_run)
        self.assertIn("types", self.gate(checks=["all"]).checks_run)
        self.assertNotIn("types", self.gate(checks=["arch"]).checks_run)
        self.assertIn("unknown check family", self.gate(checks=["typez"]).error)

    def test_a_scoped_run_keeps_the_scope_and_its_importers(self) -> None:
        """/* REQ-TYPES-013: `--files` and `--diff` keep the diagnostics of the scoped files and of the files that import them (a changed signature breaks the callers), and drop the diagnostics of unrelated files; the checker still judges the whole project once. */"""
        self.fake.say(
            TS2345 + "src/other.ts(1,1): error TS2322: unrelated.\nsrc/lib.ts(1,8): error TS2322: in the scoped file.\n")
        scoped = self.gate(files=["src/lib.ts"])
        self.assertEqual({"src/app.ts", "src/lib.ts"}, {f.file for f in scoped.findings})
        self.assertEqual({"src/app.ts", "src/lib.ts", "src/other.ts"}, {f.file for f in self.gate().findings})
        (self.repo / "src" / "lib.ts").write_text("export function take(s: string): number { return 1; }\n", encoding="utf-8")
        diffed = self.gate(diff_ref="HEAD")
        self.assertEqual({"src/app.ts", "src/lib.ts"}, {f.file for f in diffed.findings})

    def test_unchanged_sources_are_served_from_the_cache(self) -> None:
        """/* REQ-TYPES-014: the result of a checker run is cached in .wingbox/cache.gate.json under a key made of the content hashes of the language's files, the checker program and its arguments: an unchanged repository does not start the checker again (also through the full-repository snapshot), an edit of a TypeScript file does, an edit of a README does not, `--no-cache` always does, and a checker that appears on PATH invalidates the snapshot. */"""
        self.gate()
        self.assertEqual(1, self.fake.runs)
        self.gate()
        self.gate(files=["src/app.ts"])
        self.assertEqual(1, self.fake.runs)
        (self.repo / "README.md").write_text("# notes\n", encoding="utf-8")
        self.gate()
        self.assertEqual(1, self.fake.runs)
        (self.repo / "src" / "other.ts").write_text("export const other = 2;\n", encoding="utf-8")
        self.gate()
        self.assertEqual(2, self.fake.runs)
        self.gate(use_cache=False)
        self.assertEqual(3, self.fake.runs)
        stored = json.loads((self.repo / ".wingbox" / "cache.gate.json").read_text(encoding="utf-8"))
        self.assertIn("types:typescript:.", stored["meta"])
        before = self.fake.runs
        self.gate()
        self.fake.install("tsgo")
        self.gate()
        self.assertEqual(before + 1, self.fake.runs)

    def test_an_incomplete_check_is_never_a_pass(self) -> None:
        """/* REQ-TYPES-015: a checker that is missing, not allowed, killed by the time limit or that fails without a diagnostic yields a TYPE003 finding naming the project and why (severity info when nothing could run, warning when it ran and did not finish), and the result of such a run is not cached. */"""
        os.environ["PATH"] = str(self.fake.git_only)        # no checker on PATH
        missing = self.gate()
        (finding,) = missing.findings
        self.assertEqual(("TYPE003", "info", "tsconfig.json"), (finding.rule_id, finding.severity, finding.file))
        self.assertIn("no typescript checker found on PATH", finding.message)
        self.assertEqual("warn", missing.status)
        os.environ["PATH"] = str(self.fake.bin)
        self.fake.say("", returncode=3)                    # exits 3 and prints nothing
        broken = self.gate(use_cache=False)
        self.assertEqual(("TYPE003", "warning"), (broken.findings[0].rule_id, broken.findings[0].severity))
        self.assertIn("exit 3", broken.findings[0].message)
        slow = self.fake.install("tsc", body="#!/bin/sh\nexec /bin/sleep 30\n")
        self.assertTrue(slow.exists())
        (self.repo / ".wingbox").mkdir(exist_ok=True)
        (self.repo / ".wingbox" / "config.yaml").write_text("types:\n  timeout: 1\n", encoding="utf-8")
        started = time.monotonic()
        timed_out = self.gate()
        self.assertLess(time.monotonic() - started, 25)
        self.assertEqual(("TYPE003", "warning"), (timed_out.findings[0].rule_id, timed_out.findings[0].severity))
        self.assertIn("killed", timed_out.findings[0].message)
        self.assertEqual("warn", timed_out.status)
        cache_file = self.repo / ".wingbox" / "cache.gate.json"
        stored = json.loads(cache_file.read_text(encoding="utf-8")) if cache_file.exists() else {"meta": {}}
        self.assertNotIn("types:typescript:.", stored["meta"])
        self.fake.install("tsc")                            # the checker is back: the unknown result was not kept
        self.fake.say(TS2345)
        os.environ["PATH"] = str(self.fake.bin)
        self.assertEqual("TYPE001", self.gate().findings[0].rule_id)

    def test_the_config_picks_the_checker_of_each_backend(self) -> None:
        """/* REQ-TYPES-022: `typescript:`, `python:`, `rust:` and `go:` in the `types:` section each name the checker (or an ordered fallback list) of that backend from the known ones (tsgo, tsc, pyright, mypy, cargo, go-vet); only the named checkers are tried, so `typescript: [tsc]` runs tsc although tsgo is installed, `[tsgo]` alone reports TYPE003 when tsgo is missing, and a name that is not a checker of that backend is reported as an info TYPE003 on .wingbox/config.yaml instead of being dropped silently. */"""
        self.fake.install("tsgo")
        (self.repo / ".wingbox").mkdir(exist_ok=True)
        config = self.repo / ".wingbox" / "config.yaml"
        config.write_text("types:\n  typescript: [tsc]\n", encoding="utf-8")
        self.gate()
        self.assertEqual(1, self.fake.runs)
        self.assertEqual("tsc", json.loads((self.repo / ".wingbox" / "cache.gate.json").read_text(encoding="utf-8"))
                         ["meta"]["types:typescript:."]["rows"][0][8])
        (self.fake.bin / "tsgo").unlink()
        config.write_text("types:\n  typescript: [tsgo]\n", encoding="utf-8")
        only_tsgo = self.gate(use_cache=False)
        self.assertEqual(["TYPE003"], [f.rule_id for f in only_tsgo.findings])
        self.assertIn("looked for: tsgo", only_tsgo.findings[0].message)
        config.write_text("types:\n  typescript: [pyright, tsc]\n  go: gopls\n", encoding="utf-8")
        mixed = self.gate(use_cache=False)
        notes = [f.message for f in mixed.findings if f.metadata.get("status") == "config"]
        self.assertEqual(2, len(notes), notes)
        self.assertTrue(any("'pyright' is not a typescript checker" in n for n in notes))
        self.assertTrue(any("'gopls' is not a go checker" in n for n in notes))
        self.assertIn("TYPE001", [f.rule_id for f in mixed.findings])

    def test_a_rust_project_runs_cargo_offline_and_only_with_trust(self) -> None:
        """/* REQ-TYPES-016: a Rust project is checked with `cargo check --message-format=json --offline --locked`, the target folder below .wingbox/cache.types and CARGO_NET_OFFLINE set, in the project folder; without WINGBOX_TYPES_TRUST_PROJECT=1 cargo is not started and a TYPE003 info finding says why. */"""
        repo = make_repo({"Cargo.toml": "[package]\nname='x'\n", "Cargo.lock": "# lock\n", "src/main.rs": "fn main() {}\n"})
        self.addCleanup(shutil.rmtree, repo, True)
        self.fake.install("cargo")
        message = {"reason": "compiler-message", "message": {
            "message": "mismatched types", "level": "error", "code": {"code": "E0308"},
            "spans": [{"file_name": "src/main.rs", "line_start": 1, "line_end": 1, "column_start": 24,
                       "column_end": 27, "is_primary": True}]}}
        self.fake.say(json.dumps(message) + "\n", returncode=101)
        refused = quality_gates.run_quality_gates(str(repo), checks=["types"])
        self.assertEqual(0, self.fake.runs)
        self.assertEqual(("TYPE003", "info"), (refused.findings[0].rule_id, refused.findings[0].severity))
        self.assertIn(type_gates.TRUST_ENV, refused.findings[0].message + refused.findings[0].hint)
        with mock.patch.dict(os.environ, {type_gates.TRUST_ENV: "1"}):
            allowed = quality_gates.run_quality_gates(str(repo), checks=["types"])
        (finding,) = allowed.findings
        self.assertEqual(("TYPE001", "src/main.rs", 1, "E0308"), (
            finding.rule_id, finding.file, finding.line, finding.metadata["code"]))
        (call,) = self.fake.recorded_calls()
        self.assertIn(f"cwd={repo}", call)
        self.assertIn("check --message-format=json --offline --locked", call)
        self.assertIn(f"target={repo}/.wingbox/cache.types/cargo-target", call)
        self.assertIn("offline=true", call)

    def test_a_real_checker_leaves_the_project_untouched(self) -> None:
        """/* REQ-TYPES-017: with a real tsc or tsgo, a `composite`/`declaration` project is checked without writing anything outside .wingbox/ (no .tsbuildinfo, no declaration files), and the error `noUncheckedIndexedAccess` produces (TS2345, `string | undefined`) is reported at its exact line and column. */"""
        (self.repo / "tsconfig.json").write_text(
            '{"compilerOptions": {"strict": true, "noUncheckedIndexedAccess": true, "composite": true, '
            '"declaration": true, "emitDeclarationOnly": true, "outDir": "dist", "rootDir": "src"}, "include": ["src"]}\n',
            encoding="utf-8")
        real = next((found for found in (shutil.which("tsgo", path=ORIGINAL_PATH), shutil.which("tsc", path=ORIGINAL_PATH))
                     if found), None)
        if real is None:
            before = _snapshot(self.repo)
            result = self.gate()
            self.assertEqual(before, _snapshot(self.repo))
            self.assertTrue(any(f.rule_id == "TYPE003" for f in result.findings), result.findings)
            return
        self.fake.install(os.path.basename(real), body=f'#!/bin/sh\nexec "{real}" "$@"\n')
        node = shutil.which("node", path=ORIGINAL_PATH)          # the checkers are node programs or shims of one
        os.environ["PATH"] = os.pathsep.join(
            [str(self.fake.bin), os.path.dirname(real), *([os.path.dirname(node)] if node else [])])
        before = _snapshot(self.repo)
        result = self.gate()
        self.assertEqual(before, _snapshot(self.repo))
        finding = next(f for f in result.findings if f.metadata.get("code") == "TS2345")
        self.assertEqual(("src/app.ts", 3, 6), (finding.file, finding.line, finding.metadata["column"]))


def _snapshot(folder: Path) -> dict[str, tuple[int, int]]:
    """Every path of the project outside .git and .wingbox with its size and modification time."""
    found: dict[str, tuple[int, int]] = {}
    for path in sorted(folder.rglob("*")):
        relative = path.relative_to(folder).as_posix()
        if relative.split("/")[0] in (".git", ".wingbox"):
            continue
        status = path.lstat()
        found[relative] = (status.st_size, status.st_mtime_ns)
    return found


@POSIX_ONLY
class WatchTest(unittest.TestCase):
    def test_watch_replaces_the_whole_family_on_every_change(self) -> None:
        """/* REQ-TYPES-018: `wingbox watch` (RealtimeGateSession) keeps the `types` findings of the last checker run for the whole project: an unchanged poll is a memory hit that starts no checker, a source edit re-runs the checker once (served from the cache while the sources are unchanged) and replaces every `types` finding, including those in files the edit did not touch, and a README edit starts no checker. */"""
        fake = FakeChecker(self)
        repo = make_repo(TS_FILES)
        self.addCleanup(shutil.rmtree, repo, True)
        fake.install("tsc")
        fake.say(TS2345)
        import code_graph_search
        graph = code_graph_search.CodeGraph()
        graph.load(str(repo / ".wingbox" / "index.sexp"), str(repo))
        session = gate_watch.RealtimeGateSession(str(repo))
        try:
            first = session.evaluate(preloaded_graph=graph, checks=["types"])
            self.assertEqual("full", first.mode)
            self.assertEqual(["src/app.ts"], [f.file for f in first.result.findings])
            self.assertEqual("memory_hit", session.evaluate(preloaded_graph=graph, checks=["types"]).mode)
            self.assertEqual(1, fake.runs)

            fake.say("src/other.ts(1,14): error TS2322: Type 'number' is not assignable to type 'string'.\n")
            (repo / "src" / "lib.ts").write_text("export function take(s: string): number { return 2; }\n", encoding="utf-8")
            second = session.evaluate(preloaded_graph=graph, checks=["types"])
            self.assertEqual("incremental", second.mode)
            self.assertEqual(2, fake.runs)
            self.assertEqual(["src/other.ts"], [f.file for f in second.result.findings])
            self.assertNotIn("src/other.ts", second.impacted_files)

            (repo / "README.md").write_text("# x\n", encoding="utf-8")
            third = session.evaluate(preloaded_graph=graph, checks=["types"])
            self.assertEqual(2, fake.runs)
            self.assertEqual(["src/other.ts"], [f.file for f in third.result.findings])

            (repo / "src" / "other.ts").unlink()
            fake.say("", returncode=0)
            fourth = session.evaluate(preloaded_graph=graph, checks=["types"])
            self.assertEqual(3, fake.runs)
            self.assertEqual([], list(fourth.result.findings))
        finally:
            session.close()


@POSIX_ONLY
class SurfaceTest(unittest.TestCase):
    def test_cli_and_mcp_accept_types_and_all_stays_the_default_set(self) -> None:
        """/* REQ-TYPES-019: `wingbox gate --checks types`, `wingbox watch --checks types` and the MCP `quality_gate` tool accept `types` and the rule codes TYPE001-TYPE003 for --block-rules; `all` still means the nine default families; the usage texts name `types`, say it is opt-in and name WINGBOX_TYPES_TRUST_PROJECT. */"""
        self.assertIn("types", cli._GATE_ALLOWED_CHECKS)
        for rule in ("TYPE001", "TYPE002", "TYPE003"):
            self.assertIn(rule, cli._GATE_ALLOWED_RULES)
            self.assertIn(rule, quality_gates.RULE_CATALOG)
        self.assertIn("opt-in", cli.GATE_USAGE)
        self.assertIn("WINGBOX_TYPES_TRUST_PROJECT", cli.GATE_USAGE)
        self.assertIn("types", cli.WATCH_USAGE)
        fake = FakeChecker(self)
        repo = make_repo(TS_FILES)
        self.addCleanup(shutil.rmtree, repo, True)
        fake.install("tsc")
        fake.say(TS2345)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli._run_gate_cli(["--checks", "types", "--json", "--no-refresh", "--fail-on", "error",
                                      "--root", str(repo)], str(repo), prefix="wingbox gate", usage=cli.GATE_USAGE)
        self.assertEqual(1, code, err.getvalue())
        payload = json.loads(out.getvalue())
        self.assertEqual(["types"], payload["checks_run"])
        self.assertEqual("TYPE001", payload["findings"][0]["rule_id"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            cli._run_gate_cli(["--checks", "all", "--json", "--no-refresh", "--root", str(repo)], str(repo),
                              prefix="wingbox gate", usage=cli.GATE_USAGE)
        self.assertEqual(list(quality_gates.ALL_GATE_FAMILIES), json.loads(out.getvalue())["checks_run"])
        tool = mcp_server.TOOLS_BY_NAME["quality_gate"]
        self.assertIn("types", tool.properties["checks"]["description"])
        self.assertIn("WINGBOX_TYPES_TRUST_PROJECT", tool.properties["checks"]["description"])
        self.assertIn("`types`", tool.description)

    def test_formats_carry_the_column_and_the_rules(self) -> None:
        """/* REQ-TYPES-020: the output formats keep the column of a `types` finding: `:col` in S-expressions, `file:line:col` in the human report, `col=` in GitHub annotations and `startColumn` in SARIF, and the JSON metadata holds `code` and `column`; the rules TYPE001-TYPE003 are in the SARIF rule list. */"""
        fake = FakeChecker(self)
        repo = make_repo(TS_FILES)
        self.addCleanup(shutil.rmtree, repo, True)
        fake.install("tsc")
        fake.say(TS2345)
        result = quality_gates.run_quality_gates(str(repo), checks=["types"])
        self.assertIn(":col 6", formats.format_gate_sexp(result))
        self.assertIn("src/app.ts:3:6", formats.format_gate_human(result))
        self.assertIn("col=6", formats.format_gate_github(result))
        sarif = json.loads(formats.format_gate_sarif(result))
        run = sarif["runs"][0]
        self.assertEqual(6, run["results"][0]["locations"][0]["physicalLocation"]["region"]["startColumn"])
        self.assertTrue({"TYPE001", "TYPE002", "TYPE003"} <= {r["id"] for r in run["tool"]["driver"]["rules"]})
        self.assertEqual("TS2345", json.loads(formats.format_gate_json(result))["findings"][0]["metadata"]["code"])


class IntegrationGuardTest(unittest.TestCase):
    def test_the_adapter_opens_no_network_connection_and_the_merkle_hints_work(self) -> None:
        """/* REQ-TYPES-021: the adapter imports nothing that can open a network connection and starts a checker through one call, `run_process`; the gate cache hands its stat hints to `build_merkle_tree` so the tree built for the types family does not re-read files that did not change. */"""
        source = (ROOT / "scripts" / "type_gates.py").read_text(encoding="utf-8")
        self.assertEqual(1, source.count("subprocess.Popen("))
        for banned in ("socket", "urllib", "http.client", "requests", "shell=True"):
            self.assertNotIn(banned, source.replace("`", ""), banned)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "a.ts").write_text("export const a = 1;\n", encoding="utf-8")
            old = time.time() - 100
            os.utime(root / "a.ts", (old, old))
            cache = gate_cache.GateCache.load(str(root))
            sha = cache.file_sha256("a.ts")
            cache.put_section("a.ts", sha, "probe", 1)
            tree = gate_cache.build_merkle_tree(str(root), prev_files=cache.merkle_prev_files())
            self.assertEqual(sha, tree.files["a.ts"][0])
            self.assertEqual({"a.ts"}, set(cache.merkle_prev_files()))


if __name__ == "__main__":
    unittest.main()
