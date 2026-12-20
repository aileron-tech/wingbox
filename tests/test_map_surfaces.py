"""3D Surfaces & 3D Layers map payload and template tests."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "scripts"))

from architecture import surfaces as arch_surfaces  # noqa: E402
from wingbox import map_page, overview  # noqa: E402


def _sample_overview() -> overview.Overview:
    mods = (
        overview.ModuleInfo("ui/orders", "web/src/OrdersPage.tsx", "tsx", "ui", "path", 0, 1, 0),
        overview.ModuleInfo("api/orders", "server/routes/orders.ts", "ts", "api", "path", 1, 1, 1),
        overview.ModuleInfo("db/orders", "server/repo/ordersRepo.ts", "ts", "infra", "path", 1, 0, 2),
        overview.ModuleInfo("ui/billing", "web/src/BillingPanel.tsx", "tsx", "ui", "path", 0, 1, 0),
        overview.ModuleInfo("db/invoices", "server/repo/invoicesRepo.ts", "ts", "infra", "path", 1, 0, 1),
    )
    edges = (
        overview.EdgeInfo("api/orders", "db/orders", "imports"),
        overview.EdgeInfo("ui/billing", "db/invoices", "imports"),
    )
    return overview.Overview(
        project="acme-shop",
        modules=mods,
        edges=edges,
        violations=(),
        layers=(("ui", 2), ("api", 1), ("infra", 2)),
        languages=(("ts", 3), ("tsx", 2)),
        entity_count=15,
        boundary_rules=(),
        violation_candidates=0,
        placed_by_path=5,
        placed_by_role=0,
        unplaced=0,
    )


class MapSurfacesPayloadTest(unittest.TestCase):
    def test_build_surfaces_data_links_contracts_imports_and_findings(self) -> None:
        """/* REQ-MAP-001: build_surfaces_data embeds frontend calls, backend routes, deduplicated data tables/models, matched frontend-to-backend contract links, backend-to-data links via same-file or 1-hop graph imports, SURF001 orphan flags and hints, SURF003 data-access leak flags and reasons, and accurate summary counts. */"""
        view = _sample_overview()
        inv = arch_surfaces.SurfaceInventory(
            frontend_api=(
                arch_surfaces.FrontendCall("GET", "/api/orders", "/api/orders", "web/src/OrdersPage.tsx", 12, "fetch", "web"),
                arch_surfaces.FrontendCall("DELETE", "/api/missing", "/api/missing", "web/src/BillingPanel.tsx", 30, "fetch", "web"),
            ),
            backend_api=(
                arch_surfaces.BackendRoute("GET", "/api/orders", "/api/orders", "server/routes/orders.ts", 8, "express", "server"),
            ),
            data_access=(
                arch_surfaces.DataAccessEntry("schema-table", "order", "orders", "server/repo/ordersRepo.ts", 5, "definition", "sql-migration", "server"),
                arch_surfaces.DataAccessEntry("query-table", "order", "orders", "server/repo/ordersRepo.ts", 22, "query", "sql-query", "server"),
                arch_surfaces.DataAccessEntry("query-table", "audit_log", "audit_logs", "server/routes/orders.ts", 19, "query", "sql-query", "server"),
                arch_surfaces.DataAccessEntry("query-table", "invoice", "invoices", "web/src/BillingPanel.tsx", 44, "query", "sql-query", "web"),
            ),
        )
        findings = (
            arch_surfaces.SurfaceFinding(
                code="SURF001",
                inspection="orphan-frontend-call",
                severity="warning",
                surface="frontend-api",
                file="web/src/BillingPanel.tsx",
                line=30,
                method="DELETE",
                path="/api/missing",
                message="Frontend fetch call DELETE /api/missing has no matching backend route",
                hint="Closest backend routes: GET /api/orders (server/routes/orders.ts:8)",
                related_routes=("GET /api/orders (server/routes/orders.ts:8)",),
            ),
            arch_surfaces.SurfaceFinding(
                code="SURF003",
                inspection="data-access-leak",
                severity="warning",
                surface="data-access",
                file="web/src/BillingPanel.tsx",
                line=44,
                target="invoices",
                capability="sql",
                layer="ui",
                message="Data-access capability sql leaks into layer ui",
                hint="Move sql access out of ui layer.",
            ),
        )
        payload = map_page.build_surfaces_data(inv, findings, view=view)
        summary = payload["summary"]
        self.assertEqual(2, summary["frontend"])
        self.assertEqual(1, summary["backend"])
        self.assertEqual(3, summary["data"])
        self.assertEqual(1, summary["matched"])
        self.assertEqual(1, summary["orphans"])
        self.assertEqual(1, summary["leaks"])
        self.assertFalse(summary["truncated"])

        fe_by_path = {node["path"]: node for node in payload["frontend"]}
        self.assertFalse(fe_by_path["/api/orders"]["orphan"])
        self.assertTrue(fe_by_path["/api/missing"]["orphan"])
        self.assertIn("GET /api/orders", fe_by_path["/api/missing"]["hint"])

        da_by_target = {node["target"]: node for node in payload["data"]}
        self.assertEqual(2, da_by_target["order"]["count"])
        self.assertEqual("definition", da_by_target["order"]["role"])
        self.assertTrue(da_by_target["invoice"]["leak"])
        self.assertIn("leaks into layer ui", da_by_target["invoice"]["leakReason"])

        links = {(e["kind"], e["via"], e["status"]) for e in payload["links"]}
        self.assertIn(("fe-be", "contract", "ok"), links)
        self.assertIn(("be-da", "same-file", "ok"), links)
        self.assertIn(("be-da", "1-hop", "ok"), links)
        self.assertIn(("fe-da", "same-file", "leak"), links)

    def test_build_surfaces_data_bounds_large_repos_preserving_issues_first(self) -> None:
        """/* REQ-MAP-002: build_surfaces_data bounds each surface plane to max_per_plane and links to max_links deterministically, preserving SURF001 orphans, SURF003 leaks, and linked nodes first while reporting full unfiltered totals and truncated status in summary. */"""
        fe_calls = [
            arch_surfaces.FrontendCall("GET", f"/api/item/{i}", f"/api/item/{i}", "web/app.ts", i + 1, "fetch", "web")
            for i in range(15)
        ]
        orphan_call = arch_surfaces.FrontendCall("POST", "/api/zzz/orphan", "/api/zzz/orphan", "web/zzz.ts", 99, "fetch", "web")
        fe_calls.append(orphan_call)

        be_routes = [
            arch_surfaces.BackendRoute("GET", f"/api/item/{i}", f"/api/item/{i}", "api/items.ts", i + 1, "express", "api")
            for i in range(15)
        ]
        da_entries = [
            arch_surfaces.DataAccessEntry("query-table", f"table_{i:02d}", f"table_{i:02d}", "db/q.ts", i + 1, "query", "sql-query", "api")
            for i in range(15)
        ]
        leak_entry = arch_surfaces.DataAccessEntry("query-table", "zzz_leak", "zzz_leak", "web/zzz.ts", 120, "query", "sql-query", "web")
        da_entries.append(leak_entry)

        findings = (
            arch_surfaces.SurfaceFinding("SURF001", "orphan-frontend-call", "warning", "frontend-api", "web/zzz.ts", 99, "orphan", "fix", method="POST", path="/api/zzz/orphan"),
            arch_surfaces.SurfaceFinding("SURF003", "data-access-leak", "warning", "data-access", "web/zzz.ts", 120, "leak", "fix", target="zzz_leak", capability="sql", layer="ui"),
        )
        inv = arch_surfaces.SurfaceInventory(
            frontend_api=tuple(fe_calls),
            backend_api=tuple(be_routes),
            data_access=tuple(da_entries),
        )
        payload = map_page.build_surfaces_data(inv, findings, max_per_plane=5, max_links=3)
        summary = payload["summary"]
        self.assertTrue(summary["truncated"])
        self.assertEqual(5, summary["frontend"])
        self.assertEqual(16, summary["frontendTotal"])
        self.assertEqual(5, summary["backend"])
        self.assertEqual(15, summary["backendTotal"])
        self.assertEqual(5, summary["data"])
        self.assertEqual(16, summary["dataTotal"])
        self.assertLessEqual(summary["links"], 3)
        self.assertTrue(any(n["orphan"] and n["path"] == "/api/zzz/orphan" for n in payload["frontend"]))
        self.assertTrue(any(n["leak"] and n["target"] == "zzz_leak" for n in payload["data"]))

    def test_filesystem_only_repo_without_api_reports_zero_surfaces_for_layers_fallback(self) -> None:
        """/* REQ-MAP-003: when a repository has zero frontend API calls, zero backend routes, no schema/table data access, and zero SURF003 leaks (only plain filesystem I/O), build_surfaces_data reports zero surface nodes so map.html automatically activates 3D Layers mode. */"""
        inv = arch_surfaces.SurfaceInventory(
            data_access=(
                arch_surfaces.DataAccessEntry("filesystem", "filesystem", "open('x.txt')", "src/tool.py", 10, "io", "filesystem", "root"),
            ),
        )
        payload = map_page.build_surfaces_data(inv, ())
        self.assertEqual([], payload["frontend"])
        self.assertEqual([], payload["backend"])
        self.assertEqual([], payload["data"])
        self.assertEqual([], payload["links"])
        self.assertEqual(0, payload["summary"]["frontend"])
        self.assertEqual(0, payload["summary"]["backend"])
        self.assertEqual(0, payload["summary"]["data"])

    def test_render_map_embeds_escaped_surfaces_and_offline_3d_controls(self) -> None:
        """/* REQ-MAP-004: render_map embeds the surfaces object inside the wingbox-data script tag, escapes closing script tags inside surface paths and hints, includes 2D Graph, 3D Surfaces, and 3D Layers controls with keyboard shortcuts, and preserves offline-only rendering. */"""
        view = _sample_overview()
        inv = arch_surfaces.SurfaceInventory(
            frontend_api=(
                arch_surfaces.FrontendCall("GET", "/api/</script><script>x", "/api/</script>", "web/a.ts", 3, "fetch", "web"),
            ),
            backend_api=(
                arch_surfaces.BackendRoute("GET", "/api/ok", "/api/ok", "api/b.ts", 5, "express", "api"),
            ),
        )
        findings = (
            arch_surfaces.SurfaceFinding(
                "SURF001", "orphan-frontend-call", "warning", "frontend-api", "web/a.ts", 3,
                "orphan", "hint </script> safe", method="GET", path="/api/</script><script>x",
            ),
        )
        sdata = map_page.build_surfaces_data(inv, findings, view=view)
        page = map_page.render_map(view, "2026-12-20", "0.26.4", map_page.read_assets(), surfaces=sdata)
        self.assertNotIn("/api/</script>", page)
        self.assertNotIn("hint </script>", page)
        embedded = json.loads(re.search(r'<script id="wingbox-data" type="application/json">(.*?)</script>', page, re.S).group(1))
        self.assertEqual(1, embedded["surfaces"]["summary"]["frontend"])
        self.assertEqual(1, embedded["surfaces"]["summary"]["orphans"])
        self.assertEqual("/api/</script><script>x", embedded["surfaces"]["frontend"][0]["path"])
        self.assertIn("3D Surfaces", page)
        self.assertIn("3D Layers", page)
        self.assertIn("2D Graph", page)
        self.assertIn("FRONTEND API", page)
        self.assertIn("BACKEND API", page)
        self.assertIn("DATA ACCESS", page)

    def test_wingbox_build_wires_live_surfaces_into_map_html(self) -> None:
        """/* REQ-MAP-005: `wingbox build` extracts 3-surface contracts and embeds them into .wingbox/map.html with matched frontend-to-backend edges and SURF001 orphan flags while writing only under .wingbox/. */"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp)) / "demo"
            (root / "server").mkdir(parents=True)
            (root / "web").mkdir(parents=True)
            (root / "server" / "repo.ts").write_text(
                'export function listOrders(db: any) { return db.query("SELECT * FROM orders"); }\n',
                encoding="utf-8",
            )
            (root / "server" / "routes.ts").write_text(
                'import express from "express";\n'
                'import { listOrders } from "./repo";\n'
                'const app = express();\n'
                'app.get("/api/orders", (req, res) => res.json(listOrders(req)));\n',
                encoding="utf-8",
            )
            (root / "web" / "client.ts").write_text(
                'export async function load() {\n'
                '  await fetch("/api/orders");\n'
                '  await fetch("/api/ghost", { method: "POST" });\n'
                '}\n',
                encoding="utf-8",
            )
            env = dict(os.environ, WINGBOX_JOBS="1", PYTHONDONTWRITEBYTECODE="1")
            env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(REPO / "src"), env.get("PYTHONPATH", ""))))
            done = subprocess.run(
                [sys.executable, "-m", "wingbox.cli", "build", str(root)],
                capture_output=True, text=True, env=env, timeout=120,
            )
            self.assertEqual(0, done.returncode, done.stdout + done.stderr)
            page = (root / ".wingbox" / "map.html").read_text(encoding="utf-8")
            embedded = json.loads(re.search(r'<script id="wingbox-data" type="application/json">(.*?)</script>', page, re.S).group(1))
            surf = embedded["surfaces"]
            self.assertEqual(2, surf["summary"]["frontend"])
            self.assertEqual(1, surf["summary"]["backend"])
            self.assertGreaterEqual(surf["summary"]["data"], 1)
            self.assertEqual(1, surf["summary"]["matched"])
            self.assertEqual(1, surf["summary"]["orphans"])
            link_kinds = {link["kind"] for link in surf["links"]}
            self.assertIn("fe-be", link_kinds)
            self.assertIn("be-da", link_kinds)

    def test_map_template_supports_light_dark_theme_tokens_and_live_host_sync(self) -> None:
        """/* REQ-MAP-006: map_template.html provides complete light and dark CSS/Canvas theme palettes, resolves ?theme=light|dark|auto with localStorage and prefers-color-scheme fallbacks, switches live on wingbox:theme postMessage events with tint cache invalidation, removes panel backdrop-filter blur, and loads zero external assets. */"""
        page = map_page.render_map(_sample_overview(), "2026-12-20", "0.27.1", map_page.read_assets())
        self.assertIn('<meta name="color-scheme" content="light dark">', page)
        self.assertIn(':root[data-theme="light"]', page)
        self.assertIn(':root[data-theme="dark"]', page)
        self.assertIn("const THEMES = {", page)
        self.assertIn("tintBase: [248, 250, 252]", page)
        self.assertIn("tintBase: [11, 23, 48]", page)
        self.assertIn('params.get("theme")', page)
        self.assertIn('msg.type !== "wingbox:theme"', page)
        self.assertIn('id: "theme-toggle"', page)
        self.assertIn("tints.clear();", page)
        self.assertNotIn("backdrop-filter", page)

    def test_map_template_supports_compact_embed_drawer_and_deduped_surface_rows(self) -> None:
        """/* REQ-MAP-007: map_template.html supports compact and ?embed=1 iframe layouts with a collapsible bottom inspector drawer, single-row header, clamped callouts/tooltips, merged issue filter pill, and deduplicated surface inspector rows. */"""
        page = map_page.render_map(_sample_overview(), "2026-12-20", "0.27.1", map_page.read_assets())
        self.assertIn('params.get("embed") === "1"', page)
        self.assertIn(':root[data-compact="1"]', page)
        self.assertIn('id="drawer-bar"', page)
        self.assertIn('id="drawer-toggle"', page)
        self.assertIn("function setDrawerExpanded(", page)
        self.assertIn("if (v.y1 - v.y0 < 220) return null;", page)
        self.assertIn("function positionTip(", page)
        self.assertIn("function groupSurfaceNodes(", page)
        self.assertIn("function renderGroupedSurfaceRows(", page)
        self.assertNotIn("Math.max(top + 160, panel.top - 12)", page)

    def test_map_template_groups_undetermined_3d_layers_by_package_with_tests_at_bottom(self) -> None:
        """/* REQ-MAP-008: map_template.html groups 3D Layers planes by top-level package with a 'grouped by package' badge when architecture layers are undetermined, always places test planes at the bottom, settles large layer views incrementally within a per-frame time budget, batches Canvas 2D draw calls with frustum culling, and stops idle rAF loops when settled or hidden. */"""
        page = map_page.render_map(_sample_overview(), "2026-12-20", "0.27.1", map_page.read_assets())
        self.assertIn("function computeLayerPlanes(", page)
        self.assertIn("grouped by package", page)
        self.assertIn('if (a === "test" && b !== "test") return 1;', page)
        self.assertIn('planeOrderRank.set("test", primaryOrdered.length + 2);', page)
        self.assertIn("function seedLayerGrid(", page)
        self.assertIn("const NF = new Intl.NumberFormat(", page)
        self.assertIn("function nodeInView(", page)
        self.assertIn("function segInView(", page)
        self.assertIn("visibilitychange", page)
        self.assertIn("function blastRevealMs(", page)
        # Ensure the redundant 40-tick sync freeze in selectModule is gone
        sel_mod = page[page.index("function selectModule("):page.index("function setLayout(")]
        self.assertNotIn("sim.tick()", sel_mod)


if __name__ == "__main__":
    unittest.main()
