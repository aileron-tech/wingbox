"""Operations files go through the public builder, queries, surfaces and gate."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
FILES = {
    "lib.sh": "run_task() { echo ok; }\n",
    "boot.sh": "#!/bin/sh\n. ./lib.sh\nrun_task\n",
    "lib.psm1": "function Start-Task { Write-Output ok }\n",
    "deploy.ps1": "Import-Module \"$PSScriptRoot/lib.psm1\"\nStart-Task\n",
    "Dockerfile": "FROM python:latest AS build\nCOPY boot.sh /bin/boot\nFROM build\nUSER root\n",
    "compose.yaml": "services:\n  web:\n    build: .\n    depends_on: [cache]\n  cache:\n    image: redis:7\n",
    "db/schema.sql": "CREATE TABLE orders (id INT);\n",
    "db/get.sql": "SELECT * FROM orders WHERE id = 42;\n",
    "db/run.sql": "WHILE @n > 0\nBEGIN\n  SELECT id FROM orders WHERE id = @n;\n  SET @n = @n - 1;\nEND;\n",
    "read.py": "def read(db, ids):\n    for key in ids:\n        db.execute('SELECT id FROM orders WHERE id=?', (key,))\n",
    "bulk.py": "def read(db, ids):\n    db.executemany('INSERT INTO orders VALUES (?)', ids)\n    for key in ids:\n        print('db.execute()')\n",
    "k8s/kustomization.yaml": "resources:\n- pod.yaml\n",
    "k8s/pod.yaml": "apiVersion: v1\nkind: Pod\nmetadata: {name: web}\nspec:\n  containers:\n  - name: app\n    image: web:2\n    envFrom:\n    - configMapRef: {name: app-settings}\n",
    "k8s/conf.yaml": "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: app-settings}\ndata: {token: NEVER_EXPORT_ME}\n",
    "chart/Chart.yaml": "apiVersion: v2\nname: shop\nversion: 1.0.0\n",
    "chart/values.yaml": "image: registry/web\n",
    "chart/templates/pod.yaml": "apiVersion: v1\nkind: Pod\nmetadata:\n  name: {{ .Release.Name }}\nspec:\n  containers:\n  - image: {{ .Values.image }}\n",
    "iac/vpc.tf": 'resource "aws_vpc" "main" {}\n',
    "iac/subnet.tf": 'resource "aws_subnet" "a" {\n  vpc_id = aws_vpc.main.id\n}\n',
    "settings/values.yaml": "token: DO_NOT_INDEX\n",
    "settings/app.yaml": "services: {local: {image: sample}}\n",
    "config.yaml": "format: other\n",
}


class OperationsTest(unittest.TestCase):
    @classmethod
    def run_cli(cls, *args):
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src"), WINGBOX_JOBS="1")
        result = subprocess.run([sys.executable, "-m", "wingbox", *args], env=env, cwd=cls.root,
                                text=True, capture_output=True, timeout=120)
        if result.returncode:
            raise AssertionError((result.stderr + result.stdout)[:800])
        return result.stdout

    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name).resolve()
        for path, data in FILES.items():
            dest = cls.root / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(data, encoding="utf-8")
        cls.run_cli("build", ".")

    def test_graph(self):
        """/* REQ-OPS-001: literal script, SQL and infrastructure references lead to their consumers. */"""
        edges = {"lib.sh": "boot.sh", "lib.psm1": "deploy.ps1", "boot.sh": "Dockerfile",
                 "Dockerfile": "compose.yaml", "db/schema.sql": "db/get.sql",
                 "k8s/conf.yaml": "k8s/pod.yaml", "k8s/pod.yaml": "k8s/kustomization.yaml",
                 "chart/values.yaml": "chart/templates/pod.yaml", "iac/vpc.tf": "iac/subnet.tf"}
        snapshot = json.loads(self.run_cli("impact-audit", *edges, "--json"))
        trees = snapshot["projects"][0]["document"]["impact"]
        for tree in trees:
            with self.subTest(file=tree["file"]):
                self.assertIn(edges[tree["file"]], [r["file"] for r in tree["rows"] if r["depth"] == 1])
        self.assertNotIn("NEVER_EXPORT_ME", json.dumps(snapshot))

    def test_surfaces(self):
        """/* REQ-OPS-002: infrastructure has its own surface, SQL belongs to data access. */"""
        doc = json.loads(self.run_cli("surfaces", "--json"))
        infra = doc["surfaces"]["infra"]
        names = {r["file"] for r in infra}
        self.assertTrue({"Dockerfile", "compose.yaml", "k8s/pod.yaml", "chart/Chart.yaml", "iac/vpc.tf"} <= names, names)
        self.assertFalse({"config.yaml", "settings/app.yaml", "settings/values.yaml"} & names)
        self.assertFalse(any(f.endswith(".sql") for f in names))
        self.assertTrue(any(x["file"] == "db/get.sql" for x in doc["surfaces"]["dataAccess"]))
        self.assertTrue(any(r["name"] == "web" and "cache" in r["dependsOn"] for r in infra))
        self.assertNotIn("NEVER_EXPORT_ME", json.dumps(infra))
        page = (self.root / ".wingbox/map.html").read_text(encoding="utf-8")
        model = json.loads(page.split('id="wingbox-data" type="application/json">')[1].split("</script>")[0])
        self.assertIn("Infrastructure", page)
        resources = model["surfaces"]["infra"]
        self.assertEqual(len(resources), model["surfaces"]["summary"]["infraTotal"])
        self.assertEqual(2, len({r["label"] for r in resources if r["target"] == "web"}))
        labels = {r["id"]: r["target"] for r in resources}
        infra_links = [(labels[x["from"]], labels[x["to"]]) for x in model["surfaces"]["links"]
                       if x["kind"] == "infra"]
        self.assertIn(("web", "stage-3"), infra_links)
        self.assertNotIn(("web", "build"), infra_links)
        self.assertIn(("stage-3", "build"), infra_links)
        self.assertTrue(model["surfaces"]["data"])
        self.assertTrue(any(link["kind"] == "infra" for link in model["surfaces"]["links"]))

    def test_warnings(self):
        """/* REQ-OPS-003: flag per-item SQL and mutable Docker base images with locations, excluding bulk queries. */"""
        doc = json.loads(self.run_cli("gate", "--checks", "infra,quality", "--json"))
        warnings = {(f["rule_id"], f["file"], f["line"]) for f in doc["findings"] if f["severity"] == "warning"}
        self.assertIn(("PERF003", "read.py", 3), warnings)
        self.assertIn(("PERF003", "db/run.sql", 3), warnings)
        self.assertIn(("INFRA005", "Dockerfile", 1), warnings)
        self.assertFalse(any(f in ("bulk.py", "db/get.sql") for rule, f, _ in warnings if rule == "PERF003"))

    def test_query_candidates(self):
        """/* REQ-OPS-005: locate queries inside loops and ignore comments, strings and calls after loops. */"""
        from scripts.sql_checks import query_lines
        cases = [
            (".ts", 'for (let i=0; i<10; i++) {\n  await db.query("SELECT id FROM posts WHERE id=?", [i]);\n}', [2]),
            (".js", 'for (const item of rows) {\n  // db.findById(item)\n  log("db.findUnique()");\n}\ndb.query("SELECT 1");', []),
            (".go", 'for _, id := range ids {\n db.QueryRowContext(ctx, query, id)\n}', [2]),
            (".cs", 'foreach (var key in keys) {\n db.Users.FindAsync(key);\n}', [2]),
            (".sql", "BEGIN\nFOR r IN SELECT * FROM users LOOP\nSELECT * FROM orders;\nEND LOOP;\nSELECT 1;\nEND;", [3]),
            (".sql", "WHILE @n > 0 BEGIN\n-- SELECT * FROM t\nPRINT 'INSERT INTO t';\nEND;\nSELECT 1;", []),
        ]
        for ext, code, expected in cases:
            with self.subTest(ext=ext, code=code):
                self.assertEqual(expected, query_lines(ext, code))

    def test_watch(self):
        """/* REQ-OPS-006: watch removes and restores a Docker warning on incremental saves. */"""
        import threading
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src"), WINGBOX_JOBS="1")
        args = [sys.executable, "-m", "wingbox", "gate", "--watch", "--checks", "infra",
                "--interval", "200", "--format", "ndjson", "--max-events", "3"]
        with subprocess.Popen(args, cwd=self.root, env=env, text=True, stdout=subprocess.PIPE) as proc:
            timer = threading.Timer(90, proc.kill)
            timer.start()
            try:
                for mode, expected, edit in [("full", True, "FROM python:3.13\n"),
                                             ("incremental", False, FILES["Dockerfile"]),
                                             ("incremental", True, None)]:
                    event = json.loads(proc.stdout.readline())
                    self.assertEqual(mode, event["mode"])
                    warnings = [f["rule_id"] for f in event["result"]["findings"] if f["file"] == "Dockerfile"]
                    self.assertEqual(expected, "INFRA005" in warnings)
                    if edit:
                        (self.root / "Dockerfile").write_text(edit, encoding="utf-8")
                self.assertEqual(0, proc.wait(timeout=15))
            finally:
                timer.cancel()
                if proc.poll() is None:
                    proc.kill()
                (self.root / "Dockerfile").write_text(FILES["Dockerfile"], encoding="utf-8")
