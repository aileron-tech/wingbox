"""Tests for the sidecar string-pool docstring index (`.wingbox/index.docs.json`)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.join(REPO_ROOT, "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import build_code_graph as builder
import code_graph_search as search
import doc_index


class DocIndexTest(unittest.TestCase):
    def test_string_pool_deduplication_and_multilang_extraction(self) -> None:
        """/* REQ-DOC-016: Sidecar `.wingbox/index.docs.json` stores deduplicated docstrings in a string pool attached by graph node_id across Python, TypeScript, Go, and Rust. */"""
        with tempfile.TemporaryDirectory() as tmp:
            py_shared = '"""Shared idempotency ledger serializer."""\n'
            files = {
                "a.py": (
                    py_shared
                    + "class InvoiceStore:\n"
                    + '    """Persist immutable fiscal receipts."""\n'
                    + "    def save(self, x):\n"
                    + '        """Write receipt atomically to disk."""\n'
                    + "        return x\n"
                    + "\n"
                    + "def reconcile_balances(a, b):\n"
                    + '    """Detect unposted bank settlement drift."""\n'
                    + "    return a - b\n"
                ),
                "b.py": py_shared + "def helper():\n    return 1\n",
                "billing.ts": (
                    "/**\n * Compute VAT reverse-charge exemption codes.\n */\n"
                    "export function computeVatCode(country: string): string {\n"
                    "  return country;\n"
                    "}\n"
                ),
                "ledger.go": (
                    "// Package ledger provides double-entry posting invariants.\n"
                    "package ledger\n\n"
                    "// VerifyChecksum validates Merkle journal integrity.\n"
                    "func VerifyChecksum(raw []byte) bool {\n"
                    "    return len(raw) > 0\n"
                    "}\n"
                ),
                "engine.rs": (
                    "//! Deterministic telemetry replay engine.\n\n"
                    "/// Replay captured Modbus frames without hardware.\n"
                    "#[inline]\n"
                    "pub fn replay_frames(n: usize) -> usize {\n"
                    "    n\n"
                    "}\n"
                ),
            }
            for rel, content in files.items():
                with open(os.path.join(tmp, rel), "w", encoding="utf-8") as fh:
                    fh.write(content)

            nodes = [
                {
                    "id": "a",
                    "path": "a.py",
                    "language": "python",
                    "entities": [
                        {"name": "InvoiceStore", "kind": "cls", "line": 2},
                        {"name": "reconcile_balances", "kind": "fn", "line": 8},
                    ],
                },
                {
                    "id": "b",
                    "path": "b.py",
                    "language": "python",
                    "entities": [{"name": "helper", "kind": "fn", "line": 2}],
                },
                {
                    "id": "billing",
                    "path": "billing.ts",
                    "language": "typescript",
                    "entities": [{"name": "computeVatCode", "kind": "fn", "line": 4}],
                },
                {
                    "id": "ledger",
                    "path": "ledger.go",
                    "language": "go",
                    "entities": [{"name": "VerifyChecksum", "kind": "fn", "line": 5}],
                },
                {
                    "id": "engine",
                    "path": "engine.rs",
                    "language": "rust",
                    "entities": [{"name": "replay_frames", "kind": "fn", "line": 5}],
                },
            ]

            payload = doc_index.build_doc_index_payload(tmp, nodes)
            self.assertEqual(payload["schema"], doc_index.DOCS_SCHEMA_VERSION)
            # Deduplication: a.py and b.py share the exact same module docstring pool ID
            self.assertEqual(payload["by_node"]["a"]["module"], payload["by_node"]["b"]["module"])
            self.assertEqual(len(payload["pool"]), len(set(payload["pool"])))

            idx = doc_index.DocIndex(payload["pool"], payload["by_node"])
            self.assertEqual(idx.node_doc("a"), "Shared idempotency ledger serializer.")
            self.assertEqual(idx.entity_doc("a", "InvoiceStore"), "Persist immutable fiscal receipts.")
            self.assertEqual(idx.entity_doc("a", "InvoiceStore.save"), "Write receipt atomically to disk.")
            self.assertEqual(idx.entity_doc("a", "reconcile_balances"), "Detect unposted bank settlement drift.")
            self.assertEqual(idx.entity_doc("billing", "computeVatCode"), "Compute VAT reverse-charge exemption codes.")
            self.assertEqual(idx.node_doc("ledger"), "Package ledger provides double-entry posting invariants.")
            self.assertEqual(idx.entity_doc("ledger", "VerifyChecksum"), "VerifyChecksum validates Merkle journal integrity.")
            self.assertEqual(idx.node_doc("engine"), "Deterministic telemetry replay engine.")
            self.assertEqual(idx.entity_doc("engine", "replay_frames"), "Replay captured Modbus frames without hardware.")

            # Incremental reuse preserves identical pool & node docs
            payload2 = doc_index.build_doc_index_payload(tmp, nodes, previous=payload)
            self.assertEqual(payload2, payload)

            # BM25 docstring search retrieves by meaning even when query term is absent from identifiers
            hits = idx.search("Modbus frames hardware")
            self.assertTrue(hits)
            self.assertEqual(hits[0].node_id, "engine")
            self.assertEqual(hits[0].entity, "replay_frames")

            # Separate BM25 search directly over the deduplicated string pool fans out to all attached node_ids
            pool_hits = idx.search_pool("idempotency ledger serializer")
            self.assertTrue(pool_hits)
            self.assertEqual(pool_hits[0].doc, "Shared idempotency ledger serializer.")
            self.assertEqual(sorted(r["node_id"] for r in pool_hits[0].refs), ["a", "b"])

    def test_build_publishes_doc_index_and_wires_search_and_find_function(self) -> None:
        """/* REQ-DOC-017: `wingbox build` writes `.wingbox/index.docs.json` alongside `index.sexp`, and `search`, `find_function --json`, and `docs --json` resolve docstrings by graph node_id. */"""
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "pkg"), exist_ok=True)
            with open(os.path.join(tmp, "pkg", "settlement.py"), "w", encoding="utf-8") as fh:
                fh.write(
                    '"""Reconciliation workflow for European SEPA wire transfers."""\n\n'
                    "def run_job(items):\n"
                    '    """Match incoming IBAN remittance advices against open invoices."""\n'
                    "    return len(items)\n"
                )
            with open(os.path.join(tmp, "pkg", "util.py"), "w", encoding="utf-8") as fh:
                fh.write("def noop():\n    return None\n")

            rc = builder.main(["--root", tmp, "--full"])
            self.assertEqual(rc, 0)

            map_path = os.path.join(tmp, ".wingbox", "index.sexp")
            dpath = doc_index.docs_path(map_path)
            self.assertTrue(os.path.isfile(dpath))

            raw_docs = json.loads(open(dpath, "r", encoding="utf-8").read())
            self.assertIn("pkg/settlement", raw_docs["by_node"])
            self.assertNotIn("pkg/util", raw_docs["by_node"])

            g = search.CodeGraph()
            loaded = g.load(map_path, tmp)
            self.assertNotIsInstance(loaded, search.MapLoadErr)

            # `fuzzy_search_modules` (backing `wingbox search` & `quick`) finds pkg/settlement via docstring terms
            found_mods = g.fuzzy_search_modules("SEPA remittance IBAN")
            self.assertIn("pkg/settlement", found_mods)

            # `find_function --json` attaches `doc` from the sidecar pool by node_id
            fn_doc = search.find_function_json(g, "run_job")
            self.assertEqual(len(fn_doc["functions"]), 1)
            self.assertEqual(
                fn_doc["functions"][0]["doc"],
                "Match incoming IBAN remittance advices against open invoices.",
            )

            # `docs --json` supports both exact node_id lookup and BM25 search
            by_node = search.docs_json(g, "pkg/settlement")
            self.assertEqual(by_node["mode"], "node")
            self.assertEqual(by_node["module_doc"], "Reconciliation workflow for European SEPA wire transfers.")
            self.assertEqual(by_node["entities"][0]["name"], "run_job")

            by_query = search.docs_json(g, "IBAN remittance")
            self.assertEqual(by_query["mode"], "search")
            self.assertEqual(by_query["hits"][0]["node_id"], "pkg/settlement")
            self.assertEqual(by_query["hits"][0]["entity"], "run_job")

            by_pool = search.docs_json(g, "SEPA wire transfers", pool_only=True)
            self.assertEqual(by_pool["mode"], "pool")
            self.assertEqual(by_pool["hits"][0]["refs"][0]["node_id"], "pkg/settlement")


if __name__ == "__main__":
    unittest.main()
