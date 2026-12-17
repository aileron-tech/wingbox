#!/usr/bin/env python3
"""Verify that a Wingbox release is complete on PyPI, GitHub Releases, and locally.

    python3 tools/verify_release.py [X.Y.Z] [options]

Default version is read from pyproject.toml. Checks run against the live release:

1. PyPI JSON for `wingbox` at X.Y.Z lists both the source archive and the wheel.
2. GitHub Release `vX.Y.Z` is published and holds `SHA256SUMS`,
   `wingbox-X.Y.Z.cdx.json`, the source archive, and the wheel.
3. Both PyPI SHA-256 digests match the lines of GitHub Release `SHA256SUMS`
   byte for byte.
4. A clean ephemeral install from PyPI via `uvx --refresh --from wingbox==X.Y.Z`
   reports `wingbox X.Y.Z`, builds a small fixture graph, answers `impact`,
   and answers `surfaces --help`.
5. Optional `--upgrade-local` runs `pipx install --force wingbox==X.Y.Z` and
   checks `wingbox --version`.
6. Ecosystem checks (PASS or WARN; FAIL with `--strict-optional`):
   `wingbox-http` on PyPI, `.mcpb` assets on GitHub Release, official MCP
   Registry listing, and the Homebrew tap formula.

Standard library only; uses `curl`, `gh`, `uvx`, and (with `--upgrade-local`)
`pipx` as subprocesses so the file imports no network module (REQ-SEC-001).
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

REPO = Path(__file__).resolve().parents[1]
DEFAULT_GITHUB_REPO = "aileron-tech/wingbox"
DEFAULT_HOMEBREW_REPO = "aileron-tech/homebrew-wingbox"
MCP_SERVER_NAME = "io.github.aileron-tech/wingbox"
MCP_REGISTRY_URL = (
    "https://registry.modelcontextprotocol.io/v0/servers"
    "?search=io.github.aileron-tech/wingbox&version=latest"
)
SUM_LINE = re.compile(r"^([0-9a-f]{64})  (\S+)$")
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:[A-Za-z0-9.+-]*)?$")


@dataclass(frozen=True)
class CommandResult:
    """Result of an external command invocation."""

    returncode: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class CheckResult:
    """Outcome of a single verification gate."""

    name: str
    status: str  # "PASS", "WARN", "FAIL", or "SKIP"
    detail: str
    blocking: bool = True


Runner = Callable[[list[str], Path | None], CommandResult]


def default_runner(command: list[str], cwd: Path | None = None) -> CommandResult:
    """Run an external command without shell expansion."""
    try:
        done = subprocess.run(
            command,
            cwd=str(cwd) if cwd is not None else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )
    except FileNotFoundError as exc:
        return CommandResult(127, "", f"command not found: {command[0]} ({exc})")
    except subprocess.TimeoutExpired:
        return CommandResult(124, "", f"command timed out: {' '.join(command)}")
    return CommandResult(done.returncode, done.stdout, done.stderr)


def project_version(repo: Path = REPO) -> str:
    """Read [project].version from pyproject.toml."""
    return tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]


def normalized_prefix(package: str, version: str) -> str:
    """File prefix used by sdist and wheel filenames (PEP 625 / PEP 427)."""
    return f"{re.sub(r'[-_.]+', '_', package).lower()}-{version}"


def parse_sha256sums(text: str) -> dict[str, str]:
    """Parse a SHA256SUMS document into {filename: sha256_hex}."""
    parsed: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        match = SUM_LINE.match(stripped)
        if match is None:
            raise ValueError(f"malformed SHA256SUMS line: {stripped}")
        digest, filename = match[1], match[2]
        parsed[filename] = digest
    return parsed


def extract_pypi_files(payload: dict, package: str, version: str) -> tuple[bool, dict[str, str], str]:
    """Check that PyPI JSON lists both sdist and wheel for `package` at `version`."""
    info = payload.get("info") or {}
    reported = info.get("version")
    if reported != version:
        return False, {}, f"PyPI info.version is {reported!r}, expected {version!r}"
    urls = payload.get("urls") or []
    prefix = normalized_prefix(package, version)
    expected_sdist = f"{prefix}.tar.gz"
    expected_wheel = f"{prefix}-py3-none-any.whl"
    found: dict[str, str] = {}
    types: set[str] = set()
    for entry in urls:
        filename = str(entry.get("filename") or "")
        packagetype = str(entry.get("packagetype") or "")
        digest = str(((entry.get("digests") or {}).get("sha256")) or "")
        if filename and len(digest) == 64:
            found[filename] = digest
        if packagetype:
            types.add(packagetype)
    missing = [name for name in (expected_sdist, expected_wheel) if name not in found]
    if missing:
        return False, found, f"missing PyPI files for {package}=={version}: {', '.join(missing)}"
    if not {"sdist", "bdist_wheel"} <= types:
        return False, found, f"incomplete packagetypes for {package}=={version}: {sorted(types)}"
    return True, {expected_sdist: found[expected_sdist], expected_wheel: found[expected_wheel]}, (
        f"PyPI {package}=={version} has sdist and wheel"
    )


def verify_sha256_match(pypi_files: dict[str, str], checksums: dict[str, str]) -> tuple[bool, str]:
    """Compare PyPI SHA-256 digests against GitHub Release SHA256SUMS."""
    if not pypi_files:
        return False, "no PyPI file digests available to compare"
    mismatches: list[str] = []
    for filename, pypi_digest in sorted(pypi_files.items()):
        release_digest = checksums.get(filename)
        if release_digest is None:
            mismatches.append(f"{filename} missing from SHA256SUMS")
        elif release_digest != pypi_digest:
            mismatches.append(f"{filename} digest mismatch (PyPI {pypi_digest[:12]} != release {release_digest[:12]})")
    if mismatches:
        return False, "; ".join(mismatches)
    return True, f"SHA-256 exact match for {', '.join(sorted(pypi_files))}"


def check_release_assets(
    release: dict,
    version: str,
    *,
    strict_optional: bool = False,
) -> tuple[CheckResult, CheckResult]:
    """Verify required GitHub Release assets and optional .mcpb extension assets."""
    tag = str(release.get("tagName") or "")
    expected_tag = f"v{version}"
    if tag != expected_tag:
        return (
            CheckResult("github-release", "FAIL", f"release tag is {tag!r}, expected {expected_tag!r}", True),
            CheckResult("github-mcpb", "SKIP", "skipped because release tag check failed", strict_optional),
        )
    if release.get("isDraft"):
        return (
            CheckResult("github-release", "FAIL", f"release {expected_tag} is still a draft", True),
            CheckResult("github-mcpb", "SKIP", "skipped because release is a draft", strict_optional),
        )
    names = {str(asset.get("name") or "") for asset in (release.get("assets") or [])}
    required = [
        "SHA256SUMS",
        f"wingbox-{version}.cdx.json",
        f"wingbox-{version}.tar.gz",
        f"wingbox-{version}-py3-none-any.whl",
    ]
    missing = [name for name in required if name not in names]
    if missing:
        core = CheckResult("github-release", "FAIL", f"missing assets on {expected_tag}: {', '.join(missing)}", True)
    else:
        core = CheckResult(
            "github-release",
            "PASS",
            f"release {expected_tag} has SHA256SUMS, SBOM, sdist, and wheel",
            True,
        )
    mcpb_expected = [f"wingbox-{version}.mcpb", "wingbox.mcpb"]
    mcpb_missing = [name for name in mcpb_expected if name not in names]
    if mcpb_missing:
        status = "FAIL" if strict_optional else "WARN"
        mcpb = CheckResult(
            "github-mcpb",
            status,
            f"missing .mcpb assets on {expected_tag}: {', '.join(mcpb_missing)}",
            strict_optional,
        )
    else:
        mcpb = CheckResult("github-mcpb", "PASS", f"release {expected_tag} has both .mcpb assets", strict_optional)
    return core, mcpb


def check_mcp_registry_payload(
    payload: dict,
    version: str,
    *,
    strict_optional: bool = False,
) -> CheckResult:
    """Check official MCP Registry response for io.github.aileron-tech/wingbox at `version`."""
    servers = payload.get("servers") or []
    found_versions: list[str] = []
    for item in servers:
        server = item.get("server") if isinstance(item, dict) and "server" in item else item
        meta = item.get("_meta") if isinstance(item, dict) else None
        if not isinstance(server, dict):
            continue
        if server.get("name") != MCP_SERVER_NAME:
            continue
        ver = str(server.get("version") or "")
        status = ""
        if isinstance(meta, dict):
            official = meta.get("io.modelcontextprotocol.registry/official") or {}
            if isinstance(official, dict):
                status = str(official.get("status") or "")
        if not status:
            status = str(server.get("status") or "active")
        found_versions.append(f"{ver} ({status})")
        if ver == version and status == "active":
            return CheckResult("mcp-registry", "PASS", f"{MCP_SERVER_NAME} {version} is active", strict_optional)
    status_code = "FAIL" if strict_optional else "WARN"
    detail = (
        f"MCP Registry latest is {', '.join(found_versions)}, expected {version} (active)"
        if found_versions
        else f"{MCP_SERVER_NAME} not found in MCP Registry response"
    )
    return CheckResult("mcp-registry", status_code, detail, strict_optional)


def check_homebrew_formula(
    formula_text: str,
    version: str,
    *,
    strict_optional: bool = False,
) -> CheckResult:
    """Check that the Homebrew formula references wingbox at `version`."""
    tarball = f"wingbox-{version}.tar.gz"
    wheel = f"wingbox-{version}-py3-none-any.whl"
    version_line = f'version "{version}"'
    if version_line in formula_text or wheel in formula_text or tarball in formula_text:
        return CheckResult("homebrew-tap", "PASS", f"Formula/wingbox.rb references {version}", strict_optional)
    found = re.search(r'^\s*version\s+"([^"]+)"', formula_text, re.M) or re.search(
        r"wingbox-(\d+\.\d+\.\d+)(?:-py3-none-any\.whl|\.tar\.gz)", formula_text
    )
    current = found[1] if found else "unknown"
    status = "FAIL" if strict_optional else "WARN"
    return CheckResult(
        "homebrew-tap",
        status,
        f"Formula/wingbox.rb is at {current}, expected {version}",
        strict_optional,
    )


def _curl_text(url: str, runner: Runner) -> tuple[bool, str]:
    res = runner(["curl", "-fsS", "--max-time", "20", "-H", "Cache-Control: no-cache", url], None)
    if res.returncode != 0:
        err = (res.stderr or res.stdout).strip() or f"exit {res.returncode}"
        return False, err
    return True, res.stdout


def _check_pypi_package(
    package: str,
    version: str,
    runner: Runner,
    *,
    blocking: bool,
) -> tuple[CheckResult, dict[str, str]]:
    name = f"pypi-{package}"
    url = f"https://pypi.org/pypi/{package}/{version}/json"
    ok, body = _curl_text(url, runner)
    if not ok:
        status = "FAIL" if blocking else "WARN"
        return CheckResult(name, status, f"failed to fetch {url}: {body}", blocking), {}
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        status = "FAIL" if blocking else "WARN"
        return CheckResult(name, status, f"invalid JSON from {url}: {exc}", blocking), {}
    valid, files, detail = extract_pypi_files(payload, package, version)
    status = "PASS" if valid else ("FAIL" if blocking else "WARN")
    return CheckResult(name, status, detail, blocking), files


def _check_uvx_install(version: str, runner: Runner) -> CheckResult:
    """Run an isolated PyPI install + smoke test via uvx."""
    ver_cmd = ["uvx", "--refresh", "--from", f"wingbox=={version}", "wingbox", "--version"]
    ver_res = runner(ver_cmd, None)
    if ver_res.returncode != 0 or f"wingbox {version}" not in (ver_res.stdout + ver_res.stderr):
        detail = (ver_res.stderr or ver_res.stdout).strip() or f"exit {ver_res.returncode}"
        return CheckResult("pypi-install", "FAIL", f"uvx --version failed: {detail}", True)

    with tempfile.TemporaryDirectory(prefix="wingbox-verify-") as tmp:
        root = Path(tmp)
        (root / "a.py").write_text("def greet(name: str) -> str:\n    return name\n", encoding="utf-8")
        (root / "b.py").write_text("from a import greet\n\ndef run() -> str:\n    return greet('ok')\n", encoding="utf-8")

        build_res = runner(["uvx", "--from", f"wingbox=={version}", "wingbox", "build", str(root)], root)
        if build_res.returncode != 0:
            detail = (build_res.stderr or build_res.stdout).strip() or f"exit {build_res.returncode}"
            return CheckResult("pypi-install", "FAIL", f"uvx build failed: {detail}", True)

        impact_res = runner(["uvx", "--from", f"wingbox=={version}", "wingbox", "impact", "a.py", "--root", str(root)], root)
        if impact_res.returncode != 0 or "b" not in impact_res.stdout:
            detail = (impact_res.stderr or impact_res.stdout).strip() or f"exit {impact_res.returncode}"
            return CheckResult("pypi-install", "FAIL", f"uvx impact failed: {detail}", True)

        surf_res = runner(["uvx", "--from", f"wingbox=={version}", "wingbox", "surfaces", "--help"], root)
        if surf_res.returncode != 0:
            detail = (surf_res.stderr or surf_res.stdout).strip() or f"exit {surf_res.returncode}"
            return CheckResult("pypi-install", "FAIL", f"uvx surfaces --help failed: {detail}", True)

    return CheckResult(
        "pypi-install",
        "PASS",
        f"uvx wingbox=={version} verified (--version, build, impact, surfaces --help)",
        True,
    )


def _check_local_upgrade(version: str, runner: Runner) -> CheckResult:
    """Reinstall local persistent wingbox via pipx from PyPI and verify --version."""
    install_res = runner(["pipx", "install", "--force", f"wingbox=={version}"], None)
    if install_res.returncode != 0:
        detail = (install_res.stderr or install_res.stdout).strip() or f"exit {install_res.returncode}"
        return CheckResult("local-upgrade", "FAIL", f"pipx install failed: {detail}", True)
    ver_res = runner(["wingbox", "--version"], None)
    if ver_res.returncode != 0 or f"wingbox {version}" not in (ver_res.stdout + ver_res.stderr):
        detail = (ver_res.stderr or ver_res.stdout).strip() or f"exit {ver_res.returncode}"
        return CheckResult("local-upgrade", "FAIL", f"local wingbox --version mismatch: {detail}", True)
    return CheckResult("local-upgrade", "PASS", f"pipx installed wingbox {version} locally", True)


def verify_release(
    version: str,
    *,
    github_repo: str = DEFAULT_GITHUB_REPO,
    homebrew_repo: str = DEFAULT_HOMEBREW_REPO,
    skip_install: bool = False,
    skip_optional: bool = False,
    strict_optional: bool = False,
    upgrade_local: bool = False,
    runner: Runner = default_runner,
) -> list[CheckResult]:
    """Run all release verification gates for `version` and return their results."""
    if not VERSION_RE.match(version):
        return [CheckResult("version", "FAIL", f"invalid version string: {version!r}", True)]

    results: list[CheckResult] = []

    pypi_check, pypi_files = _check_pypi_package("wingbox", version, runner, blocking=True)
    results.append(pypi_check)

    gh_res = runner(
        ["gh", "release", "view", f"v{version}", "--repo", github_repo, "--json", "tagName,isDraft,assets"],
        None,
    )
    mcpb_check: CheckResult | None = None
    if gh_res.returncode != 0:
        detail = (gh_res.stderr or gh_res.stdout).strip() or f"exit {gh_res.returncode}"
        results.append(CheckResult("github-release", "FAIL", f"gh release view v{version} failed: {detail}", True))
        results.append(CheckResult("sha256-match", "FAIL", "skipped because GitHub release check failed", True))
    else:
        try:
            release_data = json.loads(gh_res.stdout)
        except json.JSONDecodeError as exc:
            results.append(CheckResult("github-release", "FAIL", f"invalid gh release JSON: {exc}", True))
            results.append(CheckResult("sha256-match", "FAIL", "skipped because GitHub release JSON failed", True))
        else:
            rel_check, mcpb_check = check_release_assets(release_data, version, strict_optional=strict_optional)
            results.append(rel_check)
            sums_res = runner(
                ["gh", "release", "download", f"v{version}", "--repo", github_repo, "--pattern", "SHA256SUMS", "--output", "-"],
                None,
            )
            if sums_res.returncode != 0:
                detail = (sums_res.stderr or sums_res.stdout).strip() or f"exit {sums_res.returncode}"
                results.append(CheckResult("sha256-match", "FAIL", f"failed to download SHA256SUMS: {detail}", True))
            else:
                try:
                    checksums = parse_sha256sums(sums_res.stdout)
                except ValueError as exc:
                    results.append(CheckResult("sha256-match", "FAIL", str(exc), True))
                else:
                    matched, detail = verify_sha256_match(pypi_files, checksums)
                    results.append(CheckResult("sha256-match", "PASS" if matched else "FAIL", detail, True))

    if skip_install:
        results.append(CheckResult("pypi-install", "SKIP", "skipped via --skip-install", True))
    else:
        results.append(_check_uvx_install(version, runner))

    if upgrade_local:
        results.append(_check_local_upgrade(version, runner))

    if not skip_optional:
        http_check, _ = _check_pypi_package("wingbox-http", version, runner, blocking=strict_optional)
        results.append(http_check)
        if mcpb_check is not None:
            results.append(mcpb_check)

        ok, body = _curl_text(MCP_REGISTRY_URL, runner)
        if not ok:
            status = "FAIL" if strict_optional else "WARN"
            results.append(CheckResult("mcp-registry", status, f"failed to query MCP Registry: {body}", strict_optional))
        else:
            try:
                mcp_payload = json.loads(body)
            except json.JSONDecodeError as exc:
                status = "FAIL" if strict_optional else "WARN"
                results.append(CheckResult("mcp-registry", status, f"invalid MCP Registry JSON: {exc}", strict_optional))
            else:
                results.append(check_mcp_registry_payload(mcp_payload, version, strict_optional=strict_optional))

        formula_url = f"https://raw.githubusercontent.com/{homebrew_repo}/main/Formula/wingbox.rb"
        ok, body = _curl_text(formula_url, runner)
        if not ok:
            status = "FAIL" if strict_optional else "WARN"
            results.append(CheckResult("homebrew-tap", status, f"failed to fetch {formula_url}: {body}", strict_optional))
        else:
            results.append(check_homebrew_formula(body, version, strict_optional=strict_optional))

    return results


def overall_ok(results: list[CheckResult]) -> bool:
    """Return True when no check has status FAIL."""
    return not any(item.status == "FAIL" for item in results)


def format_report(version: str, results: list[CheckResult]) -> str:
    """Format a plain ASCII table of verification results."""
    lines = [f"Wingbox release verification: {version}"]
    for item in results:
        lines.append(f"[{item.status:<4}] {item.name:<18} {item.detail}")
    verdict = "PASS" if overall_ok(results) else "FAIL"
    lines.append(f"Result: {verdict}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify a Wingbox release on PyPI, GitHub Releases, and via clean local install."
    )
    parser.add_argument("version", nargs="?", help="release version X.Y.Z (default: pyproject.toml)")
    parser.add_argument("--repo", default=DEFAULT_GITHUB_REPO, help="GitHub repository (default: %(default)s)")
    parser.add_argument(
        "--homebrew-repo",
        default=DEFAULT_HOMEBREW_REPO,
        help="Homebrew tap repository (default: %(default)s)",
    )
    parser.add_argument("--skip-install", action="store_true", help="skip the clean uvx install smoke test")
    parser.add_argument("--skip-optional", action="store_true", help="skip ecosystem checks (http, mcpb, MCP, Homebrew)")
    parser.add_argument("--strict-optional", action="store_true", help="fail if any ecosystem check warns")
    parser.add_argument(
        "--upgrade-local",
        action="store_true",
        help="also run `pipx install --force wingbox==X.Y.Z` and verify `wingbox --version`",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="print results as JSON")
    options = parser.parse_args(argv)

    version = options.version or project_version()
    results = verify_release(
        version,
        github_repo=options.repo,
        homebrew_repo=options.homebrew_repo,
        skip_install=options.skip_install,
        skip_optional=options.skip_optional,
        strict_optional=options.strict_optional,
        upgrade_local=options.upgrade_local,
    )
    if options.as_json:
        print(json.dumps({"version": version, "ok": overall_ok(results), "checks": [asdict(r) for r in results]}, indent=2))
    else:
        print(format_report(version, results))
    return 0 if overall_ok(results) else 1


if __name__ == "__main__":
    sys.exit(main())
