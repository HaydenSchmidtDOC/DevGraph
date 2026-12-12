"""The issue's worktree example end to end: schema file, full scan, project tool and describe_node. Live Neo4j."""

import asyncio
import textwrap
import uuid

import pytest

from devgraph.config.project_tools import TOOLS_FILENAME
from devgraph.config.settings import get_settings
from devgraph.graph.engine import GraphEngine, provision_repository_schema
from devgraph.indexer.dispatch import full_scan
from devgraph.mcp import server as mcp_server
from devgraph.registry.store import RepoRegistry

pytestmark = pytest.mark.usefixtures("trusted_project_tools")

_TOKEN = uuid.uuid4().hex[:8]
REPO = f"_smoketest_worktree_e2e_{_TOKEN}"
# Per-run labels: their generated constraints are database-wide.
FILE, FOLDER = f"ZzWtFile{_TOKEN}", f"ZzWtFolder{_TOKEN}"

SCHEMA = f"""
    version: 1
    node_types:
      - label: {FILE}
        key: [path]
        metadata: [{{name: path}}]
        source: {{provider: filesystem, kind: file}}
      - label: {FOLDER}
        key: [path]
        metadata: [{{name: path}}]
        source: {{provider: filesystem, kind: folder}}
    relationships:
      - type: IS_CHILD_OF
        provider: filesystem
        from: [{FILE}, {FOLDER}]
        to: {FOLDER}
"""

TOOLS = f"""
    version: 1
    tools:
      - name: folder_children
        description: Paths directly inside a folder.
        cypher: |
          MATCH (c {{repo_id: $repo_id}})-[:IS_CHILD_OF]->(f:{FOLDER} {{repo_id: $repo_id, path: $folder}})
          RETURN c.path AS path ORDER BY path
        parameters:
          - name: folder
            description: Repo-relative folder path.
"""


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
    for label in (FILE, FOLDER):
        test_engine.run_cypher(f"DROP CONSTRAINT {label.lower()}_repo_key IF EXISTS")
        test_engine.run_cypher(f"DROP INDEX {label.lower()}_repo_name IF EXISTS")
    test_engine.close()


def test_file_folder_is_child_of_queryable_via_project_tool_and_describe_node(engine, tmp_path):
    import git

    root = tmp_path / "repo"
    (root / "pkg" / "sub").mkdir(parents=True)
    git.Repo.init(root).close()
    (root / "pkg" / "mod.py").write_text("def run():\n    return 1\n")
    (root / "pkg" / "sub" / "util.py").write_text("def helper():\n    return 2\n")
    (root / "devgraph.schema.yaml").write_text(textwrap.dedent(SCHEMA))
    (root / TOOLS_FILENAME).write_text(textwrap.dedent(TOOLS))
    registry = RepoRegistry(get_settings().registry_db_path)
    record = registry.add_repo(root, repo_id=REPO)
    try:
        provision_repository_schema(engine, root)
        engine.upsert_repository(REPO, REPO, str(root))
        full_scan(engine, REPO, root)

        server = mcp_server.build_server(engine, registry, session_repo=record, session_source="env")
        result = asyncio.run(server.call_tool("folder_children", {"folder": "pkg"}))
        assert result.is_error is False
        assert [r["path"] for r in result.structured_content["results"]] == ["pkg/mod.py", "pkg/sub"]

        described = asyncio.run(server.call_tool("describe_node", {"name": "pkg/sub", "label": FOLDER}))
        assert described.is_error is False
        text = str(described.structured_content)
        assert "IS_CHILD_OF" in text and "pkg/sub/util.py" in text
    finally:
        registry.remove_repo(REPO)
        registry.close()
