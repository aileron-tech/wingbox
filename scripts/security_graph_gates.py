"""Wave-2 deterministic graph and AST/token security gate rules for Wingbox.

Implements five offline, zero-execution security and contract drift rules:
  - SEC004 (warning): Tenant-scope graph check (backend-api -> data-access, depth <= 3)
  - SEC005 (warning): Unsanitized error / internal-host disclosure in HTTP responses
  - SEC006 (error):   Secret & PII sink audit (logger / console / logging / Sentry / Go / Rust)
  - SEC007 (error):   Agent tool boundary guard (opt-in config or BUILT_IN_TOOL_EFFECTS)
  - SURF005 (warning): Cross-service .strict() Zod wire drift on git diffs

All helpers are strictly read-only, deterministic, typed, and ASCII-only.
"""
from __future__ import annotations

import ast
from concurrent.futures import ProcessPoolExecutor
import hashlib
import os
import re
import sys
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

if __package__:
    from .architecture import overlay_imports as _overlay_imports
else:
    from architecture import overlay_imports as _overlay_imports  # type: ignore[no-redef]


# ---------------------------------------------------------------------------
# Public immutable data structures
# ---------------------------------------------------------------------------

def make_fingerprint(rule_id: str, family: str, file: str, symbol: str, key: str = "") -> str:
    """Compute a deterministic 32-char lowercase hex SHA-256 fingerprint."""
    raw = f"{rule_id}|{family}|{file}|{symbol}|{key}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


@dataclass(frozen=True)
class SecurityGraphFinding:
    """Deterministic finding compatible with `quality_gates.QualityGateFinding`."""

    rule_id: str
    family: str
    severity: str  # "error" | "warning" | "info"
    file: str
    line: int
    end_line: int
    symbol: str
    message: str
    hint: str
    fingerprint: str
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "family": self.family,
            "severity": self.severity,
            "file": self.file,
            "line": self.line,
            "end_line": self.end_line,
            "symbol": self.symbol,
            "message": self.message,
            "hint": self.hint,
            "fingerprint": self.fingerprint,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class AgentToolGuardSpec:
    """Configuration for SEC007 agent tool boundary enforcement."""

    effects_table: str = "BUILT_IN_TOOL_EFFECTS"
    required_wrappers: tuple[str, ...] = ()
    category_wrappers: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    handler_paths: tuple[str, ...] = ()
    registry_files: tuple[str, ...] = ()
    exempt_tools: frozenset[str] = frozenset()


@dataclass(frozen=True)
class SecurityGateConfig:
    """Parsed `security:` section from `.wingbox/config.yaml` (or dict)."""

    redactors: tuple[str, ...] = ()
    tenant_helpers: tuple[str, ...] = ()
    sanitizers: tuple[str, ...] = ()
    agent_tool_guards: tuple[AgentToolGuardSpec, ...] = ()
    public_routes: tuple[str, ...] = ()


ReadFileFn = Callable[[str], Optional[str]]
ServiceResolverFn = Callable[[str], str]


# ---------------------------------------------------------------------------
# Configuration loader
# ---------------------------------------------------------------------------

def _as_str_tuple(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        tok = raw.strip()
        return (tok,) if tok else ()
    if isinstance(raw, (list, tuple, set, frozenset)):
        out: list[str] = []
        for item in raw:
            if isinstance(item, str) and item.strip():
                out.append(item.strip())
        return tuple(out)
    return ()


def _parse_agent_tool_guard_spec(entry: Mapping[str, Any]) -> AgentToolGuardSpec:
    effects_table = str(entry.get("effects_table") or "BUILT_IN_TOOL_EFFECTS").strip()
    raw_wrappers = entry.get("required_wrappers")
    req_wrappers: tuple[str, ...] = ()
    cat_wrappers: dict[str, tuple[str, ...]] = {}
    if isinstance(raw_wrappers, Mapping):
        for k, v in raw_wrappers.items():
            vals = _as_str_tuple(v)
            if vals:
                cat_wrappers[str(k).strip().lower()] = vals
    else:
        req_wrappers = _as_str_tuple(raw_wrappers)
    handler_paths = _as_str_tuple(entry.get("handler_paths"))
    registry_files = _as_str_tuple(entry.get("registry_files"))
    exempt = frozenset(t.lower() for t in _as_str_tuple(entry.get("exempt_tools")))
    return AgentToolGuardSpec(
        effects_table=effects_table,
        required_wrappers=req_wrappers,
        category_wrappers=cat_wrappers,
        handler_paths=handler_paths,
        registry_files=registry_files,
        exempt_tools=exempt,
    )


def load_security_config(
    raw_config: Optional[Mapping[str, Any]] = None,
    root: Optional[str] = None,
) -> SecurityGateConfig:
    """Parse `security:` configuration from a mapping or `<root>/.wingbox/config.yaml`."""
    data: Optional[Mapping[str, Any]] = raw_config
    if data is None and root:
        cfg_file = Path(root) / ".wingbox" / "config.yaml"
        if cfg_file.is_file():
            try:
                import yaml
                loaded = yaml.safe_load(cfg_file.read_text(encoding="utf-8", errors="replace"))
                if isinstance(loaded, Mapping):
                    data = loaded
            except Exception:
                data = None

    if not isinstance(data, Mapping):
        return SecurityGateConfig()

    sec_block = data.get("security") if isinstance(data.get("security"), Mapping) else data
    if not isinstance(sec_block, Mapping):
        return SecurityGateConfig()

    guards: list[AgentToolGuardSpec] = []
    raw_guards = sec_block.get("agent_tool_guards")
    if isinstance(raw_guards, Mapping):
        guards.append(_parse_agent_tool_guard_spec(raw_guards))
    elif isinstance(raw_guards, (list, tuple)):
        for item in raw_guards:
            if isinstance(item, Mapping):
                guards.append(_parse_agent_tool_guard_spec(item))

    return SecurityGateConfig(
        redactors=_as_str_tuple(sec_block.get("redactors")),
        tenant_helpers=_as_str_tuple(sec_block.get("tenant_helpers")),
        sanitizers=_as_str_tuple(sec_block.get("sanitizers")),
        agent_tool_guards=tuple(guards),
        public_routes=_as_str_tuple(sec_block.get("public_routes")),
    )


# ---------------------------------------------------------------------------
# Shared lexical / file utilities
# ---------------------------------------------------------------------------

_JS_EXTS: frozenset[str] = frozenset({".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts"})
_PY_EXTS: frozenset[str] = frozenset({".py", ".pyi"})
_GO_EXTS: frozenset[str] = frozenset({".go"})
_RS_EXTS: frozenset[str] = frozenset({".rs"})
_SCANNABLE_EXTS: frozenset[str] = _JS_EXTS | _PY_EXTS | _GO_EXTS | _RS_EXTS

_TEST_DIR_TOKENS: frozenset[str] = frozenset({
    "test", "tests", "__tests__", "spec", "specs", "e2e",
    "__mocks__", "mocks", "fixtures", "testdata",
})


def _norm_rel(path: str) -> str:
    cleaned = path.replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


def _file_ext(path: str) -> str:
    _, ext = os.path.splitext(path.lower())
    return ext


def _is_test_or_support_file(rel: str) -> bool:
    norm = _norm_rel(rel).lower()
    parts = norm.split("/")
    if any(p in _TEST_DIR_TOKENS for p in parts[:-1]):
        return True
    base = parts[-1]
    if base.endswith(".d.ts"):
        return True
    stem = base.rsplit(".", 1)[0] if "." in base else base
    if stem.startswith(("test_", "spec_", "test-", "spec-")):
        return True
    if stem.endswith((
        ".test", ".spec", "_test", "_spec", "-test", "-spec",
        ".e2e-spec", ".e2e-test", ".mock", ".fixture", ".stories",
    )):
        return True
    return False


def _default_reader(abs_root: str) -> ReadFileFn:
    cache: dict[str, Optional[str]] = {}

    def _read(rel: str) -> Optional[str]:
        norm = _norm_rel(rel)
        if norm in cache:
            return cache[norm]
        full = os.path.join(abs_root, norm)
        try:
            text = Path(full).read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = None
        cache[norm] = text
        return text

    return _read


def _strip_c_comments(text: str, ext: str = "") -> str:
    """Replace // and /* */ comments with spaces while preserving newlines and string literals."""
    if not text or ("//" not in text and "/*" not in text):
        return text
    e = ext.lower()
    if e == ".rs":
        return _overlay_imports.strip_c_comments_preserve_lines(
            text, single_quote_char_literal=True, rust_raw_strings=True
        )
    if e == ".go":
        return _overlay_imports.strip_c_comments_preserve_lines(
            text, backtick_escapes=False
        )
    return _overlay_imports.strip_c_comments_preserve_lines(text)


def _extract_balanced(text: str, open_idx: int, open_ch: str = "(", close_ch: str = ")") -> int:
    """Return index of matching `close_ch` for `open_ch` at `open_idx`, or -1."""
    n = len(text)
    if open_idx < 0 or open_idx >= n or text[open_idx] != open_ch:
        return -1
    depth = 0
    i = open_idx
    while i < n:
        ch = text[i]
        if ch in ("'", '"', "`"):
            quote = ch
            i += 1
            while i < n:
                c = text[i]
                if c == "\\" and i + 1 < n:
                    i += 2
                    continue
                if quote == "`" and c == "$" and i + 1 < n and text[i + 1] == "{":
                    # Advance through nested template expression
                    inner_close = _extract_balanced(text, i + 1, "{", "}")
                    if inner_close != -1:
                        i = inner_close + 1
                        continue
                if c == quote:
                    i += 1
                    break
                i += 1
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _line_number_at(text: str, pos: int) -> int:
    return text.count("\n", 0, max(0, pos)) + 1


def _span_overlaps_diff(
    rel: str,
    start_line: int,
    end_line: int,
    diff_ctx: Any,
) -> bool:
    if diff_ctx is None:
        return True
    added_files = getattr(diff_ctx, "added_files", frozenset())
    if rel in added_files:
        return True
    added_lines = getattr(diff_ctx, "added_lines", {})
    file_lines = added_lines.get(rel)
    if not file_lines:
        return False
    return any(start_line <= ln <= end_line for ln in file_lines)


def _skip_ws_and_decorators(cleaned: str, pos: int) -> int:
    """Advance past whitespace and stacked `@Decorator(...)` / `#[...]` / `[Attr(...)]` annotations."""
    n = len(cleaned)
    i = pos
    while i < n:
        while i < n and cleaned[i] in " \t\r\n":
            i += 1
        if i >= n:
            break
        if cleaned[i] == "@":
            i += 1
            while i < n and (cleaned[i].isalnum() or cleaned[i] in "_.$"):
                i += 1
            while i < n and cleaned[i] in " \t":
                i += 1
            if i < n and cleaned[i] == "(":
                close_p = _extract_balanced(cleaned, i, "(", ")")
                if close_p == -1:
                    break
                i = close_p + 1
            continue
        if cleaned[i] == "#" and i + 1 < n and cleaned[i + 1] == "[":
            close_sq = _extract_balanced(cleaned, i + 1, "[", "]")
            if close_sq == -1:
                break
            i = close_sq + 1
            continue
        if cleaned[i] == "[":
            close_sq = _extract_balanced(cleaned, i, "[", "]")
            if close_sq == -1:
                break
            i = close_sq + 1
            continue
        break
    return i


def _find_handler_body_brace(cleaned: str, offset: int) -> int:
    """Locate the opening `{` of a C/JS/TS/Go/Rust handler body starting from `offset`.

    Skips braces inside stacked decorators (`@ApiOperation({ ... })`), method parameter
    lists (`(@Param('id') id: string, opts: { ... })`), and generic return types
    (`: Promise<{ ok: boolean }>`).
    """
    n = len(cleaned)
    limit = min(n, offset + 4000)
    first_non_ws = offset
    while first_non_ws < limit and cleaned[first_non_ws] in " \t\r\n":
        first_non_ws += 1
    starts_with_decorator = (
        first_non_ws < limit
        and (
            cleaned[first_non_ws] in ("@", "[")
            or (cleaned[first_non_ws] == "#" and first_non_ws + 1 < limit and cleaned[first_non_ws + 1] == "[")
        )
    )

    if starts_with_decorator:
        i = _skip_ws_and_decorators(cleaned, first_non_ws)
        # Advance past method modifiers/name to the parameter list `(`
        paren_idx = -1
        scan = i
        while scan < limit:
            ch = cleaned[scan]
            if ch == "(":
                paren_idx = scan
                break
            if ch == "<":
                close_ang = _extract_balanced(cleaned, scan, "<", ">")
                if close_ang != -1:
                    scan = close_ang + 1
                    continue
            if ch in ("{", ";"):
                break
            scan += 1
        if paren_idx != -1:
            close_p = _extract_balanced(cleaned, paren_idx, "(", ")")
            if close_p != -1:
                i = close_p + 1
        # Scan from after parameter list `)` to method body `{`, skipping return-type generics `<...>`
        while i < limit:
            ch = cleaned[i]
            if ch in ("'", '"', "`"):
                q = ch
                i += 1
                while i < limit:
                    if cleaned[i] == "\\" and i + 1 < limit:
                        i += 2
                        continue
                    if cleaned[i] == q:
                        i += 1
                        break
                    i += 1
                continue
            if ch == "<":
                close_ang = _extract_balanced(cleaned, i, "<", ">")
                if close_ang != -1:
                    i = close_ang + 1
                    continue
            if ch == "(":
                close_p = _extract_balanced(cleaned, i, "(", ")")
                if close_p != -1:
                    i = close_p + 1
                    continue
            if ch == "{":
                # Check if this `{ ... }` is an inline TS return type followed immediately by `{`
                close_b = _extract_balanced(cleaned, i, "{", "}")
                if close_b != -1:
                    after_b = close_b + 1
                    while after_b < limit and cleaned[after_b] in " \t\r\n":
                        after_b += 1
                    if after_b < limit and cleaned[after_b] == "{":
                        i = after_b
                        return i
                return i
            if ch == ";":
                return -1
            i += 1
        return -1

    # Non-decorator function/route header (e.g. `router.get('/x', (req, res) => { ... })` or `function f(...) {`)
    arrow_idx = cleaned.find("=>", first_non_ws, limit)
    if arrow_idx != -1:
        after_arrow = arrow_idx + 2
        while after_arrow < limit and cleaned[after_arrow] in " \t\r\n":
            after_arrow += 1
        if after_arrow < limit and cleaned[after_arrow] == "{":
            return after_arrow
    return cleaned.find("{", first_non_ws, limit)


def _extract_c_block_body(text: str, start_line: int, ext: str = "") -> tuple[str, int]:
    """Extract function/method/catch block body starting at or right after `start_line`."""
    lines = text.splitlines(keepends=True)
    if not lines or start_line < 1 or start_line > len(lines):
        return "", start_line
    offset = sum(len(lines[i]) for i in range(start_line - 1))
    cleaned = _strip_c_comments(text, ext)
    brace_idx = _find_handler_body_brace(cleaned, offset)
    if brace_idx == -1 or brace_idx - offset > 4000:
        end_ln = min(len(lines), start_line + 12)
        return "".join(lines[start_line - 1:end_ln]), end_ln
    close_idx = _extract_balanced(cleaned, brace_idx, "{", "}")
    if close_idx == -1:
        end_ln = min(len(lines), start_line + 40)
        return "".join(lines[start_line - 1:end_ln]), end_ln
    end_ln = _line_number_at(text, close_idx)
    return text[offset:close_idx + 1], end_ln


def _extract_py_block_body(text: str, start_line: int) -> tuple[str, int]:
    """Extract indented Python function/except block starting at `start_line`."""
    lines = text.splitlines()
    if not lines or start_line < 1 or start_line > len(lines):
        return "", start_line
    idx = start_line - 1
    # Walk down past decorators to def/except header
    header_idx = idx
    while header_idx < len(lines) and lines[header_idx].lstrip().startswith("@"):
        header_idx += 1
    if header_idx >= len(lines):
        return lines[idx], start_line
    base_indent = len(lines[header_idx]) - len(lines[header_idx].lstrip(" \t"))
    out = lines[idx:header_idx + 1]
    end_idx = header_idx
    for j in range(header_idx + 1, len(lines)):
        ln = lines[j]
        stripped = ln.strip()
        if not stripped or stripped.startswith("#"):
            out.append(ln)
            end_idx = j
            continue
        cur_indent = len(ln) - len(ln.lstrip(" \t"))
        if cur_indent <= base_indent:
            break
        out.append(ln)
        end_idx = j
    return "\n".join(out), end_idx + 1


# ---------------------------------------------------------------------------
# Rule 1: SEC006 (error) - Secret & PII Sink Audit
# ---------------------------------------------------------------------------

_DEFAULT_REDACTOR_PREFIXES: tuple[str, ...] = (
    "redact",
    "mask",
    "sanitize",
    "hash",
    "sha256",
    "digest",
    "fingerprint",
    "obfuscate",
    "scrub",
    "stripsecret",
    "censor",
    "anonymize",
)

_SINK_CALL_JS_RE = re.compile(
    r"""(?:\b(?:this\.)?(?:logger|console|log)\s*\.\s*(?:log|info|warn|warning|error|debug|trace|fatal|verbose|dir)\s*\("""
    r"""|\bSentry\s*\.\s*capture(?:Exception|Message|Event)\s*\()""",
)

_SINK_CALL_GO_RE = re.compile(
    r"""\b(?:log\s*\.\s*(?:Print|Printf|Println|Fatal|Fatalf|Fatalln|Panic|Panicf|Panicln)"""
    r"""|(?:slog|logger|zap)\s*\.\s*(?:Info|Warn|Error|Debug|Infow|Warnw|Errorw|Debugw|Infof|Warnf|Errorf|Debugf))\s*\(""",
)

_SINK_CALL_RS_RE = re.compile(
    r"""\b(?:tracing|log)\s*::\s*(?:info|warn|error|debug|trace)!\s*\(""",
)

_SECRET_IDENT_EXACT: frozenset[str] = frozenset({
    "bottoken", "bot_token",
    "apikey", "api_key",
    "authorization", "authheader", "auth_header", "authtoken", "auth_token",
    "bearertoken", "bearer_token",
    "cookie", "cookies", "setcookie", "set_cookie",
    "password", "passwd", "userpassword", "user_password", "dbpassword", "db_password",
    "secret", "secrets", "clientsecret", "client_secret", "jwtsecret", "jwt_secret",
    "webhooksecret", "webhook_secret", "signingsecret", "signing_secret",
    "appsecret", "app_secret", "sharedsecret", "shared_secret",
    "edittoken", "edit_token", "accesstoken", "access_token",
    "refreshtoken", "refresh_token", "idtoken", "id_token",
    "sessiontoken", "session_token", "csrftoken", "csrf_token",
    "resettoken", "reset_token", "invitetoken", "invite_token",
    "capabilitytoken", "capability_token", "runcapability", "run_capability",
    "privatekey", "private_key", "secretkey", "secret_key",
    "signingkey", "signing_key", "encryptionkey", "encryption_key",
    "masterkey", "master_key", "sshkey", "ssh_key", "pemkey", "pem_key",
    "credential", "credentials", "creditcard", "credit_card",
    "x_run_capability", "x_api_key", "x_auth_token",
})

_SECRET_IDENT_SUFFIX_RE = re.compile(
    r"""(?:api_?key|bot_?token|edit_?token|access_?token|refresh_?token|auth_?token|bearer_?token|session_?token|id_?token|csrf_?token|capability_?token|private_?key|secret_?key|signing_?key|encryption_?key|client_?secret|jwt_?secret|webhook_?secret|signing_?secret|password|passwd)$""",
    re.IGNORECASE,
)

_NON_SECRET_PREFIX_RE = re.compile(
    r"""^(?:has|is|use|enable|allow|require|missing|invalid|expected|max|min|num|count|check|verify|validate|redact|mask|sanitize|hash)_?""",
    re.IGNORECASE,
)

_NON_SECRET_SUFFIX_RE = re.compile(
    r"""(?:length|len|count|expiry|expires|expires_?at|ttl|name|path|ref|file|dir|url|uri|header_?name|env_?var|key_?name|id|type|kind|format|status|valid|present|set|enabled|disabled|required|optional|policy|config|schema|error|err|msg|message|hint|label|prefix|suffix|version|alg|algorithm)$""",
    re.IGNORECASE,
)

_SENSITIVE_HEADER_KEYS: frozenset[str] = frozenset({
    "authorization",
    "cookie",
    "set-cookie",
    "x-api-key",
    "x-auth-token",
    "x-run-capability",
    "x-access-token",
    "x-secret",
    "x-webhook-secret",
    "proxy-authorization",
})

_HEADER_ACCESS_RE = re.compile(
    r"""\b(?:req|request|ctx\.request|ctx|r|httpReq)\s*\.\s*(?:headers|header|Header)(?:\s*\.\s*(?:get|Get)\s*\(\s*['"]([^'"]+)['"]\s*\)|\s*\[\s*['"]([^'"]+)['"]\s*\]|\s*\.\s*([A-Za-z0-9_$-]+))?"""
    r"""|\bheaders\s*(?:\.\s*(?:get|Get)\s*\(\s*['"]([^'"]+)['"]\s*\)|\[\s*['"]([^'"]+)['"]\s*\])""",
)

_SAFE_GUARD_WRAPPER_RE = re.compile(
    r"""\b(?:Boolean|typeof|len|isinstance|type)\s*\(""",
)


def _is_redactor_name(fn_name: str, extra_redactors: Sequence[str]) -> bool:
    base = fn_name.rsplit(".", 1)[-1].rsplit("::", 1)[-1].strip()
    low = base.lower()
    if not low:
        return False
    for pref in _DEFAULT_REDACTOR_PREFIXES:
        if low.startswith(pref):
            return True
    for custom in extra_redactors:
        clow = custom.strip().lower()
        if not clow:
            continue
        if clow.endswith("*"):
            if low.startswith(clow[:-1]):
                return True
        elif low == clow or low.startswith(clow):
            return True
    return False


def _is_secret_identifier(name: str) -> bool:
    raw = name.strip()
    if not raw or len(raw) < 4:
        return False
    # Ignore ALL_CAPS enum/error-code constants like INVALID_API_KEY unless it's a direct secret env var
    if raw.isupper() and "_" in raw and any(
        raw.startswith(p) for p in ("ERR_", "ERROR_", "INVALID_", "MISSING_", "HEADER_", "ENV_")
    ):
        return False
    low = raw.lower()
    if _NON_SECRET_PREFIX_RE.match(raw):
        return False
    if low in _SECRET_IDENT_EXACT:
        return True
    if _NON_SECRET_SUFFIX_RE.search(raw):
        return False
    return bool(_SECRET_IDENT_SUFFIX_RE.search(raw))


def _strip_redactor_calls(expr: str, extra_redactors: Sequence[str]) -> str:
    """Replace balanced calls to redactor/safe-boolean helpers with empty placeholders."""
    out: list[str] = []
    n = len(expr)
    i = 0
    call_re = re.compile(r"""[A-Za-z_$][A-Za-z0-9_$.:]*\s*\(""")
    while i < n:
        ch = expr[i]
        if ch in ("'", '"'):
            quote = ch
            out.append(ch)
            i += 1
            while i < n:
                c = expr[i]
                out.append(c)
                if c == "\\" and i + 1 < n:
                    i += 1
                    out.append(expr[i])
                    i += 1
                    continue
                if c == quote:
                    i += 1
                    break
                i += 1
            continue
        m = call_re.match(expr, i)
        if m:
            call_head = m.group(0)
            fn_name = call_head[:-1].strip()
            open_paren = m.end() - 1
            if _is_redactor_name(fn_name, extra_redactors) or fn_name in ("Boolean", "len", "isinstance", "type"):
                close_paren = _extract_balanced(expr, open_paren, "(", ")")
                if close_paren != -1:
                    out.append(" __REDACTED__ ")
                    i = close_paren + 1
                    continue
        out.append(ch)
        i += 1
    return "".join(out)


def _extract_code_expressions_from_args(args_text: str, lang: str) -> list[str]:
    """Return executable expression fragments from call arguments, excluding static string literals.

    Preserves JS/TS `${...}` template interpolations, Rust `{ident}` format captures,
    and sensitive header subscript/getter calls.
    """
    fragments: list[str] = []
    buf: list[str] = []
    n = len(args_text)
    i = 0
    while i < n:
        ch = args_text[i]
        if ch in ("'", '"'):
            # Preserve sensitive header key access like req.headers["authorization"]
            prefix_so_far = "".join(buf)
            end_q = i + 1
            while end_q < n:
                c = args_text[end_q]
                if c == "\\" and end_q + 1 < n:
                    end_q += 2
                    continue
                if c == ch:
                    break
                end_q += 1
            literal_content = args_text[i + 1:end_q]
            if re.search(r"""(?:headers|header|Header)\s*(?:\[|\.\s*(?:get|Get)\s*\()\s*$""", prefix_so_far):
                buf.append(args_text[i:end_q + 1])
            elif lang == "rs" and ch == '"':
                # Extract Rust inline format captures `{secret_var}` or `{secret_var:?}`
                for fmt_m in re.finditer(r"""\{([A-Za-z_][A-Za-z0-9_]*)(?::[^}]*)?\}""", literal_content):
                    fragments.append(fmt_m.group(1))
                buf.append(' "" ')
            else:
                buf.append(' "" ')
            i = end_q + 1
            continue
        if ch == "`" and lang == "js":
            # Template literal: skip static parts, extract `${...}` expressions
            buf.append(' "" ')
            i += 1
            while i < n:
                c = args_text[i]
                if c == "\\" and i + 1 < n:
                    i += 2
                    continue
                if c == "$" and i + 1 < n and args_text[i + 1] == "{":
                    close_b = _extract_balanced(args_text, i + 1, "{", "}")
                    if close_b != -1:
                        fragments.append(args_text[i + 2:close_b])
                        i = close_b + 1
                        continue
                if c == "`":
                    i += 1
                    break
                i += 1
            continue
        buf.append(ch)
        i += 1
    if buf:
        fragments.append("".join(buf))
    return fragments


def _find_secret_tokens_in_fragment(frag: str, extra_redactors: Sequence[str]) -> list[str]:
    """Return secret/PII symbols referenced directly in `frag` (excluding static keys/length checks)."""
    cleaned = _strip_redactor_calls(frag, extra_redactors)
    hits: list[str] = []
    seen: set[str] = set()

    # 1. Check raw headers / sensitive header accesses first
    for hm in _HEADER_ACCESS_RE.finditer(cleaned):
        hdr_key = next((g for g in hm.groups() if g), None)
        if hdr_key is None:
            # Bare `req.headers` / `request.headers`
            tail = cleaned[hm.end():].lstrip()
            if not tail.startswith((".", "[")):
                if "req.headers" not in seen:
                    seen.add("req.headers")
                    hits.append("req.headers")
        else:
            norm_hdr = hdr_key.strip().lower()
            if norm_hdr in _SENSITIVE_HEADER_KEYS or _is_secret_identifier(norm_hdr.replace("-", "_")):
                if norm_hdr not in seen:
                    seen.add(norm_hdr)
                    hits.append(hdr_key.strip())

    # 2. Check direct identifier/property value references
    ident_re = re.compile(r"""\b([A-Za-z_$][A-Za-z0-9_$]*)\b""")
    for m in ident_re.finditer(cleaned):
        ident = m.group(1)
        if not _is_secret_identifier(ident):
            continue
        # Skip non-shorthand object literal key (`{ password: redact(pw) }` or `{ apiKey: "" }`)
        after = cleaned[m.end():].lstrip()
        before = cleaned[:m.start()].rstrip()
        if after.startswith(":") and not after.startswith("::"):
            # Could be ternary `cond ? apiKey : fallback` - check if preceded by `?`
            if not before.endswith("?"):
                # It is a key/label in `{ key: value }` or Rust/TS key-value; skip key name!
                continue
        # Skip `typeof apiKey`, `!!apiKey`, `apiKey.length`, `apiKey != null`, `apiKey === undefined`
        if before.endswith(("typeof", "!!", "!")):
            continue
        if re.match(r"""^\.\s*(?:length|size|byteLength)\b""", after):
            continue
        if re.match(r"""^(?:===|!==|==|!=)\s*(?:null|undefined|None|nil|""|''|0)\b""", after):
            continue
        # Skip Rust `key = %val` left-hand field label in `tracing::info!(api_key = %val)`
        if after.startswith("=") and not after.startswith(("==", "=>")):
            continue
        if ident.lower() not in seen:
            seen.add(ident.lower())
            hits.append(ident)
    return hits


def _scan_sec006_python(
    rel: str,
    text: str,
    extra_redactors: Sequence[str],
    diff_ctx: Any,
) -> list[SecurityGraphFinding]:
    """AST-based SEC006 scanner for Python logging/logger/Sentry sinks."""
    try:
        tree = ast.parse(text, filename=rel)
    except SyntaxError:
        return []

    findings: list[SecurityGraphFinding] = []
    sink_methods = frozenset({
        "debug", "info", "warning", "warn", "error", "critical", "exception", "fatal", "log",
        "capture_exception", "capture_message", "capture_event",
    })
    sink_roots = frozenset({"logging", "logger", "log", "sentry_sdk", "sentry"})

    def _call_name(node: ast.expr) -> str:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            parent = _call_name(node.value)
            return f"{parent}.{node.attr}" if parent else node.attr
        return ""

    def _is_sink_call(call: ast.Call) -> bool:
        if not isinstance(call.func, ast.Attribute):
            return False
        if call.func.attr not in sink_methods:
            return False
        owner = _call_name(call.func.value).lower()
        tail = owner.rsplit(".", 1)[-1]
        return tail in sink_roots or tail.endswith("logger")

    def _collect_secrets(node: ast.AST) -> list[str]:
        found: list[str] = []
        seen: set[str] = set()

        def _add(tok: str) -> None:
            low = tok.lower()
            if low not in seen:
                seen.add(low)
                found.append(tok)

        def _visit(cur: ast.AST) -> None:
            if isinstance(cur, ast.Constant):
                return
            if isinstance(cur, ast.Call):
                cname = _call_name(cur.func)
                if _is_redactor_name(cname, extra_redactors) or cname in ("bool", "len", "type", "isinstance"):
                    return
                # Check headers.get("authorization")
                if isinstance(cur.func, ast.Attribute) and cur.func.attr == "get":
                    owner = _call_name(cur.func.value).lower()
                    if owner.endswith("headers") and cur.args and isinstance(cur.args[0], ast.Constant) and isinstance(cur.args[0].value, str):
                        hval = cur.args[0].value.strip()
                        if hval.lower() in _SENSITIVE_HEADER_KEYS or _is_secret_identifier(hval.replace("-", "_")):
                            _add(hval)
                            return
                for a in cur.args:
                    _visit(a)
                for kw in cur.keywords:
                    _visit(kw.value)
                return
            if isinstance(cur, ast.Compare):
                # `api_key is None` / `api_key is not None` does not leak the value
                if len(cur.ops) == 1 and isinstance(cur.ops[0], (ast.Is, ast.IsNot)):
                    if len(cur.comparators) == 1 and isinstance(cur.comparators[0], ast.Constant) and cur.comparators[0].value is None:
                        return
                for child in ast.iter_child_nodes(cur):
                    _visit(child)
                return
            if isinstance(cur, ast.UnaryOp) and isinstance(cur.op, ast.Not):
                return
            if isinstance(cur, ast.Subscript):
                owner = _call_name(cur.value).lower()
                if owner.endswith("headers") and isinstance(cur.slice, ast.Constant) and isinstance(cur.slice.value, str):
                    hval = cur.slice.value.strip()
                    if hval.lower() in _SENSITIVE_HEADER_KEYS or _is_secret_identifier(hval.replace("-", "_")):
                        _add(hval)
                        return
                _visit(cur.value)
                _visit(cur.slice)
                return
            if isinstance(cur, ast.Attribute):
                full = _call_name(cur)
                if full.lower().endswith((".headers", ".cookies")):
                    _add(full)
                    return
                if _is_secret_identifier(cur.attr):
                    _add(cur.attr)
                    return
                _visit(cur.value)
                return
            if isinstance(cur, ast.Name):
                if _is_secret_identifier(cur.id):
                    _add(cur.id)
                return
            if isinstance(cur, ast.JoinedStr):
                for part in cur.values:
                    if isinstance(part, ast.FormattedValue):
                        _visit(part.value)
                return
            if isinstance(cur, ast.Dict):
                for val in cur.values:
                    if val is not None:
                        _visit(val)
                return
            for child in ast.iter_child_nodes(cur):
                _visit(child)

        _visit(node)
        return found

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not _is_sink_call(node):
            continue
        start_ln = int(getattr(node, "lineno", 1) or 1)
        end_ln = int(getattr(node, "end_lineno", start_ln) or start_ln)
        if not _span_overlaps_diff(rel, start_ln, end_ln, diff_ctx):
            continue
        secrets: list[str] = []
        seen_s: set[str] = set()
        for arg in node.args:
            for s in _collect_secrets(arg):
                if s.lower() not in seen_s:
                    seen_s.add(s.lower())
                    secrets.append(s)
        for kw in node.keywords:
            for s in _collect_secrets(kw.value):
                if s.lower() not in seen_s:
                    seen_s.add(s.lower())
                    secrets.append(s)
        if not secrets:
            continue
        sink_name = _call_name(node.func)
        sym = secrets[0]
        preview = ", ".join(secrets[:4])
        fp = make_fingerprint("SEC006", "security", rel, sym, f"{sink_name}:{start_ln}")
        findings.append(SecurityGraphFinding(
            rule_id="SEC006",
            family="security",
            severity="error",
            file=rel,
            line=start_ln,
            end_line=end_ln,
            symbol=sym,
            message=(
                f"Sink '{sink_name}' in '{rel}:{start_ln}' logs unredacted secret/PII "
                f"expression(s): {preview}"
            ),
            hint=(
                f"Remove {preview} from '{sink_name}' or wrap it in a redactor helper "
                f"(redact*/mask*/sanitize*/hash* or configured security.redactors)."
            ),
            fingerprint=fp,
            metadata={"sink": sink_name, "secrets": secrets},
        ))
    return findings


def _finding_to_cache_row(f: SecurityGraphFinding) -> list[Any]:
    return [
        f.rule_id, f.family, f.severity, f.file, f.line, f.end_line,
        f.symbol, f.message, f.hint, f.fingerprint, dict(f.metadata),
    ]


def _finding_from_cache_row(row: Sequence[Any]) -> SecurityGraphFinding:
    return SecurityGraphFinding(
        rule_id=str(row[0]),
        family=str(row[1]),
        severity=str(row[2]),
        file=str(row[3]),
        line=int(row[4]),
        end_line=int(row[5]),
        symbol=str(row[6]),
        message=str(row[7]),
        hint=str(row[8]),
        fingerprint=str(row[9]),
        metadata=dict(row[10]) if isinstance(row[10], Mapping) else {},
    )


def _eval_sec006_single_file(
    rel: str,
    text: str,
    redactors: tuple[str, ...],
    diff_ctx: Any = None,
) -> list[SecurityGraphFinding]:
    ext = _file_ext(rel)
    if ext in _PY_EXTS:
        if not any(tok in text for tok in ("logging", "logger", "sentry", "log.")):
            return []
        return _scan_sec006_python(rel, text, redactors, diff_ctx)

    if ext in _JS_EXTS:
        if not any(tok in text for tok in ("logger.", "console.", "Sentry.", "log.")):
            return []
        sink_re = _SINK_CALL_JS_RE
        lang = "js"
    elif ext in _GO_EXTS:
        if not any(tok in text for tok in ("log.", "slog.", "logger.", "zap.")):
            return []
        sink_re = _SINK_CALL_GO_RE
        lang = "go"
    else:
        if "tracing::" not in text and "log::" not in text:
            return []
        sink_re = _SINK_CALL_RS_RE
        lang = "rs"

    findings: list[SecurityGraphFinding] = []
    cleaned_src = _strip_c_comments(text, ext)
    for m in sink_re.finditer(cleaned_src):
        open_paren = m.end() - 1
        close_paren = _extract_balanced(cleaned_src, open_paren, "(", ")")
        if close_paren == -1:
            continue
        start_ln = _line_number_at(cleaned_src, m.start())
        end_ln = _line_number_at(cleaned_src, close_paren)
        if not _span_overlaps_diff(rel, start_ln, end_ln, diff_ctx):
            continue
        args_text = cleaned_src[open_paren + 1:close_paren]
        if not args_text.strip():
            continue
        fragments = _extract_code_expressions_from_args(args_text, lang)
        secrets: list[str] = []
        seen_s: set[str] = set()
        for frag in fragments:
            for tok in _find_secret_tokens_in_fragment(frag, redactors):
                if tok.lower() not in seen_s:
                    seen_s.add(tok.lower())
                    secrets.append(tok)
        if not secrets:
            continue
        sink_name = m.group(0)[:-1].strip()
        sym = secrets[0]
        preview = ", ".join(secrets[:4])
        fp = make_fingerprint("SEC006", "security", rel, sym, f"{sink_name}:{start_ln}")
        findings.append(SecurityGraphFinding(
            rule_id="SEC006",
            family="security",
            severity="error",
            file=rel,
            line=start_ln,
            end_line=end_ln,
            symbol=sym,
            message=(
                f"Sink '{sink_name}' in '{rel}:{start_ln}' logs unredacted secret/PII "
                f"expression(s): {preview}"
            ),
            hint=(
                f"Remove {preview} from '{sink_name}' or wrap it in a redactor helper "
                f"(redact*/mask*/sanitize*/hash* or configured security.redactors)."
            ),
            fingerprint=fp,
            metadata={"sink": sink_name, "secrets": secrets},
        ))
    return findings


def _sec006_batch_worker(
    args: tuple[str, list[str], tuple[str, ...]],
) -> list[tuple[str, list[list[Any]]]]:
    abs_root, rels, redactors = args
    out: list[tuple[str, list[list[Any]]]] = []
    for rel in rels:
        full = os.path.join(abs_root, rel)
        try:
            if os.path.getsize(full) > 2 * 1024 * 1024:
                continue
            with open(full, "r", encoding="utf-8", errors="replace") as handle:
                text = handle.read()
        except OSError:
            continue
        f_list = _eval_sec006_single_file(rel, text, redactors, None)
        out.append((rel, [_finding_to_cache_row(f) for f in f_list]))
    return out


def evaluate_sec006(
    abs_root: str,
    scoped_files: Sequence[str],
    *,
    config: Optional[SecurityGateConfig] = None,
    diff_ctx: Any = None,
    read_file: Optional[ReadFileFn] = None,
    jobs: int = 1,
    gate_cache: Optional[Any] = None,
) -> list[SecurityGraphFinding]:
    """SEC006 (error): AST/token audit of secret/PII flows into logging and telemetry sinks."""
    cfg = config or SecurityGateConfig()
    reader = read_file or _default_reader(abs_root)
    candidates: list[str] = []
    for raw_rel in sorted(set(scoped_files)):
        rel = _norm_rel(raw_rel)
        if _is_test_or_support_file(rel):
            continue
        if _file_ext(rel) not in _SCANNABLE_EXTS:
            continue
        candidates.append(rel)

    use_cache = gate_cache is not None and gate_cache.enabled and diff_ctx is None
    sec6_sig = hashlib.sha256("\0".join(sorted(cfg.redactors)).encode("utf-8")).hexdigest()[:12]
    section_key = f"sec006:{sec6_sig}"

    by_file: dict[str, list[SecurityGraphFinding]] = {}
    uncached: list[str] = []
    sha_by_rel: dict[str, Optional[str]] = {}

    for rel in candidates:
        if use_cache:
            sha = gate_cache.file_sha256(rel)
            if sha is None:
                continue
            sha_by_rel[rel] = sha
            cached = gate_cache.get_section(rel, sha, section_key)
            if isinstance(cached, list):
                by_file[rel] = [_finding_from_cache_row(r) for r in cached]
                continue
        uncached.append(rel)

    if uncached:
        ran_parallel = False
        if jobs > 1 and len(uncached) >= 64 and diff_ctx is None:
            chunk_count = min(len(uncached), jobs * 2)
            chunk_size = max(1, (len(uncached) + chunk_count - 1) // chunk_count)
            batches = [
                (abs_root, uncached[i : i + chunk_size], cfg.redactors)
                for i in range(0, len(uncached), chunk_size)
            ]
            try:
                try:
                    from . import gate_cache as _gc6
                except ImportError:
                    import gate_cache as _gc6  # type: ignore[no-redef]
                mapped_6 = (
                    gate_cache.map_batches(_sec006_batch_worker, batches, jobs)
                    if gate_cache is not None and hasattr(gate_cache, "map_batches")
                    else None
                )
                if mapped_6 is None:
                    with _gc6.make_process_pool(jobs) as pool:
                        mapped_6 = list(pool.map(_sec006_batch_worker, batches))
                for batch_res in mapped_6:
                    for rel, rows in batch_res:
                        by_file[rel] = [_finding_from_cache_row(r) for r in rows]
                        if use_cache:
                            gate_cache.put_section(rel, sha_by_rel.get(rel), section_key, rows)
                ran_parallel = True
            except (OSError, RuntimeError, PermissionError):
                ran_parallel = False

        if not ran_parallel:
            for rel in uncached:
                text = reader(rel)
                if not text:
                    if use_cache:
                        gate_cache.put_section(rel, sha_by_rel.get(rel), section_key, [])
                    continue
                f_list = _eval_sec006_single_file(rel, text, cfg.redactors, diff_ctx)
                by_file[rel] = f_list
                if use_cache:
                    gate_cache.put_section(
                        rel, sha_by_rel.get(rel), section_key, [_finding_to_cache_row(f) for f in f_list]
                    )

    findings: list[SecurityGraphFinding] = []
    for rel in candidates:
        f_list = by_file.get(rel)
        if f_list:
            findings.extend(f_list)
    return findings


# ---------------------------------------------------------------------------
# Rule 2: SEC004 (warning) - Tenant-Scope Graph Check (backend-api -> data-access)
# ---------------------------------------------------------------------------

_DEFAULT_TENANT_TOKEN_RE = re.compile(
    r"""\b(?:workspace_?id|tenant_?id|organization_?id|org_?id|user_?id|account_?id|team_?id|owner_?id|member_?id|company_?id|customer_?id|project_?id|space_?id|actor_?id"""
    r"""|assert_?tenant\w*|scope_?to_?tenant\w*|with_?workspace\w*|with_?tenant\w*|require_?tenant\w*|check_?tenant\w*|verify_?tenant\w*|tenant_?scope\w*|workspace_?scope\w*"""
    r"""|assert_?workspace\w*|assert_?org\w*|assert_?ownership\w*|authorize_?resource\w*|check_?access\w*|can_?access\w*|enforce_?policy\w*|set_?tenant_?context\w*"""
    r"""|TenantContext|WorkspaceContext|TenantGuard|WorkspaceGuard|OrgGuard|CurrentTenant|CurrentWorkspace|CurrentOrganization|CurrentUser|get_current_user|getCurrentUser"""
    r"""|req\.user|request\.user|ctx\.user|session\.user|auth\.user|req\.workspace|req\.tenant|req\.org)\b""",
    re.IGNORECASE,
)

_PUBLIC_OR_HEALTH_PATH_RE = re.compile(
    r"""(?:^|/)(?:health|healthz|health-?check|health_check|live|livez|liveness|ready|readyz|readiness"""
    r"""|ping|status|metrics|version|login|signin|sign-in|signup|sign-up|register|logout|signout"""
    r"""|forgot-password|reset-password|verify-email|confirm-email|oauth|oauth2|oidc|callback"""
    r"""|public|api-docs|swagger-ui|redoc|\.well-known|[a-z0-9_-]*webhooks?)(?:/|$)"""
    r"""|^/docs/?$"""
    r"""|(?:^|/)(?:jwks|openapi|swagger)(?:\.[A-Za-z0-9]+)?(?:/|$)""",
    re.IGNORECASE,
)

_GLOBAL_READONLY_PATH_RE = re.compile(
    r"""(?:^|/)(?:countries|currencies|languages|locales|timezones|plans|pricing|catalog|categories"""
    r"""|regions|models|providers|templates|schemas|constants|features|flags|announcements"""
    r"""|meta|info|enums|reference|dictionaries|industries|tags|changelog|releases)(?:/|$)""",
    re.IGNORECASE,
)

_GLOBAL_REFERENCE_TABLES: frozenset[str] = frozenset({
    "countries", "currencies", "languages", "locales", "timezones", "plans",
    "pricing", "categories", "regions", "models", "providers", "templates",
    "feature_flags", "system_settings", "migrations", "schema_migrations",
    "announcements", "enums", "dictionaries", "industries",
})

_PUBLIC_DECORATOR_RE = re.compile(
    r"""(?:@(?:Public|IsPublic|AllowAnonymous|PermitAll|SkipAuth|NoAuth|BypassAuth|Anonymous)\b|\[AllowAnonymous\]|\bAllowAny\b)""",
    re.IGNORECASE,
)

_DATA_SINK_FALLBACK_RE = re.compile(
    r"""\b(?:prisma\.\w+\.(?:findMany|findUnique|findFirst|create|update|delete|upsert|count|aggregate)"""
    r"""|drizzle\.(?:select|insert|update|delete)"""
    r"""|\b(?:entityManager|manager|queryRunner|db|pool|conn|cursor|session|knex|sequelize|mongoose|drive|driveClient|storageClient|s3Client|bucket)\s*\.\s*(?:query|execute|select|insert|update|delete|find|findOne|findMany|findUnique|findFirst|createQueryBuilder|rawQuery|get|put|list|read|write|upload|download)\s*\()""",
)


def _has_tenant_scope(text: str, extra_helpers: Sequence[str]) -> bool:
    if not text:
        return False
    if _DEFAULT_TENANT_TOKEN_RE.search(text):
        return True
    for helper in extra_helpers:
        h = helper.strip()
        if not h:
            continue
        if h.endswith("*"):
            pat = rf"\b{re.escape(h[:-1])}\w*"
        else:
            pat = rf"\b{re.escape(h)}\b"
        if re.search(pat, text, re.IGNORECASE):
            return True
    return False


def _route_handler_snippet(rel: str, text: str, route_line: int) -> tuple[str, int]:
    ext = _file_ext(rel)
    if ext in _PY_EXTS:
        return _extract_py_block_body(text, route_line)
    return _extract_c_block_body(text, route_line, ext)


def _route_is_public_or_global(
    route: Any,
    text: str,
    node_map: Mapping[str, Any],
    public_routes: Sequence[str],
) -> bool:
    method = str(getattr(route, "method", "GET") or "GET").upper()
    path = str(getattr(route, "path", "") or "")
    line = int(getattr(route, "line", 1) or 1)
    rel = _norm_rel(str(getattr(route, "file", "") or ""))

    if _PUBLIC_OR_HEALTH_PATH_RE.search(path):
        return True
    if method == "GET" and _GLOBAL_READONLY_PATH_RE.search(path):
        return True
    for pub_pat in public_routes:
        if pub_pat and (path == pub_pat or path.startswith(pub_pat.rstrip("*"))):
            return True

    # Check node tags for public-route
    ninfo = node_map.get(rel)
    if ninfo is not None:
        tags = getattr(ninfo, "tags", frozenset())
        if any(t in ("public-route", "public_route", "public") for t in tags):
            return True

    # Check contiguous decorators/attributes attached directly to `line` (never crossing sibling routes)
    lines = text.splitlines()
    if lines and 1 <= line <= len(lines):
        idx = line - 1
        attached: list[str] = [lines[idx]]
        up = idx - 1
        while up >= max(0, idx - 8):
            s = lines[up].strip()
            if not s or s == "}" or re.match(r"""^@(?:Get|Post|Put|Patch|Delete|Options|Head|All)\s*\(""", s, re.IGNORECASE):
                break
            if s.startswith(("@", "#[", "[AllowAnonymous")):
                attached.append(lines[up])
                up -= 1
                continue
            break
        for down in range(idx + 1, min(len(lines), idx + 4)):
            s = lines[down].strip()
            if not s or s == "}" or re.match(r"""^@(?:Get|Post|Put|Patch|Delete|Options|Head|All)\s*\(""", s, re.IGNORECASE):
                break
            attached.append(lines[down])
            if "{" in s or s.endswith(":"):
                break
        if _PUBLIC_DECORATOR_RE.search("\n".join(attached)):
            return True
    # Controller class-level @Public()
    if re.search(
        r"""@(?:Public|IsPublic|AllowAnonymous|SkipAuth)\s*(?:\([^)]*\))?(?:\s*@[^\n]*)*\s*(?:export\s+)?class\b""",
        text,
        re.IGNORECASE,
    ):
        return True
    return False


def _hop1_targets_for_handler(
    route_file: str,
    route_text: str,
    handler_body: str,
    neighbors: Sequence[str],
) -> list[str]:
    """Narrow hop-1 edges to callees actually referenced by `handler_body` when identifiable."""
    if len(neighbors) <= 1:
        return list(neighbors)
    matched: list[str] = []
    # Map constructor/import identifiers in route_file to neighbor basenames
    for nb in neighbors:
        base = os.path.basename(nb).split(".", 1)[0]
        tokens = [t.lower() for t in re.split(r"[^A-Za-z0-9]+", base) if len(t) >= 3]
        if not tokens:
            continue
        # Look for imported symbol or service property referencing this module stem
        body_low = handler_body.lower()
        if any(tok in body_low for tok in tokens):
            matched.append(nb)
    return matched if matched else list(neighbors)


def evaluate_sec004(
    abs_root: str,
    surf_inventory: Any,
    fwd_adj: Mapping[str, Sequence[str]],
    *,
    scoped_files: Optional[set[str]] = None,
    diff_ctx: Any = None,
    node_map: Optional[Mapping[str, Any]] = None,
    caps_by_file: Optional[Mapping[str, Sequence[tuple[str, int, str]]]] = None,
    config: Optional[SecurityGateConfig] = None,
    read_file: Optional[ReadFileFn] = None,
    max_hops: int = 3,
) -> list[SecurityGraphFinding]:
    """SEC004 (warning): Non-public backend-api route reaching data-access sink without tenant scope."""
    if surf_inventory is None:
        return []
    backend_routes = getattr(surf_inventory, "backend_api", ()) or ()
    if not backend_routes:
        return []

    cfg = config or SecurityGateConfig()
    reader = read_file or _default_reader(abs_root)
    nmap = node_map or {}
    caps = caps_by_file or {}

    # Index data-access sinks from surfaces inventory (role in query/io, skip pure global tables)
    data_sinks_by_file: dict[str, list[str]] = {}
    for entry in getattr(surf_inventory, "data_access", ()) or ():
        role = str(getattr(entry, "role", "") or "")
        kind = str(getattr(entry, "kind", "") or "")
        if role not in ("query", "io") and kind not in ("query-table", "orm-query", "filesystem"):
            continue
        ef = _norm_rel(str(getattr(entry, "file", "") or ""))
        tgt = str(getattr(entry, "target", "") or kind or "data-access")
        if tgt.lower() in _GLOBAL_REFERENCE_TABLES:
            continue
        data_sinks_by_file.setdefault(ef, []).append(tgt)

    def _sinks_in_file(fpath: str, text: Optional[str]) -> list[str]:
        if fpath in data_sinks_by_file:
            return data_sinks_by_file[fpath]
        file_caps = caps.get(fpath, ())
        cap_hits = [c[0] for c in file_caps if c[0] in ("sql", "db-client", "filesystem")]
        if cap_hits:
            return cap_hits
        if text:
            m = _DATA_SINK_FALLBACK_RE.search(text)
            if m:
                return [m.group(0).strip().rstrip("(")]
        return []

    findings: list[SecurityGraphFinding] = []
    for route in backend_routes:
        if getattr(route, "framework", "") == "openapi":
            continue
        rfile = _norm_rel(str(getattr(route, "file", "") or ""))
        if not rfile or _is_test_or_support_file(rfile):
            continue
        if scoped_files is not None and rfile not in scoped_files:
            continue

        rtext = reader(rfile)
        if not rtext:
            continue
        rline = max(1, int(getattr(route, "line", 1) or 1))
        handler_body, handler_end = _route_handler_snippet(rfile, rtext, rline)
        if not _span_overlaps_diff(rfile, rline, handler_end, diff_ctx):
            continue
        if _route_is_public_or_global(route, rtext, nmap, cfg.public_routes):
            continue
        # If the route handler itself references tenant-scope tokens, it is scoped.
        if _has_tenant_scope(handler_body, cfg.tenant_helpers):
            continue

        # Also check class-level tenant decorator/guard on the controller class
        if re.search(
            r"""@(?:UseGuards\s*\([^)]*(?:Tenant|Workspace|Org)\w*[^)]*\)|TenantScoped|WorkspaceScoped)\b""",
            rtext,
            re.IGNORECASE,
        ):
            continue

        # BFS up to `max_hops` from route.file to any data-access sink
        found_unscoped_path: Optional[tuple[list[str], str]] = None

        # Depth 0: sink directly inside the handler body
        direct_sinks = _sinks_in_file(rfile, handler_body)
        if direct_sinks and _DATA_SINK_FALLBACK_RE.search(handler_body):
            found_unscoped_path = ([rfile], direct_sinks[0])

        if found_unscoped_path is None:
            raw_neighbors = sorted(
                _norm_rel(n) for n in fwd_adj.get(rfile, ())
                if not _norm_rel(n).startswith("pkg:") and not _is_test_or_support_file(n) and _norm_rel(n) != rfile
            )
            hop1 = _hop1_targets_for_handler(rfile, rtext, handler_body, raw_neighbors)
            visited: set[str] = {rfile}
            queue: deque[tuple[str, list[str], int]] = deque()
            for nb in hop1:
                visited.add(nb)
                queue.append((nb, [rfile, nb], 1))

            while queue:
                cur, path, depth = queue.popleft()
                ctext = reader(cur)
                # If an intermediate/sink callee handles tenant scoping, stop descending this branch
                if ctext and _has_tenant_scope(ctext, cfg.tenant_helpers):
                    continue
                sinks = _sinks_in_file(cur, ctext)
                if sinks:
                    found_unscoped_path = (path, sinks[0])
                    break
                if depth >= max_hops:
                    continue
                for nxt_raw in sorted(fwd_adj.get(cur, ())):
                    nxt = _norm_rel(nxt_raw)
                    if nxt in visited or nxt.startswith("pkg:") or _is_test_or_support_file(nxt):
                        continue
                    visited.add(nxt)
                    queue.append((nxt, path + [nxt], depth + 1))

        if found_unscoped_path is None:
            continue

        path, sink_label = found_unscoped_path
        method = str(getattr(route, "method", "ANY") or "ANY").upper()
        rpath = str(getattr(route, "path", "/") or "/")
        sym = f"{method} {rpath}"
        chain = " -> ".join(path)
        fp = make_fingerprint("SEC004", "security", rfile, sym, f"{path[-1]}:{sink_label}")
        findings.append(SecurityGraphFinding(
            rule_id="SEC004",
            family="security",
            severity="warning",
            file=rfile,
            line=rline,
            end_line=max(rline, handler_end),
            symbol=sym,
            message=(
                f"Route '{sym}' in '{rfile}:{rline}' reaches data-access sink '{sink_label}' "
                f"via {chain} without passing or checking a tenant-scope token"
            ),
            hint=(
                f"Pass and enforce tenant scope (workspaceId/tenantId/organizationId/userId or "
                f"assertTenant*/scopeToTenant*/withWorkspace*) on '{sym}' before accessing '{sink_label}'."
            ),
            fingerprint=fp,
            metadata={
                "method": method,
                "path": rpath,
                "sink": sink_label,
                "sink_file": path[-1],
                "hop_depth": len(path) - 1,
                "chain": path,
            },
        ))

    return findings


# ---------------------------------------------------------------------------
# Rule 3: SEC005 (warning) - Unsanitized Error / Internal-Host Disclosure
# ---------------------------------------------------------------------------

_DEFAULT_SANITIZER_PREFIXES: tuple[str, ...] = (
    "sanitize",
    "formatpublicerror",
    "topublicerror",
    "safeerror",
    "maskerror",
    "redacterror",
    "mappublicerror",
    "publicerrormessage",
    "stripinternal",
    "scruberror",
    "userfacingerror",
)

_JS_CATCH_RE = re.compile(r"""\bcatch\s*\(\s*([A-Za-z_$][A-Za-z0-9_$]*)(?:\s*:\s*[^)]+)?\s*\)\s*\{""")
_PY_EXCEPT_RE = re.compile(r"""^[ \t]*except\b[^:\n]*\bas\s+([A-Za-z_][A-Za-z0-9_]*)\s*:""", re.MULTILINE)

_JS_HTTP_RESPONSE_SINK_RE = re.compile(
    r"""(?:\b(?:res|response|reply|c|ctx)\s*\.\s*(?:status\s*\([^)]*\)\s*\.\s*|code\s*\([^)]*\)\s*\.\s*)?(?:json|send)\s*\("""
    r"""|\b(?:NextResponse|Response)\s*\.\s*json\s*\("""
    r"""|\bnew\s+(?:HttpException|BadRequestException|InternalServerErrorException|BadGatewayException|ServiceUnavailableException|ForbiddenException|UnprocessableEntityException)\s*\("""
    r"""|\breturn\s*\{[^;{}]*(?:error|message|detail|processing_error|processingError)\s*:"""
    r"""|\b(?:processing_error|processingError)\s*(?::|=))""",
)

_PY_HTTP_RESPONSE_SINK_RE = re.compile(
    r"""(?:\b(?:JSONResponse|PlainTextResponse|Response|JsonResponse|HTTPException|jsonify|make_response|abort)\s*\("""
    r"""|\breturn\s*\{[^}\n]*['"](?:error|message|detail|processing_error)['"]\s*:"""
    r"""|\bprocessing_error\s*=)""",
)

_UPSTREAM_TEXT_ASSIGN_JS_RE = re.compile(
    r"""\b(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(?:await\s+)?[A-Za-z_$][A-Za-z0-9_$.]*\.(?:text|json)\s*\(\s*\)""",
)

_UPSTREAM_TEXT_ASSIGN_PY_RE = re.compile(
    r"""\b([A-Za-z_][A-Za-z0-9_]*)\s*=\s*[A-Za-z_][A-Za-z0-9_.]*\.(?:text|content)\b""",
)


def _is_sanitizer_name(fn_name: str, extra_sanitizers: Sequence[str]) -> bool:
    base = fn_name.rsplit(".", 1)[-1].strip().lower()
    if not base:
        return False
    for pref in _DEFAULT_SANITIZER_PREFIXES:
        if base.startswith(pref):
            return True
    for custom in extra_sanitizers:
        clow = custom.strip().lower()
        if not clow:
            continue
        if clow.endswith("*"):
            if base.startswith(clow[:-1]):
                return True
        elif base == clow or base.startswith(clow):
            return True
    return False


def _strip_sanitizer_calls(expr: str, extra_sanitizers: Sequence[str]) -> str:
    out: list[str] = []
    n = len(expr)
    i = 0
    call_re = re.compile(r"""[A-Za-z_$][A-Za-z0-9_$.]*\s*\(""")
    while i < n:
        m = call_re.match(expr, i)
        if m:
            fn_name = m.group(0)[:-1].strip()
            open_p = m.end() - 1
            if _is_sanitizer_name(fn_name, extra_sanitizers):
                close_p = _extract_balanced(expr, open_p, "(", ")")
                if close_p != -1:
                    out.append(" __SANITIZED__ ")
                    i = close_p + 1
                    continue
        out.append(expr[i])
        i += 1
    return "".join(out)


def _extract_sink_expression(text: str, match: re.Match[str]) -> str:
    matched = match.group(0)
    if matched.endswith("("):
        close_p = _extract_balanced(text, match.end() - 1, "(", ")")
        if close_p != -1:
            return text[match.start():close_p + 1]
    if "{" in matched:
        open_b = text.find("{", match.start())
        if open_b != -1:
            close_b = _extract_balanced(text, open_b, "{", "}")
            if close_b != -1:
                return text[match.start():close_b + 1]
    # Assignment / single statement up to newline or semicolon
    end_nl = text.find("\n", match.end())
    end_semi = text.find(";", match.end())
    ends = [p for p in (end_nl, end_semi) if p != -1]
    end_pos = min(ends) if ends else len(text)
    return text[match.start():end_pos]


_INTERNAL_RESULT_RETURN_RE = re.compile(
    r"""\breturn\s*\{[^;{}]*(?:(?:\bok|\bsuccess|\bisOk|\bis_ok)\s*:\s*false\b|\btag\s*:\s*['"]Err['"]|\bstatus\s*:\s*['"]error['"])""",
    re.IGNORECASE,
)

_HTTP_FILE_HINT_RE = re.compile(
    r"""(?:controller|route|router|handler|endpoint|proxy|webhook|gateway|api|view)""",
    re.IGNORECASE,
)

_HTTP_CONTENT_HINT_RE = re.compile(
    r"""(?:@(?:Controller|Get|Post|Put|Patch|Delete)\s*\(|\b(?:res|response|reply)\s*\.\s*(?:status|json|send|code)\s*\(|\b(?:NextResponse|HttpException|FastAPI|APIRouter|JSONResponse|HTTPException)\b|\bexpress\s*\(\s*\)|\bfastify\s*\(\s*\))""",
)


def _is_bare_return_allowed_as_http_sink(rel: str, text: str, expr: str) -> bool:
    """Only treat bare `return { ... }` as an HTTP DTO sink in HTTP files and non-Result returns."""
    stripped = expr.lstrip()
    if not stripped.startswith("return"):
        return True
    # Explicit `processing_error` / `processingError` DTO field is always checked
    if re.search(r"""\b(?:processing_error|processingError)\b""", stripped):
        return True
    # Skip internal Result/ADT error objects like `{ ok: false, error }`, `{ success: false, message }`, `{ tag: 'Err', error }`
    if _INTERNAL_RESULT_RETURN_RE.match(stripped):
        return False
    # Require HTTP handler/controller file context for bare `return { error/message/detail: ... }`
    return bool(_HTTP_FILE_HINT_RE.search(rel) or _HTTP_CONTENT_HINT_RE.search(text))


def _scan_sec005_js(
    rel: str,
    text: str,
    extra_sanitizers: Sequence[str],
    diff_ctx: Any,
) -> list[SecurityGraphFinding]:
    cleaned = _strip_c_comments(text, _file_ext(rel))
    findings: list[SecurityGraphFinding] = []
    seen_lines: set[int] = set()

    # 1. Inspect `catch (err) { ... }` blocks
    for cm in _JS_CATCH_RE.finditer(cleaned):
        err_var = cm.group(1)
        open_b = cm.end() - 1
        close_b = _extract_balanced(cleaned, open_b, "{", "}")
        if close_b == -1:
            continue
        body = cleaned[open_b + 1:close_b]
        body_offset = open_b + 1

        # Track 1-hop tainted local variables assigned from raw err.message / err.stack / String(err)
        raw_err_pat = re.compile(
            rf"""(?:\b{re.escape(err_var)}\s*(?:\?\.|\.)\s*(?:message|stack|cause)\b"""
            rf"""|\(\s*{re.escape(err_var)}\s+as\s+Error\s*\)\s*\.\s*(?:message|stack)\b"""
            rf"""|\bString\s*\(\s*{re.escape(err_var)}\s*\)"""
            rf"""|\$\{{\s*{re.escape(err_var)}(?:\.(?:message|stack))?\s*\}})"""
        )
        tainted_vars: set[str] = set()
        for am in re.finditer(r"""\b(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*([^\n;]+)""", body):
            rhs = _strip_sanitizer_calls(am.group(2), extra_sanitizers)
            if raw_err_pat.search(rhs):
                tainted_vars.add(am.group(1))

        for sm in _JS_HTTP_RESPONSE_SINK_RE.finditer(body):
            expr = _extract_sink_expression(body, sm)
            if not _is_bare_return_allowed_as_http_sink(rel, cleaned, expr):
                continue
            sanitized = _strip_sanitizer_calls(expr, extra_sanitizers)
            hit_label: Optional[str] = None
            rm = raw_err_pat.search(sanitized)
            if rm:
                hit_label = rm.group(0).strip()
            else:
                for tv in sorted(tainted_vars):
                    if re.search(rf"""(?<![A-Za-z0-9_$.]){re.escape(tv)}(?![A-Za-z0-9_$])""", sanitized):
                        # Ignore if it's only an object key like `{ msg: "safe" }`
                        for vm in re.finditer(rf"""\b{re.escape(tv)}\b""", sanitized):
                            if not sanitized[vm.end():].lstrip().startswith(":"):
                                hit_label = f"{err_var}.message (via {tv})"
                                break
                    if hit_label:
                        break
            if not hit_label:
                continue
            line_no = _line_number_at(cleaned, body_offset + sm.start())
            if line_no in seen_lines or not _span_overlaps_diff(rel, line_no, line_no, diff_ctx):
                continue
            seen_lines.add(line_no)
            fp = make_fingerprint("SEC005", "security", rel, hit_label, f"catch:{line_no}")
            findings.append(SecurityGraphFinding(
                rule_id="SEC005",
                family="security",
                severity="warning",
                file=rel,
                line=line_no,
                end_line=line_no,
                symbol=hit_label,
                message=(
                    f"Catch handler in '{rel}:{line_no}' returns unsanitized raw error "
                    f"'{hit_label}' in HTTP response DTO"
                ),
                hint=(
                    f"Sanitize '{hit_label}' through sanitize*/formatPublicError* (or configured "
                    f"security.sanitizers) before returning it in HTTP responses to avoid internal-host/stack disclosure."
                ),
                fingerprint=fp,
                metadata={"source": "catch", "expression": hit_label},
            ))

    # 2. Inspect raw upstream fetch `response.text()` flowing into HTTP error responses
    if "fetch(" in cleaned or ".text()" in cleaned:
        tainted_resp_vars: set[str] = set()
        for am in _UPSTREAM_TEXT_ASSIGN_JS_RE.finditer(cleaned):
            rhs = _strip_sanitizer_calls(am.group(0), extra_sanitizers)
            if ".text()" in rhs:
                tainted_resp_vars.add(am.group(1))
        direct_resp_pat = re.compile(r"""\b(?:res|resp|response|upstream)\w*\s*\.\s*text\s*\(\s*\)""")
        for sm in _JS_HTTP_RESPONSE_SINK_RE.finditer(cleaned):
            expr = _extract_sink_expression(cleaned, sm)
            if not _is_bare_return_allowed_as_http_sink(rel, cleaned, expr):
                continue
            sanitized = _strip_sanitizer_calls(expr, extra_sanitizers)
            hit_label = None
            dm = direct_resp_pat.search(sanitized)
            if dm:
                hit_label = dm.group(0).strip()
            else:
                for tv in sorted(tainted_resp_vars):
                    for vm in re.finditer(rf"""\b{re.escape(tv)}\b""", sanitized):
                        if not sanitized[vm.end():].lstrip().startswith(":"):
                            hit_label = f"response.text() (via {tv})"
                            break
                    if hit_label:
                        break
            if not hit_label:
                continue
            line_no = _line_number_at(cleaned, sm.start())
            if line_no in seen_lines or not _span_overlaps_diff(rel, line_no, line_no, diff_ctx):
                continue
            seen_lines.add(line_no)
            fp = make_fingerprint("SEC005", "security", rel, hit_label, f"fetch:{line_no}")
            findings.append(SecurityGraphFinding(
                rule_id="SEC005",
                family="security",
                severity="warning",
                file=rel,
                line=line_no,
                end_line=line_no,
                symbol=hit_label,
                message=(
                    f"HTTP response in '{rel}:{line_no}' forwards raw upstream body "
                    f"'{hit_label}' without sanitization"
                ),
                hint=(
                    "Do not forward raw upstream response.text() to clients; map to a sanitized "
                    "public error via sanitize*/formatPublicError*."
                ),
                fingerprint=fp,
                metadata={"source": "upstream-response", "expression": hit_label},
            ))

    return findings


def _scan_sec005_py(
    rel: str,
    text: str,
    extra_sanitizers: Sequence[str],
    diff_ctx: Any,
) -> list[SecurityGraphFinding]:
    findings: list[SecurityGraphFinding] = []
    seen_lines: set[int] = set()

    # 1. Inspect `except ... as e:` blocks
    for em in _PY_EXCEPT_RE.finditer(text):
        err_var = em.group(1)
        start_ln = _line_number_at(text, em.start())
        body, _ = _extract_py_block_body(text, start_ln)
        raw_err_pat = re.compile(
            rf"""(?:\bstr\s*\(\s*{re.escape(err_var)}\s*\)|\brepr\s*\(\s*{re.escape(err_var)}\s*\)"""
            rf"""|\btraceback\.format_exc\s*\(\s*\)|\{{\s*{re.escape(err_var)}\s*(?:![sr])?\}}"""
            rf"""|\b{re.escape(err_var)}\.response\.text\b)"""
        )
        tainted_vars: set[str] = set()
        for am in re.finditer(r"""^[ \t]*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+)$""", body, re.MULTILINE):
            rhs = _strip_sanitizer_calls(am.group(2), extra_sanitizers)
            if raw_err_pat.search(rhs):
                tainted_vars.add(am.group(1))

        for sm in _PY_HTTP_RESPONSE_SINK_RE.finditer(body):
            expr = _extract_sink_expression(body, sm)
            sanitized = _strip_sanitizer_calls(expr, extra_sanitizers)
            hit_label: Optional[str] = None
            rm = raw_err_pat.search(sanitized)
            if rm:
                hit_label = rm.group(0).strip()
            else:
                for tv in sorted(tainted_vars):
                    if re.search(rf"""\b{re.escape(tv)}\b""", sanitized):
                        hit_label = f"str({err_var}) (via {tv})"
                        break
            if not hit_label:
                continue
            rel_ln = start_ln + body.count("\n", 0, sm.start())
            if rel_ln in seen_lines or not _span_overlaps_diff(rel, rel_ln, rel_ln, diff_ctx):
                continue
            seen_lines.add(rel_ln)
            fp = make_fingerprint("SEC005", "security", rel, hit_label, f"except:{rel_ln}")
            findings.append(SecurityGraphFinding(
                rule_id="SEC005",
                family="security",
                severity="warning",
                file=rel,
                line=rel_ln,
                end_line=rel_ln,
                symbol=hit_label,
                message=(
                    f"Exception handler in '{rel}:{rel_ln}' exposes raw error "
                    f"'{hit_label}' in HTTP response DTO"
                ),
                hint=(
                    f"Sanitize '{hit_label}' through sanitize*/formatPublicError* (or configured "
                    f"security.sanitizers) before returning it in HTTP responses."
                ),
                fingerprint=fp,
                metadata={"source": "except", "expression": hit_label},
            ))

    # 2. Inspect httpx/requests raw `response.text` flowing into HTTP responses
    if any(tok in text for tok in ("httpx", "requests", "aiohttp")):
        tainted_resp: set[str] = set()
        for am in _UPSTREAM_TEXT_ASSIGN_PY_RE.finditer(text):
            rhs = _strip_sanitizer_calls(am.group(0), extra_sanitizers)
            if ".text" in rhs:
                tainted_resp.add(am.group(1))
        direct_pat = re.compile(r"""\b(?:res|resp|response|r|upstream)\w*\.text\b""")
        for sm in _PY_HTTP_RESPONSE_SINK_RE.finditer(text):
            expr = _extract_sink_expression(text, sm)
            sanitized = _strip_sanitizer_calls(expr, extra_sanitizers)
            hit_label = None
            dm = direct_pat.search(sanitized)
            if dm:
                hit_label = dm.group(0).strip()
            else:
                for tv in sorted(tainted_resp):
                    if re.search(rf"""\b{re.escape(tv)}\b""", sanitized):
                        hit_label = f"response.text (via {tv})"
                        break
            if not hit_label:
                continue
            line_no = _line_number_at(text, sm.start())
            if line_no in seen_lines or not _span_overlaps_diff(rel, line_no, line_no, diff_ctx):
                continue
            seen_lines.add(line_no)
            fp = make_fingerprint("SEC005", "security", rel, hit_label, f"httpx:{line_no}")
            findings.append(SecurityGraphFinding(
                rule_id="SEC005",
                family="security",
                severity="warning",
                file=rel,
                line=line_no,
                end_line=line_no,
                symbol=hit_label,
                message=(
                    f"HTTP response in '{rel}:{line_no}' forwards raw upstream payload "
                    f"'{hit_label}' without sanitization"
                ),
                hint=(
                    "Sanitize upstream response.text via sanitize*/formatPublicError* before "
                    "exposing error details in HTTP responses."
                ),
                fingerprint=fp,
                metadata={"source": "upstream-response", "expression": hit_label},
            ))

    return findings


def _eval_sec005_single_file(
    rel: str,
    text: str,
    sanitizers: tuple[str, ...],
    diff_ctx: Any = None,
) -> list[SecurityGraphFinding]:
    ext = _file_ext(rel)
    if ext in _JS_EXTS:
        if "catch" not in text and ".text()" not in text:
            return []
        return _scan_sec005_js(rel, text, sanitizers, diff_ctx)
    if "except" not in text and ".text" not in text:
        return []
    return _scan_sec005_py(rel, text, sanitizers, diff_ctx)


def _sec005_batch_worker(
    args: tuple[str, list[str], tuple[str, ...]],
) -> list[tuple[str, list[list[Any]]]]:
    abs_root, rels, sanitizers = args
    out: list[tuple[str, list[list[Any]]]] = []
    for rel in rels:
        full = os.path.join(abs_root, rel)
        try:
            if os.path.getsize(full) > 2 * 1024 * 1024:
                continue
            with open(full, "r", encoding="utf-8", errors="replace") as handle:
                text = handle.read()
        except OSError:
            continue
        f_list = _eval_sec005_single_file(rel, text, sanitizers, None)
        out.append((rel, [_finding_to_cache_row(f) for f in f_list]))
    return out


def evaluate_sec005(
    abs_root: str,
    scoped_files: Sequence[str],
    *,
    config: Optional[SecurityGateConfig] = None,
    diff_ctx: Any = None,
    read_file: Optional[ReadFileFn] = None,
    jobs: int = 1,
    gate_cache: Optional[Any] = None,
) -> list[SecurityGraphFinding]:
    """SEC005 (warning): Unsanitized error / internal-host disclosure in HTTP error responses."""
    cfg = config or SecurityGateConfig()
    reader = read_file or _default_reader(abs_root)
    candidates: list[str] = []
    for raw_rel in sorted(set(scoped_files)):
        rel = _norm_rel(raw_rel)
        if _is_test_or_support_file(rel):
            continue
        if _file_ext(rel) not in (_JS_EXTS | _PY_EXTS):
            continue
        candidates.append(rel)

    use_cache = gate_cache is not None and gate_cache.enabled and diff_ctx is None
    sec5_sig = hashlib.sha256("\0".join(sorted(cfg.sanitizers)).encode("utf-8")).hexdigest()[:12]
    section_key = f"sec005:{sec5_sig}"

    by_file: dict[str, list[SecurityGraphFinding]] = {}
    uncached: list[str] = []
    sha_by_rel: dict[str, Optional[str]] = {}

    for rel in candidates:
        if use_cache:
            sha = gate_cache.file_sha256(rel)
            if sha is None:
                continue
            sha_by_rel[rel] = sha
            cached = gate_cache.get_section(rel, sha, section_key)
            if isinstance(cached, list):
                by_file[rel] = [_finding_from_cache_row(r) for r in cached]
                continue
        uncached.append(rel)

    if uncached:
        ran_parallel = False
        if jobs > 1 and len(uncached) >= 64 and diff_ctx is None:
            chunk_count = min(len(uncached), jobs * 2)
            chunk_size = max(1, (len(uncached) + chunk_count - 1) // chunk_count)
            batches = [
                (abs_root, uncached[i : i + chunk_size], cfg.sanitizers)
                for i in range(0, len(uncached), chunk_size)
            ]
            try:
                try:
                    from . import gate_cache as _gc5
                except ImportError:
                    import gate_cache as _gc5  # type: ignore[no-redef]
                mapped_5 = (
                    gate_cache.map_batches(_sec005_batch_worker, batches, jobs)
                    if gate_cache is not None and hasattr(gate_cache, "map_batches")
                    else None
                )
                if mapped_5 is None:
                    with _gc5.make_process_pool(jobs) as pool:
                        mapped_5 = list(pool.map(_sec005_batch_worker, batches))
                for batch_res in mapped_5:
                    for rel, rows in batch_res:
                        by_file[rel] = [_finding_from_cache_row(r) for r in rows]
                        if use_cache:
                            gate_cache.put_section(rel, sha_by_rel.get(rel), section_key, rows)
                ran_parallel = True
            except (OSError, RuntimeError, PermissionError):
                ran_parallel = False

        if not ran_parallel:
            for rel in uncached:
                text = reader(rel)
                if not text:
                    if use_cache:
                        gate_cache.put_section(rel, sha_by_rel.get(rel), section_key, [])
                    continue
                f_list = _eval_sec005_single_file(rel, text, cfg.sanitizers, diff_ctx)
                by_file[rel] = f_list
                if use_cache:
                    gate_cache.put_section(
                        rel, sha_by_rel.get(rel), section_key, [_finding_to_cache_row(f) for f in f_list]
                    )

    findings: list[SecurityGraphFinding] = []
    for rel in candidates:
        f_list = by_file.get(rel)
        if f_list:
            findings.extend(f_list)
    return findings


# ---------------------------------------------------------------------------
# Rule 4: SEC007 (error) - Agent Tool Boundary Guard
# ---------------------------------------------------------------------------

_DEFAULT_BOUNDARY_WRAPPERS: tuple[str, ...] = (
    "applyChrootGuard",
    "runWebAccess",
    "assertToolBoundary",
    "withToolGuard",
    "enforceSandbox",
)

_FS_CAP_RE = re.compile(
    r"""(?:\bfs\s*\.\s*(?:readFile|writeFile|readdir|unlink|mkdir|stat|open|createReadStream|createWriteStream)\w*"""
    r"""|\b(?:readFileSync|writeFileSync|readFile|writeFile|readdirSync|unlinkSync|mkdirSync|path\.resolve)\s*\("""
    r"""|\bos\.path\b|\bPath\s*\()"""
)
_WEB_CAP_RE = re.compile(
    r"""(?:\b(?:fetch|webFetch)\s*\("""
    r"""|\b(?:axios|httpx|requests|urllib|http|https)\s*\.\s*(?:get|post|put|patch|delete|request|head)\s*\()"""
)
_SIMPLE_STRING_RE = re.compile(r"""'(?:\\.|[^'\\\n])*'|"(?:\\.|[^"\\\n])*"|`(?:\\.|[^`\\])*`""")


@dataclass(frozen=True)
class _RegisteredTool:
    name: str
    file: str
    line: int
    handler_body: str
    handler_ref: str = ""


def _strip_py_comments(text: str) -> str:
    """Replace Python `#` comments and triple-quoted docstrings with spaces, preserving newlines."""
    out: list[str] = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        # Triple-quoted string / docstring: replace content with spaces while preserving newlines
        if ch in ("'", '"') and text[i:i + 3] == ch * 3:
            delim = ch * 3
            out.append("   ")
            i += 3
            while i < n:
                if text[i] == "\\" and i + 1 < n:
                    out.append("\n" if text[i + 1] == "\n" else "  ")
                    i += 2
                    continue
                if text[i:i + 3] == delim:
                    out.append("   ")
                    i += 3
                    break
                out.append("\n" if text[i] == "\n" else " ")
                i += 1
            continue
        # Single-line quoted string: preserve verbatim so `#` inside strings is untouched
        if ch in ("'", '"'):
            quote = ch
            out.append(ch)
            i += 1
            while i < n:
                c = text[i]
                out.append(c)
                if c == "\\" and i + 1 < n:
                    i += 1
                    out.append(text[i])
                    i += 1
                    continue
                if c == quote or c == "\n":
                    i += 1
                    break
                i += 1
            continue
        # Comment starting with `#`: replace until newline
        if ch == "#":
            while i < n and text[i] != "\n":
                out.append(" ")
                i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _parse_effects_table_entries(text: str, table_name: str, rel: str = "") -> dict[str, str]:
    """Parse tool effect entries from `{ tool: 'effect' }` or `new Map([...])` definitions."""
    ext = _file_ext(rel)
    cleaned = _strip_py_comments(text) if ext in _PY_EXTS else _strip_c_comments(text, ext)
    entries: dict[str, str] = {}

    # Form 1: Object literal `BUILT_IN_TOOL_EFFECTS ... = { tool_name: 'effect', ... }`
    obj_pat = re.compile(
        rf"""(?:^|\n)[ \t]*(?:export\s+)?(?:(?:const|let|var)\s+)?{re.escape(table_name)}\b[^=;\n]*=\s*\{{""",
    )
    om = obj_pat.search(cleaned)
    if om:
        open_b = om.end() - 1
        close_b = _extract_balanced(cleaned, open_b, "{", "}")
        if close_b != -1:
            inner = cleaned[open_b + 1:close_b]
            depth = 0
            i = 0
            n = len(inner)
            cur_start = 0
            chunks: list[str] = []
            while i < n:
                c = inner[i]
                if c in ("'", '"', "`"):
                    q = c
                    i += 1
                    while i < n and inner[i] != q:
                        if inner[i] == "\\" and i + 1 < n:
                            i += 2
                            continue
                        i += 1
                    i += 1
                    continue
                if c in ("{", "[", "("):
                    depth += 1
                elif c in ("}", "]", ")"):
                    depth = max(0, depth - 1)
                elif c == "," and depth == 0:
                    chunks.append(inner[cur_start:i])
                    cur_start = i + 1
                i += 1
            if cur_start < n:
                chunks.append(inner[cur_start:])

            key_val_re = re.compile(
                r"""^\s*(?:['"]([A-Za-z0-9_.:-]+)['"]|([A-Za-z_][A-Za-z0-9_]*))\s*:\s*(.+)$""",
                re.DOTALL,
            )
            for chunk in chunks:
                km = key_val_re.match(chunk.strip())
                if km:
                    tname = km.group(1) or km.group(2)
                    tval = km.group(3).strip()
                    entries[tname] = tval
            if entries:
                return entries

    # Form 2: `new Map([...])` (direct `['tool', 'EFFECT']` tuples and `...helper('EFFECT', ['tool1', ...])`)
    map_pat = re.compile(
        rf"""(?:^|\n)[ \t]*(?:export\s+)?(?:(?:const|let|var)\s+)?{re.escape(table_name)}\b[^=;\n]*=\s*new\s+Map(?:\s*<[^>]*>)?\s*\(\s*\[""",
    )
    mm = map_pat.search(cleaned)
    if mm:
        open_sq = mm.end() - 1
        close_sq = _extract_balanced(cleaned, open_sq, "[", "]")
        if close_sq != -1:
            inner = cleaned[open_sq + 1:close_sq]
            # 2a. Spread helper declarations: `..._declare("READ", ["tool_a", "tool_b", ...])`
            spread_re = re.compile(
                r"""\.\.\.\s*[A-Za-z_$][A-Za-z0-9_$.]*\s*\(\s*['"]([A-Za-z0-9_.:-]+)['"]\s*,\s*\[""",
            )
            for sm in spread_re.finditer(inner):
                eff_kind = sm.group(1)
                arr_open = sm.end() - 1
                arr_close = _extract_balanced(inner, arr_open, "[", "]")
                if arr_close == -1:
                    continue
                arr_body = inner[arr_open + 1:arr_close]
                for qm in re.finditer(r"""['"]([A-Za-z0-9_.:-]+)['"]""", arr_body):
                    entries[qm.group(1)] = eff_kind
            # 2b. Direct tuple entries: `['tool_name', 'READ']`
            tuple_re = re.compile(
                r"""\[\s*['"]([A-Za-z0-9_.:-]+)['"]\s*,\s*['"]?([A-Za-z0-9_.:-]+)['"]?\s*(?:as\s+const\s*)?\]""",
            )
            for tm in tuple_re.finditer(inner):
                entries.setdefault(tm.group(1), tm.group(2))

    return entries


def _extract_registered_tools_from_file(rel: str, text: str) -> list[_RegisteredTool]:
    """Extract tool registrations from TS/JS or Python tool registries/handlers."""
    ext = _file_ext(rel)
    if ext in _JS_EXTS:
        cleaned = _strip_c_comments(text, ext)
    elif ext in _PY_EXTS:
        cleaned = _strip_py_comments(text)
    else:
        cleaned = text
    tools: list[_RegisteredTool] = []
    seen: set[tuple[str, int]] = set()

    # Pattern 1: registerTool("name", handler) / defineTool("name", ...)
    reg_call_re = re.compile(
        r"""\b(?:registerTool|defineTool|createTool|addTool|register_tool|define_tool)\s*\(\s*['"]([A-Za-z0-9_.:-]+)['"]\s*,\s*""",
    )
    for m in reg_call_re.finditer(cleaned):
        tname = m.group(1)
        open_p = cleaned.find("(", m.start())
        close_p = _extract_balanced(cleaned, open_p, "(", ")")
        if close_p == -1:
            continue
        ln = _line_number_at(cleaned, m.start())
        if (tname, ln) in seen:
            continue
        seen.add((tname, ln))
        handler_part = cleaned[m.end():close_p].strip()
        ref_m = re.match(r"""^([A-Za-z_$][A-Za-z0-9_$]*)$""", handler_part)
        tools.append(_RegisteredTool(
            name=tname,
            file=rel,
            line=ln,
            handler_body=handler_part,
            handler_ref=ref_m.group(1) if ref_m else "",
        ))

    # Pattern 2: registerTool({ name: "foo", execute(...) { ... } }) or object entries `{ name: "foo", execute/handler/run: ... }`
    obj_tool_re = re.compile(
        r"""\{\s*name\s*:\s*['"]([A-Za-z0-9_.:-]+)['"]""",
    )
    for m in obj_tool_re.finditer(cleaned):
        tname = m.group(1)
        open_b = m.start()
        close_b = _extract_balanced(cleaned, open_b, "{", "}")
        if close_b == -1:
            continue
        obj_body = cleaned[open_b:close_b + 1]
        if not re.search(r"""\b(?:execute|handler|run|invoke)\s*(?:\(|:)""", obj_body):
            continue
        ln = _line_number_at(cleaned, m.start())
        if (tname, ln) in seen:
            continue
        seen.add((tname, ln))
        ref_m = re.search(r"""\b(?:execute|handler|run|invoke)\s*:\s*([A-Za-z_$][A-Za-z0-9_$]*)\s*[,}]""", obj_body)
        tools.append(_RegisteredTool(
            name=tname,
            file=rel,
            line=ln,
            handler_body=obj_body,
            handler_ref=ref_m.group(1) if ref_m else "",
        ))

    return tools


def _resolve_handler_body(
    tool: _RegisteredTool,
    file_text: str,
    fwd_adj: Mapping[str, Sequence[str]],
    reader: ReadFileFn,
) -> str:
    """Resolve handler implementation text (inline + same-file def + 1-hop imported def)."""
    parts = [tool.handler_body]
    if tool.handler_ref:
        fn_pat = re.compile(
            rf"""(?:(?:export\s+)?(?:async\s+)?function\s+{re.escape(tool.handler_ref)}\b|(?:export\s+)?(?:const|let)\s+{re.escape(tool.handler_ref)}\s*=|def\s+{re.escape(tool.handler_ref)}\s*\()"""
        )
        fm = fn_pat.search(file_text)
        if fm:
            ln = _line_number_at(file_text, fm.start())
            body, _ = (
                _extract_py_block_body(file_text, ln)
                if _file_ext(tool.file) in _PY_EXTS
                else _extract_c_block_body(file_text, ln, _file_ext(tool.file))
            )
            parts.append(body)
        else:
            for nb in fwd_adj.get(tool.file, ()):
                nb_rel = _norm_rel(nb)
                nb_txt = reader(nb_rel)
                if not nb_txt:
                    continue
                nfm = fn_pat.search(nb_txt)
                if nfm:
                    ln = _line_number_at(nb_txt, nfm.start())
                    body, _ = (
                        _extract_py_block_body(nb_txt, ln)
                        if _file_ext(nb_rel) in _PY_EXTS
                        else _extract_c_block_body(nb_txt, ln, _file_ext(nb_rel))
                    )
                    parts.append(body)
                    break
    return "\n".join(parts)


def evaluate_sec007(
    abs_root: str,
    all_files: Sequence[str],
    fwd_adj: Mapping[str, Sequence[str]],
    *,
    scoped_files: Optional[set[str]] = None,
    config: Optional[SecurityGateConfig] = None,
    read_file: Optional[ReadFileFn] = None,
    gate_cache: Optional[Any] = None,
) -> list[SecurityGraphFinding]:
    """SEC007 (error): Agent tool boundary guard verification (opt-in or BUILT_IN_TOOL_EFFECTS)."""
    cfg = config or SecurityGateConfig()
    reader = read_file or _default_reader(abs_root)

    # Fast pre-check: find if BUILT_IN_TOOL_EFFECTS exists anywhere when not explicitly configured
    prod_files = sorted(
        _norm_rel(f) for f in all_files
        if not _norm_rel(f).startswith("pkg:")
        and not _is_test_or_support_file(f)
        and _file_ext(f) in (_JS_EXTS | _PY_EXTS)
    )

    specs: list[AgentToolGuardSpec] = list(cfg.agent_tool_guards)
    effects_files_cache: dict[str, dict[str, str]] = {}

    def _load_effects_table(table_name: str, candidate_pool: Sequence[str]) -> tuple[Optional[str], dict[str, str]]:
        needle = table_name.encode("utf-8")
        sec_key = f"sec007_tbl:{table_name}"
        for pf in candidate_pool:
            sha: Optional[str] = None
            if gate_cache is not None and gate_cache.enabled:
                sha = gate_cache.file_sha256(pf)
                if sha is None:
                    continue
                cached_has = gate_cache.get_section(pf, sha, sec_key)
                if cached_has is False:
                    continue
            full = os.path.join(abs_root, pf)
            try:
                raw_bytes = Path(full).read_bytes()
            except OSError:
                continue
            has_needle = needle in raw_bytes
            if gate_cache is not None and sha:
                gate_cache.put_section(pf, sha, sec_key, has_needle)
            if not has_needle:
                continue
            txt = reader(pf)
            if not txt:
                continue
            parsed = _parse_effects_table_entries(txt, table_name, rel=pf)
            if parsed:
                return pf, parsed
        return None, {}

    if not specs:
        # Fast pre-filter: only inspect scoped files + files with tool/effect/agent/registry in path
        # so huge monorepos never scan thousands of unrelated files when SEC007 is not configured.
        focused_pool = [
            pf for pf in prod_files
            if (scoped_files is not None and pf in scoped_files)
            or any(tok in pf.lower() for tok in ("tool", "effect", "agent", "registry"))
        ]
        if not focused_pool:
            return []
        eff_file, eff_map = _load_effects_table("BUILT_IN_TOOL_EFFECTS", focused_pool)
        if eff_file is None:
            return []
        effects_files_cache["BUILT_IN_TOOL_EFFECTS"] = eff_map
        # Auto-detect known boundary wrappers present in focused files
        detected_wrappers: list[str] = []
        wrapper_pool = [
            pf for pf in prod_files
            if pf in focused_pool or any(tok in pf.lower() for tok in ("guard", "sandbox", "chroot", "web", "security"))
        ]
        for pf in wrapper_pool:
            full = os.path.join(abs_root, pf)
            try:
                raw_b = Path(full).read_bytes()
            except OSError:
                continue
            for w in _DEFAULT_BOUNDARY_WRAPPERS:
                if w not in detected_wrappers and w.encode("utf-8") in raw_b:
                    detected_wrappers.append(w)
        specs.append(AgentToolGuardSpec(
            effects_table="BUILT_IN_TOOL_EFFECTS",
            required_wrappers=tuple(detected_wrappers),
        ))

    findings: list[SecurityGraphFinding] = []
    for spec in specs:
        eff_entries = effects_files_cache.get(spec.effects_table)
        if eff_entries is None and spec.effects_table:
            _, eff_entries = _load_effects_table(spec.effects_table, prod_files)
            effects_files_cache[spec.effects_table] = eff_entries

        # Determine candidate files holding tool registrations
        cand_files: list[str] = []
        for pf in prod_files:
            if scoped_files is not None and pf not in scoped_files:
                if spec.registry_files and pf not in {_norm_rel(r) for r in spec.registry_files}:
                    continue
                if not spec.registry_files:
                    continue
            if spec.registry_files and pf not in {_norm_rel(r) for r in spec.registry_files}:
                if spec.handler_paths and not any(pf.startswith(_norm_rel(hp)) for hp in spec.handler_paths):
                    continue
            elif spec.handler_paths and not any(pf.startswith(_norm_rel(hp)) for hp in spec.handler_paths):
                continue
            cand_files.append(pf)

        for pf in cand_files:
            txt = reader(pf)
            if not txt:
                continue
            reg_tools = _extract_registered_tools_from_file(pf, txt)
            if not reg_tools:
                continue
            for tool in reg_tools:
                if tool.name.lower() in spec.exempt_tools:
                    continue

                # Check A: Tool must exist in effects table (when effects table exists in repo)
                if eff_entries and tool.name not in eff_entries:
                    fp = make_fingerprint("SEC007", "security", pf, tool.name, f"missing-effect:{spec.effects_table}")
                    findings.append(SecurityGraphFinding(
                        rule_id="SEC007",
                        family="security",
                        severity="error",
                        file=pf,
                        line=tool.line,
                        end_line=tool.line,
                        symbol=tool.name,
                        message=(
                            f"Registered agent tool '{tool.name}' in '{pf}:{tool.line}' is missing "
                            f"an entry in '{spec.effects_table}'"
                        ),
                        hint=(
                            f"Register '{tool.name}' in '{spec.effects_table}' with its explicit "
                            f"effect classification before exposing it to the agent runtime."
                        ),
                        fingerprint=fp,
                        metadata={"tool": tool.name, "effects_table": spec.effects_table, "issue": "missing-effect"},
                    ))

                # Check B: Required boundary wrapper invocation
                full_body = _resolve_handler_body(tool, txt, fwd_adj, reader)
                code_body = _SIMPLE_STRING_RE.sub('""', full_body)
                needed_wrappers: tuple[str, ...] = ()
                if spec.category_wrappers:
                    eff_val = (eff_entries.get(tool.name, "") if eff_entries else "").lower()
                    if tool.name.lower() in spec.category_wrappers:
                        needed_wrappers = spec.category_wrappers[tool.name.lower()]
                    else:
                        for cat_key, cat_wraps in spec.category_wrappers.items():
                            if cat_key in eff_val or (cat_key in ("fs", "file", "chroot") and _FS_CAP_RE.search(code_body)) or (
                                cat_key in ("web", "net", "http", "network") and _WEB_CAP_RE.search(code_body)
                            ):
                                needed_wrappers = cat_wraps
                                break
                elif spec.required_wrappers:
                    # If auto-detected wrappers (applyChrootGuard / runWebAccess), match capability or enforce all
                    if not cfg.agent_tool_guards:
                        matched_req: list[str] = []
                        if "applyChrootGuard" in spec.required_wrappers and _FS_CAP_RE.search(code_body):
                            matched_req.append("applyChrootGuard")
                        if "runWebAccess" in spec.required_wrappers and _WEB_CAP_RE.search(code_body):
                            matched_req.append("runWebAccess")
                        needed_wrappers = tuple(matched_req)
                    else:
                        needed_wrappers = spec.required_wrappers

                if needed_wrappers:
                    has_wrapper = any(
                        re.search(rf"""\b{re.escape(w)}\s*\(""", full_body)
                        for w in needed_wrappers
                    )
                    if not has_wrapper:
                        wrap_preview = ", ".join(needed_wrappers)
                        fp = make_fingerprint("SEC007", "security", pf, tool.name, f"missing-wrapper:{wrap_preview}")
                        findings.append(SecurityGraphFinding(
                            rule_id="SEC007",
                            family="security",
                            severity="error",
                            file=pf,
                            line=tool.line,
                            end_line=tool.line,
                            symbol=tool.name,
                            message=(
                                f"Agent tool handler '{tool.name}' in '{pf}:{tool.line}' does not invoke "
                                f"required boundary wrapper ({wrap_preview})"
                            ),
                            hint=(
                                f"Wrap tool execution for '{tool.name}' with {wrap_preview} to enforce "
                                f"agent sandbox/boundary invariants."
                            ),
                            fingerprint=fp,
                            metadata={
                                "tool": tool.name,
                                "required_wrappers": list(needed_wrappers),
                                "issue": "missing-boundary-wrapper",
                            },
                        ))

    return findings


# ---------------------------------------------------------------------------
# Rule 5: SURF005 (warning) - Cross-Service .strict() Zod Wire Drift
# ---------------------------------------------------------------------------

_SCHEMA_SUFFIX_RE = re.compile(
    r"""(?:Schema|Dto|DTO|Event|Payload|Message|Msg|Request|Response|Input|Output|Contract|Wire|Body|Type)$""",
    re.IGNORECASE,
)

_TS_INTERFACE_RE = re.compile(
    r"""(?:export\s+)?(?:interface|type)\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?:=\s*)?\{""",
)

_TS_CLASS_DTO_RE = re.compile(
    r"""(?:export\s+)?class\s+([A-Za-z_][A-Za-z0-9_]*(?:Dto|DTO|Payload|Event|Message|Contract))\b[^{]*\{""",
)

_ZOD_OBJECT_ASSIGN_RE = re.compile(
    r"""(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*z\s*\.\s*(?:strictObject|object)\s*\(\s*\{""",
)

_ZOD_INLINE_STRICT_RE = re.compile(
    r"""z\s*\.\s*(?:strictObject|object)\s*\(\s*\{""",
)

_NATS_PUBLISH_RE = re.compile(
    r"""\.\s*(?:publish|emit|send)\s*\(\s*['"]([A-Za-z0-9_.:/-]+)['"]\s*,""",
)

_NATS_SUBSCRIBE_RE = re.compile(
    r"""(?:@\s*(?:EventPattern|MessagePattern)\s*\(\s*['"]([A-Za-z0-9_.:/-]+)['"]|\.\s*(?:subscribe|on)\s*\(\s*['"]([A-Za-z0-9_.:/-]+)['"])""",
)

_PY_MODEL_RE = re.compile(
    r"""^class\s+([A-Za-z_][A-Za-z0-9_]*)\s*\([^)]*(?:BaseModel|TypedDict|Struct)[^)]*\)\s*:""",
    re.MULTILINE,
)


@dataclass(frozen=True)
class _SchemaDef:
    name: str
    norm_name: str
    line: int
    fields: Mapping[str, int]  # field_name -> 1-based line number
    is_strict_zod: bool = False


def _normalize_schema_stem(name: str) -> str:
    stem = name.strip()
    while True:
        nxt = _SCHEMA_SUFFIX_RE.sub("", stem)
        if nxt == stem or not nxt:
            break
        stem = nxt
    return re.sub(r"[^a-z0-9]+", "", stem.lower())


def _extract_brace_fields(text: str, open_brace: int) -> dict[str, int]:
    """Extract top-level field names and their 1-based line numbers from a `{ ... }` schema/interface block."""
    close_brace = _extract_balanced(text, open_brace, "{", "}")
    if close_brace == -1:
        return {}
    inner = text[open_brace + 1:close_brace]
    base_line = _line_number_at(text, open_brace)
    fields: dict[str, int] = {}
    depth = 0
    cur_line = base_line
    line_start = True
    i = 0
    n = len(inner)
    prop_re = re.compile(
        r"""(?:(?:public|private|protected|readonly)\s+)*([A-Za-z_$][A-Za-z0-9_$]*)\s*\??\s*:""",
    )
    while i < n:
        ch = inner[i]
        if ch == "\n":
            cur_line += 1
            line_start = True
            i += 1
            continue
        if ch in (" ", "\t", "\r"):
            i += 1
            continue
        if ch in ("'", '"', "`"):
            q = ch
            i += 1
            while i < n:
                if inner[i] == "\n":
                    cur_line += 1
                if inner[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if inner[i] == q:
                    i += 1
                    break
                i += 1
            line_start = False
            continue
        if ch in ("{", "[", "("):
            depth += 1
            line_start = False
            i += 1
            continue
        if ch in ("}", "]", ")"):
            depth = max(0, depth - 1)
            line_start = False
            i += 1
            continue
        if depth == 0 and line_start:
            # Skip decorators like @IsString()
            if ch == "@":
                while i < n and inner[i] != "\n":
                    i += 1
                continue
            pm = prop_re.match(inner, i)
            if pm:
                fname = pm.group(1)
                if fname not in ("constructor", "get", "set", "async", "return", "if", "for", "while"):
                    fields.setdefault(fname, cur_line)
                i = pm.end()
                line_start = False
                continue
        line_start = False
        i += 1
    return fields


def _extract_schemas_from_text(rel: str, text: str) -> list[_SchemaDef]:
    ext = _file_ext(rel)
    out: list[_SchemaDef] = []
    if ext in _PY_EXTS:
        for pm in _PY_MODEL_RE.finditer(text):
            name = pm.group(1)
            start_ln = _line_number_at(text, pm.start())
            body, _ = _extract_py_block_body(text, start_ln)
            fmap: dict[str, int] = {}
            for offset_idx, ln_txt in enumerate(body.splitlines()[1:], start=1):
                fm = re.match(r"""^[ \t]+([A-Za-z_][A-Za-z0-9_]*)\s*:""", ln_txt)
                if fm and not fm.group(1).startswith("_"):
                    fmap[fm.group(1)] = start_ln + offset_idx
            if fmap:
                out.append(_SchemaDef(name=name, norm_name=_normalize_schema_stem(name), line=start_ln, fields=fmap))
        return out

    if ext not in _JS_EXTS:
        return out

    cleaned = _strip_c_comments(text, ext)
    seen_pos: set[int] = set()

    for zm in _ZOD_OBJECT_ASSIGN_RE.finditer(cleaned):
        name = zm.group(1)
        open_b = zm.end() - 1
        close_b = _extract_balanced(cleaned, open_b, "{", "}")
        if close_b == -1:
            continue
        seen_pos.add(open_b)
        is_strict = "strictObject" in zm.group(0)
        if not is_strict:
            # Check trailing `.strict()` after closing `)` of `z.object({...})`
            close_p = cleaned.find(")", close_b + 1)
            tail = cleaned[close_p + 1:close_p + 80] if close_p != -1 else ""
            if re.match(r"""^\s*(?:\.[A-Za-z0-9_]+\([^)]*\)\s*)*\.\s*strict\s*\(\s*\)""", tail):
                is_strict = True
        fields = _extract_brace_fields(cleaned, open_b)
        if fields:
            out.append(_SchemaDef(
                name=name,
                norm_name=_normalize_schema_stem(name),
                line=_line_number_at(cleaned, zm.start()),
                fields=fields,
                is_strict_zod=is_strict,
            ))

    for im in _TS_INTERFACE_RE.finditer(cleaned):
        open_b = im.end() - 1
        if open_b in seen_pos:
            continue
        seen_pos.add(open_b)
        fields = _extract_brace_fields(cleaned, open_b)
        if fields:
            name = im.group(1)
            out.append(_SchemaDef(
                name=name,
                norm_name=_normalize_schema_stem(name),
                line=_line_number_at(cleaned, im.start()),
                fields=fields,
            ))

    for cm in _TS_CLASS_DTO_RE.finditer(cleaned):
        open_b = cm.end() - 1
        if open_b in seen_pos:
            continue
        seen_pos.add(open_b)
        fields = _extract_brace_fields(cleaned, open_b)
        if fields:
            name = cm.group(1)
            out.append(_SchemaDef(
                name=name,
                norm_name=_normalize_schema_stem(name),
                line=_line_number_at(cleaned, cm.start()),
                fields=fields,
            ))

    return out


def _extract_strict_zod_consumers(
    abs_root: str,
    candidate_files: Sequence[str],
    reader: ReadFileFn,
) -> list[tuple[str, _SchemaDef, frozenset[str], str]]:
    """Find `.strict()` Zod schemas across workspace JS/TS files with fast byte prefilter."""
    consumers: list[tuple[str, _SchemaDef, frozenset[str], str]] = []
    for raw_f in candidate_files:
        rel = _norm_rel(raw_f)
        if _file_ext(rel) not in _JS_EXTS or _is_test_or_support_file(rel):
            continue
        full = os.path.join(abs_root, rel)
        try:
            raw_bytes = Path(full).read_bytes()
        except OSError:
            continue
        if b".strict(" not in raw_bytes and b"strictObject(" not in raw_bytes:
            continue
        txt = reader(rel)
        if not txt:
            continue
        cleaned = _strip_c_comments(txt, _file_ext(rel))
        subjects = frozenset(
            (m.group(1) or m.group(2))
            for m in _NATS_SUBSCRIBE_RE.finditer(cleaned)
            if (m.group(1) or m.group(2))
        )
        schemas = _extract_schemas_from_text(rel, txt)
        found_named_braces: set[int] = set()
        for sc in schemas:
            if sc.is_strict_zod:
                consumers.append((rel, sc, subjects, cleaned))
                found_named_braces.add(sc.line)
        # Also detect anonymous inline `z.object({...}).strict()`
        for im in _ZOD_INLINE_STRICT_RE.finditer(cleaned):
            ln = _line_number_at(cleaned, im.start())
            if ln in found_named_braces:
                continue
            open_b = im.end() - 1
            close_b = _extract_balanced(cleaned, open_b, "{", "}")
            if close_b == -1:
                continue
            is_strict = "strictObject" in im.group(0)
            if not is_strict:
                close_p = cleaned.find(")", close_b + 1)
                tail = cleaned[close_p + 1:close_p + 80] if close_p != -1 else ""
                if re.match(r"""^\s*(?:\.[A-Za-z0-9_]+\([^)]*\)\s*)*\.\s*strict\s*\(\s*\)""", tail):
                    is_strict = True
            if not is_strict:
                continue
            fields = _extract_brace_fields(cleaned, open_b)
            if fields:
                sc = _SchemaDef(name="inlineStrictSchema", norm_name="", line=ln, fields=fields, is_strict_zod=True)
                consumers.append((rel, sc, subjects, cleaned))
    return consumers


def _default_service_for_path(rel_path: str) -> str:
    norm = _norm_rel(rel_path)
    parts = norm.split("/")
    if len(parts) >= 3 and parts[0].lower() in ("services", "apps", "applications", "packages", "crates", "libs", "modules"):
        return f"{parts[0]}/{parts[1]}"
    if len(parts) >= 2:
        return parts[0]
    return "root"


def evaluate_surf005(
    abs_root: str,
    diff_ctx: Any,
    all_files: Sequence[str],
    rev_adj: Mapping[str, Sequence[str]],
    *,
    get_before_text: Callable[[str], Optional[str]],
    read_file: Optional[ReadFileFn] = None,
    service_resolver: Optional[ServiceResolverFn] = None,
) -> list[SecurityGraphFinding]:
    """SURF005 (warning): Detect producer DTO/event field additions breaking `.strict()` Zod consumers."""
    if diff_ctx is None:
        return []
    changed_files = getattr(diff_ctx, "changed_files", ()) or ()
    added_files = getattr(diff_ctx, "added_files", frozenset()) or frozenset()
    if not changed_files:
        return []

    reader = read_file or _default_reader(abs_root)
    resolve_svc = service_resolver or _default_service_for_path

    # 1. Collect newly added fields in modified producer DTO / event / NATS schemas
    additions: list[tuple[str, str, str, str, int, frozenset[str], frozenset[str]]] = []
    # (producer_file, schema_name, norm_name, added_field, line, before_fields, pub_subjects)
    for raw_f in sorted(changed_files):
        rel = _norm_rel(raw_f)
        if rel in added_files or _is_test_or_support_file(rel):
            continue
        if _file_ext(rel) not in (_JS_EXTS | _PY_EXTS):
            continue
        before_txt = get_before_text(rel)
        after_txt = reader(rel)
        if not before_txt or not after_txt:
            continue
        before_schemas = {s.name: s for s in _extract_schemas_from_text(rel, before_txt)}
        after_schemas = _extract_schemas_from_text(rel, after_txt)
        pub_subjects = frozenset(
            m.group(1) for m in _NATS_PUBLISH_RE.finditer(after_txt) if m.group(1)
        )
        for asc in after_schemas:
            bsc = before_schemas.get(asc.name)
            if bsc is None:
                continue
            before_keys = frozenset(bsc.fields.keys())
            new_keys = sorted(set(asc.fields.keys()) - set(before_keys))
            for nf in new_keys:
                additions.append((
                    rel,
                    asc.name,
                    asc.norm_name,
                    nf,
                    asc.fields[nf],
                    before_keys,
                    pub_subjects,
                ))

    if not additions:
        return []

    # 2. Scan workspace consumers with `.strict()` Zod schemas
    consumers = _extract_strict_zod_consumers(abs_root, all_files, reader)
    if not consumers:
        return []

    # Cache before-fields of consumer files modified in the same diff
    consumer_before_fields: dict[tuple[str, str], frozenset[str]] = {}

    def _consumer_had_field_before(cfile: str, cname: str, field_name: str, current_fields: Mapping[str, int]) -> bool:
        if field_name not in current_fields:
            return False
        if cfile not in changed_files:
            return True
        ckey = (cfile, cname)
        if ckey not in consumer_before_fields:
            btxt = get_before_text(cfile)
            bfields: set[str] = set()
            if btxt:
                for bsc in _extract_schemas_from_text(cfile, btxt):
                    if bsc.name == cname or (cname == "inlineStrictSchema" and bsc.is_strict_zod):
                        bfields.update(bsc.fields.keys())
            consumer_before_fields[ckey] = frozenset(bfields)
        return field_name in consumer_before_fields[ckey]

    findings: list[SecurityGraphFinding] = []
    for prod_file, prod_schema, prod_norm, new_field, field_line, before_keys, pub_subjects in additions:
        prod_svc = resolve_svc(prod_file)
        direct_importers = {_norm_rel(d) for d in rev_adj.get(prod_file, ())}

        for cons_file, cons_sc, cons_subjects, cons_text in consumers:
            if cons_file == prod_file:
                continue
            # If consumer already accepted `new_field` BEFORE this diff, no wire drift
            if _consumer_had_field_before(cons_file, cons_sc.name, new_field, cons_sc.fields):
                continue

            cons_svc = resolve_svc(cons_file)
            # Same-service consumer updated in the same commit deploys atomically if field is present
            if cons_svc == prod_svc and new_field in cons_sc.fields:
                continue

            # Determine if this consumer parses the producer's payload/type
            name_match = bool(prod_norm and cons_sc.norm_name and (
                prod_norm == cons_sc.norm_name
                or (len(prod_norm) >= 5 and prod_norm in cons_sc.norm_name)
                or (len(cons_sc.norm_name) >= 5 and cons_sc.norm_name in prod_norm)
            ))
            subject_match = bool(pub_subjects and cons_subjects and (pub_subjects & cons_subjects))
            ref_match = (cons_file in direct_importers) or bool(
                re.search(rf"""\b{re.escape(prod_schema)}\b""", cons_text)
            )
            overlap = len(before_keys & set(cons_sc.fields.keys()))
            field_overlap_match = len(before_keys) >= 2 and overlap >= 2 and overlap >= (len(before_keys) * 0.6)

            if not (name_match or subject_match or (ref_match and overlap >= 1) or field_overlap_match):
                continue

            sym = f"{prod_schema}.{new_field}"
            fp = make_fingerprint("SURF005", "surfaces", prod_file, sym, f"{cons_file}:{cons_sc.name}")
            findings.append(SecurityGraphFinding(
                rule_id="SURF005",
                family="surfaces",
                severity="warning",
                file=prod_file,
                line=max(1, field_line),
                end_line=max(1, field_line),
                symbol=sym,
                message=(
                    f"Producer '{prod_file}:{field_line}' adds field '{new_field}' to '{prod_schema}', "
                    f"which is parsed by .strict() Zod schema '{cons_sc.name}' in '{cons_file}:{cons_sc.line}'"
                ),
                hint=(
                    f"deploy consumer before producer to avoid .strict() validation rejection "
                    f"on new field '{new_field}'"
                ),
                fingerprint=fp,
                metadata={
                    "producer_schema": prod_schema,
                    "new_field": new_field,
                    "consumer_file": cons_file,
                    "consumer_line": cons_sc.line,
                    "consumer_schema": cons_sc.name,
                    "consumer_updated_in_diff": new_field in cons_sc.fields,
                    "cross_service": cons_svc != prod_svc,
                },
            ))

    return findings


# ---------------------------------------------------------------------------
# Unified security graph evaluation entrypoint
# ---------------------------------------------------------------------------

def evaluate_security_graph_gates(
    abs_root: str,
    *,
    scoped_files: Sequence[str],
    all_files: Sequence[str],
    surf_inventory: Any = None,
    fwd_adj: Optional[Mapping[str, Sequence[str]]] = None,
    node_map: Optional[Mapping[str, Any]] = None,
    caps_by_file: Optional[Mapping[str, Sequence[tuple[str, int, str]]]] = None,
    diff_ctx: Any = None,
    config: Optional[SecurityGateConfig] = None,
    read_file: Optional[ReadFileFn] = None,
    jobs: int = 1,
    gate_cache: Optional[Any] = None,
) -> list[SecurityGraphFinding]:
    """Run all Wave-2 security graph rules (SEC004, SEC005, SEC006, SEC007)."""
    cfg = config if config is not None else load_security_config(root=abs_root)
    reader = read_file or _default_reader(abs_root)
    fwd = fwd_adj or {}
    scoped_set = {_norm_rel(f) for f in scoped_files} if scoped_files is not None else None

    findings: list[SecurityGraphFinding] = []
    findings.extend(evaluate_sec006(
        abs_root,
        scoped_files,
        config=cfg,
        diff_ctx=diff_ctx,
        read_file=reader,
        jobs=jobs,
        gate_cache=gate_cache,
    ))
    findings.extend(evaluate_sec004(
        abs_root,
        surf_inventory,
        fwd,
        scoped_files=scoped_set,
        diff_ctx=diff_ctx,
        node_map=node_map,
        caps_by_file=caps_by_file,
        config=cfg,
        read_file=reader,
    ))
    findings.extend(evaluate_sec005(
        abs_root,
        scoped_files,
        config=cfg,
        diff_ctx=diff_ctx,
        read_file=reader,
        jobs=jobs,
        gate_cache=gate_cache,
    ))
    findings.extend(evaluate_sec007(
        abs_root,
        all_files,
        fwd,
        scoped_files=scoped_set,
        config=cfg,
        read_file=reader,
        gate_cache=gate_cache,
    ))
    return findings


__all__ = [
    "AgentToolGuardSpec",
    "SecurityGateConfig",
    "SecurityGraphFinding",
    "evaluate_sec004",
    "evaluate_sec005",
    "evaluate_sec006",
    "evaluate_sec007",
    "evaluate_security_graph_gates",
    "evaluate_surf005",
    "load_security_config",
    "make_fingerprint",
]
