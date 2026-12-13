"""The real `devgraph-sandbox` container (#1, #65). Skipped where Podman is absent
(a failure instead under DEVGRAPH_REQUIRE_PODMAN, as in CI's sandbox job).

The probes run Python in the image with the worker's own `podman run` flags but
their own entrypoint, so they test the container, not the static scan."""

import json
import os
import subprocess

import pytest

from devgraph.cli._env import resolve_podman
from devgraph.sandbox import runner

pytestmark = pytest.mark.skipif(resolve_podman() is None, reason="Podman not available")


@pytest.fixture(scope="module")
def sandbox():
    run = runner.default_runner()
    if run is None:
        pytest.skip("sandbox unavailable (Podman not available)")
    yield run
    run.close()


def _probe(code: str) -> dict:
    """Run `code` as Python in the sandbox image under the worker's flags; it prints one JSON object."""
    podman = str(resolve_podman())
    command = runner.podman_command(podman, f"{runner.CONTAINER_PREFIX}-probe-{os.getpid()}", runner._cgroup_controllers(podman))
    assert command[-1] == runner.IMAGE
    command = [*command[:-1], "--entrypoint", "python", runner.IMAGE, "-c", code]
    result = subprocess.run(command, capture_output=True, text=True, timeout=120, check=False)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_worker_in_container_has_no_network_and_no_fs(sandbox):
    assert sandbox.run("def derive(ctx):\n    return {'x': ctx['a'] + 1}\n", {"a": 1}) == {"x": 2}
    with pytest.raises(runner.SandboxRejected):
        sandbox.run("import socket\n\ndef derive(ctx):\n    return {}\n", {})
    with pytest.raises(runner.SandboxRejected):
        sandbox.run("def derive(ctx):\n    return {'x': open('/etc/passwd').read()}\n", {})


def test_container_has_no_network(sandbox):
    found = _probe(
        "import json, os, socket\n"
        "try:\n"
        "    socket.create_connection(('1.1.1.1', 53), timeout=2)\n"
        "    reached = True\n"
        "except OSError:\n"
        "    reached = False\n"
        "print(json.dumps({'interfaces': sorted(os.listdir('/sys/class/net')), 'reached': reached}))\n"
    )
    assert found == {"interfaces": ["lo"], "reached": False}


def test_container_sees_no_host_filesystem(sandbox):
    found = _probe(
        "import json, os\n"
        "kinds = sorted({line.split()[2] for line in open('/proc/mounts')})\n"
        "try:\n"
        "    open('/sandbox/x', 'w')\n"
        "    writable = True\n"
        "except OSError:\n"
        "    writable = False\n"
        "caps = [line.split()[1] for line in open('/proc/self/status') if line.startswith(('CapEff', 'CapPrm'))]\n"
        "print(json.dumps({'kinds': kinds, 'writable': writable, 'uid': os.getuid(), 'caps': caps,\n"
        "                  'host': [p for p in ('/mnt/c', '/mnt/wsl', '/host', '/repos', '/home/runner') if os.path.exists(p)]}))\n"
    )
    assert not set(found["kinds"]) & {"9p", "drvfs", "virtiofs", "fuse", "nfs", "cifs", "ext4", "xfs", "btrfs"}
    assert found["host"] == [] and found["writable"] is False and found["uid"] == 65534
    assert found["caps"] == ["0000000000000000", "0000000000000000"]  # no capabilities at all


def test_worker_container_is_locked_down(sandbox):
    sandbox.run("def derive(ctx):\n    return {}\n", {})  # the worker container is running
    name = sandbox.description.rsplit(" ", 1)[-1]
    result = subprocess.run(
        [str(resolve_podman()), "inspect", name, "--format",
         "{{json .HostConfig.NetworkMode}}|{{json .HostConfig.ReadonlyRootfs}}|{{json .HostConfig.CapDrop}}|"
         "{{json .HostConfig.CapAdd}}|{{json .Mounts}}|{{json .Config.User}}"],
        capture_output=True, text=True, check=True,
    )
    network, read_only, cap_drop, cap_add, mounts, user = (json.loads(p) for p in result.stdout.strip().split("|"))
    assert network == "none" and read_only is True and user == "65534:65534"
    assert not cap_add and cap_drop  # every capability dropped; the probe above checks the effective set
    assert not mounts  # no volume or bind mount; /tmp is a tmpfs


def test_container_timeout_recovers(sandbox):
    with pytest.raises(runner.SandboxTimeout):
        sandbox.run("def derive(ctx):\n    n = 0\n    for i in range(10 ** 12):\n        n += i\n    return {}\n", {},
                    timeout_s=2)
    assert sandbox.run("def derive(ctx):\n    return {'x': 1}\n", {}) == {"x": 1}


def test_container_memory_cap_fails_only_that_call(sandbox):
    with pytest.raises(runner.SandboxMemory):
        sandbox.run("def derive(ctx):\n    x = ['a' * 1000000 for i in range(100000)]\n    return {}\n", {}, timeout_s=60)
    assert sandbox.run("def derive(ctx):\n    return {'x': 1}\n", {}) == {"x": 1}


def test_container_row_cap(sandbox):
    with pytest.raises(runner.SandboxRowCap):
        sandbox.run("def derive(ctx):\n    return [{'i': i} for i in range(5)]\n", {}, max_rows=4)
    assert sandbox.run("def derive(ctx):\n    return [{'i': i} for i in range(4)]\n", {}, max_rows=4) == [
        {"i": 0}, {"i": 1}, {"i": 2}, {"i": 3}]


def test_image_state_tracks_the_sources(sandbox, monkeypatch):
    podman = str(resolve_podman())
    assert runner.image_state(podman) == "current"  # default_runner built or verified it
    monkeypatch.setattr(runner, "image_source", lambda: "0" * 16)
    assert runner.image_state(podman) == "stale"
