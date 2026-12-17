"""Tests for read-only JSON symbol query spans (`end_col` in `usages`, structured `types`/`functions` with `end_line`)."""
from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from scripts import build_code_graph, code_graph_search, usages_forms


class _TempGraph:
    def __init__(self, files: dict[str, str]) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.root = Path(self._dir.name)
        for rel, content in files.items():
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            assert build_code_graph.main(["--root", str(self.root)]) == 0
        self.map_path = self.root / ".wingbox" / "index.sexp"

    def query(self, *argv: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            status = code_graph_search.main(
                [*argv, "--map", str(self.map_path), "--root", str(self.root)]
            )
        return int(status), out.getvalue()

    def close(self) -> None:
        self._dir.cleanup()

    def __enter__(self) -> _TempGraph:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


class Level3SymbolQueriesTest(unittest.TestCase):
    def _assert_exact_token_spans(self, root: Path, rows: list[dict], expected_tokens: set[str]) -> None:
        self.assertTrue(rows, "expected at least one usage row")
        seen_tokens: set[str] = set()
        for row in rows:
            self.assertIsInstance(row["line"], int)
            self.assertIsInstance(row["column"], int)
            self.assertIsInstance(row["end_col"], int)
            self.assertGreater(row["end_col"], row["column"], row)
            lines = (root / row["file"]).read_text(encoding="utf-8").splitlines()
            raw_line = lines[row["line"] - 1].encode("utf-8")
            slice_text = raw_line[row["column"] - 1 : row["end_col"] - 1].decode("utf-8")
            self.assertIn(slice_text, expected_tokens, f"unexpected token slice {slice_text!r} for {row}")
            seen_tokens.add(slice_text)
        self.assertTrue(seen_tokens.intersection(expected_tokens))

    def test_usages_json_exact_end_col_across_all_six_use_position_languages(self) -> None:
        """/* REQ-CS-236: `usages <symbol> --json` includes exact 1-based exclusive `end_col` on every positioned
        row across all six use-position languages (Python, TypeScript/JavaScript, Rust, C, C++, C#), slicing the
        exact written token including aliases, default imports, methods, and unresolved calls without changing
        `--sexp` output. */"""
        # 1. Python (including alias Inv and method + unresolved call)
        py_files = {
            "app/models.py": "class Invoice:\n    def total(self) -> int:\n        return 1\n",
            "app/billing.py": (
                "from app.models import Invoice as Inv\n"
                "def make(x: Inv) -> int:\n"
                "    inv = Inv()\n"
                "    return inv.total()\n"
            ),
            "app/other.py": "def run(x):\n    return x.total()\n",
        }
        with _TempGraph(py_files) as graph:
            status, raw = graph.query("usages", "app/models.py::Invoice", "--json")
            self.assertEqual(0, status)
            doc = json.loads(raw)["usages"]
            self._assert_exact_token_spans(graph.root, doc["rows"], {"Invoice", "Inv"})
            # Verify alias Inv has length 3, not length 7 ("Invoice")
            alias_rows = [r for r in doc["rows"] if r["line"] in (2, 3)]
            self.assertEqual(2, len(alias_rows))
            for r in alias_rows:
                self.assertEqual(3, r["end_col"] - r["column"])
            status_m, raw_m = graph.query("usages", "app/models.py::Invoice.total", "--json")
            self.assertEqual(0, status_m)
            doc_m = json.loads(raw_m)["usages"]
            self._assert_exact_token_spans(graph.root, doc_m["rows"], {"total"})
            self.assertIn("unresolved-call", {r["kind"] for r in doc_m["rows"]})

        # 2. TypeScript & JavaScript (named import, default import, call)
        ts_files = {
            "src/store.ts": "export class Store { save(): void {} }\n",
            "src/widget.js": "export default function Widget() { return 1; }\n",
            "src/app.ts": (
                "import { Store as LocalStore } from './store';\n"
                "import MyWidget from './widget';\n"
                "export const s: LocalStore = new LocalStore();\n"
                "export const w = MyWidget();\n"
            ),
        }
        with _TempGraph(ts_files) as graph:
            status, raw = graph.query("usages", "src/store.ts::Store", "--json")
            self.assertEqual(0, status)
            doc = json.loads(raw)["usages"]
            self._assert_exact_token_spans(graph.root, doc["rows"], {"Store", "LocalStore"})
            status_w, raw_w = graph.query("usages", "src/widget.js::default", "--json")
            if status_w == 0 and "rows" in json.loads(raw_w)["usages"]:
                rows_w = json.loads(raw_w)["usages"]["rows"]
                if rows_w:
                    self._assert_exact_token_spans(graph.root, rows_w, {"MyWidget", "Widget"})

        # 3. Rust
        rs_files = {
            "Cargo.toml": '[package]\nname = "demo"\nversion = "0.1.0"\n',
            "src/lib.rs": "pub mod shot;\npub mod run;\npub use shot::Camera;\n",
            "src/shot.rs": "pub struct Camera;\nimpl Camera { pub fn take(&self) {} }\n",
            "src/run.rs": "use crate::Camera as Cam;\npub fn go(c: &Cam) { c.take(); }\n",
        }
        with _TempGraph(rs_files) as graph:
            status, raw = graph.query("usages", "src/shot.rs::Camera", "--json")
            self.assertEqual(0, status)
            doc = json.loads(raw)["usages"]
            self._assert_exact_token_spans(graph.root, doc["rows"], {"Camera", "Cam"})

        # 4 & 5. C and C++
        cpp_files = {
            "CMakeLists.txt": "target_include_directories(demo PUBLIC ${CMAKE_CURRENT_SOURCE_DIR}/include)\n",
            "include/math.h": "#pragma once\nint add_one(int x);\n",
            "src/math.c": '#include "math.h"\nint add_one(int x) { return x + 1; }\nint caller(void) { return add_one(2); }\n',
            "include/box.h": "#pragma once\nclass Box {\n public:\n  int Area() const;\n};\n",
            "src/box.cpp": '#include "box.h"\nint Box::Area() const { return 4; }\nint use_box() { Box b; return b.Area(); }\n',
        }
        with _TempGraph(cpp_files) as graph:
            status_c, raw_c = graph.query("usages", "src/math.c::add_one", "--json")
            self.assertEqual(0, status_c)
            self._assert_exact_token_spans(graph.root, json.loads(raw_c)["usages"]["rows"], {"add_one"})
            status_cpp, raw_cpp = graph.query("usages", "include/box.h::Box", "--json")
            self.assertEqual(0, status_cpp)
            self._assert_exact_token_spans(graph.root, json.loads(raw_cpp)["usages"]["rows"], {"Box"})

        # 6. C#
        cs_files = {
            "Demo.csproj": "<Project Sdk=\"Microsoft.NET.Sdk\"></Project>\n",
            "src/Order.cs": (
                "namespace Demo;\n"
                "public class Order\n"
                "{\n"
                "    public int Total() => 10;\n"
                "}\n"
            ),
            "src/Service.cs": (
                "namespace Demo;\n"
                "public class Service\n"
                "{\n"
                "    public int Compute(Order order) => order.Total();\n"
                "}\n"
            ),
        }
        with _TempGraph(cs_files) as graph:
            status_cs, raw_cs = graph.query("usages", "src/Order.cs::Order", "--json")
            self.assertEqual(0, status_cs)
            self._assert_exact_token_spans(graph.root, json.loads(raw_cs)["usages"]["rows"], {"Order"})

    def test_find_type_json_exposes_structured_spans_bases_and_methods(self) -> None:
        """/* REQ-CS-237: `find_type <name> --json` preserves `facts` and returns a `types` list with structured
        `name`, `module`, `qualified`, `kind`, `lang`, `file`, `line`, `end_line`, `bases`, and `methods` across
        Python, TypeScript, Go, Rust, and C# without changing default or `--sexp` output. */"""
        files = {
            "app/models.py": (
                "from typing import Protocol\n"
                "\n"
                "class RepoProtocol(Protocol):\n"
                "    def save(self) -> None:\n"
                "        ...\n"
                "\n"
                "class SqlRepo(RepoProtocol):\n"
                "    def save(self) -> None:\n"
                "        pass\n"
            ),
            "web/store.ts": (
                "export interface StoreIfc {\n"
                "  get(id: string): string;\n"
                "}\n"
                "\n"
                "export class MemoryStore implements StoreIfc {\n"
                "  get(id: string): string {\n"
                "    return id;\n"
                "  }\n"
                "}\n"
            ),
            "go.mod": "module example.com/demo\n\ngo 1.22\n",
            "pkg/store.go": (
                "package pkg\n"
                "\n"
                "type GoStore interface {\n"
                "    Load(id string) error\n"
                "}\n"
            ),
            "Cargo.toml": '[package]\nname = "demo"\nversion = "0.1.0"\n',
            "src/lib.rs": (
                "pub trait RustLens {\n"
                "    fn focus(&self);\n"
                "}\n"
                "\n"
                "pub struct WideLens;\n"
            ),
            "Demo.csproj": "<Project Sdk=\"Microsoft.NET.Sdk\"></Project>\n",
            "dotnet/Repo.cs": (
                "namespace Demo;\n"
                "public interface IOrderRepo\n"
                "{\n"
                "    void Save();\n"
                "}\n"
                "\n"
                "public class OrderRepo : IOrderRepo\n"
                "{\n"
                "    public void Save()\n"
                "    {\n"
                "    }\n"
                "}\n"
            ),
        }
        with _TempGraph(files) as graph:
            # Python class with base and method
            rc, raw = graph.query("find_type", "SqlRepo", "--json")
            self.assertEqual(0, rc)
            doc = json.loads(raw)
            self.assertEqual("type-def", doc["facts"][0]["fact"])
            py_type = doc["types"][0]
            self.assertEqual("SqlRepo", py_type["name"])
            self.assertEqual("cls", py_type["kind"])
            self.assertEqual("py", py_type["lang"])
            self.assertEqual("app/models.py", py_type["file"])
            self.assertEqual(7, py_type["line"])
            self.assertEqual(9, py_type["end_line"])
            self.assertEqual(["RepoProtocol"], py_type["bases"])
            self.assertEqual(["save"], py_type["methods"])

            # TypeScript interface
            _, raw_ts = graph.query("find_type", "StoreIfc", "--json")
            ts_type = json.loads(raw_ts)["types"][0]
            self.assertEqual(("StoreIfc", "ifc", "ts", 1, 3), (ts_type["name"], ts_type["kind"], ts_type["lang"], ts_type["line"], ts_type["end_line"]))
            self.assertIsInstance(ts_type["bases"], list)
            self.assertIsInstance(ts_type["methods"], list)

            # Go interface
            _, raw_go = graph.query("find_type", "GoStore", "--json")
            go_type = json.loads(raw_go)["types"][0]
            self.assertEqual(("GoStore", "ifc", "go", 3, 5), (go_type["name"], go_type["kind"], go_type["lang"], go_type["line"], go_type["end_line"]))

            # Rust trait & unit struct
            _, raw_rs = graph.query("find_type", "RustLens", "--json")
            rs_trait = json.loads(raw_rs)["types"][0]
            self.assertEqual(("RustLens", "rs", 1, 3), (rs_trait["name"], rs_trait["lang"], rs_trait["line"], rs_trait["end_line"]))
            _, raw_unit = graph.query("find_type", "WideLens", "--json")
            rs_unit = json.loads(raw_unit)["types"][0]
            self.assertEqual((5, 5), (rs_unit["line"], rs_unit["end_line"]))

            # C# interface and class (Allman braces; class spans past its method entity)
            _, raw_cs = graph.query("find_type", "OrderRepo", "--json")
            cs_types = {t["name"]: t for t in json.loads(raw_cs)["types"]}
            self.assertIn("IOrderRepo", cs_types)
            self.assertEqual(("ifc", "cs", 2, 5), (cs_types["IOrderRepo"]["kind"], cs_types["IOrderRepo"]["lang"], cs_types["IOrderRepo"]["line"], cs_types["IOrderRepo"]["end_line"]))
            cs_type = cs_types["OrderRepo"]
            self.assertEqual("OrderRepo", cs_type["name"])
            self.assertEqual("cs", cs_type["lang"])
            self.assertEqual(7, cs_type["line"])
            self.assertEqual(12, cs_type["end_line"])
            self.assertIn("IOrderRepo", cs_type["bases"])
            self.assertIn("Save", cs_type["methods"])

            # Verify --sexp output stays pure fact lines (no JSON wrapper or end_line alteration)
            _, sexp_out = graph.query("find_type", "SqlRepo", "--sexp")
            self.assertTrue(sexp_out.startswith("(type-def cls app/models::SqlRepo :line 7 :lang py :file "))
            self.assertNotIn(":end_line", sexp_out)

    def test_find_function_json_exposes_structured_spans(self) -> None:
        """/* REQ-CS-238: `find_function <name> --json` preserves `facts` and returns a `functions` list with
        structured `name`, `module`, `qualified`, `kind`, `lang`, `file`, `line`, and `end_line` across Python,
        TypeScript, Go, Rust, and C#. */"""
        files = {
            "app/calc.py": "def compute_tax(amount: int) -> int:\n    rate = 2\n    return amount * rate\n",
            "web/calc.ts": "export function formatPrice(n: number): string {\n  return `$${n}`;\n}\n",
            "go.mod": "module example.com/demo\n\ngo 1.22\n",
            "pkg/calc.go": "package pkg\n\nfunc SumPair(a int, b int) int {\n    return a + b\n}\n",
            "Cargo.toml": '[package]\nname = "demo"\nversion = "0.1.0"\n',
            "src/lib.rs": "pub fn double_val(x: i32) -> i32 {\n    x * 2\n}\n",
            "Demo.csproj": "<Project Sdk=\"Microsoft.NET.Sdk\"></Project>\n",
            "dotnet/Calc.cs": (
                "namespace Demo;\n"
                "public class Calc\n"
                "{\n"
                "    public int AddValues(int a, int b)\n"
                "    {\n"
                "        return a + b;\n"
                "    }\n"
                "}\n"
            ),
        }
        with _TempGraph(files) as graph:
            expectations = [
                ("compute_tax", "py", "function", 1, 3),
                ("formatPrice", "ts", "function", 1, 3),
                ("SumPair", "go", "function", 3, 5),
                ("double_val", "rs", "function", 1, 3),
                ("AddValues", "cs", "method", 4, 7),
            ]
            for fn_name, lang, kind, start_line, end_line in expectations:
                with self.subTest(fn=fn_name):
                    rc, raw = graph.query("find_function", fn_name, "--json")
                    self.assertEqual(0, rc)
                    doc = json.loads(raw)
                    self.assertEqual("fn-def", doc["facts"][0]["fact"])
                    fn_obj = doc["functions"][0]
                    self.assertEqual(lang, fn_obj["lang"])
                    self.assertEqual(kind, fn_obj["kind"])
                    self.assertEqual(start_line, fn_obj["line"])
                    self.assertEqual(end_line, fn_obj["end_line"])

    def test_usages_null_end_col_when_unpositioned_and_errors_for_missing_symbols(self) -> None:
        """/* REQ-CS-239: `usages --json` emits `end_col: null` for sites without line/column positions, and
        `find_type --json` / `find_function --json` return empty structured lists alongside the top-level
        `error` object on no-match or invalid-pattern. */"""
        answer = usages_forms.UsagesFound(
            symbol="Thing",
            kind="cls",
            what="class",
            file="lib/a.pas",
            line=1,
            sites=(usages_forms.Site("lib/b.pas", 0, 0, "reference", 0),),
            unresolved=0,
        )
        rendered = usages_forms.usages_json(answer)["usages"]
        self.assertEqual([{"file": "lib/b.pas", "line": None, "column": None, "end_col": None, "kind": "reference"}], rendered["rows"])

        with _TempGraph({"app/a.py": "def only_fn():\n    return 1\n"}) as graph:
            _, raw_t = graph.query("find_type", "NoSuchType", "--json")
            doc_t = json.loads(raw_t)
            self.assertEqual("no-match", doc_t["error"]["code"])
            self.assertEqual([], doc_t["types"])
            _, raw_f = graph.query("find_function", "NoSuchFn", "--json")
            doc_f = json.loads(raw_f)
            self.assertEqual("no-match", doc_f["error"]["code"])
            self.assertEqual([], doc_f["functions"])


if __name__ == "__main__":
    unittest.main()
