"""Shared pytest configuration for environments without a desktop display."""

import os
import re
import socket
import sys
from urllib.parse import urlparse
from urllib.request import url2pathname

import pytest
from tests.helpers import stub


if not os.environ.get("DISPLAY"):
    # pystray otherwise selects its X11 backend during module import and aborts
    # collection before tests that do not need a tray icon can run.
    os.environ.setdefault("PYSTRAY_BACKEND", "dummy")


# The user's real DevGraph home, fixed before any test can repoint HOME or
# USERPROFILE (expanduser reads USERPROFILE on Windows). Tests must never touch it.
# Set DEVGRAPH_ALLOW_REAL_HOME=1 to deliberately run against it: no guard, no temp home.
_ALLOW_REAL_HOME = bool(os.environ.get("DEVGRAPH_ALLOW_REAL_HOME"))
_REAL_DEVGRAPH_HOME = os.path.normcase(os.path.realpath(os.path.join(os.path.expanduser("~"), ".devgraph")))
_GUARDED_EVENTS = frozenset(
    {
        "open",
        "sqlite3.connect",
        "os.mkdir",
        "os.remove",
        "os.rename",
        "os.replace",
        "os.rmdir",
        "os.truncate",
        "os.chmod",
        "os.utime",
        "shutil.rmtree",
    }
)
_real_home_hits: list[str] = []


def _under_real_home(target) -> bool:
    if isinstance(target, int):  # an already-open file descriptor
        return False
    try:
        path = os.fsdecode(target)
    except TypeError:
        return False
    if ".devgraph" not in path.lower():
        return False
    if path.startswith("file:"):  # a SQLite URI such as file:///.../registry.sqlite3?mode=ro
        path = url2pathname(urlparse(path).path)
    resolved = os.path.normcase(os.path.realpath(path))
    return resolved == _REAL_DEVGRAPH_HOME or resolved.startswith(_REAL_DEVGRAPH_HOME + os.sep)


def _real_home_guard(event, args):
    """Refuse, and record, any file access under the real DevGraph home:
    reads as well as writes, since even a read-only SQLite open updates the
    registry's -shm file.

    Recorded as well as refused because production code may swallow the
    PermissionError (the MCP telemetry writer does); the record still fails
    the test and the run."""
    if event not in _GUARDED_EVENTS or not args:
        return
    targets = args[:2] if event in ("os.rename", "os.replace") else args[:1]
    for target in targets:
        if _under_real_home(target):
            _real_home_hits.append(f"{os.environ.get('PYTEST_CURRENT_TEST', '<collection>')}: {event} {target!r}")
            raise PermissionError(f"test touched the real DevGraph home: {event} {target!r}")


if not _ALLOW_REAL_HOME:
    sys.addaudithook(_real_home_guard)


@pytest.fixture(scope="session", autouse=True)
def _isolate_devgraph_home(tmp_path_factory):
    """Point HOME, USERPROFILE and the registry path at a per-session temp home,
    so a test that forgets its own isolation still cannot reach ~/.devgraph."""
    if _ALLOW_REAL_HOME:
        yield None
        return
    from devgraph.config.settings import get_settings

    home = tmp_path_factory.mktemp("home")
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("HOME", str(home))
        mp.setenv("USERPROFILE", str(home))
        mp.setenv("DEVGRAPH_REGISTRY_DB_PATH", str(home / ".devgraph" / "registry.sqlite3"))
        get_settings.cache_clear()
        yield home
        get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _fail_on_real_home_access():
    seen = len(_real_home_hits)
    yield
    if len(_real_home_hits) > seen:
        pytest.fail("touched the real DevGraph home:\n" + "\n".join(_real_home_hits[seen:]), pytrace=False)


@pytest.fixture
def real_home_hits():
    """The guard's record; a test that trips the guard on purpose removes its own entries."""
    return _real_home_hits


def pytest_sessionfinish(session, exitstatus):
    if _real_home_hits:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
        sys.stderr.write("\nTests touched the real DevGraph home:\n" + "\n".join(_real_home_hits) + "\n")


def _neo4j_required() -> bool:
    return bool(os.environ.get("DEVGRAPH_REQUIRE_NEO4J"))


@pytest.fixture(scope="session")
def _local_neo4j_reachable():
    try:
        socket.create_connection(("127.0.0.1", 7687), timeout=1).close()
    except OSError:
        if _neo4j_required():
            pytest.fail("Neo4j required but not reachable at 127.0.0.1:7687")
        return False
    return True


@pytest.fixture(autouse=True)
def _fail_fast_without_neo4j(_local_neo4j_reachable, monkeypatch):
    """With no local Neo4j, fail connectivity checks at once rather than after
    the engine's transient-error retries (seconds per live test, ~10 s on
    Windows), so the live tests skip quickly. Not applied when
    DEVGRAPH_REQUIRE_NEO4J is set: an unreachable database is then a failure."""
    if _local_neo4j_reachable or _neo4j_required():
        return
    from neo4j.exceptions import ServiceUnavailable

    from devgraph.graph.engine import GraphEngine

    def unreachable(self):
        raise ServiceUnavailable("no Neo4j listening on 127.0.0.1:7687")

    stub(monkeypatch, GraphEngine, "verify_connectivity", unreachable)


def _fail_neo4j_skip(report, required):
    """Turn a skip whose reason mentions Neo4j into a failure when Neo4j is required."""
    if not (required and report.skipped and isinstance(report.longrepr, tuple)):
        return
    reason = str(report.longrepr[2])
    if "neo4j" in reason.lower():
        report.outcome = "failed"
        report.longrepr = f"Neo4j required (DEVGRAPH_REQUIRE_NEO4J) but the test skipped: {reason}"


def _fail_podman_skip(report, required):
    """Turn a skip whose reason mentions Podman into a failure when DEVGRAPH_REQUIRE_PODMAN
    is set (CI's sandbox job), so the live container tests can't pass by skipping."""
    if not (required and report.skipped and isinstance(report.longrepr, tuple)):
        return
    reason = str(report.longrepr[2])
    if "podman" in reason.lower():
        report.outcome = "failed"
        report.longrepr = f"Podman required (DEVGRAPH_REQUIRE_PODMAN) but the test skipped: {reason}"


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    _fail_neo4j_skip(outcome.get_result(), _neo4j_required())
    _fail_podman_skip(outcome.get_result(), bool(os.environ.get("DEVGRAPH_REQUIRE_PODMAN")))


@pytest.fixture(autouse=True)
def _isolate_project_switch_registry(tmp_path, monkeypatch):
    """Keep the project config switch lookup away from the user's real registry."""
    from devgraph.config import project_switch

    missing = tmp_path / "no-registry" / "registry.db"
    monkeypatch.setattr(project_switch, "_registry_db_path", lambda: missing)


@pytest.fixture(autouse=True)
def _isolate_global_tools_store(tmp_path, monkeypatch):
    """Keep the global tools store away from the user's real ~/.devgraph."""
    from devgraph.config import global_tools

    monkeypatch.setattr(global_tools, "_default_path", lambda: tmp_path / "no-global" / global_tools.GLOBAL_TOOLS_FILENAME)


@pytest.fixture(autouse=True)
def _isolate_global_schema_store(tmp_path, monkeypatch):
    """One global schema store per test: an entry a test adds never reaches the next."""
    from devgraph.config import global_schema

    monkeypatch.setattr(global_schema, "global_schema_path", lambda: tmp_path / "no-global" / global_schema.GLOBAL_SCHEMA_FILENAME)


@pytest.fixture(autouse=True)
def _wide_cli_console(monkeypatch):
    """Keep Rich output from wrapping at the terminal width (e.g. long tmp paths)."""
    monkeypatch.setenv("COLUMNS", "1000")
    from devgraph.cli import main

    # The CLI console is created at import time, so it has already read COLUMNS.
    monkeypatch.setattr(main.console, "_width", 1000)
    # Typer forces a colour terminal under GITHUB_ACTIONS/FORCE_COLOR, which
    # splits asserted option names with ANSI codes; let Rich auto-detect instead.
    from typer import rich_utils

    monkeypatch.setattr(rich_utils, "FORCE_TERMINAL", None)


@pytest.fixture(autouse=True)
def _isolate_project_trust_registry(tmp_path, monkeypatch):
    """The real trust lookup, against an empty registry in tmp: every project tools
    file is untrusted unless a test approves it or asks for `trusted_project_tools`.
    Keeps the lookup away from ~/.devgraph."""
    from devgraph.config import project_trust

    monkeypatch.setattr(project_trust, "_registry_db_path", lambda: tmp_path / "no-registry" / "registry.db")


@pytest.fixture
def trusted_project_tools(monkeypatch):
    """Treat every project tools file as trusted. For tests of serving that predate
    the per-repository opt-in; apply it with `pytestmark = pytest.mark.usefixtures(...)`."""
    from devgraph.config import project_trust

    monkeypatch.setattr(project_trust, "project_tools_trust", lambda repo_root, data: "trusted")


@pytest.fixture
def real_project_trust():
    """The trust module, with the real lookup (the default); a test points
    `_registry_db_path` at its own registry."""
    from devgraph.config import project_trust

    return project_trust


#: Repository ids only tests make. The session-end sweep below deletes one only
#: when it is unique to its creation (`_UNIQUE_PART`), this process passed it to
#: Neo4j and it didn't exist when the session started, so it never touches a
#: real repository, one a test was already holding before this run, or a fixed
#: id (`test-repo`) another session may be using.
_TEST_REPO_PREFIXES = ("zz-", "zz_", "_smoketest_", "test_repo_", "test-repo", "dash_repo_")
#: A random part: a run of 8 or more hex characters, digits among them (a uuid
#: slice, an epoch stamp), standing between separators.
_UNIQUE_PART = re.compile(r"(?:^|[-_])(?=[0-9a-f]*[0-9])[0-9a-f]{8,}(?=$|[-_])")


def _test_repo_ids(parameters) -> set[str]:
    """The sweepable test repository ids among a query's parameters (one level of lists)."""
    found = set()
    for value in (parameters or {}).values():
        for item in value if isinstance(value, (list, tuple)) else (value,):
            if isinstance(item, str) and item.startswith(_TEST_REPO_PREFIXES) and _UNIQUE_PART.search(item):
                found.add(item)
    return found


@pytest.fixture(scope="session", autouse=True)
def _sweep_leaked_test_repos(_local_neo4j_reachable):
    """At the end of the session, delete the test repositories this process
    wrote that a test left behind (a teardown that never ran, or none), so they
    don't pile up in the shared Neo4j for `devgraph doctor` to report.

    Under pytest-xdist each worker sweeps what it wrote once all its tests are
    done."""
    if not _local_neo4j_reachable:
        yield
        return
    from neo4j import ManagedTransaction, Session

    from devgraph.graph.engine import GraphEngine

    engine = GraphEngine(uri="bolt://127.0.0.1:7687", user="neo4j", password="devgraph-local-dev")
    try:
        before = engine.graph_repo_ids()
    except Exception:  # Neo4j went away: nothing to sweep against
        engine.close()
        yield
        return
    touched: set[str] = set()

    def recording(run):
        def record(self, query, parameters=None, *args, **kwargs):
            touched.update(_test_repo_ids(parameters if isinstance(parameters, dict) else None))
            touched.update(_test_repo_ids(kwargs))
            return run(self, query, parameters, *args, **kwargs)
        return record

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(Session, "run", recording(Session.run))
        mp.setattr(ManagedTransaction, "run", recording(ManagedTransaction.run))
        yield
    try:
        from devgraph.indexer.schema_constraints import release_labels

        leaked = sorted((touched - before) & engine.graph_repo_ids())
        labels = set()
        for repo_id in leaked:
            labels.update((engine.read_applied_schema(repo_id) or {}).get("labels") or [])
            engine.delete_repository(repo_id)
        if labels:
            release_labels(engine, labels)
        if leaked:
            sys.stderr.write(f"\nSwept {len(leaked)} test repositories left in Neo4j: {', '.join(leaked)}\n")
    except Exception as exc:  # never fail a run over its cleanup
        sys.stderr.write(f"\nCould not sweep leaked test repositories: {exc}\n")
    finally:
        engine.close()


@pytest.fixture(autouse=True)
def _fail_on_stub_signature_mismatch():
    """Fail a test whose `tests.helpers.stub` was called in a way the real
    function would refuse, even if the code under test caught the TypeError."""
    from tests.helpers import signature_mismatches

    seen = len(signature_mismatches)
    yield
    if len(signature_mismatches) > seen:
        pytest.fail("a stub was called against its real signature:\n" + "\n".join(signature_mismatches[seen:]), pytrace=False)
