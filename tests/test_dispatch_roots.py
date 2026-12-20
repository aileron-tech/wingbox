"""Tests for configurable service-locator / context-object dispatch resolution (`dispatch_roots`)."""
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

from scripts import dispatch_roots  # noqa: E402
from scripts.architecture.config import ConfigErr, ConfigOk, parse_config  # noqa: E402
from scripts.architecture.library import load_library  # noqa: E402


def _run_wingbox(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    src_path = str(REPO_ROOT / "src")
    prev_py = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{src_path}{os.pathsep}{prev_py}" if prev_py else src_path
    env["WINGBOX_JOBS"] = "1"
    env["WINGBOX_POSITIONS_FILL"] = "0"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "wingbox", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )


class DispatchRootsTests(unittest.TestCase):
    def test_scan_dispatch_sites_dot_bracket_and_ignores_comments_and_strings(self) -> None:
        source = """
// ctx.fns.ignoredInLineComment()
/*
 * ctx.fns.ignoredInBlockComment()
 */
const label = "ctx.fns.ignoredInString()";
export function handle(ctx: any) {
  ctx.fns.appendMessage("chat-1", "hi");
  ctx.fns["appendMessage"]("chat-2", "yo");
  const ref = ctx.fns.appendMessage;
  ctx.fns?.sendNotice("ok");
}
"""
        sites = dispatch_roots.scan_dispatch_sites(source, ("ctx.fns",), "typescript")
        found = [(sym, kind, line) for line, _col, sym, kind in sites]
        self.assertEqual(
            found,
            [
                ("appendMessage", "call", 8),
                ("appendMessage", "call", 9),
                ("appendMessage", "reference", 10),
                ("sendNotice", "call", 11),
            ],
        )

    def test_config_accepts_valid_dispatch_roots_and_rejects_invalid(self) -> None:
        lib = load_library()
        ok = parse_config("version: 2\ndispatch_roots:\n  - ctx.fns\n  - this.services\n", lib)
        self.assertIsInstance(ok, ConfigOk)

        bad_type = parse_config("version: 2\ndispatch_roots: ctx.fns\n", lib)
        self.assertIsInstance(bad_type, ConfigErr)
        self.assertIn("dispatch_roots", bad_type.error)

        bad_ident = parse_config("version: 2\ndispatch_roots:\n  - 'ctx fns'\n", lib)
        self.assertIsInstance(bad_ident, ConfigErr)
        self.assertIn("dispatch_roots", bad_ident.error)

    def test_dispatch_roots_end_to_end_impact_rdeps_and_usages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            (tmp_path / ".wingbox").mkdir(parents=True)
            (tmp_path / "src" / "fns").mkdir(parents=True)
            (tmp_path / "src" / "handlers").mkdir(parents=True)

            (tmp_path / ".wingbox" / "config.yaml").write_text(
                "version: 2\ndispatch_roots:\n  - ctx.fns\n",
                encoding="utf-8",
            )
            (tmp_path / "src" / "fns" / "appendMessage.ts").write_text(
                "export function appendMessage(chatId: string, body: string): string {\n"
                "  return chatId + ':' + body;\n"
                "}\n",
                encoding="utf-8",
            )
            (tmp_path / "src" / "handlers" / "alpha.ts").write_text(
                "export function handleAlpha(ctx: any) {\n"
                "  return ctx.fns.appendMessage('a', 'hello');\n"
                "}\n",
                encoding="utf-8",
            )
            (tmp_path / "src" / "handlers" / "beta.ts").write_text(
                "export function handleBeta(ctx: any) {\n"
                "  // ctx.fns.appendMessage('ignored', 'comment')\n"
                "  return ctx.fns['appendMessage']('b', 'world');\n"
                "}\n",
                encoding="utf-8",
            )
            (tmp_path / "src" / "handlers" / "unrelated.ts").write_text(
                "export function handleOther() {\n"
                "  return 'ctx.fns.appendMessage()';\n"
                "}\n",
                encoding="utf-8",
            )

            build = _run_wingbox(tmp_path, "build", ".")
            self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
            self.assertIn("+2 call edges", build.stdout)

            impact = _run_wingbox(tmp_path, "impact", "src/fns/appendMessage.ts")
            self.assertEqual(impact.returncode, 0, impact.stdout + impact.stderr)
            self.assertIn("src/handlers/alpha.ts", impact.stdout)
            self.assertIn("src/handlers/beta.ts", impact.stdout)
            self.assertNotIn("src/handlers/unrelated.ts", impact.stdout)

            rdeps = _run_wingbox(tmp_path, "rdeps", "src/fns/appendMessage.ts")
            self.assertEqual(rdeps.returncode, 0, rdeps.stdout + rdeps.stderr)
            self.assertIn("alpha", rdeps.stdout)
            self.assertIn("beta", rdeps.stdout)
            self.assertNotIn("unrelated", rdeps.stdout)

            usages = _run_wingbox(tmp_path, "usages", "appendMessage")
            self.assertEqual(usages.returncode, 0, usages.stdout + usages.stderr)
            self.assertIn("src/handlers/alpha.ts", usages.stdout)
            self.assertIn("src/handlers/beta.ts", usages.stdout)
            self.assertIn("call 2:", usages.stdout)
            self.assertIn("call 3:", usages.stdout)
            self.assertNotIn("src/handlers/unrelated.ts", usages.stdout)

    def test_dispatch_roots_omitted_is_noop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            (tmp_path / "src" / "fns").mkdir(parents=True)
            (tmp_path / "src" / "handlers").mkdir(parents=True)
            (tmp_path / "src" / "fns" / "appendMessage.ts").write_text(
                "export function appendMessage(id: string) { return id; }\n",
                encoding="utf-8",
            )
            (tmp_path / "src" / "handlers" / "alpha.ts").write_text(
                "export function handleAlpha(ctx: any) { return ctx.fns.appendMessage('a'); }\n",
                encoding="utf-8",
            )

            build = _run_wingbox(tmp_path, "build", ".")
            self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
            self.assertNotIn("Dispatch roots", build.stdout)

            impact = _run_wingbox(tmp_path, "impact", "src/fns/appendMessage.ts")
            self.assertEqual(impact.returncode, 0, impact.stdout + impact.stderr)
            self.assertNotIn("src/handlers/alpha.ts", impact.stdout)

    def test_two_level_namespaced_dispatch_roots_disambiguates_and_matches_default_exports(self) -> None:
        """/* REQ-DR-002: 2-level namespaced dispatch calls (`ctx.fns.<ns>.<fn>(...)`) resolve both named
        exports and default-exported file-stem handlers (`<ns>/<fn>.ts`), using `<ns>` to disambiguate
        identical symbol names across namespaces. */"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            (tmp_path / ".wingbox").mkdir()
            (tmp_path / ".wingbox" / "config.yaml").write_text(
                "version: 2\ndispatch_roots:\n  - ctx.fns\n",
                encoding="utf-8",
            )
            (tmp_path / "session").mkdir()
            (tmp_path / "agent").mkdir()
            (tmp_path / "worker").mkdir()
            (tmp_path / "ui").mkdir()

            # Hyper-style default export file-stem handler (`session/appendMessage.ts`)
            (tmp_path / "session" / "appendMessage.ts").write_text(
                "export default function appendMessage(ctx: any, msg: string) { return msg; }\n",
                encoding="utf-8",
            )
            # Two colliding `run` handlers in distinct namespaces (`agent/run.ts` vs `worker/run.ts`)
            (tmp_path / "agent" / "run.ts").write_text(
                "export function run(ctx: any) { return ctx.fns.session.appendMessage(ctx, 'hi'); }\n",
                encoding="utf-8",
            )
            (tmp_path / "worker" / "run.ts").write_text(
                "export function run(ctx: any) { return 'worker'; }\n",
                encoding="utf-8",
            )
            (tmp_path / "ui" / "chat.ts").write_text(
                "export function sendChat(ctx: any) {\n"
                "  ctx.fns.agent.run(ctx);\n"
                "  return ctx.fns.session.appendMessage(ctx, 'ui');\n"
                "}\n",
                encoding="utf-8",
            )

            build = _run_wingbox(tmp_path, "build", ".")
            self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
            self.assertIn("+3 call edges", build.stdout)

            # `session/appendMessage.ts` sees BOTH `agent/run.ts` and `ui/chat.ts`
            impact_msg = _run_wingbox(tmp_path, "impact", "session/appendMessage.ts")
            self.assertEqual(impact_msg.returncode, 0, impact_msg.stdout + impact_msg.stderr)
            self.assertIn("agent/run.ts", impact_msg.stdout)
            self.assertIn("ui/chat.ts", impact_msg.stdout)
            self.assertNotIn("worker/run.ts", impact_msg.stdout)

            # `agent/run.ts` sees `ui/chat.ts`, while `worker/run.ts` does NOT!
            impact_agent = _run_wingbox(tmp_path, "impact", "agent/run.ts")
            self.assertIn("ui/chat.ts", impact_agent.stdout)
            impact_worker = _run_wingbox(tmp_path, "impact", "worker/run.ts")
            self.assertNotIn("ui/chat.ts", impact_worker.stdout)


if __name__ == "__main__":
    unittest.main()
