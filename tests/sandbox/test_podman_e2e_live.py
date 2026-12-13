"""End to end through the real `devgraph-sandbox` container (#65): a `custom` provider
indexes a repository and a script tool is served, with no host-subprocess stand-in.
Skipped where Podman is absent (a failure under DEVGRAPH_REQUIRE_PODMAN); the
indexing tests also need Neo4j (a failure under DEVGRAPH_REQUIRE_NEO4J)."""

import pytest

from devgraph.cli._env import resolve_podman
from devgraph.indexer.dispatch import index_paths
from devgraph.sandbox import runner as sandbox_runner
from tests.indexer.test_schema_providers_live import _failures, _scan, _settings, _trust, engine, repo  # noqa: F401
from tests.mcp.test_script_tools import Engine, _build, _call, _error

pytestmark = pytest.mark.skipif(resolve_podman() is None, reason="Podman not available")


@pytest.fixture(scope="module")
def container():
    run = sandbox_runner.default_runner()
    if run is None:
        pytest.skip("sandbox unavailable (Podman not available)")
    assert run.description.startswith("podman container ")
    yield run
    run.close()


def test_custom_provider_indexes_through_the_container(container, engine, repo):
    root, registry, repo_id = repo
    _trust(registry, repo_id, root, "tools/settings.py")
    _trust(registry, repo_id, root, "tools/owners.py")
    _scan(engine, root, repo_id)
    assert _settings(engine) == [
        ("host", "example", "config/main.ini"), ("mode", "fast", "config/other.ini"), ("port", "80", "config/main.ini"),
    ]
    rows = engine.run_cypher(
        "MATCH (f:Function {repo_id: $r}) WHERE f.file STARTS WITH 'app/' RETURN f.name AS name, f.owner_team AS team "
        "ORDER BY name", {"r": repo_id},
    )
    assert [(r["name"], r["team"]) for r in rows] == [("helper", "core"), ("run", "core")]
    assert _failures(engine) == []


@pytest.mark.parametrize("trigger, kind", [("LOOP", "timeout"), ("MANY", "row_cap")])
def test_runaway_script_fails_only_its_own_file_in_the_container(container, engine, repo, trigger, kind):
    root, registry, repo_id = repo
    _trust(registry, repo_id, root, "tools/settings.py")
    _scan(engine, root, repo_id)
    (root / "config" / "main.ini").write_text(f"host=new\n{trigger}\n", encoding="utf-8")
    (root / "config" / "other.ini").write_text("mode=slow\n", encoding="utf-8")
    index_paths(engine, repo_id, root, {root / "config" / "main.ini", root / "config" / "other.ini"})
    settings = _settings(engine)
    assert ("host", "example", "config/main.ini") in settings  # main.ini keeps its last good nodes
    assert ("mode", "slow", "config/other.ini") in settings  # the other file is indexed, in a fresh container
    assert any(f.startswith("config/main.ini\t") and kind in f for f in _failures(engine))


@pytest.mark.usefixtures("trusted_project_tools")
def test_script_tool_is_served_through_the_container(container, tmp_path, monkeypatch):
    engine = Engine(rows=[{"kind": "svc"}, {"kind": "svc"}, {"kind": "svx"}])
    server = _build(tmp_path, monkeypatch, engine)
    assert _call(server, prefix="sv").structured_content["results"] == [{"kind": "svc", "n": 2}, {"kind": "svx", "n": 1}]
    assert "timeout" in _error(server, prefix="loop")
    assert _call(server, prefix="sv").structured_content["results"][0] == {"kind": "svc", "n": 2}
