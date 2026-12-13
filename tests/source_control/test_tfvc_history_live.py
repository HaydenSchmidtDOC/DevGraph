"""TFVC changeset history in the graph, against live Neo4j and a fake tf (issue #59)."""

import logging

import pytest

from devgraph.source_control import Change, sync_history, tfvc
from tests.source_control.fake_tf import FakeChangeset
from tests.source_control.snapshot_helpers import HISTORY
from tests.source_control.tfvc_helpers import live_engine, make_workspace


@pytest.fixture
def engine():
    engine = live_engine()
    yield engine
    engine.close()


@pytest.fixture
def ws(tmp_path, monkeypatch, engine):
    workspace = make_workspace(tmp_path, monkeypatch, engine)
    yield workspace
    engine.delete_repository(workspace.repo_id)
    workspace.registry.close()


def _commits(engine, repo_id):
    return engine.run_cypher(
        "MATCH (c:Commit {repo_id: $r}) RETURN c.name AS name, c.author AS author, c.authored_date AS date, "
        "c.message AS message, c.changeset AS changeset, c.source_control AS sc ORDER BY c.changeset",
        {"r": repo_id},
    )


def _modifies(engine, repo_id):
    return sorted((r["c"], r["m"]) for r in engine.run_cypher(
        "MATCH (c:Commit {repo_id: $r})-[:MODIFIES]->(m:Module) RETURN c.name AS c, m.name AS m", {"r": repo_id}))


def test_initial_sync_commit_nodes_C_ids_author_utc_message(engine, ws):
    result = sync_history(engine, ws.registry, ws.repo_id)
    assert result == {"mode": "initial", "commits_indexed": 3, "commits_deleted": 0}
    assert _commits(engine, ws.repo_id) == [
        {"name": f"C{n}", "author": author, "date": date, "message": message, "changeset": n, "sc": "tfvc"}
        for n, (message, author, date, _) in enumerate(HISTORY, start=1)
    ]
    assert ws.registry.get(ws.repo_id).last_indexed_commit == "C3"
    assert engine.run_cypher("MATCH (r:Repository {repo_id: $r}) RETURN r.history_format AS f",
                             {"r": ws.repo_id})[0]["f"] == 2


def test_modifies_only_existing_modules(engine, ws):
    sync_history(engine, ws.registry, ws.repo_id)
    edges = _modifies(engine, ws.repo_id)
    assert ("C2", "app/store.py") in edges
    assert not any(c == "C3" for c, _ in edges)  # README.md is no Module (docs need a docs_path)
    modules = {r["n"] for r in engine.run_cypher("MATCH (m:Module {repo_id: $r}) RETURN m.name AS n", {"r": ws.repo_id})}
    assert {m for _, m in edges} <= modules
    assert not any("$tf" in m for _, m in edges)


def test_items_outside_root_dropped(engine, ws):
    ws.tf.changesets.append(FakeChangeset(4, "Eve", "2024-04-01T09:00:00", "elsewhere",
                                          [("edit", "$/Other/Main/app/store.py"), ("edit", "app/store.py")]))
    sync_history(engine, ws.registry, ws.repo_id)
    assert [m for c, m in _modifies(engine, ws.repo_id) if c == "C4"] == ["app/store.py"]


def test_fast_sync_reads_only_new_range(engine, ws):
    sync_history(engine, ws.registry, ws.repo_id)
    ws.tf.changesets.append(FakeChangeset(4, "Eve", "2024-04-01T09:00:00", "more", [("edit", "app/service.py")]))
    ws.tf.calls.clear()
    assert sync_history(engine, ws.registry, ws.repo_id) == {"mode": "fast", "commits_indexed": 1, "commits_deleted": 0}
    detailed = [c for c in ws.tf.calls if "/format:detailed" in c]
    assert detailed and all("/version:C4~C4" in c for c in detailed)
    assert [r["name"] for r in _commits(engine, ws.repo_id)] == ["C1", "C2", "C3", "C4"]


def test_noop_when_workspace_version_unchanged(engine, ws):
    sync_history(engine, ws.registry, ws.repo_id)
    ws.tf.calls.clear()
    assert sync_history(engine, ws.registry, ws.repo_id)["mode"] == "noop"
    assert not any("/format:detailed" in c for c in ws.tf.calls)


def test_workspace_moved_back_prunes_newer_changesets(engine, ws):
    sync_history(engine, ws.registry, ws.repo_id)
    ws.tf.workspace_version = 1  # tf get /version:C1
    assert sync_history(engine, ws.registry, ws.repo_id) == {"mode": "reconcile", "commits_indexed": 0,
                                                             "commits_deleted": 2}
    assert [r["name"] for r in _commits(engine, ws.repo_id)] == ["C1"]
    assert ws.registry.get(ws.repo_id).last_indexed_commit == "C1"
    ws.tf.workspace_version = None
    assert sync_history(engine, ws.registry, ws.repo_id)["mode"] == "fast"
    assert [r["name"] for r in _commits(engine, ws.repo_id)] == ["C1", "C2", "C3"]


def test_force_rewrites_modifies(engine, ws):
    sync_history(engine, ws.registry, ws.repo_id)
    engine.run_cypher("MATCH (c:Commit {repo_id: $r})-[m:MODIFIES]->() DELETE m", {"r": ws.repo_id})
    engine.upsert_node("Commit", ws.repo_id, "C99", {"changeset": 99})
    result = sync_history(engine, ws.registry, ws.repo_id, force=True)
    assert result == {"mode": "reconcile", "commits_indexed": 3, "commits_deleted": 1}
    assert ("C2", "app/store.py") in _modifies(engine, ws.repo_id)
    assert "C99" not in [r["name"] for r in _commits(engine, ws.repo_id)]


def test_stop_between_chunks_then_resume(engine, ws, monkeypatch):
    from devgraph.indexer.git_history import extractor

    monkeypatch.setattr(extractor, "YIELD_EVERY_S", 0)
    assert sync_history(engine, ws.registry, ws.repo_id, between_chunks=lambda: False)["mode"] == "stopped"
    assert ws.registry.get(ws.repo_id).last_indexed_commit is None
    assert sync_history(engine, ws.registry, ws.repo_id)["mode"] == "initial"
    assert len(_commits(engine, ws.repo_id)) == 3


def test_max_count_uses_stopafter(engine, ws):
    counts = []
    result = sync_history(engine, ws.registry, ws.repo_id, max_count=2, on_initial=counts.append)
    assert result["commits_indexed"] == 2 and counts == [2]
    assert any("/stopafter:2" in c for c in ws.tf.calls)
    assert [r["name"] for r in _commits(engine, ws.repo_id)] == ["C2", "C3"]


def test_module_recency_staged(engine, ws):
    sync_history(engine, ws.registry, ws.repo_id)
    row = engine.run_cypher("MATCH (m:Module {repo_id: $r, name: 'app/store.py'}) "
                            "RETURN m.created_at AS c, m.last_modified_at AS l", {"r": ws.repo_id})[0]
    assert (row["c"], row["l"]) == (HISTORY[0][2], HISTORY[1][2])


def test_function_recency_for_tfvc(engine, ws):
    """tf.exe has no console blame (`tf annotate` is a dialog): Function and Class
    recency is rebuilt from the file versions `tf view` reads (#63)."""
    sync_history(engine, ws.registry, ws.repo_id)
    rows = {r["name"]: r["l"] for r in engine.run_cypher(
        "MATCH (n:Function {repo_id: $r, file: 'app/store.py'}) RETURN n.name AS name, n.last_modified_at AS l",
        {"r": ws.repo_id})}
    assert rows == {"save": HISTORY[1][2]}


def test_server_unreachable_raises_clearly_code_graph_intact(engine, ws):
    before = engine.run_cypher("MATCH (n {repo_id: $r}) RETURN count(n) AS n", {"r": ws.repo_id})[0]["n"]
    ws.tf.fail = "TF400324: Team Foundation services are not available from server https://tfs.example/tfs."
    with pytest.raises(tfvc.TfError, match="TF400324"):
        sync_history(engine, ws.registry, ws.repo_id)
    assert engine.run_cypher("MATCH (n {repo_id: $r}) RETURN count(n) AS n", {"r": ws.repo_id})[0]["n"] == before


def test_agent_logs_one_line_when_tf_fails(engine, ws, caplog):
    """The agents' history callback logs a failure and carries on."""
    from unittest.mock import MagicMock

    from devgraph.agent.headless import HeadlessAgent

    ws.tf.fail = "TF400324: Team Foundation services are not available."
    agent = HeadlessAgent.__new__(HeadlessAgent)
    agent._engine, agent._registry, agent._watcher, agent._events = engine, ws.registry, MagicMock(), MagicMock()
    with caplog.at_level(logging.WARNING):
        agent._on_git_state_changed(ws.repo_id)
    assert any("history sync failed" in r.getMessage() for r in caplog.records)


def test_work_items_written_as_issue_with_references_when_enabled(engine, ws):
    ws.registry.set_issue_source_enabled(ws.repo_id, True)
    ws.tf.changesets[2].work_items = [("4711", "Readme claims too much")]
    sync_history(engine, ws.registry, ws.repo_id)
    rows = engine.run_cypher(
        "MATCH (c:Commit {repo_id: $r})-[:REFERENCES]->(i:Issue {repo_id: $r}) "
        "RETURN c.name AS c, i.name AS i, i.title AS t, i.kind AS k", {"r": ws.repo_id})
    assert rows == [{"c": "C3", "i": "4711", "t": "Readme claims too much", "k": "work_item"}]
    assert sum(c[0] == "changeset" for c in ws.tf.calls) == 3


def test_work_items_skipped_when_issue_source_disabled(engine, ws):
    ws.tf.changesets[2].work_items = [("4711", "Readme claims too much")]
    sync_history(engine, ws.registry, ws.repo_id)
    assert engine.run_cypher("MATCH (i:Issue {repo_id: $r}) RETURN count(i) AS n", {"r": ws.repo_id})[0]["n"] == 0
    assert not any(c[0] == "changeset" for c in ws.tf.calls)


def test_tfvc_iter_changes_matches_history_fixture(ws):
    provider = tfvc.TfvcProvider()
    changes = list(provider.iter_changes(ws.root))
    assert [(c.change_id, c.timestamp, c.author) for c in changes] == [
        (f"C{n}", date, author) for n, (_, author, date, _) in enumerate(HISTORY, start=1)
    ]
    assert all(isinstance(c, Change) for c in changes)
    assert changes[1].paths == ("app/store.py",)
    assert changes[2].paths == ("README.md",)
    assert "web/src/App.tsx" in changes[0].paths
    assert list(provider.iter_changes(ws.root, since="C2")) == [changes[2]]
    assert list(provider.iter_changes(ws.root, since="C3")) == []
