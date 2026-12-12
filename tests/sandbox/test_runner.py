"""Host-side limits: a runaway script fails with a named error and the worker recovers (#1, sandbox)."""

import sys

import pytest

from devgraph.sandbox import runner
from tests.sandbox.helpers import local_runner


@pytest.fixture
def sandbox():
    run = local_runner()
    yield run
    run.close()


def test_timeout_is_named_and_the_next_call_runs(sandbox):
    with pytest.raises(runner.SandboxTimeout):
        sandbox.run("def derive(ctx):\n    n = 0\n    for i in range(10 ** 12):\n        n += i\n    return {}\n", {},
                    timeout_s=1)
    assert sandbox.run("def derive(ctx):\n    return {'ok': ctx['a']}\n", {"a": 1}) == {"ok": 1}


def test_row_cap_is_named(sandbox):
    with pytest.raises(runner.SandboxRowCap):
        sandbox.run("def derive(ctx):\n    return [{'i': i} for i in range(5)]\n", {}, max_rows=4)


def test_rejected_is_named(sandbox):
    with pytest.raises(runner.SandboxRejected):
        sandbox.run("import os\n\ndef derive(ctx):\n    return {}\n", {})


@pytest.mark.skipif(sys.platform != "linux", reason="the worker's RLIMIT_AS cap needs Linux (the container is Linux)")
def test_memory_cap_fails_only_that_call(sandbox):
    with pytest.raises(runner.SandboxMemory):
        sandbox.run("def derive(ctx):\n    x = ['a' * 1000000 for i in range(100000)]\n    return {}\n", {}, timeout_s=60)
    assert sandbox.run("def derive(ctx):\n    return {'x': 1}\n", {}) == {"x": 1}


def test_no_podman_means_no_runner(monkeypatch):
    import devgraph.cli._env as env

    monkeypatch.setattr(runner, "_runner", None)
    monkeypatch.setattr(env, "resolve_podman", lambda: None)
    assert runner.default_runner() is None
    assert "Podman" in runner.unavailable_reason()


def test_podman_command_is_locked_down():
    command = runner.podman_command("podman", "devgraph-sandbox-x", {"memory", "pids"})
    for flag in ("--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                 f"--memory={runner.MEMORY_LIMIT}", f"--pids-limit={runner.PIDS_LIMIT}"):
        assert flag in command
    assert not any(part.startswith(("-v", "--volume", "--mount")) for part in command)
