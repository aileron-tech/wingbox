#!/usr/bin/env node
// Copyright (c) 2026 Aileron Technologies SAS
// SPDX-License-Identifier: AGPL-3.0-only OR LicenseRef-Aileron-Commercial
//
// Thin CLI launcher for Wingbox.
// Fetches and SHA-256-verifies the official Python wheel from GitHub Releases
// on first run, installs it into an isolated local cache venv, and executes it.

import { createHash } from "node:crypto";
import { spawnSync } from "node:child_process";
import {
  existsSync,
  mkdirSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { homedir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const REPO = "aileron-tech/wingbox";
const BIN_DIR = dirname(fileURLToPath(import.meta.url));
const PKG_PATH = resolve(BIN_DIR, "..", "package.json");
const IS_WIN = process.platform === "win32";

function readVersion() {
  const raw = readFileSync(PKG_PATH, "utf8");
  const parsed = JSON.parse(raw);
  if (typeof parsed.version !== "string" || parsed.version.length === 0) {
    throw new Error(`Invalid version in ${PKG_PATH}`);
  }
  return parsed.version;
}

function defaultCacheRoot() {
  if (process.env.WINGBOX_CACHE_DIR) {
    return process.env.WINGBOX_CACHE_DIR;
  }
  if (process.env.XDG_CACHE_HOME) {
    return join(process.env.XDG_CACHE_HOME, "wingbox");
  }
  return join(homedir(), ".cache", "wingbox");
}

function parseChecksum(sha256SumsText, assetName) {
  for (const line of sha256SumsText.split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    const match = /^([0-9a-fA-F]{64})\s+\*?(.+)$/.exec(trimmed);
    if (match && match[2].trim() === assetName) {
      return match[1].toLowerCase();
    }
  }
  throw new Error(`Checksum entry for ${assetName} not found in SHA256SUMS`);
}

async function fetchBuffer(url) {
  const response = await fetch(url, {
    redirect: "follow",
    headers: { "User-Agent": "wingbox-bun-installer" },
  });
  if (!response.ok) {
    throw new Error(`Failed to download ${url} (HTTP ${response.status})`);
  }
  return Buffer.from(await response.arrayBuffer());
}

function commandExists(cmd) {
  const res = spawnSync(cmd, ["--version"], { stdio: "ignore" });
  return !res.error && res.status === 0;
}

function findPython311Plus() {
  const candidates = IS_WIN
    ? [
        ["py", ["-3.13"]],
        ["py", ["-3.12"]],
        ["py", ["-3.11"]],
        ["python", []],
        ["python3", []],
      ]
    : [
        ["python3.13", []],
        ["python3.12", []],
        ["python3.11", []],
        ["python3", []],
        ["python", []],
      ];

  for (const [cmd, prefix] of candidates) {
    const res = spawnSync(
      cmd,
      [...prefix, "-c", "import sys; print(sys.version_info >= (3, 11))"],
      { encoding: "utf8", stdio: "pipe" }
    );
    if (!res.error && res.status === 0 && res.stdout.trim() === "True") {
      return { cmd, prefix };
    }
  }
  return null;
}

function venvPaths(venvDir) {
  if (IS_WIN) {
    return {
      python: join(venvDir, "Scripts", "python.exe"),
      wingbox: join(venvDir, "Scripts", "wingbox.exe"),
    };
  }
  return {
    python: join(venvDir, "bin", "python"),
    wingbox: join(venvDir, "bin", "wingbox"),
  };
}

function runOrThrow(cmd, args, label) {
  const res = spawnSync(cmd, args, { stdio: "pipe", encoding: "utf8" });
  if (res.error || res.status !== 0) {
    const detail = res.error
      ? res.error.message
      : (res.stderr || res.stdout || `exit ${res.status}`).trim();
    throw new Error(`${label} failed: ${detail}`);
  }
}

async function ensureWingboxBin(version) {
  if (process.env.WINGBOX_BIN && existsSync(process.env.WINGBOX_BIN)) {
    return process.env.WINGBOX_BIN;
  }

  const tag = `v${version}`;
  const versionDir = join(defaultCacheRoot(), tag);
  const finalVenv = join(versionDir, "venv");
  const readyFile = join(versionDir, ".ready");
  const finalPaths = venvPaths(finalVenv);

  if (existsSync(readyFile) && existsSync(finalPaths.wingbox)) {
    return finalPaths.wingbox;
  }

  const wheelName = `wingbox-${version}-py3-none-any.whl`;
  const baseUrl = `https://github.com/${REPO}/releases/download/${tag}`;

  process.stderr.write(`[wingbox] Installing ${wheelName} from GitHub Release ${tag}...\n`);
  const [sumsBuf, wheelBuf] = await Promise.all([
    fetchBuffer(`${baseUrl}/SHA256SUMS`),
    fetchBuffer(`${baseUrl}/${wheelName}`),
  ]);

  const expectedSha = parseChecksum(sumsBuf.toString("utf8"), wheelName);
  const actualSha = createHash("sha256").update(wheelBuf).digest("hex");
  if (actualSha !== expectedSha) {
    throw new Error(
      `SHA-256 mismatch for ${wheelName}: expected ${expectedSha}, got ${actualSha}`
    );
  }

  rmSync(versionDir, { recursive: true, force: true });
  mkdirSync(versionDir, { recursive: true });
  const wheelPath = join(versionDir, wheelName);

  try {
    writeFileSync(wheelPath, wheelBuf);

    if (commandExists("uv")) {
      runOrThrow("uv", ["venv", "--python", ">=3.11", finalVenv], "uv venv");
      runOrThrow(
        "uv",
        ["pip", "install", "--python", finalPaths.python, wheelPath],
        "uv pip install"
      );
    } else {
      const py = findPython311Plus();
      if (!py) {
        throw new Error(
          "Python >= 3.11 or uv is required to run Wingbox. Install uv (https://docs.astral.sh/uv/) or Python 3.11+."
        );
      }
      runOrThrow(py.cmd, [...py.prefix, "-m", "venv", finalVenv], "python -m venv");
      runOrThrow(
        finalPaths.python,
        ["-m", "pip", "install", "--disable-pip-version-check", "--quiet", wheelPath],
        "pip install"
      );
    }

    rmSync(wheelPath, { force: true });
    if (!existsSync(finalPaths.wingbox)) {
      throw new Error(`Installed venv did not produce ${finalPaths.wingbox}`);
    }
    writeFileSync(readyFile, `${version}\n`, "utf8");
  } catch (err) {
    rmSync(versionDir, { recursive: true, force: true });
    throw err;
  }

  return finalPaths.wingbox;
}

async function main() {
  const version = readVersion();
  const binPath = await ensureWingboxBin(version);
  const res = spawnSync(binPath, process.argv.slice(2), {
    stdio: "inherit",
    env: process.env,
  });
  if (res.error) {
    throw res.error;
  }
  process.exit(res.status ?? 1);
}

main().catch((err) => {
  process.stderr.write(`[wingbox] ${err instanceof Error ? err.message : String(err)}\n`);
  process.exit(1);
});
