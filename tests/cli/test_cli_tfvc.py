"""The CLI on a TFVC workspace (issue #59): register with history, the
repository controls, and an MCP session over the result. Live Neo4j, fake tf."""

import asyncio
import json
from unittest.mock import patch

import pytest

from devgraph import config as config_module
from devgraph.cli import main as cli_main
from devgraph.cli.main import app
from devgraph.config.settings import Settings
from devgraph.graph.engine import GraphEngine
from devgraph.mcp import server as mcp_server
from devgraph.registry.store import RepoRegistry
from tests.cli.test_cli import _block_real_registry, _mock_settings, require_neo4j, runner  # noqa: F401
from tests.source_control.fake_tf import FakeTf
from tests.source_control.snapshot_helpers import HISTORY, apply_change, build_tree
from tests.source_control.tfvc_helpers import history_changesets


@pytest.fixture
def workspace(tmp_path, monkeypatch, require_neo4j):  # noqa: F811
    """A local TFVC workspace at its newest changeset, a fake tf and a CLI
    pointed at a temporary registry; every repository it registers is purged."""
    root = tmp_path / "ws"
    (root / "$tf").mkdir(parents=True)
    build_tree(root)
    changesets = history_changesets(root)
    for _, _, _, files in HISTORY[1:]:
        apply_change(root, files)
    store = "$/Demo/Main/app/store.py"
    FakeTf(changesets=changesets, contents={(store, 1): b"def save(item):\n    return item\n",
                                           (store, 2): b"def save(item):\n    return dict(item)\n"}).install(monkeypatch)
    db_path = tmp_path / "registry.db"
    RepoRegistry(db_path).close()
    settings = _mock_settings(db_path)
    config_module.get_settings.cache_clear()
    with patch.object(config_module, "get_settings", return_value=settings), \
         patch.object(cli_main, "get_settings", return_value=settings):
        yield root, db_path
    registry = RepoRegistry(db_path)
    ids = [r.repo_id for r in registry.list_repos()]
    registry.close()
    engine = GraphEngine("bolt://127.0.0.1:7687", "neo4j", "devgraph-local-dev")
    try:
        for repo_id in [*ids, "ws"]:
            engine.delete_repository(repo_id)
    finally:
        engine.close()


def _record(db_path):
    registry = RepoRegistry(db_path)
    try:
        (record,) = registry.list_repos()
        return record
    finally:
        registry.close()


def _count(query, repo_id):
    engine = GraphEngine("bolt://127.0.0.1:7687", "neo4j", "devgraph-local-dev")
    try:
        return engine.run_cypher(query, {"repo_id": repo_id})[0]["c"]
    finally:
        engine.close()


def test_cli_register_full_indexes_tfvc_workspace(runner, workspace):  # noqa: F811
    root, db_path = workspace
    result = runner.invoke(app, ["register", str(root), "--full"])
    assert result.exit_code == 0, result.stdout
    assert "Indexed 3 commit(s)" in result.stdout
    record = _record(db_path)
    assert record.source_control == "tfvc"
    assert record.last_indexed is not None and record.last_indexed_commit == "C3"
    assert _count("MATCH (c:Commit {repo_id: $repo_id}) RETURN count(c) AS c", record.repo_id) == 3
    assert _count("MATCH (m:Module {repo_id: $repo_id}) WHERE m.file CONTAINS '$tf' RETURN count(m) AS c",
                  record.repo_id) == 0


def test_cli_controls_on_tfvc_workspace(runner, workspace):  # noqa: F811
    root, db_path = workspace
    assert runner.invoke(app, ["add", str(root)]).exit_code == 0
    repo_id = _record(db_path).repo_id

    listed = runner.invoke(app, ["list"], env={"COLUMNS": "250"})
    assert listed.exit_code == 0 and "tfvc" in listed.stdout
    info = runner.invoke(app, ["info", repo_id, "--json"])
    assert info.exit_code == 0 and json.loads(info.stdout)["source_control"] == "tfvc"
    assert runner.invoke(app, ["status"]).exit_code == 0

    assert runner.invoke(app, ["index-history", repo_id]).exit_code == 0
    rescan = runner.invoke(app, ["rescan", repo_id])
    assert rescan.exit_code == 0, rescan.stdout

    assert runner.invoke(app, ["watch", "disable", repo_id]).exit_code == 0
    assert _record(db_path).watch_enabled is False
    assert runner.invoke(app, ["watch", "enable", repo_id]).exit_code == 0
    assert _record(db_path).watch_enabled is True

    for args in (["config", "schema", "list"], ["config", "tools", "list"]):
        shown = runner.invoke(app, [*args, "--repo", str(root), "--json"])
        assert shown.exit_code == 0, shown.output

    removed = runner.invoke(app, ["remove", repo_id])
    assert removed.exit_code == 0, removed.stdout
    assert _count("MATCH (n {repo_id: $repo_id}) RETURN count(n) AS c", repo_id) == 0


def test_cli_register_then_mcp_session_on_tfvc_workspace(runner, workspace, tmp_path):  # noqa: F811
    """End to end: `devgraph register --full`, then the MCP server answers for the workspace."""
    root, db_path = workspace
    assert runner.invoke(app, ["register", str(root), "--full"]).exit_code == 0
    registry = RepoRegistry(db_path)
    engine = GraphEngine("bolt://127.0.0.1:7687", "neo4j", "devgraph-local-dev")
    try:
        record = registry.list_repos()[0]
        with patch.object(mcp_server, "get_settings", lambda: Settings(_env_file=None, registry_db_path=db_path)):
            server = mcp_server.build_server(engine, registry, session_repo=record, session_source="cwd")

            def call(name, arguments):
                result = asyncio.run(server.call_tool(name, arguments))
                assert result.is_error is False, result
                return json.dumps(result.structured_content or [c.model_dump() for c in result.content])

            assert '"C2"' in call("blame_component", {"component_name": "app/store.py"})
            assert "handle" in call("find_callers", {"target_name": "save"})
            assert "app/store.py" in call("compare_branches", {"branch_a": "C1", "branch_b": "C3"})
    finally:
        engine.close()
        registry.close()
