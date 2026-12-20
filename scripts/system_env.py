"""Deterministic extractor for environment variable references.

Reads variable NAMES only from source code and template files (.env.example,
.env.sample, .env.template). Real secret files (.env, .env.local,
.env.production, etc.) are strictly forbidden and never opened.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Optional

CODE_EXTS: frozenset[str] = frozenset({
    ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts",
    ".py", ".go", ".rs", ".c", ".cc", ".cpp", ".cxx", ".h", ".hpp",
    ".sh", ".bash", ".zsh",
})

ALLOWED_ENV_TEMPLATES: frozenset[str] = frozenset({
    ".env.example",
    ".env.sample",
    ".env.template",
    "env.example",
    "env.sample",
    "env.template",
})

_ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,80}$")

_CODE_ENV_PATTERNS: tuple[re.Pattern[str], ...] = (
    # TypeScript / JavaScript / Bun / Vite
    re.compile(r"""\b(?:process|Bun)\.env\.([A-Z][A-Z0-9_]{1,80})\b"""),
    re.compile(r"""\b(?:process|Bun)\.env\s*\[\s*["'`]([A-Z][A-Z0-9_]{1,80})["'`]\s*\]"""),
    re.compile(r"""\bimport\.meta\.env\.([A-Z][A-Z0-9_]{1,80})\b"""),
    # Python
    re.compile(r"""\bos\.environ\s*\[\s*["']([A-Z][A-Z0-9_]{1,80})["']\s*\]"""),
    re.compile(r"""\bos\.(?:environ\.get|getenv)\s*\(\s*["']([A-Z][A-Z0-9_]{1,80})["']"""),
    # Go
    re.compile(r"""\bos\.(?:Getenv|LookupEnv)\s*\(\s*"([A-Z][A-Z0-9_]{1,80})" """.strip()),
    # Rust
    re.compile(r"""\b(?:std::)?env::(?:var|var_os)\s*\(\s*"([A-Z][A-Z0-9_]{1,80})" """.strip()),
    re.compile(r"""\b(?:option_)?env!\s*\(\s*"([A-Z][A-Z0-9_]{1,80})" """.strip()),
    re.compile(r"""\.env\s*\(\s*"([A-Z][A-Z0-9_]{1,80})" """.strip()),
    re.compile(r"""\benv\s*=\s*"([A-Z][A-Z0-9_]{1,80})" """.strip()),
    # C / C++
    re.compile(r"""\bgetenv\s*\(\s*"([A-Z][A-Z0-9_]{1,80})" """.strip()),
)

_TEMPLATE_KEY_RE = re.compile(r"""^\s*(?:export\s+)?([A-Z][A-Z0-9_]{1,80})\s*=""")

_ENV_ROLE_PATTERNS: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (re.compile(r"(?:DATABASE_URL|POSTGRES|PGHOST|PGPORT|PGUSER|PGDATABASE|PG_URL|DB_URL|DB_HOST)"), "postgres", "tcp"),
    (re.compile(r"(?:MYSQL_URL|MYSQL_HOST|MARIADB)"), "mysql", "tcp"),
    (re.compile(r"(?:REDIS_URL|REDIS_HOST|REDIS_URI|VALKEY)"), "redis", "tcp"),
    (re.compile(r"(?:RABBITMQ_URL|RABBITMQ_HOST|AMQP_URL|AMQP_URI)"), "rabbitmq", "amqp"),
    (re.compile(r"(?:KAFKA_BROKERS|KAFKA_URL|KAFKA_HOST|REDPANDA)"), "kafka", "tcp"),
    (re.compile(r"(?:NATS_URL|NATS_HOST|NATS_URI)"), "nats", "tcp"),
    (re.compile(r"(?:MQTT_URL|MQTT_HOST|MQTT_BROKER)"), "mqtt", "tcp"),
    (re.compile(r"(?:S3_ENDPOINT|MINIO_URL|MINIO_HOST|AWS_S3_ENDPOINT)"), "minio", "http"),
    (re.compile(r"(?:VAULT_ADDR|VAULT_URL|VAULT_HOST)"), "vault", "http"),
    (re.compile(r"(?:MONGO_URL|MONGODB_URI|MONGO_HOST)"), "mongo", "tcp"),
    (re.compile(r"(?:KUKSA_ADDR|KUKSA_HOST|DATABROKER_ADDR)"), "vss", "grpc"),
)


@dataclass(frozen=True)
class EnvAccess:
    file: str
    line: int
    var_name: str
    kind: str  # "reads-env" | "declares-env"

    @property
    def node_id(self) -> str:
        return f"env:{self.var_name}"


def is_forbidden_secret_env_file(rel_path: str) -> bool:
    """Return True for real .env files that may hold secrets."""
    base = os.path.basename(rel_path.replace("\\", "/")).lower()
    if base in ALLOWED_ENV_TEMPLATES:
        return False
    return base == ".env" or base.startswith(".env.")


def is_env_template_file(rel_path: str) -> bool:
    base = os.path.basename(rel_path.replace("\\", "/")).lower()
    return base in ALLOWED_ENV_TEMPLATES


def infer_infra_role_for_env(var_name: str) -> Optional[tuple[str, str]]:
    """Return (infra_role, transport) inferred from an environment variable name."""
    for pattern, role, transport in _ENV_ROLE_PATTERNS:
        if pattern.search(var_name):
            return (role, transport)
    return None


def extract_env_from_text(rel_path: str, text: str) -> list[EnvAccess]:
    """Extract env variable accesses (names only, never values)."""
    norm = rel_path.replace("\\", "/")
    if is_forbidden_secret_env_file(norm):
        return []

    results: list[EnvAccess] = []
    seen: set[tuple[str, str, int]] = set()

    if is_env_template_file(norm):
        for line_no, raw_line in enumerate(text.splitlines(), start=1):
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            m = _TEMPLATE_KEY_RE.match(raw_line)
            if m:
                name = m.group(1)
                if _ENV_NAME_RE.match(name):
                    key = (name, "declares-env", line_no)
                    if key not in seen:
                        seen.add(key)
                        results.append(EnvAccess(file=norm, line=line_no, var_name=name, kind="declares-env"))
        return results

    ext = os.path.splitext(norm)[1].lower()
    if ext not in CODE_EXTS:
        return []

    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        if len(raw_line) > 2000:
            continue
        stripped = raw_line.strip()
        if not stripped:
            continue
        if ext == ".py" and stripped.startswith("#"):
            continue
        if ext != ".py" and stripped.startswith(("//", "/*", "*")):
            continue
        for pattern in _CODE_ENV_PATTERNS:
            for m in pattern.finditer(raw_line):
                name = m.group(1)
                key = (name, "reads-env", line_no)
                if key not in seen:
                    seen.add(key)
                    results.append(EnvAccess(file=norm, line=line_no, var_name=name, kind="reads-env"))

    return results
