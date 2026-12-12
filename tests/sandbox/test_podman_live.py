"""The real `devgraph-sandbox` container (#1, sandbox). Skipped where Podman is absent."""

import pytest

from devgraph.cli._env import resolve_podman
from devgraph.sandbox import runner

pytestmark = pytest.mark.skipif(resolve_podman() is None, reason="Podman not available")


@pytest.fixture(scope="module")
def sandbox():
    run = runner.default_runner()
    if run is None:
        pytest.skip("sandbox unavailable")
    yield run
    run.close()


def test_worker_in_container_has_no_network_and_no_fs(sandbox):
    assert sandbox.run("def derive(ctx):\n    return {'x': ctx['a'] + 1}\n", {"a": 1}) == {"x": 2}
    with pytest.raises(runner.SandboxRejected):
        sandbox.run("import socket\n\ndef derive(ctx):\n    return {}\n", {})
    with pytest.raises(runner.SandboxRejected):
        sandbox.run("def derive(ctx):\n    return {'x': open('/etc/passwd').read()}\n", {})


def test_container_timeout_recovers(sandbox):
    with pytest.raises(runner.SandboxTimeout):
        sandbox.run("def derive(ctx):\n    n = 0\n    for i in range(10 ** 12):\n        n += i\n    return {}\n", {},
                    timeout_s=2)
    assert sandbox.run("def derive(ctx):\n    return {'x': 1}\n", {}) == {"x": 1}


def test_container_memory_cap_fails_only_that_call(sandbox):
    with pytest.raises(runner.SandboxMemory):
        sandbox.run("def derive(ctx):\n    x = ['a' * 1000000 for i in range(100000)]\n    return {}\n", {}, timeout_s=60)
    assert sandbox.run("def derive(ctx):\n    return {'x': 1}\n", {}) == {"x": 1}
