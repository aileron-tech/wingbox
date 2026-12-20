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
    # PostgreSQL NOTIFY / LISTEN
    (re.compile(r"""\bNOTIFY\s+["']?([A-Za-z_][A-Za-z0-9_]{1,63})["']?""", re.IGNORECASE), "event", "pg-notify", "publishes"),
    (re.compile(r"""\bLISTEN\s+["']?([A-Za-z_][A-Za-z0-9_]{1,63})["']?""", re.IGNORECASE), "event", "pg-notify", "subscribes"),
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
    (re.compile(r"""\b(?:set_target_values|publish_value|provide_actuation)\s*\([^)]*["'](Vehicle\.[A-Za-z0-9_.]{2,96})["']"""), "queue", "vss", "publishes"),
    (re.compile(r"""\b(?:get_current_values|subscribe_current_values|subscribe_target_values)\s*\([^)]*["'](Vehicle\.[A-Za-z0-9_.]{2,96})["']"""), "queue", "vss", "subscribes"),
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
