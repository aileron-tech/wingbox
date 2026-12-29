"""Tests for static polyglot BehaviorIR lowering (Python, Go, TypeScript)."""
import os
import sys
import unittest
from pathlib import Path

_SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from wingbox.behavior_ir import extract_behavior_ir


class BehaviorIRTest(unittest.TestCase):
    def test_python_try_except_finally_lowering(self):
        """/* REQ-BEH-025: Lower Python class state, external calls, and try/except/finally statically without execution. */"""
        src = """
class Vault:
    def __init__(self, risk, bank):
        self.busy = False
        self.balance = 1000
        self.risk = risk
        self.bank = bank

    def withdraw(self, uid, amt):
        if self.busy:
            raise RuntimeError("busy")
        self.busy = True
        try:
            ok = self.risk.approve(uid)
            if not ok:
                raise ValueError("denied")
            self.bank.withdraw(uid, amt)
            self.balance -= amt
        finally:
            self.busy = False
"""
        mods = extract_behavior_ir("vault.py", src)
        self.assertEqual(len(mods), 1)
        m = mods[0]
        self.assertEqual(m["language"], "py")
        self.assertEqual(m["initialState"], {"busy": False, "balance": 1000})
        proc = m["procs"]["withdraw"]
        kinds = {n["kind"] for n in proc["nodes"].values()}
        self.assertTrue({"assign", "branch", "call_external", "exit_ok", "exit_error"}.issubset(kinds))

    def test_go_defer_and_err_lowering(self):
        """/* REQ-BEH-026: Lower Go struct fields, error returns, and defer cleanup statically without execution. */"""
        src = """package escrow
type Escrow struct {
    busy bool
    settled bool
    ledger Ledger
}
func (e *Escrow) Transfer(acct string, amt int) error {
    if e.busy { return errors.New("busy") }
    e.busy = true
    defer func() { e.busy = false }()
    err := e.ledger.Send(acct, amt)
    if err != nil { return err }
    e.settled = true
    return nil
}
"""
        mods = extract_behavior_ir("escrow.go", src)
        self.assertEqual(len(mods), 1)
        m = mods[0]
        self.assertEqual(m["language"], "go")
        self.assertEqual(m["initialState"], {"busy": False, "settled": False})
        proc = m["procs"]["Transfer"]
        calls = [n for n in proc["nodes"].values() if n["kind"] == "call_external"]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["boundary"], "ledger.Send")
        self.assertEqual(calls[0]["errorLocal"], "err")

    def test_dangerous_code_never_executes(self):
        """/* REQ-BEH-027: Static BehaviorIR extraction never executes dangerous payloads in Python, Go, or TypeScript. */"""
        canary = Path("/tmp/wingbox_unit_canary_must_not_exist")
        if canary.exists():
            canary.unlink()
        extract_behavior_ir("evil.py", f'import os\nclass E:\n    def run(self):\n        os.system("touch {canary}")\n')
        extract_behavior_ir("evil.go", f'package p\ntype E struct{{}}\nfunc (e *E) Run(){{ exec.Command("touch", "{canary}").Run() }}')
        extract_behavior_ir("evil.ts", f'class E {{ run() {{ fs.writeFileSync("{canary}", "x"); }} }}')
        self.assertFalse(canary.exists())

    def test_switch_constructor_and_top_level_lowering(self):
        """/* REQ-BEH-028: Lower switch/match statements, TS constructor fields, and top-level functions across Python, Go, and TypeScript. */"""
        py_mods = extract_behavior_ir(
            "router.py",
            """
def route(state):
    match state:
        case "open" | "ready":
            return 1
        case _:
            return 0
""",
        )
        self.assertEqual(len(py_mods), 1)
        self.assertEqual(py_mods[0]["owner"], "<module>")
        py_branches = [n for n in py_mods[0]["procs"]["route"]["nodes"].values() if n["kind"] == "branch"]
        self.assertTrue(any(str(n.get("site", "")).startswith("switch:") for n in py_branches))

        go_mods = extract_behavior_ir(
            "router.go",
            """package router
func Route(state string) int {
    switch state {
    case "open", "ready":
        return 1
    default:
        return 0
    }
}
""",
        )
        self.assertEqual(len(go_mods), 1)
        self.assertEqual(go_mods[0]["owner"], "<module>")
        go_branches = [n for n in go_mods[0]["procs"]["Route"]["nodes"].values() if n["kind"] == "branch"]
        self.assertTrue(any(str(n.get("site", "")).startswith("switch:") for n in go_branches))

        ts_mods = extract_behavior_ir(
            "router.ts",
            """
export class Machine {
  mode: string;
  constructor() {
    this.mode = "idle";
  }
  step() {
    switch (this.mode) {
      case "idle":
      case "ready":
        return 1;
      default:
        return 0;
    }
  }
}
export function helper(x: number) {
  return x + 1;
}
export const arrowHelper = (x: number) => x - 1;
""",
        )
        by_owner = {m["owner"]: m for m in ts_mods}
        self.assertIn("Machine", by_owner)
        self.assertIn("<module>", by_owner)
        self.assertEqual(by_owner["Machine"]["initialState"], {"mode": "idle"})
        ts_branches = [n for n in by_owner["Machine"]["procs"]["step"]["nodes"].values() if n["kind"] == "branch"]
        self.assertTrue(any(str(n.get("site", "")).startswith("switch:") for n in ts_branches))
        self.assertIn("helper", by_owner["<module>"]["procs"])
        self.assertIn("arrowHelper", by_owner["<module>"]["procs"])

    def test_aliasing_field_types_loops_and_prop_writes(self):
        """/* REQ-BEH-029: Lower receiver aliasing, field type annotations, bounded loops, prop writes, and multi-statement Promise callbacks statically. */"""
        ts_mods = extract_behavior_ir(
            "svc.ts",
            """
import { Ledger } from "./ledger";
export class Svc {
  constructor(private readonly ledger: Ledger) {}
  private getClient(tx?: any) { return tx ?? this.prisma; }
  async process(items: string[], session: any, tx?: any) {
    const client = this.getClient(tx);
    for (const it of items) {
      await client.audit.create(it);
    }
    session.status = "verified" as any;
    return new Promise((resolve, reject) => {
      const topic = "t";
      this.bus.subscribe(topic, (err) => {
        if (err) reject(err);
        else resolve();
      });
    });
  }
}
""",
        )
        m = ts_mods[0]
        self.assertEqual(m["fieldTypes"], {"ledger": "Ledger"})
        self.assertEqual(m["writtenProps"].get("status"), ["verified"])
        calls = [n for n in m["procs"]["process"]["nodes"].values() if n["kind"] == "call_external"]
        boundaries = {c["boundary"] for c in calls}
        self.assertIn("prisma.audit.create", boundaries)
        sub = next(c for c in calls if c["boundary"] == "bus.subscribe")
        self.assertEqual(sub["cbParamCount"], 1)

        py_mods = extract_behavior_ir(
            "svc.py",
            """
from ledger import Ledger
class Svc:
    def __init__(self, ledger: Ledger):
        self.ledger = ledger
    def batch(self, items, tx=None):
        client = tx or self.db
        for it in items:
            client.save(it)
""",
        )
        pm = py_mods[0]
        self.assertEqual(pm["fieldTypes"], {"ledger": "Ledger"})
        py_calls = [n["boundary"] for n in pm["procs"]["batch"]["nodes"].values() if n["kind"] == "call_external"]
        self.assertIn("db.save", py_calls)

    def test_in_loop_call_tagging_across_languages(self):
        """/* REQ-BEH-030: Tag call_external and call_internal nodes inside for/while loops with inLoop=True across Python, Go, and TypeScript. */"""
        py_m = extract_behavior_ir("p.py", "class C:\n  def run(self, xs):\n    self.db.open()\n    for x in xs:\n      self.db.save(x)\n")[0]
        go_m = extract_behavior_ir("g.go", "package g\ntype C struct{}\nfunc (c *C) Run(xs []int) {\n  c.db.Open()\n  for _, x := range xs {\n    c.db.Save(x)\n  }\n}\n")[0]
        ts_m = extract_behavior_ir("t.ts", "export class C {\n  async run(xs: string[]) {\n    await this.db.open();\n    for (const x of xs) {\n      await this.db.save(x);\n    }\n  }\n}\n")[0]
        for m, proc in [(py_m, "run"), (go_m, "Run"), (ts_m, "run")]:
            calls = {n["boundary"]: n.get("inLoop", False) for n in m["procs"][proc]["nodes"].values() if n["kind"] == "call_external"}
            save_key = next(k for k in calls if k.lower().endswith(".save"))
            open_key = next(k for k in calls if k.lower().endswith(".open"))
            self.assertTrue(calls[save_key])
            self.assertFalse(calls[open_key])

    def test_promise_callback_and_stream_end_extraction(self):
        """/* REQ-BEH-031: Extract unsubscribe, client.end, and stream on('end') promises with accurate close/aborted/timeout guard flags. */"""
        src = """
export class Gateway {
  async detach(topic: string) {
    return new Promise<void>((resolve, reject) => {
      this.client.unsubscribe(topic, (err) => {
        if (err) reject(err);
        else resolve();
      });
    });
  }
  async shutdown() {
    return new Promise<void>((resolve) => {
      if (this.client) {
        this.client.end(true, resolve);
      }
    });
  }
  async readStream(req: any) {
    return new Promise<string>((resolve) => {
      let body = "";
      req.on("data", (chunk: string) => { body += chunk; });
      req.on("end", () => resolve(body));
    });
  }
  async readStreamSafe(req: any) {
    return new Promise<string>((resolve, reject) => {
      let body = "";
      req.on("data", (chunk: string) => { body += chunk; });
      req.on("aborted", () => reject(new Error("aborted")));
      req.on("close", () => reject(new Error("closed")));
      req.on("end", () => resolve(body));
    });
  }
}
"""
        mods = extract_behavior_ir("gateway.ts", src)
        self.assertEqual(len(mods), 1)
        procs = mods[0]["procs"]

        detach_calls = [n for n in procs["detach"]["nodes"].values() if n["kind"] == "call_external"]
        self.assertTrue(any(c["boundary"] == "client.unsubscribe" and c["hasCloseGuard"] is False for c in detach_calls))

        shutdown_calls = [n for n in procs["shutdown"]["nodes"].values() if n["kind"] == "call_external"]
        self.assertTrue(any(c["boundary"] == "client.end" and c["hasCloseGuard"] is False for c in shutdown_calls))

        stream_calls = [n for n in procs["readStream"]["nodes"].values() if n["kind"] == "call_external"]
        self.assertTrue(any(c["boundary"] == "req.on_end" and c["hasCloseGuard"] is False for c in stream_calls))

        safe_calls = [n for n in procs["readStreamSafe"]["nodes"].values() if n["kind"] == "call_external"]
        self.assertTrue(any(c["boundary"] == "req.on_end" and c["hasCloseGuard"] is True for c in safe_calls))

    def test_go_split_file_struct_receivers(self):
        """/* REQ-BEH-078: Synthesize IRModule for Go method_declaration whose receiver struct is declared in another file. */"""
        src = """package server
func (s *Server) HandleCreate(w ResponseWriter, r *Request) error {
    if len(r.Body) == 0 {
        return errors.New("empty")
    }
    err := s.db.InsertRow(r.ID)
    if err != nil {
        return err
    }
    return nil
}
"""
        mods = extract_behavior_ir("handlers.go", src)
        self.assertEqual(len(mods), 1)
        m = mods[0]
        self.assertEqual(m["owner"], "Server")
        self.assertEqual(m["initialState"], {})
        self.assertIn("HandleCreate", m["procs"])
        nodes = m["procs"]["HandleCreate"]["nodes"].values()
        self.assertTrue(any(n["kind"] == "call_external" and n["boundary"] == "db.InsertRow" for n in nodes))
        self.assertTrue(any(n["kind"] == "branch" and n["cond"].get("op") == "bin" for n in nodes))

    def test_ts_route_handlers_effect_combinators_closures_and_iifes(self):
        """/* REQ-BEH-079: Lower Express route handlers, Effect combinators (onInterrupt, retry, catchTag, catchAll, catchDecoding, acquireRelease), closure let state, inline .map/.forEach loops, and async IIFEs into static BehaviorIR. */"""
        express_src = """
function registerEndpoints(app: any) {
  app.post("/workspace/:slug/chat", [authMiddleware], async (req: any, res: any) => {
    try {
      const reply = await chatService.send(req.body);
      res.status(200).json(reply);
    } catch (e) {
      res.status(500).end();
    }
  });
}
"""
        ex_mods = extract_behavior_ir("chat.js", express_src)
        self.assertEqual(len(ex_mods), 1)
        ex_procs = ex_mods[0]["procs"]
        self.assertIn("registerEndpoints", ex_procs)
        self.assertIn("route_POST_/workspace/:slug/chat", ex_procs)
        route_calls = {
            n["boundary"]
            for n in ex_procs["route_POST_/workspace/:slug/chat"]["nodes"].values()
            if n["kind"] == "call_external"
        }
        self.assertIn("chatService.send", route_calls)

        effect_src = """
export class TunnelService extends Context.Service<TunnelService, any>()("TunnelService") {}
const make = Effect.gen(function* () {
  let connectionScope = null;
  let retries = 0;
  const closeConnection = Effect.gen(function* () {
    if (connectionScope) {
      yield* Scope.close(connectionScope);
      connectionScope = null;
    }
  });
  const connect = Effect.fn("TunnelService.connect")(function* () {
    retries += 1;
    connectionScope = yield* Scope.make();
    return yield* transport.open().pipe(
      Effect.onInterrupt(() => closeConnection),
      Effect.retry(Schedule.recurs(3)),
      Effect.catchTag("NetErr", () => fallback.recover()),
      Effect.catchAll(() => logger.error("failed")),
    );
  });
  const managed = () =>
    Effect.acquireRelease(
      () => pool.acquire(),
      () => pool.release(),
    );
  return { connect, managed };
});
export const PayloadSchema = Schema.String.pipe(
  Schema.catchDecoding(() => fallbackDecode()),
);
"""
        ef_mods = extract_behavior_ir("tunnel.ts", effect_src)
        by_owner = {m["owner"]: m for m in ef_mods}
        self.assertIn("TunnelService", by_owner)
        svc = by_owner["TunnelService"]
        self.assertEqual(svc["initialState"], {"connectionScope": None, "retries": 0})
        connect_nodes = list(svc["procs"]["connect"]["nodes"].values())
        connect_calls = {n["boundary"] for n in connect_nodes if n["kind"] == "call_external"}
        connect_internals = {n["proc"] for n in connect_nodes if n["kind"] == "call_internal"}
        self.assertIn("transport.open", connect_calls)
        self.assertIn("closeConnection", connect_internals)
        self.assertIn("Effect.retry", connect_calls)
        self.assertIn("fallback.recover", connect_calls)
        self.assertIn("logger.error", connect_calls)
        field_writes = {n["target"] for n in connect_nodes if n["kind"] == "assign" and n["scope"] == "field"}
        self.assertIn("connectionScope", field_writes)
        self.assertIn("retries", field_writes)

        managed_calls = {n["boundary"] for n in svc["procs"]["managed"]["nodes"].values() if n["kind"] == "call_external"}
        self.assertIn("pool.acquire", managed_calls)
        self.assertIn("pool.release", managed_calls)

        self.assertIn("<module>", by_owner)
        self.assertIn("PayloadSchema", by_owner["<module>"]["procs"])
        schema_calls = {
            n["boundary"]
            for n in by_owner["<module>"]["procs"]["PayloadSchema"]["nodes"].values()
            if n["kind"] == "call_external"
        }
        self.assertIn("fallbackDecode", schema_calls)

        closure_src = """
export class SyncWorker {
  async apply(labels: string[]) {
    await Promise.all(labels.map(async (label) => {
      await this.imap.addLabel(label);
    }));
    const pending = (async () => {
      await this.store.flush();
    })();
    return pending;
  }
}
"""
        cl_mods = extract_behavior_ir("sync.ts", closure_src)
        cl_calls = [n for n in cl_mods[0]["procs"]["apply"]["nodes"].values() if n["kind"] == "call_external"]
        self.assertTrue(any(c["boundary"] == "imap.addLabel" and c.get("inLoop") is True for c in cl_calls))
        self.assertTrue(any(c["boundary"] == "store.flush" for c in cl_calls))

    def test_python_with_in_not_in_and_len_lowering(self):
        """/* REQ-BEH-080: Lower Python with/async with blocks, in/not in membership checks, and len() calls into static BehaviorIR without execution. */"""
        src = """
class CloudClient:
    def submit(self, path, mode, items):
        if mode not in (None, "standard", "flash"):
            raise ValueError("bad mode")
        if len(items) > 5:
            return None
        with open(path, "rb") as fh:
            resp = self._http.post("/upload", fh)
        return resp
"""
        mods = extract_behavior_ir("cloud.py", src)
        self.assertEqual(len(mods), 1)
        nodes = list(mods[0]["procs"]["submit"]["nodes"].values())
        calls = {n["boundary"] for n in nodes if n["kind"] == "call_external"}
        self.assertIn("open", calls)
        self.assertIn("_http.post", calls)
        branches = [n["cond"] for n in nodes if n["kind"] == "branch"]
        # `mode not in (None, "standard", "flash")` lowers to `&&` of `!=` comparisons (not lit(None))
        self.assertTrue(any(c.get("op") == "bin" and c.get("kind") == "&&" for c in branches))
        # `len(items) > 5` lowers to prop(local("items"), "length") > 5
        self.assertTrue(
            any(
                c.get("op") == "bin"
                and c.get("kind") == ">"
                and c.get("left", {}).get("op") == "prop"
                and c.get("left", {}).get("name") == "length"
                for c in branches
            )
        )

    def test_effect_fn_procs_arrow_layers_nested_locals_and_timeout_propagation(self):
        """/* REQ-BEH-081: Lower regular Effect.fn procs with trailing combinators, arrow-returning Layer.effect factories, nested local async arrows, sibling call_internal, and Effect.timeoutOption propagation. */"""
        src = """
export const fetchAsset = Effect.fn("fetchAsset")(
  function* (url: string) {
    return yield* httpClient.get(url).pipe(Effect.timeoutOption("5 seconds"));
  },
  Effect.retry(Schedule.recurs(2)),
  Effect.mapError((cause) => cause),
);

export class SessionService extends Context.Service<SessionService, any>()("SessionService") {}
export const layerWithOptions = (opts: any) =>
  Layer.effect(
    SessionService,
    Effect.gen(function* () {
      const cleanup = Effect.suspend(() => transport.close());
      const release = Effect.fn("SessionService.release")(function* (id: string) {
        yield* cleanup;
        return yield* store.delete(id);
      });
      return { release };
    }),
  );

export function createStreamClient(conn: any) {
  let closed = false;
  const readFrames = async () => {
    const frame = await conn.next();
    if (!frame) {
      closed = true;
      return;
    }
    await sink.push(frame);
  };
  return { readFrames };
}
"""
        mods = extract_behavior_ir("runtime.ts", src)
        by_owner = {m["owner"]: m for m in mods}
        # Regular Effect.fn is lowered as a <module> proc (NOT misclassified as an owner module)
        self.assertNotIn("fetchAsset", by_owner)
        self.assertIn("<module>", by_owner)
        mod_procs = by_owner["<module>"]["procs"]
        self.assertIn("fetchAsset", mod_procs)
        fa_calls = [n for n in mod_procs["fetchAsset"]["nodes"].values() if n["kind"] == "call_external"]
        http_get = next(c for c in fa_calls if c["boundary"] == "httpClient.get")
        self.assertIn("timeout", http_get.get("argHint", "").lower())
        self.assertTrue(any(c["boundary"] == "Effect.retry" for c in fa_calls))

        # Arrow returning Layer.effect is extracted as SessionService factory with sibling call_internal
        self.assertIn("SessionService", by_owner)
        rel_nodes = list(by_owner["SessionService"]["procs"]["release"]["nodes"].values())
        self.assertTrue(any(n["kind"] == "call_internal" and n["proc"] == "cleanup" for n in rel_nodes))

        # Nested local arrow inside top-level function is extracted as createStreamClient.readFrames
        self.assertIn("createStreamClient.readFrames", mod_procs)
        rf_calls = {
            n["boundary"]
            for n in mod_procs["createStreamClient.readFrames"]["nodes"].values()
            if n["kind"] == "call_external"
        }
        self.assertIn("conn.next", rf_calls)
        self.assertIn("sink.push", rf_calls)

    def test_ts_object_array_coalesce_nested_yield_and_error_yields(self):
        """/* REQ-BEH-082: Lower TS object and array literals, nullish-coalescing LHS calls, nested yield* call arguments, and error yields as exit_error. */"""
        src = """
export const resolveLink = Effect.fn("resolveLink")(function* (envId: string, baseUrl: string) {
  const entry = tunnels.get(envId) ?? null;
  if (entry !== null) {
    yield* waitForReady({ baseUrl, timeoutMs: 2_000 });
  }
  if (Option.isNone(yield* readRow(envId))) {
    return yield* new LinkMissingError({ envId });
  }
  yield* runGit(["fetch", "--no-write-fetch-head", envId]);
  return entry;
});
"""
        mods = extract_behavior_ir("links.ts", src)
        self.assertEqual(len(mods), 1)
        proc = mods[0]["procs"]["resolveLink"]
        nodes = list(proc["nodes"].values())
        calls = [n for n in nodes if n["kind"] == "call_external"]
        by_b = {c["boundary"]: c for c in calls}

        # Nullish coalescing LHS call `tunnels.get(envId)` is lifted
        self.assertIn("tunnels.get", by_b)
        # Object literal arg `{ baseUrl, timeoutMs: 2000 }` preserved as op="obj"
        self.assertIn("waitForReady", by_b)
        obj_arg = by_b["waitForReady"]["args"][0]
        self.assertEqual(obj_arg["op"], "obj")
        self.assertEqual(obj_arg["fields"]["timeoutMs"], {"op": "lit", "value": 2000})
        self.assertEqual(obj_arg["fields"]["baseUrl"], {"op": "local", "name": "baseUrl"})
        # Nested `yield* readRow(envId)` lifted before `Option.isNone`
        self.assertIn("readRow", by_b)
        self.assertIn("Option.isNone", by_b)
        self.assertEqual(by_b["Option.isNone"]["args"][0]["op"], "local")
        # `return yield* new LinkMissingError(...)` lowers to exit_error
        self.assertTrue(
            any(n["kind"] == "exit_error" and n.get("reason") == "LinkMissingError" for n in nodes)
        )
        # Array literal arg `["fetch", "--no-write-fetch-head", envId]` preserved as op="arr"
        arr_arg = by_b["runGit"]["args"][0]
        self.assertEqual(arr_arg["op"], "arr")
        self.assertEqual(len(arr_arg["items"]), 3)
        self.assertEqual(arr_arg["items"][1], {"op": "lit", "value": "--no-write-fetch-head"})

    def test_chained_fluent_calls_nested_closures_go_loops_and_regex_ir(self) -> None:
        """/* REQ-BEH-085: Lower chained fluent calls (res.status().json()), Effect.uninterruptible, nested TS method/event closures, nested Python def + bounded while back-edge, Go continue/composite_literal/append + same-file call_internal, and TS regex_test expressions. */"""
        ts_src = """
const HINT = /enoent|not found/i;
export function matchesError(text: string): boolean {
  return HINT.test(text) && (/file not found/i.test(text) || /enoent/i.test(text));
}

export function registerRoutes(app: any) {
  app.post("/items", async (req: any, res: any) => {
    try {
      await store.save(req.body);
      res.status(200).json({ ok: true });
    } catch (e) {
      res.sendStatus(500).end();
    }
  });
}

export class MailWorker {
  async scanAll(client: any) {
    const scanOne = async (box: string) => {
      const lock = await client.acquireLock(box);
      lock.release();
    };
    await scanOne("INBOX");
  }
}

export function makeSocketClient(events: any) {
  const connect = (ws: any) => {
    ws.onclose = (event: any) => {
      if (event.code === 4001) return;
      events.onClosed(event.code);
    };
  };
  return { connect };
}
"""
        ts_mods = extract_behavior_ir("handlers.ts", ts_src)
        by_owner = {m["owner"]: m for m in ts_mods}
        mod_procs = by_owner["<module>"]["procs"]

        # Regex test expression preserved with constant resolution
        ret_nodes = [n for n in mod_procs["matchesError"]["nodes"].values() if n["kind"] == "exit_ok" and "value" in n]
        self.assertTrue(ret_nodes)
        ret_val = ret_nodes[0]["value"]
        self.assertEqual(ret_val["op"], "bin")
        self.assertEqual(ret_val["kind"], "&&")
        self.assertEqual(ret_val["left"]["op"], "regex_test")
        self.assertEqual(ret_val["left"]["pattern"], "enoent|not found")

        # Chained fluent Express calls res.status(200).json(...) and res.sendStatus(500).end()
        route_nodes = list(mod_procs["route_POST_/items"]["nodes"].values())
        route_bounds = {n["boundary"] for n in route_nodes if n["kind"] == "call_external"}
        self.assertIn("res.status", route_bounds)
        self.assertIn("res.json", route_bounds)
        self.assertIn("res.sendStatus", route_bounds)
        self.assertIn("res.end", route_bounds)

        # Nested closure inside class method and property-assigned ws.onclose handler
        self.assertIn("scanAll.scanOne", by_owner["MailWorker"]["procs"])
        self.assertIn("makeSocketClient.connect.ws_onclose", mod_procs)

        # Nested Python async def + while back-edge with explicit exit
        py_src = """
async def outer_worker(items):
    async def inner_step(item):
        idx = item["idx"]
        return {"idx": idx}
    return await inner_step(items[0])

def retry_until_done(done):
    attempts = 0
    while not done:
        attempts += 1
        if attempts > 3:
            raise RuntimeError("max")
    return attempts
"""
        py_mods = extract_behavior_ir("worker.py", py_src)
        py_procs = py_mods[0]["procs"]
        self.assertIn("outer_worker.inner_step", py_procs)
        br_nodes = [n for n in py_procs["retry_until_done"]["nodes"].values() if n["kind"] == "branch"]
        self.assertTrue(len(br_nodes) >= 2)

        # Go continue, composite_literal, append, and same-file call_internal
        go_src = """package main
type Entry struct { ID int; Name string }
func formatEntry(e Entry) string { return e.Name }
func collectActive(items []Entry) ([]Entry, error) {
    var out []Entry
    for _, v := range items {
        if v.ID <= 0 {
            continue
        }
        _ = formatEntry(v)
        out = append(out, Entry{ID: v.ID, Name: v.Name})
    }
    return out, nil
}
"""
        go_mods = extract_behavior_ir("collect.go", go_src)
        go_top = next(m for m in go_mods if m["owner"] == "<module>")
        collect_nodes = list(go_top["procs"]["collectActive"]["nodes"].values())
        self.assertTrue(any(n["kind"] == "call_internal" and n["proc"] == "formatEntry" for n in collect_nodes))
        self.assertTrue(any(n["kind"] == "assign" and n["target"] == "out" and n["expr"]["op"] == "arr" for n in collect_nodes))

    def test_tsx_grammar_and_jsx_lowering(self) -> None:
        """/* REQ-BEH-088: Parse .tsx/.jsx with the TSX grammar, lower JSX conditional returns and callback props, and ignore visual styling attributes. */"""
        tsx_src = """
function normalizePath(text: string, root?: string) {
  if (!text) return "";
  if (!root || root === "/") return text;
  return text.split(root).join("");
}

export function StatusBanner(props: { ready: boolean; onRetry: () => void }) {
  return props.ready ? (
    <div className="panel" data-testid="ok">
      <button onClick={() => props.onRetry()}>Retry</button>
    </div>
  ) : (
    <span className="err">Loading</span>
  );
}
"""
        mods = extract_behavior_ir("StatusBanner.tsx", tsx_src)
        top = next(m for m in mods if m["owner"] == "<module>")
        self.assertIn("normalizePath", top["procs"])
        self.assertIn("StatusBanner", top["procs"])
        self.assertIn("StatusBanner.jsx_onClick", top["procs"])

        # normalizePath return uses nested str_op (split -> join)
        norm_rets = [n["value"] for n in top["procs"]["normalizePath"]["nodes"].values() if n["kind"] == "exit_ok" and "value" in n]
        self.assertTrue(any(v.get("op") == "str_op" and v.get("method") == "join" and v["target"].get("op") == "str_op" and v["target"].get("method") == "split" for v in norm_rets))

        # StatusBanner lowers ternary JSX return into a branch returning distinct __jsx__ tags without visual className/data-testid
        banner_nodes = list(top["procs"]["StatusBanner"]["nodes"].values())
        self.assertTrue(any(n["kind"] == "branch" for n in banner_nodes))
        jsx_rets = [n["value"] for n in banner_nodes if n["kind"] == "exit_ok" and isinstance(n.get("value"), dict) and n["value"].get("op") == "obj"]
        tags = {v["fields"]["__jsx__"]["value"] for v in jsx_rets if "__jsx__" in v["fields"]}
        self.assertEqual(tags, {"div", "span"})
        for v in jsx_rets:
            self.assertNotIn("className", v["fields"])
            self.assertNotIn("data-testid", v["fields"])

    def test_ts_namespace_and_config_object_handlers(self) -> None:
        """/* REQ-BEH-089: Descend into TypeScript export namespace (internal_module) blocks and extract config-object handler callbacks (cmd({...}), defineTool({...})). */"""
        ts_src = """
export namespace Loader {
  export async function loadAll(plugins: string[]) {
    for (const p of plugins) {
      await fetchPlugin(p);
    }
  }
  const helper = (x: string) => x.trim().toLowerCase();
}

export const RunCommand = cmd({
  name: "run",
  handler: async (args: any) => {
    const check = await verifyRepo(args.branch);
    if (check) {
      await publishResult(args.branch);
    }
  },
});
"""
        mods = extract_behavior_ir("cli.ts", ts_src)
        by_owner = {m["owner"]: m for m in mods}
        self.assertIn("Loader", by_owner)
        self.assertIn("loadAll", by_owner["Loader"]["procs"])
        self.assertIn("helper", by_owner["Loader"]["procs"])
        self.assertIn("<module>", by_owner)
        self.assertIn("RunCommand.handler", by_owner["<module>"]["procs"])
        handler_calls = {n["boundary"] for n in by_owner["<module>"]["procs"]["RunCommand.handler"]["nodes"].values() if n["kind"] == "call_external"}
        self.assertIn("verifyRepo", handler_calls)
        self.assertIn("publishResult", handler_calls)

    def test_es5_cjs_iife_and_prototype_method_lowering(self) -> None:
        """/* REQ-BEH-090: Unwrap ES5 CommonJS IIFE factories (module.exports = function(...) {}) and lower X.prototype.m and X.m method assignments with constructor state. */"""
        js_src = """
module.exports = function(Task) {
  function Scheduler() {
    this._custom = false;
  }

  function isValidTask(obj) {
    try {
      return hasProp.call(obj, "_id");
    } catch (e) {
      return false;
    }
  }

  Task.prototype.dispatch = function(fn) {
    if (!isValidTask(this)) return null;
    return this.queue.push(fn);
  };

  Task.setGlobal = function(fn) {
    return scheduler.configure(fn);
  };

  Scheduler.prototype.enable = function() {
    this._custom = true;
  };
};
"""
        mods = extract_behavior_ir("task.js", js_src)
        by_owner = {m["owner"]: m for m in mods}
        self.assertIn("<module>", by_owner)
        self.assertIn("isValidTask", by_owner["<module>"]["procs"])
        self.assertIn("Task", by_owner)
        self.assertIn("dispatch", by_owner["Task"]["procs"])
        self.assertIn("setGlobal", by_owner["Task"]["procs"])
        self.assertIn("Scheduler", by_owner)
        self.assertEqual(by_owner["Scheduler"]["initialState"].get("_custom"), False)
        self.assertIn("enable", by_owner["Scheduler"]["procs"])

    def test_python_kwargs_lifting_subscript_and_cross_lang_str_op(self) -> None:
        """/* REQ-BEH-091: Lower Python keyword arguments and **kwargs (lifting nested calls/awaits), strict subscript vs dict.get(k, default), and normalized str_op across Python, Go, and TypeScript. */"""
        py_src = """
class Engine:
    async def chat(self, prompt):
        resp = Response(stream=await self._llm.astream(prompt), **extra_opts)
        return resp

def parse_msg(msg):
    role = msg["role"]
    content = msg.get("content", None)
    clean = role.strip().lower()
    return {"role": clean, "content": content}
"""
        py_mods = extract_behavior_ir("engine.py", py_src)
        by_owner = {m["owner"]: m for m in py_mods}
        chat_nodes = list(by_owner["Engine"]["procs"]["chat"]["nodes"].values())
        chat_calls = {n["boundary"]: n for n in chat_nodes if n["kind"] == "call_external"}
        # Nested await inside keyword arg lifted as separate call + kwarg object appended to Response args
        self.assertIn("_llm.astream", chat_calls)
        self.assertIn("Response", chat_calls)
        kw_arg = chat_calls["Response"]["args"][-1]
        self.assertEqual(kw_arg["op"], "obj")
        self.assertIn("stream", kw_arg["fields"])
        self.assertIn("**kwargs", kw_arg["fields"])

        # Strict subscript vs dict.get(k, None) and str_op in parse_msg
        parse_asgs = {n["target"]: n["expr"] for n in by_owner["<module>"]["procs"]["parse_msg"]["nodes"].values() if n["kind"] == "assign"}
        self.assertEqual(parse_asgs["role"]["op"], "subscript")
        self.assertTrue(parse_asgs["role"]["strict"])
        self.assertEqual(parse_asgs["content"]["op"], "subscript")
        self.assertFalse(parse_asgs["content"]["strict"])
        self.assertEqual(parse_asgs["clean"]["op"], "str_op")
        self.assertEqual(parse_asgs["clean"]["method"], "toLowerCase")
        self.assertEqual(parse_asgs["clean"]["target"]["op"], "str_op")
        self.assertEqual(parse_asgs["clean"]["target"]["method"], "trim")

        # Go strings.* -> normalized str_op
        go_src = """package main
import "strings"
func cleanTag(s string) bool {
    t := strings.TrimSpace(s)
    return strings.HasPrefix(t, "v")
}
"""
        go_mods = extract_behavior_ir("tag.go", go_src)
        go_top = next(m for m in go_mods if m["owner"] == "<module>")
        go_nodes = list(go_top["procs"]["cleanTag"]["nodes"].values())
        self.assertTrue(any(n["kind"] == "assign" and n["expr"].get("op") == "str_op" and n["expr"].get("method") == "trim" for n in go_nodes))
        self.assertTrue(any(n["kind"] == "exit_ok" and isinstance(n.get("value"), dict) and n["value"].get("op") == "str_op" and n["value"].get("method") == "startsWith" for n in go_nodes))

    def test_ndjson_server_mode_protocol(self) -> None:
        """/* REQ-BEH-092: Persistent --server NDJSON mode serves multiple extraction requests over stdin/stdout with cached parsers and exits cleanly on EOF. */"""
        import json
        import subprocess
        import sys

        src_dir = str(Path(__file__).resolve().parents[1] / "src")
        proc = subprocess.Popen(
            [sys.executable, "-m", "wingbox", "behavior-ir", "--server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={**os.environ, "PYTHONPATH": src_dir},
        )
        assert proc.stdin is not None and proc.stdout is not None
        reqs = [
            {"a.py": "def inc(x):\n    return x + 1\n"},
            {"b.go": "package main\nfunc Add(a int, b int) int { return a + b }\n"},
            {"c.ts": "export function greet(name: string) { return name.trim(); }\n"},
        ]
        for req in reqs:
            proc.stdin.write(json.dumps(req) + "\n")
            proc.stdin.flush()
            line = proc.stdout.readline()
            self.assertTrue(line.endswith("\n"))
            resp = json.loads(line)
            self.assertEqual(resp["version"], "behavior-ir-v1")
            self.assertEqual(len(resp["modules"]), 1)
        proc.stdin.close()
        rc = proc.wait(timeout=5)
        proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()
        self.assertEqual(rc, 0)

    def test_python_shallow_copy_and_sequence_subscript_strictness(self) -> None:
        """/* REQ-BEH-096: Lower Python 0-arg .copy() as pure value assignment and keep subscript strict only on direct string-key dictionary lookups so dynamic/nested sequence indexing does not abort downstream shadowing paths. */"""
        py_src = """
def verify_record(rec, rows, offset):
    title = rec["title"]
    cell = rows[offset][0]
    return {"title": title, "cell": cell}

def repair_entry(entry, rows, start):
    slot = entry["slot"]
    buf = []
    for pos in range(0, 2):
        idx = pos - start
        if idx >= 0 and idx < len(rows):
            buf.append(rows[idx][0])
    cloned = entry.copy()
    checked = verify_record(cloned, rows, start)
    return {"slot": slot, "ok": checked["title"]}
"""
        mods = extract_behavior_ir("repair.py", py_src)
        top = next(m for m in mods if m["owner"] == "<module>")

        verify_asgs = {
            n["target"]: n["expr"]
            for n in top["procs"]["verify_record"]["nodes"].values()
            if n["kind"] == "assign"
        }
        # Direct string-key dict lookup stays strict=True for KeyError semantics
        self.assertEqual(verify_asgs["title"]["op"], "subscript")
        self.assertTrue(verify_asgs["title"]["strict"])
        # Nested/dynamic sequence indexing rows[offset][0] stays strict=False
        self.assertEqual(verify_asgs["cell"]["op"], "subscript")
        self.assertFalse(verify_asgs["cell"]["strict"])
        self.assertEqual(verify_asgs["cell"]["obj"]["op"], "subscript")
        self.assertFalse(verify_asgs["cell"]["obj"]["strict"])

        # Pure 0-arg entry.copy() lowers as local value copy, NOT external call
        repair_nodes = list(top["procs"]["repair_entry"]["nodes"].values())
        ext_boundaries = {n["boundary"] for n in repair_nodes if n["kind"] == "call_external"}
        self.assertNotIn("entry.copy", ext_boundaries)
        cloned_asgs = [n for n in repair_nodes if n["kind"] == "assign" and n.get("target") == "cloned"]
        self.assertEqual(len(cloned_asgs), 1)
        self.assertEqual(cloned_asgs[0]["expr"], {"op": "local", "name": "entry"})

    def test_persistent_serve_ndjson_rpc_worker(self) -> None:
        """/* REQ-BEH-097: Persistent --serve-ndjson RPC worker handles ping, extract_source, extract_files (dict and list), recovers from malformed requests without exiting, and terminates cleanly on EOF. */"""
        import json
        import subprocess
        import sys

        src_dir = str(Path(__file__).resolve().parents[1] / "src")
        proc = subprocess.Popen(
            [sys.executable, "-m", "wingbox", "behavior-ir", "--serve-ndjson"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={**os.environ, "PYTHONPATH": src_dir},
        )
        assert proc.stdin is not None and proc.stdout is not None

        def send(raw: str) -> dict:
            proc.stdin.write(raw + "\n")
            proc.stdin.flush()
            line = proc.stdout.readline()
            self.assertTrue(line.endswith("\n"))
            return json.loads(line)

        r_ping = send(json.dumps({"id": "p1", "action": "ping"}))
        self.assertTrue(r_ping["ok"])
        self.assertEqual(r_ping["id"], "p1")
        self.assertEqual(r_ping["version"], "behavior-ir-v1")
        self.assertIsInstance(r_ping["elapsedMs"], (int, float))

        r_src = send(json.dumps({
            "id": "s1",
            "action": "extract_source",
            "language": "py",
            "path": "calc.py",
            "source": "def double(n):\n    return n + n\n",
        }))
        self.assertTrue(r_src["ok"])
        self.assertEqual(r_src["id"], "s1")
        self.assertEqual(len(r_src["modules"]), 1)
        self.assertIn("double", r_src["modules"][0]["procs"])

        r_bad = send("{not-valid-json")
        self.assertFalse(r_bad["ok"])
        self.assertIn("JSONDecodeError", r_bad["error"])

        r_unk = send(json.dumps({"id": "u1", "action": "bogus_op"}))
        self.assertFalse(r_unk["ok"])
        self.assertEqual(r_unk["id"], "u1")

        r_files = send(json.dumps({
            "id": "f1",
            "action": "extract_files",
            "files": {
                "a.go": "package main\nfunc Inc(x int) int { return x + 1 }\n",
                "b.ts": "export function trimIt(s: string) { return s.trim(); }\n",
            },
        }))
        self.assertTrue(r_files["ok"])
        self.assertEqual(r_files["id"], "f1")
        self.assertEqual(len(r_files["modules"]), 2)

        r_list = send(json.dumps({
            "id": "f2",
            "action": "extract_files",
            "files": [
                {"path": "c.py", "source": "def zero():\n    return 0\n"},
            ],
        }))
        self.assertTrue(r_list["ok"])
        self.assertEqual(r_list["id"], "f2")
        self.assertEqual(len(r_list["modules"]), 1)

        proc.stdin.close()
        rc = proc.wait(timeout=5)
        proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()
        self.assertEqual(rc, 0)

    def test_templates_loops_sets_urls_and_pure_array_transforms(self) -> None:
        """/* REQ-BEH-104: Lower JS/TS template strings and Python f-strings into bin(+) expressions, preserve empty arrays, for-of/for/range loop iterables and TS break/continue edges, lower const Set.has and new URL(expr), and preserve inline pure .filter/.map arrow transforms. */"""
        ts_src = """
const ALLOWED = new Set(["localhost", "127.0.0.1"]);

export function fmtTemplate(body: string, limit: number): string {
  return `${body}\\n[cap=${limit}]`;
}

export function filterItems(items: Array<{ kind: string; name: string }>) {
  const out: string[] = [];
  for (const item of items) {
    if (item.kind !== "base64") continue;
    out.push(item.name);
  }
  return out;
}

export function isAllowed(host: string): boolean {
  return ALLOWED.has(host);
}

export function parseOrigin(raw: string): string {
  const u = new URL(raw);
  return u.origin + u.pathname;
}

export function filterChain(items: Array<{ active: boolean; id: string }>) {
  return items.filter((x) => x.active).map((x) => x.id);
}
"""
        ts_mods = extract_behavior_ir("gen.ts", ts_src)
        self.assertEqual(len(ts_mods), 1)
        procs = ts_mods[0]["procs"]

        # Template string lowered to bin(+) preserving literal chunks
        fmt_ret = procs["fmtTemplate"]["nodes"][procs["fmtTemplate"]["entry"]]
        self.assertEqual(fmt_ret["kind"], "exit_ok")
        self.assertEqual(fmt_ret["value"]["op"], "bin")
        self.assertEqual(fmt_ret["value"]["kind"], "+")
        self.assertEqual(fmt_ret["value"]["right"], {"op": "lit", "value": "]"})

        # for..of emits loopVar/loopIterable/loopExit and continue jumps to loopExit (not push)
        flt_nodes = procs["filterItems"]["nodes"]
        loop_asg = next((n for n in flt_nodes.values() if n.get("loopVar") == "item"), None)
        self.assertIsNotNone(loop_asg)
        self.assertEqual(loop_asg["loopIterable"], {"op": "local", "name": "items"})
        br_node = next((n for n in flt_nodes.values() if n["kind"] == "branch"), None)
        self.assertIsNotNone(br_node)
        self.assertEqual(br_node["trueNext"], loop_asg["loopExit"])
        self.assertNotEqual(br_node["trueNext"], br_node["falseNext"])

        # const Set.has lowered to pure bin(||) of bin(==)
        allow_ret = procs["isAllowed"]["nodes"][procs["isAllowed"]["entry"]]
        self.assertEqual(allow_ret["kind"], "exit_ok")
        self.assertEqual(allow_ret["value"]["op"], "bin")
        self.assertEqual(allow_ret["value"]["kind"], "||")

        # new URL(raw) lowered to str_op(new_url)
        url_asg = procs["parseOrigin"]["nodes"][procs["parseOrigin"]["entry"]]
        self.assertEqual(url_asg["expr"]["op"], "str_op")
        self.assertEqual(url_asg["expr"]["method"], "new_url")

        # Pure .filter().map() lowered to nested str_op(arr_map, str_op(arr_filter, ...))
        chain_ret = procs["filterChain"]["nodes"][procs["filterChain"]["entry"]]
        self.assertEqual(chain_ret["value"]["op"], "str_op")
        self.assertEqual(chain_ret["value"]["method"], "arr_map")
        self.assertEqual(chain_ret["value"]["target"]["method"], "arr_filter")

        # Python f-string & for loop iterable
        py_src = """
def py_fmt(body, limit):
    return f"{body} [cap={limit}]"

def py_loop(items):
    out = []
    for item in items:
        if item["kind"] != "a":
            continue
        out.append(item["name"])
    return out
"""
        py_mods = extract_behavior_ir("gen.py", py_src)
        py_procs = py_mods[0]["procs"]
        py_ret = py_procs["py_fmt"]["nodes"][py_procs["py_fmt"]["entry"]]
        self.assertEqual(py_ret["value"]["op"], "bin")
        self.assertEqual(py_ret["value"]["kind"], "+")
        py_loop_asg = next((n for n in py_procs["py_loop"]["nodes"].values() if n.get("loopVar") == "item"), None)
        self.assertIsNotNone(py_loop_asg)
        self.assertEqual(py_loop_asg["loopIterable"], {"op": "local", "name": "items"})

        # Go range loop iterable
        go_src = """
package main
func Collect(items []string) int {
    n := 0
    for _, item := range items {
        if item == "" {
            continue
        }
        n = n + 1
    }
    return n
}
"""
        go_mods = extract_behavior_ir("gen.go", go_src)
        go_loop_asg = next((n for n in go_mods[0]["procs"]["Collect"]["nodes"].values() if n.get("loopVar") == "item"), None)
        self.assertIsNotNone(go_loop_asg)
        self.assertEqual(go_loop_asg["loopIterable"], {"op": "local", "name": "items"})

        # Dynamic coalesced callee `(opts?.fetchFn ?? makeFetch())(url, { headers })` & flattened `[...new Set([a, b])]`
        dyn_src = """
export async function probeEndpoints(base: string, opts?: { fetchFn?: typeof fetch }) {
  const urls = [...new Set([`${base}/a`, `${base}/b`])];
  for (const u of urls) {
    const res = await (opts?.fetchFn ?? makeFetch())(u, {
      headers: { "X-Version": "1" },
    });
    if (res.ok) return await res.json();
  }
  return null;
}
"""
        dyn_mods = extract_behavior_ir("dyn.ts", dyn_src)
        dyn_nodes = dyn_mods[0]["procs"]["probeEndpoints"]["nodes"]
        urls_asg = next((n for n in dyn_nodes.values() if n["kind"] == "assign" and n["target"] == "urls"), None)
        self.assertIsNotNone(urls_asg)
        self.assertEqual(urls_asg["expr"]["op"], "arr")
        self.assertEqual(len(urls_asg["expr"]["items"]), 2)
        self.assertEqual(urls_asg["expr"]["items"][0]["op"], "bin")
        fetch_call = next((n for n in dyn_nodes.values() if n["kind"] == "call_external" and n["method"] == "fetchFn"), None)
        self.assertIsNotNone(fetch_call)
        self.assertEqual(fetch_call["resultLocal"], "res")
        self.assertEqual(fetch_call["args"][1]["op"], "obj")

    def test_array_callbacks_object_spread_python_super_and_class_fields(self) -> None:
        """/* REQ-BEH-105: Lower JS/TS pure .map/.filter/.some/.every callbacks (parenthesized objects with spread_element, ternaries, simple const/if/return blocks), Python super().method() calls, non-trivial __init__, and class/dataclass field defaults into static BehaviorIR. */"""
        ts_src = """
export function attachIds(items: Array<{ name: string; active: boolean }>) {
  return items.map((x) => ({ ...x, id: makeId(x.name) }));
}

export function tagItems(items: Array<{ kind: string; name: string }>) {
  return items.map((x) => (x.kind === "primary" ? { ...x, tier: 1 } : { ...x, tier: 2 }));
}

export function transformBlock(items: Array<{ enabled: boolean; name: string }>) {
  return items.map((x) => {
    const tag = fmtTag(x.name);
    if (!x.enabled) return x;
    return { ...x, tag };
  });
}
"""
        ts_mods = extract_behavior_ir("cb.ts", ts_src)
        self.assertEqual(len(ts_mods), 1)
        procs = ts_mods[0]["procs"]

        # 1. Parenthesized object literal + spread_element + nested call inside .map
        att_ret = procs["attachIds"]["nodes"][procs["attachIds"]["entry"]]
        self.assertEqual(att_ret["kind"], "exit_ok")
        self.assertEqual(att_ret["value"]["op"], "str_op")
        self.assertEqual(att_ret["value"]["method"], "arr_map")
        att_body = att_ret["value"]["args"][1]
        self.assertEqual(att_body["op"], "obj")
        self.assertEqual(att_body["fields"]["__spread__"], {"op": "local", "name": "x"})
        self.assertEqual(att_body["fields"]["id"]["op"], "str_op")
        self.assertEqual(att_body["fields"]["id"]["method"], "call")
        self.assertEqual(att_body["fields"]["id"]["target"], {"op": "lit", "value": "makeId"})

        # 2. Ternary callback inside .map
        tag_ret = procs["tagItems"]["nodes"][procs["tagItems"]["entry"]]
        self.assertEqual(tag_ret["value"]["method"], "arr_map")
        tag_body = tag_ret["value"]["args"][1]
        self.assertEqual(tag_body["op"], "str_op")
        self.assertEqual(tag_body["method"], "ternary")

        # 3. Statement block with const + early-return if + shorthand object spread
        blk_ret = procs["transformBlock"]["nodes"][procs["transformBlock"]["entry"]]
        self.assertEqual(blk_ret["value"]["method"], "arr_map")
        blk_body = blk_ret["value"]["args"][1]
        self.assertEqual(blk_body["op"], "str_op")
        self.assertEqual(blk_body["method"], "ternary")
        blk_alt = blk_body["args"][1]
        self.assertEqual(blk_alt["op"], "obj")
        self.assertEqual(blk_alt["fields"]["__spread__"], {"op": "local", "name": "x"})
        self.assertEqual(blk_alt["fields"]["tag"]["method"], "call")
        self.assertEqual(blk_alt["fields"]["tag"]["target"], {"op": "lit", "value": "fmtTag"})

        # 4. Python super().method() in __init__ and regular method + class/dataclass defaults
        py_src = """
from dataclasses import dataclass, field

@dataclass
class TaskQueue:
    queue: Queue = field(default_factory=Queue)
    max_items: int = 16

class LegacyQueue:
    queue = Queue()

class CustomRunner(BaseRunner):
    def __init__(self, callback_manager=None):
        super().__init__(callback_manager=callback_manager)
        self._value = None

    def execute(self, mask):
        if not self.is_netmask():
            return self._value & mask
        return super().execute(mask)
"""
        py_mods = extract_behavior_ir("runner.py", py_src)
        by_owner = {m["owner"]: m for m in py_mods}

        # Dataclass field(default_factory=Queue) lowered into __class_fields__
        tq_cf = by_owner["TaskQueue"]["procs"]["__class_fields__"]
        tq_calls = [n for n in tq_cf["nodes"].values() if n["kind"] == "call_external"]
        self.assertTrue(any(c["boundary"] == "field" for c in tq_calls))

        # Plain class attribute `queue = Queue()` lowered into __class_fields__
        lq_cf = by_owner["LegacyQueue"]["procs"]["__class_fields__"]
        lq_calls = [n for n in lq_cf["nodes"].values() if n["kind"] == "call_external"]
        self.assertTrue(any(c["boundary"] == "Queue" for c in lq_calls))

        # super().__init__(callback_manager=...) lowered into __init__
        cr_procs = by_owner["CustomRunner"]["procs"]
        self.assertIn("__init__", cr_procs)
        init_calls = [n for n in cr_procs["__init__"]["nodes"].values() if n["kind"] == "call_external"]
        self.assertTrue(
            any(
                c["boundary"] == "super.__init__"
                and c["receiver"] == "super"
                and c["method"] == "__init__"
                and len(c["args"]) == 1
                and "callback_manager" in c["args"][0].get("fields", {})
                for c in init_calls
            )
        )

        # super().execute(mask) and bitwise `self._value & mask` preserved
        exec_nodes = list(cr_procs["execute"]["nodes"].values())
        self.assertTrue(any(n["kind"] == "call_external" and n["boundary"] == "super.execute" for n in exec_nodes))
        self.assertTrue(
            any(
                n["kind"] == "exit_ok"
                and isinstance(n.get("value"), dict)
                and n["value"].get("op") == "str_op"
                and n["value"].get("method") == "op:BitAnd"
                for n in exec_nodes
            )
        )

    def test_ts_namespace_object_exports_nested_hooks_set_consts_and_memo_wrapper(self):
        """/* REQ-BEH-108: Lower namespace object-literal exports, nested reactive hooks/callbacks with line-independent names, canonical Set constants, and top-level memo/forwardRef wrappers. */"""
        src = """
const textExtensions = new Set(["ts", "bat"]);

export namespace LSPServer {
  const allowed = new Set(["tf", "hcl"]);
  export const TerraformLS: Info = {
    id: "terraform",
    async spawn(root: string) {
      if (!allowed.has("tf")) return null;
      return await fetch(root);
    },
  };
}

export const StatusPanel = memo((props: { status: string; active: boolean }) => {
  const isBusy = createMemo(() => props.status === "pending" || props.status === "running");
  const formatStatus = (s: string) => s.trim();
  createEffect(() => {
    if (props.active) {
      notify.send(formatStatus(props.status));
    }
  });
  return <button onClick={() => actions.click(props.status)}>{isBusy()}</button>;
});
"""
        mods = extract_behavior_ir("panel.tsx", src)
        by_owner = {m["owner"]: m for m in mods}

        # 1. Namespace object-literal export + inline Set disjunction expansion (without polluting initialState)
        self.assertIn("LSPServer", by_owner)
        tf_mod = by_owner["LSPServer"]
        self.assertIn("TerraformLS.spawn", tf_mod["procs"])
        self.assertEqual(tf_mod["initialState"], {})
        tf_nodes = list(tf_mod["procs"]["TerraformLS.spawn"]["nodes"].values())
        tf_calls = {n["boundary"] for n in tf_nodes if n["kind"] == "call_external"}
        self.assertIn("fetch", tf_calls)
        tf_branches = [n["cond"] for n in tf_nodes if n["kind"] == "branch"]
        self.assertTrue(any(c.get("op") == "not" and c.get("arg", {}).get("op") == "bin" for c in tf_branches))

        # 2. Top-level <module> preserves clean initialState (no __set_ fast-path pollution)
        self.assertIn("<module>", by_owner)
        mod = by_owner["<module>"]
        self.assertEqual(mod["initialState"], {})

        # 3. Top-level memo wrapper + nested createMemo, createEffect, expression arrow, and JSX handler
        procs = mod["procs"]
        self.assertIn("StatusPanel", procs)
        self.assertIn("StatusPanel.isBusy", procs)
        self.assertIn("StatusPanel.formatStatus", procs)
        self.assertTrue(any(k.startswith("StatusPanel.createEffect_cb") for k in procs))
        self.assertIn("StatusPanel.jsx_onClick", procs)

        # 4. Inserting blank lines must NOT rename extracted procs (prevents refactor FP)
        shifted = "\n\n\n" + src.replace("createEffect(", "\n\n  createEffect(")
        procs_shifted = {m["owner"]: m for m in extract_behavior_ir("panel.tsx", shifted)}["<module>"]["procs"]
        self.assertEqual(set(procs.keys()), set(procs_shifted.keys()))

    def test_behavior_ir_worker_actions_and_clean_shutdown(self) -> None:
        """/* REQ-BEH-109: `wingbox behavior-ir --worker` supports ping, extract, extract_batch, mutate, state_merkle, and shutdown with low warm latency and clean exit on shutdown, POSIX SIGTERM or Windows stdin EOF. */"""
        import json
        import signal
        import subprocess
        import time

        env = {**os.environ, "PYTHONPATH": _SRC_DIR}
        proc = subprocess.Popen(
            [sys.executable, "-m", "wingbox", "behavior-ir", "--worker"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        assert proc.stdin is not None and proc.stdout is not None

        def send(payload: dict) -> dict:
            proc.stdin.write(json.dumps(payload) + "\n")
            proc.stdin.flush()
            line = proc.stdout.readline()
            self.assertTrue(line.endswith("\n"))
            return json.loads(line)

        # Warm up + measure warm ping latency
        self.assertTrue(send({"id": "w0", "action": "ping"})["ok"])
        t0 = time.perf_counter()
        r_ping = send({"id": "w1", "action": "ping"})
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertTrue(r_ping["ok"])
        self.assertEqual(r_ping["id"], "w1")
        self.assertLess(elapsed_ms, 50.0)
        self.assertLess(r_ping["elapsedMs"], 5.0)

        # Alias actions: extract and extract_batch
        r_ext = send({
            "id": "e1",
            "action": "extract",
            "path": "calc.ts",
            "source": "export function add(a: number, b: number) { return a + b; }\n",
        })
        self.assertTrue(r_ext["ok"])
        self.assertEqual(len(r_ext["modules"]), 1)

        r_batch = send({
            "id": "b1",
            "action": "extract_batch",
            "files": {
                "a.py": "def f(x):\n    return x\n",
                "b.go": "package p\nfunc G(x int) int { return x }\n",
            },
        })
        self.assertTrue(r_batch["ok"])
        self.assertEqual(len(r_batch["modules"]), 2)

        # mutate and state_merkle actions
        ts_sample = "export type T = number;\nexport class Box { n = 0; inc() { this.n += 1; } }\n"
        r_mut = send({"id": "m1", "action": "mutate", "path": "box.ts", "source": ts_sample})
        self.assertTrue(r_mut["ok"])
        self.assertTrue(any(e["kind"] == "mutates" and e["target"].endswith("::this.n") for e in r_mut["edges"]))

        r_merk = send({"id": "k1", "action": "state_merkle", "path": "box.ts", "source": ts_sample})
        self.assertTrue(r_merk["ok"])
        self.assertTrue(any(p["key"] == "@T" and p["kind"] == "export-type" for p in r_merk["parts"]))
        self.assertTrue(any(p["key"] == "Box.inc" for p in r_merk["parts"]))

        # Graceful shutdown action
        r_down = send({"id": "q1", "action": "shutdown"})
        self.assertTrue(r_down["ok"])
        self.assertEqual(r_down["id"], "q1")
        rc = proc.wait(timeout=5)
        proc.stdin.close()
        proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()
        self.assertEqual(rc, 0)

        # Windows maps subprocess SIGTERM to TerminateProcess, bypassing Python handlers.
        proc2 = subprocess.Popen(
            [sys.executable, "-m", "wingbox", "behavior-ir", "--worker"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        assert proc2.stdin is not None and proc2.stdout is not None
        proc2.stdin.write(json.dumps({"id": "p2", "action": "ping"}) + "\n")
        proc2.stdin.flush()
        self.assertTrue(json.loads(proc2.stdout.readline())["ok"])
        if os.name == "nt":
            proc2.stdin.close()
        else:
            proc2.send_signal(signal.SIGTERM)
        rc2 = proc2.wait(timeout=5)
        if not proc2.stdin.closed:
            proc2.stdin.close()
        proc2.stdout.close()
        stderr2 = proc2.stderr.read() if proc2.stderr is not None else ""
        if proc2.stderr is not None:
            proc2.stderr.close()
        self.assertEqual(rc2, 0)
        self.assertEqual(stderr2.strip(), "")

    def test_behavior_ir_stdin_one_shot_modes(self) -> None:
        """/* REQ-BEH-110: `wingbox behavior-ir --stdin` and bare `wingbox behavior-ir` read a JSON {path: source} map from stdin and emit versioned BehaviorIR JSON. */"""
        import json
        import subprocess

        env = {**os.environ, "PYTHONPATH": _SRC_DIR}
        payload = json.dumps({
            "a.py": "def double(x):\n    return x + x\n",
            "b.ts": "export function trim(s: string) { return s.trim(); }\n",
        })
        for args in (["behavior-ir", "--stdin"], ["behavior-ir"]):
            res = subprocess.run(
                [sys.executable, "-m", "wingbox", *args],
                input=payload,
                capture_output=True,
                text=True,
                timeout=15,
                env=env,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            doc = json.loads(res.stdout)
            self.assertEqual(doc["version"], "behavior-ir-v1")
            self.assertEqual(len(doc["modules"]), 2)

    def test_behavior_ir_cli_file_mode_and_errors(self) -> None:
        """/* REQ-BEH-111: `wingbox behavior-ir FILE... --format json` extracts BehaviorIR from files on disk across languages and exits 2 on missing files or unknown flags. */"""
        import json
        import subprocess
        import tempfile

        env = {**os.environ, "PYTHONPATH": _SRC_DIR}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.py").write_text("def inc(n):\n    return n + 1\n", encoding="utf-8")
            (root / "b.go").write_text("package main\nfunc Inc(n int) int { return n + 1 }\n", encoding="utf-8")
            (root / "c.ts").write_text("export function inc(n: number) { return n + 1; }\n", encoding="utf-8")

            res = subprocess.run(
                [sys.executable, "-m", "wingbox", "behavior-ir", "a.py", "b.go", "c.ts", "--format", "json"],
                cwd=tmp,
                capture_output=True,
                text=True,
                timeout=15,
                env=env,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            doc = json.loads(res.stdout)
            self.assertEqual(doc["version"], "behavior-ir-v1")
            self.assertEqual({m["language"] for m in doc["modules"]}, {"py", "go", "ts"})

            missing = subprocess.run(
                [sys.executable, "-m", "wingbox", "behavior-ir", "nope.ts", "--format", "json"],
                cwd=tmp,
                capture_output=True,
                text=True,
                timeout=15,
                env=env,
            )
            self.assertEqual(missing.returncode, 2)
            self.assertIn("file not found", missing.stderr)

            bad_opt = subprocess.run(
                [sys.executable, "-m", "wingbox", "behavior-ir", "--unknown-flag"],
                cwd=tmp,
                capture_output=True,
                text=True,
                timeout=15,
                env=env,
            )
            self.assertEqual(bad_opt.returncode, 2)

    def test_ts_factory_return_methods_destructured_context_await_callbacks_and_top_script(self) -> None:
        """/* REQ-BEH-112: Lower TS returned factory object methods, destructured config-builder init handlers, await/new nested callbacks, and standalone top-level script modules. */"""
        src = """
export function makeRouting() {
  return {
    handleEvent(ev: { type: string }, ctx: any) {
      switch (ev.type) {
        case "turn_start":
          return ctx.reportWork("running");
        default:
          return null;
      }
    },
  };
}

export const { use: useHistory, provider: HistoryProvider } = createContext({
  init: () => {
    return {
      append(item: any) {
        return storage.save(unwrap(item));
      },
    };
  },
});

export const RunCmd = cmd({
  async handler(args: any) {
    await bootstrap(args.dir, async () => {
      const ro = new ResizeObserver(() => {
        autoScroll.forceBottom();
      });
      await session.prompt({ variant: args.variant });
      return ro;
    });
  },
});
"""
        mods = extract_behavior_ir("app.ts", src)
        mod = {m["owner"]: m for m in mods}["<module>"]
        procs = mod["procs"]
        self.assertIn("makeRouting.handleEvent", procs)
        self.assertIn("useHistory_HistoryProvider.init.append", procs)
        self.assertIn("RunCmd.handler.bootstrap_cb0", procs)
        self.assertIn("RunCmd.handler.bootstrap_cb0.ro", procs)

        script_src = """
const pkg = await Bun.file("package.json").json();
if (pkg.exports) {
  await Bun.write("dist/package.json", JSON.stringify(pkg));
}
"""
        s_mods = extract_behavior_ir("script/publish.ts", script_src)
        self.assertEqual(len(s_mods), 1)
        self.assertIn("__module_init__", s_mods[0]["procs"])


if __name__ == "__main__":
    unittest.main()





