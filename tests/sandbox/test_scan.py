"""The static scan refuses a script's escape routes before it is trusted or run (#1, sandbox)."""

import pytest

from devgraph.sandbox.scan import scan_script

OK = "import re\nimport json\nimport os.path\nfrom pathlib import Path\n\ndef derive(ctx):\n    return {'n': len(ctx['tree'])}\n"


def _refused(source: str) -> str:
    problems = scan_script(source)
    assert problems, source
    return "; ".join(problems)


def test_an_allowed_script_passes():
    assert scan_script(OK) == []


@pytest.mark.parametrize(
    "line", ["import os", "import subprocess", "import socket", "import importlib", "import ctypes", "from os import system",
             "import sys", "from . import x", "import os.path as p, shutil"],
)
def test_rejects_disallowed_import(line):
    assert "not allowed" in _refused(f"{line}\n\ndef derive(ctx):\n    return {{}}\n")


@pytest.mark.parametrize("call", ["exec('1')", "eval('1')", "compile('1', 'x', 'exec')", "__import__('os')"])
def test_rejects_exec_eval_compile(call):
    assert "not allowed" in _refused(f"def derive(ctx):\n    {call}\n    return {{}}\n")


@pytest.mark.parametrize(
    "expr", ["().__class__", "ctx.__globals__", "object.__subclasses__()", "derive.__globals__", "__builtins__",
             "x._private"],
)
def test_rejects_dunder_attribute(expr):
    assert "not allowed" in _refused(f"def derive(ctx):\n    x = 1\n    y = {expr}\n    return {{}}\n")


@pytest.mark.parametrize("test", ["True", "1", "'yes'"])
def test_rejects_while_true(test):
    assert "while True" in _refused(f"def derive(ctx):\n    while {test}:\n        pass\n    return {{}}\n")


@pytest.mark.parametrize(
    "expr", ["getattr(ctx, 'x')", "vars(ctx)", "globals()", "'{0.x}'.format(ctx)", "(i for i in []).gi_frame",
             "open('x')", "type(ctx)", "__builtins__['__import__']('os')"],
)
def test_import_via_getattr_or_builtins_escape_rejected(expr):
    assert "not allowed" in _refused(f"def derive(ctx):\n    y = {expr}\n    return {{}}\n")


def test_a_script_without_derive_is_refused():
    assert "derive" in _refused("def other(ctx):\n    return {}\n")
