"""Test-only sandbox backend: the real worker in a host subprocess.

Production never runs scripts on the host (devgraph/sandbox/runner.py has no
such backend); tests use this to exercise the worker's own guards on machines
without Podman, and tests/sandbox/test_podman_live.py covers the container.
"""

import sys
from pathlib import Path

from devgraph.sandbox import runner

WORKER = Path(runner.__file__).resolve().parent / "worker.py"


def local_runner() -> runner.SandboxRunner:
    return runner.SandboxRunner(
        runner.WorkerProcess([sys.executable, "-E", "-s", "-S", "-B", str(WORKER)]), "test-only host subprocess"
    )
