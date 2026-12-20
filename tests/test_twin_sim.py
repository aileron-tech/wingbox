"""Dual-process tests for Step 2: L1 Wire Twin, L3 Plant Twin, Trace Overlay, and Fidelity Calibration."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
SRC = ROOT / "src"

for _p in (str(SCRIPTS), str(SRC)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import build_code_graph  # noqa: E402
import code_graph_search  # noqa: E402
import system_graph  # noqa: E402
import system_overlay  # noqa: E402
import twin_sim  # noqa: E402


class TestClosedLoopTwinStep2(unittest.TestCase):
    def _build_sample_repo(self, root: Path) -> tuple[system_graph.SystemGraph, code_graph_search.CodeGraph]:
        (root / "src").mkdir(parents=True)
        (root / "src" / "billing.ts").write_text(
            """
export async function charge(amount: number) {
  return fetch("https://api.stripe.com/v1/charges", {
    method: "POST",
    body: JSON.stringify({ amount }),
  });
}
""",
            encoding="utf-8",
        )
        (root / "src" / "routes.ts").write_text(
            """
import express from "express";
import { charge } from "./billing";
const app = express();
app.post("/api/pay", async (req, res) => {
  await charge(req.body.amount);
  res.json({ ok: true });
});
""",
            encoding="utf-8",
        )
        (root / ".wingbox").mkdir(exist_ok=True)
        old_argv = sys.argv
        try:
            sys.argv = ["build_code_graph.py", "--root", str(root.resolve())]
            build_code_graph.main()
        finally:
            sys.argv = old_argv

        sg, _ = system_graph.build_system_graph(root, use_cache=False, deterministic=True, write_artifact=True)
        cg = code_graph_search.CodeGraph()
        cg.load(str(root / ".wingbox" / "index.sexp"))
        return (sg, cg)

    def test_l1_wire_twin_and_closed_loop_overlay_causal_localization(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sg, cg = self._build_sample_repo(root)
            sl = system_graph.slice_system(sg, cg, targets=["src/billing.ts"], depth=2, root=root)

            # Synthesize manifest with a numeric invariant on payload amount <= 1000
            manifest = twin_sim.synthesize_twin_manifest(
                sl,
                mode="wire",
                seed=7,
                fault_rate=0.0,
                invariants=[
                    {"kind": "required-header", "name": "idempotency-key", "header": "X-Idempotency-Key"},
                    {"kind": "numeric", "name": "max-charge", "expr": "amount <= 1000"},
                ],
            )
            self.assertEqual(len(manifest["twinDigest"]), 64)
            self.assertEqual(manifest["twinDigest"], twin_sim.compute_manifest_digest(manifest))

            # Write a real child SUT script that sends one valid call and one violating call
            sut_script = root / "sut_client.py"
            sut_script.write_text(
                """
import json, os, urllib.request
base = os.environ["TWIN_BASE_URL"]
for amt, hdrs in [
    (250, {"Content-Type": "application/json", "X-Idempotency-Key": "k-1"}),
    (5000, {"Content-Type": "application/json", "X-Idempotency-Key": "k-2"}),
]:
    req = urllib.request.Request(
        f"{base}/v1/charges",
        data=json.dumps({"amount": amt, "currency": "EUR"}).encode(),
        headers=hdrs,
        method="POST",
    )
    with urllib.request.urlopen(req) as resp:
        assert resp.status == 200
""",
                encoding="utf-8",
            )

            trace_path = root / ".wingbox" / "wire-trace.jsonl"
            reg_dir = root / ".wingbox" / "regressions"
            res = twin_sim.run_wire_twin(
                manifest,
                trace_path,
                sut_cmd=f"{sys.executable} {sut_script}",
                sut_cwd=root,
                regression_dir=reg_dir,
            )
            self.assertEqual(res["status"], "VIOLATED")
            self.assertEqual(res["violationCount"], 1)
            self.assertTrue(Path(res["regressionFixture"]).is_file())

            # Overlay runtime trace back onto .wingbox/system.sexp
            updated, report = system_overlay.overlay_trace_onto_graph(
                sg,
                cg,
                trace_path,
                write_path=root / ".wingbox" / "system.sexp",
            )
            self.assertEqual(report["runtimeEdgesMerged"], 1)
            self.assertEqual(report["violationCount"], 1)

            # Verify runtime edge persisted in .wingbox/system.sexp with hits=2 and value-free payload schema
            reloaded = system_graph.parse_system_sexp((root / ".wingbox" / "system.sexp").read_text(encoding="utf-8"))
            rt_edges = [e for e in reloaded.edges if e.confidence == "runtime"]
            self.assertEqual(len(rt_edges), 1)
            rt_attrs = dict(rt_edges[0].attrs)
            self.assertEqual(rt_attrs["hits"], "2")
            self.assertEqual(rt_attrs["last-status"], "VIOLATED")
            self.assertIn("amount:int", rt_attrs["payload-schema"])
            self.assertNotIn("5000", rt_attrs["payload-schema"])

            # Causal localization must trace back from code:src/billing.ts -> route:POST:/api/pay
            diag = report["diagnoses"][0]
            self.assertEqual(diag["invariant"], "max-charge")
            upstream_endpoints = {c["endpoint"] for c in diag["upstreamChains"]}
            self.assertIn("route:POST:/api/pay", upstream_endpoints)

    def test_l3_cyber_physical_plant_twin_safe_vs_buggy_controller_and_calibration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plant_spec = {
                "ticks": 15,
                "dt_ms": 100,
                "initialState": {"pressure_bar": 5.0},
                "dynamics": {
                    "pressure_bar": {"decay": 0.2, "drift": 0.0, "gains": {"valve_pct": 0.1}},
                },
                "actuatorEdge": "code:src/ctrl.rs->queue:vss:Vehicle.Valve",
            }
            invariants = [{"kind": "numeric", "name": "pressure-limit", "expr": "pressure_bar <= 12.0"}]
            manifest = twin_sim.synthesize_twin_manifest(
                {"targets": ["src/ctrl.rs"], "insideFiles": ["src/ctrl.rs"], "cutEdges": []},
                mode="plant",
                seed=11,
                invariants=invariants,
                plant_spec=plant_spec,
            )

            # Safe controller: closes valve when pressure >= 8 bar
            safe_ctrl = root / "safe_ctrl.py"
            safe_ctrl.write_text(
                """
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    p = msg["sensors"]["pressure_bar"]
    valve = 20.0 if p < 8.0 else 0.0
    print(json.dumps({"actuators": {"valve_pct": valve}, "edge": "code:src/ctrl.rs->queue:vss:Vehicle.Valve"}), flush=True)
""",
                encoding="utf-8",
            )
            safe_trace = root / "safe.jsonl"
            safe_res = twin_sim.run_plant_twin(
                manifest,
                safe_trace,
                sut_cmd=f"{sys.executable} {safe_ctrl}",
                sut_cwd=root,
                regression_dir=root / "reg",
            )
            self.assertEqual(safe_res["status"], "PASS")
            self.assertEqual(safe_res["violationCount"], 0)

            # Buggy controller: leaves valve wide open at 100%, exceeding 12.0 bar
            buggy_ctrl = root / "buggy_ctrl.py"
            buggy_ctrl.write_text(
                """
import json, sys
for line in sys.stdin:
    _ = json.loads(line)
    print(json.dumps({"actuators": {"valve_pct": 100.0}, "edge": "code:src/ctrl.rs->queue:vss:Vehicle.Valve"}), flush=True)
""",
                encoding="utf-8",
            )
            buggy_trace = root / "buggy.jsonl"
            buggy_res = twin_sim.run_plant_twin(
                manifest,
                buggy_trace,
                sut_cmd=f"{sys.executable} {buggy_ctrl}",
                sut_cwd=root,
                regression_dir=root / "reg",
            )
            self.assertEqual(buggy_res["status"], "VIOLATED")
            self.assertGreater(buggy_res["violationCount"], 0)
            self.assertTrue(Path(buggy_res["regressionFixture"]).is_file())

            # Calibration: identical traces have MAE=0.0, Jaccard=1.0; diverged traces have MAE > 0
            cal_same = system_overlay.calibrate_twin_fidelity(safe_trace, safe_trace)
            self.assertEqual(cal_same["edgeJaccard"], 1.0)
            self.assertEqual(cal_same["stateMae"], 0.0)

            cal_diff = system_overlay.calibrate_twin_fidelity(safe_trace, buggy_trace)
            self.assertEqual(cal_diff["edgeJaccard"], 1.0)
            self.assertGreater(cal_diff["stateMae"], 1.0)

    def test_cli_anti_gaming_rejects_tampered_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._build_sample_repo(root)
            env = dict(os.environ)
            env["PYTHONPATH"] = f"{SRC}{os.pathsep}{SCRIPTS}"

            manifest_file = root / "twin.json"
            p_plan = subprocess.run(
                [sys.executable, "-m", "wingbox", "system", "twin-plan", "src/billing.ts", "--root", str(root), "--out", str(manifest_file)],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(p_plan.returncode, 0, p_plan.stderr)

            # Tamper with faultSchedule without updating twinDigest
            data = json.loads(manifest_file.read_text(encoding="utf-8"))
            data["faultSchedule"]["rate"] = 0.0
            data["invariants"] = [{"kind": "tampered"}]
            manifest_file.write_text(json.dumps(data), encoding="utf-8")

            p_run = subprocess.run(
                [sys.executable, "-m", "wingbox", "system", "twin-run", "--manifest", str(manifest_file), "--sut-cmd", "true", "--root", str(root)],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(p_run.returncode, 3)
            self.assertIn("twinDigest mismatch", p_run.stderr)


if __name__ == "__main__":
    unittest.main()
