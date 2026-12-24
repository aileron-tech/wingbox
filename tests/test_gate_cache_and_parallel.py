"""Unit tests for GateCache (SHA-256 per-file & snapshot caching), symlink refusal,
regex comment stripping, and `--jobs N` vs `--jobs 1` byte-identical determinism."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
SRC_DIR = REPO_ROOT / "src"
for p in (str(SRC_DIR), str(SCRIPTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import gate_cache  # noqa: E402
import gate_watch  # noqa: E402
import quality_gate_formats  # noqa: E402
import quality_gates  # noqa: E402
from architecture import overlay_imports  # noqa: E402


def _run_wingbox(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{SRC_DIR}{os.pathsep}{existing}" if existing else str(SRC_DIR)
    return subprocess.run(
        [sys.executable, "-m", "wingbox", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=60,
    )


def _init_git_repo(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=str(root), check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(root), check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(root), check=True)
    subprocess.run(["git", "add", "."], cwd=str(root), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(root), check=True)


class GateCacheUnitTest(unittest.TestCase):
    def test_sha256_invalidation_only_recomputes_changed_file(self) -> None:
        """/* REQ-GATE-PERF-001: GateCache persists per-file sections keyed by content SHA-256 so modifying one file (even with unchanged byte size) invalidates only that file while untouched files hit cache. */"""
        with tempfile.TemporaryDirectory(prefix="wb-cache-") as tmp:
            root = Path(tmp)
            (root / ".wingbox").mkdir()
            (root / "a.ts").write_text("export const a = 1;\n", encoding="utf-8")
            (root / "b.ts").write_text("export const b = 2;\n", encoding="utf-8")

            c1 = gate_cache.GateCache.load(str(root))
            sha_a1 = c1.file_sha256("a.ts")
            sha_b1 = c1.file_sha256("b.ts")
            self.assertIsNotNone(sha_a1)
            self.assertIsNotNone(sha_b1)
            c1.put_section("a.ts", sha_a1, "quality:v1", {"ok": 1})
            c1.put_section("b.ts", sha_b1, "quality:v1", {"ok": 2})
            self.assertTrue(c1.save())

            # Modify only a.ts (same size! ensures SHA-256 catches within 2s safety window)
            (root / "a.ts").write_text("export const a = 9;\n", encoding="utf-8")

            c2 = gate_cache.GateCache.load(str(root))
            sha_a2 = c2.file_sha256("a.ts")
            sha_b2 = c2.file_sha256("b.ts")
            self.assertNotEqual(sha_a1, sha_a2)
            self.assertEqual(sha_b1, sha_b2)
            # Changed file misses cache; untouched file hits cache
            self.assertIsNone(c2.get_section("a.ts", sha_a2, "quality:v1"))
            self.assertEqual({"ok": 2}, c2.get_section("b.ts", sha_b2, "quality:v1"))

    def test_refuses_symlinked_wingbox_dir_and_target(self) -> None:
        """/* REQ-GATE-PERF-002: GateCache.save and save_verified_snapshot refuse to write when .wingbox or the target cache/snapshot file is a symlink, leaving external targets untouched. */"""
        with tempfile.TemporaryDirectory(prefix="wb-sym-") as tmp:
            base = Path(tmp)
            outside = base / "outside"
            outside.mkdir()
            repo = base / "repo"
            repo.mkdir()
            (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
            gc = gate_cache.GateCache.load(str(repo))
            sha = gc.file_sha256("a.py")
            gc.put_section("a.py", sha, "test", [1])
            try:
                os.symlink(str(outside), str(repo / ".wingbox"), target_is_directory=True)
            except (OSError, NotImplementedError):
                # Fallback when OS disallows unprivileged symlink creation: verify symlink guard directly.
                with unittest.mock.patch.object(os.path, "islink", return_value=True):
                    self.assertFalse(gc.save())
                    self.assertFalse(
                        gate_cache.save_verified_snapshot(str(repo), "opts", gc, ["a.py"], {"status": "pass"})
                    )
                return

            self.assertFalse(gc.save())
            self.assertFalse((outside / "cache.gate.json").exists())
            self.assertFalse(
                gate_cache.save_verified_snapshot(str(repo), "opts", gc, ["a.py"], {"status": "pass"})
            )
            self.assertFalse((outside / "cache.gate-snapshot.json").exists())

            # Real .wingbox dir, but symlinked cache and snapshot files
            (repo / ".wingbox").unlink()
            (repo / ".wingbox").mkdir()
            escape_file = outside / "pwned.json"
            escape_snap = outside / "pwned-snap.json"
            try:
                os.symlink(str(escape_file), str(repo / ".wingbox" / "cache.gate.json"))
                os.symlink(str(escape_snap), str(repo / ".wingbox" / "cache.gate-snapshot.json"))
            except (OSError, NotImplementedError):
                return
            self.assertFalse(gc.save())
            self.assertFalse(escape_file.exists())
            self.assertFalse(
                gate_cache.save_verified_snapshot(str(repo), "opts", gc, ["a.py"], {"status": "pass"})
            )
            self.assertFalse(escape_snap.exists())

    def test_strip_c_comments_preserve_lines_handles_strings_and_attributes(self) -> None:
        """/* REQ-GATE-PERF-003: strip_c_comments_preserve_lines strips line, block, and optional hash comments while preserving line counts, string/template literals, and PHP attributes. */"""
        src = (
            'const url = "https://example.com/*not-a-comment*/"; // strip me\n'
            "/* multi\nline */\n"
            "const x = `hello // keep`;\n"
        )
        out = overlay_imports.strip_c_comments_preserve_lines(src)
        self.assertEqual(src.count("\n"), out.count("\n"))
        self.assertIn("https://example.com/*not-a-comment*/", out)
        self.assertIn("`hello // keep`", out)
        self.assertNotIn("strip me", out)
        self.assertNotIn("multi", out)

        php = "#[Route('/api')] # real comment\n$a = 1;\n"
        out_php = overlay_imports.strip_c_comments_preserve_lines(php, hash_comments=True)
        self.assertIn("#[Route('/api')]", out_php)
        self.assertNotIn("real comment", out_php)

    def test_merkle_tree_diff_prunes_unchanged_subtrees_and_ignores_cache(self) -> None:
        """/* REQ-GATE-PERF-004: build_merkle_tree and diff_merkle_trees ignore .wingbox cache artifacts, keep unchanged subtree directory hashes identical, and report exact added, modified, deleted files and changed directories. */"""
        with tempfile.TemporaryDirectory(prefix="wb-merkle-") as tmp:
            root = Path(tmp)
            (root / ".wingbox").mkdir()
            (root / ".wingbox" / "index.sexp").write_text("(index)\n", encoding="utf-8")
            (root / "pkg_a").mkdir()
            (root / "pkg_b").mkdir()
            (root / "pkg_a" / "a1.ts").write_text("export const a1 = 1;\n", encoding="utf-8")
            (root / "pkg_b" / "b1.ts").write_text("export const b1 = 1;\n", encoding="utf-8")

            t1 = gate_cache.build_merkle_tree(str(root))
            # Writing cache artifacts under .wingbox/ MUST NOT change Merkle root
            (root / ".wingbox" / "cache.gate.json").write_text('{"schema": 4}', encoding="utf-8")
            (root / ".wingbox" / "cache.gate-snapshot.json").write_text('{"schema": 4}', encoding="utf-8")
            t2 = gate_cache.build_merkle_tree(str(root), prev_files=t1.files)
            self.assertEqual(t1.root_hash, t2.root_hash)
            self.assertEqual(gate_cache.MerkleDiff((), (), (), ()), gate_cache.diff_merkle_trees(t1, t2))

            # Modify 1 file in pkg_a, add 1 file in pkg_a -> pkg_b hash MUST stay identical
            (root / "pkg_a" / "a1.ts").write_text("export const a1 = 2;\n", encoding="utf-8")
            (root / "pkg_a" / "a2.ts").write_text("export const a2 = 3;\n", encoding="utf-8")
            t3 = gate_cache.build_merkle_tree(str(root), prev_files=t2.files)
            self.assertNotEqual(t2.root_hash, t3.root_hash)
            self.assertEqual(t2.dir_hashes["pkg_b"], t3.dir_hashes["pkg_b"])
            diff = gate_cache.diff_merkle_trees(t2, t3)
            self.assertEqual(("pkg_a/a2.ts",), diff.added)
            self.assertEqual(("pkg_a/a1.ts",), diff.modified)
            self.assertEqual((), diff.deleted)
            self.assertEqual(("", "pkg_a"), diff.changed_dirs)

            # Delete file in pkg_b
            (root / "pkg_b" / "b1.ts").unlink()
            t4 = gate_cache.build_merkle_tree(str(root), prev_files=t3.files)
            diff_del = gate_cache.diff_merkle_trees(t3, t4)
            self.assertEqual(("pkg_b/b1.ts",), diff_del.deleted)
            self.assertEqual(("", "pkg_b"), diff_del.changed_dirs)

    def test_merkle_snapshot_works_in_non_git_repo_and_invalidates_on_new_file(self) -> None:
        """/* REQ-GATE-PERF-005: Merkle-keyed gate snapshots work in non-git workspaces, serve identical results on warm runs, and invalidate immediately when a new source file is added. */"""
        with tempfile.TemporaryDirectory(prefix="wb-nongit-") as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "src" / "ok.ts").write_text("export const ok = 1;\n", encoding="utf-8")
            built = _run_wingbox(["build", str(root)], root)
            self.assertEqual(0, built.returncode, built.stderr)

            # Cold run writes Merkle snapshot even without .git/
            r1 = quality_gates.run_quality_gates(str(root), checks=["all"], jobs=2, use_cache=True, no_refresh=True)
            self.assertTrue((root / ".wingbox" / "cache.gate-snapshot.json").is_file())
            snap_data = json.loads((root / ".wingbox" / "cache.gate-snapshot.json").read_text(encoding="utf-8"))
            self.assertIn("merkle_root", snap_data)

            # Warm run hits exact Merkle root
            r2 = quality_gates.run_quality_gates(str(root), checks=["all"], jobs=2, use_cache=True, no_refresh=True)
            self.assertEqual(r1.findings, r2.findings)

            # Adding a new file invalidates Merkle root even without .git/
            (root / "src" / "leak.ts").write_text(
                "export function bad(apiKey: string) { console.log('x', apiKey); }\n",
                encoding="utf-8",
            )
            self.assertEqual(0, _run_wingbox(["build", str(root)], root).returncode)
            r3 = quality_gates.run_quality_gates(str(root), checks=["all"], jobs=2, use_cache=True, no_refresh=True)
            self.assertIn("src/leak.ts", r3.checked_files)
            self.assertTrue(any(f.file == "src/leak.ts" and f.rule_id == "SEC006" for f in r3.findings))


class GateParallelDeterminismTest(unittest.TestCase):
    def test_parallel_cold_warm_and_jobs1_are_byte_identical_and_invalidate_on_edit(self) -> None:
        """/* REQ-GATE-PERF-006: parallel cold and warm cached quality gate runs produce JSON (excluding elapsed_ms) and SARIF output byte-identical to sequential --jobs 1 --no-cache runs, and invalidate immediately on source edits. */"""
        with tempfile.TemporaryDirectory(prefix="wb-par-") as tmp:
            root = Path(tmp)
            files: dict[str, str] = {
                "package.json": json.dumps({"name": "demo", "dependencies": {"express": "4.0.0"}}),
            }
            # Create enough files to exercise parallel batching and DUP001 / COMP001 / COMP002 / SEC006 / RISK006
            dup_body = "\n".join(
                [
                    "export function processOrder(items: number[], flag: boolean) {",
                    "  let total = 0;",
                    "  for (const item of items) {",
                    "    if (item > 0 && flag || item > 10 && !flag || item === 5) {",
                    "      total += item * 2;",
                    "    } else {",
                    "      total += item;",
                    "    }",
                    "  }",
                    "  const adjusted = total > 100 ? total - 10 : total + 5;",
                    "  return adjusted * 3;",
                    "}",
                ]
            )
            files["src/dup_a.ts"] = dup_body + "\n"
            files["src/dup_b.ts"] = dup_body.replace("processOrder", "processInvoice") + "\n"
            files["src/sec.ts"] = (
                "export function badLog(apiKey: string) {\n"
                "  console.log('leak', apiKey);\n"
                "}\n"
            )
            for idx in range(70):
                files[f"src/mod_{idx:02d}.ts"] = (
                    f"export function helper_{idx:02d}(n: number): number {{\n"
                    f"  return n + {idx};\n"
                    f"}}\n"
                )
            _init_git_repo(root, files)
            built = _run_wingbox(["build", str(root)], root)
            self.assertEqual(0, built.returncode, built.stderr)

            # 1. Sequential baseline (--jobs 1 --no-cache)
            res_seq = quality_gates.run_quality_gates(
                str(root), checks=["all"], jobs=1, use_cache=False, no_refresh=True
            )
            # 2. Parallel COLD (jobs=4, use_cache=True)
            res_cold = quality_gates.run_quality_gates(
                str(root), checks=["all"], jobs=4, use_cache=True, no_refresh=True
            )
            # 3. Parallel WARM (jobs=4, use_cache=True — hits verified snapshot)
            res_warm = quality_gates.run_quality_gates(
                str(root), checks=["all"], jobs=4, use_cache=True, no_refresh=True
            )

            self.assertTrue((root / ".wingbox" / "cache.gate.json").is_file())
            self.assertTrue((root / ".wingbox" / "cache.gate-snapshot.json").is_file())

            def _norm_json(res: quality_gates.QualityGateResult) -> str:
                raw = json.loads(quality_gate_formats.format_gate_result(res, "json"))
                raw["metrics"].pop("elapsed_ms", None)
                return json.dumps(raw, sort_keys=True)

            self.assertEqual(_norm_json(res_seq), _norm_json(res_cold))
            self.assertEqual(_norm_json(res_seq), _norm_json(res_warm))

            sarif_seq = quality_gate_formats.format_gate_result(res_seq, "sarif")
            sarif_cold = quality_gate_formats.format_gate_result(res_cold, "sarif")
            sarif_warm = quality_gate_formats.format_gate_result(res_warm, "sarif")
            self.assertEqual(sarif_seq, sarif_cold)
            self.assertEqual(sarif_seq, sarif_warm)

            # 4. Edit one file -> snapshot MUST invalidate and detect new RISK006 finding immediately
            (root / "src/mod_00.ts").write_text(
                "import ghostPkg from 'undeclared-ghost-pkg';\n"
                "export function helper_00(n: number): number { return ghostPkg(n); }\n",
                encoding="utf-8",
            )
            res_after = quality_gates.run_quality_gates(
                str(root), checks=["all"], jobs=4, use_cache=True, no_refresh=True
            )
            risk6_pkgs = {
                f.symbol for f in res_after.findings if f.rule_id == "RISK006"
            }
            self.assertIn("undeclared-ghost-pkg", risk6_pkgs)

    def test_cli_jobs_flag_validation(self) -> None:
        """/* REQ-GATE-PERF-007: `wingbox gate` accepts valid `--jobs N` with `--no-cache` without writing cache.gate.json or cache.gate-snapshot.json, and exits 2 on invalid `--jobs` values. */"""
        with tempfile.TemporaryDirectory(prefix="wb-cli-j-") as tmp:
            root = Path(tmp)
            (root / "a.py").write_text("def ok() -> int:\n    return 1\n", encoding="utf-8")
            self.assertEqual(0, _run_wingbox(["build", str(root)], root).returncode)

            ok_run = _run_wingbox(
                ["gate", "--checks", "quality", "--jobs", "2", "--no-cache", "--root", str(root), "--json"],
                root,
            )
            self.assertEqual(0, ok_run.returncode, ok_run.stderr)
            self.assertFalse((root / ".wingbox" / "cache.gate.json").exists())
            self.assertFalse((root / ".wingbox" / "cache.gate-snapshot.json").exists())

            bad_zero = _run_wingbox(["gate", "--jobs", "0", "--root", str(root)], root)
            self.assertEqual(2, bad_zero.returncode)
            bad_str = _run_wingbox(["gate", "--jobs", "abc", "--root", str(root)], root)
            self.assertEqual(2, bad_str.returncode)


class RealtimeWatchAndMcpTest(unittest.TestCase):
    def test_execution_watch(self) -> None:
        """/* REQ-GATE-PERF-011: Follow only complete runtime observations and rebind them after rebuilding. */"""
        import hashlib
        import re
        with tempfile.TemporaryDirectory(prefix="wb-execution-") as tmp:
            root = Path(tmp)
            code = "class App { run(){if(this.active)this.bus.send()} }"
            _init_git_repo(root, {"app.ts": code})
            built = _run_wingbox(["build", "."], root)
            self.assertEqual(0, built.returncode, built.stderr)
            index = root / ".wingbox/index.sexp"
            log = root / ".wingbox/graph-runtime.sexp"
            graph = index.read_text()
            tree, commit = re.findall(r"built-from :tree (\w+) :commit (\w+)", graph)[0]
            key = hashlib.sha256(b"app.ts").hexdigest()
            digest = hashlib.sha256(code.encode()).hexdigest()
            event = (f"(execution {tree} {commit} {key} {digest} 12345678-0000-0000-0000-000000000000 "
                     "control 123 quickjs resolved invoke:run branch:1:21:true effect:this.bus.send)\n")
            log.write_text(event)
            ready = _run_wingbox(["watch", ".", "--ndjson", "--once"], root)
            summary = json.loads(ready.stdout)["runtime"]
            self.assertEqual(summary["matched"], 1)
            self.assertEqual(summary["movements"][-1]["to"], "effect:this.bus.send")
            env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(SRC_DIR), str(SCRIPTS_DIR)]))
            with subprocess.Popen([sys.executable, "-m", "wingbox", "watch", ".", "--ndjson", "--interval",
                                   "80", "--max-events", "2"], cwd=root, env=env, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True) as proc:
                watchdog = threading.Timer(20, proc.kill)
                watchdog.start()
                try:
                    assert proc.stdout is not None
                    self.assertEqual(json.loads(proc.stdout.readline())["event"], "ready")
                    with log.open("a") as stream:
                        stream.write(event.replace("control", "variant").rstrip())
                        stream.flush()
                        time.sleep(0.25)
                        stream.write("\n")
                    update = json.loads(proc.stdout.readline())
                    self.assertEqual(update["runtime"]["matched"], 2)
                    self.assertEqual(update["runtime"]["movements"][-1]["count"], 2)
                    self.assertEqual(update["changed"]["modified"], [])
                finally:
                    watchdog.cancel()
                    if proc.poll() is None:
                        proc.terminate()
            before = log.read_bytes()
            (root / "app.ts").write_text(code.replace("this.active", "!this.active"))
            rebuilt = _run_wingbox(["build", "."], root)
            self.assertIn("0 current, 2 historical", rebuilt.stdout + rebuilt.stderr)
            summary = json.loads(_run_wingbox(["watch", ".", "--ndjson", "--once"], root).stdout)["runtime"]
            self.assertEqual((summary["matched"],summary["historical"],summary["movements"]), (0,2,[]))
            self.assertEqual(log.read_bytes(), before)

    def test_realtime_session_memory_hit_and_incremental_1hop_merge(self) -> None:
        """/* REQ-GATE-PERF-008: RealtimeGateSession serves unchanged polls via memory_hit and on a single-file edit re-evaluates incrementally over the changed file and its 1-hop reverse-import dependents. */"""
        with tempfile.TemporaryDirectory(prefix="wb-rt-") as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "src" / "leaf.ts").write_text("export function leaf(x: number) { return x + 1; }\n", encoding="utf-8")
            (root / "src" / "caller.ts").write_text(
                "import { leaf } from './leaf';\nexport function run(x: number) { return leaf(x); }\n",
                encoding="utf-8",
            )
            built = _run_wingbox(["build", str(root)], root)
            self.assertEqual(0, built.returncode, built.stderr)

            import code_graph_search
            g = code_graph_search.CodeGraph()
            g.load(str(root / ".wingbox" / "index.sexp"), str(root))

            session = gate_watch.RealtimeGateSession(str(root))
            u1 = session.evaluate(preloaded_graph=g, checks=["all"], use_cache=True)
            self.assertEqual("full", u1.mode)

            # Unchanged poll -> instant memory_hit
            u2 = session.evaluate(preloaded_graph=g, checks=["all"], use_cache=True)
            self.assertEqual("memory_hit", u2.mode)
            self.assertEqual(u1.result.findings, u2.result.findings)

            # Edit 1 file -> incremental mode, impacts leaf.ts + 1-hop caller.ts, detects new SEC006 immediately
            (root / "src" / "leaf.ts").write_text(
                "export function leaf(apiKey: string) { console.log('secret', apiKey); return 1; }\n",
                encoding="utf-8",
            )
            u3 = session.evaluate(preloaded_graph=g, checks=["all"], use_cache=True)
            self.assertEqual("incremental", u3.mode)
            self.assertIn("src/leaf.ts", u3.impacted_files)
            self.assertIn("src/caller.ts", u3.impacted_files)
            self.assertTrue(any(f.file == "src/leaf.ts" and f.rule_id == "SEC006" for f in u3.result.findings))

    def test_cli_watch_ndjson_streams_ready_and_incremental_update(self) -> None:
        """/* REQ-GATE-PERF-009: `wingbox watch --format ndjson` emits a `ready` event under `--once` and streams an incremental `update` event with new findings when a watched file changes. */"""
        with tempfile.TemporaryDirectory(prefix="wb-watch-") as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "src" / "app.ts").write_text("export const ok = 1;\n", encoding="utf-8")
            self.assertEqual(0, _run_wingbox(["build", str(root)], root).returncode)

            # --once emits single `ready` NDJSON event
            once = _run_wingbox(
                ["watch", str(root), "--format", "ndjson", "--once", "--no-refresh"],
                root,
            )
            self.assertEqual(0, once.returncode, once.stderr)
            ev0 = json.loads(once.stdout.strip().splitlines()[0])
            self.assertEqual("ready", ev0["event"])
            self.assertIn("merkle_root", ev0)
            self.assertIn("result", ev0)

            # Live stream: start watch --max-events 2, edit a file after ready, verify `update` event
            env = os.environ.copy()
            env["PYTHONPATH"] = f"{SRC_DIR}{os.pathsep}{env.get('PYTHONPATH', '')}" if env.get("PYTHONPATH") else str(SRC_DIR)
            proc = subprocess.Popen(
                [sys.executable, "-m", "wingbox", "watch", str(root), "--format", "ndjson", "--interval", "100", "--max-events", "2", "--no-refresh"],
                cwd=str(root),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                env=env,
            )
            watchdog = threading.Timer(15.0, proc.kill)
            watchdog.start()
            try:
                assert proc.stdout is not None
                line1 = proc.stdout.readline()
                self.assertTrue(line1, "timed out waiting for watch ready event")
                ev_ready = json.loads(line1)
                self.assertEqual("ready", ev_ready["event"])

                time.sleep(0.15)
                (root / "src" / "app.ts").write_text(
                    "export function bad(apiKey: string) { console.log('leak', apiKey); }\n",
                    encoding="utf-8",
                )
                line2 = proc.stdout.readline()
                self.assertTrue(line2, "timed out waiting for watch update event")
                ev_upd = json.loads(line2)
                self.assertEqual("update", ev_upd["event"])
                self.assertEqual("incremental", ev_upd["mode"])
                self.assertIn("src/app.ts", ev_upd["changed"]["modified"])
                self.assertTrue(
                    any(f["rule_id"] == "SEC006" for f in ev_upd["result"]["findings"])
                )
                proc.wait(timeout=15)
                self.assertEqual(0, proc.returncode)
            finally:
                watchdog.cancel()
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=5)
                if proc.stdout is not None:
                    proc.stdout.close()
                if proc.stderr is not None:
                    proc.stderr.close()

    def test_mcp_watch_flag_serves_quality_gate_from_realtime_session(self) -> None:
        """/* REQ-GATE-PERF-010: `wingbox mcp --watch --watch-interval` serves `quality_gate` from its in-memory RealtimeGateSession and picks up new findings introduced by live file edits between calls. */"""
        with tempfile.TemporaryDirectory(prefix="wb-mcpw-") as tmp:
            root = Path(tmp)
            _init_git_repo(root, {"src/a.ts": "export const a = 1;\n"})
            self.assertEqual(0, _run_wingbox(["build", str(root)], root).returncode)

            req_init = json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}},
            })
            req_gate1 = json.dumps({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "quality_gate", "arguments": {"format": "json"}},
            })
            req_gate2 = json.dumps({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "quality_gate", "arguments": {"format": "json"}},
            })
            env = os.environ.copy()
            env["PYTHONPATH"] = f"{SRC_DIR}{os.pathsep}{env.get('PYTHONPATH', '')}" if env.get("PYTHONPATH") else str(SRC_DIR)
            proc = subprocess.Popen(
                [sys.executable, "-m", "wingbox", "mcp", "--root", str(root), "--watch", "--watch-interval", "100"],
                cwd=str(root),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                env=env,
            )
            watchdog = threading.Timer(30.0, proc.kill)
            watchdog.start()
            try:
                assert proc.stdin is not None and proc.stdout is not None
                proc.stdin.write(f"{req_init}\n{req_gate1}\n")
                proc.stdin.flush()

                reply_init = json.loads(proc.stdout.readline())
                self.assertEqual(1, reply_init["id"])
                reply1 = json.loads(proc.stdout.readline())
                self.assertEqual(2, reply1["id"])
                self.assertFalse(reply1["result"]["isError"], reply1)
                p1 = json.loads(reply1["result"]["content"][0]["text"])
                self.assertFalse(any(f["rule_id"] == "SEC006" for f in p1["findings"]))

                # Live edit while --watch background loop is running
                (root / "src" / "a.ts").write_text(
                    "export function leak(apiKey: string) { console.log('secret', apiKey); }\n",
                    encoding="utf-8",
                )
                time.sleep(0.25)

                proc.stdin.write(f"{req_gate2}\n")
                proc.stdin.flush()
                reply2 = json.loads(proc.stdout.readline())
                self.assertEqual(3, reply2["id"])
                self.assertFalse(reply2["result"]["isError"], reply2)
                p2 = json.loads(reply2["result"]["content"][0]["text"])
                self.assertTrue(
                    any(f["file"] == "src/a.ts" and f["rule_id"] == "SEC006" for f in p2["findings"]),
                    p2["findings"],
                )

                proc.stdin.close()
                proc.wait(timeout=15)
                self.assertEqual(0, proc.returncode)
            finally:
                watchdog.cancel()
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=5)
                if proc.stdin is not None and not proc.stdin.closed:
                    proc.stdin.close()
                if proc.stdout is not None:
                    proc.stdout.close()
                if proc.stderr is not None:
                    proc.stderr.close()


if __name__ == "__main__":
    unittest.main()
