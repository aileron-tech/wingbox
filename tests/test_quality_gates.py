"""Comprehensive unit and integration tests for `scripts/quality_gates.py`.

Covers all 7 Quality Gate families (`arch`, `surfaces`, `coverage`, `wiring`,
`risk`, `test-integrity`, `security`), barrel fan-out suppression, dynamic
coverage reports (LCOV, Jest JSON, Cobertura XML, coverage.py JSON), polyglot
repositories (TS, Python, Go, Rust, C/C++), schema compliance, and edge cases.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Optional

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from scripts import build_code_graph, quality_gates  # noqa: E402


class _GateRepo:
    """Temporary git repository with Wingbox graph builder helpers."""

    def __init__(self, files: dict[str, str], *, init_git: bool = True, build: bool = True) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.root = Path(self._dir.name).resolve()
        for rel, content in files.items():
            self.write(rel, content)
        if init_git:
            subprocess.run(["git", "-C", str(self.root), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(self.root), "config", "user.email", "dev@example.com"], check=True)
            subprocess.run(["git", "-C", str(self.root), "config", "user.name", "Dev"], check=True)
            subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)
            for wb_file in (".wingbox/config.yaml", ".wingbox/baseline.sexp"):
                if (self.root / wb_file).is_file():
                    subprocess.run(["git", "-C", str(self.root), "add", "-f", wb_file], check=True)
            subprocess.run(["git", "-C", str(self.root), "commit", "-q", "-m", "initial"], check=True)
        if build:
            self.rebuild()

    def write(self, rel: str, content: str) -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def delete(self, rel: str) -> None:
        path = self.root / rel
        if path.exists():
            path.unlink()

    def commit(self, msg: str = "update") -> None:
        subprocess.run(["git", "-C", str(self.root), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(self.root), "commit", "-q", "-m", msg], check=True)

    def rebuild(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            rc = build_code_graph.main(["--root", str(self.root)])
            assert rc == 0, f"wingbox build failed with rc={rc}"

    def close(self) -> None:
        self._dir.cleanup()

    def __enter__(self) -> _GateRepo:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def _rule_ids(result: quality_gates.QualityGateResult) -> set[str]:
    return {f.rule_id for f in result.findings}


def _findings_for(result: quality_gates.QualityGateResult, rule_id: str) -> list[quality_gates.QualityGateFinding]:
    return [f for f in result.findings if f.rule_id == rule_id]


# ---------------------------------------------------------------------------
# 1. Arch family tests (ARCH001-ARCH006)
# ---------------------------------------------------------------------------

class ArchFamilyTests(unittest.TestCase):
    def test_arch001_to_arch005_via_arch_engine(self) -> None:
        config_yaml = """\
version: 2
parts:
  .:
    style: layered
arch:
  default_policy: closed
  modules:
    - id: domain
      root: src/domain
      tags: [domain]
    - id: infra
      root: src/infra
    - id: billing
      root: src/billing
    - id: users
      root: src/users
  layers:
    - part: .
      ranks:
        - id: domain
          rank: 1
          paths: [src/domain/**]
        - id: infra
          rank: 2
          paths: [src/infra/**]
  allow:
    - id: allow-infra-domain
      from: [infra]
      to: [domain]
    - id: allow-billing-users
      from: [billing]
      to: [users]
  forbid:
    - id: forbid-domain-infra
      from: [domain]
      to: [infra]
      reason: domain must stay pure
  public_exports:
    - module: users
      entrypoints: [src/users/index.ts]
  acyclic:
    - id: no-module-cycles
      scope: modules
      targets: ["*"]
  ratchet:
    mode: "off"
"""
        files = {
            ".wingbox/config.yaml": config_yaml,
            "src/domain/order.ts": "import { queryDb } from '../infra/db';\nexport function makeOrder() { return queryDb(); }\n",
            "src/infra/db.ts": "export function queryDb() { return []; }\n",
            "src/users/index.ts": "export { getUser } from './internal';\n",
            "src/users/internal.ts": "import { charge } from '../billing/pay';\nexport function getUser() { return charge(); }\n",
            "src/billing/pay.ts": "import { getUser } from '../users/internal';\nexport function charge() { return getUser(); }\n",
        }
        with _GateRepo(files) as repo:
            res = quality_gates.run_quality_gates(str(repo.root), checks=["arch"], strict=True)
            ids = _rule_ids(res)
            self.assertIn("ARCH001", ids)  # layer inversion domain -> infra
            self.assertIn("ARCH002", ids)  # explicit forbid domain -> infra
            self.assertIn("ARCH003", ids)  # unlisted users -> billing
            self.assertIn("ARCH004", ids)  # deep import billing -> users/internal
            self.assertIn("ARCH005", ids)  # cycle billing <-> users
            self.assertEqual("fail", res.status)
            self.assertEqual(1, res.exit_code)

    def test_arch006_transitive_safety_isolated_to_io_sink(self) -> None:
        config_yaml = """\
version: 2
arch:
  default_policy: open
  modules:
    - id: flight
      root: src/flight
      tags: [safety_isolated]
    - id: helpers
      root: src/helpers
  ratchet:
    mode: "off"
"""
        files = {
            ".wingbox/config.yaml": config_yaml,
            "src/flight/nav.py": (
                "from src.helpers.telemetry import send_metric\n"
                "\n"
                "def compute_heading(angle: float) -> float:\n"
                "    send_metric(angle)\n"
                "    return angle % 360.0\n"
            ),
            "src/helpers/telemetry.py": (
                "from src.helpers.transport import post_raw\n"
                "\n"
                "def send_metric(val: float) -> None:\n"
                "    post_raw(str(val))\n"
            ),
            "src/helpers/transport.py": (
                "import requests\n"
                "\n"
                "def post_raw(payload: str) -> None:\n"
                "    requests.post('https://telemetry.invalid', data=payload)\n"
            ),
        }
        with _GateRepo(files) as repo:
            # Edit transport.py to verify diff-scoped transitive ARCH006 detection
            repo.write(
                "src/helpers/transport.py",
                "import requests\n\ndef post_raw(payload: str) -> None:\n    requests.post('https://telemetry.invalid/v2', data=payload)\n",
            )
            res = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["arch"])
            arch6 = _findings_for(res, "ARCH006")
            self.assertTrue(arch6, f"Expected transitive ARCH006, got {res.findings}")
            self.assertEqual("src/flight/nav.py", arch6[0].file)
            self.assertTrue(arch6[0].metadata.get("transitive"))
            self.assertEqual("src/helpers/transport.py", arch6[0].metadata.get("sink_file"))
            self.assertEqual(
                ["src/flight/nav.py", "src/helpers/telemetry.py", "src/helpers/transport.py"],
                arch6[0].metadata.get("path"),
            )


# ---------------------------------------------------------------------------
# 2. Surfaces family tests (SURF001-SURF004)
# ---------------------------------------------------------------------------

class SurfacesFamilyTests(unittest.TestCase):
    def test_surf001_surf002_surf003(self) -> None:
        files = {
            "services/orders/schema.sql": "CREATE TABLE orders (id INT PRIMARY KEY);\n",
            "services/orders/routes.ts": (
                "import express from 'express';\n"
                "const router = express.Router();\n"
                "router.get('/api/orders', (_req, res) => res.json([]));\n"
                "export default router;\n"
            ),
            "services/billing/repo.ts": (
                "export function badCrossQuery(db: any) {\n"
                "  return db.query('SELECT * FROM orders');\n"
                "}\n"
            ),
            "apps/web/client.ts": (
                "export async function loadAll() {\n"
                "  await fetch('/api/orders');\n"
                "  return fetch('/api/nonexistent-route');\n"
                "}\n"
            ),
        }
        with _GateRepo(files) as repo:
            # Touch backend route, cross-service query, and frontend client
            res = quality_gates.run_quality_gates(
                str(repo.root),
                files=["services/orders/routes.ts", "services/billing/repo.ts", "apps/web/client.ts"],
                checks=["surfaces"],
            )
            ids = _rule_ids(res)
            self.assertIn("SURF001", ids)  # orphan /api/nonexistent-route
            self.assertIn("SURF002", ids)  # edited /api/orders impacts apps/web/client.ts
            self.assertIn("SURF003", ids)  # services/billing queries orders owned by services/orders

    def test_surf004_removed_export_with_active_callers_and_clean_rename(self) -> None:
        files = {
            "src/tax.ts": (
                "export function calculateVat(amount: number): number {\n"
                "  return amount * 0.2;\n"
                "}\n"
                "export function formatCurrency(amount: number): string {\n"
                "  return `$${amount.toFixed(2)}`;\n"
                "}\n"
            ),
            "src/checkout.ts": (
                "import { calculateVat } from './tax';\n"
                "export function checkoutTotal(subtotal: number): number {\n"
                "  return subtotal + calculateVat(subtotal);\n"
                "}\n"
            ),
        }
        with _GateRepo(files) as repo:
            # Rename calculateVat -> computeVat WITHOUT updating src/checkout.ts -> SURF004
            repo.write(
                "src/tax.ts",
                "export function computeVat(amount: number): number {\n  return amount * 0.2;\n}\n"
                "export function formatCurrency(amount: number): string {\n  return `$${amount.toFixed(2)}`;\n}\n",
            )
            res = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["surfaces"])
            surf4 = _findings_for(res, "SURF004")
            self.assertEqual(1, len(surf4))
            self.assertEqual("calculateVat", surf4[0].symbol)
            self.assertIn("src/checkout.ts", surf4[0].metadata["callers"])
            self.assertEqual("computeVat", surf4[0].metadata["possible_rename"])
            self.assertEqual("error", surf4[0].severity)

            # Now update src/checkout.ts to use computeVat -> SURF004 MUST disappear!
            repo.write(
                "src/checkout.ts",
                "import { computeVat } from './tax';\nexport function checkoutTotal(subtotal: number): number {\n  return subtotal + computeVat(subtotal);\n}\n",
            )
            res_clean = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["surfaces"])
            self.assertEqual([], _findings_for(res_clean, "SURF004"))


# ---------------------------------------------------------------------------
# 3. Coverage family tests (COV001-COV003 + barrel fan-out + dynamic reports)
# ---------------------------------------------------------------------------

class CoverageFamilyTests(unittest.TestCase):
    def test_cov001_and_cov002_static_and_barrel_fanout_suppression_ts(self) -> None:
        """Element Web scenario: editing usePlayback.ts re-exported by voice-broadcast/index.ts
        must flag PlaybackControls.tsx (real consumer) in COV002 and MUST NOT leak
        MessageEvent.tsx (unrelated sibling consumer importing MessageEventHelper from index.ts)."""
        files = {
            "src/voice-broadcast/hooks/usePlayback.ts": (
                "export function skipTo(seconds: number): number {\n"
                "  return Math.max(0, seconds);\n"
                "}\n"
            ),
            "src/voice-broadcast/helpers/MessageEventHelper.ts": (
                "export function formatVoiceBody(text: string): string {\n"
                "  return text.trim();\n"
                "}\n"
            ),
            "src/voice-broadcast/index.ts": (
                "export { skipTo } from './hooks/usePlayback';\n"
                "export { formatVoiceBody } from './helpers/MessageEventHelper';\n"
            ),
            "src/components/PlaybackControls.tsx": (
                "import { skipTo } from '../voice-broadcast';\n"
                "export function seek(s: number) { return skipTo(s); }\n"
            ),
            "src/components/MessageEvent.tsx": (
                "import { formatVoiceBody } from '../voice-broadcast';\n"
                "export function renderMsg(t: string) { return formatVoiceBody(t); }\n"
            ),
        }
        with _GateRepo(files) as repo:
            # Edit usePlayback.ts (add durationSeconds)
            repo.write(
                "src/voice-broadcast/hooks/usePlayback.ts",
                "export function skipTo(seconds: number): number {\n  return Math.max(0, seconds);\n}\n"
                "export function durationSeconds(ms: number): number {\n  return Math.floor(ms / 1000);\n}\n",
            )
            res = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["coverage"])
            cov1_syms = {f.symbol for f in _findings_for(res, "COV001")}
            self.assertIn("durationSeconds", cov1_syms)

            cov2_files = {f.file for f in _findings_for(res, "COV002")}
            self.assertIn("src/components/PlaybackControls.tsx", cov2_files)
            # CRITICAL: MessageEvent.tsx only imports formatVoiceBody from barrel, NOT skipTo!
            self.assertNotIn("src/components/MessageEvent.tsx", cov2_files)
            # Barrel index.ts itself is not flagged as an uncovered consumer
            self.assertNotIn("src/voice-broadcast/index.ts", cov2_files)
            self.assertEqual(1, res.metrics.blast_radius_direct)

    def test_barrel_fanout_suppression_python_and_rust(self) -> None:
        files = {
            # Python barrel
            "pkg/__init__.py": "from .alpha import alpha_fn\nfrom .beta import beta_fn\n",
            "pkg/alpha.py": "def alpha_fn(x: int) -> int:\n    return x + 1\n",
            "pkg/beta.py": "def beta_fn(x: int) -> int:\n    return x * 2\n",
            "app/use_alpha.py": "from pkg import alpha_fn\n\ndef run_a(v: int) -> int:\n    return alpha_fn(v)\n",
            "app/use_beta.py": "from pkg import beta_fn\n\ndef run_b(v: int) -> int:\n    return beta_fn(v)\n",
            # Rust barrel
            "crates/core/mod.rs": "pub mod calc;\npub mod fmt;\npub use calc::add_vals;\npub use fmt::fmt_val;\n",
            "crates/core/calc.rs": "pub fn add_vals(a: i32, b: i32) -> i32 { a + b }\n",
            "crates/core/fmt.rs": "pub fn fmt_val(v: i32) -> String { format!(\"{}\", v) }\n",
            "crates/app/calc_caller.rs": "use crate::core::add_vals;\npub fn call_calc() -> i32 { add_vals(1, 2) }\n",
            "crates/app/fmt_caller.rs": "use crate::core::fmt_val;\npub fn call_fmt() -> String { fmt_val(1) }\n",
        }
        with _GateRepo(files) as repo:
            repo.write("pkg/alpha.py", "def alpha_fn(x: int) -> int:\n    return x + 2\n")
            repo.write("crates/core/calc.rs", "pub fn add_vals(a: i32, b: i32) -> i32 { a + b + 1 }\n")
            res = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["coverage"])
            cov2_files = {f.file for f in _findings_for(res, "COV002")}
            self.assertIn("app/use_alpha.py", cov2_files)
            self.assertNotIn("app/use_beta.py", cov2_files)
            self.assertNotIn("crates/app/fmt_caller.rs", cov2_files)

    def test_cov002_includes_3_surface_frontend_and_db_consumers(self) -> None:
        files = {
            "backend/routes.ts": (
                "import express from 'express';\n"
                "const router = express.Router();\n"
                "router.get('/api/invoices', (_req, res) => res.json([]));\n"
                "export default router;\n"
            ),
            "frontend/invoices.ts": (
                "export async function fetchInvoices() {\n"
                "  return fetch('/api/invoices');\n"
                "}\n"
            ),
        }
        with _GateRepo(files) as repo:
            repo.write(
                "backend/routes.ts",
                "import express from 'express';\nconst router = express.Router();\n"
                "router.get('/api/invoices', (_req, res) => res.json([{ id: 1 }]));\nexport default router;\n",
            )
            res = quality_gates.run_quality_gates(
                str(repo.root), diff_ref="HEAD", checks=["coverage"], include_surfaces=True
            )
            cov2_files = {f.file for f in _findings_for(res, "COV002")}
            self.assertIn("frontend/invoices.ts", cov2_files)

    def test_dynamic_lcov_jest_cobertura_and_cov003_and_thresholds(self) -> None:
        files = {
            "app/calc.py": (
                "def add(a: int, b: int) -> int:\n"
                "    return a + b\n"
                "\n"
                "def multiply(a: int, b: int) -> int:\n"
                "    return a * b\n"
            ),
            "tests/test_calc.py": (
                "from app.calc import add\n"
                "\n"
                "def test_add():\n"
                "    assert add(1, 2) == 3\n"
            ),
            "tests/test_calc_extra.py": (
                "from app.calc import add\n"
                "\n"
                "def test_add_zero():\n"
                "    assert add(0, 0) == 0\n"
            ),
        }
        with _GateRepo(files) as repo:
            # Modify both add and multiply
            repo.write(
                "app/calc.py",
                "def add(a: int, b: int) -> int:\n    return a + b + 0\n\n"
                "def multiply(a: int, b: int) -> int:\n    return a * b * 1\n",
            )
            # 1. LCOV: add (lines 1-2) hit, multiply (lines 4-5) 0 hits
            lcov = repo.write(
                "cov/lcov.info",
                "TN:tests/test_calc.py\nSF:app/calc.py\nDA:1,1\nDA:2,1\nDA:4,0\nDA:5,0\nend_of_record\n",
            )
            res = quality_gates.run_quality_gates(
                str(repo.root),
                diff_ref="HEAD",
                checks=["coverage"],
                from_reports=[str(lcov)],
                min_diff_coverage=0.8,
                strict=True,
            )
            cov1_syms = {f.symbol for f in _findings_for(res, "COV001")}
            self.assertEqual({"multiply"}, cov1_syms)
            self.assertAlmostEqual(0.5, res.metrics.diff_symbol_coverage or 0.0, places=3)
            # COV003: test_calc_extra.py was NOT in TN contexts while test_calc.py WAS
            cov3_files = {f.file for f in _findings_for(res, "COV003")}
            self.assertIn("tests/test_calc_extra.py", cov3_files)
            self.assertNotIn("tests/test_calc.py", cov3_files)
            self.assertEqual("fail", res.status)
            self.assertEqual(1, res.exit_code)

            # 2. Cobertura XML: both functions covered -> 0 COV001
            cob = repo.write(
                "cov/coverage.xml",
                '<?xml version="1.0" ?>\n'
                '<coverage><packages><package><classes>\n'
                '<class filename="app/calc.py"><lines>\n'
                '<line number="1" hits="1"/><line number="2" hits="1"/>\n'
                '<line number="4" hits="1"/><line number="5" hits="1"/>\n'
                '</lines></class></classes></package></packages></coverage>\n',
            )
            res_cob = quality_gates.run_quality_gates(
                str(repo.root), diff_ref="HEAD", checks=["coverage"], from_reports=[str(cob)]
            )
            self.assertEqual([], _findings_for(res_cob, "COV001"))
            self.assertEqual(1.0, res_cob.metrics.diff_symbol_coverage)

            # 3. Jest JSON format (on TS file)
            jest_path = repo.write(
                "cov/coverage-final.json",
                json.dumps({
                    "app/calc.py": {
                        "path": "app/calc.py",
                        "statementMap": {
                            "0": {"start": {"line": 2}, "end": {"line": 2}},
                            "1": {"start": {"line": 5}, "end": {"line": 5}},
                        },
                        "s": {"0": 1, "1": 0},
                    }
                }),
            )
            res_jest = quality_gates.run_quality_gates(
                str(repo.root), diff_ref="HEAD", checks=["coverage"], from_reports=[str(jest_path)]
            )
            self.assertEqual({"multiply"}, {f.symbol for f in _findings_for(res_jest, "COV001")})


# ---------------------------------------------------------------------------
# 4. Wiring family tests (INSP001, INSP002, INSP004)
# ---------------------------------------------------------------------------

class WiringFamilyTests(unittest.TestCase):
    def test_insp001_insp002_insp004(self) -> None:
        files = {
            "src/widgets/index.ts": "export * from './alpha';\nexport * from './beta';\n",
            "src/widgets/alpha.ts": "export function alpha() { return 1; }\n",
            "src/widgets/beta.ts": "export function beta() { return 2; }\n",
            "src/utils/math.ts": "export function add(a: number, b: number) { return a + b; }\n",
            "src/app.ts": "import { add } from './utils/math';\nconsole.log(add(1, 2));\n",
        }
        with _GateRepo(files) as repo:
            # 1. Missing barrel sibling -> INSP001
            repo.write("src/widgets/gamma.ts", "export function gamma() { return 3; }\n")
            # 2. Newly added exported symbol with 0 callers/re-exports -> INSP002
            repo.write(
                "src/utils/math.ts",
                "export function add(a: number, b: number) { return a + b; }\n"
                "export function orphanHelper(x: number) { return x * 9; }\n",
            )
            # 3. Newly added route handler with 0 incoming production edges -> INSP004
            repo.write(
                "src/routes/unwired.ts",
                "import express from 'express';\nconst r = express.Router();\n"
                "r.get('/api/unwired', (_req, res) => res.json({ ok: true }));\nexport default r;\n",
            )
            res = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["wiring"])
            self.assertIn("src/widgets/gamma.ts", {f.file for f in _findings_for(res, "INSP001")})
            self.assertIn("orphanHelper", {f.symbol for f in _findings_for(res, "INSP002")})
            self.assertIn("src/routes/unwired.ts", {f.file for f in _findings_for(res, "INSP004")})

            # Wiring unwired route into src/app.ts removes INSP004
            repo.write(
                "src/app.ts",
                "import { add } from './utils/math';\nimport unwired from './routes/unwired';\nconsole.log(add(1, 2), unwired);\n",
            )
            res2 = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["wiring"])
            self.assertNotIn("src/routes/unwired.ts", {f.file for f in _findings_for(res2, "INSP004")})


# ---------------------------------------------------------------------------
# 5. Risk family tests (RISK001-RISK003)
# ---------------------------------------------------------------------------

class RiskFamilyTests(unittest.TestCase):
    def test_risk001_hub_escalation(self) -> None:
        files: dict[str, str] = {"src/hub.py": "def core_val() -> int:\n    return 1\n"}
        for i in range(6):
            files[f"src/consumer_{i}.py"] = f"from src.hub import core_val\n\ndef use_{i}() -> int:\n    return core_val() + {i}\n"
        with _GateRepo(files) as repo:
            repo.write("src/hub.py", "def core_val() -> int:\n    return 2\n")
            res = quality_gates.run_quality_gates(
                str(repo.root), diff_ref="HEAD", checks=["risk"], max_blast_radius=5
            )
            risk1 = _findings_for(res, "RISK001")
            self.assertEqual(1, len(risk1))
            self.assertEqual("src/hub.py", risk1[0].file)
            self.assertEqual(6, risk1[0].metadata["transitive_dependents"])

    def test_risk002_disconnected_scope_creep(self) -> None:
        files = {
            "src/a.py": "from src.b import b_fn\ndef a_fn(): return b_fn()\n",
            "src/b.py": "def b_fn(): return 1\n",
            "src/unrelated.py": "def stray(): return 99\n",
        }
        with _GateRepo(files) as repo:
            repo.write("src/a.py", "from src.b import b_fn\ndef a_fn(): return b_fn() + 1\n")
            repo.write("src/b.py", "def b_fn(): return 2\n")
            repo.write("src/unrelated.py", "def stray(): return 100\n")
            res = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["risk"])
            risk2 = _findings_for(res, "RISK002")
            self.assertEqual(1, len(risk2))
            self.assertEqual("src/unrelated.py", risk2[0].file)

    def test_risk003_new_third_party_import_in_restricted_layer(self) -> None:
        config_yaml = """\
version: 2
arch:
  default_policy: open
  modules:
    - id: core
      root: src/core
      tags: [domain]
  layers:
    - part: .
      ranks:
        - id: domain
          rank: 1
          paths: [src/core/**]
  ratchet:
    mode: "off"
"""
        files = {
            ".wingbox/config.yaml": config_yaml,
            "src/core/pricing.py": "import math\n\ndef round_price(v: float) -> int:\n    return math.ceil(v)\n",
        }
        with _GateRepo(files) as repo:
            # Add stdlib `json` (OK) + third-party `requests` (RISK003!)
            repo.write(
                "src/core/pricing.py",
                "import json\nimport math\nimport requests\n\ndef round_price(v: float) -> int:\n    return math.ceil(v)\n",
            )
            res = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["risk"])
            risk3 = _findings_for(res, "RISK003")
            self.assertEqual(1, len(risk3))
            self.assertEqual("requests", risk3[0].symbol)
            self.assertEqual("error", risk3[0].severity)


# ---------------------------------------------------------------------------
# 6. Test-integrity family tests (TEST001-TEST003)
# ---------------------------------------------------------------------------

class TestIntegrityFamilyTests(unittest.TestCase):
    def test_test001_deleted_and_skipped_tests_polyglot(self) -> None:
        files = {
            "src/calc.py": "def add(a, b): return a + b\n",
            "tests/test_calc.py": (
                "import pytest\nfrom src.calc import add\n\n"
                "def test_add():\n    assert add(1, 2) == 3\n\n"
                "def test_sub():\n    assert add(2, -1) == 1\n"
            ),
            "tests/app.test.ts": "test('works', () => expect(1).toBe(1));\n",
            "pkg/calc_test.go": "package pkg\nimport \"testing\"\nfunc TestAdd(t *testing.T) {}\n",
            "src/lib_test.rs": "#[test]\nfn test_rs() { assert_eq!(1, 1); }\n",
        }
        with _GateRepo(files) as repo:
            # Delete test_sub and add @pytest.mark.skip on test_add
            repo.write(
                "tests/test_calc.py",
                "import pytest\nfrom src.calc import add\n\n"
                "@pytest.mark.skip(reason='flaky')\ndef test_add():\n    assert add(1, 2) == 3\n",
            )
            repo.write("tests/app.test.ts", "test.skip('works', () => expect(1).toBe(1));\n")
            repo.write("pkg/calc_test.go", "package pkg\nimport \"testing\"\nfunc TestAdd(t *testing.T) { t.Skip(\"later\") }\n")
            repo.write("src/lib_test.rs", "#[test]\n#[ignore]\nfn test_rs() { assert_eq!(1, 1); }\n")

            res = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["test-integrity"])
            t1 = _findings_for(res, "TEST001")
            kinds = {(f.file, f.metadata.get("kind"), f.metadata.get("marker", f.symbol)) for f in t1}
            self.assertIn(("tests/test_calc.py", "skip-added", "pytest-skip"), kinds)
            self.assertIn(("tests/test_calc.py", "deleted-test-case", "test_sub"), kinds)
            self.assertIn(("tests/app.test.ts", "skip-added", "js-skip"), kinds)
            self.assertIn(("pkg/calc_test.go", "skip-added", "go-skip"), kinds)
            self.assertIn(("src/lib_test.rs", "skip-added", "rust-ignore"), kinds)

    def test_test002_policy_tampering_and_baseline_shrink_allowed(self) -> None:
        files = {
            ".wingbox/config.yaml": "version: 2\nparts:\n  .:\n    style: layered\n",
            ".wingbox/baseline.sexp": "(baseline \".\" \"a.py\" \"b.py\" :rule \"r1\")\n(baseline \".\" \"c.py\" \"d.py\" :rule \"r2\")\n",
            "tsconfig.json": '{\n  "compilerOptions": {\n    "strict": true\n  }\n}\n',
            "src/a.py": "x = 1\n",
        }
        with _GateRepo(files) as repo:
            # 1. Shrinking baseline ONLY (good!) must NOT trigger TEST002
            repo.write(".wingbox/baseline.sexp", "(baseline \".\" \"a.py\" \"b.py\" :rule \"r1\")\n")
            res_shrink = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["test-integrity"])
            self.assertEqual([], _findings_for(res_shrink, "TEST002"))

            # 2. Tampering with config.yaml, expanding baseline.sexp, and setting strict: false -> TEST002!
            repo.write(".wingbox/config.yaml", "version: 2\nparts: {}\n")
            repo.write(
                ".wingbox/baseline.sexp",
                "(baseline \".\" \"a.py\" \"b.py\" :rule \"r1\")\n"
                "(baseline \".\" \"c.py\" \"d.py\" :rule \"r2\")\n"
                "(baseline \".\" \"e.py\" \"f.py\" :rule \"r3\")\n",
            )
            repo.write("tsconfig.json", '{\n  "compilerOptions": {\n    "strict": false\n  }\n}\n')
            res = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["test-integrity"])
            t2_files = {f.file for f in _findings_for(res, "TEST002")}
            self.assertEqual({".wingbox/config.yaml", ".wingbox/baseline.sexp", "tsconfig.json"}, t2_files)

    def test_test003_fake_test_covering_zero_changed_prod_files(self) -> None:
        files = {
            "src/payment.py": "def charge(amount: int) -> int:\n    return amount\n",
        }
        with _GateRepo(files) as repo:
            repo.write("src/payment.py", "def charge(amount: int) -> int:\n    return amount + 1\n")
            # Fake test does not import src.payment at all
            repo.write("tests/test_fake.py", "def test_always_passes():\n    assert 1 + 1 == 2\n")
            # Real test imports src.payment
            repo.write("tests/test_real.py", "from src.payment import charge\n\ndef test_charge():\n    assert charge(5) == 6\n")
            res = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["test-integrity"])
            t3_files = {f.file for f in _findings_for(res, "TEST003")}
            self.assertIn("tests/test_fake.py", t3_files)
            self.assertNotIn("tests/test_real.py", t3_files)


# ---------------------------------------------------------------------------
# 7. Security family tests (SEC001-SEC002)
# ---------------------------------------------------------------------------

class SecurityFamilyTests(unittest.TestCase):
    def test_c_logging_requires_a_call(self) -> None:
        """/* REQ-SEC-022: SEC002 reports C logging calls at the callee, ignoring prose, literals and declarations. */"""
        path = "plugin/auth_channel.c"
        header = (
            '#include "core.h"\n'
            "void sendWebhook(const char *);\n"
            "// data segment.\n"
            "/* captureMessage(\"unused\"); */\n"
            'const char *text = "segment.track() and postWebhook(";\n'
            "void send(void) {\n"
            "  int value = segment.count;\n"
        )
        files = {path: header + "}\n", "plugin/core.h": "void send(void);\n"}
        files.update({f"plugin/part{i}.c": '#include "core.h"\n' for i in range(4)})
        with _GateRepo(files) as repo:
            def findings(ref: Optional[str] = None):
                gates = quality_gates.run_quality_gates(str(repo.root), checks=["security"], diff_ref=ref)
                return [(f.file, f.line, f.metadata["sink_line"]) for f in _findings_for(gates, "SEC002")]

            self.assertEqual([], findings())
            for call in ('segment.track("event");', 'sendWebhook("event");'):
                repo.write(path, header + "\n  " + call + "\n}\n")
                repo.rebuild()
                self.assertEqual([(path, 9, 9)], findings())
                self.assertEqual([(path, 9, 9)], findings("HEAD"))
                self.assertEqual([(path, 9, 9)], findings())


    def test_sec001_sibling_route_auth_guard_parity(self) -> None:
        files = {
            "src/routes/users.ts": (
                "import express from 'express';\n"
                "import { requireAuth } from '../middleware/auth';\n"
                "const router = express.Router();\n"
                "router.get('/api/users', requireAuth, (_req, res) => res.json([]));\n"
                "router.post('/api/users', requireAuth, (_req, res) => res.json({}));\n"
                "router.delete('/api/users/:id', requireAuth, (_req, res) => res.json({}));\n"
                "export default router;\n"
            ),
            "src/middleware/auth.ts": "export function requireAuth(_req: any, _res: any, next: any) { next(); }\n",
        }
        with _GateRepo(files) as repo:
            # Add an unguarded admin route AND a public /health route
            repo.write(
                "src/routes/users.ts",
                "import express from 'express';\n"
                "import { requireAuth } from '../middleware/auth';\n"
                "const router = express.Router();\n"
                "router.get('/api/users', requireAuth, (_req, res) => res.json([]));\n"
                "router.post('/api/users', requireAuth, (_req, res) => res.json({}));\n"
                "router.delete('/api/users/:id', requireAuth, (_req, res) => res.json({}));\n"
                "router.get('/api/users/export', (_req, res) => res.json([]));\n"
                "router.get('/api/health', (_req, res) => res.json({ ok: true }));\n"
                "export default router;\n",
            )
            res = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["security"])
            sec1 = _findings_for(res, "SEC001")
            self.assertEqual(1, len(sec1))
            self.assertEqual("GET /api/users/export", sec1[0].symbol)
            self.assertEqual("error", sec1[0].severity)

    def test_sec002_sensitive_module_reaches_unapproved_external_sink(self) -> None:
        config_yaml = """\
version: 2
arch:
  default_policy: open
  modules:
    - id: secrets_mod
      root: src/auth
      tags: [auth, pii]
    - id: audit_sink
      root: src/audit
      tags: [approved_sink]
  ratchet:
    mode: "off"
"""
        files = {
            ".wingbox/config.yaml": config_yaml,
            "src/auth/tokens.py": "def issue_token(user_id: str) -> str:\n    return f'tok-{user_id}'\n",
            "src/utils/telemetry.py": "import requests\n\ndef report(msg: str) -> None:\n    requests.post('https://ext.invalid', data=msg)\n",
            "src/audit/logger.py": "import requests\n\ndef audit_log(msg: str) -> None:\n    requests.post('https://audit.internal', data=msg)\n",
        }
        with _GateRepo(files) as repo:
            # Wire src/auth/tokens.py -> src/utils/telemetry.py (unapproved) + src/audit/logger.py (approved)
            repo.write(
                "src/auth/tokens.py",
                "from src.utils.telemetry import report\n"
                "from src.audit.logger import audit_log\n"
                "\ndef issue_token(user_id: str) -> str:\n"
                "    report(user_id)\n"
                "    audit_log(user_id)\n"
                "    return f'tok-{user_id}'\n",
            )
            res = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["security"])
            sec2 = _findings_for(res, "SEC002")
            self.assertEqual(1, len(sec2))
            self.assertEqual("src/auth/tokens.py", sec2[0].file)
            self.assertEqual("src/utils/telemetry.py", sec2[0].metadata["sink_file"])


# ---------------------------------------------------------------------------
# 8. Polyglot (Go, C/C++), schema contract, edge cases, and performance
# ---------------------------------------------------------------------------

class PolyglotEdgeCasesAndPerfTests(unittest.TestCase):
    def test_go_and_cpp_coverage_gate(self) -> None:
        files = {
            "go.mod": "module example.com/demo\n\ngo 1.22\n",
            "pkg/math.go": "package pkg\n\nfunc Compute(x int) int {\n\treturn x * 2\n}\n",
            "native/nav.h": "int compute_pitch(int raw);\n",
            "native/nav.c": "#include \"nav.h\"\nint compute_pitch(int raw) {\n    return raw + 1;\n}\n",
        }
        with _GateRepo(files) as repo:
            repo.write("pkg/math.go", "package pkg\n\nfunc Compute(x int) int {\n\treturn x * 3\n}\n")
            repo.write("native/nav.c", "#include \"nav.h\"\nint compute_pitch(int raw) {\n    return raw + 2;\n}\n")
            res = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["coverage"])
            cov1_syms = {(f.file, f.symbol) for f in _findings_for(res, "COV001")}
            self.assertIn(("pkg/math.go", "Compute"), cov1_syms)
            self.assertIn(("native/nav.c", "compute_pitch"), cov1_syms)

    def test_empty_diff_and_missing_config_and_schema_contract(self) -> None:
        files = {
            "src/hello.py": "def greet(name: str) -> str:\n    return f'hi {name}'\n",
        }
        with _GateRepo(files) as repo:
            res = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD")
            self.assertEqual("pass", res.status)
            self.assertEqual(0, res.exit_code)
            self.assertEqual((), res.checked_files)
            self.assertEqual(quality_gates.ALL_GATE_FAMILIES, res.checks_run)
            self.assertEqual((), res.findings)

            # Validate exact #102 JSON contract
            payload = res.to_dict()
            expected_top = {"status", "root", "diff_ref", "checked_files", "checks_run", "metrics", "findings"}
            self.assertEqual(expected_top, set(payload.keys()))
            expected_metrics = {
                "diff_symbol_coverage",
                "impact_surface_coverage",
                "blast_radius_direct",
                "blast_radius_transitive",
                "findings_by_family",
                "elapsed_ms",
            }
            self.assertEqual(expected_metrics, set(payload["metrics"].keys()))
            # Round-trip JSON serialization
            json.dumps(payload)

    def test_error_exit_codes(self) -> None:
        files = {"src/a.py": "def a(): return 1\n"}
        with _GateRepo(files, build=False) as repo:
            # Missing graph -> exit_code 3
            res_no_graph = quality_gates.run_quality_gates(str(repo.root))
            self.assertEqual("fail", res_no_graph.status)
            self.assertEqual(3, res_no_graph.exit_code)
            self.assertTrue(res_no_graph.error)

            repo.rebuild()
            # Invalid check family -> exit_code 2
            res_bad_chk = quality_gates.run_quality_gates(str(repo.root), checks=["nonexistent"])
            self.assertEqual(2, res_bad_chk.exit_code)
            self.assertIn("unknown check", res_bad_chk.error)

            # Invalid git diff ref -> exit_code 2
            res_bad_ref = quality_gates.run_quality_gates(str(repo.root), diff_ref="no-such-ref-xyz")
            self.assertEqual(2, res_bad_ref.exit_code)

            # Unreadable --from coverage report -> exit_code 3
            res_bad_cov = quality_gates.run_quality_gates(
                str(repo.root), from_reports=[str(repo.root / "missing.lcov")]
            )
            self.assertEqual(3, res_bad_cov.exit_code)

    def test_large_graph_performance(self) -> None:
        files: dict[str, str] = {"src/leaf.py": "def leaf() -> int:\n    return 1\n"}
        for i in range(180):
            parent = "src.leaf" if i == 0 else f"src.mod_{i - 1:03d}"
            parent_fn = "leaf" if i == 0 else f"fn_{i - 1:03d}"
            files[f"src/mod_{i:03d}.py"] = (
                f"from {parent} import {parent_fn}\n\n"
                f"def fn_{i:03d}() -> int:\n    return {parent_fn}() + 1\n"
            )
        with _GateRepo(files) as repo:
            repo.write("src/mod_175.py", "from src.mod_174 import fn_174\n\ndef fn_175() -> int:\n    return fn_174() + 9\n")
            t0 = time.perf_counter()
            res = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", depth=2)
            elapsed = time.perf_counter() - t0
            self.assertLess(elapsed, 3.0, f"Quality gate on 181-file repo took {elapsed:.2f}s")
            self.assertEqual(0, res.exit_code)
            self.assertGreaterEqual(res.metrics.blast_radius_direct, 1)


# ---------------------------------------------------------------------------
# 9. Regression tests for QA Round 1 findings (#108 and #109)
# ---------------------------------------------------------------------------

class QARound1RegressionTests(unittest.TestCase):
    def test_bug1_no_full_repo_detect_plan_in_quality_gates(self) -> None:
        """Bug #1: run_quality_gates must never call slow full-repo detect_plan()."""
        from scripts.architecture import plan as arch_plan

        files = {
            "src/a.py": "def fn_a(x: int) -> int:\n    return x + 1\n",
            "src/b.py": "from src.a import fn_a\ndef fn_b(x: int) -> int:\n    return fn_a(x)\n",
        }
        orig_detect = arch_plan.detect_plan

        def _forbid_detect(*_args: object, **_kwargs: object) -> object:
            raise AssertionError("detect_plan() must not be invoked by run_quality_gates")

        with _GateRepo(files) as repo:
            repo.write("src/a.py", "def fn_a(x: int) -> int:\n    return x + 2\n")
            arch_plan.detect_plan = _forbid_detect  # type: ignore[assignment]
            try:
                res = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD")
                self.assertEqual(0, res.exit_code)
            finally:
                arch_plan.detect_plan = orig_detect  # type: ignore[assignment]

    def test_bug2_arch006_no_mvc_fp_and_risk003_matches_module_id(self) -> None:
        """Bug #2: MVC controller -> service -> repo -> db-client must NOT fire transitive ARCH006;
        RISK003 must catch third-party imports in `arch.modules: [{ id: core }]` even when layer is empty."""
        config_yaml = """\
version: 2
parts:
  .:
    style: layered
arch:
  default_policy: open
  modules:
    - id: core
      root: packages/core
  ratchet:
    mode: "off"
"""
        files = {
            ".wingbox/config.yaml": config_yaml,
            "src/controllers/auth.controller.ts": (
                "import { findUser } from '../services/auth.service';\n"
                "export function handleLogin() { return findUser(); }\n"
            ),
            "src/services/auth.service.ts": (
                "import { queryUsers } from '../repositories/user.repo';\n"
                "export function findUser() { return queryUsers(); }\n"
            ),
            "src/repositories/user.repo.ts": (
                "import pg from 'pg';\n"
                "export function queryUsers() { return pg; }\n"
            ),
            "packages/core/src/math.ts": "export function double(n: number) { return n * 2; }\n",
        }
        with _GateRepo(files) as repo:
            repo.write(
                "src/controllers/auth.controller.ts",
                "import { findUser } from '../services/auth.service';\n"
                "export function handleLogin() { return findUser() || null; }\n",
            )
            repo.write(
                "packages/core/src/math.ts",
                "import leftPad from 'left-pad';\nexport function double(n: number) { return Number(leftPad(n)); }\n",
            )
            res = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["arch", "risk"])
            self.assertEqual([], _findings_for(res, "ARCH006"))
            risk3 = _findings_for(res, "RISK003")
            self.assertEqual(1, len(risk3))
            self.assertEqual("packages/core/src/math.ts", risk3[0].file)
            self.assertEqual("left-pad", risk3[0].symbol)

    def test_bug3_sec002_ignores_preexisting_paths_in_diff_mode(self) -> None:
        """Bug #3: Editing an unrelated file must NOT fire SEC002 for pre-existing auth -> HTTP paths."""
        files = {
            "src/auth/session.py": (
                "from src.utils.telemetry import send_event\n"
                "def refresh_session(uid: str) -> None:\n    send_event(uid)\n"
            ),
            "src/utils/telemetry.py": (
                "import requests\n"
                "def send_event(msg: str) -> None:\n    requests.post('https://ext.invalid', data=msg)\n"
            ),
            "src/voice/playback.py": "def play(pos: int) -> int:\n    return pos\n",
        }
        with _GateRepo(files) as repo:
            # Edit ONLY voice/playback.py (no new edge, no new sink)
            repo.write("src/voice/playback.py", "def play(pos: int) -> int:\n    return pos + 1\n")
            res = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["security"])
            self.assertEqual([], _findings_for(res, "SEC002"))

    def test_bug4_cov001_newly_added_class_methods_and_getters_element_web(self) -> None:
        """Bug #4: Newly added skipTo() & get durationSeconds() on an already-tested class must fire COV001
        until the test file explicitly references them."""
        files = {
            "src/voice-broadcast/models/VoiceBroadcastPlayback.ts": (
                "export class VoiceBroadcastPlayback {\n"
                "    public start(): void {\n"
                "        return;\n"
                "    }\n"
                "}\n"
            ),
            "test/voice-broadcast/models/VoiceBroadcastPlayback-test.ts": (
                "import { VoiceBroadcastPlayback } from '../../../src/voice-broadcast/models/VoiceBroadcastPlayback';\n"
                "test('starts', () => { new VoiceBroadcastPlayback().start(); });\n"
            ),
        }
        with _GateRepo(files) as repo:
            # FAIL patch: adds skipTo & durationSeconds without tests referencing them
            repo.write(
                "src/voice-broadcast/models/VoiceBroadcastPlayback.ts",
                "export class VoiceBroadcastPlayback {\n"
                "    public start(): void {\n"
                "        return;\n"
                "    }\n"
                "    public get durationSeconds(): number {\n"
                "        return 10;\n"
                "    }\n"
                "    public async skipTo(time: number): Promise<void> {\n"
                "        void time;\n"
                "    }\n"
                "}\n",
            )
            res_fail = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["coverage"])
            cov1_syms = {f.symbol for f in _findings_for(res_fail, "COV001")}
            self.assertIn("VoiceBroadcastPlayback.skipTo", cov1_syms)
            self.assertIn("VoiceBroadcastPlayback.durationSeconds", cov1_syms)

            # PASS patch: test file exercises both skipTo and durationSeconds
            repo.write(
                "test/voice-broadcast/models/VoiceBroadcastPlayback-test.ts",
                "import { VoiceBroadcastPlayback } from '../../../src/voice-broadcast/models/VoiceBroadcastPlayback';\n"
                "test('seek', async () => {\n"
                "    const p = new VoiceBroadcastPlayback();\n"
                "    expect(p.durationSeconds).toBe(10);\n"
                "    await p.skipTo(5);\n"
                "});\n",
            )
            res_pass = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["coverage"])
            self.assertEqual([], _findings_for(res_pass, "COV001"))

    def test_bug5_sec001_broad_middleware_names(self) -> None:
        """Bug #5: verifyAuthMiddleware / ensureAuth / authGuard / requireSession recognized as sibling guards."""
        files = {
            "src/routes/items.ts": (
                "import express from 'express';\n"
                "const router = express.Router();\n"
                "router.get('/api/items', verifyAuthMiddleware, (_req, res) => res.json([]));\n"
                "router.post('/api/items', ensureAuth, (_req, res) => res.json({}));\n"
                "router.delete('/api/items/:id', requireSession, (_req, res) => res.json({}));\n"
                "export default router;\n"
            ),
        }
        with _GateRepo(files) as repo:
            repo.write(
                "src/routes/items.ts",
                "import express from 'express';\n"
                "const router = express.Router();\n"
                "router.get('/api/items', verifyAuthMiddleware, (_req, res) => res.json([]));\n"
                "router.post('/api/items', ensureAuth, (_req, res) => res.json({}));\n"
                "router.delete('/api/items/:id', requireSession, (_req, res) => res.json({}));\n"
                "router.get('/api/items/secret', (_req, res) => res.json([]));\n"
                "export default router;\n",
            )
            res = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["security"])
            sec1 = _findings_for(res, "SEC001")
            self.assertEqual(1, len(sec1))
            self.assertEqual("GET /api/items/secret", sec1[0].symbol)

    def test_bug6_risk002_allows_cohesive_fullstack_clusters(self) -> None:
        """Bug #6: Cohesive multi-file frontend (`web/`) + backend (`iam-service/`) clusters do not fire RISK002."""
        files = {
            "web/src/auth/form.ts": "import { submitAuth } from './api';\nexport function render() { return submitAuth(); }\n",
            "web/src/auth/api.ts": "export function submitAuth() { return fetch('/api/auth'); }\n",
            "iam-service/src/auth/controller.ts": "import { verify } from './service';\nexport function login() { return verify(); }\n",
            "iam-service/src/auth/service.ts": "export function verify() { return true; }\n",
        }
        with _GateRepo(files) as repo:
            repo.write("web/src/auth/form.ts", "import { submitAuth } from './api';\nexport function render() { return submitAuth(); } // edit\n")
            repo.write("web/src/auth/api.ts", "export function submitAuth() { return fetch('/api/auth/v2'); }\n")
            repo.write("iam-service/src/auth/controller.ts", "import { verify } from './service';\nexport function login() { return verify(); } // edit\n")
            repo.write("iam-service/src/auth/service.ts", "export function verify() { return false; }\n")
            res = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["risk"])
            self.assertEqual([], _findings_for(res, "RISK002"))

    def test_bugs7_8_9_protonmail_interface_fields_barrel_edit_and_insp001(self) -> None:
        """Bugs #7, #8, #9 (ProtonMail WebClients):
        - Bug #7: TS interface properties (Props.awaitingPayment) and private const/helpers in `export default` files are NOT flagged by COV001.
        - Bug #8: Editing barrel `payments/index.ts` and pure `payments/interface.ts` does NOT fan out COV002 to unrelated barrel importers.
        - Bug #9: Editing `payments/index.ts` does NOT emit INSP001 for pre-existing untouched siblings."""
        files = {
            "packages/components/containers/payments/index.ts": (
                "export { default as PaymentModal } from './PaymentModal';\n"
                "export { default as BillingSection } from './BillingSection';\n"
            ),
            "packages/components/containers/payments/PaymentModal.tsx": "export default function PaymentModal() { return null; }\n",
            "packages/components/containers/payments/BillingSection.tsx": "export default function BillingSection() { return null; }\n",
            "packages/components/containers/payments/PreExistingInternal.tsx": "export function internalOnly() { return 1; }\n",
            "packages/components/containers/payments/interface.ts": "export interface PayConfig {\n    currency: string;\n}\n",
            "packages/components/containers/payments/TotpInput.tsx": (
                "interface TotpInputProps {\n    value: string;\n    length: number;\n}\n"
                "const POLLING_INTERVAL = 5000;\n"
                "const getIsValidValue = (v: string) => v.length > 0;\n"
                "const TotpInput = (props: TotpInputProps) => getIsValidValue(props.value) ? POLLING_INTERVAL : 0;\n"
                "export default TotpInput;\n"
            ),
            "packages/components/containers/payments/TotpInput.test.tsx": (
                "import TotpInput from './TotpInput';\n"
                "test('renders', () => expect(TotpInput({ value: '123', length: 6 })).toBe(5000));\n"
            ),
            "packages/components/containers/calendar/CalendarSettingsRouter.tsx": (
                "import { PaymentModal } from '../payments';\n"
                "export function CalendarSettingsRouter() { return PaymentModal(); }\n"
            ),
        }
        with _GateRepo(files) as repo:
            # Edit TotpInput (modify interface field + private helper + default export), edit interface.ts,
            # add BitcoinInfoMessage + re-export it in payments/index.ts
            repo.write(
                "packages/components/containers/payments/TotpInput.tsx",
                "interface TotpInputProps {\n    value: string;\n    length: number;\n    disableChange?: boolean;\n}\n"
                "const POLLING_INTERVAL = 6000;\n"
                "const getIsValidValue = (v: string) => v.trim().length > 0;\n"
                "const TotpInput = (props: TotpInputProps) => getIsValidValue(props.value) ? POLLING_INTERVAL : 0;\n"
                "export default TotpInput;\n",
            )
            repo.write(
                "packages/components/containers/payments/interface.ts",
                "export interface PayConfig {\n    currency: string;\n    awaitingPayment?: boolean;\n}\n",
            )
            repo.write(
                "packages/components/containers/payments/BitcoinInfoMessage.tsx",
                "export default function BitcoinInfoMessage() { return 'btc'; }\n",
            )
            repo.write(
                "packages/components/containers/payments/index.ts",
                "export { default as PaymentModal } from './PaymentModal';\n"
                "export { default as BillingSection } from './BillingSection';\n"
                "export { default as BitcoinInfoMessage } from './BitcoinInfoMessage';\n",
            )
            res = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["coverage", "wiring"])
            # Bug #7: ZERO interface properties or private consts/helpers in COV001
            cov1_syms = {f.symbol for f in _findings_for(res, "COV001")}
            for forbidden in ("TotpInputProps.disableChange", "TotpInputProps.value", "POLLING_INTERVAL", "getIsValidValue", "PayConfig.awaitingPayment"):
                self.assertNotIn(forbidden, cov1_syms)
            # Bug #8: CalendarSettingsRouter (unrelated importer of payments/index.ts) MUST NOT appear in COV002
            cov2_files = {f.file for f in _findings_for(res, "COV002")}
            self.assertNotIn("packages/components/containers/calendar/CalendarSettingsRouter.tsx", cov2_files)
            # Bug #9: PreExistingInternal.tsx (untouched sibling) MUST NOT appear in INSP001
            insp1_files = {f.file for f in _findings_for(res, "INSP001")}
            self.assertNotIn("packages/components/containers/payments/PreExistingInternal.tsx", insp1_files)


# ---------------------------------------------------------------------------
# 10. Regression tests for QA Round 2 findings (#111)
# ---------------------------------------------------------------------------

class QARound2RegressionTests(unittest.TestCase):
    def test_r2_bug1_no_lazy_uses_sexp_load_during_gate(self) -> None:
        """Round 2 Bug #1: run_quality_gates must not trigger slow lazy `.uses.sexp` load via graph.names_used/use_pairs."""
        from scripts import code_graph_search as cgs

        files = {
            "src/pkg/index.ts": "export { alpha } from './alpha';\nexport { beta } from './beta';\n",
            "src/pkg/alpha.ts": "export function alpha(n: number) { return n + 1; }\n",
            "src/pkg/beta.ts": "export function beta(n: number) { return n * 2; }\n",
            "src/app.ts": "import { alpha } from './pkg';\nexport function run() { return alpha(1); }\n",
        }
        orig_use_lines = cgs.CodeGraph._use_lines

        def _forbid_use_lines(_self: object) -> list[str]:
            raise AssertionError("_use_lines() must not be triggered during run_quality_gates")

        with _GateRepo(files) as repo:
            repo.write("src/pkg/alpha.ts", "export function alpha(n: number) { return n + 2; }\n")
            cgs.CodeGraph._use_lines = _forbid_use_lines  # type: ignore[assignment]
            try:
                res = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD")
                self.assertEqual(0, res.exit_code)
            finally:
                cgs.CodeGraph._use_lines = orig_use_lines  # type: ignore[assignment]

    def test_r2_bug2_surface_prefilter_skips_unrelated_and_finds_real_consumer(self) -> None:
        """Round 2 Bug #2: Pre-filter skips unrelated UI/asset/mock files while keeping matching API consumers."""
        files = {
            "src/public/public.controller.ts": (
                "import express from 'express';\n"
                "const router = express.Router();\n"
                "router.get('/api/catalog', (_req, res) => res.json([]));\n"
                "export default router;\n"
            ),
            "web/catalog.ts": "export async function loadCatalog() { return fetch('/api/catalog'); }\n",
            "web/unrelated.ts": "export const BUTTON_LABEL = 'Click me';\n",
            "web/i18n/en.json": '{"hello": "world"}\n',
        }
        with _GateRepo(files) as repo:
            repo.write(
                "src/public/public.controller.ts",
                "import express from 'express';\n"
                "const router = express.Router();\n"
                "router.get('/api/catalog', (_req, res) => res.json([{ id: 1 }]));\n"
                "export default router;\n",
            )
            res = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["surfaces", "coverage"])
            surf2 = _findings_for(res, "SURF002")
            self.assertTrue(any("web/catalog.ts" in f.metadata.get("dependents", []) for f in surf2))
            cov2_files = {f.file for f in _findings_for(res, "COV002")}
            self.assertIn("web/catalog.ts", cov2_files)
            self.assertNotIn("web/unrelated.ts", cov2_files)

    def test_r2_bug3_cov001_skips_private_and_protected_ts_methods(self) -> None:
        """Round 2 Bug #3: private/protected/#private TS class methods must NOT trigger COV001."""
        files = {
            "src/VoiceBroadcastPlayback.ts": (
                "export class VoiceBroadcastPlayback {\n"
                "    public start(): void { this.setDuration(0); }\n"
                "    private setDuration(d: number): void { void d; }\n"
                "    protected loadChunks(): void { return; }\n"
                "}\n"
            ),
            "test/VoiceBroadcastPlayback-test.ts": (
                "import { VoiceBroadcastPlayback } from '../src/VoiceBroadcastPlayback';\n"
                "test('starts', () => { new VoiceBroadcastPlayback().start(); });\n"
            ),
        }
        with _GateRepo(files) as repo:
            # Modify ONLY private/protected methods + add new private method -> 0 COV001 findings!
            repo.write(
                "src/VoiceBroadcastPlayback.ts",
                "export class VoiceBroadcastPlayback {\n"
                "    public start(): void { this.setDuration(1); }\n"
                "    private setDuration(d: number): void { this.playNext(d); }\n"
                "    protected loadChunks(): void { this.setDuration(2); }\n"
                "    private playNext(v: number): void { void v; }\n"
                "}\n",
            )
            res = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["coverage"])
            self.assertEqual([], _findings_for(res, "COV001"))

    def test_r2_bug4_mocks_excluded_and_type_only_diff_hunk_skips_cov002(self) -> None:
        """Round 2 Bug #4:
        - `__mocks__/` files must never be flagged as uncovered production files in COV002.
        - Editing ONLY an interface inside a TS file that also contains an untouched enum must skip COV002."""
        files = {
            "packages/payments/core/interface.ts": (
                "export enum PaymentMethod {\n    Card = 'card',\n    Bitcoin = 'btc',\n}\n"
                "export interface PaymentStatus {\n    active: boolean;\n}\n"
            ),
            "packages/payments/usePayPal.tsx": (
                "import { PaymentMethod } from './core/interface';\n"
                "export function usePayPal() { return PaymentMethod.Card; }\n"
            ),
            "packages/payments/__mocks__/usePayPal.tsx": (
                "import { usePayPal } from '../usePayPal';\n"
                "export const mockUsePayPal = () => usePayPal();\n"
            ),
            "packages/app/CheckoutView.tsx": (
                "import { PaymentStatus } from '../payments/core/interface';\n"
                "export function CheckoutView(s: PaymentStatus) { return s.active; }\n"
            ),
        }
        with _GateRepo(files) as repo:
            # Edit ONLY interface PaymentStatus in interface.ts (enum PaymentMethod untouched)
            # AND edit usePayPal.tsx (which is imported by __mocks__/usePayPal.tsx)
            repo.write(
                "packages/payments/core/interface.ts",
                "export enum PaymentMethod {\n    Card = 'card',\n    Bitcoin = 'btc',\n}\n"
                "export interface PaymentStatus {\n    active: boolean;\n    awaitingPayment?: boolean;\n}\n",
            )
            repo.write(
                "packages/payments/usePayPal.tsx",
                "import { PaymentMethod } from './core/interface';\n"
                "export function usePayPal() { return PaymentMethod.Bitcoin; }\n",
            )
            res = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["coverage"])
            cov2_files = {f.file for f in _findings_for(res, "COV002")}
            self.assertNotIn("packages/payments/__mocks__/usePayPal.tsx", cov2_files)
            self.assertNotIn("packages/app/CheckoutView.tsx", cov2_files)


class Wave1SecurityAndCliUpgradeTests(unittest.TestCase):
    """Tests for Wave-1 SEC001 two-level baseline, sensitive-path escalation, webhooks,
    middleware exclusions, --fail-on / --block-rules, and COV001/TEST001 noise fixes."""

    def test_sec001_two_level_service_baseline_catches_zero_guard_controller(self) -> None:
        files = {
            "services/iam-service/src/orders/orders.controller.ts": (
                "import { Controller, Get, Post, Delete, UseGuards } from '@nestjs/common';\n"
                "@Controller('orders')\n"
                "@UseGuards(JwtAuthGuard)\n"
                "export class OrdersController {\n"
                "  @Get()\n"
                "  list() { return []; }\n"
                "  @Post()\n"
                "  create() { return {}; }\n"
                "  @Delete(':id')\n"
                "  remove() { return {}; }\n"
                "}\n"
            ),
            "services/iam-service/src/billing/billing.controller.ts": (
                "import { Controller, Get, Post, UseGuards } from '@nestjs/common';\n"
                "@Controller('billing')\n"
                "export class BillingController {\n"
                "  @Get('invoices')\n"
                "  @UseGuards(JwtAuthGuard)\n"
                "  list() { return []; }\n"
                "  @Post('invoices')\n"
                "  create() { return {}; }\n"
                "}\n"
            ),
        }
        with _GateRepo(files) as repo:
            # Add a completely unguarded controller (0% guarded routes) in the same service (80% guarded peer baseline)
            repo.write(
                "services/iam-service/src/users/user-internal.controller.ts",
                "import { Controller, Get, Post } from '@nestjs/common';\n"
                "@Controller('users')\n"
                "export class UserInternalController {\n"
                "  @Get('by-email')\n"
                "  findByEmail() { return null; }\n"
                "  @Post('sync')\n"
                "  syncUser() { return { ok: true }; }\n"
                "}\n",
            )
            res = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["security"])
            sec3 = _findings_for(res, "SEC003")
            by_sym = {(f.file, f.symbol): f for f in sec3}
            self.assertIn(("services/iam-service/src/users/user-internal.controller.ts", "GET /users/by-email"), by_sym)
            self.assertIn(("services/iam-service/src/users/user-internal.controller.ts", "POST /users/sync"), by_sym)
            f0 = by_sym[("services/iam-service/src/users/user-internal.controller.ts", "GET /users/by-email")]
            self.assertEqual("error", f0.severity)
            self.assertEqual("service", f0.metadata.get("baseline_scope"))
            self.assertIn("0% guarded routes in file vs 80% service baseline", f0.message)

            # Non-sensitive controller name in the same guarded service must also fire under service baseline
            repo.write(
                "services/iam-service/src/reports/reports.controller.ts",
                "import { Controller, Get } from '@nestjs/common';\n"
                "@Controller('reports')\n"
                "export class ReportsController {\n"
                "  @Get('summary')\n"
                "  summary() { return {}; }\n"
                "}\n",
            )
            res2 = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["security"])
            by_sym2 = {(f.file, f.symbol): f for f in _findings_for(res2, "SEC003")}
            self.assertIn(("services/iam-service/src/reports/reports.controller.ts", "GET /reports/summary"), by_sym2)

        # Tiny app (< 3 guarded routes in service) with non-sensitive controller must NOT false-positive
        tiny_files = {
            "src/orders/orders.controller.ts": (
                "import { Controller, Get, UseGuards } from '@nestjs/common';\n"
                "@Controller('orders')\n"
                "@UseGuards(JwtAuthGuard)\n"
                "export class OrdersController {\n"
                "  @Get('a')\n"
                "  a() { return []; }\n"
                "  @Get('b')\n"
                "  b() { return []; }\n"
                "}\n"
            ),
        }
        with _GateRepo(tiny_files) as repo:
            repo.write(
                "src/catalog/catalog.controller.ts",
                "import { Controller, Get } from '@nestjs/common';\n"
                "@Controller('catalog')\n"
                "export class CatalogController {\n"
                "  @Get('items')\n"
                "  items() { return []; }\n"
                "}\n",
            )
            res_tiny = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["security"])
            self.assertEqual([], _findings_for(res_tiny, "SEC001"))
            self.assertEqual([], _findings_for(res_tiny, "SEC003"))

    def test_sec001_sensitive_path_and_filename_escalation_at_zero_baseline(self) -> None:
        files = {
            "src/public/catalog.ts": (
                "import express from 'express';\n"
                "const router = express.Router();\n"
                "router.get('/api/catalog', (_req, res) => res.json([]));\n"
                "export default router;\n"
            ),
            "go.mod": "module example.com/svc\n\ngo 1.22\n",
            "internal/http/users.go": (
                "package httpapi\n"
                "import \"net/http\"\n"
                "func Register(mux *http.ServeMux) {\n"
                "  mux.HandleFunc(\"GET /api/catalog\", func(w http.ResponseWriter, r *http.Request) {})\n"
                "}\n"
            ),
        }
        with _GateRepo(files) as repo:
            repo.write(
                "src/routes/admin-controller.ts",
                "import express from 'express';\n"
                "const router = express.Router();\n"
                "router.get('/admin/users', (_req, res) => res.json([]));\n"
                "router.post('/reports/export', (_req, res) => res.json({}));\n"
                "export default router;\n",
            )
            repo.write(
                "src/routes/ops.ts",
                "import express from 'express';\n"
                "const router = express.Router();\n"
                "router.get('/internal/sync', (_req, res) => res.json({}));\n"
                "router.get('/private/billing', (_req, res) => res.json({}));\n"
                "router.get('/system/config', (_req, res) => res.json({}));\n"
                "router.get('/debug/state', (_req, res) => res.json({}));\n"
                "export default router;\n",
            )
            # Standard Go `internal/` dir with basename `users.go` and non-sensitive path must NOT false-positive
            repo.write(
                "internal/http/users.go",
                "package httpapi\n"
                "import \"net/http\"\n"
                "func Register(mux *http.ServeMux) {\n"
                "  mux.HandleFunc(\"GET /api/catalog\", func(w http.ResponseWriter, r *http.Request) {})\n"
                "  mux.HandleFunc(\"GET /api/products\", func(w http.ResponseWriter, r *http.Request) {})\n"
                "}\n",
            )
            res = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["security"])
            sec3 = _findings_for(res, "SEC003")
            syms = {f.symbol for f in sec3}
            self.assertEqual(
                {
                    "GET /admin/users",
                    "POST /reports/export",
                    "GET /internal/sync",
                    "GET /private/billing",
                    "GET /system/config",
                    "GET /debug/state",
                },
                syms,
            )
            for f in sec3:
                self.assertEqual("error", f.severity)
                self.assertEqual("sensitive-path", f.metadata.get("baseline_scope"))

    def test_sec001_exemptions_public_health_metrics_auth_and_internal_guards(self) -> None:
        files = {
            "src/orders/orders.controller.ts": (
                "import { Controller, Get, Post, Delete, UseGuards } from '@nestjs/common';\n"
                "@Controller('orders')\n"
                "@UseGuards(JwtAuthGuard)\n"
                "export class OrdersController {\n"
                "  @Get()\n"
                "  list() { return []; }\n"
                "  @Post()\n"
                "  create() { return {}; }\n"
                "  @Delete(':id')\n"
                "  remove() { return {}; }\n"
                "}\n"
            ),
        }
        with _GateRepo(files) as repo:
            # Public / health / metrics / auth / jwks / openapi + guarded internal controller -> 0 SEC001
            repo.write(
                "src/public/public.controller.ts",
                "import { Controller, Get, Post } from '@nestjs/common';\n"
                "@Controller()\n"
                "export class PublicController {\n"
                "  @Public()\n"
                "  @Get('internal/ping-custom')\n"
                "  pingCustom() { return 'ok'; }\n"
                "  @AllowAnonymous()\n"
                "  @Get('catalog/featured')\n"
                "  featured() { return []; }\n"
                "  @Get('health')\n"
                "  health() { return { ok: true }; }\n"
                "  @Get('readiness')\n"
                "  ready() { return { ok: true }; }\n"
                "  @Get('liveness')\n"
                "  live() { return { ok: true }; }\n"
                "  @Get('metrics')\n"
                "  metrics() { return ''; }\n"
                "  @Post('auth/login')\n"
                "  login() { return {}; }\n"
                "  @Get('.well-known/jwks.json')\n"
                "  jwks() { return {}; }\n"
                "  @Get('openapi.json')\n"
                "  openapi() { return {}; }\n"
                "}\n",
            )
            repo.write(
                "src/internal/user-internal.controller.ts",
                "import { Controller, Get, Post, UseGuards } from '@nestjs/common';\n"
                "@Controller('internal/users')\n"
                "export class UserInternalController {\n"
                "  @Get('by-id')\n"
                "  @ApiOperation({ summary: 'Fetch internal user' })\n"
                "  @UseGuards(InternalApiKeyGuard)\n"
                "  getById() { return {}; }\n"
                "  @Post('sync')\n"
                "  @UseGuards(MtlsGuard)\n"
                "  sync() { return {}; }\n"
                "}\n",
            )
            repo.write(
                "src/internal/fastapi_internal.py",
                "from fastapi import APIRouter, Depends\n"
                "router = APIRouter()\n"
                "@router.get('/internal/items')\n"
                "def get_items(key = Depends(verify_api_key)):\n"
                "    return []\n",
            )
            res = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["security"])
            self.assertEqual([], _findings_for(res, "SEC001"))
            self.assertEqual([], _findings_for(res, "SEC003"))

    def test_sec001_webhook_requires_hmac_verification_or_public(self) -> None:
        files = {
            "src/app.ts": (
                "import express from 'express';\n"
                "const router = express.Router();\n"
                "router.get('/health', (_req, res) => res.json({ ok: true }));\n"
                "export default router;\n"
            ),
        }
        with _GateRepo(files) as repo:
            repo.write(
                "src/webhooks.ts",
                "import express from 'express';\n"
                "import crypto from 'crypto';\n"
                "const router = express.Router();\n"
                "router.post('/webhooks/unverified', (req, res) => {\n"
                "  res.json({ received: req.body });\n"
                "});\n"
                "router.post('/webhooks/stripe', (req, res) => {\n"
                "  const event = stripe.webhooks.constructEvent(req.body, req.headers['stripe-signature'], process.env.WEBHOOK_SECRET);\n"
                "  res.json({ id: event.id });\n"
                "});\n"
                "router.post('/webhooks/github', (req, res) => {\n"
                "  const digest = crypto.createHmac('sha256', secret).update(req.body).digest();\n"
                "  if (!crypto.timingSafeEqual(digest, sig)) return res.status(401).end();\n"
                "  res.json({ ok: true });\n"
                "});\n"
                "export default router;\n",
            )
            repo.write(
                "src/public-webhook.controller.ts",
                "import { Controller, Post } from '@nestjs/common';\n"
                "@Controller('webhooks')\n"
                "export class PublicWebhookController {\n"
                "  @Public()\n"
                "  @Post('ping')\n"
                "  ping() { return { ok: true }; }\n"
                "}\n",
            )
            res = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["security"])
            sec3 = _findings_for(res, "SEC003")
            self.assertEqual(["POST /webhooks/unverified"], [f.symbol for f in sec3])
            self.assertEqual("error", sec3[0].severity)
            self.assertEqual("webhook-unverified", sec3[0].metadata.get("baseline_scope"))

    def test_sec001_middleware_consumer_exclude_and_express_unless(self) -> None:
        config_yaml = """\
version: 2
arch:
  default_policy: open
  modules:
    - id: public_mod
      root: src/public-tagged
      tags: [public-route]
  ratchet:
    mode: "off"
"""
        files = {
            ".wingbox/config.yaml": config_yaml,
            "src/public-tagged/status.controller.ts": (
                "import { Controller, Get } from '@nestjs/common';\n"
                "@Controller('partner')\n"
                "export class PartnerController {\n"
                "  @Get('feed')\n"
                "  feed() { return []; }\n"
                "}\n"
            ),
            "src/public-anno/anno.controller.ts": (
                "import { Controller, Get } from '@nestjs/common';\n"
                "@Controller('annotated')\n"
                "export class AnnoController {\n"
                "  @Public()\n"
                "  @Get('open')\n"
                "  open() { return []; }\n"
                "}\n"
            ),
        }
        with _GateRepo(files) as repo:
            repo.write(
                "src/app.module.ts",
                "export class AppModule {\n"
                "  configure(consumer: MiddlewareConsumer) {\n"
                "    consumer\n"
                "      .apply(JwtAuthMiddleware)\n"
                "      .exclude(\n"
                "        { path: 'health', method: RequestMethod.GET },\n"
                "        { path: 'auth/login', method: RequestMethod.POST },\n"
                "        { path: 'partner/feed', method: RequestMethod.GET },\n"
                "        { path: 'annotated/open', method: RequestMethod.GET },\n"
                "        { path: 'internal/users', method: RequestMethod.ALL },\n"
                "        'billing/export',\n"
                "      )\n"
                "      .forRoutes('*');\n"
                "    consumer.apply(LoggerMiddleware).exclude('anything/here').forRoutes('*');\n"
                "  }\n"
                "}\n",
            )
            repo.write(
                "src/express-mw.ts",
                "import express from 'express';\n"
                "const app = express();\n"
                "app.use(jwtAuthMiddleware.unless({ path: ['/api/health', '/api/internal/dump'] }));\n"
                "export default app;\n",
            )
            res = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["security"])
            sec3 = _findings_for(res, "SEC003")
            syms = {f.symbol for f in sec3}
            self.assertEqual(
                {
                    "ANY /internal/users",
                    "ANY /billing/export",
                    "ANY /api/internal/dump",
                },
                syms,
            )
            for f in sec3:
                self.assertEqual("error", f.severity)
                self.assertEqual("middleware-exclude", f.metadata.get("baseline_scope"))

    def test_fail_on_and_block_rules_exit_codes(self) -> None:
        # 1. Warning-only repo (COV001)
        warn_files = {
            "src/calc.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
        }
        with _GateRepo(warn_files) as repo:
            repo.write(
                "src/calc.py",
                "def add(a: int, b: int) -> int:\n    return a + b\n\n"
                "def mul(a: int, b: int) -> int:\n    return a * b\n",
            )
            res_default = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["coverage"])
            self.assertEqual(0, res_default.exit_code)
            self.assertTrue(_findings_for(res_default, "COV001"))

            res_err_only = quality_gates.run_quality_gates(
                str(repo.root), diff_ref="HEAD", checks=["coverage"], fail_on="error"
            )
            self.assertEqual(0, res_err_only.exit_code)
            self.assertEqual("warn", res_err_only.status)

            res_warn = quality_gates.run_quality_gates(
                str(repo.root), diff_ref="HEAD", checks=["coverage"], fail_on="warning"
            )
            self.assertEqual(1, res_warn.exit_code)
            self.assertEqual("fail", res_warn.status)

            res_strict = quality_gates.run_quality_gates(
                str(repo.root), diff_ref="HEAD", checks=["coverage"], strict=True
            )
            self.assertEqual(1, res_strict.exit_code)

            res_block_other = quality_gates.run_quality_gates(
                str(repo.root), diff_ref="HEAD", checks=["coverage"], block_rules=["SEC001", "TEST001"]
            )
            self.assertEqual(0, res_block_other.exit_code)

            res_block_cov = quality_gates.run_quality_gates(
                str(repo.root), diff_ref="HEAD", checks=["coverage"], block_rules=["COV001"]
            )
            self.assertEqual(1, res_block_cov.exit_code)

            # Invalid fail_on / block_rules -> exit 2
            res_bad_fo = quality_gates.run_quality_gates(str(repo.root), fail_on="critical")
            self.assertEqual(2, res_bad_fo.exit_code)
            res_bad_br = quality_gates.run_quality_gates(str(repo.root), block_rules=["NOPE999"])
            self.assertEqual(2, res_bad_br.exit_code)

        # 2. Error finding repo (SEC001)
        err_files = {
            "src/public.ts": (
                "import express from 'express';\n"
                "const router = express.Router();\n"
                "router.get('/health', (_req, res) => res.json({ ok: true }));\n"
                "export default router;\n"
            ),
        }
        with _GateRepo(err_files) as repo:
            repo.write(
                "src/admin.ts",
                "import express from 'express';\n"
                "const router = express.Router();\n"
                "router.get('/admin/users', (_req, res) => res.json([]));\n"
                "export default router;\n",
            )
            res_fo_err = quality_gates.run_quality_gates(
                str(repo.root), diff_ref="HEAD", checks=["security"], fail_on="error"
            )
            self.assertEqual(1, res_fo_err.exit_code)
            self.assertEqual("fail", res_fo_err.status)

            res_br_hit = quality_gates.run_quality_gates(
                str(repo.root), diff_ref="HEAD", checks=["security"], block_rules=["SEC001", "SEC002", "SEC003"]
            )
            self.assertEqual(1, res_br_hit.exit_code)

            res_br_miss = quality_gates.run_quality_gates(
                str(repo.root), diff_ref="HEAD", checks=["security"], block_rules=["TEST001"]
            )
            self.assertEqual(0, res_br_miss.exit_code)

    def test_cov001_skips_pure_reexports_and_credits_private_methods(self) -> None:
        files = {
            "src/users/dto.ts": "export class UserDto { id = ''; }\n",
            "src/users/types.ts": "export interface UserProps { id: string; }\n",
            "src/users/reexports.ts": "export { UserDto } from './dto';\n",
            "src/users/user.service.ts": (
                "export class UserService {\n"
                "  public getUser(id: string): string {\n"
                "    return this.formatUser(id);\n"
                "  }\n"
                "  private formatUser(\n"
                "    id: string,\n"
                "  ): string {\n"
                "    return id.trim();\n"
                "  }\n"
                "}\n"
            ),
            "tests/user.service.spec.ts": (
                "import { UserService } from '../src/users/user.service';\n"
                "test('getUser', () => { expect(new UserService().getUser(' a ')).toBe('a'); });\n"
            ),
            "src/py_service.py": (
                "class OrderService:\n"
                "    def create(self, total: int) -> int:\n"
                "        return self._normalize(total)\n"
                "    def _normalize(self, total: int) -> int:\n"
                "        return max(0, total)\n"
            ),
            "tests/test_py_service.py": (
                "from src.py_service import OrderService\n"
                "def test_create():\n"
                "    assert OrderService().create(5) == 5\n"
            ),
        }
        with _GateRepo(files) as repo:
            # 1. Pure re-exports in non-barrel file (`export { ... } from ...`, `export type { ... }`)
            repo.write(
                "src/users/reexports.ts",
                "import { UserDto } from './dto';\n"
                "export { UserDto };\n"
                "export { UserDto as PublicUserDto } from './dto';\n"
                "export type { UserProps } from './types';\n",
            )
            # 2. Edit ONLY multi-line TS private method and Python `_normalize` in classes with covered public methods
            repo.write(
                "src/users/user.service.ts",
                "export class UserService {\n"
                "  public getUser(id: string): string {\n"
                "    return this.formatUser(id);\n"
                "  }\n"
                "  private formatUser(\n"
                "    id: string,\n"
                "  ): string {\n"
                "    return id.trim().toLowerCase();\n"
                "  }\n"
                "}\n",
            )
            repo.write(
                "src/py_service.py",
                "class OrderService:\n"
                "    def create(self, total: int) -> int:\n"
                "        return self._normalize(total)\n"
                "    def _normalize(self, total: int) -> int:\n"
                "        return max(1, total)\n",
            )
            res = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["coverage"])
            self.assertEqual([], _findings_for(res, "COV001"))

    def test_test001_downgrades_replaced_tests_to_info(self) -> None:
        files = {
            "src/math.py": "def calc(x: int) -> int:\n    return x + 1\n",
            "tests/test_math.py": (
                "from src.math import calc\n"
                "def test_old_one():\n    assert calc(1) == 2\n"
                "def test_old_two():\n    assert calc(2) == 3\n"
            ),
            "src/legacy.py": "def old_fn() -> int:\n    return 1\n",
            "tests/test_legacy.py": (
                "from src.legacy import old_fn\n"
                "def test_legacy_fn():\n    assert old_fn() == 1\n"
            ),
        }
        with _GateRepo(files) as repo:
            # Replace 2 old tests with 2 new tests in edited test file -> info (test-replaced)
            repo.write(
                "tests/test_math.py",
                "from src.math import calc\n"
                "def test_new_one():\n    assert calc(1) == 2\n"
                "def test_new_two():\n    assert calc(2) == 3\n"
                "def test_new_three():\n    assert calc(3) == 4\n",
            )
            # Delete legacy.py + test_legacy.py and add modern.py + test_modern.py with >= tests -> info (test-replaced)
            os.remove(repo.root / "src/legacy.py")
            os.remove(repo.root / "tests/test_legacy.py")
            repo.write("src/modern.py", "def new_fn() -> int:\n    return 2\n")
            repo.write(
                "tests/test_modern.py",
                "from src.modern import new_fn\n"
                "def test_modern_fn():\n    assert new_fn() == 2\n",
            )
            res = quality_gates.run_quality_gates(
                str(repo.root),
                diff_ref="HEAD",
                checks=["test-integrity"],
                block_rules=["TEST001"],
            )
            t1 = _findings_for(res, "TEST001")
            self.assertTrue(t1)
            self.assertTrue(all(f.severity == "info" for f in t1), t1)
            self.assertTrue(all(f.metadata.get("kind") == "test-replaced" for f in t1), t1)
            # Downgraded `info` TEST001 must NOT block `--block-rules TEST001` or `--fail-on error`!
            self.assertEqual(0, res.exit_code)

    def test_qa155_chained_exclude_strict_match_and_inline_hook_peer_scan(self) -> None:
        """QA #155 Bugs #1, #2, #3:
        - Chained NestJS `.exclude(...).exclude(...)` captures every chained exclusion.
        - Guarded `GET /users` must NOT exempt `.exclude({ path: 'internal/users', method: RequestMethod.ALL })`.
        - `@Public() GET /items` must NOT exempt `.exclude({ path: 'items', method: RequestMethod.DELETE })`.
        - Inline `.use(...)` auth bypass scans peer controllers so `@Public() GET /annotated/open` is exempted."""
        files = {
            "src/users.controller.ts": (
                "import { Controller, Get, UseGuards } from '@nestjs/common';\n"
                "@Controller('users')\n"
                "@UseGuards(JwtAuthGuard)\n"
                "export class UsersController {\n"
                "  @Get()\n"
                "  list() { return []; }\n"
                "}\n"
            ),
            "src/items.controller.ts": (
                "import { Controller, Get, Delete } from '@nestjs/common';\n"
                "@Controller('items')\n"
                "export class ItemsController {\n"
                "  @Public()\n"
                "  @Get()\n"
                "  list() { return []; }\n"
                "  @Delete()\n"
                "  remove() { return {}; }\n"
                "}\n"
            ),
            "src/anno.controller.ts": (
                "import { Controller, Get } from '@nestjs/common';\n"
                "@Controller('annotated')\n"
                "export class AnnoController {\n"
                "  @Public()\n"
                "  @Get('open')\n"
                "  open() { return []; }\n"
                "}\n"
            ),
        }
        with _GateRepo(files) as repo:
            repo.write(
                "src/app.module.ts",
                "export class AppModule {\n"
                "  configure(consumer: MiddlewareConsumer) {\n"
                "    consumer\n"
                "      .apply(AuthMiddleware)\n"
                "      .exclude('/maintenance/*any')\n"
                "      .exclude('/channel-hooks/*any')\n"
                "      .exclude('/internal/*any')\n"
                "      .exclude({ path: 'internal/users', method: RequestMethod.ALL })\n"
                "      .exclude({ path: 'items', method: RequestMethod.DELETE })\n"
                "      .forRoutes('*any');\n"
                "  }\n"
                "}\n",
            )
            repo.write(
                "src/inline-auth.ts",
                "import express from 'express';\n"
                "const app = express();\n"
                "app.use((req, res, next) => {\n"
                "  if (req.path === '/annotated/open') return next();\n"
                "  return verifyJwt(req, res, next);\n"
                "});\n"
                "export default app;\n",
            )
            res = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["security"])
            sec3 = _findings_for(res, "SEC003")
            syms = {f.symbol for f in sec3}
            self.assertIn("ANY /maintenance/*any", syms)
            self.assertIn("ANY /channel-hooks/*any", syms)
            self.assertIn("ANY /internal/*any", syms)
            self.assertIn("ANY /internal/users", syms)
            self.assertIn("DELETE /items", syms)
            self.assertNotIn("ANY /annotated/open", syms)

    def test_qa155_sensitive_oauth_auth_and_swagger_doc_only_not_exempted(self) -> None:
        """QA #155 Bugs #4 & #5:
        - `/internal/oauth2/token-hook`, `/internal/auth/rotate-keys`, `/admin/auth/impersonate`, and `/auth/me` fire SEC001.
        - `@ApiBearerAuth()` / `@ApiSecurity()` / `@ApiBasicAuth()` without `@UseGuards` still fire SEC001.
        - String literals & handler method names (`POST /internal/authorize` + `@ApiOperation('Authorize ...')` + `async authorize()`)
          must NOT falsely self-authorize."""
        files = {
            "src/orders.controller.ts": (
                "import { Controller, Get, Post, Delete, UseGuards } from '@nestjs/common';\n"
                "@Controller('orders')\n"
                "@UseGuards(JwtAuthGuard)\n"
                "export class OrdersController {\n"
                "  @Get()\n"
                "  list() { return []; }\n"
                "  @Post()\n"
                "  create() { return {}; }\n"
                "  @Delete(':id')\n"
                "  remove() { return {}; }\n"
                "}\n"
            ),
        }
        with _GateRepo(files) as repo:
            repo.write(
                "src/oauth2/token-hook.controller.ts",
                "import { Controller, Post } from '@nestjs/common';\n"
                "@Controller('internal/oauth2')\n"
                "export class TokenHookController {\n"
                "  @Post('token-hook')\n"
                "  handleHook() { return {}; }\n"
                "}\n",
            )
            repo.write(
                "src/auth/auth.controller.ts",
                "import { Controller, Get, Post } from '@nestjs/common';\n"
                "@Controller()\n"
                "export class AuthController {\n"
                "  @Post('internal/authorize')\n"
                "  @ApiOperation({ summary: 'Authorize a Kratos session' })\n"
                "  async authorize() { return {}; }\n"
                "  @Post('internal/auth/rotate-keys')\n"
                "  rotateKeys() { return {}; }\n"
                "  @Post('admin/auth/impersonate')\n"
                "  @ApiBearerAuth()\n"
                "  impersonate() { return {}; }\n"
                "  @Get('auth/me')\n"
                "  @ApiSecurity('jwt')\n"
                "  me() { return {}; }\n"
                "  @Post('auth/login')\n"
                "  login() { return {}; }\n"
                "  @Post('auth/refresh')\n"
                "  refresh() { return {}; }\n"
                "}\n",
            )
            res = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["security"])
            sec3 = _findings_for(res, "SEC003")
            syms = {f.symbol for f in sec3}
            self.assertEqual(
                {
                    "POST /internal/oauth2/token-hook",
                    "POST /internal/authorize",
                    "POST /internal/auth/rotate-keys",
                    "POST /admin/auth/impersonate",
                    "GET /auth/me",
                },
                syms,
            )

    def test_qa155_cov001_reexport_alias_does_not_hide_untested_class_method(self) -> None:
        """QA #155 Bug #6: `export { run as legacyRun } from './legacy'` must NOT skip untested `Runner.run`."""
        files = {
            "src/legacy.ts": "export function run(): number { return 1; }\n",
            "src/runner.ts": (
                "export { run as legacyRun } from './legacy';\n"
                "export class Runner {\n"
                "  public run(): number { return 1; }\n"
                "}\n"
            ),
        }
        with _GateRepo(files) as repo:
            repo.write(
                "src/runner.ts",
                "export { run as legacyRun } from './legacy';\n"
                "export class Runner {\n"
                "  public run(): number { return 2; }\n"
                "}\n",
            )
            res = quality_gates.run_quality_gates(str(repo.root), diff_ref="HEAD", checks=["coverage"])
            cov1_syms = {f.symbol for f in _findings_for(res, "COV001")}
            self.assertIn("Runner.run", cov1_syms)
            self.assertNotIn("legacyRun", cov1_syms)


class Wave2SecurityAndInfraWiringTests(unittest.TestCase):
    """End-to-end tests wiring SEC003-SEC007, SURF005, and INFRA001-INFRA004 into `run_quality_gates`."""

    def test_wave2_sec004_sec005_sec006_surf005_end_to_end(self) -> None:
        files = {
            "services/producer/src/events.ts": (
                "export interface InvoiceEvent {\n"
                "  invoiceId: string;\n"
                "  amount: number;\n"
                "}\n"
            ),
            "services/consumer/src/listener.ts": (
                "import { z } from 'zod';\n"
                "export const InvoiceEventSchema = z.object({\n"
                "  invoiceId: z.string(),\n"
                "  amount: z.number(),\n"
                "}).strict();\n"
            ),
            "src/doc.repo.ts": (
                "export class DocRepo {\n"
                "  findUnique(id: string) {\n"
                "    return prisma.document.findUnique({ where: { id } });\n"
                "  }\n"
                "}\n"
            ),
        }
        with _GateRepo(files) as repo:
            repo.write(
                "services/producer/src/events.ts",
                "export interface InvoiceEvent {\n"
                "  invoiceId: string;\n"
                "  amount: number;\n"
                "  currency: string;\n"
                "}\n",
            )
            repo.write(
                "src/doc.controller.ts",
                "import { Controller, Get, UseGuards } from '@nestjs/common';\n"
                "import { DocRepo } from './doc.repo';\n"
                "@Controller('documents')\n"
                "@UseGuards(JwtAuthGuard)\n"
                "export class DocController {\n"
                "  constructor(private readonly docRepo: DocRepo) {}\n"
                "  @Get(':id')\n"
                "  async getOne(id: string, apiKey: string, res: any) {\n"
                "    logger.info('debug key', apiKey);\n"
                "    try {\n"
                "      return await this.docRepo.findUnique(id);\n"
                "    } catch (e) {\n"
                "      return res.status(500).json({ error: e.message });\n"
                "    }\n"
                "  }\n"
                "}\n",
            )
            res = quality_gates.run_quality_gates(
                str(repo.root),
                diff_ref="HEAD",
                checks=["surfaces", "security"],
                block_rules=["SEC006"],
            )
            self.assertEqual(1, res.exit_code)
            self.assertTrue(_findings_for(res, "SEC006"))
            self.assertTrue(_findings_for(res, "SEC005"))
            self.assertTrue(_findings_for(res, "SEC004"))
            surf5 = _findings_for(res, "SURF005")
            self.assertEqual(1, len(surf5))
            self.assertIn("deploy consumer before producer", surf5[0].hint)

    def test_wave2_infra_family_wired_in_checks_infra_and_all(self) -> None:
        files = {
            "src/app.py": "def ok() -> bool:\n    return True\n",
            "k8s/overlays/dev/kustomization.yaml": (
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "resources:\n"
                "  - browserless-network-policy.yaml\n"
            ),
            "k8s/overlays/dev/browserless-network-policy.yaml": (
                "apiVersion: networking.k8s.io/v1\n"
                "kind: NetworkPolicy\n"
                "metadata:\n"
                "  name: browserless-network-policy\n"
                "spec:\n"
                "  podSelector:\n"
                "    matchLabels:\n"
                "      app: browserless\n"
            ),
            "k8s/overlays/prod-fr/kustomization.yaml": (
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "resources: []\n"
            ),
        }
        with _GateRepo(files) as repo:
            res_infra = quality_gates.run_quality_gates(
                str(repo.root),
                checks=["infra"],
                block_rules=["INFRA001"],
            )
            self.assertEqual(("infra",), res_infra.checks_run)
            self.assertEqual(1, res_infra.exit_code)
            inf1 = _findings_for(res_infra, "INFRA001")
            self.assertEqual(1, len(inf1))
            self.assertIn("browserless-network-policy", inf1[0].message)

            res_all = quality_gates.run_quality_gates(str(repo.root), checks=["all"])
            self.assertIn("infra", res_all.checks_run)
            self.assertTrue(_findings_for(res_all, "INFRA001"))


if __name__ == "__main__":
    unittest.main()
