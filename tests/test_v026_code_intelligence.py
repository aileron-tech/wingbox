"""Tests for v0.26.0 zero-LSP static callers/slice, dead code detection, and quality metrics."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT_DIR / "scripts"
SRC_DIR = ROOT_DIR / "src"
for p in (str(SCRIPTS_DIR), str(SRC_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import build_code_graph  # noqa: E402
import code_graph_search  # noqa: E402
import dead_code  # noqa: E402
import quality_gate_formats  # noqa: E402
import quality_gates  # noqa: E402
import quality_metrics  # noqa: E402
import static_calls  # noqa: E402
from wingbox import cli as wingbox_cli  # noqa: E402


def _build_repo(files: dict[str, str], init_git: bool = False) -> tempfile.TemporaryDirectory[str]:
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name)
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    if init_git:
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)
        subprocess.run(["git", "add", "."], cwd=root, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=root, check=True)
    rc = build_code_graph.main(["--root", str(root)])
    assert rc == 0, f"wingbox build failed with rc={rc}"
    return tmp


def _load_graph(root: str) -> code_graph_search.CodeGraph:
    g = code_graph_search.CodeGraph()
    res = g.load(os.path.join(root, ".wingbox", "index.sexp"), root=root)
    assert isinstance(res, code_graph_search.MapLoadOk), f"load failed: {res}"
    return g


class StaticCallsAndSliceTests(unittest.TestCase):
    def test_method_identity(self) -> None:
        """/* REQ-CALL-003: TypeScript method spans, uses, callers and flow share a qualified name across arrow callbacks. */"""
        import contextlib
        import io

        body = {
            1: "import { emit } from './sink';",
            103: "@Managed()",
            104: "export class Queue {",
            413: "  replay() {",
            424: "    [1].map(id => () => this.send(id));",
            426: "  }",
            431: "  private send(id: number): { ok: boolean } {",
            432: "    emit(id);",
            433: "    return { ok: true };",
            434: "  }",
            950: "  async flush() {",
            960: "    this.send(2);",
            971: "    return this.send(3);",
            972: "  }",
            973: "}",
            974: "class Other { send() {} }",
        }
        source = "\n".join(body.get(i, "") for i in range(1, 975))
        with _build_repo({"queue.ts": source, "sink.ts": "export function emit(n: number) {}"}) as root:
            graph = _load_graph(root)
            definitions = code_graph_search.find_function_json(graph, "send")["functions"]
            self.assertEqual([(d["name"], d["line"], d["end_line"]) for d in definitions],
                             [("Queue.send", 431, 434), ("Other.send", 974, 974)])
            for query in ("Queue.send", "queue::Queue.send", "queue.ts::Queue.send"):
                result = static_calls.find_static_callers(graph, root, query, max_depth=2)
                self.assertEqual([(t.start_line, t.end_line) for t in result.targets], [(431, 434)])
                direct = [c for c in result.callers if c.depth == 1]
                self.assertEqual([(c.caller_fn, c.line) for c in direct],
                                 [("Queue.replay", 424), ("Queue.flush", 960), ("Queue.flush", 971)])
                self.assertEqual({c.target_qualified for c in direct}, {"queue::Queue.send"})
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code_graph_search.cmd_flow(graph, "queue", "Queue.replay")
            self.assertIn("queue::Queue.replay queue::Queue.send", out.getvalue())
            self.assertIn(":module-level :incomplete", out.getvalue())
            deps = io.StringIO()
            with contextlib.redirect_stdout(deps):
                code_graph_search.cmd_find_calls(graph, "Queue.send", 1)
            rows = [s for s in deps.getvalue().splitlines() if s.startswith("(calls-module ")]
            self.assertTrue(rows)
            self.assertTrue(all(":incomplete" in s for s in rows))
            answer = code_graph_search.usages_answer(graph, "queue::Queue.send")
            self.assertEqual(answer.line, 431)
            self.assertEqual([u.line for u in answer.sites], [424, 960, 971])


    def test_zero_lsp_callers_and_slice_across_imports_and_dispatch_roots(self) -> None:
        """/* REQ-CALL-001: `wingbox callers` and `wingbox slice` resolve function-to-function call sites
        with exact file:line:col across direct imports, same-file calls, and configured `dispatch_roots`
        without requiring an LSP server. */"""
        files = {
            ".wingbox/config.yaml": "version: 2\ndispatch_roots:\n  - ctx.fns\n",
            "src/chat/messages.ts": (
                "export function formatText(raw: string): string {\n"
                "  return raw.trim();\n"
                "}\n\n"
                "export function appendMessage(chatId: string, text: string): string {\n"
                "  return formatText(text) + ':' + chatId;\n"
                "}\n"
            ),
            "src/chat/handler.ts": (
                "export function handleIncoming(ctx: any, chatId: string, body: string): string {\n"
                "  return ctx.fns.appendMessage(chatId, body);\n"
                "}\n"
            ),
            "src/chat/router.ts": (
                "import { handleIncoming } from './handler';\n\n"
                "export function routeWebhook(ctx: any, payload: any): string {\n"
                "  return handleIncoming(ctx, payload.id, payload.body);\n"
                "}\n"
            ),
        }
        with _build_repo(files) as tmp:
            g = _load_graph(tmp)

            # Direct caller via dispatch_roots (`ctx.fns.appendMessage`) + depth=2 hop to `routeWebhook`
            res_d2 = static_calls.find_static_callers(g, tmp, "appendMessage", max_depth=2)
            self.assertEqual(1, len(res_d2.targets))
            self.assertEqual("src/chat/messages::appendMessage", res_d2.targets[0].qualified)
            caller_fns = {(c.caller_fn, c.depth, c.via, c.file, c.line) for c in res_d2.callers}
            self.assertIn(("handleIncoming", 1, "registry", "src/chat/handler.ts", 2), caller_fns)
            self.assertIn(("routeWebhook", 2, "static", "src/chat/router.ts", 4), caller_fns)

            # Same-file caller (`appendMessage` calls `formatText`)
            fmt_callers = static_calls.find_static_callers(g, tmp, "formatText", max_depth=1)
            self.assertTrue(
                any(c.caller_fn == "appendMessage" and c.via in ("static", "same-file") for c in fmt_callers.callers),
                fmt_callers.callers,
            )

            # Slice includes target source code, caller (`handleIncoming`), and same-file callee (`formatText`)
            sl = static_calls.extract_symbol_slice(g, tmp, "appendMessage", depth=1, with_source=True)
            self.assertEqual(1, len(sl.source_blocks))
            self.assertIn("formatText(text)", sl.source_blocks[0]["code"])
            self.assertTrue(any(c.caller_fn == "handleIncoming" for c in sl.callers))
            self.assertTrue(any(c.target_qualified.endswith("::formatText") for c in sl.callees))

            # Formatters round-trip cleanly
            parsed_callers = json.loads(static_calls.format_callers(res_d2, "json"))
            self.assertEqual(2, parsed_callers["summary"]["total_callers"])
            parsed_slice = json.loads(static_calls.format_slice(sl, "json"))
            self.assertEqual(1, parsed_slice["summary"]["caller_count"])
            self.assertIn("(callers ", static_calls.format_callers(res_d2, "sexp"))
            self.assertIn("Slice:", static_calls.format_slice(sl, "human"))


class DeadCodeDetectorTests(unittest.TestCase):
    def test_dead_exports_respects_callers_dispatch_roots_barrels_and_entrypoints(self) -> None:
        """/* REQ-DEAD-001: `wingbox dead` detects unreferenced and internal-only exported symbols while
        excluding active callers, `dispatch_roots` callers, tests, barrels, and package entrypoints. */"""
        files = {
            ".wingbox/config.yaml": "version: 2\ndispatch_roots:\n  - ctx.fns\n",
            "package.json": json.dumps({"name": "demo", "main": "src/entry.ts"}),
            "src/entry.ts": "export function publicApi(): number { return 1; }\n",
            "src/index.ts": "export { liveHelper } from './util';\n",
            "src/util.ts": (
                "export function liveHelper(x: number): number {\n"
                "  return internalOnly(x) + 1;\n"
                "}\n\n"
                "export function internalOnly(x: number): number {\n"
                "  return x * 2;\n"
                "}\n\n"
                "export function dispatchedFn(x: number): number {\n"
                "  return x + 5;\n"
                "}\n\n"
                "export function completelyDead(x: number): number {\n"
                "  return x - 1;\n"
                "}\n"
            ),
            "src/consumer.ts": (
                "import { liveHelper } from './util';\n"
                "export function runAll(ctx: any, n: number): number {\n"
                "  return liveHelper(n) + ctx.fns.dispatchedFn(n);\n"
                "}\n"
            ),
            "src/main.ts": (
                "import { runAll } from './consumer';\n"
                "export function start(ctx: any): number { return runAll(ctx, 10); }\n"
            ),
        }
        with _build_repo(files) as tmp:
            g = _load_graph(tmp)
            res = dead_code.find_dead_code(g, tmp)
            by_sym = {d.symbol: d.reason for d in res.dead_symbols}

            self.assertEqual("unreferenced", by_sym.get("completelyDead"))
            self.assertEqual("export-only-internal", by_sym.get("internalOnly"))
            # Active callers, dispatch_roots, entrypoints, and barrels must NOT be flagged
            self.assertNotIn("liveHelper", by_sym)
            self.assertNotIn("dispatchedFn", by_sym)
            self.assertNotIn("runAll", by_sym)
            self.assertNotIn("publicApi", by_sym)
            self.assertNotIn("start", by_sym)

            # `--unreferenced-only` hides internal-only exports
            unref = dead_code.find_dead_code(g, tmp, include_internal_only=False)
            self.assertEqual(["completelyDead"], [d.symbol for d in unref.dead_symbols])

            # JSON / S-expr / human formats
            payload = json.loads(dead_code.format_dead_code(res, "json"))
            self.assertEqual(2, payload["summary"]["dead_count"])
            self.assertIn("(dead ", dead_code.format_dead_code(res, "sexp"))
            self.assertIn("completelyDead", dead_code.format_dead_code(res, "human"))

    def test_dead_code_excludes_ambient_and_namespace_referenced_types(self) -> None:
        """/* REQ-DEAD-002: `wingbox dead` excludes PascalCase types/interfaces referenced via ambient or
        namespace type positions in other modules (e.g. `ctx: GlobalContext`, `types.session.Message`)
        while still flagging genuinely unreferenced types. */"""
        files = {
            "src/types/Session.ts": (
                "export interface GlobalContext { id: string }\n"
                "export interface SessionMessage { text: string }\n"
                "export interface UnusedOrphanType { obsolete: boolean }\n"
            ),
            "src/handler.ts": (
                "export function handle(ctx: GlobalContext, msg: types.session.SessionMessage): string {\n"
                "  return ctx.id + msg.text;\n"
                "}\n"
            ),
            "src/main.ts": (
                "import { handle } from './handler';\n"
                "export function start() { return handle; }\n"
            ),
        }
        with _build_repo(files) as tmp:
            g = _load_graph(tmp)
            res = dead_code.find_dead_code(g, tmp)
            dead_syms = {d.symbol for d in res.dead_symbols}
            self.assertIn("UnusedOrphanType", dead_syms)
            self.assertNotIn("GlobalContext", dead_syms)
            self.assertNotIn("SessionMessage", dead_syms)


class ComplexityAndDuplicateQualityTests(unittest.TestCase):
    def test_comp001_comp002_and_dup001_and_quality_gate_family(self) -> None:
        """/* REQ-QUAL-001: `wingbox quality` and `wingbox gate --checks quality` detect mixed boolean
        precedence (`COMP001`), high cyclomatic complexity/deep nesting (`COMP002`), and renamed
        structural code clones (`DUP001`) offline across languages. */"""
        dup_block_a = (
            "export function processOrderA(order: any, flags: any): number {\n"
            "  let total = 0;\n"
            "  if (!order || !order.items) {\n"
            "    return 0;\n"
            "  }\n"
            "  for (const item of order.items) {\n"
            "    const unitPrice = item.price * item.qty;\n"
            "    const discount = flags.vip ? unitPrice * 0.1 : 0;\n"
            "    const tax = (unitPrice - discount) * 0.08;\n"
            "    if (item.taxExempt) {\n"
            "      total += unitPrice - discount;\n"
            "    } else {\n"
            "      total += unitPrice - discount + tax;\n"
            "    }\n"
            "  }\n"
            "  if (flags.roundTotal) {\n"
            "    total = Math.round(total * 100) / 100;\n"
            "  }\n"
            "  return total;\n"
            "}\n"
        )
        # Same structural clone with renamed variables & literals
        dup_block_b = (
            "export function processInvoiceB(invoice: any, opts: any): number {\n"
            "  let sum = 0;\n"
            "  if (!invoice || !invoice.lines) {\n"
            "    return 0;\n"
            "  }\n"
            "  for (const line of invoice.lines) {\n"
            "    const baseCost = line.rate * line.count;\n"
            "    const rebate = opts.member ? baseCost * 0.15 : 0;\n"
            "    const vat = (baseCost - rebate) * 0.2;\n"
            "    if (line.vatFree) {\n"
            "      sum += baseCost - rebate;\n"
            "    } else {\n"
            "      sum += baseCost - rebate + vat;\n"
            "    }\n"
            "  }\n"
            "  if (opts.roundSum) {\n"
            "    sum = Math.round(sum * 100) / 100;\n"
            "  }\n"
            "  return sum;\n"
            "}\n"
        )
        complex_fn = (
            "export function evaluateComplex(a: any, b: any, c: any, d: any, e: any): boolean {\n"
            "  const hazard = a && b || c && d || e;\n"
            "  if (a) {\n"
            "    if (b) {\n"
            "      if (c) {\n"
            "        if (d) {\n"
            "          if (e) {\n"
            "            return hazard;\n"
            "          }\n"
            "        }\n"
            "      }\n"
            "    }\n"
            "  }\n"
            "  let score = 0;\n"
            "  if (a > 1) score += 1;\n"
            "  if (b > 1) score += 1;\n"
            "  if (c > 1) score += 1;\n"
            "  if (d > 1) score += 1;\n"
            "  if (e > 1) score += 1;\n"
            "  if (a > 2) score += 1;\n"
            "  if (b > 2) score += 1;\n"
            "  if (c > 2) score += 1;\n"
            "  if (d > 2) score += 1;\n"
            "  return score > 0 || hazard;\n"
            "}\n"
        )
        files = {
            "src/order_a.ts": dup_block_a,
            "src/invoice_b.ts": dup_block_b,
            "src/complex.ts": complex_fn,
            "src/main.ts": (
                "import { processOrderA } from './order_a';\n"
                "import { processInvoiceB } from './invoice_b';\n"
                "import { evaluateComplex } from './complex';\n"
                "export function main() { return [processOrderA, processInvoiceB, evaluateComplex]; }\n"
            ),
        }
        with _build_repo(files, init_git=True) as tmp:
            g = _load_graph(tmp)
            rep = quality_metrics.analyze_quality(g, tmp)

            # COMP001 caught on src/complex.ts
            self.assertTrue(any(h.file == "src/complex.ts" for h in rep.boolean_hazards), rep.boolean_hazards)
            # COMP002 caught on evaluateComplex (cc >= 15 and nesting >= 5)
            hs = [c for c in rep.complexity_hotspots if c.symbol == "evaluateComplex"]
            self.assertEqual(1, len(hs))
            self.assertGreaterEqual(hs[0].complexity, 15)
            self.assertGreaterEqual(hs[0].max_nesting, 5)
            # DUP001 caught between src/invoice_b.ts and src/order_a.ts despite renamed identifiers
            self.assertTrue(
                any(
                    {d.file_a, d.file_b} == {"src/order_a.ts", "src/invoice_b.ts"}
                    for d in rep.duplicate_blocks
                ),
                rep.duplicate_blocks,
            )

            # Gate integration (`--checks quality`) + markdown fix proposals
            gate_res = quality_gates.run_quality_gates(tmp, checks=["quality"])
            rule_ids = {f.rule_id for f in gate_res.findings}
            self.assertIn("COMP001", rule_ids)
            self.assertIn("COMP002", rule_ids)
            self.assertIn("DUP001", rule_ids)
            md = quality_gate_formats.format_gate_markdown(gate_res)
            self.assertIn("COMP001", md)
            self.assertIn("COMP002", md)
            self.assertIn("DUP001", md)
            self.assertIn("Fix example (", md)

            # CLI smoke test (`wingbox callers`, `wingbox slice`, `wingbox dead`, `wingbox quality`)
            for args in (
                ["callers", "processOrderA", "--root", tmp, "--json", "--no-refresh"],
                ["slice", "evaluateComplex", "--root", tmp, "--json", "--no-refresh"],
                ["dead", "--root", tmp, "--json", "--no-refresh"],
                ["quality", "--root", tmp, "--json", "--no-refresh"],
                ["gate", "--checks", "quality", "--root", tmp, "--no-refresh"],
            ):
                rc = wingbox_cli._run(args)
                self.assertEqual(0, rc, f"CLI failed for {args}")

    def test_anonymous_default_export_multiline_ts_signature_span_and_slice(self) -> None:
        """/* REQ-CALL-002: Anonymous `export default [async] function (...)` handlers with multi-line
        TypeScript object parameter and Promise<{...}> return-type annotations resolve full function body
        spans for `wingbox callers`, `wingbox slice`, and `COMP002` complexity scoring. */"""
        files = {
            ".wingbox/config.yaml": "version: 2\ndispatch_roots:\n  - ctx.fns\n",
            "src/session/scrub.ts": "export default function (ctx: any, s: string) { return s.trim(); }\n",
            "src/session/appendMessage.ts": (
                "export default async function (\n"
                "  ctx: any,\n"
                "  opts: {\n"
                "    id: string;\n"
                "    text: string;\n"
                "  },\n"
                "): Promise<{ ok: boolean }> {\n"
                "  const clean = ctx.fns.session.scrub(ctx, opts.text);\n"
                "  return { ok: clean.length > 0 };\n"
                "}\n"
            ),
            "src/agent/run.ts": (
                "export default async function (ctx: any) {\n"
                "  return await ctx.fns.session.appendMessage(ctx, { id: '1', text: 'hi' });\n"
                "}\n"
            ),
        }
        with _build_repo(files) as tmp:
            g = _load_graph(tmp)
            sl = static_calls.extract_symbol_slice(g, tmp, "session.appendMessage", depth=1, with_source=True)
            self.assertEqual(1, len(sl.targets))
            self.assertEqual(1, sl.targets[0].start_line)
            self.assertEqual(10, sl.targets[0].end_line)
            self.assertEqual(1, len(sl.callers))
            self.assertEqual("run", sl.callers[0].caller_fn)
            self.assertTrue(any(c.target_qualified.endswith("::scrub") for c in sl.callees), sl.callees)


if __name__ == "__main__":
    unittest.main()
