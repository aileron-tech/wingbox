"""Unit and CLI end-to-end tests for bidirectional `wingbox coverage` (`for`, `of`, `gaps`)."""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from scripts import build_code_graph, coverage  # noqa: E402
from wingbox import cli  # noqa: E402


def _run_cli(*argv: str, cwd: str | None = None) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    old_cwd = os.getcwd()
    try:
        if cwd is not None:
            os.chdir(cwd)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(list(argv))
    finally:
        os.chdir(old_cwd)
    return int(rc), out.getvalue(), err.getvalue()


class _CoverageProject:
    """Temporary repository built with Wingbox for coverage tests."""

    def __init__(self, files: dict[str, str], init_git: bool = False) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.root = Path(self._dir.name).resolve()
        for rel, content in files.items():
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        if init_git:
            subprocess.run(["git", "-C", str(self.root), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(self.root), "config", "user.email", "dev@example.com"], check=True)
            subprocess.run(["git", "-C", str(self.root), "config", "user.name", "Dev"], check=True)
            subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)
            subprocess.run(["git", "-C", str(self.root), "commit", "-q", "-m", "initial"], check=True)
        self.rebuild()

    def rebuild(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            assert build_code_graph.main(["--root", str(self.root)]) == 0

    def cli(self, *argv: str) -> tuple[int, str, str]:
        return _run_cli(*argv, "--root", str(self.root), "--no-refresh")

    def close(self) -> None:
        self._dir.cleanup()

    def __enter__(self) -> _CoverageProject:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def _specificity_tree() -> dict[str, str]:
    """A repo with a unit test (1 prod module) vs a broad integration test (42 prod modules)."""
    files: dict[str, str] = {
        "app/__init__.py": "",
        "app/calc.py": (
            "def add(a: int, b: int) -> int:\n"
            "    return a + b\n"
            "\n"
            "def unused_fn(x: int) -> int:\n"
            "    y = x * 2\n"
            "    return y + 1\n"
        ),
        "app/service.py": (
            "from app.calc import add\n"
            "\n"
            "def run_service(x: int) -> int:\n"
            "    return add(x, 1)\n"
        ),
        "app/orphan.py": "def lonely() -> int:\n    return 42\n",
        "tests/test_unit_calc.py": (
            "from app.calc import add\n"
            "\n"
            "def test_add():\n"
            "    assert add(2, 3) == 5\n"
        ),
        "tests/test_service.py": (
            "from app.service import run_service\n"
            "\n"
            "def test_service():\n"
            "    assert run_service(1) == 2\n"
        ),
    }
    # 40 extra production modules imported by one broad integration test
    broad_imports = ["from app.calc import add\n"]
    for i in range(40):
        files[f"app/mod_{i:02d}.py"] = f"def fn_{i:02d}() -> int:\n    return {i}\n"
        broad_imports.append(f"from app.mod_{i:02d} import fn_{i:02d}\n")
    broad_imports.append("\ndef test_everything():\n    assert add(1, 1) == 2\n")
    files["tests/test_integration_all.py"] = "".join(broad_imports)
    return files


class CoverageModuleTests(unittest.TestCase):
    def test_coverage_for_ranks_unit_tests_above_broad_integration_tests(self) -> None:
        """/* REQ-COV-001: `wingbox coverage for <file>` returns direct and transitive covering tests ranked by
        specificity (a unit test touching 1-2 production modules ranks above a broad integration test touching
        40+ modules), tagged `:basis static-graph`, across default S-expression, `--json`, and `--human`. */"""
        with _CoverageProject(_specificity_tree()) as proj:
            rc, sexp, err = proj.cli("coverage", "for", "app/calc.py")
            self.assertEqual(0, rc, err)
            self.assertIn("(coverage-for app/calc.py :kind file :basis static-graph", sexp)
            self.assertIn(":basis static-graph", sexp)

            rc_j, raw_j, err_j = proj.cli("coverage", "for", "app/calc.py", "--json")
            self.assertEqual(0, rc_j, err_j)
            cov = json.loads(raw_j)["coverage"]
            self.assertEqual("for", cov["command"])
            self.assertEqual("static-graph", cov["basis"])
            self.assertEqual("app/calc.py", cov["file"])
            tests = cov["tests"]
            test_files = [t["file"] for t in tests]
            self.assertEqual(
                ["tests/test_unit_calc.py", "tests/test_integration_all.py", "tests/test_service.py"],
                test_files,
            )
            self.assertGreater(tests[0]["specificity"], tests[1]["specificity"])
            self.assertEqual(1, tests[0]["production_count"])
            self.assertGreaterEqual(tests[1]["production_count"], 41)
            self.assertEqual("direct", tests[0]["kind"])
            self.assertEqual("transitive", tests[2]["kind"])
            self.assertEqual("app/service.py", tests[2]["via"])

            rc_h, human, _ = proj.cli("coverage", "for", "app/calc.py", "--human")
            self.assertEqual(0, rc_h)
            self.assertIn("Coverage for app/calc.py", human)
            self.assertIn("tests/test_unit_calc.py", human)

    def test_coverage_for_symbol_and_ambiguous_symbol(self) -> None:
        """/* REQ-COV-002: `wingbox coverage for <file::symbol>` and `wingbox coverage for <symbol>` resolve
        exact symbol spans, prioritize tests referencing that symbol, and report ambiguous candidates when a
        bare symbol has multiple definitions. */"""
        files = _specificity_tree()
        files["app/dup.py"] = "def add(a: int, b: int) -> int:\n    return a + b\n"
        with _CoverageProject(files) as proj:
            rc, raw, err = proj.cli("coverage", "for", "app/calc.py::add", "--json")
            self.assertEqual(0, rc, err)
            cov = json.loads(raw)["coverage"]
            self.assertEqual("symbol", cov["target_kind"])
            self.assertEqual("add", cov["symbol"])
            self.assertEqual(1, cov["line"])
            self.assertEqual(2, cov["end_line"])
            self.assertEqual("tests/test_unit_calc.py", cov["tests"][0]["file"])
            self.assertIn("add", cov["tests"][0]["symbol_refs"])

            # Unique bare symbol resolves directly
            rc_u, raw_u, _ = proj.cli("coverage", "for", "run_service", "--json")
            self.assertEqual(0, rc_u)
            self.assertEqual("app/service.py", json.loads(raw_u)["coverage"]["file"])

            # Ambiguous bare symbol reports candidates with exit 1
            rc_a, raw_a, _ = proj.cli("coverage", "for", "add", "--json")
            self.assertEqual(1, rc_a)
            doc_a = json.loads(raw_a)
            self.assertEqual("ambiguous", doc_a["error"]["code"])
            self.assertEqual(["app/calc.py::add", "app/dup.py::add"], doc_a["coverage"]["candidates"])

    def test_coverage_of_test_file_lists_sources_symbols_and_specificity(self) -> None:
        """/* REQ-COV-003: `wingbox coverage of <test_file>` lists exact direct and transitive production
        modules and referenced symbols covered by `<test_file>` along with specificity counts across S-exp,
        `--json`, and `--human`. */"""
        with _CoverageProject(_specificity_tree()) as proj:
            rc, raw, err = proj.cli("coverage", "of", "tests/test_service.py", "--json")
            self.assertEqual(0, rc, err)
            cov = json.loads(raw)["coverage"]
            self.assertEqual("of", cov["command"])
            self.assertEqual("tests/test_service.py", cov["test_file"])
            self.assertEqual(1, cov["direct_files"])
            self.assertEqual(1, cov["transitive_files"])
            self.assertEqual(2, cov["total_files"])
            self.assertEqual(0.5, cov["specificity"])
            by_file = {s["file"]: s for s in cov["sources"]}
            self.assertEqual("direct", by_file["app/service.py"]["kind"])
            self.assertIn("run_service", by_file["app/service.py"]["symbols"])
            self.assertEqual("transitive", by_file["app/calc.py"]["kind"])

            rc_s, sexp, _ = proj.cli("coverage", "of", "tests/test_service.py")
            self.assertEqual(0, rc_s)
            self.assertIn("(coverage-of tests/test_service.py :basis static-graph", sexp)
            self.assertIn("(:symbols run_service)", sexp)

            rc_h, human, _ = proj.cli("coverage", "of", "tests/test_service.py", "--human")
            self.assertEqual(0, rc_h)
            self.assertIn("Coverage of tests/test_service.py", human)

    def test_coverage_gaps_repo_mode(self) -> None:
        """/* REQ-COV-004: `wingbox coverage gaps` in repo mode lists production files with zero covering tests
        and excludes covered production files and test files. */"""
        with _CoverageProject(_specificity_tree()) as proj:
            rc, raw, err = proj.cli("coverage", "gaps", "--json")
            self.assertEqual(0, rc, err)
            cov = json.loads(raw)["coverage"]
            self.assertEqual("repo", cov["mode"])
            self.assertEqual(1, cov["gap_count"])
            self.assertEqual(["app/orphan.py"], [g["file"] for g in cov["gaps"]])
            self.assertEqual("no-covering-tests", cov["gaps"][0]["reason"])
            self.assertEqual("static-graph", cov["gaps"][0]["basis"])

            rc_s, sexp, _ = proj.cli("coverage", "gaps")
            self.assertEqual(0, rc_s)
            self.assertIn("(coverage-gaps :mode repo", sexp)
            self.assertIn("app/orphan.py", sexp)

    def test_coverage_gaps_diff_mode(self) -> None:
        """/* REQ-COV-005: `wingbox coverage gaps --diff [REF]` reports changed production files and changed
        functions/symbols from git diff that have zero covering tests. */"""
        files = {
            "app/calc.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
            "app/orphan.py": "def lonely() -> int:\n    return 1\n",
            "tests/test_calc.py": "from app.calc import add\ndef test_add():\n    assert add(1, 2) == 3\n",
        }
        with _CoverageProject(files, init_git=True) as proj:
            # Edit both orphan.py (uncovered) and add an uncovered function to calc.py
            (proj.root / "app/orphan.py").write_text(
                "def lonely() -> int:\n    return 2\n", encoding="utf-8"
            )
            (proj.root / "app/calc.py").write_text(
                "def add(a: int, b: int) -> int:\n    return a + b\n\n"
                "def brand_new(x: int) -> int:\n    return x * 3\n",
                encoding="utf-8",
            )
            proj.rebuild()

            rc, raw, err = proj.cli("coverage", "gaps", "--diff", "HEAD", "--json")
            self.assertEqual(0, rc, err)
            cov = json.loads(raw)["coverage"]
            self.assertEqual("diff", cov["mode"])
            self.assertEqual("HEAD", cov["diff_ref"])
            gap_keys = {(g["scope"], g["file"], g["symbol"]) for g in cov["gaps"]}
            self.assertIn(("file", "app/orphan.py", None), gap_keys)
            self.assertIn(("symbol", "app/orphan.py", "lonely"), gap_keys)
            self.assertIn(("symbol", "app/calc.py", "brand_new"), gap_keys)
            self.assertNotIn(("symbol", "app/calc.py", "add"), gap_keys)

    def test_coverage_gaps_file_mode_lists_uncovered_symbols_with_exact_spans(self) -> None:
        """/* REQ-COV-006: `wingbox coverage gaps <file>` lists every uncovered function, method, and class
        symbol inside `<file>` with exact `line..end_line` spans, and attaches hit/missed stats when `--from`
        is provided. */"""
        files = {
            "app/math_ops.py": (
                "def add(a: int, b: int) -> int:\n"
                "    return a + b\n"
                "\n"
                "def dead_helper(x: int) -> int:\n"
                "    val = x + 1\n"
                "    return val\n"
                "\n"
                "class UncoveredBox:\n"
                "    def value(self) -> int:\n"
                "        return 7\n"
            ),
            "tests/test_math_ops.py": (
                "from app.math_ops import add\n"
                "def test_add():\n"
                "    assert add(1, 2) == 3\n"
            ),
        }
        with _CoverageProject(files) as proj:
            rc, raw, err = proj.cli("coverage", "gaps", "app/math_ops.py", "--json")
            self.assertEqual(0, rc, err)
            cov = json.loads(raw)["coverage"]
            self.assertEqual("file", cov["mode"])
            self.assertEqual("app/math_ops.py", cov["target"])
            by_sym = {g["symbol"]: g for g in cov["gaps"]}
            self.assertNotIn("add", by_sym)
            self.assertIn("dead_helper", by_sym)
            self.assertEqual((4, 6), (by_sym["dead_helper"]["line"], by_sym["dead_helper"]["end_line"]))
            self.assertIn("UncoveredBox", by_sym)
            self.assertEqual((8, 10), (by_sym["UncoveredBox"]["line"], by_sym["UncoveredBox"]["end_line"]))
            self.assertIn("UncoveredBox.value", by_sym)
            self.assertEqual((9, 10), (by_sym["UncoveredBox.value"]["line"], by_sym["UncoveredBox.value"]["end_line"]))

            # With dynamic LCOV report showing missed line inside add too
            lcov = proj.root / "lcov.info"
            lcov.write_text(
                "SF:app/math_ops.py\n"
                "DA:1,1\nDA:2,1\n"
                "DA:4,0\nDA:5,0\nDA:6,0\n"
                "DA:8,0\nDA:9,0\nDA:10,0\n"
                "end_of_record\n",
                encoding="utf-8",
            )
            rc2, raw2, err2 = proj.cli("coverage", "gaps", "app/math_ops.py", "--from", str(lcov), "--json")
            self.assertEqual(0, rc2, err2)
            cov2 = json.loads(raw2)["coverage"]
            by_sym2 = {g["symbol"]: g for g in cov2["gaps"]}
            self.assertEqual(0, by_sym2["dead_helper"]["hit_lines"])
            self.assertEqual(3, by_sym2["dead_helper"]["executable_lines"])
            self.assertEqual(["4-6"], by_sym2["dead_helper"]["missed_ranges"])

    def test_coverage_gaps_symbol_mode_reports_exact_status_and_ranges(self) -> None:
        """/* REQ-COV-007: `wingbox coverage gaps <file::symbol>` and `wingbox coverage gaps <symbol>` return
        exact coverage status, static covering tests, and covered vs uncovered line ranges for that symbol. */"""
        files = {
            "app/branch.py": (
                "def classify(n: int) -> str:\n"
                "    if n > 0:\n"
                "        return 'pos'\n"
                "    return 'nonpos'\n"
            ),
            "tests/test_branch.py": (
                "from app.branch import classify\n"
                "def test_pos():\n"
                "    assert classify(5) == 'pos'\n"
            ),
        }
        with _CoverageProject(files) as proj:
            lcov = proj.root / "lcov.info"
            lcov.write_text(
                "SF:app/branch.py\nDA:1,1\nDA:2,1\nDA:3,1\nDA:4,0\nend_of_record\n",
                encoding="utf-8",
            )
            # Both file::symbol and bare symbol work
            for target in ("app/branch.py::classify", "classify"):
                with self.subTest(target=target):
                    rc, raw, err = proj.cli("coverage", "gaps", target, "--from", str(lcov), "--json")
                    self.assertEqual(0, rc, err)
                    cov = json.loads(raw)["coverage"]
                    self.assertEqual("symbol", cov["mode"])
                    self.assertEqual(1, cov["gap_count"])
                    item = cov["gaps"][0]
                    self.assertTrue(item["has_gap"])
                    self.assertEqual("uncovered-lines", item["reason"])
                    self.assertEqual(["tests/test_branch.py"], item["static_tests"])
                    self.assertEqual(["1-3"], item["covered_ranges"])
                    self.assertEqual(["4"], item["missed_ranges"])
                    self.assertEqual(0.75, item["line_rate"])

            # Without dynamic report, statically covered symbol reports gap_count=0 and reason='covered'
            rc_s, raw_s, _ = proj.cli("coverage", "gaps", "classify", "--json")
            self.assertEqual(0, rc_s)
            cov_s = json.loads(raw_s)["coverage"]
            self.assertEqual(0, cov_s["gap_count"])
            self.assertEqual("covered", cov_s["gaps"][0]["reason"])
            self.assertFalse(cov_s["gaps"][0]["has_gap"])

    def test_dynamic_parser_lcov(self) -> None:
        """/* REQ-COV-008: `--from` parses LCOV (`lcov.info`) reports including `TN:` test names and maps
        hit/missed lines onto Wingbox file and symbol spans with `:basis dynamic-coverage` / merged basis. */"""
        files = {
            "app/calc.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
            "tests/test_calc.py": "from app.calc import add\ndef test_add():\n    assert add(1, 2) == 3\n",
        }
        with _CoverageProject(files) as proj:
            lcov = proj.root / "lcov.info"
            lcov.write_text(
                "TN:tests/test_calc.py::test_add\n"
                f"SF:{proj.root / 'app/calc.py'}\n"
                "DA:1,2\n"
                "DA:2,2\n"
                "end_of_record\n",
                encoding="utf-8",
            )
            rc, raw, err = proj.cli("coverage", "for", "app/calc.py::add", "--from", str(lcov), "--json")
            self.assertEqual(0, rc, err)
            cov = json.loads(raw)["coverage"]
            self.assertEqual("lcov", cov["report_format"])
            self.assertEqual(2, cov["dynamic"]["hit_lines"])
            self.assertEqual(2, cov["dynamic"]["executable_lines"])
            self.assertEqual(1.0, cov["dynamic"]["line_rate"])
            self.assertEqual("static-graph+dynamic-coverage", cov["tests"][0]["basis"])

    def test_dynamic_parser_cobertura_xml_and_xxe_rejection(self) -> None:
        """/* REQ-COV-009: `--from` parses Cobertura XML (`coverage.xml`) reports onto file and symbol spans
        and rejects XML documents containing DOCTYPE or ENTITY declarations. */"""
        files = {
            "app/calc.py": "def add(a: int, b: int) -> int:\n    if a < 0:\n        return 0\n    return a + b\n",
            "tests/test_calc.py": "from app.calc import add\ndef test_add():\n    assert add(1, 2) == 3\n",
        }
        with _CoverageProject(files) as proj:
            xml_path = proj.root / "coverage.xml"
            xml_path.write_text(
                '<?xml version="1.0" ?>\n'
                '<coverage version="7.0">\n'
                f'  <sources><source>{proj.root}</source></sources>\n'
                '  <packages><package name="app"><classes>\n'
                '    <class name="calc.py" filename="app/calc.py">\n'
                '      <lines>\n'
                '        <line number="1" hits="1"/>\n'
                '        <line number="2" hits="1"/>\n'
                '        <line number="3" hits="0"/>\n'
                '        <line number="4" hits="1"/>\n'
                '      </lines>\n'
                '    </class>\n'
                '  </classes></package></packages>\n'
                '</coverage>\n',
                encoding="utf-8",
            )
            rc, raw, err = proj.cli("coverage", "for", "app/calc.py::add", "--from", str(xml_path), "--json")
            self.assertEqual(0, rc, err)
            cov = json.loads(raw)["coverage"]
            self.assertEqual("cobertura", cov["report_format"])
            self.assertEqual(3, cov["dynamic"]["hit_lines"])
            self.assertEqual(4, cov["dynamic"]["executable_lines"])
            self.assertEqual([3], cov["dynamic"]["missed_lines"])

            # Reject DOCTYPE / ENTITY
            bad_xml = proj.root / "bad.xml"
            bad_xml.write_text('<!DOCTYPE foo [<!ENTITY x "y">]><coverage/>', encoding="utf-8")
            rc_bad, raw_bad, _ = proj.cli("coverage", "for", "app/calc.py", "--from", str(bad_xml), "--json")
            self.assertEqual(2, rc_bad)
            self.assertIn("DOCTYPE", json.loads(raw_bad)["error"]["message"])

    def test_dynamic_parser_go_cover_out(self) -> None:
        """/* REQ-COV-010: `--from` parses Go `cover.out` reports (stripping the `go.mod` module prefix) and
        maps hit/missed lines onto Go function spans. */"""
        files = {
            "go.mod": "module example.com/demo\n\ngo 1.22\n",
            "pkg/calc.go": (
                "package pkg\n"
                "\n"
                "func Sum(a int, b int) int {\n"
                "    return a + b\n"
                "}\n"
                "\n"
                "func Unused(x int) int {\n"
                "    return x * 2\n"
                "}\n"
            ),
            "pkg/calc_test.go": (
                "package pkg\n"
                'import "testing"\n'
                "func TestSum(t *testing.T) {\n"
                "    if Sum(1, 2) != 3 { t.Fatal() }\n"
                "}\n"
            ),
        }
        with _CoverageProject(files) as proj:
            go_cov = proj.root / "cover.out"
            go_cov.write_text(
                "mode: set\n"
                "example.com/demo/pkg/calc.go:3.28,5.2 1 1\n"
                "example.com/demo/pkg/calc.go:7.24,9.2 1 0\n",
                encoding="utf-8",
            )
            rc, raw, err = proj.cli("coverage", "gaps", "pkg/calc.go", "--from", str(go_cov), "--json")
            self.assertEqual(0, rc, err)
            cov = json.loads(raw)["coverage"]
            self.assertEqual("go-cover", cov["report_format"])
            syms = {g["symbol"]: g for g in cov["gaps"]}
            self.assertNotIn("Sum", syms)
            self.assertIn("Unused", syms)
            self.assertEqual(0, syms["Unused"]["hit_lines"])
            self.assertEqual(["7-9"], syms["Unused"]["missed_ranges"])

    def test_dynamic_parser_jest_coverage_final_json(self) -> None:
        """/* REQ-COV-011: `--from` parses Jest/Vitest/Istanbul `coverage-final.json` reports and maps
        statement hit/missed lines onto TypeScript function spans. */"""
        files = {
            "src/calc.ts": (
                "export function double(n: number): number {\n"
                "  return n * 2;\n"
                "}\n"
                "\n"
                "export function triple(n: number): number {\n"
                "  return n * 3;\n"
                "}\n"
            ),
            "src/calc.test.ts": (
                'import { double } from "./calc";\n'
                "export const ok = double(2) === 4;\n"
            ),
        }
        with _CoverageProject(files) as proj:
            jest_path = proj.root / "coverage-final.json"
            jest_path.write_text(
                json.dumps({
                    str(proj.root / "src/calc.ts"): {
                        "path": str(proj.root / "src/calc.ts"),
                        "statementMap": {
                            "0": {"start": {"line": 2, "column": 2}, "end": {"line": 2, "column": 15}},
                            "1": {"start": {"line": 6, "column": 2}, "end": {"line": 6, "column": 15}},
                        },
                        "s": {"0": 4, "1": 0},
                    }
                }),
                encoding="utf-8",
            )
            rc, raw, err = proj.cli("coverage", "gaps", "src/calc.ts", "--from", str(jest_path), "--json")
            self.assertEqual(0, rc, err)
            cov = json.loads(raw)["coverage"]
            self.assertEqual("jest-json", cov["report_format"])
            self.assertEqual(["triple"], [g["symbol"] for g in cov["gaps"]])
            self.assertEqual([6], cov["gaps"][0]["missed_lines"])

    def test_dynamic_parser_python_coverage_py_json_with_contexts_and_cli_validation(self) -> None:
        """/* REQ-COV-012: `--from` parses Python `coverage.py` JSON including per-test `contexts` into
        `coverage for`, `coverage of`, and `coverage gaps`, and the CLI rejects invalid subcommands, missing
        arguments, and conflicting format flags with exit code 2 without running project code. */"""
        files = {
            "app/calc.py": (
                "def add(a: int, b: int) -> int:\n"
                "    return a + b\n"
                "\n"
                "def sub(a: int, b: int) -> int:\n"
                "    return a - b\n"
            ),
            "tests/test_dyn.py": (
                "# Intentionally has no static import of app.calc to verify dynamic-only merge\n"
                "def test_dynamic_add():\n"
                "    assert True\n"
            ),
        }
        with _CoverageProject(files) as proj:
            cov_json = proj.root / "coverage.json"
            cov_json.write_text(
                json.dumps({
                    "meta": {"version": "7.6.0"},
                    "files": {
                        "app/calc.py": {
                            "executed_lines": [1, 2],
                            "missing_lines": [4, 5],
                            "contexts": {
                                "1": ["tests/test_dyn.py::test_dynamic_add|run"],
                                "2": ["tests/test_dyn.py::test_dynamic_add|run"],
                            },
                        }
                    },
                }),
                encoding="utf-8",
            )

            # coverage for merges dynamic-only test from contexts
            rc_f, raw_f, err_f = proj.cli("coverage", "for", "app/calc.py::add", "--from", str(cov_json), "--json")
            self.assertEqual(0, rc_f, err_f)
            cov_f = json.loads(raw_f)["coverage"]
            self.assertEqual("coverage-py", cov_f["report_format"])
            self.assertEqual("dynamic-coverage", cov_f["basis"])
            self.assertEqual(["tests/test_dyn.py"], [t["file"] for t in cov_f["tests"]])
            self.assertEqual("dynamic", cov_f["tests"][0]["kind"])
            self.assertEqual(["tests/test_dyn.py::test_dynamic_add|run"], cov_f["tests"][0]["contexts"])

            # coverage of finds dynamic hits for tests/test_dyn.py
            rc_o, raw_o, err_o = proj.cli("coverage", "of", "tests/test_dyn.py", "--from", str(cov_json), "--json")
            self.assertEqual(0, rc_o, err_o)
            cov_o = json.loads(raw_o)["coverage"]
            self.assertEqual("dynamic-coverage", cov_o["basis"])
            self.assertEqual(["app/calc.py"], [s["file"] for s in cov_o["sources"]])
            self.assertEqual(2, cov_o["sources"][0]["hit_lines"])
            self.assertIn("add", cov_o["sources"][0]["symbols"])

            # CLI argument validation
            self.assertEqual(0, proj.cli("coverage", "--help")[0])
            self.assertEqual(2, _run_cli("coverage")[0])
            self.assertEqual(2, proj.cli("coverage", "bogus")[0])
            self.assertEqual(2, proj.cli("coverage", "for")[0])
            self.assertEqual(2, proj.cli("coverage", "of")[0])
            self.assertEqual(2, proj.cli("coverage", "for", "app/calc.py", "--json", "--human")[0])
            self.assertEqual(2, proj.cli("coverage", "gaps", "app/calc.py", "--diff")[0])
            self.assertEqual(2, proj.cli("coverage", "for", "app/calc.py", "--from")[0])


if __name__ == "__main__":
    unittest.main()
