"""Review candidates only. A loop with a per-row database call may cause N+1 queries."""
import ast
import re
from collections.abc import Iterator

if __package__:
    from .lang.operations.sql import clean_sql
else:
    from lang.operations.sql import clean_sql

_QUERY = re.compile(r"\b(?:SELECT|INSERT\s+INTO|UPDATE|DELETE\s+FROM)\b", re.I)


def _python(text: str) -> Iterator[int]:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return
    for loop in ast.walk(tree):
        if not isinstance(loop, (ast.For, ast.AsyncFor, ast.While)):
            continue
        todo = list(loop.body)
        while todo:
            node = todo.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                continue
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                name = node.func.attr
                if name in ("execute", "fetchone", "fetchrow", "fetchval", "query") and node.args:
                    if any(isinstance(v, ast.Constant) and isinstance(v.value, str) and _QUERY.search(v.value)
                           for v in ast.walk(node.args[0])):
                        yield node.lineno
            todo.extend(ast.iter_child_nodes(node))


def _sql(text: str) -> Iterator[int]:
    stack = []
    pending = False
    for number, line in enumerate(clean_sql(text).splitlines(), 1):
        for token in re.finditer(r"\b(?:END\s+LOOP|WHILE|LOOP|BEGIN|END|SELECT|INSERT|UPDATE|DELETE)\b|;", line, re.I):
            word = token[0].upper()
            if word == "WHILE":
                pending = True
            elif word in ("BEGIN", "LOOP"):
                stack.append(pending or word == "LOOP")
                pending = False
            elif word.startswith("END"):
                if stack:
                    stack.pop()
                pending = False
            elif word == ";":
                pending = False
            elif pending or any(stack):
                yield number


def _braces(text: str) -> Iterator[int]:
    code = re.sub(r"""//[^\n]*|/\*[\s\S]*?\*/|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\x60[^\x60]*\x60""",
                  lambda m: (" SQL_LITERAL " if not m[0].startswith("/") and _QUERY.search(m[0]) else " ")
                  + "\n" * m[0].count("\n"), text)
    stack = []
    pending = False
    parens = 0
    token = re.compile(r"\b(?:for|foreach|while)\b|[(){};]|\.(?:query|execute)(?=\s*\(\s*SQL_LITERAL)|"
                       r"\.(?:findUnique|findFirst|findById|FindAsync|"
                       r"FirstOrDefaultAsync|SingleOrDefaultAsync|QueryRowContext|QueryAsync|ExecuteReader)(?=\s*\()")
    for number, line in enumerate(code.splitlines(), 1):
        for match in token.finditer(line):
            word = match[0]
            if word == "(":
                parens += 1
            elif word == ")":
                parens = max(0, parens - 1)
            elif word == "{":
                stack.append(pending)
                pending = False
            elif word == "}":
                if stack:
                    stack.pop()
                pending = False
            elif word == ";":
                if not parens:
                    pending = False
            elif word.startswith("."):
                if pending or any(stack):
                    yield number
            else:
                pending = True


def query_lines(ext: str, text: str) -> list[int]:
    if ext == ".sql":
        return sorted(set(_sql(text)))
    if ext == ".py" and _QUERY.search(text):
        return sorted(set(_python(text)))
    if ext in (".ts", ".js", ".tsx", ".jsx", ".cs", ".java", ".go"):
        return sorted(set(_braces(text)))
    return []
