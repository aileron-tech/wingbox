"""Unified Wingbox persistent daemon core (stdio loop + in-process CLI dispatcher).

Core package module: zero network or socket imports (REQ-SEC-001).
Unix socket and optional HTTP/HTTPS listeners live in the companion
`wingbox_daemon` package (packages/wingbox-daemon).
"""
from __future__ import annotations

import importlib
import io
import os
import pathlib
import sys
import threading
import time
from typing import Any

DAEMON_USAGE = """Usage:
  wingbox daemon --stdio
      Run unified persistent JSON-RPC worker on stdin/stdout (zero sockets)
  wingbox daemon start [--socket PATH] [--foreground] [--http HOST:PORT] [--tls-cert PEM] [--tls-key PEM] [--token TOK]
      Start persistent Unix-domain socket daemon (default ~/.wingbox/daemon.sock)
  wingbox daemon stop [--socket PATH]
      Stop the running Wingbox daemon cleanly
  wingbox daemon status [--socket PATH]
      Check whether the Wingbox daemon is running
"""

_CLI_LOCK = threading.Lock()
_BLOCKED_IN_PROCESS_COMMANDS = frozenset({"daemon", "mcp", "watch"})


def handle_cli_request(req: dict[str, Any], req_id: str, t0: float) -> dict[str, Any]:
    """Execute a Wingbox CLI command in-process with mutex-guarded cwd and stdio capture."""
    raw_args = req.get("args")
    if not isinstance(raw_args, list) or not all(isinstance(a, str) for a in raw_args):
        return {
            "id": req_id,
            "ok": False,
            "version": "behavior-ir-v1",
            "error": "cli requires 'args' as list of strings",
            "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 3),
        }
    if raw_args and raw_args[0] in _BLOCKED_IN_PROCESS_COMMANDS:
        return {
            "id": req_id,
            "ok": False,
            "version": "behavior-ir-v1",
            "error": f"cli command {raw_args[0]!r} cannot run recursively inside daemon",
            "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 3),
        }

    cwd = req.get("cwd")
    if cwd is not None:
        if not isinstance(cwd, str) or not cwd:
            return {
                "id": req_id,
                "ok": False,
                "version": "behavior-ir-v1",
                "error": "cli 'cwd' must be a non-empty string path",
                "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 3),
            }
        if not os.path.isdir(cwd):
            return {
                "id": req_id,
                "ok": False,
                "version": "behavior-ir-v1",
                "error": f"cli cwd directory not found: {cwd}",
                "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 3),
            }

    stdin_text = req.get("stdin")
    if stdin_text is not None and not isinstance(stdin_text, str):
        return {
            "id": req_id,
            "ok": False,
            "version": "behavior-ir-v1",
            "error": "cli 'stdin' must be a string",
            "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 3),
        }

    env_overrides = req.get("env")
    if env_overrides is not None and (
        not isinstance(env_overrides, dict)
        or not all(isinstance(k, str) and isinstance(v, str) for k, v in env_overrides.items())
    ):
        return {
            "id": req_id,
            "ok": False,
            "version": "behavior-ir-v1",
            "error": "cli 'env' must be a string-to-string object",
            "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 3),
        }

    from . import cli

    with _CLI_LOCK:
        prev_cwd = os.getcwd()
        prev_argv = sys.argv
        prev_stdin = sys.stdin
        prev_stdout = sys.stdout
        prev_stderr = sys.stderr
        saved_env: dict[str, str | None] = {}
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        exit_code = 0
        try:
            if env_overrides:
                for k, v in env_overrides.items():
                    saved_env[k] = os.environ.get(k)
                    os.environ[k] = v
            if cwd is not None:
                os.chdir(cwd)
            sys.argv = ["wingbox", *raw_args]
            sys.stdin = io.StringIO(stdin_text or "")
            sys.stdout = out_buf
            sys.stderr = err_buf
            try:
                rc = cli.main(list(raw_args))
                exit_code = int(rc) if isinstance(rc, int) else 0
            except SystemExit as exc:
                if exc.code is None:
                    exit_code = 0
                elif isinstance(exc.code, int):
                    exit_code = exc.code
                else:
                    err_buf.write(f"{exc.code}\n")
                    exit_code = 1
            except Exception as exc:
                err_buf.write(f"[wingbox daemon cli] {type(exc).__name__}: {exc}\n")
                exit_code = 1
        finally:
            sys.stdin = prev_stdin
            sys.stdout = prev_stdout
            sys.stderr = prev_stderr
            sys.argv = prev_argv
            for k, old in saved_env.items():
                if old is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = old
            try:
                os.chdir(prev_cwd)
            except OSError:
                pass

    return {
        "id": req_id,
        "ok": True,
        "version": "behavior-ir-v1",
        "exitCode": exit_code,
        "stdout": out_buf.getvalue(),
        "stderr": err_buf.getvalue(),
        "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 3),
    }


def handle_rpc_request(req: dict[str, Any]) -> dict[str, Any]:
    """Unified RPC dispatcher shared by stdio, Unix socket, and HTTP/HTTPS transports."""
    from . import behavior_ir

    return behavior_ir.handle_ndjson_request(req)


def _load_daemon_transport() -> Any:
    try:
        return importlib.import_module("wingbox_daemon")
    except ImportError:
        # Checkout fallback when running directly from source tree.
        pkg_src = pathlib.Path(__file__).resolve().parents[2] / "packages" / "wingbox-daemon" / "src"
        if pkg_src.is_dir():
            s = str(pkg_src)
            if s not in sys.path:
                sys.path.insert(0, s)
            return importlib.import_module("wingbox_daemon")
        raise


def main(args: list[str], cwd: str) -> int:
    if not args or any(a in ("-h", "--help", "help") for a in args):
        sys.stdout.write(DAEMON_USAGE)
        return 0
    if "--stdio" in args:
        from . import behavior_ir

        return behavior_ir.serve_ndjson_rpc()
    try:
        transport = _load_daemon_transport()
    except ImportError:
        sys.stderr.write(
            "[wingbox daemon] ERROR: the Unix socket/HTTP daemon package 'wingbox-daemon' is not installed.\n"
            "Use `wingbox daemon --stdio` for zero-socket stdio mode or install wingbox-daemon.\n"
        )
        return 2
    return int(transport.main(args, cwd))
