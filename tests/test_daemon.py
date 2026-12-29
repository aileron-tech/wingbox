"""Tests for the unified Wingbox persistent daemon (stdio, Unix socket, and HTTP/HTTPS RPC)."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import os
from pathlib import Path
import socket
import socketserver
import threading
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = str(ROOT / "src")
DAEMON_SRC_DIR = str(ROOT / "packages" / "wingbox-daemon" / "src")
TEST_ENV = {
    **os.environ,
    "PYTHONPATH": os.pathsep.join([SRC_DIR, DAEMON_SRC_DIR]),
}


def _short_sock_path() -> tuple[tempfile.TemporaryDirectory[str], Path]:
    tmp = tempfile.TemporaryDirectory(prefix="wbd-", dir=None if os.name == "nt" else "/tmp")
    return tmp, Path(tmp.name) / "d.sock"


def _unix_send_many(sock_path: Path, requests: list[dict[str, object]]) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(5.0)
        s.connect(str(sock_path))
        rfile = s.makefile("r", encoding="utf-8")
        wfile = s.makefile("w", encoding="utf-8")
        for req in requests:
            wfile.write(json.dumps(req, separators=(",", ":")) + "\n")
            wfile.flush()
            line = rfile.readline()
            out.append(json.loads(line))
        rfile.close()
        wfile.close()
    return out


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class WingboxDaemonTest(unittest.TestCase):
    def test_http_startup_does_not_require_reverse_dns(self) -> None:
        """/* REQ-DAEMON-004: binding the local HTTP listener does not wait for a reverse DNS lookup. */"""
        with patch.object(sys, "path", [SRC_DIR, DAEMON_SRC_DIR, *sys.path]):
            from wingbox_daemon.server import _DaemonController, _make_http_server

        controller = _DaemonController(Path("unused.sock"), "127.0.0.1:0", None, None, None)
        with patch.object(socket, "getfqdn", side_effect=AssertionError("reverse DNS during bind")):
            with _make_http_server(controller) as server:
                self.assertEqual("127.0.0.1", server.server_name)
                self.assertGreater(server.server_port, 0)
                self.assertEqual(server.socket.getsockname()[1], server.server_port)

    def test_daemon_stdio_rpc_and_in_process_cli(self) -> None:
        """/* REQ-DAEMON-001: `wingbox daemon --stdio` serves ping (with pid and bin), BehaviorIR extraction, and mutex-guarded in-process CLI dispatch with cwd/stdin/stdout/stderr capture and clean shutdown. */"""
        proc = subprocess.Popen(
            [sys.executable, "-m", "wingbox", "daemon", "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=TEST_ENV,
        )
        assert proc.stdin is not None and proc.stdout is not None

        def send(payload: dict[str, object]) -> dict[str, object]:
            proc.stdin.write(json.dumps(payload) + "\n")
            proc.stdin.flush()
            return json.loads(proc.stdout.readline())

        r_ping = send({"id": "p1", "action": "ping"})
        self.assertTrue(r_ping["ok"])
        self.assertIsInstance(r_ping["pid"], int)
        self.assertIsInstance(r_ping["bin"], str)
        self.assertTrue(len(str(r_ping["bin"])) > 0)

        r_ver = send({"id": "c1", "action": "cli", "args": ["--version"]})
        self.assertTrue(r_ver["ok"])
        self.assertEqual(r_ver["exitCode"], 0)
        self.assertIn("wingbox ", str(r_ver["stdout"]))

        # In-process `inspect --check behavior --json -` with stdin
        with tempfile.TemporaryDirectory() as proj:
            r_insp = send({
                "id": "c2",
                "action": "cli",
                "cwd": proj,
                "args": ["inspect", "--check", "behavior", "--json", "-"],
                "stdin": json.dumps({"buf.ts": "class C { n = 0; inc() { this.n += 1; } }\n"}),
            })
            self.assertTrue(r_insp["ok"])
            self.assertEqual(r_insp["exitCode"], 0, r_insp.get("stderr"))
            parsed = json.loads(str(r_insp["stdout"]))
            self.assertEqual(parsed["status"], "inspected")

        # Recursive daemon command is rejected cleanly
        r_block = send({"id": "c3", "action": "cli", "args": ["daemon", "status"]})
        self.assertFalse(r_block["ok"])

        r_down = send({"id": "q1", "action": "shutdown"})
        self.assertTrue(r_down["ok"])
        rc = proc.wait(timeout=5)
        proc.stdin.close()
        proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()
        self.assertEqual(rc, 0)

    def test_unix_socket_daemon_lifecycle_concurrency_and_cli(self) -> None:
        """/* REQ-DAEMON-002: `wingbox daemon start|status|stop --socket PATH` manages a detached Unix socket daemon idempotently, cleans stale sockets, serves sequential and concurrent RPC calls (ping, extract_files, cli), and unlinks socket/pid cleanly on stop. */"""
        if not hasattr(socketserver, "ThreadingUnixStreamServer"):
            start = subprocess.run([sys.executable, "-m", "wingbox", "daemon", "start"],
                                   capture_output=True, text=True, timeout=15, env=TEST_ENV)
            self.assertEqual(2, start.returncode, start.stderr)
            self.assertIn("Unix sockets are unavailable", start.stderr)
            self.assertIn("wingbox daemon --stdio", start.stderr)
            return
        tmp, sock = _short_sock_path()
        self.addCleanup(tmp.cleanup)
        # Plant a stale socket file to verify automatic stale cleanup.
        sock.write_text("stale", encoding="utf-8")

        try:
            start1 = subprocess.run(
                [sys.executable, "-m", "wingbox", "daemon", "start", "--socket", str(sock)],
                capture_output=True,
                text=True,
                timeout=15,
                env=TEST_ENV,
            )
            self.assertEqual(start1.returncode, 0, start1.stderr)
            d1 = json.loads(start1.stdout)
            self.assertTrue(d1["ok"])
            self.assertEqual(d1["status"], "started")
            pid1 = d1["pid"]

            # Idempotent second start
            start2 = subprocess.run(
                [sys.executable, "-m", "wingbox", "daemon", "start", "--socket", str(sock)],
                capture_output=True,
                text=True,
                timeout=15,
                env=TEST_ENV,
            )
            self.assertEqual(start2.returncode, 0, start2.stderr)
            d2 = json.loads(start2.stdout)
            self.assertEqual(d2["status"], "already_running")
            self.assertEqual(d2["pid"], pid1)

            # Status reports running
            st = subprocess.run(
                [sys.executable, "-m", "wingbox", "daemon", "status", "--socket", str(sock)],
                capture_output=True,
                text=True,
                timeout=10,
                env=TEST_ENV,
            )
            self.assertEqual(st.returncode, 0, st.stderr)
            self.assertTrue(json.loads(st.stdout)["running"])

            # Sequential requests over one persistent connection
            resps = _unix_send_many(
                sock,
                [
                    {"id": "s1", "action": "ping"},
                    {
                        "id": "s2",
                        "action": "extract_files",
                        "files": {
                            "a.ts": "export function trim(s: string) { return s.trim(); }\n",
                            "b.py": "def inc(n):\n    return n + 1\n",
                        },
                    },
                    {"id": "s3", "action": "cli", "args": ["--version"]},
                ],
            )
            self.assertEqual([r["id"] for r in resps], ["s1", "s2", "s3"])
            self.assertTrue(all(r["ok"] for r in resps))
            self.assertEqual(len(resps[1]["modules"]), 2)
            self.assertEqual(resps[2]["exitCode"], 0)
            self.assertIn("wingbox ", str(resps[2]["stdout"]))

            # Concurrent clients hammering both extract_source and cli simultaneously
            def worker(idx: int) -> bool:
                r = _unix_send_many(
                    sock,
                    [
                        {
                            "id": f"par-ir-{idx}",
                            "action": "extract_source",
                            "path": f"f{idx}.ts",
                            "source": f"export function f{idx}(x: number) {{ return x + {idx}; }}\n",
                        },
                        {"id": f"par-cli-{idx}", "action": "cli", "args": ["--version"]},
                    ],
                )
                return bool(r[0]["ok"] and len(r[0]["modules"]) == 1 and r[1]["ok"] and r[1]["exitCode"] == 0)

            with ThreadPoolExecutor(max_workers=6) as pool:
                results = list(pool.map(worker, range(12)))
            self.assertTrue(all(results))

            # Clean stop unlinks socket + pid
            stop = subprocess.run(
                [sys.executable, "-m", "wingbox", "daemon", "stop", "--socket", str(sock)],
                capture_output=True,
                text=True,
                timeout=10,
                env=TEST_ENV,
            )
            self.assertEqual(stop.returncode, 0, stop.stderr)
            self.assertFalse(sock.exists())

            st_after = subprocess.run(
                [sys.executable, "-m", "wingbox", "daemon", "status", "--socket", str(sock)],
                capture_output=True,
                text=True,
                timeout=10,
                env=TEST_ENV,
            )
            self.assertEqual(st_after.returncode, 1)
            self.assertFalse(json.loads(st_after.stdout)["running"])
        finally:
            subprocess.run(
                [sys.executable, "-m", "wingbox", "daemon", "stop", "--socket", str(sock)],
                capture_output=True,
                text=True,
                timeout=5,
                env=TEST_ENV,
            )

    def test_http_daemon_transport_with_bearer_auth(self) -> None:
        """/* REQ-DAEMON-003: `wingbox daemon start --http HOST:PORT --token TOK` serves GET /health and POST /rpc with Bearer authentication using the exact same JSON-RPC protocol as the Unix socket. */"""
        tmp, sock = _short_sock_path()
        self.addCleanup(tmp.cleanup)
        port = _free_loopback_port()
        token = "test-daemon-secret-token"

        if not hasattr(socketserver, "ThreadingUnixStreamServer"):
            # Exercise the same HTTP handler without a Unix control socket.
            with patch.object(sys, "path", [SRC_DIR, DAEMON_SRC_DIR, *sys.path]):
                from wingbox_daemon.server import _DaemonController, _make_http_server

            controller = _DaemonController(sock, "127.0.0.1:0", None, None, token)
            with _make_http_server(controller) as server:
                thread = threading.Thread(target=server.serve_forever)
                thread.start()
                try:
                    self._assert_http_rpc(server.server_port, token)
                finally:
                    server.shutdown()
                    thread.join(timeout=5)
                self.assertFalse(thread.is_alive())
            return

        try:
            start = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "wingbox",
                    "daemon",
                    "start",
                    "--socket",
                    str(sock),
                    "--http",
                    f"127.0.0.1:{port}",
                    "--token",
                    token,
                ],
                capture_output=True,
                text=True,
                timeout=15,
                env=TEST_ENV,
            )
            self.assertEqual(start.returncode, 0, start.stderr)

            self._assert_http_rpc(port, token)
        finally:
            subprocess.run(
                [sys.executable, "-m", "wingbox", "daemon", "stop", "--socket", str(sock)],
                capture_output=True,
                text=True,
                timeout=5,
                env=TEST_ENV,
            )

    def _assert_http_rpc(self, port: int, token: str) -> None:
        # GET /health works without auth
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/health")
        r_health = conn.getresponse()
        body_health = json.loads(r_health.read().decode("utf-8"))
        conn.close()
        self.assertEqual(r_health.status, 200)
        self.assertTrue(body_health["ok"])
        self.assertEqual(body_health["version"], "behavior-ir-v1")

        # POST /rpc without token -> 401
        payload = json.dumps({"id": "h1", "action": "ping"}).encode("utf-8")
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("POST", "/rpc", body=payload, headers={"Content-Type": "application/json"})
        r_unauth = conn.getresponse()
        r_unauth.read()
        conn.close()
        self.assertEqual(r_unauth.status, 401)

        # POST /rpc with valid Bearer token -> 200 for extract_source and cli
        extract_body = json.dumps({
            "id": "h2",
            "action": "extract_source",
            "path": "rem.py",
            "source": "def sub(a, b):\n    return a - b\n",
        }).encode("utf-8")
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request(
            "POST",
            "/rpc",
            body=extract_body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            },
        )
        r_ext = conn.getresponse()
        d_ext = json.loads(r_ext.read().decode("utf-8"))
        conn.close()
        self.assertEqual(r_ext.status, 200)
        self.assertTrue(d_ext["ok"])
        self.assertEqual(d_ext["id"], "h2")
        self.assertEqual(len(d_ext["modules"]), 1)

        cli_body = json.dumps({"id": "h3", "action": "cli", "args": ["--version"]}).encode("utf-8")
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request(
            "POST",
            "/rpc",
            body=cli_body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            },
        )
        r_cli = conn.getresponse()
        d_cli = json.loads(r_cli.read().decode("utf-8"))
        conn.close()
        self.assertEqual(r_cli.status, 200)
        self.assertTrue(d_cli["ok"])
        self.assertEqual(d_cli["exitCode"], 0)
        self.assertIn("wingbox ", d_cli["stdout"])


if __name__ == "__main__":
    unittest.main()
