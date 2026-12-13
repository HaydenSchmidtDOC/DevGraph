"""Host side of the script sandbox: a persistent worker in the `devgraph-sandbox` container.

Scripts run only inside a dedicated Podman container (`--network=none`,
read-only root, every capability dropped, no new privileges, a memory and
pids cap, an unprivileged user, nothing mounted), never in the host Python.
When Podman is unavailable there is no fallback: `default_runner()` returns
None and every caller reports the script as not run.

One worker process serves many requests (Podman's start-up costs seconds on
Windows). A request that outlives its timeout kills the container; the next
request starts a new one. Every failure is a `SandboxError` subclass naming
its kind, so one file's or call's failure never aborts more than itself.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import logging
import os
import queue
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

IMAGE = "localhost/devgraph-sandbox:2"
BASE_IMAGE = "docker.io/library/python:3.13-slim"
CONTAINER_PREFIX = "devgraph-sandbox"
MEMORY_LIMIT = "256m"
PIDS_LIMIT = "32"
DEFAULT_TIMEOUT_S = 5.0
DEFAULT_MAX_ROWS = 1000
START_TIMEOUT_S = 120.0

#: The files the Containerfile copies into the image (its whole build context).
_IMAGE_FILES = ("scan.py", "worker.py")

_CONTAINERFILE = f"""\
FROM {BASE_IMAGE}
COPY --chmod=0444 {" ".join(_IMAGE_FILES)} /sandbox/
USER 65534:65534
WORKDIR /sandbox
ENTRYPOINT ["python", "-E", "-s", "-S", "-B", "/sandbox/worker.py"]
"""
#: The image label recording which sources it was built from.
SOURCE_LABEL = "devgraph.sandbox.source"


class SandboxError(Exception):
    """A script did not produce a result. `kind` names why."""

    kind = "failed"


class SandboxRejected(SandboxError):
    kind = "rejected"


class SandboxTimeout(SandboxError):
    kind = "timeout"


class SandboxMemory(SandboxError):
    kind = "memory"


class SandboxRowCap(SandboxError):
    kind = "row_cap"


class SandboxInvalidOutput(SandboxError):
    kind = "invalid_output"


class SandboxUnavailable(SandboxError):
    kind = "unavailable"


_ERRORS = {cls.kind: cls for cls in (SandboxRejected, SandboxTimeout, SandboxMemory, SandboxRowCap, SandboxInvalidOutput)}


class WorkerProcess:
    """A worker speaking the JSON-lines protocol over a child process's stdin/stdout."""

    def __init__(self, command: list[str], on_kill: list[str] | None = None) -> None:
        self._command = command
        self._on_kill = on_kill
        self._proc: subprocess.Popen[str] | None = None
        self._lines: queue.Queue[str | None] = queue.Queue()

    def _start(self) -> subprocess.Popen[str]:
        if self._proc is None or self._proc.poll() is not None:
            self._lines = queue.Queue()
            self._proc = subprocess.Popen(
                self._command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, encoding="utf-8",
            )
            lines, stdout = self._lines, self._proc.stdout
            threading.Thread(target=self._pump, args=(stdout, lines), daemon=True).start()
        return self._proc

    @staticmethod
    def _pump(stdout: Any, lines: queue.Queue[str | None]) -> None:
        for line in stdout:
            lines.put(line)
        lines.put(None)

    def request(self, payload: dict[str, Any], timeout_s: float) -> dict[str, Any]:
        proc = self._start()
        try:
            proc.stdin.write(json.dumps(payload) + "\n")
            proc.stdin.flush()
        except OSError as exc:
            self.kill()
            raise SandboxError(f"the sandbox worker could not be reached: {exc}") from exc
        try:
            line = self._lines.get(timeout=timeout_s)
        except queue.Empty:
            self.kill()
            raise SandboxTimeout(f"the script ran longer than {timeout_s:g} s") from None
        if line is None:
            code = proc.wait()
            self.kill()
            if code == 137:  # SIGKILL inside the container: its memory cap
                raise SandboxMemory("the script was killed for using too much memory")
            raise SandboxError(f"the sandbox worker exited (code {code})")
        return json.loads(line)

    def kill(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait()
        if proc is not None and self._on_kill:
            subprocess.run(self._on_kill, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)


class SandboxRunner:
    """Runs scripts on one worker, one request at a time."""

    def __init__(self, worker: WorkerProcess, description: str) -> None:
        self._worker = worker
        self._lock = threading.Lock()
        self.description = description

    def run(
        self, source: str, ctx: dict[str, Any], *, timeout_s: float = DEFAULT_TIMEOUT_S,
        max_rows: int = DEFAULT_MAX_ROWS,
    ) -> Any:
        """The script's `derive(ctx)` result, or a SandboxError subclass."""
        with self._lock:
            response = self._worker.request({"source": source, "ctx": ctx, "max_rows": max_rows}, timeout_s)
        if response.get("ok"):
            return response.get("result")
        raise _ERRORS.get(response.get("kind"), SandboxError)(str(response.get("error") or "the script failed"))

    def close(self) -> None:
        with self._lock:
            self._worker.kill()


_counter = itertools.count()


def _cgroup_controllers(podman: str) -> set[str]:
    """The cgroup controllers Podman can use (a rootless WSL machine often has none)."""
    result = subprocess.run(
        [podman, "info", "--format", "{{.Host.CgroupControllers}}"], capture_output=True, text=True, check=False
    )
    return set(result.stdout.strip().strip("[]").split()) if result.returncode == 0 else set()


def podman_command(podman: str, name: str, controllers: set[str]) -> list[str]:
    """The worker's `podman run`. The memory and pids caps are added where Podman's cgroups
    support them; the worker's own RLIMIT_AS caps memory either way (the container is Linux)."""
    limits = []
    if "memory" in controllers:
        limits += [f"--memory={MEMORY_LIMIT}", "--memory-swap", MEMORY_LIMIT]
    if "pids" in controllers:
        limits += [f"--pids-limit={PIDS_LIMIT}"]
    return [
        podman, "run", "-i", "--rm", "--name", name, "--network=none", "--read-only", "--cap-drop=ALL",
        "--security-opt=no-new-privileges", *limits, "--user", "65534:65534", "--tmpfs", "/tmp:size=1m", IMAGE,
    ]


def image_source() -> str:
    """A hash of everything the image is built from: the Containerfile and every file it copies."""
    here = Path(__file__).resolve().parent
    digest = hashlib.sha256(_CONTAINERFILE.encode("utf-8"))
    for name in _IMAGE_FILES:
        digest.update(b"\0" + name.encode() + b"\0" + (here / name).read_bytes())
    return digest.hexdigest()[:16]


def image_state(podman: str) -> str:
    """`current`, `stale` (built from other sources) or `missing`; SandboxUnavailable when Podman can't say."""
    result = subprocess.run(
        [podman, "image", "inspect", IMAGE, "--format", f'{{{{index .Labels "{SOURCE_LABEL}"}}}}'],
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        if subprocess.run([podman, "image", "exists", IMAGE], capture_output=True, check=False).returncode == 1:
            return "missing"
        raise SandboxUnavailable(f"could not inspect the sandbox image {IMAGE}: {result.stderr.strip()[-300:]}")
    return "current" if result.stdout.strip() == image_source() else "stale"


def build_image(podman: str) -> str:
    """Build the sandbox image from the base Python image and this package's scan.py and worker.py;
    returns the source hash it is labelled with."""
    here = Path(__file__).resolve().parent
    source = image_source()
    with tempfile.TemporaryDirectory(prefix="devgraph-sandbox-") as build:
        for name in _IMAGE_FILES:
            Path(build, name).write_bytes((here / name).read_bytes())
        Path(build, "Containerfile").write_text(_CONTAINERFILE, encoding="utf-8")
        result = subprocess.run(
            [podman, "build", "-t", IMAGE, "--label", f"{SOURCE_LABEL}={source}",
             "-f", str(Path(build, "Containerfile")), build],
            capture_output=True, text=True, check=False, timeout=START_TIMEOUT_S * 5,
        )
    if result.returncode != 0:
        raise SandboxUnavailable(f"could not build the sandbox image {IMAGE}: {result.stderr.strip()[-500:]}")
    return source


def unavailable_reason() -> str | None:
    """Why scripts cannot run here (None when the sandbox is usable)."""
    from devgraph.cli._env import resolve_podman

    if resolve_podman() is None:
        return "the script sandbox needs Podman, which was not found; scripts are not run"
    return None


_runner: SandboxRunner | None = None
_runner_lock = threading.Lock()


def default_runner() -> SandboxRunner | None:
    """The process's sandbox runner, or None when Podman is unavailable (scripts are then not run)."""
    global _runner
    from devgraph.cli._env import resolve_podman

    with _runner_lock:
        if _runner is not None:
            return _runner
        podman = resolve_podman()
        if podman is None:
            return None
        podman = str(podman)
        if image_state(podman) != "current":  # missing, or built by another DevGraph version
            build_image(podman)
        name = f"{CONTAINER_PREFIX}-{os.getpid()}-{next(_counter)}"
        worker = WorkerProcess(podman_command(podman, name, _cgroup_controllers(podman)), on_kill=[podman, "rm", "-f", name])
        _runner = SandboxRunner(worker, f"podman container {name}")
        return _runner
