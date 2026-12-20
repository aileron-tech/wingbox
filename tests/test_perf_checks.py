"""Unit tests for offline UI/Canvas performance gate checks (`PERF001`, `PERF002`)."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(ROOT, "src"), os.path.join(ROOT, "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import code_graph_search  # noqa: E402
import perf_checks  # noqa: E402
import quality_gates  # noqa: E402
import quality_metrics  # noqa: E402
from wingbox import cli  # noqa: E402


class PerfChecksTests(unittest.TestCase):
    """Tests for `PERF001` (layout thrashing) and `PERF002` (Canvas 2D loop bottlenecks)."""

    def test_perf001_catches_hot_mousemove_reflow_and_allows_memoized_transform(self) -> None:
        """/* REQ-PERF-001: `wingbox gate --checks quality` detects forced synchronous layout / DOM
        thrashing in high-frequency pointer/scroll handlers and loops (`PERF001`) while staying silent
        when DOM updates and layout reads are guarded by target-change checks with CSS transforms. */"""
        bad_js = """
        function positionTip(x, y) {
          const box = tip.getBoundingClientRect();
          tip.style.left = (x + box.width) + "px";
          tip.style.top = y + "px";
        }
        canvas.addEventListener("mousemove", (ev) => {
          const n = nodeAt(ev.clientX, ev.clientY);
          if (!n) return;
          tip.replaceChildren();
          tip.append(n.label);
          tip.style.display = "block";
          positionTip(ev.clientX, ev.clientY);
        });
        function resizeCards(cards) {
          for (const card of cards) {
            card.style.height = "auto";
            const h = card.offsetHeight;
            card.style.width = h + "px";
          }
        }
        """
        hits = perf_checks.detect_perf_hotspots("src/ui/tooltip.ts", bad_js, "ts")
        kinds = {(h.rule_id, h.kind) for h in hits}
        self.assertIn(("PERF001", "hot-handler-reflow"), kinds)
        self.assertIn(("PERF001", "loop-layout-thrash"), kinds)

        good_js = """
        let tipTarget = null, tipW = 0, tipH = 0;
        function positionTip(x, y) {
          tip.style.transform = `translate3d(${x - tipW}px, ${y - tipH}px, 0)`;
        }
        canvas.addEventListener("mousemove", (ev) => {
          if (turn || pan3d) return;
          const n = nodeAt(ev.clientX, ev.clientY);
          if (!n) return;
          if (n !== tipTarget) {
            tipTarget = n;
            tip.replaceChildren();
            tip.append(n.label);
            tip.style.display = "block";
            const box = tip.getBoundingClientRect();
            tipW = box.width;
            tipH = box.height;
          }
          positionTip(ev.clientX, ev.clientY);
        });
        """
        good_hits = perf_checks.detect_perf_hotspots("src/ui/tooltip.ts", good_js, "ts")
        self.assertEqual(good_hits, ())

    def test_perf002_catches_unbatched_canvas_loops_and_allows_batched_cached_code(self) -> None:
        """/* REQ-PERF-002: `wingbox gate --checks quality` detects unbatched Canvas 2D draw calls,
        uncached `measureText()`, and per-item gradient allocations inside collection loops (`PERF002`)
        across JS/TS modules and inline HTML `<script>` blocks, while accepting chunk-batched and
        cached implementations. */"""
        bad_html = """<!doctype html>
        <html><body><canvas id="c"></canvas><script>
        const ctx = canvas.getContext("2d");
        function drawLinks(links) {
          ctx.beginPath();
          links.forEach((l) => {
            ctx.moveTo(l.x0, l.y0);
            ctx.lineTo(l.x1, l.y1);
          });
          ctx.stroke();
        }
        function drawNodes(nodes) {
          for (const n of nodes) {
            const g = ctx.createRadialGradient(n.x, n.y, 1, n.x, n.y, n.r * 3);
            ctx.fillStyle = g;
            ctx.beginPath();
            ctx.arc(n.x, n.y, n.r, 0, 6.2832);
            ctx.fill();
            const w = ctx.measureText(n.label).width;
            ctx.fillText(n.label, n.x + w * 0.5, n.y);
          }
          ctx.beginPath();
          for (const n of nodes) {
            ctx.moveTo(n.x + n.r, n.y);
            ctx.arc(n.x, n.y, n.r, 0, 6.2832);
          }
          ctx.fill();
        }
        </script></body></html>
        """
        hits = perf_checks.detect_perf_hotspots("assets/map.html", bad_html, "html")
        kinds = {(h.rule_id, h.kind) for h in hits}
        self.assertIn(("PERF002", "canvas-multipath-loop"), kinds)
        self.assertIn(("PERF002", "canvas-measure-text-loop"), kinds)
        self.assertIn(("PERF002", "canvas-gradient-loop"), kinds)

        good_html = """<!doctype html>
        <html><body><canvas id="c"></canvas><script>
        const ctx = canvas.getContext("2d", { alpha: false });
        const widthCache = new Map();
        function measureCached(font, text) {
          let w = widthCache.get(font + text);
          if (w === undefined) {
            ctx.font = font;
            w = ctx.measureText(text).width;
            widthCache.set(font + text, w);
          }
          return w;
        }
        function drawFast(nodes) {
          ctx.fillStyle = "#f0f9ff";
          ctx.strokeStyle = "#0284c7";
          for (let i = 0; i < nodes.length; i++) {
            const n = nodes[i];
            ctx.beginPath();
            ctx.arc(n.x, n.y, n.r, 0, 6.2832);
            ctx.fill();
            ctx.stroke();
          }
          for (const n of nodes) {
            ctx.beginPath();
            ctx.moveTo(n.x, n.y);
            ctx.lineTo(n.x + 10, n.y + 10);
            ctx.stroke();
          }
          for (const n of nodes) {
            const w = measureCached("12px monospace", n.label);
            ctx.fillText(n.label, n.x + w, n.y);
          }
        }
        </script></body></html>
        """
        good_hits = perf_checks.detect_perf_hotspots("assets/map.html", good_html, "html")
        self.assertEqual(good_hits, ())

    def test_perf_rules_integrate_with_quality_gate_and_template_asset(self) -> None:
        """/* REQ-PERF-003: `PERF001` and `PERF002` findings flow through `analyze_quality` and
        `wingbox gate --checks quality`, and Wingbox's own `map_template.html` passes with zero
        `PERF001`/`PERF002` regressions. */"""
        tpl_path = os.path.join(ROOT, "src", "wingbox", "assets", "map_template.html")
        with open(tpl_path, "r", encoding="utf-8") as fh:
            tpl_txt = fh.read()
        self.assertEqual(
            perf_checks.detect_perf_hotspots("src/wingbox/assets/map_template.html", tpl_txt, "html"),
            (),
        )

        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src"), exist_ok=True)
            with open(os.path.join(tmp, "src", "canvas_view.ts"), "w", encoding="utf-8") as fh:
                fh.write(
                    "export function render(ctx: CanvasRenderingContext2D, items: any[]) {\n"
                    "  ctx.beginPath();\n"
                    "  for (const item of items) {\n"
                    "    ctx.moveTo(item.x + item.r, item.y);\n"
                    "    ctx.arc(item.x, item.y, item.r, 0, 6.2832);\n"
                    "  }\n"
                    "  ctx.fill();\n"
                    "}\n"
                )
            with open(os.path.join(tmp, "src", "index.html"), "w", encoding="utf-8") as fh:
                fh.write(
                    "<html><body><script>\n"
                    "el.addEventListener('mousemove', (e) => {\n"
                    "  tip.replaceChildren(e.clientX);\n"
                    "  const r = tip.getBoundingClientRect();\n"
                    "  tip.style.left = r.width + 'px';\n"
                    "});\n"
                    "</script></body></html>\n"
                )
            self.assertEqual(cli.main(["build", tmp]), 0)
            g = code_graph_search.CodeGraph()
            g.load(os.path.join(tmp, ".wingbox", "index.sexp"))
            qrep = quality_metrics.analyze_quality(g, tmp, include_dead=False)
            q_rules = {h.rule_id for h in qrep.perf_hotspots}
            self.assertIn("PERF001", q_rules)
            self.assertIn("PERF002", q_rules)

            gate_res = quality_gates.run_quality_gates(
                tmp, checks=("quality",), fail_on="error", use_cache=False
            )
            gate_rules = {f.rule_id for f in gate_res.findings}
            self.assertIn("PERF001", gate_rules)
            self.assertIn("PERF002", gate_rules)


if __name__ == "__main__":
    unittest.main()
