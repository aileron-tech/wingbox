"""Tests for Wingbox Quality Gate CLI wiring, CI output formatters, MCP tool, and CI templates."""
from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stderr
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
SRC = ROOT / "src"

if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import quality_gate_formats as qgf  # noqa: E402
from wingbox import cli, mcp_server  # noqa: E402


# ---------------------------------------------------------------------------
# Sample QualityGateResult fixtures matching the locked contract
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _StubFinding:
    rule_id: str
    family: str
    severity: str
    file: str
    line: int
    end_line: int
    symbol: str
    message: str
    hint: str
    fingerprint: str
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class _StubMetrics:
    diff_symbol_coverage: Optional[float]
    impact_surface_coverage: Optional[float]
    blast_radius_direct: int
    blast_radius_transitive: int
    findings_by_family: dict[str, int]
    elapsed_ms: float


@dataclass(frozen=True)
class _StubResult:
    status: str
    root: str
    diff_ref: Optional[str]
    checked_files: tuple[str, ...]
    checks_run: tuple[str, ...]
    metrics: _StubMetrics
    findings: tuple[_StubFinding, ...]
    error: Optional[str] = None
    exit_code: int = 0


def _sample_result(*, strict: bool = False) -> _StubResult:
    findings = (
        _StubFinding(
            rule_id="COV001",
            family="coverage",
            severity="warning",
            file="src/billing/tax.ts",
            line=42,
            end_line=58,
            symbol="calculateVat",
            message="calculateVat has 0 covering tests",
            hint="Add unit tests in tests/billing/tax.test.ts",
            fingerprint="a1b2c3d4e5f60718293a4b5c6d7e8f90",
            metadata={"suggested_test": "tests/billing/tax.test.ts"},
        ),
        _StubFinding(
            rule_id="ARCH001",
            family="arch",
            severity="error",
            file="src/domain/order.ts",
            line=5,
            end_line=5,
            symbol="",
            message="domain layer must not import infrastructure: src/infra/db.ts",
            hint="Invert dependency via a domain port interface",
            fingerprint="098f7e6d5c4b3a291807f6e5d4c3b2a1",
            metadata={"source_layer": "domain", "target_layer": "infrastructure"},
        ),
        _StubFinding(
            rule_id="TEST002",
            family="test-integrity",
            severity="error",
            file=".wingbox/config.yaml",
            line=12,
            end_line=14,
            symbol="",
            message="Policy file modified in diff",
            hint="Revert unauthorized .wingbox/config.yaml edits",
            fingerprint="11223344556677889900aabbccddeeff",
            metadata={},
        ),
        _StubFinding(
            rule_id="RISK001",
            family="risk",
            severity="info",
            file="src/core/types.ts",
            line=1,
            end_line=1,
            symbol="",
            message="Hub file has 25 transitive dependents (threshold 20)",
            hint="Request senior review for core contract changes",
            fingerprint="ffeeddccbbaa00998877665544332211",
            metadata={"transitive_dependents": 25},
        ),
    )
    return _StubResult(
        status="fail" if strict else "warn",
        root="/repo",
        diff_ref="origin/main",
        checked_files=("src/billing/tax.ts", "src/domain/order.ts", ".wingbox/config.yaml", "src/core/types.ts"),
        checks_run=("arch", "surfaces", "coverage", "wiring", "risk", "test-integrity", "security", "infra", "quality"),
        metrics=_StubMetrics(
            diff_symbol_coverage=0.5,
            impact_surface_coverage=0.75,
            blast_radius_direct=3,
            blast_radius_transitive=25,
            findings_by_family={"arch": 1, "coverage": 1, "risk": 1, "test-integrity": 1},
            elapsed_ms=14.25,
        ),
        findings=findings,
        error=None,
        exit_code=1 if strict else 0,
    )


def _clean_result() -> _StubResult:
    return _StubResult(
        status="pass",
        root="/repo",
        diff_ref="HEAD",
        checked_files=("src/app.py",),
        checks_run=("coverage",),
        metrics=_StubMetrics(
            diff_symbol_coverage=1.0,
            impact_surface_coverage=1.0,
            blast_radius_direct=1,
            blast_radius_transitive=1,
            findings_by_family={},
            elapsed_ms=3.5,
        ),
        findings=(),
        error=None,
        exit_code=0,
    )


def _error_result() -> _StubResult:
    return _StubResult(
        status="fail",
        root="/missing",
        diff_ref="HEAD",
        checked_files=(),
        checks_run=(),
        metrics=_StubMetrics(
            diff_symbol_coverage=None,
            impact_surface_coverage=None,
            blast_radius_direct=0,
            blast_radius_transitive=0,
            findings_by_family={},
            elapsed_ms=0.2,
        ),
        findings=(),
        error="No .wingbox/index.sexp found; run `wingbox build` first.",
        exit_code=3,
    )


# ---------------------------------------------------------------------------
# Formatter unit tests (all 8 formats)
# ---------------------------------------------------------------------------


class QualityGateFormattersTest(unittest.TestCase):
    def test_json_formatter_matches_contract_and_is_deterministic(self) -> None:
        """/* REQ-GATE-CLI-001: `format_gate_json` produces deterministic JSON matching the flat `QualityGateResult` contract (including optional `error` only on operational failure) and accepts both dataclass and dict inputs. */"""
        sample = _sample_result()
        out1 = qgf.format_gate_json(sample)
        out2 = qgf.format_gate_json(sample)
        self.assertEqual(out1, out2)

        parsed = json.loads(out1)
        self.assertEqual(parsed["status"], "warn")
        self.assertEqual(parsed["root"], "/repo")
        self.assertEqual(parsed["diff_ref"], "origin/main")
        self.assertEqual(len(parsed["checked_files"]), 4)
        self.assertEqual(parsed["checks_run"], list(qgf.CANONICAL_FAMILIES))
        self.assertNotIn("error", parsed)

        metrics = parsed["metrics"]
        self.assertEqual(metrics["diff_symbol_coverage"], 0.5)
        self.assertEqual(metrics["impact_surface_coverage"], 0.75)
        self.assertEqual(metrics["blast_radius_direct"], 3)
        self.assertEqual(metrics["blast_radius_transitive"], 25)
        self.assertEqual(metrics["findings_by_family"]["coverage"], 1)
        self.assertAlmostEqual(metrics["elapsed_ms"], 14.25)

        self.assertEqual(len(parsed["findings"]), 4)
        first = parsed["findings"][0]
        self.assertEqual(first["rule_id"], "COV001")
        self.assertEqual(first["family"], "coverage")
        self.assertEqual(first["severity"], "warning")
        self.assertEqual(first["file"], "src/billing/tax.ts")
        self.assertEqual(first["line"], 42)
        self.assertEqual(first["end_line"], 58)
        self.assertEqual(first["symbol"], "calculateVat")
        self.assertEqual(first["fingerprint"], "a1b2c3d4e5f60718293a4b5c6d7e8f90")
        self.assertEqual(first["metadata"], {"suggested_test": "tests/billing/tax.test.ts"})

        # Round-trip dict input matches dataclass input byte-for-byte
        self.assertEqual(out1, qgf.format_gate_json(parsed))

        # Operational error includes `error` field
        err_doc = json.loads(qgf.format_gate_json(_error_result()))
        self.assertEqual(err_doc["status"], "fail")
        self.assertIn("index.sexp", err_doc["error"])

    def test_sexp_formatter_matches_wingbox_style(self) -> None:
        """/* REQ-GATE-CLI-002: `format_gate_sexp` renders compact Wingbox S-expressions with balanced parentheses for clean, finding, and error results. */"""
        sexp = qgf.format_gate_sexp(_sample_result())
        self.assertTrue(sexp.startswith("(quality-gate :status warn :diff origin/main "))
        self.assertIn(":findings 4", sexp)
        self.assertIn(":diff-coverage 0.5000", sexp)
        self.assertIn(":impact-coverage 0.7500", sexp)
        self.assertIn('(gate-finding COV001 coverage warning "src/billing/tax.ts" :line 42 :end-line 58 :symbol "calculateVat"', sexp)
        self.assertTrue(sexp.endswith(")"))

        clean = qgf.format_gate_sexp(_clean_result())
        self.assertTrue(clean.startswith("(quality-gate :status pass "))
        self.assertNotIn("gate-finding", clean)

        err = qgf.format_gate_sexp(_error_result())
        self.assertTrue(err.startswith("(error quality-gate "))

    def test_human_formatter_groups_findings_by_family(self) -> None:
        """/* REQ-GATE-CLI-003: `format_gate_human` prints a terminal summary with blast radius, coverage percentages, and findings grouped by canonical family order. */"""
        human = qgf.format_gate_human(_sample_result())
        self.assertIn("Wingbox Quality Gate: WARN", human)
        self.assertIn("Blast radius: 3 direct, 25 transitive", human)
        self.assertIn("Diff symbol coverage: 50.0%", human)
        self.assertIn("Impact surface coverage: 75.0%", human)
        self.assertIn("[arch] (1 finding(s))", human)
        self.assertIn("[coverage] (1 finding(s))", human)
        self.assertIn("src/billing/tax.ts:42-58 (calculateVat)", human)
        self.assertIn("hint: Add unit tests in tests/billing/tax.test.ts", human)
        self.assertLess(human.index("[arch]"), human.index("[coverage]"))

        self.assertIn("No findings.", qgf.format_gate_human(_clean_result()))
        self.assertIn("[wingbox gate] ERROR:", qgf.format_gate_human(_error_result()))

    def test_github_formatter_emits_native_workflow_commands(self) -> None:
        """/* REQ-GATE-CLI-004: `format_gate_github` emits native `::warning` / `::error` / `::notice` workflow commands with `file`, `line`, `endLine`, `title`, proper escaping, and `--strict` promotion of warnings to errors. */"""
        non_strict = qgf.format_gate_github(_sample_result(strict=False), strict=False)
        lines = non_strict.splitlines()
        self.assertEqual(len(lines), 4)
        self.assertRegex(
            lines[0],
            r"^::warning file=src/billing/tax\.ts,line=42,endLine=58,title=COV001 [^:]+::calculateVat has 0 covering tests",
        )
        self.assertTrue(lines[1].startswith("::error file=src/domain/order.ts,line=5,endLine=5,title=ARCH001 "))
        self.assertTrue(lines[3].startswith("::notice file=src/core/types.ts,line=1,endLine=1,title=RISK001 "))

        strict_out = qgf.format_gate_github(_sample_result(strict=True), strict=True)
        self.assertTrue(strict_out.splitlines()[0].startswith("::error file=src/billing/tax.ts,line=42,endLine=58,"))

        self.assertEqual("", qgf.format_gate_github(_clean_result()))
        self.assertTrue(qgf.format_gate_github(_error_result()).startswith("::error title=Wingbox Quality Gate Error::"))

    def test_gitlab_formatter_emits_valid_code_quality_schema(self) -> None:
        """/* REQ-GATE-CLI-005: `format_gate_gitlab` produces a valid GitLab Code Quality JSON array with `description`, `check_name`, deterministic hex `fingerprint`, `severity` in `info|minor|major|critical`, `location.path`, and `location.lines.begin`. */"""
        raw = qgf.format_gate_gitlab(_sample_result())
        items = json.loads(raw)
        self.assertIsInstance(items, list)
        self.assertEqual(len(items), 4)
        allowed_severities = {"info", "minor", "major", "critical"}
        hex_re = re.compile(r"^[0-9a-f]{8,}$")
        for item in items:
            self.assertIn("description", item)
            self.assertIn("check_name", item)
            self.assertRegex(item["fingerprint"], hex_re)
            self.assertIn(item["severity"], allowed_severities)
            self.assertIsInstance(item["location"]["path"], str)
            self.assertTrue(item["location"]["path"])
            self.assertIsInstance(item["location"]["lines"]["begin"], int)
            self.assertGreaterEqual(item["location"]["lines"]["begin"], 1)

        by_rule = {item["check_name"]: item for item in items}
        self.assertEqual(by_rule["COV001"]["severity"], "minor")
        self.assertEqual(by_rule["ARCH001"]["severity"], "major")
        self.assertEqual(by_rule["TEST002"]["severity"], "critical")
        self.assertEqual(by_rule["RISK001"]["severity"], "info")

        self.assertEqual([], json.loads(qgf.format_gate_gitlab(_clean_result())))

    def test_azure_formatter_emits_native_vso_logissue_commands(self) -> None:
        """/* REQ-GATE-CLI-006: `format_gate_azure` emits native `##vso[task.logissue type=warning|error;sourcepath=...;linenumber=...;code=...]...` lines with strict promotion and proper escaping. */"""
        out = qgf.format_gate_azure(_sample_result(strict=False), strict=False)
        lines = out.splitlines()
        self.assertEqual(len(lines), 4)
        self.assertTrue(
            lines[0].startswith("##vso[task.logissue type=warning;sourcepath=src/billing/tax.ts;linenumber=42;code=COV001]")
        )
        self.assertTrue(
            lines[1].startswith("##vso[task.logissue type=error;sourcepath=src/domain/order.ts;linenumber=5;code=ARCH001]")
        )

        strict_lines = qgf.format_gate_azure(_sample_result(strict=True), strict=True).splitlines()
        self.assertTrue(
            strict_lines[0].startswith("##vso[task.logissue type=error;sourcepath=src/billing/tax.ts;linenumber=42;code=COV001]")
        )

        self.assertEqual("", qgf.format_gate_azure(_clean_result()))
        self.assertTrue(qgf.format_gate_azure(_error_result()).startswith("##vso[task.logissue type=error;code=WINGBOX_ERROR]"))

    def test_sarif_formatter_emits_valid_sarif_2_1_0(self) -> None:
        """/* REQ-GATE-CLI-007: `format_gate_sarif` emits valid SARIF 2.1.0 JSON with `$schema`, `version: "2.1.0"`, `runs[0].tool.driver.rules`, and `runs[0].results`. */"""
        doc = json.loads(qgf.format_gate_sarif(_sample_result(), tool_version="0.23.0"))
        self.assertEqual(doc["$schema"], "https://json.schemastore.org/sarif-2.1.0.json")
        self.assertEqual(doc["version"], "2.1.0")
        self.assertEqual(len(doc["runs"]), 1)
        run = doc["runs"][0]
        driver = run["tool"]["driver"]
        self.assertEqual(driver["name"], "wingbox")
        self.assertEqual(driver["version"], "0.23.0")

        rule_ids = {r["id"] for r in driver["rules"]}
        self.assertTrue({"COV001", "ARCH001", "TEST002", "RISK001"}.issubset(rule_ids))

        results = run["results"]
        self.assertEqual(len(results), 4)
        for res in results:
            self.assertIn(res["ruleId"], rule_ids)
            self.assertIn(res["level"], ("error", "warning", "note"))
            self.assertTrue(res["message"]["text"])
            self.assertTrue(res["partialFingerprints"]["primaryLocationLineHash"])
            loc = res["locations"][0]["physicalLocation"]
            self.assertTrue(loc["artifactLocation"]["uri"])
            self.assertGreaterEqual(loc["region"]["startLine"], 1)
            self.assertGreaterEqual(loc["region"]["endLine"], loc["region"]["startLine"])

        self.assertTrue(run["invocations"][0]["executionSuccessful"])

        err_sarif = json.loads(qgf.format_gate_sarif(_error_result()))
        self.assertFalse(err_sarif["runs"][0]["invocations"][0]["executionSuccessful"])

    def test_markdown_formatter_emits_summary_and_clickable_findings_table(self) -> None:
        """/* REQ-GATE-CLI-008: `format_gate_markdown` renders a sticky PR/MR summary table (Blast Radius, Diff Symbol Coverage, Impact Surface Coverage) and a Findings table with clickable `file:line` links. */"""
        md = qgf.format_gate_markdown(_sample_result())
        self.assertIn("<!-- wingbox-quality-gate -->", md)
        self.assertIn("## Wingbox Quality Gate: WARN", md)
        self.assertIn("| Blast Radius | 3 direct, 25 transitive |", md)
        self.assertIn("| Diff Symbol Coverage | 50.0% |", md)
        self.assertIn("| Impact Surface Coverage | 75.0% |", md)
        self.assertIn("### Findings", md)
        self.assertIn("#### Must Fix (Blocking)", md)
        self.assertIn("#### Security & Architecture Hardening Hints (Advisory)", md)
        self.assertIn("[`src/billing/tax.ts:42-58`](src/billing/tax.ts#L42-L58)", md)
        self.assertIn("[`src/domain/order.ts:5`](src/domain/order.ts#L5)", md)

        # Verify `--block-rules` reclassifies Blocking vs Advisory cleanly
        md_block = qgf.format_gate_markdown(_sample_result(), block_rules=["COV001"])
        blocking_part, advisory_part = md_block.split("#### Security & Architecture Hardening Hints (Advisory)", 1)
        self.assertIn("COV001", blocking_part)
        self.assertNotIn("ARCH001", blocking_part)
        self.assertIn("ARCH001", advisory_part)

        # Verify `--fail-on error` puts only error findings in Must Fix (Blocking)
        md_err = qgf.format_gate_markdown(_sample_result(), fail_on="error")
        blocking_err, advisory_err = md_err.split("#### Security & Architecture Hardening Hints (Advisory)", 1)
        self.assertIn("ARCH001", blocking_err)
        self.assertIn("TEST002", blocking_err)
        self.assertNotIn("COV001", blocking_err)
        self.assertIn("COV001", advisory_err)

        clean_md = qgf.format_gate_markdown(_clean_result())
        self.assertIn("No quality gate findings.", clean_md)
        # Verify fenced code/YAML/Caddyfile fix examples render in collapsible blocks
        self.assertIn("<details>", md)
        self.assertIn("<summary>Fix example (<code>COV001</code>)</summary>", md)
        self.assertIn("```ts", md)

        sec_infra_res = {
            "status": "fail",
            "diff_ref": "origin/main",
            "checked_files": [".k8s/overlays/dev/deploy.yaml", "Caddyfile", "src/webhook.ts"],
            "checks_run": ["security", "infra"],
            "metrics": {},
            "findings": [
                {
                    "rule_id": "SEC003",
                    "family": "security",
                    "severity": "error",
                    "file": "src/webhook.ts",
                    "line": 12,
                    "symbol": "POST /webhook/tg",
                    "message": "Webhook route lacks HMAC signature verification",
                    "hint": "Verify webhook HMAC signature.",
                },
                {
                    "rule_id": "INFRA002",
                    "family": "infra",
                    "severity": "error",
                    "file": ".k8s/overlays/dev/deploy.yaml",
                    "line": 18,
                    "symbol": "app",
                    "message": "Container lacks runAsNonRoot: true",
                    "hint": "Set runAsNonRoot: true.",
                },
                {
                    "rule_id": "INFRA004",
                    "family": "infra",
                    "severity": "error",
                    "file": "Caddyfile",
                    "line": 5,
                    "symbol": "cors",
                    "message": "CORS allows http:// with Allow-Credentials: true",
                    "hint": "Restrict CORS to https://.",
                },
            ],
        }
        sec_md = qgf.format_gate_markdown(sec_infra_res)
        self.assertIn("verifyWebhookSignature", sec_md)
        self.assertIn("```yaml", sec_md)
        self.assertIn("runAsNonRoot: true", sec_md)
        self.assertIn("```caddyfile", sec_md)
        self.assertIn("Access-Control-Allow-Credentials true", sec_md)

    def test_unknown_format_raises_value_error(self) -> None:
        """/* REQ-GATE-CLI-009: `format_gate_result` raises `ValueError` for unknown output format names. */"""
        with self.assertRaises(ValueError):
            qgf.format_gate_result(_clean_result(), "xml")


# ---------------------------------------------------------------------------
# CLI parsing & exit codes (0, 1, 2, 3) + `--out` tests
# ---------------------------------------------------------------------------


class QualityGateCliTest(unittest.TestCase):
    def _run_with_mock_engine(
        self,
        argv: list[str],
        fake_result: _StubResult,
    ) -> tuple[int, str, str, list[dict[str, Any]]]:
        captured_calls: list[dict[str, Any]] = []
        fake_engine = types.ModuleType("quality_gates")
        fake_engine.RULE_CATALOG = {}

        def _fake_run(root: str, **kwargs: Any) -> _StubResult:
            captured_calls.append({"root": root, **kwargs})
            return fake_result

        fake_engine.run_quality_gates = _fake_run  # type: ignore[attr-defined]

        real_load_script = cli.load_script

        def _patched_load(name: str) -> Any:
            if name == "quality_gates":
                return fake_engine
            return real_load_script(name)

        import io
        from contextlib import redirect_stderr, redirect_stdout

        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(cli, "load_script", side_effect=_patched_load),
            mock.patch.object(cli, "_refresh_before_query", return_value=None),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue(), captured_calls

    def test_help_flags_exit_zero(self) -> None:
        """/* REQ-GATE-CLI-010: `wingbox gate --help`, `wingbox coverage gate --help`, and `wingbox --help` exit 0 and document quality gate flags. */"""
        for argv, needle in (
            (["gate", "--help"], "--checks"),
            (["coverage", "gate", "--help"], "--min-diff-coverage"),
            (["--help"], "wingbox gate"),
        ):
            code, out, err, _ = self._run_with_mock_engine(argv, _clean_result())
            self.assertEqual(code, 0, (argv, err))
            self.assertIn(needle, out, argv)

    def test_invalid_arguments_exit_two(self) -> None:
        """/* REQ-GATE-CLI-011: invalid options, unknown formats, unknown check families, out-of-range thresholds, conflicting formats, and dash-prefixed git refs return exit code 2 without invoking the engine. */"""
        bad_cases = [
            ["gate", "--unknown-flag"],
            ["gate", "--format", "bogus"],
            ["gate", "--format"],
            ["gate", "--json", "--human"],
            ["gate", "--checks", "arch,nonexistent"],
            ["gate", "--checks"],
            ["gate", "--depth", "-1"],
            ["gate", "--depth", "abc"],
            ["gate", "--min-diff-coverage", "1.5"],
            ["gate", "--min-impact-coverage", "-0.1"],
            ["gate", "--max-blast-radius", "0"],
            ["gate", "--out"],
            ["gate", "--from"],
            ["gate", "--root"],
            ["gate", "--diff", "-R"],
            ["gate", "--fail-on"],
            ["gate", "--fail-on", "critical"],
            ["gate", "--block-rules"],
            ["gate", "--block-rules", "BOGUS999"],
            ["gate", "--block-rules", ",,"],
            ["coverage", "gate", "--format", "yaml"],
        ]
        for argv in bad_cases:
            with self.subTest(argv=argv):
                code, _out, err, calls = self._run_with_mock_engine(argv, _clean_result())
                self.assertEqual(code, 2, (argv, err))
                self.assertEqual(calls, [], argv)

    def test_exit_codes_0_1_3_and_coverage_gate_defaults(self) -> None:
        """/* REQ-GATE-CLI-012: `wingbox gate` and `wingbox coverage gate` return exit 0 on clean/non-strict warnings, 1 on `--strict` failure, 3 on missing graph/unreadable coverage report, and pass all parsed CLI flags to `run_quality_gates`. */"""
        # Exit 0 non-strict with findings
        code0, out0, _err0, calls0 = self._run_with_mock_engine(
            [
                "gate",
                "--diff",
                "origin/main",
                "--checks",
                "arch,coverage",
                "--from",
                "lcov.info",
                "--from",
                "coverage.xml",
                "--depth",
                "3",
                "--no-surfaces",
                "--min-diff-coverage",
                "0.8",
                "--min-impact-coverage",
                "0.6",
                "--max-blast-radius",
                "15",
                "--format",
                "json",
                "--no-refresh",
            ],
            _sample_result(strict=False),
        )
        self.assertEqual(code0, 0)
        parsed = json.loads(out0)
        self.assertEqual(parsed["status"], "warn")
        self.assertEqual(calls0[0]["diff_ref"], "origin/main")
        self.assertEqual(calls0[0]["checks"], ["arch", "coverage"])
        self.assertEqual(len(calls0[0]["from_reports"]), 2)
        self.assertEqual(calls0[0]["depth"], 3)
        self.assertFalse(calls0[0]["include_surfaces"])
        self.assertEqual(calls0[0]["min_diff_coverage"], 0.8)
        self.assertEqual(calls0[0]["min_impact_coverage"], 0.6)
        self.assertEqual(calls0[0]["max_blast_radius"], 15)
        self.assertFalse(calls0[0]["strict"])

        # Exit 1 under --strict
        code1, out1, _err1, calls1 = self._run_with_mock_engine(
            ["gate", "--diff", "--strict", "--format", "github", "--no-refresh"],
            _sample_result(strict=True),
        )
        self.assertEqual(code1, 1)
        self.assertEqual(calls1[0]["diff_ref"], "HEAD")
        self.assertTrue(calls1[0]["strict"])
        self.assertIn("::error file=src/billing/tax.ts", out1)

        # Exit 3 on operational error
        code3, out3, _err3, _calls3 = self._run_with_mock_engine(
            ["gate", "--format", "json", "--no-refresh"],
            _error_result(),
        )
        self.assertEqual(code3, 3)
        self.assertIn("index.sexp", json.loads(out3)["error"])

        # `wingbox coverage gate` defaults checks to ["coverage"]
        code_cov, _out_cov, _err_cov, calls_cov = self._run_with_mock_engine(
            ["coverage", "gate", "--diff", "--format", "sarif", "--no-refresh"],
            _clean_result(),
        )
        self.assertEqual(code_cov, 0)
        self.assertEqual(calls_cov[0]["checks"], ["coverage"])
        self.assertTrue(calls_cov[0]["include_surfaces"])

        # `--fail-on` and repeatable `--block-rules` forward cleanly to run_quality_gates and markdown formatter
        code_fo, out_fo, err_fo, calls_fo = self._run_with_mock_engine(
            [
                "gate",
                "--diff",
                "--fail-on",
                "error",
                "--block-rules",
                "SEC001,SEC002",
                "--block-rules=TEST001",
                "--format",
                "markdown",
                "--no-refresh",
            ],
            _sample_result(strict=False),
        )
        self.assertEqual(code_fo, 0, err_fo)
        self.assertEqual(calls_fo[0]["fail_on"], "error")
        self.assertEqual(calls_fo[0]["block_rules"], ["SEC001", "SEC002", "TEST001"])
        self.assertIn("#### Must Fix (Blocking)", out_fo)
        self.assertIn("#### Security & Architecture Hardening Hints (Advisory)", out_fo)

    def test_out_flag_writes_file_and_keeps_stdout_clean(self) -> None:
        """/* REQ-GATE-CLI-013: `--out PATH` creates parent directories, writes the formatted report (SARIF / GitLab / JSON / Markdown) to disk, and leaves stdout empty. */"""
        with tempfile.TemporaryDirectory() as tmp:
            sarif_path = Path(tmp) / "nested" / "wingbox.sarif"
            code, out, err, _ = self._run_with_mock_engine(
                ["gate", "--format", "sarif", "--out", str(sarif_path), "--no-refresh"],
                _sample_result(),
            )
            self.assertEqual(code, 0, err)
            self.assertEqual(out, "")
            self.assertTrue(sarif_path.is_file())
            doc = json.loads(sarif_path.read_text(encoding="utf-8"))
            self.assertEqual(doc["version"], "2.1.0")
            self.assertEqual(len(doc["runs"][0]["results"]), 4)

    def test_gate_cli_accepts_infra_check_and_wave2_block_rules(self) -> None:
        code, _out, err, calls = self._run_with_mock_engine(
            [
                "gate",
                "--checks",
                "infra,security",
                "--block-rules",
                "SEC003,SEC006,SEC007,INFRA001,INFRA003",
                "--no-refresh",
            ],
            _sample_result(),
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(calls[0]["checks"], ["infra", "security"])
        self.assertEqual(
            calls[0]["block_rules"],
            ["SEC003", "SEC006", "SEC007", "INFRA001", "INFRA003"],
        )

    def test_biome_ignore_hint_is_emitted_once_and_skipped_when_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wb = root / ".wingbox"
            wb.mkdir()
            (root / "biome.json").write_text('{"files": {"ignore": ["dist"]}}\n', encoding="utf-8")

            err1 = io.StringIO()
            with redirect_stderr(err1):
                cli._ensure_wingbox_linter_hygiene(str(root), allow_write=True)
            self.assertIn("biome.json does not ignore '.wingbox/'", err1.getvalue())
            self.assertTrue((wb / ".gitignore").is_file())

            # Second invocation is silent (1-time sentinel)
            err2 = io.StringIO()
            with redirect_stderr(err2):
                cli._ensure_wingbox_linter_hygiene(str(root), allow_write=True)
            self.assertEqual("", err2.getvalue())

            # When biome.json already ignores .wingbox -> None
            (root / "biome.json").write_text('{"files": {"ignore": [".wingbox", "dist"]}}\n', encoding="utf-8")
            self.assertIsNone(cli._check_biome_wingbox_ignore_hint(str(root)))

    def test_formatters_preserve_leading_dot_directory_paths(self) -> None:
        dot_finding = _StubFinding(
            rule_id="INFRA001",
            family="infra",
            severity="error",
            file=".k8s/overlays/prod-ru/kustomization.yaml",
            line=1,
            end_line=1,
            symbol="browserless-network-policy",
            message="NetworkPolicy missing in prod-ru",
            hint="Add browserless-network-policy to prod-ru",
            fingerprint="f" * 32,
        )
        base = _sample_result()
        res = _StubResult(
            status="fail",
            root=base.root,
            diff_ref=base.diff_ref,
            checked_files=(".k8s/overlays/prod-ru/kustomization.yaml",),
            checks_run=("infra",),
            metrics=base.metrics,
            findings=(dot_finding,),
            error=None,
            exit_code=1,
        )
        for fmt in qgf.GATE_FORMATS:
            rendered = qgf.format_gate_result(res, fmt)
            self.assertIn(".k8s/overlays/prod-ru/kustomization.yaml", rendered, f"dot-dir corrupted in {fmt}")


# ---------------------------------------------------------------------------
# MCP `quality_gate` tool tests + CI templates validation
# ---------------------------------------------------------------------------


class QualityGateMcpAndCiTemplatesTest(unittest.TestCase):
    def test_mcp_quality_gate_tool_registered_and_validates_arguments(self) -> None:
        """/* REQ-GATE-CLI-014: `wingbox mcp` exposes the read-only `quality_gate` tool in `TOOLS`, passes MCP tool schema invariants, validates arguments, and returns formatted reports. */"""
        tool = mcp_server.TOOLS_BY_NAME.get("quality_gate")
        self.assertIsNotNone(tool)
        assert tool is not None
        annotations = mcp_server.tool_annotations("quality_gate")
        self.assertTrue(annotations["readOnlyHint"])
        self.assertFalse(annotations["destructiveHint"])
        self.assertTrue(annotations["idempotentHint"])

        # Reject invalid check family and dash-prefixed diff_ref
        with tempfile.TemporaryDirectory() as tmp:
            server = mcp_server.Server(tmp)
            bad_ref = mcp_server._call_tool(
                server,
                {"name": "quality_gate", "arguments": {"diff_ref": "-R"}},
            )
            self.assertTrue(bad_ref["isError"])
            bad_check = mcp_server._call_tool(
                server,
                {"name": "quality_gate", "arguments": {"checks": ["not_a_family"]}},
            )
            self.assertTrue(bad_check["isError"])

    def test_ci_templates_and_azure_extension_are_valid(self) -> None:
        """/* REQ-GATE-CLI-015: GitHub Action (`ci/github-action/action.yml`), GitLab CI template (`ci/gitlab/wingbox-quality-gate.yml`), and Azure DevOps extension (`ci/azure-devops/`) are syntactically valid and declare all required inputs and outputs. */"""
        gh_action = yaml.safe_load((ROOT / "ci" / "github-action" / "action.yml").read_text(encoding="utf-8"))
        for required_input in (
            "checks",
            "diff-ref",
            "coverage-report",
            "depth",
            "strict",
            "fail-on",
            "block-rules",
            "format",
            "comment",
            "sarif-file",
        ):
            self.assertIn(required_input, gh_action["inputs"], required_input)
        self.assertEqual(gh_action["runs"]["using"], "composite")
        self.assertTrue((ROOT / "ci" / "github-action" / "README.md").is_file())

        gl_tpl = yaml.safe_load((ROOT / "ci" / "gitlab" / "wingbox-quality-gate.yml").read_text(encoding="utf-8"))
        self.assertIn("wingbox:quality-gate", gl_tpl)
        self.assertIn(".wingbox-service-quality-gate", gl_tpl)
        base = gl_tpl[".wingbox-quality-gate-base"]
        self.assertIn("codequality", base["artifacts"]["reports"])
        self.assertIn("WINGBOX_FAIL_ON", base["variables"])
        self.assertIn("WINGBOX_BLOCK_RULES", base["variables"])

        vss = json.loads((ROOT / "ci" / "azure-devops" / "vss-extension.json").read_text(encoding="utf-8"))
        target_ids = {t["id"] for t in vss["targets"]}
        self.assertIn("Microsoft.VisualStudio.Services", target_ids)
        self.assertIn("Microsoft.TeamFoundation.Server", target_ids)

        task = json.loads((ROOT / "ci" / "azure-devops" / "task" / "task.json").read_text(encoding="utf-8"))
        input_names = {i["name"] for i in task["inputs"]}
        self.assertTrue(
            {"checks", "diffRef", "coverageReports", "strict", "failOn", "blockRules", "offlineMode", "sarifFile"}.issubset(input_names)
        )

        run_sh = ROOT / "ci" / "azure-devops" / "task" / "run.sh"
        self.assertTrue(run_sh.is_file())
        if os.name != "nt":
            check = subprocess.run(["bash", "-n", str(run_sh)], capture_output=True, text=True)
            self.assertEqual(check.returncode, 0, check.stderr)
        self.assertTrue((ROOT / "ci" / "azure-devops" / "README.md").is_file())


class QualityGateEndToEndIntegrationTest(unittest.TestCase):
    """Live end-to-end integration tests against real `scripts/quality_gates.py`."""

    @unittest.skipUnless((SCRIPTS / "quality_gates.py").is_file(), "waiting for scripts/quality_gates.py")
    def test_end_to_end_cli_and_mcp_with_real_engine(self) -> None:
        """/* REQ-GATE-CLI-016: `wingbox gate`, `wingbox coverage gate`, and MCP `quality_gate` run end-to-end on a real git repository across all 8 output formats and return exit 3 when `.wingbox/index.sexp` is absent. */"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve()
            # Missing graph -> exit 3
            missing = subprocess.run(
                [sys.executable, "-m", "wingbox", "gate", "--root", str(repo), "--format", "json", "--no-refresh"],
                capture_output=True,
                text=True,
                env={**os.environ, "PYTHONPATH": str(SRC)},
            )
            self.assertEqual(missing.returncode, 3, missing.stdout + missing.stderr)
            missing_doc = json.loads(missing.stdout)
            self.assertIn("error", missing_doc)

            # Create a small git repo with an uncovered modified Python function
            git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
            subprocess.run([*git, "init", "-q"], check=True)
            (repo / "app").mkdir()
            (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
            (repo / "app" / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
            subprocess.run([*git, "add", "-A"], check=True)
            subprocess.run([*git, "commit", "-q", "-m", "init"], check=True)

            # Modify calc.py without tests
            (repo / "app" / "calc.py").write_text(
                "def add(a: int, b: int) -> int:\n    return a + b\n\n"
                "def multiply(a: int, b: int) -> int:\n    return a * b\n",
                encoding="utf-8",
            )

            env = {**os.environ, "PYTHONPATH": str(SRC)}
            built = subprocess.run(
                [sys.executable, "-m", "wingbox", "build", str(repo)],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(built.returncode, 0, built.stderr)

            # Verify every single format succeeds on real engine output
            for fmt in qgf.GATE_FORMATS:
                with self.subTest(fmt=fmt):
                    res = subprocess.run(
                        [sys.executable, "-m", "wingbox", "gate", "--root", str(repo), "--diff", "HEAD", "--format", fmt, "--no-refresh"],
                        capture_output=True,
                        text=True,
                        env=env,
                    )
                    self.assertEqual(res.returncode, 0, (fmt, res.stderr))
                    if fmt == "json":
                        doc = json.loads(res.stdout)
                        self.assertIn(doc["status"], ("pass", "warn", "fail"))
                        self.assertIsInstance(doc["findings"], list)
                    elif fmt == "gitlab":
                        arr = json.loads(res.stdout)
                        self.assertIsInstance(arr, list)
                    elif fmt == "sarif":
                        sarif = json.loads(res.stdout)
                        self.assertEqual(sarif["version"], "2.1.0")
                    elif fmt == "markdown":
                        self.assertIn("<!-- wingbox-quality-gate -->", res.stdout)

            # Verify `wingbox coverage gate` runs cleanly
            cov_gate = subprocess.run(
                [sys.executable, "-m", "wingbox", "coverage", "gate", "--root", str(repo), "--diff", "HEAD", "--format", "json", "--no-refresh"],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(cov_gate.returncode, 0, cov_gate.stderr)
            cov_doc = json.loads(cov_gate.stdout)
            self.assertEqual(cov_doc["checks_run"], ["coverage"])

            # Verify MCP `quality_gate` tool runs cleanly
            server = mcp_server.Server(str(repo))
            mcp_reply = mcp_server._call_tool(
                server,
                {"name": "quality_gate", "arguments": {"diff_ref": "HEAD", "checks": ["coverage"], "format": "json"}},
            )
            self.assertFalse(mcp_reply["isError"], mcp_reply)
            mcp_doc = json.loads(mcp_reply["content"][0]["text"])
            self.assertEqual(mcp_doc["checks_run"], ["coverage"])


if __name__ == "__main__":
    unittest.main()
