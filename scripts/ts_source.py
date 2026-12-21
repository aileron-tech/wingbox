"""Source candidates shared by the graph builder and architecture overlays."""

from __future__ import annotations


DECLARATION_SUFFIXES = (".d.ts", ".d.mts", ".d.cts")


def is_compiler_transcript(path: str, head: bytes) -> bool:
    """Compiler sessions can contain many virtual files under one .js name."""
    if not path.endswith(".js") or not head.startswith(b"currentDirectory:: "):
        return False
    lines = head.splitlines()
    return (
        len(lines) >= 2
        and lines[0].endswith((b" useCaseSensitiveFileNames:: true", b" useCaseSensitiveFileNames:: false"))
        and lines[1] == b"Input::"
    )


def declaration_for(path: str) -> str:
    """Return the matching declaration path for a JavaScript implementation."""
    if path.endswith((".js", ".jsx")):
        return path.rsplit(".", 1)[0] + ".d.ts"
    if path.endswith((".mjs", ".cjs")):
        return path[:-4] + ".d." + path[-3] + "ts"
    return ""


def typescript_siblings(path: str) -> tuple[str, ...]:
    """Probe only the corresponding source family for an explicit TS suffix."""
    stem, _, suffix = path.rpartition(".")
    if suffix not in ("ts", "tsx", "mts", "cts") or not stem:
        return ()
    if suffix == "tsx":
        return (path, stem + ".ts", stem + ".d.ts", stem + ".jsx", stem + ".js")
    stem = stem.removesuffix(".d")
    if suffix == "ts":
        return (stem + ".ts", stem + ".tsx", stem + ".d.ts", stem + ".js", stem + ".jsx")
    return (stem + "." + suffix, stem + ".d." + suffix, stem + "." + suffix[0] + "js")
