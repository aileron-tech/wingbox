"""Source-only behavior inspection through the shipped CLI."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def inspect_buffer(text: str, expected: int = 0) -> dict:
    with tempfile.TemporaryDirectory() as cwd:
        result = subprocess.run(
            [sys.executable, "-m", "wingbox", "inspect", "--check", "behavior", "--json", "-"],
            input=json.dumps({"buffer.ts": text}), cwd=cwd,
            env={**os.environ, "PYTHONPATH": os.pathsep.join(str(ROOT / p) for p in ("src", "scripts"))},
            capture_output=True, text=True, timeout=15,
        )
        assert result.returncode == expected, result.stderr
        assert not list(Path(cwd).iterdir())
        return json.loads(result.stdout)


class BehaviorTest(unittest.TestCase):
    def test_order(self):
        """/* REQ-BEH-001: Link successive direct awaits in one block without ordering parallel calls. */"""
        raw = """
        async function run(){
          // await comment();
          const msg = "await literal()";
          const a = await fetchA();
          await Promise.all([left(), right()]);
          if(a){await store();}
          await finish();
        }"""
        facts = inspect_buffer(raw)["relations"]
        order = [(r["source"].split("#")[-1], r["target"].split("#")[-1])
                 for r in facts if r["kind"] == "happens-before"]
        self.assertEqual(order, [("fetchA", "all"), ("all", "finish")])
        self.assertFalse(any(r["target"].endswith(("#comment", "#literal")) for r in facts))

    def test_partial(self):
        """/* REQ-BEH-002: A broken buffer has no complete structural verdict. */"""
        report = inspect_buffer("function unfinished(")
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["incomplete"], ["buffer.ts"])

    def test_typed_tag(self):
        """/* REQ-BEH-003: Preserve positions after a tagged call with type arguments. */"""
        raw = 'async function run(){ const rows=await db.rows<{n:number}[]>`ROWS`;\n await send(rows); }'
        observed = inspect_buffer(raw)
        self.assertFalse(observed["incomplete"])
        self.assertEqual([x["line"] for x in observed["relations"]
                          if x["kind"] == "calls" and x["target"].endswith("#send")], [2])

    def test_hidden_state(self):
        """/* REQ-BEH-004: Resolve hidden receiver effects across nested calls and isolate unrelated classes. */"""
        raw = """
        class Cart {
          run(){this.work()}
          work(){this.bump()}
          bump(){ const proxy=this.box; if(this.ready) proxy.count+=this.step; }
        }
        class Bag { bump(){this.total++} }
        """
        facts = inspect_buffer(raw)["relations"]
        via = [r["target"] for r in facts if r["source"].endswith("#run") and r["kind"]=="mutates-via"]
        self.assertEqual(len(via), 1)
        self.assertTrue(via[0].endswith("::this.box.count"))
        self.assertTrue(any(r["kind"]=="value-from" and r["target"].endswith("::this.step") for r in facts))
        self.assertTrue(any(r["kind"]=="guarded-by" and r["target"].endswith("::this.ready") for r in facts))

    def test_write_categories(self):
        """/* REQ-BEH-005: Track collection, delete and computed writes while separating a local read. */"""
        raw = """
        class Cart {
          add(k,item){ this.lines.push(item); this.byId[k]=item; delete this.previous; }
          read(){ return this.lines.length; }
          visit(){ this.addLine(this.slot); }
          addLine(receiver){receiver.count++; }
        }"""
        facts = inspect_buffer(raw)["relations"]
        self.assertFalse(any(r["source"].endswith("#read") and "mutates" in r["kind"] for r in facts))
        for kind, field in [("mutates","this.lines"),("mutates","this.previous"),
                            ("may-mutate","this.byId[*]"),("mutates-via","this.slot.count")]:
            self.assertTrue(any(r["kind"]==kind and r["target"].endswith("::"+field) for r in facts))

    def test_initializers_and_argument_free_reads(self):
        """/* REQ-BEH-006: Distinguish binding initialization from writes and follow a getter in an assignment. */"""
        raw = """
        class App {
          label(){return this.prefix;}
          render(){const title=this.label();this.text=title;}
        }
        """
        facts = inspect_buffer(raw)["relations"]
        self.assertFalse(any(r["kind"]=="mutates" and r["target"].endswith("::title") for r in facts))
        self.assertTrue(any(r["kind"]=="initializes" and r["target"].endswith("::title") for r in facts))
        self.assertTrue(any(r["kind"]=="value-from" and r["source"].endswith("::title")
                            and r["target"].endswith("::this.prefix") for r in facts))

    def test_branch_arms(self):
        """/* REQ-BEH-007: Keep branch inputs, opposite arms and early return continuations distinct. */"""
        raw = """
        class App {
          go(){if(this.ready){ this.sink.send(this.id); } else { this.pending=true; }}
          end(){if(!this.active)return;this.sink.write(this.other)}
          choose(){return this.visible ? this.sink.save() : this.sink.drop()}
          chooseKey(){switch(this.key){case "x": this.a(); break; default: this.b()}}
        }"""
        facts = inspect_buffer(raw)["relations"]
        kinds = {r["kind"] for r in facts}
        for kind in ("branch-input", "branch-true", "branch-false", "branch-case",
                     "branch-default", "controls-write", "controls-call", "effect-input"):
            self.assertIn(kind,kinds)
        link = next(r for r in facts if r["kind"]=="controls-call" and r["target"].endswith("#this.sink.write"))
        self.assertTrue(any(r["kind"]=="branch-false" and r["target"]==link["source"] for r in facts))

    def test_graph_index(self):
        """/* REQ-BEH-008: A cold build and rebuild retain direct decisions, never derived paths or runs. */"""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            code = root / "machine.ts"
            raw = "class M { go(){this.step()} step(){this.ok=true} send(){if(this.ok)this.bus.send()} }"
            def build():
                subprocess.run([sys.executable, "-m", "wingbox", "build", "."], cwd=root,
                               env={**os.environ, "PYTHONPATH": os.pathsep.join(str(ROOT / p) for p in ("src", "scripts"))},
                               capture_output=True, text=True, timeout=30, check=True)
                return (root / ".wingbox/index.sexp").read_text()
            code.write_text(raw)
            first = build()
            self.assertIn("(state-file ", first)
            self.assertIn(" branch-true ", first)
            self.assertIn(" mutates ", first)
            self.assertIn(" invokes ", first)
            self.assertNotIn("mutates-via", first)
            self.assertNotIn(str(root), first)
            self.assertEqual(first, build())
            code.write_text(raw.replace("if(this.ok)", ""))
            self.assertNotIn(" branch-true ", build())
            code.write_text(raw + " async function fetch(){ return db.rows<{n:number}[]>`ROWS` }")
            self.assertIn(" branch-true ", build())
            self.assertFalse((root / ".wingbox/graph-runtime.sexp").exists())

    def test_selective_index(self):
        """/* REQ-BEH-009: Index local member bodies and dependencies without recording trace data. */"""
        raw = ("class M {flag=false; run(){this.inner()} inner(){if(this.flag)this.bus.send(1)}"
               " other(){return 1}}")
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            def parts(source):
                (root / "app.ts").write_text(source)
                subprocess.run([sys.executable, "-m", "wingbox", "build", "."], cwd=root,
                               env={**os.environ, "PYTHONPATH": os.pathsep.join(str(ROOT / p) for p in ("src", "scripts"))},
                               capture_output=True, text=True, timeout=30, check=True)
                lines = (root / ".wingbox/index.sexp").read_text().splitlines()
                return {fields[2]:fields[7:] for fields in (line[:-1].split() for line in lines if line.startswith("(state-part "))}
            before = parts(raw)
            self.assertIn("M.inner", before["M.run"])
            self.assertIn("M.flag", before["M.inner"])
            after = parts("// shift\n" + raw.replace("send(1)", "send(2)"))
            self.assertNotEqual(before["M.inner"], after["M.inner"])
            self.assertEqual(before["M.run"], after["M.run"])
            self.assertEqual(before["M.other"], after["M.other"])

    def test_import_type_scope(self):
        """/* REQ-BEH-010: A named type import tracks its referenced type but not a sibling. */"""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "types.ts").write_text("export type Used=Input; export type Input=boolean; export type Other=string")
            (root / "app.ts").write_text('import type { Used } from "./types"; class M { go():Used{return this.ok} }')
            subprocess.run([sys.executable, "-m", "wingbox", "build", "."], cwd=root,
                           env={**os.environ, "PYTHONPATH": os.pathsep.join(str(ROOT / p) for p in ("src", "scripts"))},
                           capture_output=True, text=True, timeout=30, check=True)
            facts = (root / ".wingbox/index.sexp").read_text().splitlines()
            used = next(s for s in facts if s.startswith("(state-part ") and " @Used 1 1 " in s)
            leaf = used[:-1].split()[-1]
            self.assertTrue(leaf.endswith("@Used"), leaf)
            self.assertTrue(any(s.startswith(f"(state-unit {leaf} ") and s.endswith("@Input)") for s in facts))

    def test_recursion_warning(self):
        """/* REQ-BEH-011: Warn once per local recursive path with cycle length and no invented limit. */"""
        raw = ("class M {\n first(){ this.next() }\n next(){ this.first() }\n"
               " simple(){this.simple()}\n later(){setTimeout(()=>this.later(),1)}\n"
               " left(){this.common()} right(){this.common()} common(){this.count++} }")
        report = inspect_buffer(raw)
        warnings = [f for f in report["findings"] if f["code"] == "recursion-depth"]
        self.assertEqual(len(warnings), 2)
        self.assertEqual({w["line"] for w in warnings}, {3, 4})
        self.assertIn("first -> next -> first", warnings[0]["message"])
        self.assertIn("2 calls", warnings[0]["message"])
        self.assertIn("stack overflow", warnings[1]["message"])
        self.assertEqual(report["status"], "inspected")

    def test_long_acyclic_tail(self):
        """/* REQ-BEH-012: Close a shared call tail once and bind each actual receiver separately. */"""
        body = " ".join(f"m{i}(p){{this.m{i+1}(p)}}" for i in range(700))
        report = inspect_buffer("class M { left(){this.m0(this.a)} right(){this.m0(this.b)} "
                                + body + " m700(p){p.ready=true} }")
        self.assertFalse(any(f["code"] == "recursion-depth" for f in report["findings"]))
        for owner, field in [("left", "a"), ("right", "b")]:
            seen = [r["target"].split("::")[-1] for r in report["relations"]
                    if r["source"].endswith("#" + owner) and r["kind"] == "mutates-via"]
            self.assertEqual(seen, ["this." + field + ".ready"])
