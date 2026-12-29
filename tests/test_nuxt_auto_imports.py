"""Tests for Nuxt 3/4 component auto-import resolution and unresolved template tags (issue #249)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CLI = [sys.executable, "-m", "wingbox"]


def _write(base: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        target = base / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


def _run(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + str(ROOT / "scripts")
    return subprocess.run(
        [*CLI, *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


class NuxtAutoImportsTests(unittest.TestCase):
    def test_case_insensitive_paths_preserve_template_word_boundaries(self) -> None:
        """/* REQ-VUE-016: folding filesystem keys preserves PascalCase component names and nested Lazy tags. */"""
        from types import SimpleNamespace
        from unittest.mock import patch
        from scripts.lang.vue import nuxt

        root = os.path.abspath("shop")
        tag = {"relation": "unresolved-template-tag", "symbol": "LazyBaseColorChip", "line": 2}
        files = {
            "app": SimpleNamespace(path=os.path.join(root, "app.vue"), language="vue", relations=[tag]),
            "chip": SimpleNamespace(path=os.path.join(root, "components", "base", "BaseColorChip.vue"),
                                    language="vue", relations=[]),
        }
        with patch.object(nuxt, "_find_nearest_nuxt_root", return_value=root.lower()), \
                patch.object(nuxt.os.path, "normcase", side_effect=str.lower):
            edges = nuxt.enrich_with_nuxt_auto_imports(root, files, [], [])
        self.assertEqual([("app", "chip", [2])], [(e["source"], e["target"], e["lines"]) for e in edges])

    def test_nuxt4_default_app_components_repro_inferred_not_handwritten_import(self) -> None:
        """/* REQ-VUE-010: an unambiguous Nuxt 4 app/components/ auto-imported Vue component resolves to an inferred render consumer edge (not a handwritten import) with template line evidence. */"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(os.path.realpath(tmp))
            _write(
                repo,
                {
                    "package.json": '{"dependencies":{"nuxt":"^4.0.0"}}\n',
                    "nuxt.config.ts": "export default defineNuxtConfig({})\n",
                    "app/components/ColorChip.vue": "<template><span>Example</span></template>\n",
                    "app/app.vue": "<template><ColorChip /></template>\n",
                },
            )
            build = _run(repo, "build", ".")
            self.assertEqual(build.returncode, 0, build.stderr)

            impact_sexp = _run(repo, "impact", "app/components/ColorChip.vue")
            self.assertEqual(impact_sexp.returncode, 0, impact_sexp.stderr)
            self.assertIn("(impact app/components/ColorChip.vue :direct 1 :total 1", impact_sexp.stdout)
            self.assertIn("app/app.vue :via refs :basis inferred (:renders ColorChip)", impact_sexp.stdout)
            self.assertNotIn("(:imports ColorChip)", impact_sexp.stdout)

            impact_json = _run(repo, "impact", "app/components/ColorChip.vue", "--json")
            self.assertEqual(impact_json.returncode, 0, impact_json.stderr)
            doc = json.loads(impact_json.stdout)["impact"][0]
            self.assertEqual(doc["direct"], 1)
            self.assertEqual(doc["total"], 1)
            row = doc["rows"][0]
            self.assertEqual(row["file"], "app/app.vue")
            self.assertEqual(row["basis"], "inferred")
            self.assertEqual(row["via"], "refs")

            mod_lines = _run(repo, "module", "app/app.vue", "--lines")
            self.assertEqual(mod_lines.returncode, 0, mod_lines.stderr)
            self.assertIn(":line 1", mod_lines.stdout)

    def test_explicit_import_control_does_not_duplicate_consumer(self) -> None:
        """/* REQ-VUE-011: an explicit import of a Nuxt auto-imported Vue component keeps the handwritten import and render edge without duplicating the consumer. */"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(os.path.realpath(tmp))
            _write(
                repo,
                {
                    "package.json": '{"dependencies":{"nuxt":"^4.0.0"}}\n',
                    "nuxt.config.ts": "export default defineNuxtConfig({})\n",
                    "app/components/ColorChip.vue": "<template><span>Example</span></template>\n",
                    "app/app.vue": (
                        '<script setup lang="ts">\n'
                        'import ColorChip from "./components/ColorChip.vue"\n'
                        "</script>\n"
                        "<template><ColorChip /></template>\n"
                    ),
                },
            )
            self.assertEqual(_run(repo, "build", ".").returncode, 0)
            impact = _run(repo, "impact", "app/components/ColorChip.vue")
            self.assertEqual(impact.returncode, 0, impact.stderr)
            self.assertIn("(impact app/components/ColorChip.vue :direct 1 :total 1", impact.stdout)
            self.assertIn("(:imports ColorChip) (:renders ColorChip)", impact.stdout)
            self.assertNotIn(":basis inferred", impact.stdout)

    def test_nuxt3_components_kebab_nested_and_lazy_prefix(self) -> None:
        """/* REQ-VUE-012: Nuxt 3 components/, nested directory prefixing with segment deduplication, kebab-case tags, and Lazy* prefixes resolve statically as inferred render consumers. */"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(os.path.realpath(tmp))
            _write(
                repo,
                {
                    "package.json": '{"dependencies":{"nuxt":"^3.14.0"}}\n',
                    "nuxt.config.ts": "export default defineNuxtConfig({})\n",
                    "components/ui/ColorChip.vue": "<template><span>Chip</span></template>\n",
                    "components/base/BaseButton.vue": "<template><button /></template>\n",
                    "pages/kebab.vue": "<template><ui-color-chip /><base-button /></template>\n",
                    "pages/lazy.vue": "<template><LazyUiColorChip /><lazy-base-button /></template>\n",
                },
            )
            self.assertEqual(_run(repo, "build", ".").returncode, 0)

            chip_impact = _run(repo, "impact", "components/ui/ColorChip.vue", "--json")
            self.assertEqual(chip_impact.returncode, 0, chip_impact.stderr)
            chip_doc = json.loads(chip_impact.stdout)["impact"][0]
            self.assertEqual(chip_doc["direct"], 2)
            self.assertEqual({r["file"] for r in chip_doc["rows"]}, {"pages/kebab.vue", "pages/lazy.vue"})
            self.assertTrue(all(r["basis"] == "inferred" for r in chip_doc["rows"]))

            btn_impact = _run(repo, "impact", "components/base/BaseButton.vue", "--json")
            self.assertEqual(btn_impact.returncode, 0, btn_impact.stderr)
            btn_doc = json.loads(btn_impact.stdout)["impact"][0]
            self.assertEqual(btn_doc["direct"], 2)
            self.assertEqual({r["file"] for r in btn_doc["rows"]}, {"pages/kebab.vue", "pages/lazy.vue"})

    def test_disabled_custom_layers_and_cross_package_do_not_guess_and_surface_unresolved(self) -> None:
        """/* REQ-VUE-013: disabled Nuxt component scanning (components: false), Nuxt layers (extends), custom directories, ambiguous candidates, and separate Nuxt roots do not link unrelated components by basename and emit unresolved template-tag diagnostics and impact notes. */"""
        # 1. components: false
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(os.path.realpath(tmp))
            _write(
                repo,
                {
                    "package.json": '{"dependencies":{"nuxt":"^4.0.0"}}\n',
                    "nuxt.config.ts": "export default defineNuxtConfig({ components: false })\n",
                    "app/components/ColorChip.vue": "<template><span>Example</span></template>\n",
                    "app/app.vue": "<template><ColorChip /></template>\n",
                },
            )
            self.assertEqual(_run(repo, "build", ".").returncode, 0)
            impact = _run(repo, "impact", "app/components/ColorChip.vue")
            self.assertEqual(impact.returncode, 0, impact.stderr)
            self.assertIn(":direct 0 :total 0", impact.stdout)
            self.assertIn("(impact-unresolved-template-tags app/components/ColorChip.vue :files app/app.vue)", impact.stdout)
            mod = _run(repo, "module", "app/app.vue")
            self.assertIn(":incomplete unresolved-template-tag", mod.stdout)
            self.assertIn("unresolved template tag <ColorChip>", mod.stdout)

        # 2. extends layers
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(os.path.realpath(tmp))
            _write(
                repo,
                {
                    "package.json": '{"dependencies":{"nuxt":"^4.0.0"}}\n',
                    "nuxt.config.ts": "export default defineNuxtConfig({ extends: ['../base-layer'] })\n",
                    "app/components/ColorChip.vue": "<template><span>Example</span></template>\n",
                    "app/app.vue": "<template><ColorChip /></template>\n",
                },
            )
            self.assertEqual(_run(repo, "build", ".").returncode, 0)
            impact = _run(repo, "impact", "app/components/ColorChip.vue")
            self.assertIn(":direct 0 :total 0", impact.stdout)
            self.assertIn("impact-unresolved-template-tags", impact.stdout)

        # 3. Cross-package same-named component must NOT link across Nuxt roots
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(os.path.realpath(tmp))
            _write(
                repo,
                {
                    "packages/web-a/package.json": '{"dependencies":{"nuxt":"^4.0.0"}}\n',
                    "packages/web-a/nuxt.config.ts": "export default defineNuxtConfig({})\n",
                    "packages/web-a/app/components/ColorChip.vue": "<template><span>A</span></template>\n",
                    "packages/web-b/package.json": '{"dependencies":{"nuxt":"^4.0.0"}}\n',
                    "packages/web-b/nuxt.config.ts": "export default defineNuxtConfig({})\n",
                    "packages/web-b/app/app.vue": "<template><ColorChip /></template>\n",
                },
            )
            self.assertEqual(_run(repo, "build", ".").returncode, 0)
            impact = _run(repo, "impact", "packages/web-a/app/components/ColorChip.vue")
            self.assertEqual(impact.returncode, 0, impact.stderr)
            self.assertIn(":direct 0 :total 0", impact.stdout)
            self.assertNotIn("packages/web-b/app/app.vue :via", impact.stdout)

    def test_generated_nuxt_components_dts_resolves_custom_config(self) -> None:
        """/* REQ-VUE-014: optional local .nuxt/components.d.ts declarations resolve custom Nuxt component directories statically as inferred render edges without executing project config. */"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(os.path.realpath(tmp))
            _write(
                repo,
                {
                    "package.json": '{"dependencies":{"nuxt":"^4.0.0"}}\n',
                    "nuxt.config.ts": "export default defineNuxtConfig({ components: [{ path: '~/shared-ui' }] })\n",
                    "shared-ui/ColorChip.vue": "<template><span>Shared</span></template>\n",
                    "app/app.vue": "<template><ColorChip /></template>\n",
                    ".nuxt/components.d.ts": (
                        "declare module 'vue' {\n"
                        "  export interface GlobalComponents {\n"
                        "    'ColorChip': typeof import('../shared-ui/ColorChip.vue')['default']\n"
                        "  }\n"
                        "}\n"
                    ),
                },
            )
            self.assertEqual(_run(repo, "build", ".").returncode, 0)
            impact = _run(repo, "impact", "shared-ui/ColorChip.vue")
            self.assertEqual(impact.returncode, 0, impact.stderr)
            self.assertIn("app/app.vue :via refs :basis inferred (:renders ColorChip)", impact.stdout)

    def test_nested_module_extends_option_does_not_disable_nuxt_auto_imports(self) -> None:
        """/* REQ-VUE-015: nested extends keys inside third-party module options in nuxt.config.ts do not disable default Nuxt component auto-import resolution. */"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(os.path.realpath(tmp))
            _write(
                repo,
                {
                    "package.json": '{"dependencies":{"nuxt":"^4.0.0"}}\n',
                    "nuxt.config.ts": (
                        "export default defineNuxtConfig({\n"
                        "  htmlValidator: { options: { extends: ['html-validate:recommended'] } },\n"
                        "})\n"
                    ),
                    "app/components/NavBar.vue": "<template><nav /></template>\n",
                    "app/app.vue": "<template><NavBar /></template>\n",
                },
            )
            self.assertEqual(_run(repo, "build", ".").returncode, 0)
            impact = _run(repo, "impact", "app/components/NavBar.vue")
            self.assertEqual(impact.returncode, 0, impact.stderr)
            self.assertIn("(impact app/components/NavBar.vue :direct 1 :total 1", impact.stdout)
            self.assertIn("app/app.vue :via refs :basis inferred (:renders NavBar)", impact.stdout)


if __name__ == "__main__":
    unittest.main()
