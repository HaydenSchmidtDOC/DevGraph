"""A TFVC workspace builds the graph a git repository of the same tree does,
by full scan and by incremental batches (issue #59). Live Neo4j, fake tf."""

import uuid

import pytest

from devgraph.indexer.dispatch import full_scan, index_paths, remove_paths
from devgraph.source_control import sync_history
from tests.source_control.snapshot_helpers import apply_change, build_git_repo, graph_snapshot
from tests.source_control.tfvc_helpers import live_engine, make_workspace

#: Function/Class recency comes from git blame, which TFVC has no console equivalent of.
_BLAME_RECENCY = {"created_at", "last_modified_at", "last_modified_by"}


@pytest.fixture(scope="module")
def engine():
    engine = live_engine()
    yield engine
    engine.close()


def _without_recency(snapshot: dict) -> dict:
    for row in snapshot["nodes"]:
        row["props"] = {k: v for k, v in row["props"].items() if k not in _BLAME_RECENCY}
    return snapshot


def _git_copy(tmp_path, engine, registry):
    root = tmp_path / "git"
    root.mkdir()
    build_git_repo(root)
    repo_id = registry.add_repo(root, repo_id=f"_smoketest_tfvc_gitcopy_{uuid.uuid4().hex[:8]}").repo_id
    engine.upsert_repository(repo_id, "demo", str(root))
    full_scan(engine, repo_id, root)
    return repo_id


def test_tfvc_workspace_graph_equals_git_copy(engine, tmp_path, monkeypatch):
    ws = make_workspace(tmp_path, monkeypatch, engine)
    git_id = _git_copy(tmp_path, engine, ws.registry)
    try:
        assert _without_recency(graph_snapshot(engine, ws.repo_id)) == \
            _without_recency(graph_snapshot(engine, git_id))
        sync_history(engine, ws.registry, ws.repo_id)
        sync_history(engine, ws.registry, git_id)
        tfvc_graph = graph_snapshot(engine, ws.repo_id, with_properties=False)
        git_graph = graph_snapshot(engine, git_id, with_properties=False)
        assert tfvc_graph["node_counts"] == git_graph["node_counts"]
        assert tfvc_graph["relationship_counts"] == git_graph["relationship_counts"]
        assert not any("$tf" in str(row["file"]) for row in tfvc_graph["nodes"])
    finally:
        for repo_id in (ws.repo_id, git_id):
            engine.delete_repository(repo_id)
        ws.registry.close()


def test_tfvc_incremental_batch_equals_full_scan(engine, tmp_path, monkeypatch):
    """Edits, an add, a delete and a `$tf` write indexed as one batch give the
    graph a fresh full scan of the resulting workspace gives."""
    ws = make_workspace(tmp_path, monkeypatch, engine, name="inc")
    fresh = make_workspace(tmp_path, monkeypatch, engine, name="fresh")
    change = {"app/store.py": "def save(item):\n    return [item]\n",
              "app/extra.py": "from app.store import save\n\n\ndef twice(x):\n    return save(save(x))\n",
              "README.md": None}
    try:
        for root in (ws.root, fresh.root):
            apply_change(root, change)
            (root / "$tf" / "localversion.tf1").write_bytes(b"\1")
        changed = {ws.root / p for p, text in change.items() if text is not None} | {ws.root / "$tf" / "localversion.tf1"}
        index_paths(engine, ws.repo_id, ws.root, changed)
        remove_paths(engine, ws.repo_id, ws.root, {ws.root / "README.md"})
        full_scan(engine, fresh.repo_id, fresh.root)
        assert graph_snapshot(engine, ws.repo_id) == graph_snapshot(engine, fresh.repo_id)
    finally:
        for repo_id in (ws.repo_id, fresh.repo_id):
            engine.delete_repository(repo_id)
        ws.registry.close()
        fresh.registry.close()


_GIT_SCHEMA = """version: 1
node_types:
  - {label: File, key: [path], metadata: [{name: path}], source: {provider: filesystem, kind: file}}
relationships:
  - {type: CHANGED_BY, provider: git, from: File, to: Commit, git: {kind: modified_by}}
"""


def test_tfvc_history_sync_builds_schema_git_relationships(engine, tmp_path, monkeypatch):
    """A schema's `provider: git` relationships follow a TFVC workspace's changesets."""
    ws = make_workspace(tmp_path, monkeypatch, engine, name="schema")
    try:
        (ws.root / "devgraph.schema.yaml").write_text(_GIT_SCHEMA, encoding="utf-8")
        full_scan(engine, ws.repo_id, ws.root)
        sync_history(engine, ws.registry, ws.repo_id)
        rows = engine.run_cypher(
            "MATCH (f:File {repo_id: $repo_id})-[:CHANGED_BY]->(c:Commit {repo_id: $repo_id}) "
            "WHERE f.path = 'app/store.py' RETURN c.name AS name ORDER BY name",
            {"repo_id": ws.repo_id},
        )
        assert [r["name"] for r in rows] == ["C1", "C2"]
    finally:
        engine.delete_repository(ws.repo_id)
        ws.registry.close()
