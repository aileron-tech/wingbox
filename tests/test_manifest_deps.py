"""Unit tests for RISK006 undeclared external dependency detection across Python, JS/TS, Rust, and Go."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from scripts import manifest_deps, quality_gate_formats, quality_gates  # noqa: E402


class ManifestDepsTests(unittest.TestCase):
    def test_python_flags_undeclared_pytest_and_allows_declared_aliases_stdlib_and_try_imports(self) -> None:
        """/* REQ-RISK-006: `RISK006` flags undeclared external package imports in production and test
        files against `pyproject.toml`/`requirements*.txt`, `package.json`, `Cargo.toml`, and `go.mod`
        while allowing stdlib, local packages, PyPI distribution aliases, and `try:`-guarded optional imports. */"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pyproject.toml").write_text(
                '[project]\nname = "demo-app"\nversion = "0.1.0"\ndependencies = ["PyYAML>=6.0"]\n',
                encoding="utf-8",
            )
            (root / "src" / "demo_app").mkdir(parents=True)
            (root / "src" / "demo_app" / "__init__.py").write_text("", encoding="utf-8")
            (root / "src" / "demo_app" / "core.py").write_text(
                "import os\n"
                "import yaml\n"
                "try:\n"
                "    import optional_only_when_installed\n"
                "except ImportError:\n"
                "    optional_only_when_installed = None\n",
                encoding="utf-8",
            )
            (root / "tests").mkdir()
            (root / "tests" / "test_bad.py").write_text(
                "import unittest\n"
                "import pytest\n"
                "from demo_app import core\n",
                encoding="utf-8",
            )

            findings = manifest_deps.evaluate_undeclared_dependency_rules(
                abs_root=str(root),
                candidate_files=["src/demo_app/core.py", "tests/test_bad.py"],
                manifests=None,
                make_fingerprint=quality_gates.make_fingerprint,
                finding_cls=quality_gates.QualityGateFinding,
            )
            self.assertEqual(len(findings), 1, findings)
            self.assertEqual(findings[0].rule_id, "RISK006")
            self.assertEqual(findings[0].file, "tests/test_bad.py")
            self.assertEqual(findings[0].symbol, "pytest")
            self.assertEqual(findings[0].line, 2)

    def test_js_rust_go_undeclared_dependency_detection_and_markdown_fix_example(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "package.json").write_text(
                json.dumps({"name": "demo", "dependencies": {"zod": "^3.0.0"}, "devDependencies": {"@types/node": "^20"}}),
                encoding="utf-8",
            )
            (root / "tsconfig.json").write_text(
                json.dumps({"compilerOptions": {"paths": {"@/*": ["src/*"]}}}),
                encoding="utf-8",
            )
            (root / "src").mkdir()
            (root / "src" / "app.ts").write_text(
                "import fs from 'node:fs';\n"
                "import { z } from 'zod';\n"
                "import { helper } from '@/helper';\n"
                "import lodash from 'lodash';\n",
                encoding="utf-8",
            )
            (root / "Cargo.toml").write_text(
                '[package]\nname = "demo"\nversion = "0.1.0"\n[dependencies]\nserde = "1.0"\n',
                encoding="utf-8",
            )
            (root / "src" / "lib.rs").write_text(
                "use std::collections::HashMap;\n"
                "use serde::Serialize;\n"
                "use phantom_crate::Magic;\n",
                encoding="utf-8",
            )
            (root / "go.mod").write_text(
                "module example.com/demo\n\ngo 1.22\n\nrequire github.com/google/uuid v1.6.0\n",
                encoding="utf-8",
            )
            (root / "main.go").write_text(
                'package main\n\nimport (\n\t"fmt"\n\t"github.com/google/uuid"\n\t"github.com/undeclared/pkg"\n)\n',
                encoding="utf-8",
            )

            findings = manifest_deps.evaluate_undeclared_dependency_rules(
                abs_root=str(root),
                candidate_files=["src/app.ts", "src/lib.rs", "main.go"],
                manifests=None,
                make_fingerprint=quality_gates.make_fingerprint,
                finding_cls=quality_gates.QualityGateFinding,
            )
            found = {(f.file, f.symbol) for f in findings}
            self.assertEqual(
                found,
                {
                    ("src/app.ts", "lodash"),
                    ("src/lib.rs", "phantom_crate"),
                    ("main.go", "github.com/undeclared/pkg"),
                },
            )

            res = quality_gates.QualityGateResult(
                status="warn",
                root=str(root),
                diff_ref="HEAD",
                checked_files=("src/app.ts",),
                checks_run=("risk",),
                metrics=quality_gates.QualityGateMetrics(None, None, 0, 0, {"risk": len(findings)}, 1.0),
                findings=tuple(findings),
                exit_code=0,
            )
            md = quality_gate_formats.format_gate_markdown(res)
            self.assertIn("Fix example (<code>RISK006</code>)", md)


if __name__ == "__main__":
    unittest.main()
