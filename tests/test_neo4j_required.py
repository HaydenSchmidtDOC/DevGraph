"""The DEVGRAPH_REQUIRE_NEO4J and DEVGRAPH_REQUIRE_PODMAN hooks turn Neo4j- and Podman-related skips into failures."""

from types import SimpleNamespace

from tests.conftest import _fail_neo4j_skip, _fail_podman_skip


def _skip(reason):
    return SimpleNamespace(skipped=True, outcome="skipped", longrepr=("f.py", 1, f"Skipped: {reason}"))


def test_neo4j_skip_becomes_a_failure_when_required():
    report = _skip("Neo4j not available: auth error")
    _fail_neo4j_skip(report, True)
    assert report.outcome == "failed" and "auth error" in report.longrepr


def test_neo4j_skip_is_kept_when_not_required():
    report = _skip("Neo4j not available")
    _fail_neo4j_skip(report, False)
    assert report.outcome == "skipped"


def test_unrelated_skip_is_kept_when_required():
    report = _skip("POSIX only")
    _fail_neo4j_skip(report, True)
    assert report.outcome == "skipped"


def test_podman_skip_becomes_a_failure_when_required():
    report = _skip("Podman not available")
    _fail_podman_skip(report, True)
    assert report.outcome == "failed" and "DEVGRAPH_REQUIRE_PODMAN" in report.longrepr


def test_podman_skip_is_kept_when_not_required():
    for reason, required in (("Podman not available", False), ("POSIX only", True)):
        report = _skip(reason)
        _fail_podman_skip(report, required)
        assert report.outcome == "skipped"
