"""Tests for offline git-history risk gates: RISK004 (co-change) and RISK005 (churn hotspots)."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from scripts import git_risk_gates, quality_gate_formats, quality_gates  # noqa: E402


def _git(cwd: Path, *args: str) -> None:
    env = dict(os.environ)
    env["GIT_AUTHOR_NAME"] = "Test"
    env["GIT_AUTHOR_EMAIL"] = "test@example.com"
    env["GIT_COMMITTER_NAME"] = "Test"
    env["GIT_COMMITTER_EMAIL"] = "test@example.com"
    subprocess.run(["git", *args], cwd=str(cwd), env=env, check=True, capture_output=True, text=True)


def _init_repo(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-b", "main")
    _git(tmp_path, "config", "user.name", "Test")
    _git(tmp_path, "config", "user.email", "test@example.com")


class GitRiskGatesTests(unittest.TestCase):
    def test_risk004_flags_missing_cochanged_companion_and_clears_when_updated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            _init_repo(tmp_path)
            (tmp_path / "src").mkdir()
            schema = tmp_path / "src" / "schema.ts"
            validator = tmp_path / "src" / "validator.ts"
            unrelated = tmp_path / "src" / "unrelated.ts"

            # 4 commits changing schema.ts and validator.ts together (100% co-change ratio).
            for i in range(4):
                schema.write_text(f"export const VERSION = {i};\n", encoding="utf-8")
                validator.write_text(f"export const VALID_FOR = {i};\n", encoding="utf-8")
                _git(tmp_path, "add", ".")
                _git(tmp_path, "commit", "-m", f"update pair {i}")

            unrelated.write_text("export const X = 1;\n", encoding="utf-8")
            _git(tmp_path, "add", ".")
            _git(tmp_path, "commit", "-m", "add unrelated")

            # Missing companion -> RISK004 fires
            findings = git_risk_gates.evaluate_git_risk_rules(
                abs_root=str(tmp_path),
                changed_prod_files=["src/schema.ts"],
                all_changed_files={"src/schema.ts"},
                blast_radius_by_file={"src/schema.ts": 1},
                make_fingerprint=quality_gates.make_fingerprint,
                finding_cls=quality_gates.QualityGateFinding,
            )
            r4 = [f for f in findings if f.rule_id == "RISK004"]
            self.assertEqual(len(r4), 1)
            self.assertEqual(r4[0].file, "src/schema.ts")
            self.assertEqual(r4[0].symbol, "src/validator.ts")
            self.assertEqual(r4[0].metadata["co_changes"], 4)

            # Both updated -> 0 RISK004 findings
            both = git_risk_gates.evaluate_git_risk_rules(
                abs_root=str(tmp_path),
                changed_prod_files=["src/schema.ts", "src/validator.ts"],
                all_changed_files={"src/schema.ts", "src/validator.ts"},
                blast_radius_by_file={"src/schema.ts": 1, "src/validator.ts": 1},
                make_fingerprint=quality_gates.make_fingerprint,
                finding_cls=quality_gates.QualityGateFinding,
            )
            self.assertEqual([f for f in both if f.rule_id == "RISK004"], [])

    def test_risk004_ignores_bulk_commits_and_non_git_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # Non-git directory -> graceful empty result
            non_git = tmp_path / "plain"
            non_git.mkdir()
            self.assertEqual(
                git_risk_gates.evaluate_git_risk_rules(
                    abs_root=str(non_git),
                    changed_prod_files=["a.ts"],
                    all_changed_files={"a.ts"},
                    blast_radius_by_file={"a.ts": 10},
                    make_fingerprint=quality_gates.make_fingerprint,
                    finding_cls=quality_gates.QualityGateFinding,
                ),
                [],
            )

            # Bulk commits (>25 files) are filtered out of co-change history
            raw = "\n".join(
                [
                    "---WINGBOX-COMMIT---",
                    *[f"src/f{i}.ts" for i in range(30)],
                    "---WINGBOX-COMMIT---",
                    "src/a.ts",
                    "src/b.ts",
                    "package-lock.json",
                ]
            )
            commits = git_risk_gates.parse_git_log_commits(raw, max_files_per_commit=25)
            self.assertEqual(len(commits), 1)
            self.assertEqual(commits[0], frozenset({"src/a.ts", "src/b.ts"}))

    def test_risk005_flags_high_churn_hotspot_with_blast_radius(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            _init_repo(tmp_path)
            (tmp_path / "src").mkdir()
            hotspot = tmp_path / "src" / "core.ts"

            # Create 10 normal files touched once so repo median commits == 1.0
            for i in range(10):
                p = tmp_path / "src" / f"leaf_{i}.ts"
                p.write_text(f"export const L{i} = {i};\n", encoding="utf-8")
                _git(tmp_path, "add", ".")
                _git(tmp_path, "commit", "-m", f"add leaf {i}")

            # Touch core.ts 12 times
            for i in range(12):
                hotspot.write_text(f"export const CORE = {i};\n", encoding="utf-8")
                _git(tmp_path, "add", ".")
                _git(tmp_path, "commit", "-m", f"core churn {i}")

            # High churn + blast radius 8 -> RISK005 fires
            findings = git_risk_gates.evaluate_git_risk_rules(
                abs_root=str(tmp_path),
                changed_prod_files=["src/core.ts", "src/leaf_0.ts"],
                all_changed_files={"src/core.ts", "src/leaf_0.ts"},
                blast_radius_by_file={"src/core.ts": 8, "src/leaf_0.ts": 8},
                make_fingerprint=quality_gates.make_fingerprint,
                finding_cls=quality_gates.QualityGateFinding,
            )
            r5 = [f for f in findings if f.rule_id == "RISK005"]
            self.assertEqual(len(r5), 1)
            self.assertEqual(r5[0].file, "src/core.ts")
            self.assertEqual(r5[0].metadata["commits"], 12)
            self.assertEqual(r5[0].metadata["blast_radius"], 8)

            # High churn but low blast radius (2 < 5) -> silent
            low_br = git_risk_gates.evaluate_git_risk_rules(
                abs_root=str(tmp_path),
                changed_prod_files=["src/core.ts"],
                all_changed_files={"src/core.ts"},
                blast_radius_by_file={"src/core.ts": 2},
                make_fingerprint=quality_gates.make_fingerprint,
                finding_cls=quality_gates.QualityGateFinding,
            )
            self.assertEqual([f for f in low_br if f.rule_id == "RISK005"], [])

    def test_markdown_format_includes_fix_examples_for_risk004_and_risk005(self) -> None:
        f4 = quality_gates.QualityGateFinding(
            rule_id="RISK004",
            family="risk",
            severity="warning",
            file="src/schema.ts",
            line=1,
            end_line=1,
            symbol="src/validator.ts",
            message="Co-change companion missing",
            hint="Check src/validator.ts",
            fingerprint="deadbeef1234",
            metadata={},
        )
        f5 = quality_gates.QualityGateFinding(
            rule_id="RISK005",
            family="risk",
            severity="warning",
            file="src/core.ts",
            line=1,
            end_line=1,
            symbol="",
            message="Churn hotspot",
            hint="Review dependents",
            fingerprint="cafebabe1234",
            metadata={},
        )
        res = quality_gates.QualityGateResult(
            status="warn",
            root=".",
            diff_ref="HEAD~1",
            checked_files=("src/schema.ts", "src/core.ts"),
            checks_run=("risk",),
            metrics=quality_gates.QualityGateMetrics(
                diff_symbol_coverage=None,
                impact_surface_coverage=None,
                blast_radius_direct=0,
                blast_radius_transitive=0,
                findings_by_family={"risk": 2},
                elapsed_ms=10.0,
            ),
            findings=(f4, f5),
            exit_code=0,
        )
        md = quality_gate_formats.format_gate_markdown(res)
        self.assertIn("Fix example (<code>RISK004</code>)", md)
        self.assertIn("Fix example (<code>RISK005</code>)", md)
        self.assertIn("git log -n 10 --stat -- src/schema.ts src/validator.ts", md)
        self.assertIn("wingbox impact src/core.ts", md)


if __name__ == "__main__":
    unittest.main()
