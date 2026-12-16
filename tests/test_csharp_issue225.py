"""Regression tests for GitHub issue #225: C#/.NET static analysis & symbol-query gaps."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src"

from scripts.architecture.detect import split_parts
from scripts.architecture.labels import label_file
from scripts.architecture.library import load_library
from scripts.architecture.plan import detect_plan
from scripts.build_code_graph import Ok, build_graph
from scripts.lang.csharp import csharp_use_positions, parse_csharp_treesitter
from scripts.lang.csharp.parser import declared_csharp_types
from wingbox import overview


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        check=True,
        capture_output=True,
    )


def _run(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(
        os.environ,
        PYTHONPATH=f"{ROOT}{os.pathsep}{SOURCE}{os.pathsep}{os.environ.get('PYTHONPATH', '')}",
        WINGBOX_JOBS="1",
    )
    return subprocess.run(
        [sys.executable, "-m", "wingbox", *args],
        capture_output=True,
        env=env,
        cwd=str(root),
        timeout=180,
        text=True,
    )


CLEAN_ARCH_MINI = {
    "Directory.Build.props": (
        "<Project>\n"
        "  <PropertyGroup>\n"
        "    <ImplicitUsings>enable</ImplicitUsings>\n"
        "  </PropertyGroup>\n"
        "</Project>\n"
    ),
    "src/Application/Application.csproj": (
        '<Project Sdk="Microsoft.NET.Sdk">\n'
        "</Project>\n"
    ),
    "src/Infrastructure/Infrastructure.csproj": (
        '<Project Sdk="Microsoft.NET.Sdk">\n'
        "</Project>\n"
    ),
    "src/Web/Web.csproj": (
        '<Project Sdk="Microsoft.NET.Sdk.Web">\n'
        "</Project>\n"
    ),
    "src/Domain/Entities/TodoItem.cs": (
        "namespace CleanArchitecture.Domain.Entities;\n"
        "public class TodoItem\n"
        "{\n"
        "    public int Id { get; set; }\n"
        "    public string? Title { get; set; }\n"
        "}\n"
    ),
    "src/Application/Common/Interfaces/IIdentityService.cs": (
        "namespace CleanArchitecture.Application.Common.Interfaces;\n"
        "\n"
        "public interface IIdentityService\n"
        "{\n"
        "    Task<string?> GetUserNameAsync(string userId);\n"
        "\n"
        "    Task<bool> IsInRoleAsync(string userId, string role);\n"
        "}\n"
    ),
    "src/Application/Common/Models/Result.cs": (
        "namespace CleanArchitecture.Application.Common.Models;\n"
        "public class Result\n"
        "{\n"
        "    public static Result Success() => new();\n"
        "}\n"
    ),
    "src/Application/Common/Models/LookupDto.cs": (
        "namespace CleanArchitecture.Application.Common.Models;\n"
        "public class LookupDto\n"
        "{\n"
        "    public int Id { get; init; }\n"
        "    public string? Title { get; init; }\n"
        "\n"
        "    private class Mapping : Profile\n"
        "    {\n"
        "        public Mapping()\n"
        "        {\n"
        "            CreateMap<TodoItem, LookupDto>();\n"
        "        }\n"
        "    }\n"
        "}\n"
    ),
    "src/Application/Common/Behaviours/LoggingBehaviour.cs": (
        "using CleanArchitecture.Application.Common.Interfaces;\n"
        "\n"
        "namespace CleanArchitecture.Application.Common.Behaviours;\n"
        "\n"
        "public class LoggingBehaviour\n"
        "{\n"
        "    private readonly IIdentityService _identityService;\n"
        "\n"
        "    public LoggingBehaviour(IIdentityService identityService)\n"
        "    {\n"
        "        _identityService = identityService;\n"
        "    }\n"
        "\n"
        "    public async Task Process(string userId)\n"
        "    {\n"
        "        var userName = await _identityService.GetUserNameAsync(userId);\n"
        "    }\n"
        "}\n"
    ),
    "src/Application/Common/Behaviours/AuthorizationBehaviour.cs": (
        "using CleanArchitecture.Application.Common.Interfaces;\n"
        "\n"
        "namespace CleanArchitecture.Application.Common.Behaviours;\n"
        "\n"
        "public class AuthorizationBehaviour(IIdentityService identityService)\n"
        "{\n"
        "    public async Task<bool> Check(string userId, string role)\n"
        "    {\n"
        "        return await identityService.IsInRoleAsync(userId, role);\n"
        "    }\n"
        "}\n"
    ),
    "src/Application/DependencyInjection.cs": (
        "namespace Microsoft.Extensions.DependencyInjection;\n"
        "\n"
        "public static class DependencyInjection\n"
        "{\n"
        "    public static void AddApplicationServices(this IHostApplicationBuilder builder)\n"
        "    {\n"
        "    }\n"
        "}\n"
    ),
    "src/Infrastructure/Identity/IdentityResultExtensions.cs": (
        "using CleanArchitecture.Application.Common.Models;\n"
        "\n"
        "namespace CleanArchitecture.Infrastructure.Identity;\n"
        "\n"
        "public static class IdentityResultExtensions\n"
        "{\n"
        "    public static Result ToApplicationResult(this IdentityResult result)\n"
        "    {\n"
        "        return Result.Success();\n"
        "    }\n"
        "}\n"
    ),
    "src/Infrastructure/Identity/IdentityService.cs": (
        "using CleanArchitecture.Application.Common.Interfaces;\n"
        "using CleanArchitecture.Application.Common.Models;\n"
        "\n"
        "namespace CleanArchitecture.Infrastructure.Identity;\n"
        "\n"
        "public class IdentityService : IIdentityService\n"
        "{\n"
        "    public async Task<string?> GetUserNameAsync(string userId)\n"
        "    {\n"
        "        await Task.CompletedTask;\n"
        "        return userId;\n"
        "    }\n"
        "\n"
        "    public async Task<bool> IsInRoleAsync(string userId, string role)\n"
        "    {\n"
        "        await Task.CompletedTask;\n"
        "        return role == \"Admin\";\n"
        "    }\n"
        "\n"
        "    public Result Delete(IdentityResult result)\n"
        "    {\n"
        "        return result.ToApplicationResult();\n"
        "    }\n"
        "}\n"
    ),
    "src/Infrastructure/Data/ApplicationDbContextInitialiser.cs": (
        "using Microsoft.Extensions.DependencyInjection;\n"
        "\n"
        "namespace CleanArchitecture.Infrastructure.Data;\n"
        "\n"
        "public class ApplicationDbContextInitialiser\n"
        "{\n"
        "    public string DependencyInjection { get; } = string.Empty;\n"
        "    public void Seed(object services) { _ = services.ToString(); }\n"
        "}\n"
    ),
    "src/Infrastructure/DependencyInjection.cs": (
        "using CleanArchitecture.Application.Common.Interfaces;\n"
        "using CleanArchitecture.Infrastructure.Identity;\n"
        "\n"
        "namespace Microsoft.Extensions.DependencyInjection;\n"
        "\n"
        "public static class DependencyInjection\n"
        "{\n"
        "    public static void AddInfrastructureServices(this IHostApplicationBuilder builder)\n"
        "    {\n"
        "        builder.Services.AddTransient<IIdentityService, IdentityService>();\n"
        "    }\n"
        "}\n"
    ),
    "src/Web/Program.cs": (
        "var builder = WebApplication.CreateBuilder(args);\n"
        "builder.AddApplicationServices();\n"
        "builder.AddInfrastructureServices();\n"
    ),
    "tests/Application.UnitTests/Common/Behaviours/RequestLoggerTests.cs": (
        "using CleanArchitecture.Application.Common.Interfaces;\n"
        "\n"
        "namespace CleanArchitecture.Application.UnitTests.Common.Behaviours;\n"
        "\n"
        "public class RequestLoggerTests\n"
        "{\n"
        "    private Mock<IIdentityService> _identityService = null!;\n"
        "\n"
        "    public void Setup()\n"
        "    {\n"
        "        _identityService = new Mock<IIdentityService>();\n"
        "        _identityService.Verify(i => i.GetUserNameAsync(\"u1\"));\n"
        "    }\n"
        "}\n"
    ),
}


class CSharpIssue225Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.root = Path(os.path.realpath(folder.name))
        _git(cls.root, "init", "-q")
        _write(cls.root, CLEAN_ARCH_MINI)
        _git(cls.root, "add", ".")
        _git(cls.root, "commit", "-q", "-m", "initial")
        init_res = _run(cls.root, "init", ".")
        assert init_res.returncode == 0, init_res.stderr
        build_res = _run(cls.root, "build", ".")
        assert build_res.returncode == 0, build_res.stderr

    def test_use_positions_for_types_and_methods(self) -> None:
        """/* REQ-CSHARP-013: C# files provide exact (file, line, column, kind) use positions for types, interfaces, and method calls via `csharp_use_positions` and `usages`, including bare method names and Mock<T> lambda calls. */"""
        sample_path = self.root / "src/Application/Common/Behaviours/LoggingBehaviour.cs"
        positions = csharp_use_positions(str(sample_path), sample_path.read_text(encoding="utf-8"))
        self.assertTrue(any(u.get("member") == "GetUserNameAsync" and u["path"] == ["IIdentityService"] for u in positions))

        iface_usages = json.loads(_run(self.root, "usages", "IIdentityService", "--json").stdout)["usages"]
        rows = iface_usages["rows"]
        self.assertGreaterEqual(len(rows), 6)
        self.assertTrue(all(row["line"] > 0 and row["column"] > 0 for row in rows), rows)
        by_file_kind = {(row["file"], row["kind"]) for row in rows}
        self.assertIn(("src/Infrastructure/Identity/IdentityService.cs", "extends"), by_file_kind)
        self.assertIn(("src/Application/Common/Behaviours/LoggingBehaviour.cs", "type"), by_file_kind)
        self.assertIn(("src/Infrastructure/DependencyInjection.cs", "type"), by_file_kind)

        method_usages = json.loads(_run(self.root, "usages", "IIdentityService.GetUserNameAsync", "--json").stdout)["usages"]
        self.assertEqual(5, method_usages["line"])
        called_files = {row["file"] for row in method_usages["rows"]}
        self.assertEqual(
            {
                "src/Application/Common/Behaviours/LoggingBehaviour.cs",
                "tests/Application.UnitTests/Common/Behaviours/RequestLoggerTests.cs",
            },
            called_files,
        )

        role_usages = json.loads(_run(self.root, "usages", "IIdentityService.IsInRoleAsync", "--json").stdout)["usages"]
        self.assertEqual(7, role_usages["line"])
        self.assertIn(
            "src/Application/Common/Behaviours/AuthorizationBehaviour.cs",
            {row["file"] for row in role_usages["rows"]},
        )

        bare = json.loads(_run(self.root, "usages", "GetUserNameAsync", "--json").stdout)["usages"]
        candidates = {(c["target"], c["line"]) for c in bare["candidates"]}
        self.assertEqual(
            {
                ("src/Application/Common/Interfaces/IIdentityService.cs::IIdentityService.GetUserNameAsync", 5),
                ("src/Infrastructure/Identity/IdentityService.cs::IdentityService.GetUserNameAsync", 8),
            },
            candidates,
        )

    def test_individual_method_spans_for_find_function_source_and_diff(self) -> None:
        """/* REQ-CSHARP-014: C# indexes individual method spans for both concrete types and interfaces so `find_function`, `source`, and `diff_functions` report exact method lines rather than the enclosing type. */"""
        found_get = _run(self.root, "find_function", "GetUserNameAsync").stdout
        self.assertIn("IIdentityService.GetUserNameAsync :line 5", found_get)
        self.assertIn("IdentityService.GetUserNameAsync :line 8", found_get)

        found_role = _run(self.root, "find_function", "IsInRoleAsync").stdout
        self.assertIn("IIdentityService.IsInRoleAsync :line 7", found_role)
        self.assertIn("IdentityService.IsInRoleAsync :line 14", found_role)

        src = _run(
            self.root,
            "source",
            "src/Infrastructure/Identity/IdentityService.cs::IdentityService.GetUserNameAsync",
        ).stdout
        self.assertIn(":first 8 :last 13", src)
        self.assertIn("GetUserNameAsync(string userId)", src)
        self.assertNotIn("IsInRoleAsync", src)

        # Edit a single line inside GetUserNameAsync and verify diff_functions reports the method, not the class.
        svc_path = self.root / "src/Infrastructure/Identity/IdentityService.cs"
        original = svc_path.read_text(encoding="utf-8")
        try:
            svc_path.write_text(original.replace("return userId;", "return userId.Trim();"), encoding="utf-8")
            diff_out = _run(self.root, "diff_functions", "HEAD").stdout
            self.assertIn("IdentityService.GetUserNameAsync :kind fn :line 8", diff_out)
            self.assertNotIn("IdentityService :kind cls", diff_out)
        finally:
            svc_path.write_text(original, encoding="utf-8")

    def test_extension_methods_emit_import_edges_and_call_usages(self) -> None:
        """/* REQ-CSHARP-015: C# extension methods (`this T ...` in a static class) resolve `receiver.ExtMethod(...)` calls in scope (including via implicit/global usings) to `IMPORTS` edges and method call usages. */"""
        app_di = json.loads(_run(self.root, "impact", "src/Application/DependencyInjection.cs", "--json").stdout)["impact"][0]
        self.assertEqual(["src/Web/Program.cs"], [r["file"] for r in app_di["rows"]])

        ext = json.loads(_run(self.root, "impact", "src/Infrastructure/Identity/IdentityResultExtensions.cs", "--json").stdout)["impact"][0]
        self.assertIn("src/Infrastructure/Identity/IdentityService.cs", {r["file"] for r in ext["rows"]})

        ext_usages = json.loads(_run(self.root, "usages", "ToApplicationResult", "--json").stdout)["usages"]
        self.assertEqual("IdentityResultExtensions.ToApplicationResult", ext_usages["symbol"])
        self.assertEqual(
            {"src/Infrastructure/Identity/IdentityService.cs"},
            {r["file"] for r in ext_usages["rows"]},
        )

    def test_no_false_positive_imports_from_usings_or_members(self) -> None:
        """/* REQ-CSHARP-016: C# `_referenced_type_names` excludes `using` directive segments, namespace declarations, member declaration names, and non-type RHS member accesses so unrelated files never gain bogus `IMPORTS` edges. */"""
        infra_di = json.loads(_run(self.root, "impact", "src/Infrastructure/DependencyInjection.cs", "--json").stdout)["impact"][0]
        dependents = {r["file"] for r in infra_di["rows"]}
        self.assertIn("src/Web/Program.cs", dependents)
        self.assertNotIn("src/Infrastructure/Data/ApplicationDbContextInitialiser.cs", dependents)

    def test_nested_types_indexed_and_resolvable(self) -> None:
        """/* REQ-CSHARP-017: C# nested types (`class`, `record`, `struct`, `enum`, `interface`) are recursively indexed in `_declarations()` and resolvable via `find_type` and `Outer.Inner` references. */"""
        found = _run(self.root, "find_type", "Mapping").stdout
        self.assertIn("LookupDto::LookupDto.Mapping :line 7", found)
        self.assertIn("(:bases Profile)", found)

        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(os.path.realpath(directory))
            _write(tmp, {
                "Models/Outer.cs": (
                    "namespace Demo.Models;\n"
                    "public class Outer\n"
                    "{\n"
                    "    public record Inner(int Value);\n"
                    "    public enum Kind { One, Two }\n"
                    "}\n"
                ),
                "Api/Consumer.cs": (
                    "using Demo.Models;\n"
                    "namespace Demo.Api;\n"
                    "public class Consumer\n"
                    "{\n"
                    "    public Outer.Inner Build() => new Outer.Inner(1);\n"
                    "}\n"
                ),
            })
            self.assertEqual(
                ("Demo.Models.Outer", "Demo.Models.Outer.Inner", "Demo.Models.Outer.Kind"),
                declared_csharp_types((tmp / "Models/Outer.cs").read_text(encoding="utf-8")),
            )
            res_build = _run(tmp, "build", ".")
            self.assertEqual(0, res_build.returncode, res_build.stderr)
            inner_usages = json.loads(_run(tmp, "usages", "Outer.Inner", "--json").stdout)["usages"]
            self.assertEqual("cls", inner_usages["kind"])
            self.assertEqual({"Api/Consumer.cs"}, {r["file"] for r in inner_usages["rows"]})

    def test_di_interface_implementation_impact_propagation(self) -> None:
        """/* REQ-CSHARP-018: `impact` and `affected-tests` on a C# concrete implementation file propagate through its implemented local interfaces (`:basis implements-interface`) to discover DI callers and tests, while test fakes do not propagate back to production. */"""
        impact = json.loads(_run(self.root, "impact", "src/Infrastructure/Identity/IdentityService.cs", "--json").stdout)["impact"][0]
        rows = {r["file"]: (r["depth"], r.get("basis", "source")) for r in impact["rows"]}
        self.assertEqual((1, "source"), rows["src/Infrastructure/DependencyInjection.cs"])
        self.assertEqual((1, "implements-interface"), rows["src/Application/Common/Behaviours/LoggingBehaviour.cs"])
        self.assertEqual((1, "implements-interface"), rows["src/Application/Common/Behaviours/AuthorizationBehaviour.cs"])
        self.assertEqual((1, "implements-interface"), rows["tests/Application.UnitTests/Common/Behaviours/RequestLoggerTests.cs"])
        self.assertEqual(
            ("impact-implements-interface", [
                "src/Infrastructure/Identity/IdentityService.cs",
                "src/Application/Common/Interfaces/IIdentityService.cs",
            ]),
            (impact["note"]["fact"], impact["note"]["args"]),
        )
        self.assertEqual(
            [
                "src/Infrastructure/Identity/IdentityService.cs",
                "src/Application/Common/Interfaces/IIdentityService.cs",
            ],
            impact["read_first"][:2],
        )

        tests_only = json.loads(
            _run(self.root, "impact", "src/Infrastructure/Identity/IdentityService.cs", "--only", "tests", "--json").stdout
        )["impact"][0]
        self.assertEqual(
            ["tests/Application.UnitTests/Common/Behaviours/RequestLoggerTests.cs"],
            [r["file"] for r in tests_only["rows"]],
        )

        affected = json.loads(
            _run(self.root, "affected-tests", "src/Infrastructure/Identity/IdentityService.cs", "--json").stdout
        )
        self.assertEqual(
            ["tests/Application.UnitTests/Common/Behaviours/RequestLoggerTests.cs"],
            affected["direct"],
        )

    def test_fully_qualified_refs_and_msbuild_using_include_remove(self) -> None:
        """/* REQ-CSHARP-019: Fully-qualified C# type references without `using` and MSBuild `<Using Include>` / `<Using Remove>` in `.csproj` and `Directory.Build.props` emit accurate `IMPORTS` edges. */"""
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(os.path.realpath(directory))
            _write(tmp, {
                "Directory.Build.props": (
                    "<Project>\n"
                    "  <ItemGroup>\n"
                    '    <Using Include="Demo.PropsNs" />\n'
                    '    <Using Include="Demo.RemovedNs" />\n'
                    "  </ItemGroup>\n"
                    "</Project>\n"
                ),
                "App.csproj": (
                    '<Project Sdk="Microsoft.NET.Sdk">\n'
                    "  <ItemGroup>\n"
                    '    <Using Include="Demo.Shared" />\n'
                    '    <Using Remove="Demo.RemovedNs" />\n'
                    "  </ItemGroup>\n"
                    "</Project>\n"
                ),
                "Domain/Money.cs": "namespace Demo.Domain;\npublic sealed record Money(decimal Amount);\n",
                "Shared/Clock.cs": "namespace Demo.Shared;\npublic sealed class Clock { public static int Now() => 0; }\n",
                "Props/FeatureFlag.cs": "namespace Demo.PropsNs;\npublic sealed class FeatureFlag { public static bool On() => true; }\n",
                "Removed/Hidden.cs": "namespace Demo.RemovedNs;\npublic sealed class Hidden { public static int X() => 1; }\n",
                "Api/Endpoint.cs": (
                    "namespace Demo.Api;\n"
                    "public sealed class Endpoint\n"
                    "{\n"
                    "    public Demo.Domain.Money Price { get; } = new(10m);\n"
                    "    public int Ts() => Clock.Now();\n"
                    "    public bool Flag() => FeatureFlag.On();\n"
                    "    public int NoEdge() => Hidden.X();\n"
                    "}\n"
                ),
            })
            results = [
                parse_csharp_treesitter(str(tmp / p), (tmp / p).read_text(encoding="utf-8"), tmp.name, (tmp / p).stat().st_mtime)
                for p in ("Domain/Money.cs", "Shared/Clock.cs", "Props/FeatureFlag.cs", "Removed/Hidden.cs", "Api/Endpoint.cs")
            ]
            graph_result = build_graph(results, str(tmp))
            self.assertIsInstance(graph_result, Ok)
            assert isinstance(graph_result, Ok)
            imports = {
                (edge["source"], edge["target"])
                for edge in graph_result.value.edges
                if edge["type"] == "IMPORTS"
            }
            self.assertEqual(
                {
                    ("Api/Endpoint", "Domain/Money"),
                    ("Api/Endpoint", "Shared/Clock"),
                    ("Api/Endpoint", "Props/FeatureFlag"),
                },
                imports,
            )

    def test_dotnet_interfaces_folder_layer_and_report_dedup(self) -> None:
        """/* REQ-CSHARP-020: `.NET` `Interfaces/` folders nested under `Application/`, `Domain/`, or `Common/` stay inside their enclosing layer rather than presentation `interface`, and `REPORT.md` deduplicates `(from, to, rule)` violation rows across `imports` and `data-flow` edges. */"""
        library = load_library()
        paths = (
            "CleanArchitecture.sln",
            "src/Domain/Entities/TodoItem.cs",
            "src/Domain/Entities/TodoList.cs",
            "src/Domain/Interfaces/IDomainRepo.cs",
            "src/Application/Common/Interfaces/IIdentityService.cs",
            "src/Application/Common/Interfaces/IApplicationDbContext.cs",
            "src/Application/Common/Behaviours/LoggingBehaviour.cs",
            "src/Application/TodoItems/CreateTodoItem.cs",
            "src/Infrastructure/Data/AppDbContext.cs",
            "src/Infrastructure/Identity/IdentityService.cs",
            "src/Infrastructure/DependencyInjection.cs",
            "src/Web/Endpoints/TodoItems.cs",
            "src/Web/Program.cs",
        )
        plan = detect_plan(paths, lambda _p: None, library)
        part = plan.parts[0]
        self.assertEqual("onion-clean", part.style)
        interface_folders = [lf.folder for lf in part.layers if lf.layer == "interface"]
        self.assertNotIn("Interfaces", interface_folders)
        self.assertEqual("application", label_file("src/Application/Common/Interfaces/IIdentityService.cs", plan, library).layer)
        self.assertEqual("domain", label_file("src/Domain/Interfaces/IDomainRepo.cs", plan, library).layer)
        self.assertEqual("interface", label_file("src/Web/Endpoints/TodoItems.cs", plan, library).layer)

        # Also verify top-level presentation `interfaces/` folder still maps to `interface`.
        top_paths = (
            "package.json",
            "src/domain/order.ts",
            "src/domain/item.ts",
            "src/domain/customer.ts",
            "src/application/place_order.ts",
            "src/application/cancel_order.ts",
            "src/application/list_orders.ts",
            "src/interfaces/order_controller.ts",
            "src/interfaces/http_adapter.ts",
            "src/interfaces/presenter.ts",
            "src/infrastructure/order_repo.ts",
            "src/infrastructure/db.ts",
            "src/infrastructure/mailer.ts",
        )
        top_plan = detect_plan(top_paths, lambda _p: None, library)
        self.assertEqual("onion-clean", top_plan.parts[0].style)
        self.assertEqual("interface", label_file("src/interfaces/order_controller.ts", top_plan, library).layer)

        # Verify REPORT.md deduplicates `(from, to, rule)` rows when both `imports` and `data-flow` edges exist.
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(os.path.realpath(directory))
            _write(tmp, {
                "App.csproj": '<Project Sdk="Microsoft.NET.Sdk"></Project>\n',
                "src/Domain/Entities/Order.cs": "namespace Shop.Domain.Entities;\npublic class Order { public int Id { get; set; } }\n",
                "src/Domain/Entities/Item.cs": "namespace Shop.Domain.Entities;\npublic class Item { public int Id { get; set; } }\n",
                "src/Domain/Entities/Customer.cs": "namespace Shop.Domain.Entities;\npublic class Customer { public int Id { get; set; } }\n",
                "src/Application/UseCases/PlaceOrder.cs": (
                    "using Shop.Infrastructure.Validation;\n"
                    "namespace Shop.Application.UseCases;\n"
                    "public class PlaceOrder { public OrderValidator Validator { get; } = new(); }\n"
                ),
                "src/Application/UseCases/CancelOrder.cs": (
                    "using Shop.Domain.Entities;\n"
                    "namespace Shop.Application.UseCases;\n"
                    "public class CancelOrder { public Order? Target { get; set; } }\n"
                ),
                "src/Application/UseCases/ListOrders.cs": (
                    "using Shop.Domain.Entities;\n"
                    "namespace Shop.Application.UseCases;\n"
                    "public class ListOrders { public Item? First { get; set; } }\n"
                ),
                "src/Infrastructure/Validation/OrderValidator.cs": (
                    "using FluentValidation;\n"
                    "namespace Shop.Infrastructure.Validation;\n"
                    "public class OrderValidator : AbstractValidator<object> {}\n"
                ),
                "src/Infrastructure/Data/OrderRepo.cs": (
                    "using Shop.Domain.Entities;\n"
                    "namespace Shop.Infrastructure.Data;\n"
                    "public class OrderRepo { public Order? Find() => null; }\n"
                ),
                "src/Infrastructure/Data/ItemRepo.cs": (
                    "using Shop.Domain.Entities;\n"
                    "namespace Shop.Infrastructure.Data;\n"
                    "public class ItemRepo { public Item? Find() => null; }\n"
                ),
                "src/Web/Controllers/OrderController.cs": (
                    "using Shop.Application.UseCases;\n"
                    "namespace Shop.Web.Controllers;\n"
                    "public class OrderController { public PlaceOrder? Handler { get; set; } }\n"
                ),
                "src/Web/Controllers/ItemController.cs": (
                    "using Shop.Application.UseCases;\n"
                    "namespace Shop.Web.Controllers;\n"
                    "public class ItemController { public ListOrders? Handler { get; set; } }\n"
                ),
                "src/Web/Program.cs": "public class Program {}\n",
            })
            self.assertEqual(0, _run(tmp, "init", ".").returncode)
            self.assertEqual(0, _run(tmp, "build", ".").returncode)
            index_text = (tmp / ".wingbox" / "index.sexp").read_text(encoding="utf-8")
            self.assertIn("(data-flow ", index_text)
            report = (tmp / ".wingbox" / "REPORT.md").read_text(encoding="utf-8")
            violation_rows = [
                line for line in report.splitlines()
                if "`src/Application/UseCases/PlaceOrder.cs`" in line and "`src/Infrastructure/Validation/OrderValidator.cs`" in line
            ]
            self.assertEqual(1, len(violation_rows), violation_rows)


if __name__ == "__main__":
    unittest.main()
