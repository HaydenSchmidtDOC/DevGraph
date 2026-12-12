"""The sandbox worker: runs one user script per request, inside the sandbox container.

Protocol: one JSON object per line on stdin, `{"source", "ctx", "max_rows"}`,
answered by one JSON line on stdout, `{"ok": true, "result": ...}` or
`{"ok": false, "kind": <error kind>, "error": <message>}`. The host enforces
the wall-clock timeout by killing this process; memory is capped by the
container (`--memory`) and, where the platform has it, `RLIMIT_AS` here.

A script sees only: the immutable `ctx`, a small set of safe builtins, and
proxies of the allowlisted modules (`re`, `json`, `os.path`, and a pure
`pathlib.Path`) that expose functions, never module objects, so no attribute
chain leads to `os` or `sys`. It is scanned again here before it runs.

Standard library only, and importable without the devgraph package: the
image copies this file and scan.py side by side.
"""

from __future__ import annotations

import builtins
import json
import posixpath
import re
import sys
import types

try:  # in the image, scan.py sits beside this file
    from scan import ENTRY_POINT, scan_script  # type: ignore[import-not-found]
except ImportError:  # imported as devgraph.sandbox.worker
    from devgraph.sandbox.scan import ENTRY_POINT, scan_script

MEMORY_LIMIT_BYTES = 256 * 1024 * 1024
MAX_OUTPUT_BYTES = 1024 * 1024
MAX_VALUE_LENGTH = 4096


class RowCapExceeded(Exception):
    pass


class InvalidOutput(Exception):
    pass


def _freeze(value):
    if isinstance(value, dict):
        return types.MappingProxyType({str(k): _freeze(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(v) for v in value)
    return value


class Path:
    """Pure, immutable repo-relative path operations; no filesystem access."""

    __slots__ = ("_text",)

    def __init__(self, *parts):
        text = posixpath.join(*[str(p) for p in parts]) if parts else "."
        object.__setattr__(self, "_text", posixpath.normpath(text))

    def __setattr__(self, name, value):
        raise AttributeError("Path is immutable")

    def __str__(self):
        return self._text

    def __repr__(self):
        return f"Path({self._text!r})"

    def __eq__(self, other):
        return isinstance(other, Path) and other._text == self._text

    def __hash__(self):
        return hash(self._text)

    def __truediv__(self, other):
        return Path(self._text, str(other))

    @property
    def name(self):
        return posixpath.basename(self._text)

    @property
    def stem(self):
        return posixpath.splitext(self.name)[0]

    @property
    def suffix(self):
        return posixpath.splitext(self.name)[1]

    @property
    def parent(self):
        return Path(posixpath.dirname(self._text) or ".")

    @property
    def parts(self):
        return tuple(p for p in self._text.split("/") if p)

    def joinpath(self, *others):
        return Path(self._text, *[str(o) for o in others])

    def with_suffix(self, suffix):
        return Path(posixpath.splitext(self._text)[0] + suffix)

    def as_posix(self):
        return self._text

    def is_relative_to(self, other):
        other = str(other).rstrip("/")
        return self._text == other or self._text.startswith(other + "/")

    def relative_to(self, other):
        if not self.is_relative_to(other):
            raise ValueError(f"{self._text!r} is not under {str(other)!r}")
        return Path(posixpath.relpath(self._text, str(other)))

    def match(self, pattern):
        import fnmatch

        return fnmatch.fnmatchcase(self._text, pattern)


def _namespace(name, **members):
    namespace = types.SimpleNamespace(**members)
    namespace.__name__ = name  # never reachable: underscore attributes are refused by the scan
    return namespace


_RE = _namespace(
    "re", compile=re.compile, search=re.search, match=re.match, fullmatch=re.fullmatch, findall=re.findall,
    finditer=re.finditer, sub=re.sub, subn=re.subn, split=re.split, escape=re.escape, error=re.error,
    IGNORECASE=re.IGNORECASE, I=re.I, MULTILINE=re.MULTILINE, M=re.M, DOTALL=re.DOTALL, S=re.S,
)
_JSON = _namespace("json", loads=json.loads, dumps=json.dumps, JSONDecodeError=json.JSONDecodeError)
_OS_PATH = _namespace(
    "os.path", join=posixpath.join, basename=posixpath.basename, dirname=posixpath.dirname,
    splitext=posixpath.splitext, split=posixpath.split, normpath=posixpath.normpath,
    commonprefix=posixpath.commonprefix, sep="/",
)
_OS = _namespace("os", path=_OS_PATH)
_PATHLIB = _namespace("pathlib", Path=Path, PurePath=Path, PurePosixPath=Path)
_MODULES = {"re": _RE, "json": _JSON, "os.path": _OS, "os": _OS, "pathlib": _PATHLIB}


def _import(name, globals=None, locals=None, fromlist=(), level=0):
    if level or name not in _MODULES:
        raise ImportError(f"import of {name!r} is not allowed")
    if name == "os" and any(item != "path" for item in fromlist or ()):
        raise ImportError("only os.path may be imported")
    return _MODULES[name]


_SAFE_BUILTINS = {
    name: getattr(builtins, name)
    for name in (
        "abs", "all", "any", "bool", "chr", "dict", "divmod", "enumerate", "filter", "float", "frozenset",
        "int", "isinstance", "iter", "len", "list", "map", "max", "min", "next", "ord", "pow", "range",
        "repr", "reversed", "round", "set", "slice", "sorted", "str", "sum", "tuple", "zip",
        "Exception", "ValueError", "KeyError", "IndexError", "TypeError", "StopIteration", "ArithmeticError",
        "LookupError", "ZeroDivisionError",
    )
}
_SAFE_BUILTINS["__import__"] = _import


def _plain(value, depth=0):
    """A JSON-able copy of a script's output, refusing anything else."""
    if depth > 8:
        raise InvalidOutput("output is nested too deeply")
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        if len(value) > MAX_VALUE_LENGTH:
            raise InvalidOutput(f"a string value is longer than {MAX_VALUE_LENGTH} characters")
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (list, tuple)):
        return [_plain(v, depth + 1) for v in value]
    if isinstance(value, (dict, types.MappingProxyType)):
        if not all(isinstance(k, str) for k in value):
            raise InvalidOutput("output keys must be strings")
        return {k: _plain(v, depth + 1) for k, v in value.items()}
    raise InvalidOutput(f"output holds a {type(value).__name__}, which is not plain data")


def run(source: str, ctx: dict, max_rows: int):
    """Scan and run one script; returns its checked output or raises."""
    problems = scan_script(source)
    if problems:
        raise PermissionError("; ".join(problems))
    namespace = {"__builtins__": dict(_SAFE_BUILTINS), "__name__": "devgraph_script"}
    exec(compile(source, "<script>", "exec"), namespace)  # noqa: S102 -- the sandbox's whole purpose
    result = namespace[ENTRY_POINT](_freeze(ctx))
    if isinstance(result, (dict, types.MappingProxyType)):
        result, single = [result], True
    elif isinstance(result, (list, tuple)):
        single = False
    else:
        raise InvalidOutput(f"{ENTRY_POINT} must return a dict or a list of dicts, not {type(result).__name__}")
    if len(result) > max_rows:
        raise RowCapExceeded(f"{ENTRY_POINT} returned {len(result)} rows; the cap is {max_rows}")
    rows = [_plain(row) for row in result]
    if not all(isinstance(row, dict) for row in rows):
        raise InvalidOutput(f"{ENTRY_POINT} must return a dict or a list of dicts")
    return rows[0] if single else rows


def _limit_memory() -> None:
    try:
        import resource
    except ImportError:  # Windows: the container's --memory is the cap
        return
    try:
        resource.setrlimit(resource.RLIMIT_AS, (MEMORY_LIMIT_BYTES, MEMORY_LIMIT_BYTES))
    except (ValueError, OSError):
        pass


def answer(request: dict) -> dict:
    try:
        result = run(request["source"], request.get("ctx") or {}, int(request.get("max_rows", 1000)))
        text = json.dumps({"ok": True, "result": result})
        if len(text) > MAX_OUTPUT_BYTES:
            return {"ok": False, "kind": "row_cap", "error": f"output is larger than {MAX_OUTPUT_BYTES} bytes"}
        return {"ok": True, "result": result}
    except MemoryError:
        return {"ok": False, "kind": "memory", "error": "the script ran out of memory"}
    except RecursionError:
        return {"ok": False, "kind": "failed", "error": "the script recursed too deeply"}
    except RowCapExceeded as exc:
        return {"ok": False, "kind": "row_cap", "error": str(exc)}
    except PermissionError as exc:
        return {"ok": False, "kind": "rejected", "error": str(exc)}
    except InvalidOutput as exc:
        return {"ok": False, "kind": "invalid_output", "error": str(exc)}
    except Exception as exc:  # the script's own error, reported by type and message only
        return {"ok": False, "kind": "failed", "error": f"{type(exc).__name__}: {exc}"[:500]}


def main() -> None:
    _limit_memory()
    sys.setrecursionlimit(500)
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            request = json.loads(line)
        except ValueError:
            response = {"ok": False, "kind": "failed", "error": "malformed request"}
        else:
            response = answer(request)
        sys.stdout.write(json.dumps(response) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
