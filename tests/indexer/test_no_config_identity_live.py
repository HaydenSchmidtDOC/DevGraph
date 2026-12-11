"""Backwards-compatibility gate for per-project config (#1): a repository with
no config files indexes to the same nodes and relationships, by count and by
identity, as it did before the epic's extraction changes.

The snapshot (tests/fixtures/no_config_identity.json) was written on master
before any behavioural change. Regenerate it only for a deliberate graph
change: DEVGRAPH_UPDATE_IDENTITY_SNAPSHOT=1 pytest this file.
"""

import json
import os
import shutil
import textwrap
import uuid
from collections import Counter
from pathlib import Path

import pytest

from devgraph.graph.engine import GraphEngine, provision_repository_schema
from devgraph.indexer.dispatch import full_scan

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
SNAPSHOT = FIXTURES / "no_config_identity.json"
REPO = f"_smoketest_bc1_{uuid.uuid4().hex[:8]}"
PLACEHOLDER = "<repo>"


@pytest.fixture
def engine():
    test_engine = GraphEngine(uri="bolt://127.0.0.1:7687", user="neo4j", password="devgraph-local-dev")
    try:
        test_engine.verify_connectivity()
    except Exception as e:
        pytest.skip(f"Neo4j not available: {e}")
    test_engine.delete_repository(REPO)
    yield test_engine
    test_engine.delete_repository(REPO)
    test_engine.close()


def _tree(root: Path) -> None:
    # Without the fixture folder's own .gitignore, which ignores every language folder.
    shutil.copytree(FIXTURES / "callgraph", root / "src", ignore=shutil.ignore_patterns(".gitignore"))
    (root / "app").mkdir()
    (root / "app" / "__init__.py").write_text("", encoding="utf-8")
    (root / "app" / "core.py").write_text(
        "import os\n\n\nclass Base:\n    def run(self):\n        return helper()\n\n\n"
        "class Child(Base):\n    def run(self):\n        return super().run()\n\n\n"
        "def helper():\n    return os.getcwd()\n",
        encoding="utf-8",
    )
    (root / "app" / "main.py").write_text(
        "from app.core import Child, helper\n\n\ndef main():\n    Child().run()\n    helper()\n",
        encoding="utf-8",
    )
    (root / "docker-compose.yml").write_text(
        textwrap.dedent(
            """
            services:
              api:
                build: ./src
                depends_on: [db]
              db:
                image: postgres:16
            """
        ),
        encoding="utf-8",
    )
    (root / "docs").mkdir()
    (root / "docs" / "adr-001.md").write_text(
        "---\ntype: DesignDecision\nid: ADR-001\ntitle: Use Postgres\n---\nWe call `run` from `main`.\n",
        encoding="utf-8",
    )


def identity_snapshot(engine: GraphEngine, repo_id: str, root: Path) -> dict:
    """Sorted node and relationship identities of one repository, repo id and root masked."""

    def mask(value):
        if not isinstance(value, str):
            return value
        return value.replace(str(root), "<root>").replace(repo_id, PLACEHOLDER)

    nodes = engine.run_cypher(
        "MATCH (n {repo_id: $r}) RETURN labels(n) AS labels, n.name AS name, "
        "coalesce(n.file, n.source_file, n.path, '') AS file, coalesce(n.owner, '') AS owner",
        {"r": repo_id},
    )
    rels = engine.run_cypher(
        "MATCH (a {repo_id: $r})-[x]->(b {repo_id: $r}) RETURN type(x) AS t, "
        "labels(a) AS al, a.name AS an, coalesce(a.file, a.source_file, a.path, '') AS af, coalesce(a.owner, '') AS ao, "
        "labels(b) AS bl, b.name AS bn, coalesce(b.file, b.source_file, b.path, '') AS bf, coalesce(b.owner, '') AS bo",
        {"r": repo_id},
    )
    node_ids = sorted(
        "|".join([",".join(sorted(n["labels"])), mask(n["name"] or ""), mask(n["file"]), n["owner"]]) for n in nodes
    )
    rel_ids = sorted(
        "|".join(
            [
                r["t"],
                ",".join(sorted(r["al"])), mask(r["an"] or ""), mask(r["af"]), r["ao"],
                ",".join(sorted(r["bl"])), mask(r["bn"] or ""), mask(r["bf"]), r["bo"],
            ]
        )
        for r in rels
    )
    return {
        "node_count": len(node_ids),
        "relationship_count": len(rel_ids),
        "node_counts_by_label": dict(sorted(Counter(i.split("|")[0] for i in node_ids).items())),
        "relationship_counts_by_type": dict(sorted(Counter(i.split("|")[0] for i in rel_ids).items())),
        "nodes": node_ids,
        "relationships": rel_ids,
    }


def test_no_config_repo_graph_identical_to_master_snapshot(engine, tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _tree(root)
    provision_repository_schema(engine, root)
    engine.upsert_repository(REPO, REPO, str(root))
    full_scan(engine, REPO, root, docs_path="docs", mentions_enabled=True)
    actual = identity_snapshot(engine, REPO, root)
    if os.environ.get("DEVGRAPH_UPDATE_IDENTITY_SNAPSHOT"):
        SNAPSHOT.write_text(json.dumps(actual, indent=1) + "\n", encoding="utf-8")
    expected = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    assert actual["node_count"] == expected["node_count"]
    assert actual["relationship_count"] == expected["relationship_count"]
    assert actual["node_counts_by_label"] == expected["node_counts_by_label"]
    assert actual["relationship_counts_by_type"] == expected["relationship_counts_by_type"]
    assert actual["nodes"] == expected["nodes"]
    assert actual["relationships"] == expected["relationships"]
