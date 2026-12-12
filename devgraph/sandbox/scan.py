"""Static check of a user script before it is trusted or run.

A script is a pure function, `def derive(ctx)`, written in a small subset of
Python. This scan refuses, at load, what the sandbox's escapes need: imports
outside the allowlist, `exec`/`eval`/`compile`/`__import__`, reflection
builtins (`getattr`, `globals`, ...), any attribute or name starting with an
underscore (`__globals__`, `__subclasses__`, `__builtins__`), `str.format`
(which reaches attributes through a format string), and `while True`.

The worker runs the same scan again before it executes anything, so this
module must stay standard-library only (it is copied into the sandbox image).
"""

from __future__ import annotations

import ast

#: Modules a script may import. `pathlib` is served as pure path operations only.
ALLOWED_IMPORTS: frozenset[str] = frozenset({"os.path", "re", "json", "pathlib"})

#: Builtin names a script may not mention at all.
FORBIDDEN_NAMES: frozenset[str] = frozenset({
    "exec", "eval", "compile", "__import__", "open", "input", "breakpoint", "help",
    "getattr", "setattr", "delattr", "hasattr", "globals", "locals", "vars", "dir",
    "memoryview", "object", "type", "super", "classmethod", "staticmethod", "property",
    "exit", "quit",
})

#: Attributes that read other attributes through a string, or reach a frame,
#: code object or traceback (and from there the worker's globals).
FORBIDDEN_ATTRIBUTES: frozenset[str] = frozenset({
    "format", "format_map", "mro",
    "gi_frame", "gi_code", "gi_yieldfrom", "gi_suspended", "cr_frame", "cr_code", "cr_await", "ag_frame", "ag_code",
    "f_globals", "f_locals", "f_back", "f_builtins", "f_code", "tb_frame", "tb_next", "co_code", "co_consts",
    "with_traceback",
})

ENTRY_POINT = "derive"
MAX_SOURCE_BYTES = 64 * 1024


def _constant_true(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and bool(node.value)


def scan_script(source: str) -> list[str]:
    """Every reason the script is refused; empty when it may be trusted and run."""
    if len(source.encode("utf-8")) > MAX_SOURCE_BYTES:
        return [f"script is larger than {MAX_SOURCE_BYTES} bytes"]
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError) as exc:
        return [f"script does not parse: {exc}"]
    problems: list[str] = []

    def refuse(node: ast.AST, reason: str) -> None:
        problems.append(f"line {getattr(node, 'lineno', '?')}: {reason}")

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name not in ALLOWED_IMPORTS:
                    refuse(node, f"import of {alias.name!r} is not allowed (allowed: {', '.join(sorted(ALLOWED_IMPORTS))})")
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                refuse(node, "relative imports are not allowed")
            elif module == "os":
                for alias in node.names:
                    if alias.name != "path":
                        refuse(node, f"import of 'os.{alias.name}' is not allowed")
            elif module not in ALLOWED_IMPORTS:
                refuse(node, f"import from {module!r} is not allowed (allowed: {', '.join(sorted(ALLOWED_IMPORTS))})")
            for alias in node.names:
                if alias.name == "*" or alias.name.startswith("_"):
                    refuse(node, f"importing {alias.name!r} is not allowed")
        elif isinstance(node, ast.Name):
            if node.id in FORBIDDEN_NAMES:
                refuse(node, f"{node.id!r} is not allowed")
            elif node.id.startswith("_"):
                refuse(node, f"names starting with an underscore ({node.id!r}) are not allowed")
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("_"):
                refuse(node, f"attribute {node.attr!r} is not allowed (no underscore attributes)")
            elif node.attr in FORBIDDEN_ATTRIBUTES:
                refuse(node, f"attribute {node.attr!r} is not allowed")
        elif isinstance(node, ast.While) and _constant_true(node.test):
            refuse(node, "'while True' is not allowed; loop over a bounded sequence")
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            refuse(node, "global and nonlocal are not allowed")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name.startswith("_"):
            refuse(node, f"names starting with an underscore ({node.name!r}) are not allowed")
        elif isinstance(node, (ast.AsyncFunctionDef, ast.Await, ast.AsyncFor, ast.AsyncWith)):
            refuse(node, "async code is not allowed")
        elif isinstance(node, ast.arg) and node.arg.startswith("_"):
            refuse(node, f"names starting with an underscore ({node.arg!r}) are not allowed")
        elif isinstance(node, ast.keyword) and node.arg is not None and node.arg.startswith("_"):
            refuse(node, f"names starting with an underscore ({node.arg!r}) are not allowed")
    if not any(isinstance(n, ast.FunctionDef) and n.name == ENTRY_POINT for n in tree.body):
        problems.append(f"script must define a top-level function '{ENTRY_POINT}(ctx)'")
    return problems
