"""Unit and CLI end-to-end tests for `wingbox inspect` and `wingbox affected-tests`."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "scripts"))

from scripts.architecture.arch_engine import GraphEdge  # noqa: E402
from scripts.architecture.inspections import (  # noqa: E402
    compute_affected_tests,
    inspect_barrel_exports,
    is_affected_test_file,
)
from wingbox import cli  # noqa: E402


class TestFileClassificationTest(unittest.TestCase):
    def test_identifies_cross_language_test_files(self) -> None:
        positives = [
            "src/foo.test.ts",
            "src/foo.spec.tsx",
            "src/bar.test.js",
            "src/bar.spec.mjs",
            "__tests__/core/runner.test.ts",
            "__tests__/core/index.ts",
            "tests/test_arch_cli.py",
            "tests/unit/helpers_check.py",
            "pkg/foo_test.go",
            "crates/m/foo_tests.rs",
            "src/main/OrderTest.java",
            "src/AuthTests.cs",
            "spec/models/user_spec.rb",
            "e2e/login.e2e-spec.ts",
            "src/tests.rs",
            "app/tests.py",
        ]
        for path in positives:
            with self.subTest(path=path):
                # __tests__/core/index.ts is excluded as a barrel support file; check it separately below.
                if path == "__tests__/core/index.ts":
                    self.assertFalse(is_affected_test_file(path))
                else:
                    self.assertTrue(is_affected_test_file(path))

    def test_avoids_false_positives_on_source_and_support_files(self) -> None:
        negatives = [
            "src/latest.ts",
            "src/inspector.ts",
            "src/perspective.ts",
            "src/contest.py",
            "src/attestation.rs",
            "src/aspect.ts",
            "src/foo.d.ts",
            "tests/__init__.py",
            "tests/conftest.py",
            "tests/index.ts",
            "tests/fixtures/sample.ts",
            "__mocks__/fs.ts",
            "src/__snapshots__/widget.snap",
            "src/runner.test-helpers.ts",
            "src/runner.mock.ts",
        ]
        for path in negatives:
            with self.subTest(path=path):
                self.assertFalse(is_affected_test_file(path))


class PureBarrelInspectionTest(unittest.TestCase):
    def test_typescript_barrel_detects_missing_sibling_with_disk_refinement(self) -> None:
        files = [
            "src/sinks/index.ts",
            "src/sinks/ConsoleSink.ts",
            "src/sinks/FileSink.ts",
            "src/sinks/NoOpSink.ts",
            "src/sinks/ConsoleSink.test.ts",
            "src/sinks/types.d.ts",
            "src/sinks/sideEffect.ts",
        ]
        contents = {
            "src/sinks/index.ts": (
                "export { ConsoleSink } from './ConsoleSink.js';\n"
                "export * from './FileSink';\n"
            ),
            "src/sinks/ConsoleSink.ts": "export class ConsoleSink {}\n",
            "src/sinks/FileSink.ts": "export class FileSink {}\n",
            "src/sinks/NoOpSink.ts": "export class NoOpSink {}\n",
            "src/sinks/sideEffect.ts": "console.log('init');\n",
        }
        findings = inspect_barrel_exports(files, [], read_text=contents.get)
        self.assertEqual(len(findings), 1)
        f = findings[0]
        self.assertEqual(f.code, "INSP001")
        self.assertEqual(f.inspection, "barrel-export")
        self.assertEqual(f.file, "src/sinks/NoOpSink.ts")
        self.assertEqual(f.barrel, "src/sinks/index.ts")
        self.assertEqual(f.language, "ts")
        self.assertEqual(f.reexported_siblings, ("src/sinks/ConsoleSink.ts", "src/sinks/FileSink.ts"))
        self.assertEqual(f.total_siblings, 3)

    def test_typescript_non_exporting_entrypoint_is_not_flagged(self) -> None:
        files = [
            "src/index.ts",
            "src/server.ts",
            "src/config.ts",
            "src/internal.ts",
        ]
        contents = {
            "src/index.ts": (
                "import { startServer } from './server';\n"
                "import { loadConfig } from './config';\n"
                "startServer(loadConfig());\n"
            ),
            "src/server.ts": "export function startServer(cfg: unknown) {}\n",
            "src/config.ts": "export function loadConfig() { return {}; }\n",
            "src/internal.ts": "export const helper = 1;\n",
        }
        findings = inspect_barrel_exports(files, [], read_text=contents.get)
        self.assertEqual(findings, ())

    def test_typescript_implementation_index_using_siblings_internally_is_not_flagged(self) -> None:
        files = [
            "src/runner/index.ts",
            "src/runner/stepA.ts",
            "src/runner/stepB.ts",
            "src/runner/extra.ts",
        ]
        contents = {
            "src/runner/index.ts": (
                "import { stepA } from './stepA';\n"
                "import { stepB } from './stepB';\n"
                "export class Runner { run() { return stepA() + stepB(); } }\n"
            ),
            "src/runner/stepA.ts": "export function stepA() { return 1; }\n",
            "src/runner/stepB.ts": "export function stepB() { return 2; }\n",
            "src/runner/extra.ts": "export function extra() { return 3; }\n",
        }
        self.assertEqual(inspect_barrel_exports(files, [], read_text=contents.get), ())

        # Indirect re-export via import + export { ... } IS treated as a barrel
        reexport_contents = {
            **contents,
            "src/runner/index.ts": (
                "import { stepA } from './stepA';\n"
                "import { stepB } from './stepB';\n"
                "export { stepA, stepB };\n"
            ),
        }
        found = inspect_barrel_exports(files, [], read_text=reexport_contents.get)
        self.assertEqual([f.file for f in found], ["src/runner/extra.ts"])

    def test_python_implementation_init_is_not_flagged(self) -> None:
        files = [
            "lang/__init__.py",
            "lang/imports.py",
            "lang/parser.py",
            "lang/validation.py",
        ]
        contents = {
            "lang/__init__.py": (
                "from .imports import BoundLang\n"
                "def parse_it():\n"
                "    from .parser import parse\n"
                "    return parse()\n"
                "class LangAdapter:\n"
                "    pass\n"
            ),
        }
        self.assertEqual(inspect_barrel_exports(files, [], read_text=contents.get), ())

    def test_selective_facade_below_min_coverage_is_not_flagged(self) -> None:
        files = [
            "src/index.ts",
            "src/publicApi.ts",
            "src/internalA.ts",
            "src/internalB.ts",
            "src/internalC.ts",
            "src/internalD.ts",
        ]
        contents = {
            "src/index.ts": "export { run } from './publicApi';\n",
            "src/publicApi.ts": "export function run() {}\n",
            "src/internalA.ts": "export const a = 1;\n",
            "src/internalB.ts": "export const b = 2;\n",
            "src/internalC.ts": "export const c = 3;\n",
            "src/internalD.ts": "export const d = 4;\n",
        }
        # 1/5 = 0.2 < default 0.5 -> silent (high SNR)
        self.assertEqual(inspect_barrel_exports(files, [], read_text=contents.get), ())
        # Lowering threshold explicitly detects them
        found_low = inspect_barrel_exports(files, [], min_coverage=0.15, read_text=contents.get)
        self.assertEqual(len(found_low), 4)

    def test_python_init_barrel_and_private_module_exclusion(self) -> None:
        files = [
            "pkg/__init__.py",
            "pkg/alpha.py",
            "pkg/beta.py",
            "pkg/gamma.py",
            "pkg/_internal.py",
            "pkg/__main__.py",
            "pkg/test_alpha.py",
        ]
        contents = {
            "pkg/__init__.py": (
                "from .alpha import Alpha\n"
                "from . import (\n"
                "    beta,\n"
                ")\n"
            ),
        }
        findings = inspect_barrel_exports(files, [], read_text=contents.get)
        self.assertEqual([f.file for f in findings], ["pkg/gamma.py"])
        self.assertEqual(findings[0].barrel, "pkg/__init__.py")
        self.assertEqual(findings[0].language, "py")

        # Empty __init__.py produces zero findings
        empty_contents = {"pkg/__init__.py": '"""Empty package."""\n'}
        self.assertEqual(inspect_barrel_exports(files, [], read_text=empty_contents.get), ())

    def test_rust_mod_rs_barrel(self) -> None:
        files = [
            "crates/m/mod.rs",
            "crates/m/one.rs",
            "crates/m/two.rs",
            "crates/m/helper.rs",
            "crates/m/three.rs",
            "crates/m/tests.rs",
        ]
        contents = {
            "crates/m/mod.rs": (
                "pub mod one;\n"
                "pub use one::One;\n"
                "pub mod two;\n"
                "mod helper;\n"
            ),
        }
        findings = inspect_barrel_exports(files, [], read_text=contents.get)
        self.assertEqual([f.file for f in findings], ["crates/m/three.rs"])
        self.assertEqual(findings[0].barrel, "crates/m/mod.rs")
        self.assertEqual(findings[0].language, "rs")

        # Private-only mod.rs (no pub mod / pub use) produces zero findings
        priv_contents = {"crates/m/mod.rs": "mod one;\nmod two;\n"}
        self.assertEqual(inspect_barrel_exports(files, [], read_text=priv_contents.get), ())

    def test_pure_graph_fallback_without_disk_reader(self) -> None:
        files = [
            "src/sinks/index.ts",
            "src/sinks/a.ts",
            "src/sinks/b.ts",
            "src/sinks/c.ts",
        ]
        edges = [
            GraphEdge(source="src/sinks/index.ts", target="src/sinks/a.ts", kind="import"),
            GraphEdge(source="src/sinks/index.ts", target="src/sinks/b.ts", kind="import"),
        ]
        findings = inspect_barrel_exports(files, edges, read_text=None)
        self.assertEqual([f.file for f in findings], ["src/sinks/c.ts"])

    def test_commonjs_barrel_and_target_file_filtering(self) -> None:
        files = [
            "lib/index.js",
            "lib/a.js",
            "lib/b.js",
            "lib/c.js",
        ]
        contents = {
            "lib/index.js": (
                "const a = require('./a');\n"
                "const b = require('./b');\n"
                "module.exports = { a, b };\n"
            ),
            "lib/a.js": "exports.a = 1;\n",
            "lib/b.js": "exports.b = 2;\n",
            "lib/c.js": "module.exports = { c: 3 };\n",
        }
        # Target matches missing file
        f1 = inspect_barrel_exports(files, [], target_files=["lib/c.js"], read_text=contents.get)
        self.assertEqual([f.file for f in f1], ["lib/c.js"])
        # Target matches unaffected file -> filtered out
        f2 = inspect_barrel_exports(files, [], target_files=["lib/a.js"], read_text=contents.get)
        self.assertEqual(f2, ())
        # Target matches barrel -> reports missing siblings
        f3 = inspect_barrel_exports(files, [], target_files=["lib/index.js"], read_text=contents.get)
        self.assertEqual([f.file for f in f3], ["lib/c.js"])


class PureAffectedTestsQueryTest(unittest.TestCase):
    def test_direct_and_transitive_deterministic_sorting_and_cycles(self) -> None:
        rev_adj = {
            "src/a.ts": {"src/b.ts", "__tests__/z.test.ts", "__tests__/a.spec.ts"},
            "src/b.ts": {"src/c.ts", "src/a.ts", "tests/b_level2.test.ts"},  # cycle back to src/a.ts
            "src/c.ts": {"tests/helpers/setup.ts"},
            "tests/helpers/setup.ts": {"tests/deep.test.ts"},
        }
        entries = compute_affected_tests(["src/a.ts"], rev_adj)
        self.assertEqual(
            [(e.file, e.kind, e.distance, e.via) for e in entries],
            [
                ("__tests__/a.spec.ts", "direct", 1, ""),
                ("__tests__/z.test.ts", "direct", 1, ""),
                ("tests/b_level2.test.ts", "transitive", 2, "src/b.ts"),
                ("tests/deep.test.ts", "transitive", 4, "tests/helpers/setup.ts"),
            ],
        )

    def test_depth_cap_limits_hops(self) -> None:
        rev_adj = {
            "src/a.ts": {"src/b.ts", "tests/direct.test.ts"},
            "src/b.ts": {"tests/trans.test.ts"},
        }
        direct_only = compute_affected_tests(["src/a.ts"], rev_adj, max_depth=1)
        self.assertEqual([e.file for e in direct_only], ["tests/direct.test.ts"])

    def test_multiple_inputs_merge_sources_and_keep_shortest_distance(self) -> None:
        rev_adj = {
            "src/a.ts": {"tests/shared.test.ts"},
            "src/b.ts": {"tests/shared.test.ts", "tests/only_b.test.ts"},
        }
        # tests/shared.test.ts is distance 1 from both src/a.ts and src/b.ts; only_b.test.ts only from src/b.ts
        entries = compute_affected_tests(["src/b.ts", "src/a.ts"], rev_adj)
        by_file = {e.file: e for e in entries}
        self.assertEqual(by_file["tests/shared.test.ts"].kind, "direct")
        self.assertEqual(by_file["tests/shared.test.ts"].distance, 1)
        self.assertEqual(by_file["tests/shared.test.ts"].sources, ("src/a.ts", "src/b.ts"))
        self.assertEqual(by_file["tests/only_b.test.ts"].kind, "direct")
        self.assertEqual(by_file["tests/only_b.test.ts"].sources, ("src/b.ts",))

        # When src/a.ts reaches shared.test.ts only via src/b.ts (depth 2) while src/b.ts reaches it directly (depth 1)
        rev_adj2 = {
            "src/a.ts": {"src/b.ts"},
            "src/b.ts": {"tests/shared.test.ts"},
        }
        entries2 = compute_affected_tests(["src/a.ts", "src/b.ts"], rev_adj2)
        self.assertEqual(len(entries2), 1)
        self.assertEqual(entries2[0].kind, "direct")
        self.assertEqual(entries2[0].distance, 1)
        self.assertEqual(entries2[0].via, "")
        self.assertEqual(entries2[0].sources, ("src/a.ts", "src/b.ts"))

    def test_paired_header_expansion_for_cpp(self) -> None:
        rev_adj = {
            "src/math.h": {"tests/math_test.cpp"},
        }
        entries = compute_affected_tests(
            ["src/math.cpp"],
            rev_adj,
            paired_starts={"src/math.cpp": ["src/math.h"]},
        )
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].file, "tests/math_test.cpp")
        self.assertEqual(entries[0].kind, "direct")
        self.assertEqual(entries[0].distance, 1)


class InspectionsCliEndToEndTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name)) / "demo"
        self.root.mkdir()
        self._write({
            # TypeScript barrel + deep test graph
            "src/sinks/index.ts": (
                "export { ConsoleSink } from './ConsoleSink';\n"
                "export * from './FileSink';\n"
            ),
            "src/sinks/ConsoleSink.ts": "export class ConsoleSink { log(x: string) { return x; } }\n",
            "src/sinks/FileSink.ts": "export class FileSink { write(x: string) { return x; } }\n",
            "src/sinks/NoOpSink.ts": "export class NoOpSink { noop() {} }\n",
            "src/core/runner.ts": (
                "import { ConsoleSink } from '../sinks';\n"
                "export function run() { return new ConsoleSink().log('ok'); }\n"
            ),
            "__tests__/sinks/console.spec.ts": (
                "import { ConsoleSink } from '../../src/sinks/ConsoleSink';\n"
                "console.log(new ConsoleSink().log('hi'));\n"
            ),
            "__tests__/core/runner.test.ts": (
                "import { run } from '../../src/core/runner';\n"
                "console.log(run());\n"
            ),
            # Python barrel + test
            "pypkg/__init__.py": "from .alpha import alpha_fn\nfrom . import beta\n",
            "pypkg/alpha.py": "def alpha_fn():\n    return 1\n",
            "pypkg/beta.py": "def beta_fn():\n    return 2\n",
            "pypkg/gamma.py": "def gamma_fn():\n    return 3\n",
            "pypkg/_private.py": "def _hidden():\n    return 0\n",
            "tests/test_pypkg.py": "from pypkg import alpha_fn\nassert alpha_fn() == 1\n",
            # Rust barrel
            "crates/m/mod.rs": "pub mod one;\npub use one::One;\npub mod two;\n",
            "crates/m/one.rs": "pub struct One;\n",
            "crates/m/two.rs": "pub struct Two;\n",
            "crates/m/three.rs": "pub struct Three;\n",
        })
        code, _out, err = self._run_cli("build", str(self.root))
        self.assertEqual(code, 0, err)

    def _write(self, files: dict[str, str]) -> None:
        for rel, content in files.items():
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")

    def _run_cli(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_inspect_workspace_polyglot_json_sexp_human_and_strict(self) -> None:
        # JSON across all 3 languages (TS, Python, Rust)
        code, out, err = self._run_cli("inspect", "--root", str(self.root), "--json", "--no-refresh")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "findings")
        self.assertEqual(payload["counts"]["total"], 3)
        self.assertEqual(payload["counts"]["barrelExport"], 3)
        found_files = [f["file"] for f in payload["findings"]]
        self.assertEqual(found_files, ["crates/m/three.rs", "pypkg/gamma.py", "src/sinks/NoOpSink.ts"])
        for finding in payload["findings"]:
            self.assertEqual(finding["code"], "INSP001")
            self.assertEqual(finding["inspection"], "barrel-export")
            self.assertTrue(finding["hint"])

        # --strict returns exit 1 when findings exist
        code_strict, _out_strict, _err_strict = self._run_cli(
            "inspect", "--root", str(self.root), "--strict", "--no-refresh"
        )
        self.assertEqual(code_strict, 1)

        # S-expression default format
        code_sexp, out_sexp, _ = self._run_cli("inspect", "--root", str(self.root), "--no-refresh")
        self.assertEqual(code_sexp, 0)
        self.assertIn("(inspect :status findings", out_sexp)
        self.assertIn('(inspect-finding INSP001 "src/sinks/NoOpSink.ts"', out_sexp)

        # Human format
        code_human, out_human, _ = self._run_cli("inspect", "--root", str(self.root), "--human", "--no-refresh")
        self.assertEqual(code_human, 0)
        self.assertIn("[wingbox inspect] 3 findings", out_human)
        self.assertIn("src/sinks/NoOpSink.ts", out_human)

    def test_inspect_files_live_overlay_and_resolution(self) -> None:
        # Create a brand-new TS file AFTER graph build without rebuilding
        self._write({"src/sinks/MemorySink.ts": "export class MemorySink {}\n"})
        code, out, err = self._run_cli(
            "inspect", "--root", str(self.root), "--files", "src/sinks/MemorySink.ts", "--json", "--no-refresh"
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "findings")
        self.assertEqual([f["file"] for f in payload["findings"]], ["src/sinks/MemorySink.ts"])

        # Re-export both missing sinks in index.ts -> finding immediately clears
        self._write({
            "src/sinks/index.ts": (
                "export { ConsoleSink } from './ConsoleSink';\n"
                "export * from './FileSink';\n"
                "export { NoOpSink } from './NoOpSink';\n"
                "export { MemorySink } from './MemorySink';\n"
            )
        })
        code2, out2, err2 = self._run_cli(
            "inspect", "--root", str(self.root), "--files", "src/sinks/MemorySink.ts", "--strict", "--json", "--no-refresh"
        )
        self.assertEqual(code2, 0, err2)
        payload2 = json.loads(out2)
        self.assertEqual(payload2["status"], "clean")
        self.assertEqual(payload2["findings"], [])

    def test_affected_tests_direct_and_transitive_json_sexp_human(self) -> None:
        # Editing src/sinks/ConsoleSink.ts affects:
        #   direct (depth 1): __tests__/sinks/console.spec.ts
        #   transitive (depth 3, via src/sinks/index.ts -> src/core/runner.ts): __tests__/core/runner.test.ts
        code, out, err = self._run_cli(
            "affected-tests", "src/sinks/ConsoleSink.ts", "--root", str(self.root), "--json", "--no-refresh"
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["inputFiles"], ["src/sinks/ConsoleSink.ts"])
        self.assertEqual(payload["missingFiles"], [])
        self.assertEqual(payload["direct"], ["__tests__/sinks/console.spec.ts"])
        self.assertEqual(payload["transitive"], ["__tests__/core/runner.test.ts"])
        self.assertEqual(
            payload["tests"],
            ["__tests__/sinks/console.spec.ts", "__tests__/core/runner.test.ts"],
        )
        self.assertEqual(payload["counts"], {"total": 2, "direct": 1, "transitive": 1})
        self.assertEqual(payload["entries"][1]["distance"], 3)
        self.assertEqual(payload["entries"][1]["via"], "src/core/runner.ts")

        # --depth 1 returns direct only
        code_d1, out_d1, _ = self._run_cli(
            "affected-tests", "src/sinks/ConsoleSink.ts", "--depth", "1", "--root", str(self.root), "--json", "--no-refresh"
        )
        self.assertEqual(code_d1, 0)
        p_d1 = json.loads(out_d1)
        self.assertEqual(p_d1["direct"], ["__tests__/sinks/console.spec.ts"])
        self.assertEqual(p_d1["transitive"], [])

        # Python reverse dependency through __init__.py
        code_py, out_py, _ = self._run_cli(
            "affected-tests", "pypkg/alpha.py", "--root", str(self.root), "--json", "--no-refresh"
        )
        self.assertEqual(code_py, 0)
        p_py = json.loads(out_py)
        self.assertEqual(p_py["transitive"], ["tests/test_pypkg.py"])

        # S-expression & Human formats
        code_sexp, out_sexp, _ = self._run_cli(
            "affected-tests", "src/sinks/ConsoleSink.ts", "--root", str(self.root), "--no-refresh"
        )
        self.assertEqual(code_sexp, 0)
        self.assertIn("(affected-tests :status ok", out_sexp)
        self.assertIn('(affected-test "__tests__/sinks/console.spec.ts" :kind direct :distance 1', out_sexp)
        self.assertIn('(affected-test "__tests__/core/runner.test.ts" :kind transitive :distance 3', out_sexp)

        code_h, out_h, _ = self._run_cli(
            "affected-tests", "src/sinks/ConsoleSink.ts", "--root", str(self.root), "--human", "--no-refresh"
        )
        self.assertEqual(code_h, 0)
        self.assertIn("2 affected tests (1 direct, 1 transitive)", out_h)
        self.assertIn("__tests__/sinks/console.spec.ts", out_h)
        self.assertIn("__tests__/core/runner.test.ts", out_h)

    def test_affected_tests_diff_and_error_handling(self) -> None:
        # Initialize a git repo and modify src/sinks/ConsoleSink.ts to test --diff
        subprocess.run(["git", "-C", str(self.root), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(self.root), "config", "user.email", "test@example.invalid"], check=True)
        subprocess.run(["git", "-C", str(self.root), "config", "user.name", "Tester"], check=True)
        subprocess.run(["git", "-C", str(self.root), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(self.root), "commit", "-q", "-m", "initial"], check=True)

        self._write({"src/sinks/ConsoleSink.ts": "export class ConsoleSink { log(x: string) { return x.trim(); } }\n"})
        code, out, err = self._run_cli(
            "affected-tests", "--diff", "--root", str(self.root), "--json", "--no-refresh"
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["inputFiles"], ["src/sinks/ConsoleSink.ts"])
        self.assertEqual(payload["tests"], ["__tests__/sinks/console.spec.ts", "__tests__/core/runner.test.ts"])

        # Missing input file is reported cleanly without crashing
        code_m, out_m, _ = self._run_cli(
            "affected-tests", "src/does_not_exist.ts", "--root", str(self.root), "--json", "--no-refresh"
        )
        self.assertEqual(code_m, 0)
        p_m = json.loads(out_m)
        self.assertEqual(p_m["missingFiles"], ["src/does_not_exist.ts"])
        self.assertEqual(p_m["tests"], [])

        # Help and invalid CLI arguments
        self.assertEqual(self._run_cli("inspect", "--help")[0], 0)
        self.assertEqual(self._run_cli("affected-tests", "--help")[0], 0)
        self.assertEqual(self._run_cli("affected-tests")[0], 2)
        self.assertEqual(self._run_cli("inspect", "--unknown-flag")[0], 2)
        self.assertEqual(self._run_cli("affected-tests", "--depth", "abc", "src/a.ts")[0], 2)

        # Missing graph exits 3
        with tempfile.TemporaryDirectory() as empty_dir:
            c_insp, out_insp, _ = self._run_cli("inspect", "--root", empty_dir, "--json", "--no-refresh")
            self.assertEqual(c_insp, 3)
            self.assertEqual(json.loads(out_insp)["status"], "error")
            c_aff, out_aff, _ = self._run_cli(
                "affected-tests", "a.ts", "--root", empty_dir, "--json", "--no-refresh"
            )
            self.assertEqual(c_aff, 3)
            self.assertEqual(json.loads(out_aff)["status"], "error")


if __name__ == "__main__":
    unittest.main()
