"""Deterministic extractor for async events, streams, hooks, and message queues.

Scans source files (TypeScript/JavaScript, Python, Go, Rust, C/C++) using stdlib
regexes only, with zero runtime execution and zero external dependencies.
Dynamic (non-literal) channel expressions are counted as unresolved rather than
producing fabricated nodes.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Iterable

SUPPORTED_EXTS: frozenset[str] = frozenset({
    ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts",
    ".py", ".go", ".rs", ".c", ".cc", ".cpp", ".cxx", ".h", ".hpp",
})

_DOM_EVENTS: frozenset[str] = frozenset({
    "click", "dblclick", "mousedown", "mouseup", "mousemove", "mouseenter", "mouseleave",
    "mouseover", "mouseout", "pointerdown", "pointerup", "pointermove", "pointercancel",
    "keydown", "keyup", "keypress", "input", "change", "submit", "reset", "focus", "blur",
    "focusin", "focusout", "scroll", "resize", "load", "unload", "beforeunload",
    "domcontentloaded", "error", "open", "close", "message", "dragstart", "dragend",
    "dragover", "dragenter", "dragleave", "drop", "copy", "cut", "paste", "wheel",
    "touchstart", "touchmove", "touchend", "touchcancel", "selectionchange", "contextmenu",
    "animationend", "transitionend", "visibilitychange", "popstate", "hashchange",
    "storage", "abort", "readystatechange", "timeout", "end", "data", "exit", "drain",
    "finish", "pipe", "unpipe", "sigint", "sigterm",
})

_PG_NOTIFY_STOPWORDS: frozenset[str] = frozenset({
    "on", "to", "for", "at", "in", "by", "of", "the", "a", "an", "all",
    "connection", "connections", "client", "clients", "socket", "port", "address",
    "server", "host", "unix", "tcp", "udp", "http", "https", "grpc", "errors",
})

_HOOK_FILENAME_RE = re.compile(r"^\$(?:tool)?hook_([A-Za-z0-9_.-]+)\.[A-Za-z0-9]+$")

# Each rule: (compiled_regex, node_kind, transport, direction)
_LITERAL_PATTERNS: tuple[tuple[re.Pattern[str], str, str, str], ...] = (
    # SSE event literals and broadcasters
    (re.compile(r"""["'`]event:\s*([A-Za-z0-9_.:/-]{2,64})\\n"""), "event", "sse", "publishes"),
    (re.compile(r"""\b(?:sendEvent|emitEvent|broadcastEvent|publishEvent|sseEmit|sseSend)\s*\(\s*["'`]([A-Za-z0-9_.:/-]{2,64})["'`]"""), "event", "sse", "publishes"),
    (re.compile(r"""\b(?:broadcast|publish)\s*\(\s*(?:[^,\n]{1,40},\s*)?["'`]([A-Za-z0-9_.:/-]{2,64})["'`]"""), "event", "sse", "publishes"),
    (re.compile(r"""\b(?:eventSource|es|sse|source)\.addEventListener\s*\(\s*["'`]([A-Za-z0-9_.:/-]{2,64})["'`]"""), "event", "sse", "subscribes"),
    # WebSocket / Socket.IO
    (re.compile(r"""\b(?:socket|io|ws)\.(?:emit|publish)\s*\(\s*["'`]([A-Za-z0-9_.:/-]{2,64})["'`]"""), "event", "ws", "publishes"),
    (re.compile(r"""\b(?:socket|io)\.(?:on|once)\s*\(\s*["'`]([A-Za-z0-9_.:/-]{2,64})["'`]"""), "event", "ws", "subscribes"),
    # Internal event buses & plugin hooks
    (re.compile(r"""\b(?:eventBus|bus|emitter|events)\.(?:emit|publish)\s*\(\s*["'`]([A-Za-z0-9_.:/-]{2,64})["'`]"""), "event", "bus", "publishes"),
    (re.compile(r"""\b(?:eventBus|bus|emitter|events)\.(?:on|once|subscribe)\s*\(\s*["'`]([A-Za-z0-9_.:/-]{2,64})["'`]"""), "event", "bus", "subscribes"),
    (re.compile(r"""\b(?:runHook|callHook|emitHook|invokeHook|runToolHook)\s*\(\s*["'`]([A-Za-z0-9_.:/-]{2,64})["'`]"""), "event", "hook", "publishes"),
    # PostgreSQL NOTIFY / LISTEN (require uppercase SQL keyword inside quotes)
    (re.compile(r"""["'`]\s*NOTIFY\s+["']?([A-Za-z_][A-Za-z0-9_]{1,63})["']?"""), "event", "pg-notify", "publishes"),
    (re.compile(r"""["'`]\s*LISTEN\s+["']?([A-Za-z_][A-Za-z0-9_]{1,63})["']?"""), "event", "pg-notify", "subscribes"),
    # RabbitMQ / AMQP
    (re.compile(r"""\b(?:sendToQueue|publishToQueue)\s*\(\s*["'`]([A-Za-z0-9_.:/-]{2,80})["'`]"""), "queue", "amqp", "publishes"),
    (re.compile(r"""\b(?:assertQueue|consume)\s*\(\s*["'`]([A-Za-z0-9_.:/-]{2,80})["'`]"""), "queue", "amqp", "subscribes"),
    # Kafka / NATS / BullMQ / MQTT
    (re.compile(r"""\bproducer\.send\s*\(\s*\{[^}]*?\btopic\s*:\s*["'`]([A-Za-z0-9_.:/-]{2,80})["'`]"""), "queue", "kafka", "publishes"),
    (re.compile(r"""\bconsumer\.subscribe\s*\(\s*\{[^}]*?\btopic\s*:\s*["'`]([A-Za-z0-9_.:/-]{2,80})["'`]"""), "queue", "kafka", "subscribes"),
    (re.compile(r"""\bnats\.publish\s*\(\s*["'`]([A-Za-z0-9_.:/*>-]{2,80})["'`]"""), "queue", "nats", "publishes"),
    (re.compile(r"""\bnats\.subscribe\s*\(\s*["'`]([A-Za-z0-9_.:/*>-]{2,80})["'`]"""), "queue", "nats", "subscribes"),
    (re.compile(r"""\bnew\s+Queue\s*\(\s*["'`]([A-Za-z0-9_.:/-]{2,80})["'`]"""), "queue", "bull", "publishes"),
    (re.compile(r"""\bnew\s+Worker\s*\(\s*["'`]([A-Za-z0-9_.:/-]{2,80})["'`]"""), "queue", "bull", "subscribes"),
    (re.compile(r"""\bmqtt[A-Za-z0-9_]*\.publish\s*\(\s*["'`]([A-Za-z0-9_.:/+#-]{2,80})["'`]"""), "queue", "mqtt", "publishes"),
    (re.compile(r"""\bmqtt[A-Za-z0-9_]*\.subscribe\s*\(\s*["'`]([A-Za-z0-9_.:/+#-]{2,80})["'`]"""), "queue", "mqtt", "subscribes"),
    # Industrial / SDV: ROS2 topics and Eclipse Kuksa VSS signal paths
    (re.compile(r"""\bcreate_publisher\s*(?:<[^>]+>)?\s*\(\s*["']([A-Za-z0-9_./-]{2,96})["']"""), "queue", "ros2", "publishes"),
    (re.compile(r"""\bcreate_subscription\s*(?:<[^>]+>)?\s*\(\s*["']([A-Za-z0-9_./-]{2,96})["']"""), "queue", "ros2", "subscribes"),
    (re.compile(r"""\b(?:set_target_values|publish_value|publish_values|provide_actuation|actuate|batch_actuate)\s*\([^)]*["'](Vehicle\.[A-Za-z0-9_.]{2,96})["']"""), "queue", "vss", "publishes"),
    (re.compile(r"""\b(?:get_current_values|get_value|get_values|subscribe_current_values|subscribe_target_values|subscribe_actuation|subscribe)\s*\([^)]*["'](Vehicle\.[A-Za-z0-9_.]{2,96})["']"""), "queue", "vss", "subscribes"),
)

_DYNAMIC_CALL_RE = re.compile(
    r"""\b(?:sendEvent|emitEvent|broadcastEvent|publishEvent|sendToQueue|runHook|emitHook)\s*\(\s*(?!["'`])([A-Za-z_$][A-Za-z0-9_$.]*)"""
)


@dataclass(frozen=True)
class EventEdge:
    file: str
    line: int
    kind: str        # "event" | "queue"
    transport: str   # "sse" | "ws" | "bus" | "hook" | "pg-notify" | "amqp" | "kafka" | "nats" | "bull" | "mqtt" | "ros2" | "vss"
    channel: str
    direction: str   # "publishes" | "subscribes"
    confidence: str = "static"

    @property
    def node_id(self) -> str:
        return f"{self.kind}:{self.transport}:{self.channel}"


def _is_comment_line(stripped: str, ext: str) -> bool:
    if not stripped:
        return True
    if ext == ".py":
        return stripped.startswith("#")
    return stripped.startswith(("//", "/*", "*"))


def extract_events_from_text(rel_path: str, text: str) -> tuple[list[EventEdge], int]:
    """Extract static event/queue edges and count dynamic unresolved calls."""
    norm = rel_path.replace("\\", "/")
    ext = os.path.splitext(norm)[1].lower()
    if ext not in SUPPORTED_EXTS:
        return ([], 0)

    edges: list[EventEdge] = []
    seen: set[tuple[str, str, str, str, int]] = set()
    unresolved = 0

    # Convention-based plugin hook files ($hook_<name>.ts, $toolhook_<name>.ts)
    base = os.path.basename(norm)
    hook_match = _HOOK_FILENAME_RE.match(base)
    if hook_match:
        channel = hook_match.group(1)
        key = ("event", "hook", channel, "subscribes", 1)
        seen.add(key)
        edges.append(
            EventEdge(
                file=norm,
                line=1,
                kind="event",
                transport="hook",
                channel=channel,
                direction="subscribes",
            )
        )

    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        if len(raw_line) > 2000:
            continue
        stripped = raw_line.strip()
        if _is_comment_line(stripped, ext):
            continue

        matched_literal = False
        for pattern, kind, transport, direction in _LITERAL_PATTERNS:
            for m in pattern.finditer(raw_line):
                channel = m.group(1).strip()
                if not channel:
                    continue
                if channel.lower() in _DOM_EVENTS:
                    continue
                if transport == "pg-notify" and channel.lower() in _PG_NOTIFY_STOPWORDS:
                    continue
                key = (kind, transport, channel, direction, line_no)
                if key not in seen:
                    seen.add(key)
                    edges.append(
                        EventEdge(
                            file=norm,
                            line=line_no,
                            kind=kind,
                            transport=transport,
                            channel=channel,
                            direction=direction,
                        )
                    )
                matched_literal = True

        if not matched_literal and _DYNAMIC_CALL_RE.search(raw_line):
            unresolved += 1

    return (edges, unresolved)


def iter_supported_files(files: Iterable[str]) -> list[str]:
    return [f for f in files if os.path.splitext(f)[1].lower() in SUPPORTED_EXTS]


# ---------------------------------------------------------------------------
# gRPC / Protobuf surface extractor (SDV / microservices)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GrpcEntry:
    file: str
    line: int
    service: str    # e.g. "yoriito.viss.v1.Consumer" or "Val"
    method: str     # RPC method name or "*" for whole-service server impl
    kind: str       # "defines-rpc" | "exposes"
    framework: str  # "proto" | "tonic" | "grpc-go" | "grpc-py" | "grpc-cpp"

    @property
    def route_id(self) -> str:
        if self.method and self.method != "*":
            return f"route:GRPC:{self.service}/{self.method}"
        return f"route:GRPC:{self.service}"


_PROTO_PKG_RE = re.compile(r"^\s*package\s+([A-Za-z0-9_.]+)\s*;")
_PROTO_SVC_RE = re.compile(r"^\s*service\s+([A-Za-z_][A-Za-z0-9_]*)\s*\{")
_PROTO_RPC_RE = re.compile(r"^\s*rpc\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(")

_TONIC_IMPL_RE = re.compile(r"\bimpl\s+(?:[A-Za-z0-9_]+::)*([A-Za-z0-9_]+)_server::([A-Za-z_][A-Za-z0-9_]*)\s+for\b")
_TONIC_ADD_SVC_RE = re.compile(r"\.add_service\s*\(\s*(?:[A-Za-z0-9_]+::)*([A-Za-z_][A-Za-z0-9_]*)Server::(?:new|with_interceptor)\b")
_GRPC_GO_REG_RE = re.compile(r"\bRegister([A-Za-z_][A-Za-z0-9_]*)Server\s*\(")
_GRPC_PY_REG_RE = re.compile(r"\badd_([A-Za-z_][A-Za-z0-9_]*)Servicer_to_server\s*\(")
_GRPC_CPP_SVC_RE = re.compile(r"\bclass\s+[A-Za-z_][A-Za-z0-9_]*\s*:\s*public\s+(?:[A-Za-z0-9_]+::)*([A-Za-z_][A-Za-z0-9_]*)::Service\b")


def extract_grpc_from_text(rel_path: str, text: str) -> list[GrpcEntry]:
    """Extract gRPC service/RPC definitions from .proto files and server impls from code."""
    norm = rel_path.replace("\\", "/")
    ext = os.path.splitext(norm)[1].lower()
    entries: list[GrpcEntry] = []
    seen: set[tuple[str, str, str, int]] = set()

    def add(line_no: int, service: str, method: str, kind: str, framework: str) -> None:
        key = (service, method, kind, line_no)
        if key not in seen:
            seen.add(key)
            entries.append(
                GrpcEntry(
                    file=norm,
                    line=line_no,
                    service=service,
                    method=method,
                    kind=kind,
                    framework=framework,
                )
            )

    if ext == ".proto":
        pkg = ""
        current_svc: str | None = None
        brace_depth = 0
        for line_no, raw in enumerate(text.splitlines(), start=1):
            stripped = raw.strip()
            if not stripped or stripped.startswith("//"):
                continue
            m_pkg = _PROTO_PKG_RE.match(raw)
            if m_pkg:
                pkg = m_pkg.group(1)
                continue
            m_svc = _PROTO_SVC_RE.match(raw)
            if m_svc:
                svc_name = m_svc.group(1)
                current_svc = f"{pkg}.{svc_name}" if pkg else svc_name
                brace_depth = raw.count("{") - raw.count("}")
                add(line_no, current_svc, "*", "defines-rpc", "proto")
                continue
            if current_svc is not None:
                m_rpc = _PROTO_RPC_RE.match(raw)
                if m_rpc:
                    add(line_no, current_svc, m_rpc.group(1), "defines-rpc", "proto")
                brace_depth += raw.count("{") - raw.count("}")
                if brace_depth <= 0:
                    current_svc = None
        return entries

    if ext not in SUPPORTED_EXTS:
        return entries

    for line_no, raw in enumerate(text.splitlines(), start=1):
        if len(raw) > 2000:
            continue
        stripped = raw.strip()
        if _is_comment_line(stripped, ext):
            continue
        if ext == ".rs":
            for m in _TONIC_IMPL_RE.finditer(raw):
                add(line_no, m.group(2), "*", "exposes", "tonic")
            for m in _TONIC_ADD_SVC_RE.finditer(raw):
                add(line_no, m.group(1), "*", "exposes", "tonic")
        elif ext == ".go":
            for m in _GRPC_GO_REG_RE.finditer(raw):
                add(line_no, m.group(1), "*", "exposes", "grpc-go")
        elif ext == ".py":
            for m in _GRPC_PY_REG_RE.finditer(raw):
                add(line_no, m.group(1), "*", "exposes", "grpc-py")
        elif ext in (".c", ".cc", ".cpp", ".cxx", ".h", ".hpp"):
            for m in _GRPC_CPP_SVC_RE.finditer(raw):
                add(line_no, m.group(1), "*", "exposes", "grpc-cpp")

    return entries
