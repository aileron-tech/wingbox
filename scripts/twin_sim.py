"""Independent Synthesized Twin Simulator (Step 2 — L1 Wire Twin & L3 Plant Twin).

Synthesizes a frozen, SHA-256-hashed twin manifest from `wingbox system slice`
and runs an isolated simulator process that:
  - L1 (wire mode): exposes a stateful local HTTP server emulating external
    services / cut edges with seeded deterministic fault injection (429/503/
    latency), invariant enforcement, and structured `trace.jsonl` emission.
  - L3 (plant mode): runs a deterministic accelerated-time discrete-event
    cyber-physical plant loop (sensors -> SUT process -> actuators -> plant
    state) checking physical safety invariants on every tick and emitting
    synchronized `trace.jsonl` plus deterministic regression fixtures on failure.

Offline, stdlib only, zero external runtime dependencies.
"""

from __future__ import annotations

import hashlib
import http.server
import json
import os
import random
import re
import socketserver
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence


MANIFEST_SCHEMA_VERSION = 1
TRACE_SCHEMA_VERSION = 1


# ---------------------------------------------------------------------------
# Pure helpers: manifest synthesis, hashing, payload schema fingerprinting
# ---------------------------------------------------------------------------


def canonical_json(obj: Any) -> str:
    """Return deterministic compact JSON for stable hashing."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def compute_manifest_digest(manifest: Mapping[str, Any]) -> str:
    """Compute SHA-256 digest of a twin manifest (excluding twinDigest itself)."""
    body = {k: v for k, v in manifest.items() if k != "twinDigest"}
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


def payload_schema_fingerprint(payload: Any) -> str:
    """Return a compact, value-free schema signature (keys and types only, never values)."""
    if isinstance(payload, dict):
        parts = [f"{k}:{type(payload[k]).__name__}" for k in sorted(payload.keys())]
        return "{" + ",".join(parts[:16]) + "}"
    if isinstance(payload, list):
        if not payload:
            return "[]"
        return "[" + payload_schema_fingerprint(payload[0]) + "]"
    return type(payload).__name__


def synthesize_twin_manifest(
    slice_result: Mapping[str, Any],
    *,
    mode: str = "wire",
    seed: int = 42,
    fault_rate: float = 0.0,
    fault_codes: Sequence[int] = (429, 503),
    invariants: Optional[Sequence[Mapping[str, Any]]] = None,
    plant_spec: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """Build an immutable, SHA-256-hashed twin manifest from a System Graph slice."""
    cut_edges = list(slice_result.get("cutEdges", ()))
    wire_mocks: list[dict[str, Any]] = []
    seen_targets: set[str] = set()

    for edge in cut_edges:
        bkind = str(edge.get("boundaryKind", ""))
        target = str(edge.get("target", ""))
        if not target or target in seen_targets:
            continue
        if bkind in ("external-service", "cross-service-route", "async-boundary"):
            seen_targets.add(target)
            env_hint = _env_override_name_for_target(target)
            wire_mocks.append({
                "target": target,
                "boundaryKind": bkind,
                "sourceEdge": f"{edge.get('source', '')}->{target}",
                "envOverride": env_hint,
                "defaultStatus": 200,
                "defaultBody": {"ok": True, "twin": True, "target": target},
            })

    manifest: dict[str, Any] = {
        "schemaVersion": MANIFEST_SCHEMA_VERSION,
        "mode": mode,
        "seed": int(seed),
        "targets": list(slice_result.get("targets", ())),
        "insideFileCount": len(slice_result.get("insideFiles", ())),
        "affectedTests": list(slice_result.get("affectedTests", ())),
        "requiredEnv": list(slice_result.get("requiredEnv", ())),
        "requiredInfra": list(slice_result.get("requiredInfra", ())),
        "excludedInfra": list(slice_result.get("excludedInfra", ())),
        "wireMocks": wire_mocks,
        "faultSchedule": {
            "seed": int(seed),
            "rate": max(0.0, min(1.0, float(fault_rate))),
            "codes": [int(c) for c in fault_codes],
        },
        "invariants": list(invariants or ()),
    }
    if plant_spec is not None:
        manifest["plant"] = dict(plant_spec)

    manifest["twinDigest"] = compute_manifest_digest(manifest)
    return manifest


def _env_override_name_for_target(target: str) -> str:
    """Derive a clean UPPER_SNAKE env var override name for a virtualized boundary."""
    cleaned = re.sub(r"[^A-Za-z0-9]+", "_", target).strip("_").upper()
    if len(cleaned) > 48:
        cleaned = cleaned[:48].rstrip("_")
    return f"TWIN_URL_{cleaned}" if cleaned else "TWIN_URL_BOUNDARY"


# ---------------------------------------------------------------------------
# Invariant evaluator (wire + cyber-physical numeric bounds)
# ---------------------------------------------------------------------------


_COMP_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_.]*)\s*(<=|>=|<|>|==|!=)\s*(-?\d+(?:\.\d+)?)\s*$")


def evaluate_numeric_invariant(expr: str, state: Mapping[str, Any]) -> tuple[bool, str]:
    """Evaluate a simple deterministic numeric invariant expression like 'pressure_bar <= 12.0'."""
    m = _COMP_RE.match(expr)
    if not m:
        return (False, f"invalid invariant syntax: {expr}")
    key, op, raw_limit = m.group(1), m.group(2), m.group(3)
    if key not in state:
        return (True, "missing-key-skipped")
    try:
        val = float(state[key])
        limit = float(raw_limit)
    except (TypeError, ValueError):
        return (False, f"non-numeric value for {key}: {state[key]!r}")

    ok = {
        "<=": val <= limit,
        ">=": val >= limit,
        "<": val < limit,
        ">": val > limit,
        "==": val == limit,
        "!=": val != limit,
    }[op]
    return (ok, f"{key}={val:.4g} {op} {limit:.4g}")


# ---------------------------------------------------------------------------
# Trace writer
# ---------------------------------------------------------------------------


class TraceWriter:
    """Thread-safe JSONL trace emitter."""

    def __init__(self, path: Path, twin_digest: str, mode: str, seed: int) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._fp = self.path.open("w", encoding="utf-8", newline="\n")
        self.emit({
            "schemaVersion": TRACE_SCHEMA_VERSION,
            "actor": "twin-sim",
            "event": "twin_start",
            "mode": mode,
            "seed": seed,
            "twinDigest": twin_digest,
            "ts_ms": int(time.time() * 1000),
        })

    def emit(self, record: Mapping[str, Any]) -> None:
        line = json.dumps(record, sort_keys=True, ensure_ascii=True)
        with self._lock:
            self._fp.write(line + "\n")
            self._fp.flush()

    def close(self) -> None:
        with self._lock:
            self._fp.close()


# ---------------------------------------------------------------------------
# L1 Stateful Wire Twin (isolated local HTTP process)
# ---------------------------------------------------------------------------


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class WireTwinEngine:
    """Stateful HTTP mock & fault-injection server with invariant checking."""

    def __init__(self, manifest: Mapping[str, Any], tracer: TraceWriter) -> None:
        self.manifest = manifest
        self.tracer = tracer
        self._lock = threading.Lock()
        self._rng = random.Random(int(manifest.get("seed", 42)))
        self._tick = 0
        self._call_counts: dict[str, int] = {}
        self._violations: list[dict[str, Any]] = []

        fault_cfg = manifest.get("faultSchedule", {})
        self._fault_rate = float(fault_cfg.get("rate", 0.0))
        self._fault_codes = [int(c) for c in fault_cfg.get("codes", (429, 503))] or [503]
        self._invariants = list(manifest.get("invariants", ()))

        # Map path prefixes or target keys to mock entries
        self._mocks = list(manifest.get("wireMocks", ()))
        self._default_source = self._mocks[0]["sourceEdge"] if self._mocks else "code:sut->external:http:twin"

    @property
    def violations(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._violations)

    def _resolve_edge(self, method: str, path: str, headers: Mapping[str, str]) -> tuple[str, str]:
        override_edge = headers.get("X-Twin-Edge")
        if override_edge and "->" in override_edge:
            src, tgt = override_edge.split("->", 1)
            return (src.strip(), tgt.strip())
        target_hdr = headers.get("X-Twin-Target")
        if target_hdr:
            for mock in self._mocks:
                if mock.get("target") == target_hdr:
                    se = str(mock.get("sourceEdge", ""))
                    if "->" in se:
                        s, t = se.split("->", 1)
                        return (s, t)
            return ("code:sut", target_hdr)
        if self._mocks:
            se = str(self._mocks[0].get("sourceEdge", ""))
            if "->" in se:
                s, t = se.split("->", 1)
                return (s, t)
        return ("code:sut", f"route:{method.upper()}:{path}")

    def handle_request(
        self,
        method: str,
        path: str,
        headers: Mapping[str, str],
        body_bytes: bytes,
    ) -> tuple[int, dict[str, Any]]:
        parsed_body: Any = None
        if body_bytes:
            try:
                parsed_body = json.loads(body_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                parsed_body = {"_rawBytes": len(body_bytes)}

        source_node, target_node = self._resolve_edge(method, path, headers)
        edge_str = f"{source_node}->{target_node}"
        schema_fp = payload_schema_fingerprint(parsed_body) if parsed_body is not None else "empty"

        with self._lock:
            self._tick += 1
            tick = self._tick
            route_key = f"{method.upper()} {path}"
            self._call_counts[route_key] = self._call_counts.get(route_key, 0) + 1
            count = self._call_counts[route_key]

            # Seeded deterministic fault injection
            injected_fault: Optional[int] = None
            if self._fault_rate > 0.0 and self._rng.random() < self._fault_rate:
                injected_fault = self._rng.choice(self._fault_codes)

            status = injected_fault if injected_fault is not None else 200

            # Check wire invariants
            violated_items: list[dict[str, Any]] = []
            for inv in self._invariants:
                inv_kind = str(inv.get("kind", ""))
                inv_name = str(inv.get("name", inv_kind))
                if inv_kind == "required-header":
                    hdr = str(inv.get("header", ""))
                    if hdr and not any(k.lower() == hdr.lower() for k in headers):
                        violated_items.append({"invariant": inv_name, "detail": f"missing header {hdr}"})
                elif inv_kind == "forbidden-path":
                    pat = str(inv.get("pattern", ""))
                    if pat and re.search(pat, path):
                        violated_items.append({"invariant": inv_name, "detail": f"path matched forbidden {pat}"})
                elif inv_kind == "max-calls":
                    max_c = int(inv.get("limit", 100))
                    if count > max_c:
                        violated_items.append({"invariant": inv_name, "detail": f"calls {count} > {max_c}"})
                elif inv_kind == "numeric" and isinstance(parsed_body, dict):
                    expr = str(inv.get("expr", ""))
                    ok, detail = evaluate_numeric_invariant(expr, parsed_body)
                    if not ok:
                        violated_items.append({"invariant": inv_name or expr, "detail": detail})

            verdict = "VIOLATED" if violated_items else "OK"
            record: dict[str, Any] = {
                "tick": tick,
                "ts_ms": int(time.time() * 1000),
                "actor": "twin-sim",
                "event": "wire_exchange",
                "method": method.upper(),
                "path": path,
                "edge": edge_str,
                "source": source_node,
                "target": target_node,
                "callCount": count,
                "httpStatus": status,
                "faultInjected": injected_fault is not None,
                "payloadSchema": schema_fp,
                "status": verdict,
            }
            if violated_items:
                record["violations"] = violated_items
                record["invariant"] = violated_items[0]["invariant"]
                self._violations.append(record)

            self.tracer.emit(record)

        resp_body: dict[str, Any] = {
            "ok": status < 400 and not violated_items,
            "tick": tick,
            "status": status,
            "twinDigest": self.manifest.get("twinDigest", ""),
            "target": target_node,
            "callCount": count,
        }
        if injected_fault is not None:
            resp_body["error"] = f"twin-injected-fault-{injected_fault}"
        if violated_items:
            resp_body["violations"] = violated_items
        return (status, resp_body)


def _make_handler(engine: WireTwinEngine) -> type[http.server.BaseHTTPRequestHandler]:
    class _Handler(http.server.BaseHTTPRequestHandler):
        def _dispatch(self, method: str) -> None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = self.rfile.read(length) if length > 0 else b""
            hdrs = {k: v for k, v in self.headers.items()}
            status, payload = engine.handle_request(method, self.path, hdrs, body)
            raw = json.dumps(payload, sort_keys=True).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            self._dispatch("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch("POST")

        def do_PUT(self) -> None:  # noqa: N802
            self._dispatch("PUT")

        def do_PATCH(self) -> None:  # noqa: N802
            self._dispatch("PATCH")

        def do_DELETE(self) -> None:  # noqa: N802
            self._dispatch("DELETE")

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    return _Handler


def run_wire_twin(
    manifest: Mapping[str, Any],
    trace_path: Path,
    *,
    sut_cmd: Optional[str] = None,
    sut_cwd: Optional[Path] = None,
    port: int = 0,
    timeout_sec: float = 60.0,
    regression_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """Start the L1 Wire Twin HTTP server, run `sut_cmd` against it, emit trace.jsonl."""
    digest = str(manifest.get("twinDigest", ""))
    seed = int(manifest.get("seed", 42))
    tracer = TraceWriter(trace_path, digest, "wire", seed)
    engine = WireTwinEngine(manifest, tracer)
    server = _ThreadedHTTPServer(("127.0.0.1", port), _make_handler(engine))
    bound_port = server.server_address[1]
    base_url = f"http://127.0.0.1:{bound_port}"

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    sut_exit = 0
    sut_stdout = ""
    sut_stderr = ""
    try:
        if sut_cmd:
            env = dict(os.environ)
            env["TWIN_BASE_URL"] = base_url
            env["TWIN_DIGEST"] = digest
            for mock in manifest.get("wireMocks", ()):
                env_name = str(mock.get("envOverride", ""))
                if env_name:
                    env[env_name] = base_url
            proc = subprocess.run(
                sut_cmd,
                shell=True,
                cwd=str(sut_cwd) if sut_cwd else None,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                check=False,
            )
            sut_exit = proc.returncode
            sut_stdout = proc.stdout[-4000:]
            sut_stderr = proc.stderr[-4000:]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)

    violations = engine.violations
    status = "VIOLATED" if (violations or sut_exit != 0) else "PASS"
    regression_path = ""
    if violations and regression_dir is not None:
        regression_path = str(
            _write_regression_fixture(regression_dir, manifest, violations, trace_path)
        )

    tracer.emit({
        "actor": "twin-sim",
        "event": "twin_stop",
        "mode": "wire",
        "status": status,
        "sutExitCode": sut_exit,
        "violationCount": len(violations),
        "regressionFixture": regression_path,
        "ts_ms": int(time.time() * 1000),
    })
    tracer.close()

    return {
        "mode": "wire",
        "status": status,
        "twinDigest": digest,
        "baseUrl": base_url,
        "sutExitCode": sut_exit,
        "violationCount": len(violations),
        "violations": violations,
        "tracePath": str(trace_path),
        "regressionFixture": regression_path,
        "sutStdout": sut_stdout,
        "sutStderr": sut_stderr,
    }


# ---------------------------------------------------------------------------
# L3 Cyber-Physical Plant Twin (sensors -> SUT -> actuators -> plant state)
# ---------------------------------------------------------------------------


def run_plant_twin(
    manifest: Mapping[str, Any],
    trace_path: Path,
    *,
    sut_cmd: str,
    sut_cwd: Optional[Path] = None,
    timeout_sec: float = 30.0,
    regression_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """Run a deterministic discrete-event cyber-physical plant loop with a SUT process.

    Protocol (line-delimited JSON over stdin/stdout):
      Twin -> SUT: {"tick": k, "t_ms": k*dt_ms, "sensors": {...}}
      SUT -> Twin: {"actuators": {...}, "edge": "code:...->queue:..."}
    """
    digest = str(manifest.get("twinDigest", ""))
    seed = int(manifest.get("seed", 42))
    rng = random.Random(seed)

    plant_cfg = dict(manifest.get("plant", {}))
    ticks = int(plant_cfg.get("ticks", 25))
    dt_ms = int(plant_cfg.get("dt_ms", 100))
    state: dict[str, float] = {k: float(v) for k, v in dict(plant_cfg.get("initialState", {"pressure_bar": 1.0, "temp_c": 25.0})).items()}
    dynamics: dict[str, Mapping[str, float]] = dict(plant_cfg.get("dynamics", {}))
    noise_std = float(plant_cfg.get("sensorNoiseStd", 0.0))
    default_edge = str(plant_cfg.get("actuatorEdge", "code:sut->queue:vss:Vehicle.Actuator"))
    invariants = list(manifest.get("invariants", ()))

    tracer = TraceWriter(trace_path, digest, "plant", seed)
    violations: list[dict[str, Any]] = []
    recorded_inputs: list[dict[str, Any]] = []

    env = dict(os.environ)
    env["TWIN_DIGEST"] = digest
    env["TWIN_MODE"] = "plant"

    proc = subprocess.Popen(
        sut_cmd,
        shell=True,
        cwd=str(sut_cwd) if sut_cwd else None,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )

    sut_stderr = ""
    sut_exit = 0
    try:
        assert proc.stdin is not None and proc.stdout is not None
        for tick in range(1, ticks + 1):
            t_ms = tick * dt_ms
            sensors = {
                k: round(v + (rng.gauss(0.0, noise_std) if noise_std > 0 else 0.0), 6)
                for k, v in state.items()
            }
            sensor_msg = {"tick": tick, "t_ms": t_ms, "sensors": sensors}
            recorded_inputs.append(sensor_msg)
            proc.stdin.write(json.dumps(sensor_msg, sort_keys=True) + "\n")
            proc.stdin.flush()

            raw_reply = proc.stdout.readline()
            if not raw_reply:
                break
            try:
                reply = json.loads(raw_reply)
            except json.JSONDecodeError:
                reply = {"actuators": {}}

            actuators = dict(reply.get("actuators", {}))
            edge = str(reply.get("edge", default_edge))
            src_node, tgt_node = edge.split("->", 1) if "->" in edge else ("code:sut", edge)

            tracer.emit({
                "tick": tick,
                "ts_ms": t_ms,
                "actor": "sut",
                "event": "actuator_cmd",
                "edge": edge,
                "source": src_node,
                "target": tgt_node,
                "payloadSchema": payload_schema_fingerprint(actuators),
                "actuators": actuators,
                "status": "OK",
            })

            # Deterministic plant state step: x_{k+1} = x_k + decay*x_k + sum(gain * u_i) + drift
            next_state = dict(state)
            for var, val in state.items():
                rule = dynamics.get(var, {})
                decay = float(rule.get("decay", 0.0))
                drift = float(rule.get("drift", 0.0))
                delta = drift - decay * val
                gains = rule.get("gains", {})
                if isinstance(gains, Mapping):
                    for act_name, gain in gains.items():
                        delta += float(gain) * float(actuators.get(act_name, 0.0))
                next_state[var] = round(val + delta * (dt_ms / 1000.0), 6)
            state = next_state

            # Evaluate all safety invariants at this tick
            tick_violations: list[dict[str, Any]] = []
            for inv in invariants:
                expr = str(inv.get("expr", ""))
                name = str(inv.get("name", expr))
                if not expr:
                    continue
                ok, detail = evaluate_numeric_invariant(expr, state)
                if not ok:
                    tick_violations.append({"invariant": name, "expr": expr, "detail": detail})

            verdict = "VIOLATED" if tick_violations else "OK"
            plant_rec: dict[str, Any] = {
                "tick": tick,
                "ts_ms": t_ms,
                "actor": "twin-sim",
                "event": "plant_state",
                "edge": edge,
                "source": src_node,
                "target": tgt_node,
                "state": dict(state),
                "status": verdict,
            }
            if tick_violations:
                plant_rec["violations"] = tick_violations
                plant_rec["invariant"] = tick_violations[0]["invariant"]
                violations.append(plant_rec)
            tracer.emit(plant_rec)

        proc.stdin.close()
        proc.wait(timeout=timeout_sec)
        sut_stderr = proc.stderr.read() if proc.stderr is not None else ""
        sut_exit = int(proc.returncode or 0)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2.0)

    status = "VIOLATED" if (violations or sut_exit != 0) else "PASS"
    regression_path = ""
    if violations and regression_dir is not None:
        regression_path = str(
            _write_regression_fixture(
                regression_dir,
                manifest,
                violations,
                trace_path,
                extra={"sensorSequence": recorded_inputs},
            )
        )

    tracer.emit({
        "actor": "twin-sim",
        "event": "twin_stop",
        "mode": "plant",
        "status": status,
        "sutExitCode": sut_exit,
        "finalState": dict(state),
        "violationCount": len(violations),
        "regressionFixture": regression_path,
        "ts_ms": int(time.time() * 1000),
    })
    tracer.close()

    return {
        "mode": "plant",
        "status": status,
        "twinDigest": digest,
        "ticksRun": len(recorded_inputs),
        "finalState": dict(state),
        "sutExitCode": sut_exit,
        "violationCount": len(violations),
        "violations": violations,
        "tracePath": str(trace_path),
        "regressionFixture": regression_path,
        "sutStderr": sut_stderr[-4000:],
    }


def _write_regression_fixture(
    regression_dir: Path,
    manifest: Mapping[str, Any],
    violations: Sequence[Mapping[str, Any]],
    trace_path: Path,
    extra: Optional[Mapping[str, Any]] = None,
) -> Path:
    regression_dir.mkdir(parents=True, exist_ok=True)
    seed = int(manifest.get("seed", 42))
    digest_short = str(manifest.get("twinDigest", "unknown"))[:12]
    out_path = regression_dir / f"regression_seed{seed}_{digest_short}.json"
    fixture: dict[str, Any] = {
        "schemaVersion": 1,
        "seed": seed,
        "twinDigest": manifest.get("twinDigest", ""),
        "mode": manifest.get("mode", "wire"),
        "tracePath": str(trace_path),
        "firstViolation": violations[0] if violations else None,
        "violationCount": len(violations),
        "invariants": list(manifest.get("invariants", ())),
    }
    if extra:
        fixture.update(extra)
    out_path.write_text(json.dumps(fixture, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return out_path
