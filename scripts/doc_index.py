"""Sidecar deduplicated string-pool docstring index attached by graph node ID.

Writes ``.wingbox/index.docs.json`` next to ``.wingbox/index.sexp`` so the main
S-expression graph stays compact and unchanged while ``search``, ``quick``,
``find_function``, ``find_type``, and ``docs`` can query docstrings and doc
comments in O(1) per node ID or via BM25 text ranking.

Pure extraction and lookup helpers; file I/O is confined to load/publish.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Sequence

try:
    from .fuzzy_bm25 import BM25Index as _BM25Index
except ImportError:
    from fuzzy_bm25 import BM25Index as _BM25Index


DOCS_SCHEMA_VERSION = 1
MAX_DOC_CHARS = 2000


def docs_path(map_path: str) -> str:
    """Sidecar docstring pool file next to a code graph: index.sexp -> index.docs.json."""
    base = map_path[: -len(".sexp")] if map_path.endswith(".sexp") else map_path
    return base + ".docs.json"


def _normalize_doc(raw: str) -> str:
    """Clean indentation and excess whitespace while preserving paragraph breaks."""
    lines = [line.strip() for line in raw.replace("\r\n", "\n").split("\n")]
    out: list[str] = []
    prev_blank = True
    for line in lines:
        if not line:
            if not prev_blank:
                out.append("")
                prev_blank = True
        else:
            out.append(line)
            prev_blank = False
    while out and not out[-1]:
        out.pop()
    text = "\n".join(out).strip()
    if len(text) > MAX_DOC_CHARS:
        text = text[: MAX_DOC_CHARS - 3].rstrip() + "..."
    return text


def _clean_block_comment(raw: str) -> str:
    """Strip /* or /** delimiters and leading '*' prefixes from a block doc comment."""
    body = raw.strip()
    if body.startswith("/**"):
        body = body[3:]
    elif body.startswith("/*"):
        body = body[2:]
    if body.endswith("*/"):
        body = body[:-2]
    cleaned: list[str] = []
    for line in body.replace("\r\n", "\n").split("\n"):
        s = line.strip()
        if s.startswith("*"):
            s = s[1:].lstrip()
        cleaned.append(s)
    return _normalize_doc("\n".join(cleaned))


def _is_decorator_or_attr_line(stripped: str, language: str) -> bool:
    if not stripped:
        return False
    if language in {"typescript", "javascript", "java", "php", "dart", "vue"}:
        return stripped.startswith("@")
    if language in {"rust", "csharp"}:
        return stripped.startswith("#[") or stripped.startswith("[")
    if language in {"cpp", "c"}:
        return stripped.startswith("[[") or stripped.startswith("template")
    return False


def _extract_leading_comment(lines: Sequence[str], def_line_1based: int, language: str) -> str:
    """Extract the contiguous doc comment immediately preceding `def_line_1based`."""
    idx = def_line_1based - 2  # 0-based line immediately above declaration
    if idx < 0 or idx >= len(lines):
        return ""

    # Skip decorator / attribute lines directly attached to the declaration.
    while idx >= 0 and _is_decorator_or_attr_line(lines[idx].strip(), language):
        idx -= 1
    if idx < 0:
        return ""

    stripped = lines[idx].strip()
    if not stripped:
        return ""

    # 1. Block doc comment ending on `idx`: `/** ... */` (or `/* ... */` in Go)
    if stripped.endswith("*/"):
        block_lines: list[str] = []
        j = idx
        found_start = False
        while j >= 0 and (idx - j) < 120:
            s = lines[j].strip()
            block_lines.append(lines[j])
            if s.startswith("/**") or (language == "go" and s.startswith("/*")):
                found_start = True
                break
            if s.startswith("/*"):
                break
            j -= 1
        if found_start:
            block_lines.reverse()
            return _clean_block_comment("\n".join(block_lines))
        return ""

    # 2. Line doc comments: `///` (Rust/C#/C++/Dart/TS), `//` (Go), `#` (Ruby)
    prefix: Optional[str] = None
    if language == "rust" and stripped.startswith("///"):
        prefix = "///"
    elif language in {"csharp", "cpp", "c", "dart", "typescript", "javascript"} and stripped.startswith("///"):
        prefix = "///"
    elif language == "go" and stripped.startswith("//"):
        prefix = "//"
    elif language == "ruby" and stripped.startswith("#") and not stripped.startswith("#!"):
        prefix = "#"
    if prefix is None:
        return ""

    collected: list[str] = []
    j = idx
    while j >= 0 and (idx - j) < 120:
        s = lines[j].strip()
        if not s.startswith(prefix):
            break
        if prefix == "//" and (s.startswith("//go:") or s.startswith("// +build")):
            break
        collected.append(s[len(prefix):].lstrip())
        j -= 1
    collected.reverse()
    return _normalize_doc("\n".join(collected))


def _extract_module_header_doc(lines: Sequence[str], language: str) -> str:
    """Extract a top-of-file module doc comment when present."""
    i = 0
    n = len(lines)
    # Skip shebang, encoding comments, BOM, and initial blank lines.
    while i < n:
        s = lines[i].lstrip("\ufeff").strip()
        if not s or s.startswith("#!") or s.startswith('"use strict"') or s.startswith("'use strict'"):
            i += 1
            continue
        break
    if i >= n:
        return ""

    first = lines[i].lstrip("\ufeff").strip()
    if language == "rust" and first.startswith("//!"):
        out: list[str] = []
        while i < n and lines[i].strip().startswith("//!"):
            out.append(lines[i].strip()[3:].lstrip())
            i += 1
        return _normalize_doc("\n".join(out))

    if language == "go" and first.startswith("//"):
        out = []
        j = i
        while j < n and lines[j].strip().startswith("//"):
            s = lines[j].strip()
            if s.startswith("//go:") or s.startswith("// +build"):
                break
            out.append(s[2:].lstrip())
            j += 1
        # Only treat as module doc if followed by `package ...`
        while j < n and not lines[j].strip():
            j += 1
        if j < n and lines[j].strip().startswith("package "):
            return _normalize_doc("\n".join(out))
        return ""

    if first.startswith("/**"):
        block: list[str] = []
        j = i
        while j < n and (j - i) < 120:
            block.append(lines[j])
            if lines[j].strip().endswith("*/"):
                # Avoid treating a JSDoc directly attached to a declaration on the next line as module doc
                k = j + 1
                if k < n and lines[k].strip() and not lines[k].strip().startswith(("import ", "export type", "package ", "namespace ", "use ")):
                    # Check if line k+1 is a declaration right after the comment without blank separation
                    if re.match(r"^(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:function|class|const|let|var|interface|type|enum)\b", lines[k].strip()):
                        return ""
                return _clean_block_comment("\n".join(block))
            j += 1
    return ""


def _extract_python_docs(
    content: str,
    entities: Sequence[Mapping[str, Any]],
) -> tuple[str, dict[str, dict[str, Any]]]:
    """Extract exact Python module, class, function, and method docstrings via `ast`."""
    try:
        tree = ast.parse(content)
    except SyntaxError:
        return "", {}

    module_doc = _normalize_doc(ast.get_docstring(tree, clean=True) or "")
    ent_docs: dict[str, dict[str, Any]] = {}

    entity_kind_by_name: dict[str, str] = {}
    for ent in entities:
        ename = str(ent.get("name", ""))
        if ename:
            entity_kind_by_name[ename] = str(ent.get("kind", ""))

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            doc = _normalize_doc(ast.get_docstring(node, clean=True) or "")
            if doc:
                ent_docs[node.name] = {
                    "kind": entity_kind_by_name.get(node.name, "fn"),
                    "line": int(getattr(node, "lineno", 0)),
                    "doc": doc,
                }
        elif isinstance(node, ast.ClassDef):
            cls_doc = _normalize_doc(ast.get_docstring(node, clean=True) or "")
            if cls_doc:
                ent_docs[node.name] = {
                    "kind": entity_kind_by_name.get(node.name, "cls"),
                    "line": int(getattr(node, "lineno", 0)),
                    "doc": cls_doc,
                }
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    m_doc = _normalize_doc(ast.get_docstring(child, clean=True) or "")
                    if m_doc:
                        qname = f"{node.name}.{child.name}"
                        ent_docs[qname] = {
                            "kind": "method",
                            "line": int(getattr(child, "lineno", 0)),
                            "doc": m_doc,
                        }
    return module_doc, ent_docs


def extract_file_docs(
    content: str,
    language: str,
    entities: Sequence[Mapping[str, Any]],
) -> tuple[str, dict[str, dict[str, Any]]]:
    """Extract (module_doc, {entity_name: {kind, line, doc}}) from source text."""
    lang = (language or "").lower()
    if lang == "python":
        return _extract_python_docs(content, entities)

    lines = content.replace("\r\n", "\n").split("\n")
    module_doc = _extract_module_header_doc(lines, lang)
    ent_docs: dict[str, dict[str, Any]] = {}

    for ent in entities:
        name = str(ent.get("name", ""))
        line = int(ent.get("line", 0) or 0)
        kind = str(ent.get("kind", ""))
        if not name or line <= 0:
            continue
        doc = _extract_leading_comment(lines, line, lang)
        if doc:
            ent_docs[name] = {"kind": kind, "line": line, "doc": doc}

    return module_doc, ent_docs


@dataclass(frozen=True)
class DocSearchHit:
    node_id: str
    entity: str  # "" for module-level docstring
    kind: str
    line: int
    doc: str
    score: float
    pool_id: int = -1


@dataclass(frozen=True)
class PoolSearchHit:
    pool_id: int
    doc: str
    score: float
    refs: tuple[dict[str, Any], ...]


class DocIndex:
    """In-memory view of `.wingbox/index.docs.json` (deduplicated string pool keyed by node_id)."""

    def __init__(
        self,
        pool: Sequence[str] = (),
        by_node: Optional[Mapping[str, Mapping[str, Any]]] = None,
    ) -> None:
        self._pool: tuple[str, ...] = tuple(pool)
        self._by_node: dict[str, dict[str, Any]] = {
            str(nid): dict(entry) for nid, entry in (by_node or {}).items()
        }
        self._bm25: Optional[_BM25Index] = None
        self._bm25_meta: list[tuple[str, str, str, int, int]] = []  # (node_id, entity, kind, line, pool_id)
        self._pool_bm25: Optional[_BM25Index] = None
        self._pool_refs: dict[int, list[dict[str, Any]]] = {}

    @property
    def pool_size(self) -> int:
        return len(self._pool)

    @property
    def node_count(self) -> int:
        return len(self._by_node)

    def _pool_text(self, pool_id: Any) -> str:
        if isinstance(pool_id, int) and 0 <= pool_id < len(self._pool):
            return self._pool[pool_id]
        return ""

    def node_doc(self, node_id: str) -> str:
        entry = self._by_node.get(node_id)
        if not entry:
            return ""
        return self._pool_text(entry.get("module"))

    def entity_doc(self, node_id: str, entity_name: str) -> str:
        entry = self._by_node.get(node_id)
        if not entry:
            return ""
        entities = entry.get("entities")
        if not isinstance(entities, Mapping):
            return ""
        rec = entities.get(entity_name)
        if isinstance(rec, Mapping):
            return self._pool_text(rec.get("id"))
        return ""

    def node_docs_dict(self, node_id: str) -> dict[str, Any]:
        entry = self._by_node.get(node_id)
        if not entry:
            return {"node_id": node_id, "module_doc": "", "entities": []}
        mod_doc = self._pool_text(entry.get("module"))
        ents_out: list[dict[str, Any]] = []
        raw_ents = entry.get("entities")
        if isinstance(raw_ents, Mapping):
            for ename, rec in sorted(raw_ents.items(), key=lambda kv: (int(kv[1].get("line", 0)), kv[0])):
                if not isinstance(rec, Mapping):
                    continue
                doc = self._pool_text(rec.get("id"))
                if doc:
                    ents_out.append({
                        "name": str(ename),
                        "kind": str(rec.get("kind", "")),
                        "line": int(rec.get("line", 0)),
                        "doc": doc,
                    })
        return {
            "node_id": node_id,
            "file": str(entry.get("file", "")),
            "module_doc": mod_doc,
            "entities": ents_out,
        }

    def node_search_text(self, node_id: str) -> str:
        """Combined deduplicated doc text attached to `node_id` for module-level BM25 indexing."""
        entry = self._by_node.get(node_id)
        if not entry:
            return ""
        parts: list[str] = []
        seen_ids: set[int] = set()
        mod_id = entry.get("module")
        if isinstance(mod_id, int) and 0 <= mod_id < len(self._pool):
            seen_ids.add(mod_id)
            parts.append(self._pool[mod_id])
        raw_ents = entry.get("entities")
        if isinstance(raw_ents, Mapping):
            for rec in raw_ents.values():
                if not isinstance(rec, Mapping):
                    continue
                pid = rec.get("id")
                if isinstance(pid, int) and 0 <= pid < len(self._pool) and pid not in seen_ids:
                    seen_ids.add(pid)
                    parts.append(self._pool[pid])
        return "\n".join(parts)

    def _ensure_bm25(self) -> _BM25Index:
        if self._bm25 is not None:
            return self._bm25
        idx = _BM25Index()
        meta: list[tuple[str, str, str, int, int]] = []
        for nid in sorted(self._by_node):
            entry = self._by_node[nid]
            mod_id = entry.get("module")
            if isinstance(mod_id, int) and 0 <= mod_id < len(self._pool):
                doc_key = str(len(meta))
                meta.append((nid, "", "module", 1, mod_id))
                idx.add_weighted_fields(doc_key, [(self._pool[mod_id], 2), (nid, 1)])
            raw_ents = entry.get("entities")
            if isinstance(raw_ents, Mapping):
                for ename, rec in sorted(raw_ents.items()):
                    if not isinstance(rec, Mapping):
                        continue
                    pid = rec.get("id")
                    if isinstance(pid, int) and 0 <= pid < len(self._pool):
                        doc_key = str(len(meta))
                        meta.append((nid, str(ename), str(rec.get("kind", "")), int(rec.get("line", 0)), pid))
                        idx.add_weighted_fields(doc_key, [(self._pool[pid], 2), (str(ename), 1)])
        self._bm25 = idx
        self._bm25_meta = meta
        return idx

    def search(self, query: str, *, top_k: int = 20) -> list[DocSearchHit]:
        if not query or not query.strip() or not self._by_node:
            return []
        idx = self._ensure_bm25()
        raw_hits = idx.search(query, top_k=top_k)
        out: list[DocSearchHit] = []
        for hit in raw_hits:
            pos = int(hit.doc_id)
            nid, entity, kind, line, pid = self._bm25_meta[pos]
            out.append(DocSearchHit(
                node_id=nid,
                entity=entity,
                kind=kind,
                line=line,
                doc=self._pool[pid],
                score=round(hit.score, 4),
                pool_id=pid,
            ))
        return out

    def _ensure_pool_bm25(self) -> _BM25Index:
        if self._pool_bm25 is not None:
            return self._pool_bm25
        idx = _BM25Index()
        refs: dict[int, list[dict[str, Any]]] = {pid: [] for pid in range(len(self._pool))}
        for nid in sorted(self._by_node):
            entry = self._by_node[nid]
            mod_id = entry.get("module")
            if isinstance(mod_id, int) and 0 <= mod_id < len(self._pool):
                refs[mod_id].append({"node_id": nid, "entity": "", "kind": "module", "line": 1})
            raw_ents = entry.get("entities")
            if isinstance(raw_ents, Mapping):
                for ename, rec in sorted(raw_ents.items()):
                    if not isinstance(rec, Mapping):
                        continue
                    pid = rec.get("id")
                    if isinstance(pid, int) and 0 <= pid < len(self._pool):
                        refs[pid].append({
                            "node_id": nid,
                            "entity": str(ename),
                            "kind": str(rec.get("kind", "")),
                            "line": int(rec.get("line", 0)),
                        })
        for pid, text in enumerate(self._pool):
            idx.add_document(str(pid), text)
        self._pool_bm25 = idx
        self._pool_refs = refs
        return idx

    def search_pool(self, query: str, *, top_k: int = 20) -> list[PoolSearchHit]:
        """Run BM25 search directly over the deduplicated string pool and attach all referencing node_ids."""
        if not query or not query.strip() or not self._pool:
            return []
        idx = self._ensure_pool_bm25()
        raw_hits = idx.search(query, top_k=top_k)
        out: list[PoolSearchHit] = []
        for hit in raw_hits:
            pid = int(hit.doc_id)
            out.append(PoolSearchHit(
                pool_id=pid,
                doc=self._pool[pid],
                score=round(hit.score, 4),
                refs=tuple(self._pool_refs.get(pid, ())),
            ))
        return out

    @classmethod
    def load(cls, map_path: str) -> "DocIndex":
        path = docs_path(map_path)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            return cls()
        if not isinstance(data, Mapping) or data.get("schema") != DOCS_SCHEMA_VERSION:
            return cls()
        pool = data.get("pool")
        by_node = data.get("by_node")
        if not isinstance(pool, list) or not isinstance(by_node, Mapping):
            return cls()
        return cls([str(x) for x in pool], by_node)


def build_doc_index_payload(
    root: str,
    nodes: Sequence[Mapping[str, Any]],
    previous: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """Build a compact deduplicated string-pool doc index payload keyed by graph `node_id`.

    Reuses previously extracted per-node docs when the file's content hash is unchanged.
    """
    prev_pool: list[str] = []
    prev_by_node: Mapping[str, Any] = {}
    if isinstance(previous, Mapping) and previous.get("schema") == DOCS_SCHEMA_VERSION:
        raw_pool = previous.get("pool")
        raw_nodes = previous.get("by_node")
        if isinstance(raw_pool, list) and isinstance(raw_nodes, Mapping):
            prev_pool = [str(x) for x in raw_pool]
            prev_by_node = raw_nodes

    pool: list[str] = []
    pool_ids: dict[str, int] = {}

    def intern(text: str) -> int:
        existing = pool_ids.get(text)
        if existing is not None:
            return existing
        pid = len(pool)
        pool.append(text)
        pool_ids[text] = pid
        return pid

    by_node: dict[str, dict[str, Any]] = {}

    for node in sorted(nodes, key=lambda n: str(n.get("id", ""))):
        node_id = str(node.get("id", ""))
        rel_path = str(node.get("path", "") or node.get("file", ""))
        language = str(node.get("language", ""))
        entities = node.get("entities") or ()
        if not node_id or not rel_path:
            continue

        abs_path = rel_path if os.path.isabs(rel_path) else os.path.join(root, *rel_path.split("/"))
        content_hash = str(node.get("content_hash", "") or node.get("text_hash", ""))
        if not content_hash:
            try:
                with open(abs_path, "rb") as fh:
                    raw_bytes = fh.read()
                content_hash = hashlib.sha256(raw_bytes).hexdigest()[:16]
                text = raw_bytes.decode("utf-8", errors="replace")
            except OSError:
                continue
        else:
            text = None

        prev_entry = prev_by_node.get(node_id)
        if (
            isinstance(prev_entry, Mapping)
            and prev_entry.get("hash") == content_hash
            and prev_entry.get("file") == rel_path
        ):
            reused_entry: dict[str, Any] = {"file": rel_path, "hash": content_hash}
            old_mod_id = prev_entry.get("module")
            if isinstance(old_mod_id, int) and 0 <= old_mod_id < len(prev_pool):
                reused_entry["module"] = intern(prev_pool[old_mod_id])
            old_ents = prev_entry.get("entities")
            if isinstance(old_ents, Mapping):
                re_ents: dict[str, dict[str, Any]] = {}
                for ename, rec in old_ents.items():
                    if not isinstance(rec, Mapping):
                        continue
                    old_eid = rec.get("id")
                    if isinstance(old_eid, int) and 0 <= old_eid < len(prev_pool):
                        re_ents[str(ename)] = {
                            "id": intern(prev_pool[old_eid]),
                            "kind": str(rec.get("kind", "")),
                            "line": int(rec.get("line", 0)),
                        }
                if re_ents:
                    reused_entry["entities"] = re_ents
            if "module" in reused_entry or "entities" in reused_entry:
                by_node[node_id] = reused_entry
            continue

        if text is None:
            try:
                with open(abs_path, "r", encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
            except OSError:
                continue

        module_doc, ent_docs = extract_file_docs(text, language, entities)
        if not module_doc and not ent_docs:
            continue

        node_entry: dict[str, Any] = {"file": rel_path, "hash": content_hash}
        if module_doc:
            node_entry["module"] = intern(module_doc)
        if ent_docs:
            node_entry["entities"] = {
                ename: {
                    "id": intern(rec["doc"]),
                    "kind": rec["kind"],
                    "line": rec["line"],
                }
                for ename, rec in sorted(ent_docs.items())
            }
        by_node[node_id] = node_entry

    return {
        "schema": DOCS_SCHEMA_VERSION,
        "pool": pool,
        "by_node": by_node,
    }


def serialise_doc_index(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=True) + "\n"
