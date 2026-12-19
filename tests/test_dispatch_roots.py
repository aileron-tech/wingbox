"""Tests for configurable service-locator / context-object dispatch resolution (`dispatch_roots`)."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from scripts import dispatch_roots  # noqa: E402
from scripts.architecture.config import ConfigErr, ConfigOk, parse_config  # noqa: E402
from scripts.architecture.library import load_library  # noqa: E402


def _run_wingbox(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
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


def test_scan_dispatch_sites_dot_bracket_and_ignores_comments_and_strings() -> None:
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
    assert found == [
        ("appendMessage", "call", 8),
        ("appendMessage", "call", 9),
        ("appendMessage", "reference", 10),
        ("sendNotice", "call", 11),
    ]


def test_config_accepts_valid_dispatch_roots_and_rejects_invalid() -> None:
    lib = load_library()
    ok = parse_config("version: 2\ndispatch_roots:\n  - ctx.fns\n  - this.services\n", lib)
    assert isinstance(ok, ConfigOk)

    bad_type = parse_config("version: 2\ndispatch_roots: ctx.fns\n", lib)
    assert isinstance(bad_type, ConfigErr)
    assert "dispatch_roots" in bad_type.error

    bad_ident = parse_config("version: 2\ndispatch_roots:\n  - 'ctx fns'\n", lib)
    assert isinstance(bad_ident, ConfigErr)
    assert "dispatch_roots" in bad_ident.error


def test_dispatch_roots_end_to_end_impact_rdeps_and_usages(tmp_path: Path) -> None:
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
    assert build.returncode == 0, build.stdout + build.stderr
    assert "+2 call edges" in build.stdout

    impact = _run_wingbox(tmp_path, "impact", "src/fns/appendMessage.ts")
    assert impact.returncode == 0, impact.stdout + impact.stderr
    assert "src/handlers/alpha.ts" in impact.stdout
    assert "src/handlers/beta.ts" in impact.stdout
    assert "src/handlers/unrelated.ts" not in impact.stdout

    rdeps = _run_wingbox(tmp_path, "rdeps", "src/fns/appendMessage.ts")
    assert rdeps.returncode == 0, rdeps.stdout + rdeps.stderr
    assert "alpha" in rdeps.stdout
    assert "beta" in rdeps.stdout
    assert "unrelated" not in rdeps.stdout

    usages = _run_wingbox(tmp_path, "usages", "appendMessage")
    assert usages.returncode == 0, usages.stdout + usages.stderr
    assert "src/handlers/alpha.ts" in usages.stdout
    assert "src/handlers/beta.ts" in usages.stdout
    assert "call 2:" in usages.stdout
    assert "call 3:" in usages.stdout
    assert "src/handlers/unrelated.ts" not in usages.stdout


def test_dispatch_roots_omitted_is_noop(tmp_path: Path) -> None:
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
    assert build.returncode == 0, build.stdout + build.stderr
    assert "Dispatch roots" not in build.stdout

    impact = _run_wingbox(tmp_path, "impact", "src/fns/appendMessage.ts")
    assert impact.returncode == 0, impact.stdout + impact.stderr
    assert "src/handlers/alpha.ts" not in impact.stdout
