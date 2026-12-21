"""`wingbox audit PATH --out DIR`: the offline, read-only Executive Audit Report.

Each test runs the command in a subprocess on a small invented repository; nothing of the audited folder may
change (content, modification time, new files, the Git directory included).
"""
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from wingbox import audit_collect, audit_report  # noqa: E402

FILES = {
    "shop/__init__.py": "",
    "shop/pricing.py": "class Pricer:\n    def total(self, items):\n        return sum(items)\n",
    "shop/cart.py": "from shop.pricing import Pricer\n\n\ndef pay(items):\n    return Pricer().total(items)\n",
    "shop/tax.py": "def vat(amount):\n    return amount * 0.2\n",
    "tests/__init__.py": "",
    "tests/test_cart.py": "from shop.cart import pay\n\n\ndef test_pay():\n    assert pay([1, 2]) == 3\n",
    "tests/test_tax.py": "from shop.tax import vat\n\n\ndef test_vat():\n    assert vat(10) == 2\n",
}
EXTERNAL = re.compile(r"""(?:src|href|action)\s*=\s*["']\s*(?:https?:)?//|url\(\s*["']?\s*(?:https?:)?//|@import""", re.I)


def tree_state(folder: Path) -> dict:
    """Every path below folder (the Git directory included) with its size and modification time."""
    found = {}
    for path in sorted(folder.rglob("*")):
        status = path.lstat()
        found[str(path.relative_to(folder))] = (stat.S_IFMT(status.st_mode), status.st_size, status.st_mtime_ns)
    return found


class AuditCommandTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(os.path.realpath(tmp.name))
        self.project, self.out, self.home, self.temp = (self.base / name for name in ("project", "out", "home", "tmp"))
        for folder in (self.project, self.home, self.temp):
            folder.mkdir()
        self.environment = dict(
            os.environ, HOME=str(self.home), USERPROFILE=str(self.home), TMPDIR=str(self.temp), NO_COLOR="1",
            PYTHONDONTWRITEBYTECODE="1", GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.com",
            GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.com",
            PYTHONPATH=os.pathsep.join(filter(None, (str(REPO / "src"), os.environ.get("PYTHONPATH", "")))),
        )

    def write_project(self, history: bool = True) -> None:
        for name, text in FILES.items():
            (self.project / name).parent.mkdir(parents=True, exist_ok=True)
            (self.project / name).write_text(text, encoding="utf-8")
        if not history:
            return
        self.git("init", "-q", "-b", "main")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "initial shop")
        for number in range(3):
            (self.project / "shop" / "pricing.py").write_text(FILES["shop/pricing.py"] + f"\n# change {number}\n", encoding="utf-8")
            self.git("commit", "-q", "-am", f"tune pricing {number}")
        (self.project / "shop" / "tax.py").write_text(FILES["shop/tax.py"] + "\n# rate\n", encoding="utf-8")
        self.git("commit", "-q", "-am", "tax note")

    def git(self, *args: str) -> None:
        # Do not leave a background Git process changing lock files during the read-only check.
        subprocess.run(["git", "-c", "maintenance.auto=false", *args], cwd=self.project, env=self.environment, check=True, capture_output=True, text=True)

    def audit(self, *args: str, project: Path = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "wingbox.cli", "audit", str(project or self.project), "--out", str(self.out), *args],
            cwd=self.base, env=self.environment, capture_output=True, text=True, encoding="utf-8", timeout=900,
        )

    def test_it_writes_the_four_files_and_leaves_the_project_untouched(self) -> None:
        """/* REQ-CLI-052: `wingbox audit PATH --out DIR` writes index.html, map.html, gate.json and audit-summary.json into DIR, and not one file, folder, size or modification time of PATH (its .git folder included) changes; no work folder remains in DIR. */"""
        self.write_project()
        before = tree_state(self.project)
        done = self.audit("--no-types")
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertEqual(before, tree_state(self.project))
        self.assertEqual(["audit-summary.json", "gate.json", "index.html", "map.html"], sorted(p.name for p in self.out.iterdir()))
        self.assertEqual("wingbox-audit/1", json.loads((self.out / "audit-summary.json").read_text(encoding="utf-8"))["schema"])
        self.assertIn(json.loads((self.out / "gate.json").read_text(encoding="utf-8"))["status"], ("pass", "warn", "fail"))

    def test_the_project_may_be_read_only(self) -> None:
        """/* REQ-CLI-053: the audit works on a project whose folders and files have no write permission, as under `docker run -v /repo:/repo:ro`. */"""
        self.write_project()
        paths = sorted(self.project.rglob("*"), key=lambda p: len(p.parts), reverse=True)
        try:
            for path in paths:
                path.chmod(path.stat().st_mode & ~0o222)
            self.project.chmod(self.project.stat().st_mode & ~0o222)
            before = tree_state(self.project)
            done = self.audit("--no-types")
            self.assertEqual(0, done.returncode, done.stderr)
            self.assertEqual(before, tree_state(self.project))
        finally:
            for path in [self.project, *self.project.rglob("*")]:
                if not path.is_symlink():
                    path.chmod(path.stat().st_mode | 0o700)

    def test_git_reads_the_borrowed_object_path_with_windows_text_defaults(self) -> None:
        """/* REQ-CLI-070: the audit snapshot keeps Git history when text files default to CRLF. */"""
        self.write_project()
        work = self.base / "copy"

        def windows_open(path, mode, **kwargs):
            if "b" not in mode:
                kwargs.setdefault("newline", "\r\n")
            return open(path, mode, **kwargs)

        with patch.object(audit_collect, "open", windows_open, create=True):
            snapshot = audit_collect.take_snapshot(str(self.project), str(work), self.environment)
        self.assertNotIn(b"\r", (work / ".git/objects/info/alternates").read_bytes())
        self.assertEqual(3, len(audit_collect.read_commits(snapshot, 3, self.environment)))

    def test_the_report_is_self_contained_and_covers_every_family(self) -> None:
        """/* REQ-CLI-054: index.html loads no external resource, embeds `map.html?theme=auto&embed=1` in a frame, and lists every gate family including `types` and PERF, the top blast radius, the hot spots with coverage gaps and the CI saving; the gate summary of audit-summary.json agrees with gate.json. */"""
        self.write_project()
        done = self.audit()
        self.assertEqual(0, done.returncode, done.stderr)
        page = (self.out / "index.html").read_text(encoding="utf-8")
        self.assertIsNone(EXTERNAL.search(page), EXTERNAL.search(page))
        self.assertNotIn("<script", page.lower())
        self.assertIn('src="map.html?theme=auto&amp;embed=1"', page)
        for family in ("arch", "surfaces", "coverage", "wiring", "risk", "test-integrity", "security", "infra", "quality", "types", "PERF"):
            self.assertIn(f"<code>{family}</code>", page, family)
        for heading in ("Top 10 blast radius", "Hot spots and coverage gaps", "Estimated CI saving", "Architecture map"):
            self.assertIn(heading, page)
        summary = json.loads((self.out / "audit-summary.json").read_text(encoding="utf-8"))
        gate = json.loads((self.out / "gate.json").read_text(encoding="utf-8"))
        self.assertIn("types", gate["checks_run"])
        self.assertEqual(len(gate["findings"]), summary["gate"]["total_findings"])
        self.assertEqual(["PERF001", "PERF002"], sorted(summary["gate"]["perf"]))
        self.assertTrue(summary["blast_radius"])
        self.assertEqual("shop/pricing.py", summary["hot_spots"]["items"][0]["file"])
        self.assertEqual({"audited_folder_written": False, "network_used": False}, summary["guarantees"])

    def test_the_ci_saving_comes_from_the_affected_tests_of_recent_commits(self) -> None:
        """/* REQ-CLI-055: the CI estimate selects the affected test files of the recent commits that change source files, reports their share of all test files, and with `--ci-minutes M` the saved minutes per run. */"""
        self.write_project()
        done = self.audit("--no-types", "--ci-minutes", "20", "--commits", "3")
        self.assertEqual(0, done.returncode, done.stderr)
        saving = json.loads((self.out / "audit-summary.json").read_text(encoding="utf-8"))["ci_savings"]
        self.assertEqual(3, saving["total_tests"])   # tests/__init__.py is a test module too
        self.assertEqual(3, saving["commits_sampled"])
        self.assertAlmostEqual(1.0, saving["mean_selected_share"] + saving["mean_saved_share"], places=3)
        self.assertGreater(saving["mean_saved_share"], 0.0)
        self.assertAlmostEqual(20 * saving["mean_saved_share"], saving["saved_minutes_per_run"], places=1)

    def test_a_folder_without_history_still_gets_a_report(self) -> None:
        """/* REQ-CLI-056: a folder that is not a Git repository gets the report; hot spots and the CI estimate are empty and the notes of the page say why. */"""
        self.write_project(history=False)
        done = self.audit("--no-types")
        self.assertEqual(0, done.returncode, done.stderr)
        summary = json.loads((self.out / "audit-summary.json").read_text(encoding="utf-8"))
        self.assertEqual([], summary["hot_spots"]["items"])
        self.assertEqual(0, summary["ci_savings"]["commits_sampled"])
        self.assertIn("no git history", (self.out / "index.html").read_text(encoding="utf-8"))

    def test_bad_arguments_stop_the_command_before_anything_is_written(self) -> None:
        """/* REQ-CLI-057: `--out` is required, must not lie inside PATH, and unknown options or non-numeric values exit with status 2; an empty folder exits with status 3; no file is written into PATH. */"""
        self.write_project()
        before = tree_state(self.project)
        run = lambda *args: subprocess.run(  # noqa: E731
            [sys.executable, "-m", "wingbox.cli", "audit", *args], cwd=self.base, env=self.environment,
            capture_output=True, text=True, encoding="utf-8", timeout=120,
        )
        self.assertEqual(2, run(str(self.project)).returncode)
        inside = run(str(self.project), "--out", str(self.project / "report"))
        self.assertEqual(2, inside.returncode)
        self.assertIn("lies inside", inside.stderr)
        self.assertEqual(2, run(str(self.project), "--out", str(self.out), "--bogus").returncode)
        self.assertEqual(2, run(str(self.project), "--out", str(self.out), "--commits", "many").returncode)
        self.assertEqual(2, run(str(self.base / "missing"), "--out", str(self.out)).returncode)
        empty = self.base / "empty"
        empty.mkdir()
        self.assertEqual(3, run(str(empty), "--out", str(self.out)).returncode)
        self.assertEqual(before, tree_state(self.project))
        self.assertEqual([], [p.name for p in self.out.iterdir()] if self.out.exists() else [])

    def test_text_from_a_repository_is_escaped_in_the_page(self) -> None:
        """/* REQ-CLI-058: file names and commit subjects reach index.html escaped: markup in them is text, not elements. */"""
        summary = {
            "schema": "wingbox-audit/1", "wingbox_version": "0", "generated": "now", "project": "<b>p</b>", "revision": "abc",
            "graph": {"modules": 1, "test_modules": 0, "languages": [["py", 1]]},
            "gate": {}, "blast_radius": [{"file": "<script>x</script>.py", "layer": "ui", "direct": 1, "within_two_hops": 2,
                                          "total_dependents": 2, "dependent_tests": 0}],
            "hot_spots": {}, "ci_savings": {"commits_sampled": 1, "total_tests": 4, "mean_selected_tests": 1.0,
                                           "mean_selected_share": 0.25, "mean_saved_share": 0.75, "assumption": "a",
                                           "ci_minutes_full_suite": None, "saved_minutes_per_run": None,
                                           "rows": [{"commit": "c", "subject": "<img src=x onerror=y>", "changed_files": 1,
                                                     "selected_tests": 1, "selected_share": 0.25}]},
            "errors": ["<i>note</i>"],
        }
        page = audit_report.render_index(summary)
        for raw in ("<script>x", "<img src=x", "<b>p</b>", "<i>note"):
            self.assertNotIn(raw, page)
        self.assertIn("&lt;script&gt;x&lt;/script&gt;.py", page)

    def test_remote_name_priority_queue_and_map_title(self) -> None:
        """/* REQ-CLI-059: `wingbox audit` labels both index.html and map.html with `--name` or the `owner/repo` extracted from the Git remote (never leaking URL credentials), includes `priority_queue` and `rule_titles` in audit-summary.json, and renders actionable next commands in index.html. */"""
        self.write_project()
        self.git("remote", "add", "origin", "https://user:secret-token@example.invalid/acme/billing-core.git")
        done = self.audit("--no-types", "--ci-minutes", "20")
        self.assertEqual(0, done.returncode, done.stderr)
        summary = json.loads((self.out / "audit-summary.json").read_text(encoding="utf-8"))
        self.assertEqual("acme/billing-core", summary["project"])
        self.assertTrue(summary["priority_queue"])
        self.assertIn("wingbox impact ", summary["priority_queue"][0]["command"])
        self.assertNotIn("secret-token", (self.out / "index.html").read_text(encoding="utf-8"))
        self.assertIn("acme/billing-core", (self.out / "index.html").read_text(encoding="utf-8"))
        self.assertIn("acme/billing-core", (self.out / "map.html").read_text(encoding="utf-8"))
        self.assertIn("Start here: highest-risk files", (self.out / "index.html").read_text(encoding="utf-8"))
        self.assertIn("Run deeper checks locally", (self.out / "index.html").read_text(encoding="utf-8"))
        done_named = self.audit("--no-types", "--name", "custom/svc")
        self.assertEqual(0, done_named.returncode, done_named.stderr)
        self.assertEqual("custom/svc", json.loads((self.out / "audit-summary.json").read_text(encoding="utf-8"))["project"])


if __name__ == "__main__":
    unittest.main()
