"""Tests for SQL files as impact roots and schema-aware Data Access dependencies (issue #248)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CLI = [sys.executable, "-m", "wingbox"]


def _write(base: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        target = base / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


def _run(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + str(ROOT / "scripts")
    return subprocess.run(
        [*CLI, *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


class SqlImpactTests(unittest.TestCase):
    def test_migration_to_view_to_app_query_repro(self) -> None:
        """/* REQ-SQL-001: SQL migration and view files are indexed as first-class graph modules so wingbox impact traces SQL-to-SQL (:queries) and application-to-SQL (:queries :basis inferred) chains with line evidence. */"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(os.path.realpath(tmp))
            _write(
                repo,
                {
                    "migrations/001.sql": "CREATE TABLE widgets (id integer PRIMARY KEY);\n",
                    "migrations/002.sql": "CREATE VIEW visible_widgets AS SELECT id FROM widgets;\n",
                    "read.js": 'export const list = (db) => db.query("SELECT id FROM visible_widgets");\n',
                },
            )
            build = _run(repo, "build", ".")
            self.assertEqual(build.returncode, 0, build.stderr)

            impact = _run(repo, "impact", "migrations/001.sql")
            self.assertEqual(impact.returncode, 0, impact.stderr)
            self.assertIn("(impact migrations/001.sql :direct 1 :total 2", impact.stdout)
            self.assertIn("migrations/002.sql :via refs (:queries widgets)", impact.stdout)
            self.assertIn("(:through migrations/002.sql", impact.stdout)
            self.assertIn("read.js :via refs :basis inferred (:queries visible_widgets)", impact.stdout)

            impact_json = _run(repo, "impact", "migrations/001.sql", "--json")
            self.assertEqual(impact_json.returncode, 0, impact_json.stderr)
            doc = json.loads(impact_json.stdout)["impact"][0]
            self.assertEqual(doc["direct"], 1)
            self.assertEqual(doc["total"], 2)
            self.assertEqual(doc["rows"][0]["file"], "migrations/002.sql")
            self.assertEqual(doc["rows"][0]["depth"], 1)
            self.assertEqual(doc["rows"][1]["file"], "read.js")
            self.assertEqual(doc["rows"][1]["depth"], 2)
            self.assertEqual(doc["rows"][1]["through"], "migrations/002.sql")
            self.assertEqual(doc["rows"][1]["basis"], "inferred")

            mod2 = _run(repo, "module", "migrations/002.sql", "--lines")
            self.assertIn(":line 1", mod2.stdout)
            mod_js = _run(repo, "module", "read.js", "--lines")
            self.assertIn(":line 1", mod_js.stdout)

    def test_explicitly_qualified_different_schema_does_not_link_by_bare_name(self) -> None:
        """/* REQ-SQL-002: an explicitly schema-qualified SQL table or view does not become a confirmed dependency of an object in a different schema or an unqualified table by bare name alone. */"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(os.path.realpath(tmp))
            _write(
                repo,
                {
                    "migrations/001_public.sql": "CREATE TABLE widgets (id integer PRIMARY KEY);\n",
                    "migrations/002_analytics.sql": "CREATE TABLE analytics.widgets (id integer PRIMARY KEY);\n",
                    "analytics_reader.js": 'export const q = (db) => db.query("SELECT id FROM analytics.widgets");\n',
                    "other_schema_reader.js": 'export const q = (db) => db.query("SELECT id FROM billing.widgets");\n',
                },
            )
            self.assertEqual(_run(repo, "build", ".").returncode, 0)

            imp_public = _run(repo, "impact", "migrations/001_public.sql", "--json")
            self.assertEqual(imp_public.returncode, 0, imp_public.stderr)
            doc_public = json.loads(imp_public.stdout)["impact"][0]
            self.assertEqual(doc_public["total"], 0)
            self.assertNotIn("note", doc_public)  # known zero consumers, no dynamic/ambiguous gaps

            imp_analytics = _run(repo, "impact", "migrations/002_analytics.sql", "--json")
            self.assertEqual(imp_analytics.returncode, 0, imp_analytics.stderr)
            doc_analytics = json.loads(imp_analytics.stdout)["impact"][0]
            self.assertEqual(doc_analytics["direct"], 1)
            self.assertEqual([r["file"] for r in doc_analytics["rows"]], ["analytics_reader.js"])

    def test_dynamic_sql_and_ambiguous_search_path_distinguished_from_zero_consumers(self) -> None:
        """/* REQ-SQL-003: dynamic SQL table references and ambiguous search paths are distinguished from confirmed edges and known zero consumers through diagnostics and impact-incomplete-sql notes. */"""
        # 1. Dynamic SQL in JS
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(os.path.realpath(tmp))
            _write(
                repo,
                {
                    "migrations/001.sql": "CREATE TABLE widgets (id integer PRIMARY KEY);\n",
                    "dynamic_reader.js": "export const run = (db, tbl) => db.query(`SELECT id FROM ${tbl}`);\n",
                },
            )
            self.assertEqual(_run(repo, "build", ".").returncode, 0)
            imp = _run(repo, "impact", "migrations/001.sql")
            self.assertEqual(imp.returncode, 0, imp.stderr)
            self.assertIn(":direct 0 :total 0", imp.stdout)
            self.assertIn("(impact-incomplete-sql migrations/001.sql :unresolved-files dynamic_reader.js :reasons dynamic-sql)", imp.stdout)

            imp_json = _run(repo, "impact", "migrations/001.sql", "--json")
            doc = json.loads(imp_json.stdout)["impact"][0]
            self.assertIn("note", doc)

            mod = _run(repo, "module", "dynamic_reader.js")
            self.assertIn(":incomplete dynamic-sql", mod.stdout)

        # 2. Ambiguous search path (unqualified query against schema-qualified tables only)
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(os.path.realpath(tmp))
            _write(
                repo,
                {
                    "migrations/001_a.sql": "CREATE TABLE tenant_a.widgets (id integer PRIMARY KEY);\n",
                    "migrations/002_b.sql": "CREATE TABLE tenant_b.widgets (id integer PRIMARY KEY);\n",
                    "unqualified.js": 'export const list = (db) => db.query("SELECT id FROM widgets");\n',
                },
            )
            self.assertEqual(_run(repo, "build", ".").returncode, 0)
            imp_a = _run(repo, "impact", "migrations/001_a.sql")
            self.assertEqual(imp_a.returncode, 0, imp_a.stderr)
            self.assertIn(":direct 0 :total 0", imp_a.stdout)
            self.assertIn("(impact-incomplete-sql migrations/001_a.sql :unresolved-files unqualified.js :reasons ambiguous-sql)", imp_a.stdout)

    def test_plain_english_update_format_strings_are_not_false_dynamic_sql(self) -> None:
        """/* REQ-SQL-004: ordinary non-SQL format or template strings containing the word update without SQL clause framing do not emit false dynamic-sql diagnostics. */"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(os.path.realpath(tmp))
            _write(
                repo,
                {
                    "migrations/001.sql": "CREATE TABLE widgets (id integer PRIMARY KEY);\n",
                    "logger.js": (
                        'export const log = (v) => console.log("new update %s found", v);\n'
                        'export const msg = (m) => `update ${m}`;\n'
                    ),
                },
            )
            self.assertEqual(_run(repo, "build", ".").returncode, 0)
            imp = _run(repo, "impact", "migrations/001.sql", "--json")
            doc = json.loads(imp.stdout)["impact"][0]
            self.assertEqual(doc["total"], 0)
            self.assertNotIn("note", doc)


if __name__ == "__main__":
    unittest.main()
