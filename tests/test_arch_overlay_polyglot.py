"""Deterministic regression tests for polyglot `wingbox arch check --files` overlay.

Covers end-to-end CLI `wingbox arch check --files <file> --no-refresh --json` on
TypeScript, Python, Go, and Rust (catching real ARCH002 violations and verifying
clean passes), plus polyglot overlay extraction & ARCH002 evaluation across
C/C++, Java, C#, Ruby, PHP, Dart, and Pascal.
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "scripts"))

from scripts.architecture.arch_engine import (  # noqa: E402
    BaselineStore,
    build_node_arch_map,
    evaluate_arch,
    extract_overlay_edges,
)
from scripts.architecture.config import (  # noqa: E402
    ArchConfig,
    ForbidRuleConfig,
    ModuleConfig,
)
from scripts.architecture.inspections import inspect_barrel_exports  # noqa: E402
from wingbox import cli  # noqa: E402


def _run_cli(*args: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli._run(list(args))
    return code, out.getvalue(), err.getvalue()


def _write_tree(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _arch_yaml(domain_root: str, infra_root: str) -> str:
    return (
        "version: 2\n"
        "parts: {}\n"
        "arch:\n"
        "  modules:\n"
        f"    - id: domain\n"
        f"      root: {domain_root}\n"
        f"    - id: infra\n"
        f"      root: {infra_root}\n"
        "  forbid:\n"
        "    - id: no-domain-infra\n"
        '      from: ["domain"]\n'
        '      to: ["infra"]\n'
        '      reason: "Domain must not import infra"\n'
    )


class ArchOverlayEndToEndPolyglotTest(unittest.TestCase):
    """End-to-end CLI tests for `wingbox arch check --files <file> --no-refresh --json`."""

    def _make_dir(self, name: str) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(os.path.realpath(tmp.name)) / name
        root.mkdir()
        return root

    def test_typescript_files_overlay_catches_arch002_and_tsconfig_alias(self) -> None:
        root = self._make_dir("ts-repo")
        _write_tree(root, {
            "tsconfig.json": json.dumps({
                "compilerOptions": {
                    "baseUrl": ".",
                    "paths": {"@infra/*": ["src/infra/*"]},
                }
            }),
            "src/infra/repo.ts": "export class Repo { find(): string { return 'ok'; } }\n",
            "src/domain/entity.ts": "export class Entity { id = '1'; }\n",
            ".wingbox/config.yaml": _arch_yaml("src/domain", "src/infra"),
        })
        rc, _out, err = _run_cli("build", str(root))
        self.assertEqual(rc, 0, err)

        # Clean before edit
        rc, out, _ = _run_cli(
            "arch", "check", "--root", str(root),
            "--files", "src/domain/entity.ts", "--no-refresh", "--json",
        )
        self.assertEqual(rc, 0, out)
        self.assertEqual(json.loads(out)["counts"]["active"], 0)

        # Introduce violation via tsconfig path alias without rebuilding graph
        (root / "src/domain/entity.ts").write_text(
            "import { Repo } from '@infra/repo';\n"
            "export class Entity { repo = new Repo(); }\n",
            encoding="utf-8",
        )
        rc, out, _ = _run_cli(
            "arch", "check", "--root", str(root),
            "--files", "src/domain/entity.ts", "--no-refresh", "--json",
        )
        self.assertEqual(rc, 1, out)
        payload = json.loads(out)
        self.assertEqual(payload["counts"]["active"], 1)
        v = payload["violations"][0]
        self.assertEqual(v["code"], "ARCH002")
        self.assertEqual(v["sourceFile"], "src/domain/entity.ts")
        self.assertEqual(v["targetFile"], "src/infra/repo.ts")
        self.assertEqual(v["line"], 1)

    def test_python_files_overlay_catches_arch002_including_namespace_package(self) -> None:
        root = self._make_dir("py-repo")
        _write_tree(root, {
            "app/infra/repo.py": "class Repo:\n    pass\n",
            "app/domain/entity.py": "class Entity:\n    pass\n",
            ".wingbox/config.yaml": _arch_yaml("app/domain", "app/infra"),
        })
        rc, _out, err = _run_cli("build", str(root))
        self.assertEqual(rc, 0, err)

        # Introduce `from app.infra import repo` (namespace package, no __init__.py!)
        (root / "app/domain/entity.py").write_text(
            "# domain entity\n\n"
            "from app.infra import (\n"
            "    repo,\n"
            ")\n\n"
            "class Entity:\n"
            "    r = repo.Repo()\n",
            encoding="utf-8",
        )
        rc, out, _ = _run_cli(
            "arch", "check", "--root", str(root),
            "--files", "app/domain/entity.py", "--no-refresh", "--json",
        )
        self.assertEqual(rc, 1, out)
        payload = json.loads(out)
        self.assertEqual(payload["counts"]["active"], 1)
        v = payload["violations"][0]
        self.assertEqual(v["code"], "ARCH002")
        self.assertEqual(v["sourceFile"], "app/domain/entity.py")
        self.assertEqual(v["targetFile"], "app/infra/repo.py")
        self.assertEqual(v["line"], 3)

    def test_go_files_overlay_catches_arch002_single_and_block_imports(self) -> None:
        root = self._make_dir("go-repo")
        _write_tree(root, {
            "go.mod": "module example.com/demo\n\ngo 1.22\n",
            "internal/infra/repo.go": "package infra\n\ntype Repo struct{}\n",
            "internal/domain/entity.go": "package domain\n\ntype Entity struct{ ID string }\n",
            "internal/domain/entity_test.go": (
                "package domain\n\n"
                'import "testing"\n\n'
                "func TestEntity(t *testing.T) { _ = Entity{} }\n"
            ),
            ".wingbox/config.yaml": _arch_yaml("internal/domain", "internal/infra"),
        })
        rc, _out, err = _run_cli("build", str(root))
        self.assertEqual(rc, 0, err)

        # Clean check first
        rc, out, _ = _run_cli(
            "arch", "check", "--root", str(root),
            "--files", "internal/domain/entity.go", "--no-refresh", "--json",
        )
        self.assertEqual(rc, 0, out)
        self.assertEqual(json.loads(out)["counts"]["active"], 0)

        # Single import violation on line 3 (after blank line 2)
        (root / "internal/domain/entity.go").write_text(
            "package domain\n\n"
            'import "example.com/demo/internal/infra"\n\n'
            "type Entity struct { R infra.Repo }\n",
            encoding="utf-8",
        )
        rc, out, _ = _run_cli(
            "arch", "check", "--root", str(root),
            "--files", "internal/domain/entity.go", "--no-refresh", "--json",
        )
        self.assertEqual(rc, 1, out)
        payload = json.loads(out)
        self.assertEqual(payload["counts"]["active"], 1)
        v = payload["violations"][0]
        self.assertEqual(v["code"], "ARCH002")
        self.assertEqual(v["sourceFile"], "internal/domain/entity.go")
        self.assertEqual(v["targetFile"], "internal/infra/repo.go")
        self.assertEqual(v["line"], 3)

        # Aliased block import with comment + stdlib import (also without --no-refresh)
        (root / "internal/domain/entity.go").write_text(
            "package domain\n\n"
            "import (\n"
            '\t"fmt"\n'
            '\t// commented: "example.com/demo/internal/infra"\n'
            '\tinf "example.com/demo/internal/infra"\n'
            ")\n\n"
            "type Entity struct { R inf.Repo }\n"
            "func (e Entity) String() string { return fmt.Sprint(e.R) }\n",
            encoding="utf-8",
        )
        rc, out, _ = _run_cli(
            "arch", "check", "--root", str(root),
            "--files", "internal/domain/entity.go", "--json",
        )
        self.assertEqual(rc, 1, out)
        payload = json.loads(out)
        self.assertEqual(payload["counts"]["active"], 1)
        self.assertEqual(payload["violations"][0]["code"], "ARCH002")
        self.assertEqual(payload["violations"][0]["targetFile"], "internal/infra/repo.go")
        self.assertEqual(payload["violations"][0]["line"], 6)

        # Verify affected-tests --no-refresh also works on Go
        rc_t, out_t, _ = _run_cli(
            "affected-tests", "--root", str(root),
            "internal/domain/entity.go", "--no-refresh", "--json",
        )
        self.assertEqual(rc_t, 0, out_t)
        self.assertIn("internal/domain/entity_test.go", json.loads(out_t)["direct"])

    def test_rust_files_overlay_catches_arch002_with_lifetimes_nested_use_and_workspace(self) -> None:
        root = self._make_dir("rs-repo")
        _write_tree(root, {
            "Cargo.toml": '[package]\nname = "demo-rs"\nversion = "0.1.0"\nedition = "2021"\n',
            "src/lib.rs": "pub mod domain;\npub mod infra;\n",
            "src/infra/mod.rs": "pub mod repo;\npub mod db;\n",
            "src/infra/repo.rs": "pub struct Repo;\n",
            "src/infra/db.rs": "pub struct Pool;\n",
            "src/domain/mod.rs": "pub struct Ref<'a>(pub &'a str);\npub mod entity;\n",
            "src/domain/entity.rs": "pub struct Entity;\n",
            "tests/entity_test.rs": (
                "use demo_rs::domain::entity::Entity;\n\n"
                "#[test]\nfn works() { let _ = std::any::type_name::<Entity>(); }\n"
            ),
            ".wingbox/config.yaml": _arch_yaml("src/domain", "src/infra"),
        })
        rc, _out, err = _run_cli("build", str(root))
        self.assertEqual(rc, 0, err)

        # Clean check (including inline #[cfg(test)] mod tests { use super::*; })
        (root / "src/domain/entity.rs").write_text(
            "pub struct Ref<'a>(pub &'a str);\n"
            "pub struct Entity;\n"
            "#[cfg(test)]\n"
            "mod tests {\n"
            "    use super::*;\n"
            "    #[test] fn ok() { let _ = Entity; }\n"
            "}\n",
            encoding="utf-8",
        )
        rc, out, _ = _run_cli(
            "arch", "check", "--root", str(root),
            "--files", "src/domain/entity.rs", "--no-refresh", "--json",
        )
        self.assertEqual(rc, 0, out)
        self.assertEqual(json.loads(out)["counts"]["active"], 0)

        # Violation with lifetime `'a`, raw string containing `//`, and `use crate::infra::repo::Repo;`
        (root / "src/domain/entity.rs").write_text(
            "pub struct Ref<'a>(pub &'a str);\n"
            'const RAW: &str = r#"// not a comment"#;\n'
            "use crate::infra::repo::Repo;\n\n"
            "pub struct Entity { pub r: Repo }\n",
            encoding="utf-8",
        )
        rc, out, _ = _run_cli(
            "arch", "check", "--root", str(root),
            "--files", "src/domain/entity.rs", "--no-refresh", "--json",
        )
        self.assertEqual(rc, 1, out)
        payload = json.loads(out)
        self.assertEqual(payload["counts"]["active"], 1)
        v = payload["violations"][0]
        self.assertEqual(v["code"], "ARCH002")
        self.assertEqual(v["sourceFile"], "src/domain/entity.rs")
        self.assertEqual(v["targetFile"], "src/infra/repo.rs")
        self.assertEqual(v["line"], 3)

        # Multiline nested use-tree `use crate::infra::{repo::Repo, db::Pool};`
        (root / "src/domain/entity.rs").write_text(
            "pub(crate) use crate::infra::{\n"
            "    repo::Repo,\n"
            "    db::Pool,\n"
            "};\n"
            "pub struct Entity { pub r: Repo, pub p: Pool }\n",
            encoding="utf-8",
        )
        rc, out, _ = _run_cli(
            "arch", "check", "--root", str(root),
            "--files", "src/domain/entity.rs", "--json",
        )
        self.assertEqual(rc, 1, out)
        payload = json.loads(out)
        self.assertEqual(payload["counts"]["active"], 2)
        targets = sorted(item["targetFile"] for item in payload["violations"])
        self.assertEqual(targets, ["src/infra/db.rs", "src/infra/repo.rs"])

        # Inline qualified path without `use`: `crate::infra::repo::Repo`
        (root / "src/domain/entity.rs").write_text(
            "pub fn make() -> crate::infra::repo::Repo {\n"
            "    crate::infra::repo::Repo\n"
            "}\n",
            encoding="utf-8",
        )
        rc, out, _ = _run_cli(
            "arch", "check", "--root", str(root),
            "--files", "src/domain/entity.rs", "--no-refresh", "--json",
        )
        self.assertEqual(rc, 1, out)
        payload = json.loads(out)
        self.assertGreaterEqual(payload["counts"]["active"], 1)
        self.assertEqual(payload["violations"][0]["targetFile"], "src/infra/repo.rs")

        # Verify affected-tests --no-refresh also works on Rust
        rc_t, out_t, _ = _run_cli(
            "affected-tests", "--root", str(root),
            "src/domain/entity.rs", "--no-refresh", "--json",
        )
        self.assertEqual(rc_t, 0, out_t)
        self.assertIn("tests/entity_test.rs", json.loads(out_t)["direct"])

        # Verify Rust `mod.rs` barrel inspection handles lifetimes `'a` cleanly
        (root / "src/domain/extra.rs").write_text("pub struct Extra;\n", encoding="utf-8")
        findings = inspect_barrel_exports(
            ["src/domain/mod.rs", "src/domain/entity.rs", "src/domain/extra.rs"],
            [],
            read_text=lambda rel: (root / rel).read_text(encoding="utf-8"),
        )
        self.assertEqual([f.file for f in findings], ["src/domain/extra.rs"])

    def test_rust_workspace_cross_crate_overlay_catches_arch002(self) -> None:
        root = self._make_dir("rs-workspace")
        _write_tree(root, {
            "Cargo.toml": '[workspace]\nmembers = ["crates/domain", "crates/infra"]\n',
            "crates/infra/Cargo.toml": '[package]\nname = "app-infra"\nversion = "0.1.0"\nedition = "2021"\n',
            "crates/infra/src/lib.rs": "pub mod repo;\n",
            "crates/infra/src/repo.rs": "pub struct Repo;\n",
            "crates/domain/Cargo.toml": (
                '[package]\nname = "app-domain"\nversion = "0.1.0"\nedition = "2021"\n'
                '[dependencies]\napp-infra = { path = "../infra" }\n'
            ),
            "crates/domain/src/lib.rs": "pub mod entity;\n",
            "crates/domain/src/entity.rs": "use app_infra::repo::Repo;\npub struct Entity(pub Repo);\n",
            ".wingbox/config.yaml": _arch_yaml("crates/domain", "crates/infra"),
        })
        rc, _out, err = _run_cli("build", str(root))
        self.assertEqual(rc, 0, err)

        rc, out, _ = _run_cli(
            "arch", "check", "--root", str(root),
            "--files", "crates/domain/src/entity.rs", "--no-refresh", "--json",
        )
        self.assertEqual(rc, 1, out)
        payload = json.loads(out)
        self.assertEqual(payload["counts"]["active"], 1)
        v = payload["violations"][0]
        self.assertEqual(v["code"], "ARCH002")
        self.assertEqual(v["targetFile"], "crates/infra/src/repo.rs")


class ArchOverlayAllLanguagesUnitTest(unittest.TestCase):
    """Verify overlay edge extraction + ARCH002 evaluation for every remaining supported language."""

    def _assert_overlay_catches_arch002(
        self,
        files: dict[str, str],
        source_file: str,
        expected_target: str,
        domain_root: str,
        infra_root: str,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            _write_tree(root, files)
            known = set(files.keys())
            edges = extract_overlay_edges(str(root), source_file, known)
            arch = ArchConfig(
                modules=(
                    ModuleConfig(id="domain", root=domain_root),
                    ModuleConfig(id="infra", root=infra_root),
                ),
                forbid=(
                    ForbidRuleConfig(
                        id="no-domain-infra",
                        from_selectors=("domain",),
                        to_selectors=("infra",),
                        reason="Domain must not import infra",
                    ),
                ),
            )
            all_paths = sorted(known | {e.source for e in edges} | {e.target for e in edges})
            node_map = build_node_arch_map(all_paths, arch)
            res = evaluate_arch(str(root), arch, node_map, edges, BaselineStore(), checked_files={source_file})
            self.assertEqual(res.exit_code, 1, f"expected ARCH002 for {source_file}, edges={edges}")
            self.assertTrue(
                any(v.code == "ARCH002" and v.target_file == expected_target for v in res.violations),
                f"missing ARCH002 -> {expected_target}; got {res.violations}",
            )

    def test_cpp_overlay(self) -> None:
        self._assert_overlay_catches_arch002(
            {
                "CMakeLists.txt": "include_directories(include)\n",
                "include/infra/repo.hpp": "struct Repo {};\n",
                "src/domain/entity.cpp": (
                    "#include <string>\n"
                    '#include "infra/repo.hpp"\n'
                    "int x = 1'000;\n"
                ),
            },
            source_file="src/domain/entity.cpp",
            expected_target="include/infra/repo.hpp",
            domain_root="src/domain",
            infra_root="include/infra",
        )

    def test_java_overlay(self) -> None:
        self._assert_overlay_catches_arch002(
            {
                "src/main/java/com/demo/infra/Repo.java": "package com.demo.infra;\npublic class Repo {}\n",
                "src/main/java/com/demo/domain/Entity.java": (
                    "package com.demo.domain;\n"
                    "import com.demo.infra.Repo;\n"
                    "public class Entity { Repo r; }\n"
                ),
            },
            source_file="src/main/java/com/demo/domain/Entity.java",
            expected_target="src/main/java/com/demo/infra/Repo.java",
            domain_root="src/main/java/com/demo/domain",
            infra_root="src/main/java/com/demo/infra",
        )

    def test_csharp_overlay(self) -> None:
        self._assert_overlay_catches_arch002(
            {
                "src/Infra/Repo.cs": "namespace Demo.Infra;\npublic class Repo {}\n",
                "src/Domain/Entity.cs": "using Demo.Infra;\nnamespace Demo.Domain;\npublic class Entity { Repo _r; }\n",
            },
            source_file="src/Domain/Entity.cs",
            expected_target="src/Infra/Repo.cs",
            domain_root="src/Domain",
            infra_root="src/Infra",
        )

    def test_ruby_overlay(self) -> None:
        self._assert_overlay_catches_arch002(
            {
                "lib/infra/repo.rb": "class Repo; end\n",
                "lib/domain/entity.rb": "require_relative '../infra/repo'\nclass Entity; end\n",
            },
            source_file="lib/domain/entity.rb",
            expected_target="lib/infra/repo.rb",
            domain_root="lib/domain",
            infra_root="lib/infra",
        )

    def test_php_overlay_psr4(self) -> None:
        self._assert_overlay_catches_arch002(
            {
                "composer.json": json.dumps({"autoload": {"psr-4": {"App\\": "src/"}}}),
                "src/Infra/Repo.php": "<?php\nnamespace App\\Infra;\nclass Repo {}\n",
                "src/Domain/Entity.php": "<?php\nnamespace App\\Domain;\nuse App\\Infra\\Repo;\nclass Entity {}\n",
            },
            source_file="src/Domain/Entity.php",
            expected_target="src/Infra/Repo.php",
            domain_root="src/Domain",
            infra_root="src/Infra",
        )

    def test_dart_overlay_pubspec(self) -> None:
        self._assert_overlay_catches_arch002(
            {
                "pubspec.yaml": "name: demo_app\n",
                "lib/infra/repo.dart": "class Repo {}\n",
                "lib/domain/entity.dart": "import 'package:demo_app/infra/repo.dart';\nclass Entity {}\n",
            },
            source_file="lib/domain/entity.dart",
            expected_target="lib/infra/repo.dart",
            domain_root="lib/domain",
            infra_root="lib/infra",
        )

    def test_pascal_overlay(self) -> None:
        self._assert_overlay_catches_arch002(
            {
                "src/infra/InfraRepo.pas": "unit InfraRepo;\ninterface\nimplementation\nend.\n",
                "src/domain/Entity.pas": "unit Entity;\ninterface\nuses InfraRepo;\nimplementation\nend.\n",
            },
            source_file="src/domain/Entity.pas",
            expected_target="src/infra/InfraRepo.pas",
            domain_root="src/domain",
            infra_root="src/infra",
        )

    def test_overlay_imports_loads_zero_tree_sitter_modules(self) -> None:
        code = (
            "import sys\n"
            f"sys.path.insert(0, {str(REPO / 'scripts')!r})\n"
            "from architecture import overlay_imports, arch_engine\n"
            "loaded = sorted(m for m in sys.modules if 'tree_sitter' in m)\n"
            "assert loaded == [], f'loaded tree_sitter: {loaded}'\n"
        )
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
