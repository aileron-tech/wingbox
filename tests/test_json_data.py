"""Public graph and gate behavior for JSON consumers."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class JsonDataTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        files = {
            "data.json": '{"users":[{"name":"PRIVATE_VALUE","age":3}],"account":{"active":true}}',
            "unrelated.json": '{"irrelevant":123}',
            "shop.ts": "import config from './data.json';\nconsole.log(config.users[0].name);\nconsole.log(config.users[0].nmae);\nconsole.log(config.account.active.bad);\n",
            "read.js": "const cfg = require('./data.json');\nconsole.log(cfg['account'].actve);\n",
            "fs.js": "const cfg = JSON.parse(fs.readFileSync('./data.json', 'utf8'));\nconsole.log(cfg.account.missing);\n",
            "app.py": "import json\nconfig = json.load(open('data.json'))\nprint(config['account']['active'])\nprint(config['users'][0]['missing'])\n",
            "dynamic.py": "import json\nx = json.load(open(path))\nprint(x['no'])\n",
        }
        for name, data in files.items():
            (self.root / name).write_text(data, encoding="utf-8")
        self.cli("build", ".")

    def cli(self, *args):
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"), WINGBOX_JOBS="1")
        proc = subprocess.run([sys.executable, "-m", "wingbox", *args], env=env, cwd=self.root,
                              capture_output=True, text=True, timeout=90)
        self.assertEqual(0, proc.returncode, proc.stderr[-1300:])
        return proc.stdout

    def test_consumers(self):
        """/* REQ-JSON-001: follow local JSON imports and loads without indexing arbitrary data or values. */"""
        raw = self.cli("impact", "data.json", "--json")
        item = json.loads(raw)["impact"][0]
        self.assertEqual({"app.py", "shop.ts", "read.js", "fs.js"}, {r["file"] for r in item["rows"]})
        graph = (self.root / ".wingbox/index.sexp").read_text(encoding="utf-8")
        self.assertNotIn("unrelated.json", graph)
        self.assertNotIn("PRIVATE_VALUE", raw + graph)

    def test_fields(self):
        """/* REQ-JSON-002: check field paths and scalar dereferences at their use sites, including a JSON-only change. */"""
        def issues(*files):
            raw = self.cli("gate", *files, "--checks", "quality", "--json")
            self.assertNotIn("PRIVATE_VALUE", raw)
            return {(f["file"], f["line"]) for f in json.loads(raw)["findings"]
                    if f["severity"] == "warning" and f["rule_id"] == "JSON001"}
        expected = {("shop.ts", 3), ("shop.ts", 4), ("read.js", 2), ("app.py", 4), ("fs.js", 2)}
        self.assertEqual(expected, issues())
        self.assertEqual(expected, issues("data.json"))
        (self.root / "data.json").write_text('{"users":[],"account":{"active":{"bad":1},"actve":true,"missing":0}}')
        self.assertEqual(set(), issues("data.json"))

    def test_scopes_and_arrays(self):
        """/* REQ-JSON-003: preserve valid methods and local shadows and skip dynamic or heterogeneous elements. */"""
        (self.root / "other.json").write_text('{"users":[{"name":"a"},{"id":1}],"name":"test","contacts":[]}\n')
        (self.root / "other.ts").write_text(
            "import profile from './other.json';\n"
            "const ids = profile.users.map(user => user.id);\n"
            "profile.users[0].unknown;\nprofile.contacts[index].unknown;\n"
            "profile.name.toUpperCase();\n"
            "function read(profile) { return profile.notTheSame; }\n"
            "profile.wrong;\n"
        )
        (self.root / "unrelated.py").write_text(
            "import json\nwith open('other.json') as f:\n    profile = json.load(f)\n"
            "def read(profile):\n    return profile['notTheSame']\n"
            "print(profile['wrong'])\n"
        )
        self.cli("build", ".")
        doc = json.loads(self.cli("gate", "other.json", "--checks", "quality", "--json"))
        self.assertEqual({("other.ts", 7), ("unrelated.py", 6)},
                         {(f["file"], f["line"]) for f in doc["findings"] if f["rule_id"] == "JSON001"})

    def test_watch_json(self):
        """/* REQ-JSON-004: changing only JSON refreshes warnings for its consumers in watch mode. */"""
        import threading
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"), WINGBOX_JOBS="1")
        command = [sys.executable, "-m", "wingbox", "gate", "--watch", "--checks", "quality",
                   "--interval", "200", "--format", "ndjson", "--max-events", "2"]
        with subprocess.Popen(command, env=env, cwd=self.root, text=True, stdout=subprocess.PIPE) as proc:
            timer = threading.Timer(90, proc.kill)
            timer.start()
            try:
                def warnings():
                    event = json.loads(proc.stdout.readline())
                    return [f["file"] for f in event["result"]["findings"] if f["rule_id"] == "JSON001"]
                self.assertIn("app.py", warnings())
                (self.root / "data.json").write_text('{"users":[],"account":{"active":{"bad":1},"actve":true,"missing":0}}')
                self.assertEqual([], warnings())
                self.assertEqual(0, proc.wait(timeout=10))
            finally:
                timer.cancel()
                if proc.poll() is None:
                    proc.kill()

    def test_graph_refresh(self):
        """/* REQ-JSON-005: editing a load changes its dependency and removes unused JSON on a warm build. */"""
        app = self.root / "app.py"
        self.cli("build", ".")
        app.write_text('import json\nfrom pathlib import Path\nconfig = json.loads(Path("unrelated.json").read_text())\nprint(config["irrelevant"])\n')
        consumers = json.loads(self.cli("impact", "unrelated.json", "--json"))["impact"][0]
        self.assertEqual(["app.py"], [r["file"] for r in consumers["rows"]])
        app.write_text("print('done')\n")
        self.cli("build", ".")
        self.assertNotIn("unrelated.json", (self.root / ".wingbox/index.sexp").read_text(encoding="utf-8"))

    def test_local_alias(self):
        """/* REQ-JSON-006: validate nested aliases in JS and Python without confusing function parameters. */"""
        (self.root / "detail.js").write_text(
            "const data = require('./data.json');\nconst first = data.users[0];\n"
            "function label(first) { return first.text; }\nconsole.log(first.name, first.naem);\n"
        )
        (self.root / "detail.py").write_text(
            "import json\ndata = json.load(open('data.json'))\nuser = data['users'][0]\n"
            "print(user['name'], user['naem'])\n"
        )
        self.cli("build", ".")
        doc = json.loads(self.cli("gate", "detail.js", "detail.py", "--checks", "quality", "--json"))
        self.assertEqual([("detail.js", 4), ("detail.py", 4)],
                         sorted((f["file"], f["line"]) for f in doc["findings"] if f["rule_id"] == "JSON001"))
