"""Comprehensive unit and CLI end-to-end tests for the 3-Surface Tracking System."""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "scripts"))

from scripts.architecture.capabilities import (  # noqa: E402
    SURFACE_MAP,
    detect as detect_capabilities,
    supported as capability_supported,
    surface_of,
)
from scripts.architecture.surfaces import (  # noqa: E402
    canonical_table_key,
    extract_surfaces,
    inspect_surfaces,
    normalize_api_path,
)
from wingbox import cli  # noqa: E402


def _run_cli(*args: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(list(args))
    return code, out.getvalue(), err.getvalue()


def _write_tree(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


class RustCapabilitiesAndSurfaceMapTest(unittest.TestCase):
    def test_surface_map_covers_all_canonical_surfaces(self) -> None:
        self.assertEqual(SURFACE_MAP["backend-api"], ("framework", "http-response"))
        self.assertEqual(SURFACE_MAP["frontend-api"], ("http-client",))
        self.assertEqual(SURFACE_MAP["data-access"], ("sql", "db-client", "filesystem"))
        self.assertEqual(SURFACE_MAP["runtime"], ("env", "process"))
        self.assertEqual(surface_of("framework"), "backend-api")
        self.assertEqual(surface_of("http-response"), "backend-api")
        self.assertEqual(surface_of("http-client"), "frontend-api")
        self.assertEqual(surface_of("sql"), "data-access")
        self.assertEqual(surface_of("db-client"), "data-access")
        self.assertEqual(surface_of("filesystem"), "data-access")
        self.assertEqual(surface_of("env"), "runtime")
        self.assertEqual(surface_of("process"), "runtime")
        self.assertEqual(surface_of("nonexistent"), "unknown")

    def test_rust_capabilities_all_eight_and_comment_stripping(self) -> None:
        self.assertTrue(capability_supported("src/handler.rs"))
        source = (
            "// use sqlx::PgPool;\n"
            "/* std::fs::read_to_string(\"ignored\") */\n"
            " * std::process::Command::new(\"ignored\")\n"
            "use axum::{Json, http::StatusCode};\n"
            "use sqlx::PgPool;\n"
            "use reqwest::Client;\n"
            "pub async fn handle(pool: &PgPool) -> (StatusCode, Json<String>) {\n"
            "    let _ = sqlx::query(\"SELECT id FROM orders\").fetch_all(pool).await;\n"
            "    let _ = std::env::var(\"APP_SECRET\");\n"
            "    let _ = tokio::fs::read_to_string(\"config.toml\").await;\n"
            "    let _ = std::process::Command::new(\"git\").status();\n"
            "    (StatusCode::OK, Json(String::new()))\n"
            "}\n"
        )
        findings = [f for f in detect_capabilities("src/handler.rs", source) if not f.suspect]
        lines_by_cap: dict[str, set[int]] = {}
        for f in findings:
            lines_by_cap.setdefault(f.capability, set()).add(f.line)
        self.assertIn(4, lines_by_cap["framework"])
        self.assertIn(5, lines_by_cap["db-client"])
        self.assertIn(6, lines_by_cap["http-client"])
        self.assertIn(8, lines_by_cap["sql"])
        self.assertIn(9, lines_by_cap["env"])
        self.assertIn(10, lines_by_cap["filesystem"])
        self.assertIn(11, lines_by_cap["process"])
        self.assertIn(12, lines_by_cap["http-response"])
        # Comment lines 1-3 must produce zero findings
        self.assertTrue(all(f.line >= 4 for f in findings))

    def test_rust_secondary_libraries_detected(self) -> None:
        cases = {
            "diesel.rs": ("use diesel::prelude::*;\ndiesel::sql_query(\"SELECT 1 FROM users\");\n", {"db-client", "sql"}),
            "sea_orm.rs": ("use sea_orm::Database;\n", {"db-client"}),
            "rusqlite.rs": ("use rusqlite::Connection;\nconn.execute(\"DELETE FROM sessions\", [])?;\n", {"db-client", "sql"}),
            "actix.rs": ("use actix_web::HttpResponse;\nfn f() -> HttpResponse { HttpResponse::Ok().finish() }\n", {"framework", "http-response"}),
            "rocket.rs": ("use rocket::get;\n", {"framework"}),
            "warp.rs": ("use warp::Filter;\n", {"framework"}),
            "ureq.rs": ("use ureq::get;\nlet _ = ureq::get(\"https://example.com\").call();\n", {"http-client"}),
            "hyper.rs": ("use hyper::Client;\n", {"http-client"}),
            "fs_std.rs": ("let data = std::fs::read(\"a.txt\")?;\n", {"filesystem"}),
            "mongo_redis.rs": ("use mongodb::Client;\nuse redis::Commands;\n", {"db-client"}),
        }
        for path, (code, expected_caps) in cases.items():
            with self.subTest(path=path):
                found = {f.capability for f in detect_capabilities(path, code) if not f.suspect}
                self.assertTrue(expected_caps.issubset(found), f"{path}: expected {expected_caps} in {found}")


class NormalizationHelpersTest(unittest.TestCase):
    def test_path_normalization_across_frameworks(self) -> None:
        expected = "/api/users/{param}/orders/{param}"
        variants = [
            "/api/users/:id/orders/:orderId",
            "/api/users/{id}/orders/{order_id}",
            "/api/users/[id]/orders/[orderId]",
            "/api/users/<int:id>/orders/<uuid:order_id>/",
            "/api/users/${userId}/orders/${order.id}?include=items#top",
            "//api/users/:id/orders/:orderId/",
        ]
        for raw in variants:
            with self.subTest(raw=raw):
                self.assertEqual(normalize_api_path(raw), expected)

    def test_canonical_table_key_matches_models_and_tables(self) -> None:
        self.assertEqual(canonical_table_key("users"), "user")
        self.assertEqual(canonical_table_key("User"), "user")
        self.assertEqual(canonical_table_key("user"), "user")
        self.assertEqual(canonical_table_key("OrderItem"), "order_item")
        self.assertEqual(canonical_table_key("order_items"), "order_item")
        self.assertEqual(canonical_table_key("public.categories"), "category")


class SurfacesEndToEndTest(unittest.TestCase):
    def test_ts_nextjs_frontend_and_express_fastify_backend(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp)) / "fullstack-ts"
            root.mkdir()
            _write_tree(root, {
                # Express backend with mounted router
                "backend/app.ts": (
                    "import express from 'express';\n"
                    "import usersRouter from './routes/users';\n"
                    "const app = express();\n"
                    "app.use('/api/users', usersRouter);\n"
                ),
                "backend/routes/users.ts": (
                    "import { Router } from 'express';\n"
                    "const router = Router();\n"
                    "router.get('/:id', (req, res) => res.json({ id: req.params.id }));\n"
                    "router.post('/', (req, res) => res.status(201).json({ ok: true }));\n"
                    "export default router;\n"
                ),
                # Fastify route
                "backend/routes/health.ts": (
                    "import Fastify from 'fastify';\n"
                    "const fastify = Fastify();\n"
                    "fastify.get('/api/health', async () => ({ status: 'ok' }));\n"
                ),
                # Next.js App Router endpoint
                "frontend/app/api/orders/[id]/route.ts": (
                    "import { NextResponse } from 'next/server';\n"
                    "export async function GET() { return NextResponse.json({ ok: true }); }\n"
                ),
                # Prisma schema & repository
                "prisma/schema.prisma": (
                    "model User {\n"
                    "  id Int @id\n"
                    "  email String\n"
                    "}\n"
                ),
                "backend/repositories/userRepo.ts": (
                    "import { PrismaClient } from '@prisma/client';\n"
                    "const prisma = new PrismaClient();\n"
                    "export const listUsers = () => prisma.user.findMany();\n"
                ),
                # Frontend API client: 3 valid calls + 1 orphan call
                "frontend/lib/api.ts": (
                    "import axios from 'axios';\n"
                    "const API_BASE = '/api';\n"
                    "const apiClient = axios.create({ baseURL: '/api' });\n"
                    "export const getUser = (id: string) => fetch(`${API_BASE}/users/${id}`);\n"
                    "export const createUser = (body: unknown) => fetch('/api/users', { method: 'POST', body: JSON.stringify(body) });\n"
                    "export const getOrder = (id: string) => apiClient.get(`/orders/${id}`);\n"
                    "export const missingEndpoint = (id: string) => axios.delete(`/api/users/${id}/legacy`);\n"
                ),
            })

            # 1. Full scan: SURF001 catches only the orphan call; :id vs ${id} and [id] match cleanly
            code, out, err = _run_cli("surfaces", "--root", str(root), "--json", "--no-refresh")
            self.assertEqual(code, 0, err)
            payload = json.loads(out)
            self.assertEqual(payload["status"], "findings")
            self.assertEqual(payload["counts"]["orphanFrontendCalls"], 1)
            surf001 = [f for f in payload["findings"] if f["code"] == "SURF001"]
            self.assertEqual(len(surf001), 1)
            self.assertEqual(surf001[0]["file"], "frontend/lib/api.ts")
            self.assertEqual(surf001[0]["method"], "DELETE")
            self.assertEqual(surf001[0]["path"], "/api/users/{param}/legacy")
            self.assertIn("Closest backend routes", surf001[0]["hint"])
            self.assertTrue(surf001[0]["relatedRoutes"])

            # --strict exits 1 when findings exist
            code_strict, _, _ = _run_cli("surfaces", "--root", str(root), "--strict", "--no-refresh")
            self.assertEqual(code_strict, 1)

            # 2. SURF002: Editing backend/routes/users.ts reports frontend/lib/api.ts as dependent
            code_imp, out_imp, err_imp = _run_cli(
                "surfaces", "--root", str(root), "--files", "backend/routes/users.ts", "--json", "--no-refresh"
            )
            self.assertEqual(code_imp, 0, err_imp)
            imp = json.loads(out_imp)
            surf002 = [f for f in imp["findings"] if f["code"] == "SURF002"]
            self.assertGreaterEqual(len(surf002), 1)
            self.assertTrue(all(f["surface"] == "backend-api" for f in surf002))
            self.assertTrue(any("frontend/lib/api.ts" in f["dependents"] for f in surf002))

            # 3. SURF002: Editing prisma/schema.prisma reports backend/repositories/userRepo.ts
            code_p, out_p, err_p = _run_cli(
                "surfaces", "--root", str(root), "--files", "prisma/schema.prisma", "--json", "--no-refresh"
            )
            self.assertEqual(code_p, 0, err_p)
            p_data = json.loads(out_p)
            p_surf002 = [f for f in p_data["findings"] if f["code"] == "SURF002"]
            self.assertEqual(len(p_surf002), 1)
            self.assertEqual(p_surf002[0]["surface"], "data-access")
            self.assertEqual(p_surf002[0]["dependents"], ["backend/repositories/userRepo.ts"])

            # 4. Wired into `wingbox inspect --check surfaces` across json, sexp, and human formats
            code_i, out_i, err_i = _run_cli(
                "inspect", "--check", "surfaces", "--root", str(root), "--json", "--no-refresh"
            )
            self.assertEqual(code_i, 0, err_i)
            i_data = json.loads(out_i)
            self.assertEqual(i_data["checks"], ["surfaces"])
            self.assertEqual(i_data["counts"]["surfaces"], 1)
            self.assertEqual(i_data["findings"][0]["code"], "SURF001")

            code_s, out_s, _ = _run_cli("surfaces", "--root", str(root), "--sexp", "--no-refresh")
            self.assertEqual(code_s, 0)
            self.assertIn("(surfaces :status findings", out_s)
            self.assertIn("(surface-finding SURF001", out_s)

            code_h, out_h, _ = _run_cli("surfaces", "--root", str(root), "--human", "--no-refresh")
            self.assertEqual(code_h, 0)
            self.assertIn("[wingbox surfaces]", out_h)
            self.assertIn("SURF001", out_h)

    def test_python_fastapi_backend_and_ts_frontend(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp)) / "fastapi-ts"
            root.mkdir()
            _write_tree(root, {
                "backend/main.py": (
                    "from fastapi import FastAPI\n"
                    "from backend.routes import items\n"
                    "app = FastAPI()\n"
                    "app.include_router(items.router, prefix='/api')\n"
                ),
                "backend/routes/items.py": (
                    "from fastapi import APIRouter\n"
                    "router = APIRouter(prefix='/items')\n"
                    "@router.get('/{item_id}')\n"
                    "def get_item(item_id: int):\n"
                    "    return {'id': item_id}\n"
                    "@router.post('')\n"
                    "def create_item():\n"
                    "    return {'created': True}\n"
                ),
                "backend/models/item.py": (
                    "from sqlalchemy.orm import DeclarativeBase\n"
                    "class Item(DeclarativeBase):\n"
                    "    __tablename__ = 'items'\n"
                ),
                "backend/repositories/item_repo.py": (
                    "def fetch_items(cursor):\n"
                    "    cursor.execute('SELECT id, name FROM items')\n"
                    "    return cursor.fetchall()\n"
                ),
                "web/src/itemsClient.ts": (
                    "import ky from 'ky';\n"
                    "export const loadItem = (id: number) => fetch(`/api/items/${id}`);\n"
                    "export const addItem = () => ky.post('/api/items');\n"
                    "export const ghostItem = () => fetch('/api/items/ghost/action', { method: 'PATCH' });\n"
                ),
            })

            # Full scan: 1 orphan call (PATCH /api/items/ghost/action); GET /api/items/{param} and POST /api/items match
            code, out, err = _run_cli("surfaces", "--root", str(root), "--json", "--no-refresh")
            self.assertEqual(code, 0, err)
            data = json.loads(out)
            surf001 = [f for f in data["findings"] if f["code"] == "SURF001"]
            self.assertEqual(len(surf001), 1)
            self.assertEqual(surf001[0]["method"], "PATCH")
            self.assertEqual(surf001[0]["path"], "/api/items/ghost/action")

            # Editing FastAPI route file -> SURF002 lists TS caller
            code2, out2, err2 = _run_cli(
                "surfaces", "--root", str(root), "--files", "backend/routes/items.py", "--json", "--no-refresh"
            )
            self.assertEqual(code2, 0, err2)
            d2 = json.loads(out2)
            surf002 = [f for f in d2["findings"] if f["code"] == "SURF002"]
            self.assertEqual(len(surf002), 2)
            self.assertTrue(all(f["dependents"] == ["web/src/itemsClient.ts"] for f in surf002))

            # Editing SQLAlchemy model -> SURF002 lists item_repo.py
            code3, out3, err3 = _run_cli(
                "surfaces", "--root", str(root), "--files", "backend/models/item.py", "--json", "--no-refresh"
            )
            self.assertEqual(code3, 0, err3)
            d3 = json.loads(out3)
            m_surf002 = [f for f in d3["findings"] if f["code"] == "SURF002"]
            self.assertEqual(len(m_surf002), 1)
            self.assertEqual(m_surf002[0]["dependents"], ["backend/repositories/item_repo.py"])

    def test_go_backend_data_access_surf002_and_surf003(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp)) / "go-service"
            root.mkdir()
            _write_tree(root, {
                ".wingbox/config.yaml": (
                    "parts:\n"
                    "  .:\n"
                    "    style: layered\n"
                    "    layers:\n"
                    "      api: [routes]\n"
                    "      service: [services]\n"
                    "      infra: [repositories]\n"
                    "      domain: [models]\n"
                    "    capabilities:\n"
                    "      sql: {allowed_in: [infra]}\n"
                    "      db-client: {allowed_in: [infra]}\n"
                    "      filesystem: {allowed_in: [infra]}\n"
                ),
                "go.mod": "module example.com/shop\n\ngo 1.22\n",
                "db/migrations/001_orders.sql": (
                    "CREATE TABLE orders (\n"
                    "  id SERIAL PRIMARY KEY,\n"
                    "  total INT NOT NULL\n"
                    ");\n"
                ),
                "internal/routes/orders.go": (
                    "package routes\n"
                    "import (\n"
                    "    \"net/http\"\n"
                    "    \"github.com/gin-gonic/gin\"\n"
                    ")\n"
                    "func Register(r *gin.Engine, mux *http.ServeMux) {\n"
                    "    v1 := r.Group(\"/api/v1\")\n"
                    "    v1.GET(\"/orders/:id\", getOrder)\n"
                    "    mux.HandleFunc(\"POST /api/v1/orders\", createOrder)\n"
                    "}\n"
                ),
                "internal/repositories/orders_repo.go": (
                    "package repositories\n"
                    "import (\n"
                    "    \"database/sql\"\n"
                    "    \"os\"\n"
                    ")\n"
                    "func Load(db *sql.DB) ([]byte, error) {\n"
                    "    _, _ = db.Query(\"SELECT id, total FROM orders\")\n"
                    "    return os.ReadFile(\"orders.json\")\n"
                    "}\n"
                ),
                # Leak 1: SQL in service layer (forbidden by allowed_in: [infra])
                "internal/services/order_service.go": (
                    "package services\n"
                    "import \"database/sql\"\n"
                    "func BadService(db *sql.DB) {\n"
                    "    _, _ = db.Query(\"SELECT id FROM orders\")\n"
                    "}\n"
                ),
                # Leak 2: filesystem in domain layer (forbidden by allowed_in: [infra])
                "internal/models/order.go": (
                    "package models\n"
                    "import \"os\"\n"
                    "func ReadTemplate() ([]byte, error) {\n"
                    "    return os.ReadFile(\"template.txt\")\n"
                    "}\n"
                ),
            })

            # 1. Verify Go backend routes + data-access inventory + SURF003 leaks
            code, out, err = _run_cli("surfaces", "--root", str(root), "--json", "--no-refresh")
            self.assertEqual(code, 0, err)
            data = json.loads(out)
            routes = {(r["method"], r["path"], r["framework"]) for r in data["surfaces"]["backendApi"]}
            self.assertIn(("GET", "/api/v1/orders/{param}", "gin"), routes)
            self.assertIn(("POST", "/api/v1/orders", "go-http"), routes)

            surf003 = [f for f in data["findings"] if f["code"] == "SURF003"]
            leaked_pairs = {(f["file"], f["capability"], f["layer"]) for f in surf003}
            self.assertIn(("internal/services/order_service.go", "sql", "service"), leaked_pairs)
            self.assertIn(("internal/services/order_service.go", "db-client", "service"), leaked_pairs)
            self.assertIn(("internal/models/order.go", "filesystem", "domain"), leaked_pairs)
            # infra layer must NOT be flagged
            self.assertFalse(any(f["file"] == "internal/repositories/orders_repo.go" for f in surf003))

            # 2. SURF002: Editing SQL migration impacts both Go files querying `orders`
            code2, out2, err2 = _run_cli(
                "surfaces", "--root", str(root), "--files", "db/migrations/001_orders.sql", "--json", "--no-refresh"
            )
            self.assertEqual(code2, 0, err2)
            d2 = json.loads(out2)
            surf002 = [f for f in d2["findings"] if f["code"] == "SURF002"]
            self.assertEqual(len(surf002), 1)
            self.assertEqual(
                surf002[0]["dependents"],
                ["internal/repositories/orders_repo.go", "internal/services/order_service.go"],
            )

    def test_rust_axum_sqlx_fs_and_diesel_surf002_surf003(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp)) / "rust-svc"
            root.mkdir()
            _write_tree(root, {
                ".wingbox/config.yaml": (
                    "parts:\n"
                    "  .:\n"
                    "    style: layered\n"
                    "    layers:\n"
                    "      api: [routes]\n"
                    "      service: [services]\n"
                    "      infra: [repositories]\n"
                    "      domain: [models]\n"
                    "    capabilities:\n"
                    "      sql: {allowed_in: [infra]}\n"
                    "      db-client: {allowed_in: [infra]}\n"
                    "      filesystem: {allowed_in: [infra]}\n"
                ),
                "Cargo.toml": "[package]\nname = \"rust-svc\"\nversion = \"0.1.0\"\n",
                "src/routes/users.rs": (
                    "use axum::{Router, routing::get, Json};\n"
                    "pub fn router() -> Router {\n"
                    "    Router::new().route(\"/api/users/:id\", get(get_user).delete(delete_user))\n"
                    "}\n"
                    "async fn get_user() -> Json<&'static str> { Json(\"ok\") }\n"
                    "async fn delete_user() {}\n"
                ),
                "src/schema.rs": (
                    "diesel::table! {\n"
                    "    users (id) {\n"
                    "        id -> Int4,\n"
                    "    }\n"
                    "}\n"
                ),
                "src/repositories/users_repo.rs": (
                    "use sqlx::PgPool;\n"
                    "pub async fn find(pool: &PgPool) {\n"
                    "    let _ = sqlx::query(\"SELECT id FROM users\").fetch_all(pool).await;\n"
                    "    let _ = std::fs::read_to_string(\"seed.sql\");\n"
                    "}\n"
                ),
                # Leak: sqlx + std::fs inside domain layer
                "src/models/user.rs": (
                    "use sqlx::PgPool;\n"
                    "pub async fn bad_domain_load(pool: &PgPool) {\n"
                    "    let _ = sqlx::query(\"SELECT id FROM users\").fetch_one(pool).await;\n"
                    "    let _ = std::fs::read_to_string(\"secret.key\");\n"
                    "}\n"
                ),
            })

            code, out, err = _run_cli("surfaces", "--root", str(root), "--json", "--no-refresh")
            self.assertEqual(code, 0, err)
            data = json.loads(out)

            # Axum routes extracted with both GET and DELETE
            routes = {(r["method"], r["path"], r["framework"]) for r in data["surfaces"]["backendApi"]}
            self.assertIn(("GET", "/api/users/{param}", "axum"), routes)
            self.assertIn(("DELETE", "/api/users/{param}", "axum"), routes)

            # SURF003 catches sql, db-client, filesystem in src/models/user.rs, clean in repositories
            surf003 = [f for f in data["findings"] if f["code"] == "SURF003"]
            leaks = {(f["file"], f["capability"], f["layer"]) for f in surf003}
            self.assertIn(("src/models/user.rs", "sql", "domain"), leaks)
            self.assertIn(("src/models/user.rs", "db-client", "domain"), leaks)
            self.assertIn(("src/models/user.rs", "filesystem", "domain"), leaks)
            self.assertFalse(any(f["file"] == "src/repositories/users_repo.rs" for f in surf003))

            # SURF002: Editing Diesel schema impacts Rust query files
            code2, out2, err2 = _run_cli(
                "surfaces", "--root", str(root), "--files", "src/schema.rs", "--json", "--no-refresh"
            )
            self.assertEqual(code2, 0, err2)
            d2 = json.loads(out2)
            surf002 = [f for f in d2["findings"] if f["code"] == "SURF002"]
            self.assertEqual(len(surf002), 1)
            self.assertEqual(
                surf002[0]["dependents"],
                ["src/models/user.rs", "src/repositories/users_repo.rs"],
            )

    def test_zero_false_positives_on_pure_frontend_openapi_and_wingbox_self(self) -> None:
        # 1. Pure frontend with NO backend routes -> 0 SURF001 even with relative /api calls & external URLs
        pure_fe_files = {
            "src/client.ts": (
                "export const gh = () => fetch('https://api.github.com/repos/foo/bar');\n"
                "export const local = () => fetch('/api/remote-service/items');\n"
                "export const asset = () => fetch('/images/logo.png');\n"
            ),
        }
        inv, caps = extract_surfaces(list(pure_fe_files), pure_fe_files.get)
        self.assertEqual(inv.backend_api, ())
        # Static asset and external URL are ignored; only /api/remote-service/items is in frontend_api
        self.assertEqual([(c.method, c.path) for c in inv.frontend_api], [("GET", "/api/remote-service/items")])
        findings = inspect_surfaces(inv, caps)
        self.assertEqual(findings, ())

        # 2. OpenAPI spec with servers: external URL matching server IS validated; other external URLs ignored
        oa_files = {
            "openapi.yaml": (
                "openapi: 3.0.3\n"
                "servers:\n"
                "  - url: https://api.acme.test/v1\n"
                "paths:\n"
                "  /widgets/{id}:\n"
                "    get:\n"
                "      summary: Get widget\n"
            ),
            "web/client.ts": (
                "export const okWidget = (id: string) => fetch(`https://api.acme.test/v1/widgets/${id}`);\n"
                "export const badWidget = () => fetch('https://api.acme.test/v1/unknown');\n"
                "export const thirdParty = () => fetch('https://third-party.example/status');\n"
            ),
        }
        inv_oa, caps_oa = extract_surfaces(list(oa_files), oa_files.get)
        f_oa = inspect_surfaces(inv_oa, caps_oa)
        self.assertEqual(len(f_oa), 1)
        self.assertEqual(f_oa[0].code, "SURF001")
        self.assertEqual(f_oa[0].path, "/unknown")

        # 3. Running `wingbox surfaces` and `wingbox inspect --check surfaces` on wingbox itself -> 0 spurious SURF001
        code, out, err = _run_cli("surfaces", "--root", str(REPO), "--json", "--no-refresh")
        self.assertEqual(code, 0, err)
        wb_data = json.loads(out)
        self.assertEqual(wb_data["counts"]["orphanFrontendCalls"], 0)
        self.assertEqual(wb_data["findings"], [])

        code_i, out_i, err_i = _run_cli(
            "inspect", "--check", "surfaces", "--root", str(REPO), "--json", "--no-refresh"
        )
        self.assertEqual(code_i, 0, err_i)
        wb_insp = json.loads(out_i)
        self.assertEqual(wb_insp["status"], "clean")
        self.assertEqual(wb_insp["findings"], [])

    def test_microservices_per_service_surfaces_and_cross_service_data_access_leak(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp)) / "micro-mono"
            root.mkdir()
            _write_tree(root, {
                ".wingbox/config.yaml": (
                    "parts:\n"
                    "  services/auth:\n"
                    "    style: layered\n"
                    "    layers:\n"
                    "      api: [routes]\n"
                    "      infra: [repositories]\n"
                    "  services/billing:\n"
                    "    style: layered\n"
                    "    layers:\n"
                    "      api: [routes]\n"
                    "      infra: [repositories]\n"
                    "  apps/web:\n"
                    "    style: none\n"
                ),
                # Auth service owns `users` table + exposes /api/auth/users/:id
                "services/auth/migrations/001_users.sql": (
                    "CREATE TABLE users (\n"
                    "  id UUID PRIMARY KEY,\n"
                    "  email TEXT NOT NULL\n"
                    ");\n"
                ),
                "services/auth/src/routes/auth.ts": (
                    "import express from 'express';\n"
                    "const app = express();\n"
                    "app.get('/api/auth/users/:id', (_req, res) => res.json({}));\n"
                    "app.post('/api/auth/verify', (_req, res) => res.json({ ok: true }));\n"
                ),
                "services/auth/src/repositories/usersRepo.ts": (
                    "export const findUser = (db: any) => db.query('SELECT id, email FROM users');\n"
                ),
                # Billing service owns `invoices` table + exposes /api/billing/invoices/:id
                # + cleanly calls Auth API, BUT illegally queries `users` table owned by services/auth!
                "services/billing/migrations/001_invoices.sql": (
                    "CREATE TABLE invoices (\n"
                    "  id UUID PRIMARY KEY,\n"
                    "  user_id UUID NOT NULL\n"
                    ");\n"
                ),
                "services/billing/src/routes/invoices.ts": (
                    "import express from 'express';\n"
                    "const app = express();\n"
                    "app.get('/api/billing/invoices/:id', (_req, res) => res.json({}));\n"
                ),
                "services/billing/src/clients/authClient.ts": (
                    "import axios from 'axios';\n"
                    "export const verifyToken = () => axios.post('/api/auth/verify');\n"
                ),
                "services/billing/src/repositories/invoiceRepo.ts": (
                    "export const listInvoices = (db: any) => db.query('SELECT id FROM invoices');\n"
                    "export const leakyUserLookup = (db: any) => db.query('SELECT email FROM users');\n"
                ),
                # Web app calls both services' backend routes + 1 orphan call
                "apps/web/src/api.ts": (
                    "export const loadUser = (id: string) => fetch(`/api/auth/users/${id}`);\n"
                    "export const loadInvoice = (id: string) => fetch(`/api/billing/invoices/${id}`);\n"
                    "export const brokenCall = () => fetch('/api/billing/refunds', { method: 'POST' });\n"
                ),
            })

            code, out, err = _run_cli("surfaces", "--root", str(root), "--json", "--no-refresh")
            self.assertEqual(code, 0, err)
            data = json.loads(out)

            # 1. Per-service breakdown (`byService`) isolates all 3 services cleanly
            self.assertEqual(data["counts"]["services"], 3)
            by_svc = data["byService"]
            self.assertEqual(sorted(by_svc.keys()), ["apps/web", "services/auth", "services/billing"])
            self.assertEqual(by_svc["apps/web"]["counts"]["backendApi"], 0)
            self.assertEqual(by_svc["apps/web"]["counts"]["frontendApi"], 3)
            self.assertEqual(by_svc["services/auth"]["counts"]["backendApi"], 2)
            self.assertEqual(by_svc["services/billing"]["counts"]["backendApi"], 1)
            self.assertEqual(by_svc["services/billing"]["counts"]["frontendApi"], 1)

            # Every global entry carries its owning service
            self.assertTrue(all(r["service"] in ("services/auth", "services/billing") for r in data["surfaces"]["backendApi"]))

            # 2. Cross-service API calls match cleanly; only POST /api/billing/refunds is SURF001
            surf001 = [f for f in data["findings"] if f["code"] == "SURF001"]
            self.assertEqual(len(surf001), 1)
            self.assertEqual(surf001[0]["service"], "apps/web")
            self.assertEqual(surf001[0]["path"], "/api/billing/refunds")

            # 3. Cross-service shared-DB violation: services/billing querying `users` owned by services/auth -> SURF003
            surf003 = [f for f in data["findings"] if f["code"] == "SURF003"]
            cross_leaks = [f for f in surf003 if f.get("capability") == "cross-service-data-access"]
            self.assertEqual(len(cross_leaks), 1)
            self.assertEqual(cross_leaks[0]["file"], "services/billing/src/repositories/invoiceRepo.ts")
            self.assertEqual(cross_leaks[0]["service"], "services/billing")
            self.assertEqual(cross_leaks[0]["ownerService"], "services/auth")
            self.assertEqual(cross_leaks[0]["target"], "users")
            # services/auth querying its own `users` table must NOT be flagged
            self.assertFalse(any(f["file"] == "services/auth/src/repositories/usersRepo.ts" for f in surf003))

            # 4. SURF002 cross-service contract impact when editing services/auth/src/routes/auth.ts
            code_imp, out_imp, err_imp = _run_cli(
                "surfaces", "--root", str(root), "--files", "services/auth/src/routes/auth.ts", "--json", "--no-refresh"
            )
            self.assertEqual(code_imp, 0, err_imp)
            imp_data = json.loads(out_imp)
            surf002 = [f for f in imp_data["findings"] if f["code"] == "SURF002"]
            dependents_all = {d for f in surf002 for d in f.get("dependents", [])}
            self.assertIn("apps/web/src/api.ts", dependents_all)
            self.assertIn("services/billing/src/clients/authClient.ts", dependents_all)

            # 5. S-exp and human outputs include per-service breakdown
            code_sexp, out_sexp, _ = _run_cli("surfaces", "--root", str(root), "--sexp", "--no-refresh")
            self.assertEqual(code_sexp, 0)
            self.assertIn('(surface-service "services/auth"', out_sexp)
            self.assertIn('(surface-service "services/billing"', out_sexp)
            self.assertIn('(surface-service "apps/web"', out_sexp)
            self.assertIn(':owner-service "services/auth"', out_sexp)

            code_h, out_h, _ = _run_cli("surfaces", "--root", str(root), "--human", "--no-refresh")
            self.assertEqual(code_h, 0)
            self.assertIn("Services:", out_h)
            self.assertIn("services/billing", out_h)
            self.assertIn("Cross-service data-access leak", out_h)


if __name__ == "__main__":
    unittest.main()
