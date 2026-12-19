"""Unit tests for Wave-2 graph and AST/token security gate rules (SEC004-SEC007, SURF005)."""
from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import security_graph_gates as sgg  # noqa: E402
from architecture import surfaces as _surfaces  # noqa: E402


@dataclass(frozen=True)
class _FakeDiff:
    diff_ref: str
    changed_files: tuple[str, ...]
    added_files: frozenset[str]
    deleted_files: frozenset[str]
    added_lines: dict[str, dict[int, str]]
    removed_lines: dict[str, tuple[tuple[int, str], ...]]


# ---------------------------------------------------------------------------
# SEC006: Secret & PII Sink Audit
# ---------------------------------------------------------------------------

def test_sec006_flags_ts_js_secret_sinks_and_skips_static_and_redacted(tmp_path: Path) -> None:
    src = tmp_path / "src" / "auth.ts"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text(
        "\n".join([
            "export function handleAuth(req: any, botToken: string, apiKey: string, editToken: string) {",
            '  logger.info("invalid apiKey format");',
            '  console.warn("missing authorization header");',
            "  logger.info('ok', redactSecret(botToken));",
            "  logger.debug('masked', maskValue(apiKey));",
            "  logger.info('custom', myScrubber(editToken));",
            "  logger.info('len', apiKey.length, Boolean(botToken));",
            '  logger.info("meta", { apiKey: redactSecret(apiKey) });',
            "  logger.error('leak shorthand', { botToken });",
            "  console.log(`Bearer ${apiKey}`);",
            "  console.warn(req.headers);",
            "  logger.info('cap', req.headers['x-run-capability']);",
            "  Sentry.captureException(new Error('fail'), { extra: { editToken } });",
            "}",
        ]) + "\n",
        encoding="utf-8",
    )

    cfg = sgg.load_security_config({"security": {"redactors": ["myScrubber"]}})
    findings = sgg.evaluate_sec006(str(tmp_path), ["src/auth.ts"], config=cfg)

    assert len(findings) == 5
    assert all(f.rule_id == "SEC006" and f.severity == "error" and f.family == "security" for f in findings)
    lines = [f.line for f in findings]
    assert lines == [9, 10, 11, 12, 13]
    syms = [f.symbol for f in findings]
    assert syms == ["botToken", "apiKey", "req.headers", "x-run-capability", "editToken"]


def test_sec006_python_go_rust_sinks(tmp_path: Path) -> None:
    py_file = tmp_path / "app" / "client.py"
    py_file.parent.mkdir(parents=True, exist_ok=True)
    py_file.write_text(
        "\n".join([
            "import logging",
            "import sentry_sdk",
            "",
            "def send(api_key: str, password: str, headers: dict):",
            '    logging.info("invalid api_key format")',
            '    logging.info("safe=%s", hash_token(api_key))',
            '    logging.info("present=%s", api_key is not None)',
            '    logging.error(f"bad key={api_key}")',
            '    logging.warning("pwd=%s", password)',
            '    sentry_sdk.capture_message(headers["authorization"])',
        ]) + "\n",
        encoding="utf-8",
    )

    go_file = tmp_path / "cmd" / "server.go"
    go_file.parent.mkdir(parents=True, exist_ok=True)
    go_file.write_text(
        "\n".join([
            "package main",
            'import "log"',
            "func run(accessToken string) {",
            '    log.Println("invalid accessToken format")',
            '    log.Printf("safe=%s", redactToken(accessToken))',
            '    log.Printf("leak=%s", accessToken)',
            "}",
        ]) + "\n",
        encoding="utf-8",
    )

    rs_file = tmp_path / "src" / "main.rs"
    rs_file.parent.mkdir(parents=True, exist_ok=True)
    rs_file.write_text(
        "\n".join([
            "fn handle(private_key: &str, refresh_token: &str) {",
            '    tracing::info!("invalid private_key format");',
            '    tracing::info!(token = %redact(refresh_token), "ok");',
            '    tracing::error!("leaked={private_key}");',
            '    tracing::warn!(tok = %refresh_token, "bad");',
            "}",
        ]) + "\n",
        encoding="utf-8",
    )

    findings = sgg.evaluate_sec006(
        str(tmp_path),
        ["app/client.py", "cmd/server.go", "src/main.rs"],
    )
    by_file = {(f.file, f.line): f.symbol for f in findings}
    assert by_file == {
        ("app/client.py", 8): "api_key",
        ("app/client.py", 9): "password",
        ("app/client.py", 10): "authorization",
        ("cmd/server.go", 6): "accessToken",
        ("src/main.rs", 4): "private_key",
        ("src/main.rs", 5): "refresh_token",
    }


def test_sec006_diff_mode_only_flags_changed_lines(tmp_path: Path) -> None:
    src = tmp_path / "src" / "svc.ts"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text(
        "\n".join([
            "export function run(apiKey: string, botToken: string) {",
            "  logger.info(apiKey);",
            "  logger.info(botToken);",
            "}",
        ]) + "\n",
        encoding="utf-8",
    )
    diff = _FakeDiff(
        diff_ref="HEAD",
        changed_files=("src/svc.ts",),
        added_files=frozenset(),
        deleted_files=frozenset(),
        added_lines={"src/svc.ts": {3: "  logger.info(botToken);"}},
        removed_lines={},
    )
    findings = sgg.evaluate_sec006(str(tmp_path), ["src/svc.ts"], diff_ctx=diff)
    assert len(findings) == 1
    assert findings[0].line == 3
    assert findings[0].symbol == "botToken"


# ---------------------------------------------------------------------------
# SEC004: Tenant-Scope Graph Check (backend-api -> data-access, depth <= 3)
# ---------------------------------------------------------------------------

def test_sec004_flags_unscoped_route_reaching_db_and_skips_scoped_and_public(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "doc.controller.ts").write_text(
        "\n".join([
            "@Controller('docs')",
            "export class DocController {",
            "  @Get(':id')",
            "  async getDoc(id: string) {",
            "    return this.docService.getById(id);",
            "  }",
            "",
            "  @Get('scoped/:id')",
            "  async getScopedDoc(id: string, workspaceId: string) {",
            "    return this.docService.getById(id);",
            "  }",
            "",
            "  @Public()",
            "  @Get('public/:id')",
            "  async getPublicDoc(id: string) {",
            "    return this.docService.getById(id);",
            "  }",
            "",
            "  @Get('countries')",
            "  async listCountries() {",
            "    return this.docService.getById('all');",
            "  }",
            "}",
        ]) + "\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "doc.service.ts").write_text(
        "\n".join([
            "export class DocService {",
            "  async getById(id: string) {",
            "    return this.docRepo.findUnique(id);",
            "  }",
            "}",
        ]) + "\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "doc.repo.ts").write_text(
        "\n".join([
            "export class DocRepo {",
            "  async findUnique(id: string) {",
            "    return prisma.document.findUnique({ where: { id } });",
            "  }",
            "}",
        ]) + "\n",
        encoding="utf-8",
    )

    inv = _surfaces.SurfaceInventory(
        backend_api=(
            _surfaces.BackendRoute("GET", "/docs/{param}", "/docs/:id", "src/doc.controller.ts", 3, "nestjs"),
            _surfaces.BackendRoute("GET", "/docs/scoped/{param}", "/docs/scoped/:id", "src/doc.controller.ts", 8, "nestjs"),
            _surfaces.BackendRoute("GET", "/docs/public/{param}", "/docs/public/:id", "src/doc.controller.ts", 14, "nestjs"),
            _surfaces.BackendRoute("GET", "/docs/countries", "/docs/countries", "src/doc.controller.ts", 19, "nestjs"),
        ),
        data_access=(
            _surfaces.DataAccessEntry("orm-query", "document", "prisma.document.findUnique", "src/doc.repo.ts", 3, "query", "prisma-query"),
        ),
    )
    fwd_adj = {
        "src/doc.controller.ts": ["src/doc.service.ts"],
        "src/doc.service.ts": ["src/doc.repo.ts"],
        "src/doc.repo.ts": [],
    }

    findings = sgg.evaluate_sec004(str(tmp_path), inv, fwd_adj, scoped_files={"src/doc.controller.ts"})
    assert len(findings) == 1
    f = findings[0]
    assert f.rule_id == "SEC004"
    assert f.severity == "warning"
    assert f.symbol == "GET /docs/{param}"
    assert f.metadata["hop_depth"] == 2
    assert f.metadata["chain"] == ["src/doc.controller.ts", "src/doc.service.ts", "src/doc.repo.ts"]


def test_sec004_respects_intermediate_tenant_helper_and_custom_config(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "item.controller.ts").write_text(
        "\n".join([
            "@Controller('items')",
            "export class ItemController {",
            "  @Get(':id')",
            "  async getItem(id: string) {",
            "    return this.itemService.load(id);",
            "  }",
            "}",
        ]) + "\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "item.service.ts").write_text(
        "\n".join([
            "export class ItemService {",
            "  async load(id: string) {",
            "    enforceOrgIsolation(id);",
            "    return prisma.item.findUnique({ where: { id } });",
            "  }",
            "}",
        ]) + "\n",
        encoding="utf-8",
    )
    inv = _surfaces.SurfaceInventory(
        backend_api=(
            _surfaces.BackendRoute("GET", "/items/{param}", "/items/:id", "src/item.controller.ts", 3, "nestjs"),
        ),
        data_access=(
            _surfaces.DataAccessEntry("orm-query", "item", "prisma.item.findUnique", "src/item.service.ts", 4, "query", "prisma-query"),
        ),
    )
    fwd_adj = {"src/item.controller.ts": ["src/item.service.ts"]}

    # Without custom helper configured -> flagged
    unconfigured = sgg.evaluate_sec004(str(tmp_path), inv, fwd_adj)
    assert len(unconfigured) == 1

    # With security.tenant_helpers configured -> clean
    cfg = sgg.load_security_config({"security": {"tenant_helpers": ["enforceOrgIsolation"]}})
    configured = sgg.evaluate_sec004(str(tmp_path), inv, fwd_adj, config=cfg)
    assert configured == []


# ---------------------------------------------------------------------------
# SEC005: Unsanitized Error / Internal-Host Disclosure
# ---------------------------------------------------------------------------

def test_sec005_ts_and_python_raw_error_and_upstream_disclosure(tmp_path: Path) -> None:
    ts_file = tmp_path / "src" / "proxy.ts"
    ts_file.parent.mkdir(parents=True, exist_ok=True)
    ts_file.write_text(
        "\n".join([
            "export async function proxyHandler(req: any, res: any) {",
            "  try {",
            "    const resp = await fetch('http://internal-svc:8080/data');",
            "    if (!resp.ok) {",
            "      const upstreamBody = await resp.text();",
            "      return res.status(502).json({ error: upstreamBody });",
            "    }",
            "  } catch (err) {",
            "    return res.status(500).json({ error: err.message });",
            "  }",
            "}",
            "",
            "export async function safeHandler(req: any, res: any) {",
            "  try {",
            "    await doWork();",
            "  } catch (e) {",
            "    return res.status(500).json({ error: formatPublicError(e.message) });",
            "  }",
            "}",
            "",
            "export async function customSafeHandler(req: any, res: any) {",
            "  try {",
            "    await doWork();",
            "  } catch (e) {",
            "    return new HttpException({ processing_error: cleanInternalMsg(e.stack) }, 500);",
            "  }",
            "}",
        ]) + "\n",
        encoding="utf-8",
    )

    py_file = tmp_path / "app" / "routes.py"
    py_file.parent.mkdir(parents=True, exist_ok=True)
    py_file.write_text(
        "\n".join([
            "import httpx",
            "from fastapi.responses import JSONResponse",
            "",
            "async def sync_endpoint():",
            "    try:",
            "        response = httpx.get('http://internal:9000/sync')",
            "        if response.status_code >= 400:",
            "            return JSONResponse({'processing_error': response.text}, status_code=502)",
            "    except Exception as e:",
            "        return JSONResponse({'error': str(e)}, status_code=500)",
            "",
            "async def safe_endpoint():",
            "    try:",
            "        run()",
            "    except Exception as e:",
            "        return JSONResponse({'error': sanitize_error(str(e))}, status_code=500)",
        ]) + "\n",
        encoding="utf-8",
    )

    cfg = sgg.load_security_config({"security": {"sanitizers": ["cleanInternalMsg"]}})
    findings = sgg.evaluate_sec005(str(tmp_path), ["src/proxy.ts", "app/routes.py"], config=cfg)

    locs = [(f.file, f.line) for f in findings]
    assert all(f.rule_id == "SEC005" and f.severity == "warning" for f in findings)
    assert ("src/proxy.ts", 6) in locs
    assert ("src/proxy.ts", 9) in locs
    assert ("app/routes.py", 8) in locs
    assert ("app/routes.py", 10) in locs
    # Sanitized handlers must NOT be flagged
    assert ("src/proxy.ts", 17) not in locs
    assert ("src/proxy.ts", 25) not in locs
    assert ("app/routes.py", 16) not in locs


# ---------------------------------------------------------------------------
# SEC007: Agent Tool Boundary Guard
# ---------------------------------------------------------------------------

def test_sec007_auto_detects_built_in_tool_effects_and_boundary_wrappers(tmp_path: Path) -> None:
    (tmp_path / "src" / "tools").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "tools" / "guards.ts").write_text(
        "\n".join([
            "export function applyChrootGuard(p: string) { return p; }",
            "export function runWebAccess(u: string) { return fetch(u); }",
        ]) + "\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "tools" / "effects.ts").write_text(
        "\n".join([
            "export const BUILT_IN_TOOL_EFFECTS = {",
            "  read_file: 'fs_read',",
            "  web_fetch: 'net_read',",
            "  unsafe_read: 'fs_read',",
            "};",
        ]) + "\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "tools" / "registry.ts").write_text(
        "\n".join([
            "export const TOOLS = [",
            "  {",
            "    name: 'read_file',",
            "    execute(path: string) {",
            "      const safe = applyChrootGuard(path);",
            "      return fs.readFile(safe);",
            "    },",
            "  },",
            "  {",
            "    name: 'web_fetch',",
            "    execute(url: string) {",
            "      return runWebAccess(url);",
            "    },",
            "  },",
            "  {",
            "    name: 'unsafe_read',",
            "    execute(path: string) {",
            "      return fs.readFile(path);",
            "    },",
            "  },",
            "  {",
            "    name: 'unlisted_web',",
            "    execute(url: string) {",
            "      return fetch(url);",
            "    },",
            "  },",
            "];",
        ]) + "\n",
        encoding="utf-8",
    )

    all_files = ["src/tools/guards.ts", "src/tools/effects.ts", "src/tools/registry.ts"]
    findings = sgg.evaluate_sec007(str(tmp_path), all_files, {})

    issues = {(f.symbol, f.metadata.get("issue")) for f in findings}
    assert all(f.rule_id == "SEC007" and f.severity == "error" for f in findings)
    assert ("unsafe_read", "missing-boundary-wrapper") in issues
    assert ("unlisted_web", "missing-effect") in issues
    assert ("unlisted_web", "missing-boundary-wrapper") in issues
    assert all(f.symbol not in ("read_file", "web_fetch") for f in findings)


def test_sec007_zero_false_positives_on_ordinary_repo(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "app.ts").write_text(
        "export const item = { name: 'demo', execute() { return 42; } };\n",
        encoding="utf-8",
    )
    findings = sgg.evaluate_sec007(str(tmp_path), ["src/app.ts"], {})
    assert findings == []


def test_sec007_explicit_config_enforces_required_wrapper(tmp_path: Path) -> None:
    (tmp_path / "src" / "agent").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "agent" / "tools.ts").write_text(
        "\n".join([
            "registerTool('search_docs', (q: string) => runSandboxed(q));",
            "registerTool('raw_shell', (cmd: string) => exec(cmd));",
        ]) + "\n",
        encoding="utf-8",
    )
    cfg = sgg.load_security_config({
        "security": {
            "agent_tool_guards": [
                {
                    "required_wrappers": ["runSandboxed"],
                    "handler_paths": ["src/agent/"],
                }
            ]
        }
    })
    findings = sgg.evaluate_sec007(str(tmp_path), ["src/agent/tools.ts"], {}, config=cfg)
    assert len(findings) == 1
    assert findings[0].symbol == "raw_shell"
    assert findings[0].rule_id == "SEC007"


# ---------------------------------------------------------------------------
# SURF005: Cross-Service .strict() Zod Wire Drift
# ---------------------------------------------------------------------------

def test_surf005_flags_new_producer_field_against_strict_zod_consumer(tmp_path: Path) -> None:
    prod_before = "\n".join([
        "export interface TaskCreatedEvent {",
        "  taskId: string;",
        "  title: string;",
        "}",
    ]) + "\n"
    prod_after = "\n".join([
        "export interface TaskCreatedEvent {",
        "  taskId: string;",
        "  title: string;",
        "  priority: string;",
        "}",
    ]) + "\n"

    prod_path = tmp_path / "services" / "producer" / "src" / "events.ts"
    prod_path.parent.mkdir(parents=True, exist_ok=True)
    prod_path.write_text(prod_after, encoding="utf-8")

    cons_strict = tmp_path / "services" / "consumer" / "src" / "handler.ts"
    cons_strict.parent.mkdir(parents=True, exist_ok=True)
    cons_strict.write_text(
        "\n".join([
            "import { z } from 'zod';",
            "export const TaskCreatedSchema = z.object({",
            "  taskId: z.string(),",
            "  title: z.string(),",
            "}).strict();",
        ]) + "\n",
        encoding="utf-8",
    )

    cons_loose = tmp_path / "services" / "analytics" / "src" / "handler.ts"
    cons_loose.parent.mkdir(parents=True, exist_ok=True)
    cons_loose.write_text(
        "\n".join([
            "import { z } from 'zod';",
            "export const TaskCreatedSchema = z.object({",
            "  taskId: z.string(),",
            "  title: z.string(),",
            "});",
        ]) + "\n",
        encoding="utf-8",
    )

    diff = _FakeDiff(
        diff_ref="HEAD",
        changed_files=("services/producer/src/events.ts",),
        added_files=frozenset(),
        deleted_files=frozenset(),
        added_lines={"services/producer/src/events.ts": {4: "  priority: string;"}},
        removed_lines={},
    )
    all_files = [
        "services/producer/src/events.ts",
        "services/consumer/src/handler.ts",
        "services/analytics/src/handler.ts",
    ]
    before_map = {"services/producer/src/events.ts": prod_before}

    findings = sgg.evaluate_surf005(
        str(tmp_path),
        diff,
        all_files,
        {},
        get_before_text=lambda p: before_map.get(p),
    )
    assert len(findings) == 1
    f = findings[0]
    assert f.rule_id == "SURF005"
    assert f.family == "surfaces"
    assert f.severity == "warning"
    assert f.file == "services/producer/src/events.ts"
    assert f.line == 4
    assert f.symbol == "TaskCreatedEvent.priority"
    assert "deploy consumer before producer to avoid .strict() validation rejection on new field 'priority'" in f.hint
    assert f.metadata["consumer_file"] == "services/consumer/src/handler.ts"


def test_surf005_skips_when_consumer_already_had_field_before_diff(tmp_path: Path) -> None:
    prod_before = "export interface OrderEvent {\n  orderId: string;\n}\n"
    prod_after = "export interface OrderEvent {\n  orderId: string;\n  currency: string;\n}\n"

    prod_path = tmp_path / "services" / "billing" / "events.ts"
    prod_path.parent.mkdir(parents=True, exist_ok=True)
    prod_path.write_text(prod_after, encoding="utf-8")

    cons_path = tmp_path / "services" / "worker" / "consumer.ts"
    cons_path.parent.mkdir(parents=True, exist_ok=True)
    cons_path.write_text(
        "const OrderEventSchema = z.object({\n  orderId: z.string(),\n  currency: z.string().optional(),\n}).strict();\n",
        encoding="utf-8",
    )

    diff = _FakeDiff(
        diff_ref="HEAD",
        changed_files=("services/billing/events.ts",),
        added_files=frozenset(),
        deleted_files=frozenset(),
        added_lines={"services/billing/events.ts": {3: "  currency: string;"}},
        removed_lines={},
    )
    findings = sgg.evaluate_surf005(
        str(tmp_path),
        diff,
        ["services/billing/events.ts", "services/worker/consumer.ts"],
        {},
        get_before_text=lambda p: prod_before if p == "services/billing/events.ts" else None,
    )
    assert findings == []


def test_sec004_does_not_bleed_public_decorator_to_following_route_and_enforces_hop_limit(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "notes.controller.ts").write_text(
        "\n".join([
            "@Controller('notes')",
            "export class NotesController {",
            "  @Public()",
            "  @Get('banner')",
            "  async getBanner() {",
            "    return this.h1.load();",
            "  }",
            "  @Get(':id')",
            "  async getNote(id: string) {",
            "    return this.h1.load(id);",
            "  }",
            "}",
        ]) + "\n",
        encoding="utf-8",
    )
    for idx in range(1, 5):
        (tmp_path / "src" / f"h{idx}.ts").write_text(
            f"export class H{idx} {{ load(id?: string) {{ return id; }} }}\n",
            encoding="utf-8",
        )
    (tmp_path / "src" / "deep.repo.ts").write_text(
        "export class DeepRepo { find(id: string) { return prisma.note.findUnique({ where: { id } }); } }\n",
        encoding="utf-8",
    )
    inv = _surfaces.SurfaceInventory(
        backend_api=(
            _surfaces.BackendRoute("GET", "/notes/banner", "/notes/banner", "src/notes.controller.ts", 4, "nestjs"),
            _surfaces.BackendRoute("GET", "/notes/{param}", "/notes/:id", "src/notes.controller.ts", 8, "nestjs"),
        ),
        data_access=(
            _surfaces.DataAccessEntry("orm-query", "note", "prisma.note.findUnique", "src/deep.repo.ts", 1, "query", "prisma-query"),
        ),
    )
    # 3 hops -> flagged
    fwd_3 = {
        "src/notes.controller.ts": ["src/h1.ts"],
        "src/h1.ts": ["src/h2.ts"],
        "src/h2.ts": ["src/deep.repo.ts"],
    }
    res_3 = sgg.evaluate_sec004(str(tmp_path), inv, fwd_3, scoped_files={"src/notes.controller.ts"})
    assert len(res_3) == 1
    assert res_3[0].symbol == "GET /notes/{param}"
    assert res_3[0].metadata["hop_depth"] == 3

    # 4 hops (> 3) -> not flagged
    fwd_4 = {
        "src/notes.controller.ts": ["src/h1.ts"],
        "src/h1.ts": ["src/h2.ts"],
        "src/h2.ts": ["src/h3.ts"],
        "src/h3.ts": ["src/deep.repo.ts"],
    }
    res_4 = sgg.evaluate_sec004(str(tmp_path), inv, fwd_4, scoped_files={"src/notes.controller.ts"})
    assert res_4 == []


def test_surf005_cross_service_same_pr_update_still_warns_deploy_order(tmp_path: Path) -> None:
    prod_before = "export interface JobEvent {\n  jobId: string;\n}\n"
    prod_after = "export interface JobEvent {\n  jobId: string;\n  traceId: string;\n}\n"
    cons_before = "export const JobEventSchema = z.object({\n  jobId: z.string(),\n}).strict();\n"
    cons_after = "export const JobEventSchema = z.object({\n  jobId: z.string(),\n  traceId: z.string().optional(),\n}).strict();\n"

    prod_p = tmp_path / "services" / "scheduler" / "events.ts"
    cons_p = tmp_path / "services" / "runner" / "consumer.ts"
    prod_p.parent.mkdir(parents=True, exist_ok=True)
    cons_p.parent.mkdir(parents=True, exist_ok=True)
    prod_p.write_text(prod_after, encoding="utf-8")
    cons_p.write_text(cons_after, encoding="utf-8")

    diff = _FakeDiff(
        diff_ref="HEAD",
        changed_files=("services/scheduler/events.ts", "services/runner/consumer.ts"),
        added_files=frozenset(),
        deleted_files=frozenset(),
        added_lines={
            "services/scheduler/events.ts": {3: "  traceId: string;"},
            "services/runner/consumer.ts": {3: "  traceId: z.string().optional(),"},
        },
        removed_lines={},
    )
    before_map = {
        "services/scheduler/events.ts": prod_before,
        "services/runner/consumer.ts": cons_before,
    }
    findings = sgg.evaluate_surf005(
        str(tmp_path),
        diff,
        ["services/scheduler/events.ts", "services/runner/consumer.ts"],
        {},
        get_before_text=lambda p: before_map.get(p),
    )
    assert len(findings) == 1
    assert findings[0].rule_id == "SURF005"
    assert findings[0].metadata["consumer_updated_in_diff"] is True
    assert findings[0].metadata["cross_service"] is True
    assert "deploy consumer before producer" in findings[0].hint


# ---------------------------------------------------------------------------
# QA #171 regressions: dot-dirs, decorated SEC004, Map SEC007, Result SEC005
# ---------------------------------------------------------------------------

def test_qa171_norm_rel_preserves_leading_dot_directories() -> None:
    assert sgg._norm_rel(".k8s/overlays/prod-ru/kustomization.yaml") == ".k8s/overlays/prod-ru/kustomization.yaml"
    assert sgg._norm_rel("./.k8s/overlays/dev/netpol.yaml") == ".k8s/overlays/dev/netpol.yaml"
    assert sgg._norm_rel("././.github/workflows/ci.yml") == ".github/workflows/ci.yml"
    assert sgg._norm_rel("/.wingbox/config.yaml") == ".wingbox/config.yaml"


def test_qa171_sec004_skips_decorator_braces_and_reads_full_handler_body(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "stat.controller.ts").write_text(
        "\n".join([
            "@Controller('stats')",
            "export class StatController {",
            "  @Get('scoped/:id')",
            "  @ApiOperation({ summary: 'Get scoped stat' })",
            "  @ApiResponse({ status: 200, description: 'OK' })",
            "  async getScoped(@Param('id') id: string, workspaceId: string): Promise<{ ok: boolean }> {",
            "    return this.statService.load(id, workspaceId);",
            "  }",
            "",
            "  @Get('unscoped/:id')",
            "  @ApiOperation({ summary: 'Get unscoped stat' })",
            "  async getUnscoped(@Param('id') id: string): Promise<{ ok: boolean }> {",
            "    const result = await this.statService.load(id);",
            "    return { ok: Boolean(result) };",
            "  }",
            "}",
        ]) + "\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "stat.service.ts").write_text(
        "export class StatService { load(id: string) { return prisma.stat.findUnique({ where: { id } }); } }\n",
        encoding="utf-8",
    )
    inv = _surfaces.SurfaceInventory(
        backend_api=(
            _surfaces.BackendRoute("GET", "/stats/scoped/{param}", "/stats/scoped/:id", "src/stat.controller.ts", 3, "nestjs"),
            _surfaces.BackendRoute("GET", "/stats/unscoped/{param}", "/stats/unscoped/:id", "src/stat.controller.ts", 10, "nestjs"),
        ),
        data_access=(
            _surfaces.DataAccessEntry("orm-query", "stat", "prisma.stat.findUnique", "src/stat.service.ts", 1, "query", "prisma-query"),
        ),
    )
    fwd_adj = {"src/stat.controller.ts": ["src/stat.service.ts"]}
    findings = sgg.evaluate_sec004(str(tmp_path), inv, fwd_adj, scoped_files={"src/stat.controller.ts"})
    assert len(findings) == 1
    assert findings[0].symbol == "GET /stats/unscoped/{param}"
    assert findings[0].line == 10
    assert findings[0].end_line == 15


def test_qa171_sec007_parses_new_map_and_spread_declare_effects(tmp_path: Path) -> None:
    (tmp_path / "src" / "tools").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "tools" / "effects.ts").write_text(
        "\n".join([
            "export const BUILT_IN_TOOL_EFFECTS: ReadonlyMap<string, string> = new Map([",
            "  ..._declare('READ', ['web__fetch', 'drive__read']),",
            "  ['custom__tool', 'WRITE'],",
            "]);",
        ]) + "\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "tools" / "registry.ts").write_text(
        "\n".join([
            "export const TOOLS = [",
            "  { name: 'web__fetch', execute(u: string) { return runWebAccess(u); } },",
            "  { name: 'custom__tool', execute() { return 1; } },",
            "  { name: 'unlisted__tool', execute() { return 2; } },",
            "];",
        ]) + "\n",
        encoding="utf-8",
    )
    all_files = ["src/tools/effects.ts", "src/tools/registry.ts"]
    findings = sgg.evaluate_sec007(str(tmp_path), all_files, {})
    assert len(findings) == 1
    assert findings[0].symbol == "unlisted__tool"
    assert findings[0].metadata["issue"] == "missing-effect"


def test_qa171_sec005_skips_internal_result_objects_in_non_http_services(tmp_path: Path) -> None:
    (tmp_path / "src" / "billing").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "billing" / "usage-guard.ts").write_text(
        "\n".join([
            "export async function checkUsage() {",
            "  try {",
            "    await fetchQuota();",
            "  } catch (e) {",
            "    return { success: false, reason: 'failed', message: e.message };",
            "  }",
            "}",
        ]) + "\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "clients").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "clients" / "pdf-client.ts").write_text(
        "\n".join([
            "export async function renderPdf() {",
            "  try {",
            "    const resp = await fetch('http://pdf:8080');",
            "    const txt = await resp.text();",
            "    return { ok: false, error: txt };",
            "  } catch (err) {",
            "    return { ok: false, error: err.message };",
            "  }",
            "}",
        ]) + "\n",
        encoding="utf-8",
    )
    findings = sgg.evaluate_sec005(
        str(tmp_path),
        ["src/billing/usage-guard.ts", "src/clients/pdf-client.ts"],
    )
    assert findings == []


def test_qa175_sec007_ignores_python_comments_and_docstrings(tmp_path: Path) -> None:
    py_file = tmp_path / "scripts" / "tool_checker.py"
    py_file.parent.mkdir(parents=True, exist_ok=True)
    py_file.write_text(
        "\n".join([
            '"""Example docstring:',
            'BUILT_IN_TOOL_EFFECTS = {"demo": "READ"}',
            'registerTool("demo", handler)',
            '"""',
            "# Form 1: BUILT_IN_TOOL_EFFECTS = { tool_name: 'effect' }",
            '# Pattern 1: registerTool("name", handler)',
            '# Pattern 2: registerTool({ name: "foo", execute() {} })',
            "def noop() -> None:",
            "    pass",
        ]) + "\n",
        encoding="utf-8",
    )
    findings = sgg.evaluate_sec007(str(tmp_path), ["scripts/tool_checker.py"], {})
    assert findings == []



