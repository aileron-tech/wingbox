"""Tests for Wingbox System Graph (Step 1): Compose parser, events, env, trace, and slice."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
SRC = ROOT / "src"

for _p in (str(SCRIPTS), str(SRC)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import build_code_graph  # noqa: E402
import build_infra_topology as infra_topo  # noqa: E402
import code_graph_search  # noqa: E402
import system_env  # noqa: E402
import system_events  # noqa: E402
import system_graph  # noqa: E402


class TestComposeParser(unittest.TestCase):
    def test_parses_compose_services_depends_and_env_names_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docker-compose.yml").write_text(
                """
services:
  api:
    image: node:22
    ports:
      - "3000:3000"
    depends_on:
      postgres:
        condition: service_healthy
    environment:
      DATABASE_URL: postgres://user:SECRET_DO_NOT_LEAK@postgres:5432/app
      LOG_LEVEL: info
  postgres:
    image: postgres:16-alpine
    ports:
      - "127.0.0.1:5432:5432"
  redis:
    image: redis:7-alpine
    ports:
      - "6379:6379"
""",
                encoding="utf-8",
            )
            res = infra_topo.parse_compose(root)
            nodes_by_id = {n.id: n for n in res.nodes}
            self.assertIn("infra/api", nodes_by_id)
            self.assertIn("infra/postgres", nodes_by_id)
            self.assertIn("infra/redis", nodes_by_id)
            self.assertEqual(nodes_by_id["infra/postgres"].component, "postgres")
            self.assertEqual(nodes_by_id["infra/postgres"].port, 5432)
            self.assertEqual(nodes_by_id["infra/redis"].component, "redis")

            dep_pairs = {(e.source, e.target, e.edge_type) for e in res.edges}
            self.assertIn(("infra/api", "infra/postgres", "compose-depends"), dep_pairs)
            self.assertIn(("infra/api", "env:DATABASE_URL", "infra-env"), dep_pairs)

            # Secret values must never appear anywhere in rendered nodes or edges
            rendered = "\n".join(infra_topo.render_sexp(res.nodes, res.edges))
            self.assertNotIn("SECRET_DO_NOT_LEAK", rendered)

    def test_broken_compose_yaml_records_warning_and_does_not_crash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "compose.yml").write_text("services:\n  api: [broken\n", encoding="utf-8")
            res = infra_topo.parse_compose(root)
            self.assertEqual(res.nodes, [])
            self.assertTrue(res.warnings)


class TestSystemEventsAndEnv(unittest.TestCase):
    def test_extracts_sse_pg_notify_amqp_hooks_ros2_vss_and_counts_dynamic(self) -> None:
        ts_code = """
// comment: sendEvent("ignored")
sendEvent("order.created", payload);
eventSource.addEventListener("styles", onStyles);
eventSource.addEventListener("click", onClick);
channel.sendToQueue("billing.jobs", buf);
await db.query("LISTEN agent_updates");
sendEvent(dynamicName, payload);
"""
        edges, dyn = system_events.extract_events_from_text("plugins/$hook_agent.prompt.ts", ts_code)
        node_ids = {(e.node_id, e.direction) for e in edges}
        self.assertIn(("event:hook:agent.prompt", "subscribes"), node_ids)
        self.assertIn(("event:sse:order.created", "publishes"), node_ids)
        self.assertIn(("event:sse:styles", "subscribes"), node_ids)
        self.assertNotIn(("event:sse:click", "subscribes"), node_ids)
        self.assertIn(("queue:amqp:billing.jobs", "publishes"), node_ids)
        self.assertIn(("event:pg-notify:agent_updates", "subscribes"), node_ids)
        self.assertEqual(dyn, 1)

        cpp_code = """
auto pub = this->create_publisher<Msg>("/vehicle/brake_cmd", 10);
client.set_target_values("Vehicle.Chassis.Brake.PedalPosition", val);
"""
        cpp_edges, _ = system_events.extract_events_from_text("src/ctrl.cpp", cpp_code)
        cpp_ids = {(e.node_id, e.direction) for e in cpp_edges}
        self.assertIn(("queue:ros2:/vehicle/brake_cmd", "publishes"), cpp_ids)
        self.assertIn(("queue:vss:Vehicle.Chassis.Brake.PedalPosition", "publishes"), cpp_ids)

        # English help strings must not trigger pg-notify false positives
        help_rs = 'let help = "Listen on TCP port and notify connection state";\n'
        fp_edges, _ = system_events.extract_events_from_text("src/main.rs", help_rs)
        self.assertEqual(fp_edges, [])

    def test_extracts_grpc_proto_and_tonic_server_impls(self) -> None:
        proto_text = """
syntax = "proto3";
package yoriito.viss.v1;
service Consumer {
  rpc Read (ReadRequest) returns (ReadResponse);
  rpc Subscribe (SubRequest) returns (stream SubResponse);
}
"""
        proto_entries = system_events.extract_grpc_from_text("proto/consumer.proto", proto_text)
        route_ids = {e.route_id for e in proto_entries}
        self.assertIn("route:GRPC:yoriito.viss.v1.Consumer", route_ids)
        self.assertIn("route:GRPC:yoriito.viss.v1.Consumer/Read", route_ids)
        self.assertIn("route:GRPC:yoriito.viss.v1.Consumer/Subscribe", route_ids)

        rust_srv = """
#[tonic::async_trait]
impl proto::val_server::Val for broker::DataBroker {}
Server::builder().add_service(ValServer::new(broker));
"""
        rs_entries = system_events.extract_grpc_from_text("src/grpc/val.rs", rust_srv)
        self.assertIn("route:GRPC:Val", {e.route_id for e in rs_entries})

    def test_env_extractor_reads_names_and_blocks_real_dotenv(self) -> None:
        self.assertTrue(system_env.is_forbidden_secret_env_file(".env"))
        self.assertTrue(system_env.is_forbidden_secret_env_file("apps/api/.env.production"))
        self.assertFalse(system_env.is_forbidden_secret_env_file(".env.example"))

        blocked = system_env.extract_env_from_text(".env", "API_KEY=SUPER_SECRET_123\n")
        self.assertEqual(blocked, [])

        example = system_env.extract_env_from_text(".env.example", "DATABASE_URL=postgres://localhost/dev\n")
        self.assertEqual([e.var_name for e in example], ["DATABASE_URL"])
        self.assertEqual(example[0].kind, "declares-env")

        code = """
const db = process.env.DATABASE_URL;
const key = Bun.env["OPENAI_API_KEY"];
"""
        reads = system_env.extract_env_from_text("src/db.ts", code)
        self.assertEqual({e.var_name for e in reads}, {"DATABASE_URL", "OPENAI_API_KEY"})

        rust_clap = 'Arg::new("port").env("KUKSA_DATABROKER_PORT");\n#[arg(env = "KUKSA_DATABROKER_ADDR")]\n'
        rs_reads = system_env.extract_env_from_text("src/main.rs", rust_clap)
        self.assertEqual({e.var_name for e in rs_reads}, {"KUKSA_DATABROKER_PORT", "KUKSA_DATABROKER_ADDR"})


class TestSystemGraphEndToEnd(unittest.TestCase):
    def _create_mini_repo(self, root: Path) -> None:
        (root / "frontend").mkdir(parents=True)
        (root / "backend").mkdir(parents=True)
        (root / "tests").mkdir(parents=True)

        # Real secret .env file that MUST NEVER be read or leaked
        (root / ".env").write_text("DATABASE_URL=postgres://u:TOP_SECRET_VALUE_999@localhost/db\n", encoding="utf-8")
        (root / ".env.example").write_text("DATABASE_URL=postgres://user:pass@postgres:5432/app\n", encoding="utf-8")

        (root / "docker-compose.yml").write_text(
            """
services:
  postgres:
    image: postgres:16
    ports:
      - "5432:5432"
  redis:
    image: redis:7
    ports:
      - "6379:6379"
""",
            encoding="utf-8",
        )

        (root / "frontend" / "app.ts").write_text(
            """
export async function submitOrder(body: unknown) {
  return fetch("/api/orders", { method: "POST", body: JSON.stringify(body) });
}
""",
            encoding="utf-8",
        )

        (root / "backend" / "db.ts").write_text(
            """
export const dbUrl = process.env.DATABASE_URL;
export async function query(sql: string) { return sql; }
""",
            encoding="utf-8",
        )

        (root / "backend" / "service.ts").write_text(
            """
import { query } from "./db";
export async function createOrder(id: string) {
  await query("INSERT INTO orders (id) VALUES ($1)");
  await fetch("https://api.stripe.com/v1/charges", { method: "POST" });
  sendEvent("order.created", { id });
  return id;
}
""",
            encoding="utf-8",
        )

        (root / "backend" / "routes.ts").write_text(
            """
import express from "express";
import { createOrder } from "./service";
const app = express();
app.post("/api/orders", async (req, res) => {
  const id = await createOrder(req.body.id);
  res.json({ id });
});
""",
            encoding="utf-8",
        )

        (root / "tests" / "orders.test.ts").write_text(
            """
import { createOrder } from "../backend/service";
export async function testCreateOrder() {
  return createOrder("o-1");
}
""",
            encoding="utf-8",
        )

        # Build the Wingbox code graph first
        (root / ".wingbox").mkdir(exist_ok=True)
        old_argv = sys.argv
        try:
            sys.argv = ["build_code_graph.py", "--root", str(root.resolve())]
            build_code_graph.main()
        finally:
            sys.argv = old_argv

    def test_build_roundtrip_trace_slice_and_secret_protection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._create_mini_repo(root)

            g1, stats1 = system_graph.build_system_graph(root, use_cache=True, deterministic=True, write_artifact=True)
            sexp_path = root / ".wingbox" / "system.sexp"
            self.assertTrue(sexp_path.is_file())
            text1 = sexp_path.read_text(encoding="utf-8")

            # Secret invariant: real .env value must never appear
            self.assertNotIn("TOP_SECRET_VALUE_999", text1)

            # Determinism: second build hits cache and produces byte-identical .wingbox/system.sexp
            _, stats2 = system_graph.build_system_graph(root, use_cache=True, deterministic=True, write_artifact=True)
            text2 = sexp_path.read_text(encoding="utf-8")
            self.assertEqual(text1, text2)
            self.assertGreater(stats2["cacheHits"], 0)

            # Round-trip parse equality
            parsed = system_graph.parse_system_sexp(text1)
            self.assertEqual(parsed.nodes, g1.nodes)
            self.assertEqual(parsed.edges, g1.edges)

            # Load CodeGraph for combined trace & slice
            cg = code_graph_search.CodeGraph()
            cg.load(str(root / ".wingbox" / "index.sexp"))

            trace = system_graph.trace_system(parsed, cg, "backend/service.ts", direction="both", depth=4)
            endpoints = {c["endpoint"] for c in trace["chains"]}
            self.assertIn("route:POST:/api/orders", endpoints)
            self.assertTrue("table:order" in endpoints or "table:orders" in endpoints, endpoints)
            self.assertIn("event:sse:order.created", endpoints)
            self.assertIn("external:https:api.stripe.com", endpoints)
            self.assertIn("env:DATABASE_URL", endpoints)

            sl = system_graph.slice_system(parsed, cg, targets=["backend/service.ts"], depth=2, root=root)
            self.assertIn("backend/service.ts", sl["insideFiles"])
            self.assertIn("backend/routes.ts", sl["insideFiles"])
            self.assertIn("backend/db.ts", sl["insideFiles"])
            self.assertIn("tests/orders.test.ts", sl["affectedTests"])

            table_by_id = {t["id"]: t for t in sl["tables"]}
            order_tid = "table:order" if "table:order" in table_by_id else "table:orders"
            self.assertIn(order_tid, table_by_id)
            self.assertIn("write", table_by_id[order_tid]["ops"])

            self.assertIn("env:DATABASE_URL", sl["requiredEnv"])
            req_infra_ids = {i["id"] for i in sl["requiredInfra"]}
            self.assertIn("infra:postgres", req_infra_ids)
            self.assertNotIn("infra:redis", req_infra_ids)
            self.assertIn("infra:redis", sl["excludedInfra"])

            cut_targets = {(c["target"], c["boundaryKind"]) for c in sl["cutEdges"]}
            self.assertIn(("external:https:api.stripe.com", "external-service"), cut_targets)
            self.assertIn(("event:sse:order.created", "async-boundary"), cut_targets)

    def test_cli_system_build_trace_slice(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._create_mini_repo(root)

            env = dict(os.environ)
            env["PYTHONPATH"] = f"{SRC}{os.pathsep}{SCRIPTS}"

            p_build = subprocess.run(
                [sys.executable, "-m", "wingbox", "system", "build", "--root", str(root), "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(p_build.returncode, 0, p_build.stderr)
            build_data = json.loads(p_build.stdout)
            self.assertGreater(build_data["nodeCount"], 0)

            p_slice = subprocess.run(
                [sys.executable, "-m", "wingbox", "system", "slice", "backend/service.ts", "--root", str(root), "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(p_slice.returncode, 0, p_slice.stderr)
            slice_data = json.loads(p_slice.stdout)
            self.assertIn("infra:postgres", {i["id"] for i in slice_data["requiredInfra"]})
            self.assertIn("infra:redis", slice_data["excludedInfra"])


if __name__ == "__main__":
    unittest.main()
