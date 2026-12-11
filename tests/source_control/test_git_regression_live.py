"""Regression gate for issue #59: a git repository indexes exactly as it did
before the source-control abstraction (snapshot taken on master b47583b)."""

import uuid
from pathlib import Path

import pytest

from devgraph.graph.engine import GraphEngine
from devgraph.indexer.dispatch import full_scan
from devgraph.registry.store import RepoRegistry
from devgraph.source_control import provider_for
from tests.source_control.snapshot_helpers import build_git_repo, check_snapshot, graph_snapshot


@pytest.fixture
def engine():
    engine = GraphEngine(uri="bolt://127.0.0.1:7687", user="neo4j", password="devgraph-local-dev")
    try:
        engine.verify_connectivity()
    except Exception as e:
        pytest.skip(f"Neo4j not available: {e}")
    engine.init_schema()
    yield engine
    engine.close()


def test_git_repo_graph_identical_to_master_snapshot(engine, tmp_path: Path):
    root = tmp_path / "demo"
    root.mkdir()
    build_git_repo(root)
    registry = RepoRegistry(tmp_path / "registry.db")
    record = registry.add_repo(root, repo_id=f"_smoketest_git_snapshot_{uuid.uuid4().hex[:8]}")
    try:
        engine.upsert_repository(record.repo_id, "demo", str(root))
        full_scan(engine, record.repo_id, root)
        provider_for(registry.get(record.repo_id)).sync_history(engine, registry, record.repo_id)
        check_snapshot("git_demo_graph", graph_snapshot(engine, record.repo_id))
    finally:
        engine.delete_repository(record.repo_id)
        registry.close()
