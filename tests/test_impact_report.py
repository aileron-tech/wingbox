"""Offline impact trees for files in one or more local projects."""

import io
import json
import sys
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from wingbox import cli


def run(*args):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(list(args))
    return code, out.getvalue().strip(), err.getvalue()


def data(path):
    html = path.read_text(encoding="utf-8")
    return json.loads(html.split('<script id="snapshot" type="application/json">')[1].split("</script>")[0])


class ImpactReportTest(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(chdir(self.base))
        self.root = self.base / "one"
        self.output = self.root / ".wingbox/impact.html"
        self.build(self.root)

    def build(self, root):
        root.mkdir()
        (root / "price.py").write_text("tax = 3\n")
        (root / "cart.py").write_text("from price import tax\ntotal = 5 + tax\n")
        (root / "test_cart.py").write_text("from cart import total\nassert total == 8\n")
        code, _, err = run("build", str(root))
        self.assertEqual(code, 0, err)

    def test_graph(self):
        """/* REQ-CLI-060: impact-report embeds the full impact JSON and test paths for each graph, once per input file. */"""
        self.build(self.base / "two")
        code, out, err = run("impact-report", "one/price.py", "two/price.py", "one/cart.py", "one/price.py")
        self.assertEqual(code, 0, err)
        self.assertEqual(out, str(self.output))
        report = data(self.output)
        self.assertEqual(report["depth"], 24)
        self.assertEqual([p["root"] for p in report["projects"]], [str(self.root), str(self.base / "two")])
        first, second = report["projects"]
        with chdir(self.root):
            status, text, error = run("impact", "price.py", "cart.py", "24", "--json")
        self.assertEqual(status, 0, error)
        self.assertEqual(first["document"], json.loads(text))
        self.assertIn("test_cart.py", first["tests"])
        self.assertEqual(second["document"]["impact"][0]["total"], 2)

    def test_options(self):
        """/* REQ-CLI-061: depth limits the query, output resolves from the working directory and open uses the saved file URI. */"""
        report = self.base / "tree #1.html"
        with chdir(self.root), patch("webbrowser.open", return_value=False) as browser:
            code, out, err = run(
                "impact-report",
                "price.py",
                "test_cart.py",
                "--depth",
                "1",
                "--output",
                "../tree #1.html",
                "--open",
            )
        self.assertEqual(code, 0, err)
        self.assertEqual(out, str(report))
        browser.assert_called_once_with(report.as_uri())
        trees = data(report)["projects"][0]["document"]["impact"]
        self.assertEqual([item["total"] for item in trees], [1, 0])
        self.assertFalse(self.output.exists())

    def test_errors(self):
        """/* REQ-CLI-062: invalid options, absent graphs and unknown files fail without replacing an earlier report. */"""
        self.output.write_text("before")
        for args in [
            [],
            ["one/price.py", "--depth", "0"],
            ["one/price.py", "--depth", "abc"],
            ["one/price.py", "one/unknown.py"],
            ["one/price.py", "missing.py"],
            ["one/price.py", "--output", "one/price.py"],
        ]:
            with self.subTest(args=args), patch("webbrowser.open") as browser:
                code, _, err = run("impact-report", *args, "--open")
                self.assertNotEqual(code, 0)
                self.assertTrue(err)
                self.assertEqual(self.output.read_text(), "before")
                browser.assert_not_called()
        self.assertEqual((self.root / "price.py").read_text(), "tax = 3\n")

    def test_escape(self):
        """/* REQ-CLI-063: report data cannot close a script or introduce active HTML. */"""
        from wingbox.impact_report import render

        label = '</script><img src=x onerror="alert(1)">'
        html = render({"example": label})
        self.assertNotIn(label, html)
        self.output.write_text(html, encoding="utf-8")
        self.assertEqual(data(self.output)["example"], label)

    def test_link(self):
        """/* REQ-CLI-064: a linked report destination never changes the linked file. */"""
        target = self.base / "target.html"
        target.write_text("intact")
        try:
            self.output.symlink_to(target)
        except OSError as error:
            if getattr(error, "winerror", None) != 1314:
                raise
            # A Windows account without link privileges can still exercise the refusal.
            original = Path.is_symlink
            self.enterContext(patch.object(Path, "is_symlink", lambda p: p == self.output or original(p)))
        code, _, err = run("impact-report", "one/price.py")
        self.assertNotEqual(code, 0, err)
        self.assertEqual(target.read_text(), "intact")

    def test_roundtrip(self):
        """/* REQ-CLI-065: saved or piped impact-audit JSON produces the same trees offline without consulting project paths. */"""
        code, raw, err = run("impact-audit", "one/price.py", "--json")
        self.assertEqual(code, 0, err)
        self.root.rename(self.base / "gone")
        Path("audit.json").write_text(raw, encoding="utf-8")
        with patch("sys.stdin", io.StringIO(raw)):
            for source in ["audit.json", "-"]:
                code, path, err = run("impact-report", source)
                self.assertEqual(code, 0, err)
                self.assertEqual(Path(path), self.base / ".wingbox/impact.html")
                self.assertEqual(data(Path(path)), json.loads(raw))

    def test_search(self):
        """/* REQ-CLI-066: search selects candidate files across projects with line numbers, the same in JSON and S-expressions. */"""
        self.build(self.base / "two")
        args = ["impact-audit", "--search", "tax", "--repo", "one", "--repo", "two"]
        code, raw, err = run(*args, "--json")
        self.assertEqual(code, 0, err)
        projects = json.loads(raw)["projects"]
        self.assertEqual(len(projects), 2)
        for project in projects:
            self.assertEqual(project["matches"], {"cart.py": [1, 2], "price.py": [1]})
            self.assertEqual([a["file"] for a in project["document"]["impact"]], ["cart.py", "price.py"])
        code, text, err = run(*args)
        self.assertEqual(code, 0, err)
        self.assertEqual(text, run(*args, "--sexp")[1])
        self.assertEqual(text.count("(match cart.py 1 2)"), 2)
        self.assertEqual(text.count("(impact price.py :direct 1 :total 2"), 2)
        self.assertNotIn("total = 5", raw + text)

    def test_diff(self):
        """/* REQ-CLI-067: diff selects tracked edits and reports deleted paths separately with unknown reachability. */"""
        import subprocess

        with chdir(self.root):
            for args in [
                ["init", "-q"],
                ["add", "cart.py", "price.py", "test_cart.py"],
                ["-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "base"],
            ]:
                subprocess.run(["git", *args], check=True)
            Path("price.py").write_text("tax = 4\n")
            Path("test_cart.py").unlink()
            code, raw, err = run("impact-audit", "--diff", "HEAD", "--json")
            self.assertEqual(code, 0, err)
            doc = json.loads(raw)["projects"][0]["document"]
            self.assertEqual([a["file"] for a in doc["impact"]], ["price.py"])
            self.assertEqual(
                doc["removed"], [{"file": "test_cart.py", "status": "deleted", "dependents": "unknown"}]
            )
            self.assertNotEqual(run("impact-audit", "--diff", "missing-ref")[0], 0)
            Path("README.md").write_text("Notes")
            subprocess.run(["git", "add", "README.md"], check=True)
            code, _, err = run("impact-report", "--diff", "HEAD")
            self.assertEqual(code, 0, err)
            report = data(self.output)["projects"][0]["document"]
            self.assertEqual(report["removed"], doc["removed"])
            self.assertEqual([x for x in report["impact"] if "error" in x], [
                {"file": "README.md", "error": "not-in-graph", "reason": "not-source"}
            ])
            self.assertIn('<details id="coverage"', self.output.read_text(encoding="utf-8"))

    def test_invalid_input(self):
        """/* REQ-CLI-068: reject broken audit data and contradictory selectors without creating a report. */"""
        for args in [
            ["impact-audit", "--search", "x", "--diff", "HEAD"],
            ["impact-report", "one/cart.py", "--repo", "one"],
            ["impact-audit", "one/cart.py", "--search", "tax"],
            ["impact-report", "one/cart.py", "--diff", "HEAD"],
        ]:
            self.assertNotEqual(run(*args)[0], 0)
        code, raw, err = run("impact-audit", "one/price.py", "--json")
        self.assertEqual(code, 0, err)
        audit = json.loads(raw)
        audit["projects"][0]["document"]["impact"][0]["rows"][1]["through"] = "missing"
        for text in ["{", "[]", "{}", json.dumps(audit)]:
            with patch("sys.stdin", io.StringIO(text)):
                self.assertNotEqual(run("impact-report", "-")[0], 0)
        self.assertFalse(self.output.exists())

    def test_existing_page(self):
        """/* REQ-CLI-069: a report can be regenerated without overwriting an unrelated HTML page. */"""
        target = self.base / "index.html"
        target.write_text("<html>home</html>")
        code, _, _ = run("impact-report", "one/cart.py", "--output", str(target))
        self.assertNotEqual(code, 0)
        self.assertEqual(target.read_text(), "<html>home</html>")
