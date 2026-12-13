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


def _fake_podman(monkeypatch, label=None, exists=True, inspect_error=""):
    """subprocess.run as Podman would answer `image inspect`/`image exists` (nothing else is expected)."""
    import subprocess

    def run(command, **kwargs):
        verb = command[1:3]
        if verb == ["image", "inspect"]:
            ok = exists and not inspect_error
            return subprocess.CompletedProcess(command, 0 if ok else 125, label or "" if ok else "",
                                               inspect_error or "Error: no such image")
        if verb == ["image", "exists"]:
            return subprocess.CompletedProcess(command, 0 if exists else 1, "", "")
        raise AssertionError(f"unexpected podman call {command}")

    monkeypatch.setattr(runner.subprocess, "run", run)


def test_image_state_current_stale_missing(monkeypatch):
    _fake_podman(monkeypatch, label=runner.image_source())
    assert runner.image_state("podman") == "current"
    _fake_podman(monkeypatch, label="0123456789abcdef")
    assert runner.image_state("podman") == "stale"
    _fake_podman(monkeypatch, label="")  # an image built before the label existed
    assert runner.image_state("podman") == "stale"
    _fake_podman(monkeypatch, exists=False)
    assert runner.image_state("podman") == "missing"


def test_image_state_names_a_podman_failure(monkeypatch):
    _fake_podman(monkeypatch, inspect_error="Cannot connect to Podman")
    with pytest.raises(runner.SandboxUnavailable, match="Cannot connect to Podman"):
        runner.image_state("podman")


def test_image_source_covers_every_file_the_image_copies(monkeypatch):
    assert f"COPY --chmod=0444 {' '.join(runner._IMAGE_FILES)} /sandbox/" in runner._CONTAINERFILE
    before = runner.image_source()
    monkeypatch.setattr(runner, "_CONTAINERFILE", runner._CONTAINERFILE + "# changed\n")
    assert runner.image_source() != before


@pytest.mark.parametrize("state, builds", [("missing", 1), ("stale", 1), ("current", 0)])
def test_default_runner_rebuilds_a_missing_or_stale_image(monkeypatch, state, builds):
    import devgraph.cli._env as env

    built = []
    monkeypatch.setattr(runner, "_runner", None)
    monkeypatch.setattr(env, "resolve_podman", lambda: "podman")
    monkeypatch.setattr(runner, "image_state", lambda podman: state)
    monkeypatch.setattr(runner, "build_image", lambda podman: built.append(podman) or "hash")
    monkeypatch.setattr(runner, "_cgroup_controllers", lambda podman: set())
    assert runner.default_runner() is not None
    assert len(built) == builds
