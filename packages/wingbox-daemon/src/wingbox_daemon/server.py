"""Unix-domain socket + optional HTTP/HTTPS JSON-RPC daemon server for Wingbox."""
from __future__ import annotations

from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import os
from pathlib import Path
import signal
import socket
import socketserver
import ssl
import subprocess
import sys
import threading
import time
from typing import Any

from wingbox.daemon import DAEMON_USAGE, handle_rpc_request

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]


@dataclass(frozen=True)
class DaemonOptions:
    action: str
    socket_path: Path
    foreground: bool = False
    http_bind: str | None = None
    tls_cert: str | None = None
    tls_key: str | None = None
    token: str | None = None


def default_socket_path(override: str | None = None) -> Path:
    raw = override or os.environ.get("WINGBOX_DAEMON_SOCKET")
    if raw:
        return Path(os.path.expanduser(raw)).resolve()
    return (Path.home() / ".wingbox" / "daemon.sock").resolve()


def _pid_path(socket_path: Path) -> Path:
    return socket_path.with_suffix(".pid")


def _lock_path(socket_path: Path) -> Path:
    return socket_path.with_suffix(".lock")


def _parse_host_port(spec: str) -> tuple[str, int]:
    s = spec.strip()
    if s.startswith("["):
        end = s.find("]")
        if end < 0 or end + 1 >= len(s) or s[end + 1] != ":":
            raise ValueError(f"invalid --http address {spec!r}; expected HOST:PORT or [IPV6]:PORT")
        host = s[1:end]
        port_str = s[end + 2 :]
    else:
        if ":" not in s:
            raise ValueError(f"invalid --http address {spec!r}; expected HOST:PORT")
        host, port_str = s.rsplit(":", 1)
    try:
        port = int(port_str)
    except ValueError as exc:
        raise ValueError(f"invalid port in --http {spec!r}") from exc
    if not (0 <= port <= 65535):
        raise ValueError(f"port out of range in --http {spec!r}")
    return host or "127.0.0.1", port


def parse_args(args: list[str]) -> DaemonOptions | str:
    if not args:
        return "missing daemon action (expected: start, stop, status)"
    action = args[0]
    if action not in {"start", "stop", "status"}:
        return f"unknown daemon action {action!r} (expected: start, stop, status)"
    socket_override: str | None = None
    foreground = False
    http_bind: str | None = None
    tls_cert: str | None = None
    tls_key: str | None = None
    token: str | None = os.environ.get("WINGBOX_DAEMON_TOKEN") or None

    idx = 1
    while idx < len(args):
        tok = args[idx]
        if tok == "--socket" and idx + 1 < len(args):
            socket_override = args[idx + 1]
            idx += 2
            continue
        if tok.startswith("--socket="):
            socket_override = tok.split("=", 1)[1]
            idx += 1
            continue
        if tok == "--foreground":
            foreground = True
            idx += 1
            continue
        if tok == "--http" and idx + 1 < len(args):
            http_bind = args[idx + 1]
            idx += 2
            continue
        if tok.startswith("--http="):
            http_bind = tok.split("=", 1)[1]
            idx += 1
            continue
        if tok == "--tls-cert" and idx + 1 < len(args):
            tls_cert = args[idx + 1]
            idx += 2
            continue
        if tok.startswith("--tls-cert="):
            tls_cert = tok.split("=", 1)[1]
            idx += 1
            continue
        if tok == "--tls-key" and idx + 1 < len(args):
            tls_key = args[idx + 1]
            idx += 2
            continue
        if tok.startswith("--tls-key="):
            tls_key = tok.split("=", 1)[1]
            idx += 1
            continue
        if tok == "--token" and idx + 1 < len(args):
            token = args[idx + 1]
            idx += 2
            continue
        if tok.startswith("--token="):
            token = tok.split("=", 1)[1]
            idx += 1
            continue
        return f"unknown or incomplete option {tok!r}"

    if bool(tls_cert) != bool(tls_key):
        return "--tls-cert and --tls-key must be provided together"
    if (tls_cert or tls_key) and not http_bind:
        return "--tls-cert/--tls-key require --http HOST:PORT"
    if http_bind is not None:
        try:
            _parse_host_port(http_bind)
        except ValueError as exc:
            return str(exc)

    return DaemonOptions(
        action=action,
        socket_path=default_socket_path(socket_override),
        foreground=foreground,
        http_bind=http_bind,
        tls_cert=tls_cert,
        tls_key=tls_key,
        token=token,
    )


def send_unix_rpc(socket_path: Path, payload: dict[str, Any], timeout: float = 2.0) -> dict[str, Any] | None:
    if not socket_path.exists():
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(str(socket_path))
            line = json.dumps(payload, separators=(",", ":")) + "\n"
            sock.sendall(line.encode("utf-8"))
            chunks: list[bytes] = []
            while True:
                data = sock.recv(65536)
                if not data:
                    break
                chunks.append(data)
                if b"\n" in data:
                    break
            raw = b"".join(chunks).split(b"\n", 1)[0].decode("utf-8").strip()
            if not raw:
                return None
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else None
    except (OSError, ValueError, json.JSONDecodeError):
        return None


def _cleanup_stale(socket_path: Path) -> None:
    try:
        if socket_path.exists():
            socket_path.unlink()
    except OSError:
        pass
    pid_file = _pid_path(socket_path)
    try:
        if pid_file.exists():
            pid_file.unlink()
    except OSError:
        pass


def _read_pid(socket_path: Path) -> int | None:
    pid_file = _pid_path(socket_path)
    try:
        return int(pid_file.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _process_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class _DaemonController:
    def __init__(self, socket_path: Path, http_bind: str | None, tls_cert: str | None, tls_key: str | None, token: str | None) -> None:
        self.socket_path = socket_path
        self.http_bind = http_bind
        self.tls_cert = tls_cert
        self.tls_key = tls_key
        self.token = token
        self.stop_event = threading.Event()
        self.unix_server: _WingboxUnixServer | None = None
        self.http_server: ThreadingHTTPServer | None = None
        self.http_address: tuple[str, int] | None = None

    def request_shutdown(self) -> None:
        if self.stop_event.is_set():
            return
        self.stop_event.set()
        threading.Thread(target=self._shutdown_servers, name="wingbox-daemon-stop", daemon=True).start()

    def _shutdown_servers(self) -> None:
        if self.unix_server is not None:
            try:
                self.unix_server.shutdown()
            except Exception:
                pass
        if self.http_server is not None:
            try:
                self.http_server.shutdown()
            except Exception:
                pass


class _UnixRpcHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        controller: _DaemonController = self.server.controller  # type: ignore[attr-defined]
        while not controller.stop_event.is_set():
            try:
                raw_line = self.rfile.readline()
            except OSError:
                break
            if not raw_line:
                break
            stripped = raw_line.decode("utf-8", errors="replace").strip()
            if not stripped:
                continue
            t0 = time.perf_counter()
            should_shutdown = False
            try:
                req = json.loads(stripped)
            except Exception as exc:
                resp: dict[str, Any] = {
                    "id": "",
                    "ok": False,
                    "version": "behavior-ir-v1",
                    "error": f"JSONDecodeError: {exc}",
                    "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 3),
                }
            else:
                if not isinstance(req, dict):
                    resp = {
                        "id": "",
                        "ok": False,
                        "version": "behavior-ir-v1",
                        "error": "request must be a JSON object",
                        "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 3),
                    }
                else:
                    should_shutdown = req.get("action") == "shutdown"
                    resp = handle_rpc_request(req)
            try:
                self.wfile.write((json.dumps(resp, separators=(",", ":")) + "\n").encode("utf-8"))
                self.wfile.flush()
            except OSError:
                break
            if should_shutdown:
                controller.request_shutdown()
                break


if hasattr(socketserver, "ThreadingUnixStreamServer"):
    class _WingboxUnixServer(socketserver.ThreadingUnixStreamServer):
        allow_reuse_address = True
        daemon_threads = True

        def __init__(self, server_address: str, controller: _DaemonController) -> None:
            self.controller = controller
            super().__init__(server_address, _UnixRpcHandler)


def _make_http_server(controller: _DaemonController) -> ThreadingHTTPServer:
    assert controller.http_bind is not None
    host, port = _parse_host_port(controller.http_bind)
    expected_token = controller.token

    class _RpcHttpHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:
            return

        def _send_json(self, status: int, obj: dict[str, Any]) -> None:
            body = json.dumps(obj, separators=(",", ":")).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def _authorized(self) -> bool:
            if not expected_token:
                return True
            auth = self.headers.get("Authorization", "")
            prefix = "Bearer "
            if not auth.startswith(prefix):
                return False
            supplied = auth[len(prefix) :].strip()
            return hmac.compare_digest(supplied, expected_token)

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/health":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "version": "behavior-ir-v1",
                        "pid": os.getpid(),
                        "bin": os.path.realpath(os.environ.get("WINGBOX_DAEMON_BIN") or sys.argv[0]),
                    },
                )
                return
            self._send_json(404, {"ok": False, "version": "behavior-ir-v1", "error": "not found"})

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            if path != "/rpc":
                self._send_json(404, {"ok": False, "version": "behavior-ir-v1", "error": "not found"})
                return
            if not self._authorized():
                self._send_json(401, {"id": "", "ok": False, "version": "behavior-ir-v1", "error": "unauthorized"})
                return
            t0 = time.perf_counter()
            raw_len = self.headers.get("Content-Length")
            try:
                length = int(raw_len) if raw_len is not None else 0
            except ValueError:
                self._send_json(400, {"id": "", "ok": False, "version": "behavior-ir-v1", "error": "invalid Content-Length"})
                return
            raw_body = self.rfile.read(length) if length > 0 else b""
            try:
                req = json.loads(raw_body.decode("utf-8"))
            except Exception as exc:
                self._send_json(
                    400,
                    {
                        "id": "",
                        "ok": False,
                        "version": "behavior-ir-v1",
                        "error": f"JSONDecodeError: {exc}",
                        "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 3),
                    },
                )
                return
            if not isinstance(req, dict):
                self._send_json(
                    400,
                    {
                        "id": "",
                        "ok": False,
                        "version": "behavior-ir-v1",
                        "error": "request must be a JSON object",
                        "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 3),
                    },
                )
                return
            should_shutdown = req.get("action") == "shutdown"
            resp = handle_rpc_request(req)
            self._send_json(200, resp)
            if should_shutdown:
                controller.request_shutdown()

    class _WingboxHttpServer(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

        def server_bind(self) -> None:
            # HTTPServer looks up the FQDN before the daemon can answer its readiness ping.
            socketserver.TCPServer.server_bind(self)
            self.server_name, self.server_port = self.server_address[:2]

    httpd = _WingboxHttpServer((host, port), _RpcHttpHandler)
    if controller.tls_cert and controller.tls_key:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=controller.tls_cert, keyfile=controller.tls_key)
        httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
    return httpd


def _serve_foreground(opts: DaemonOptions) -> int:
    opts.socket_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(opts.socket_path.parent, 0o700)
    except OSError:
        pass

    existing = send_unix_rpc(opts.socket_path, {"id": "check", "action": "ping"}, timeout=0.5)
    if existing and existing.get("ok"):
        return 0
    _cleanup_stale(opts.socket_path)

    # Pre-warm BehaviorIR parsers before accepting connections so first request is fast.
    from wingbox import behavior_ir

    behavior_ir.extract_behavior_ir("warmup.ts", "export const ok = 1;\n")

    controller = _DaemonController(
        socket_path=opts.socket_path,
        http_bind=opts.http_bind,
        tls_cert=opts.tls_cert,
        tls_key=opts.tls_key,
        token=opts.token,
    )

    unix_server = _WingboxUnixServer(str(opts.socket_path), controller)
    controller.unix_server = unix_server
    try:
        os.chmod(opts.socket_path, 0o600)
    except OSError:
        pass

    http_thread: threading.Thread | None = None
    if opts.http_bind is not None:
        try:
            httpd = _make_http_server(controller)
        except Exception as exc:
            unix_server.server_close()
            _cleanup_stale(opts.socket_path)
            sys.stderr.write(f"[wingbox daemon] ERROR: cannot listen on {opts.http_bind}: {exc}\n")
            return 2
        controller.http_server = httpd
        controller.http_address = (str(httpd.server_address[0]), int(httpd.server_address[1]))
        http_thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.1}, name="wingbox-daemon-http", daemon=True)
        http_thread.start()

    _pid_path(opts.socket_path).write_text(f"{os.getpid()}\n", encoding="utf-8")

    def _on_signal(_signum: int, _frame: Any) -> None:
        controller.request_shutdown()

    prev_term = None
    prev_int = None
    if threading.current_thread() is threading.main_thread():
        try:
            prev_term = signal.signal(signal.SIGTERM, _on_signal)
            prev_int = signal.signal(signal.SIGINT, _on_signal)
        except (ValueError, OSError, AttributeError):
            pass

    try:
        unix_server.serve_forever(poll_interval=0.1)
    except KeyboardInterrupt:
        controller.request_shutdown()
    finally:
        if prev_term is not None:
            try:
                signal.signal(signal.SIGTERM, prev_term)
            except (ValueError, OSError, AttributeError):
                pass
        if prev_int is not None:
            try:
                signal.signal(signal.SIGINT, prev_int)
            except (ValueError, OSError, AttributeError):
                pass
        if controller.http_server is not None:
            try:
                controller.http_server.shutdown()
                controller.http_server.server_close()
            except Exception:
                pass
        if http_thread is not None:
            http_thread.join(timeout=1.0)
        try:
            unix_server.server_close()
        except Exception:
            pass
        _cleanup_stale(opts.socket_path)
    return 0


def _start_detached(opts: DaemonOptions) -> int:
    opts.socket_path.parent.mkdir(parents=True, exist_ok=True)
    lock_file = _lock_path(opts.socket_path)
    lock_fh = open(lock_file, "a+", encoding="utf-8")
    try:
        if fcntl is not None:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        existing = send_unix_rpc(opts.socket_path, {"id": "check", "action": "ping"}, timeout=0.5)
        if existing and existing.get("ok"):
            out: dict[str, Any] = {
                "ok": True,
                "status": "already_running",
                "socket": str(opts.socket_path),
                "pid": existing.get("pid") or _read_pid(opts.socket_path),
                "version": existing.get("version", "behavior-ir-v1"),
            }
            sys.stdout.write(json.dumps(out, separators=(",", ":")) + "\n")
            return 0

        _cleanup_stale(opts.socket_path)

        cmd = [sys.executable, "-m", "wingbox", "daemon", "start", "--foreground", "--socket", str(opts.socket_path)]
        if opts.http_bind is not None:
            cmd.extend(["--http", opts.http_bind])
        if opts.tls_cert is not None and opts.tls_key is not None:
            cmd.extend(["--tls-cert", opts.tls_cert, "--tls-key", opts.tls_key])
        child_env = dict(os.environ)
        child_env["WINGBOX_DAEMON_BIN"] = os.path.realpath(os.environ.get("WINGBOX_DAEMON_BIN") or sys.argv[0])
        if opts.token is not None:
            child_env["WINGBOX_DAEMON_TOKEN"] = opts.token

        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            start_new_session=True,
            close_fds=True,
            env=child_env,
        )

        deadline = time.monotonic() + 5.0
        ping_resp: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                err_msg = ""
                if proc.stderr is not None:
                    err_msg = proc.stderr.read().decode("utf-8", errors="replace").strip()
                sys.stderr.write(f"[wingbox daemon] ERROR: daemon exited early ({proc.returncode}): {err_msg}\n")
                return 1
            ping_resp = send_unix_rpc(opts.socket_path, {"id": "ready", "action": "ping"}, timeout=0.3)
            if ping_resp and ping_resp.get("ok"):
                break
            time.sleep(0.025)

        if proc.stderr is not None:
            try:
                proc.stderr.close()
            except OSError:
                pass

        if not ping_resp or not ping_resp.get("ok"):
            try:
                proc.terminate()
            except OSError:
                pass
            sys.stderr.write(f"[wingbox daemon] ERROR: timed out waiting for daemon socket {opts.socket_path}\n")
            return 1

        out = {
            "ok": True,
            "status": "started",
            "socket": str(opts.socket_path),
            "pid": ping_resp.get("pid") or proc.pid,
            "version": ping_resp.get("version", "behavior-ir-v1"),
        }
        if opts.http_bind is not None:
            scheme = "https" if opts.tls_cert else "http"
            out["http"] = f"{scheme}://{opts.http_bind}"
        sys.stdout.write(json.dumps(out, separators=(",", ":")) + "\n")
        return 0
    finally:
        if fcntl is not None:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        lock_fh.close()


def _stop_daemon(opts: DaemonOptions) -> int:
    pid = _read_pid(opts.socket_path)
    resp = send_unix_rpc(opts.socket_path, {"id": "stop", "action": "shutdown"}, timeout=2.0)
    if resp and isinstance(resp.get("pid"), int):
        pid = resp["pid"]

    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if not opts.socket_path.exists() and (pid is None or not _process_alive(pid)):
            break
        time.sleep(0.03)

    if pid is not None and _process_alive(pid):
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
        deadline2 = time.monotonic() + 2.0
        while time.monotonic() < deadline2 and _process_alive(pid):
            time.sleep(0.03)

    _cleanup_stale(opts.socket_path)
    sys.stdout.write(json.dumps({"ok": True, "status": "stopped", "socket": str(opts.socket_path)}, separators=(",", ":")) + "\n")
    return 0


def _status_daemon(opts: DaemonOptions) -> int:
    resp = send_unix_rpc(opts.socket_path, {"id": "status", "action": "ping"}, timeout=1.0)
    if resp and resp.get("ok"):
        out = {
            "ok": True,
            "running": True,
            "socket": str(opts.socket_path),
            "pid": resp.get("pid") or _read_pid(opts.socket_path),
            "version": resp.get("version", "behavior-ir-v1"),
        }
        sys.stdout.write(json.dumps(out, separators=(",", ":")) + "\n")
        return 0
    out = {
        "ok": False,
        "running": False,
        "socket": str(opts.socket_path),
    }
    sys.stdout.write(json.dumps(out, separators=(",", ":")) + "\n")
    return 1


def main(args: list[str], cwd: str) -> int:
    del cwd
    if not args or any(a in ("-h", "--help", "help") for a in args):
        sys.stdout.write(DAEMON_USAGE)
        return 0
    parsed = parse_args(args)
    if isinstance(parsed, str):
        sys.stderr.write(f"[wingbox daemon] ERROR: {parsed}\n{DAEMON_USAGE}")
        return 2
    if not hasattr(socketserver, "ThreadingUnixStreamServer"):
        sys.stderr.write("[wingbox daemon] Unix sockets are unavailable. Use wingbox daemon --stdio.\n")
        return 2
    if parsed.action == "start":
        if parsed.foreground:
            return _serve_foreground(parsed)
        return _start_detached(parsed)
    if parsed.action == "stop":
        return _stop_daemon(parsed)
    return _status_daemon(parsed)
