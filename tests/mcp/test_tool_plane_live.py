"""A project tool's row cap and timeout, enforced by a live Neo4j."""

import asyncio
import textwrap
from dataclasses import dataclass
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from devgraph.config.project_tools import TOOLS_FILENAME
from devgraph.config.settings import Settings
from devgraph.graph.engine import GraphEngine
from devgraph.mcp import server as mcp_server

pytestmark = pytest.mark.usefixtures("trusted_project_tools")

TOOLS = """
    version: 1
    tools:
      - name: many_rows
        description: More rows than the cap.
        cypher: |
          UNWIND range(1, 50) AS n RETURN n, $repo_id AS repo
        max_rows: 3
      - name: slow
        description: Runs past its timeout.
        cypher: |
          UNWIND range(1, 2000000000) AS n WITH n WHERE n % 1000000007 = -1 AND $repo_id IS NOT NULL RETURN count(n) AS c
        timeout_s: 1
"""


@dataclass
class Repo:
    repo_id: str
    path: Path
    active: bool = True


class Registry:
    def __init__(self, repos):
        self.repos = repos

    def list_repos(self, active_only=False):
        return list(self.repos)

    def get(self, repo_id):
        return next((r for r in self.repos if r.repo_id == repo_id), None)


@pytest.fixture
def engine():
    test_engine = GraphEngine(uri="bolt://127.0.0.1:7687", user="neo4j", password="devgraph-local-dev")
    try:
        test_engine.verify_connectivity()
    except Exception as e:
        pytest.skip(f"Neo4j not available: {e}")
    yield test_engine
    test_engine.close()


def test_project_tool_row_cap_truncates_and_timeout_errors(engine, tmp_path, monkeypatch):
    root = tmp_path / "demo"
    root.mkdir()
    (root / TOOLS_FILENAME).write_text(textwrap.dedent(TOOLS))
    monkeypatch.setattr(mcp_server, "get_settings", lambda: Settings(registry_db_path=tmp_path / "r.sqlite3"))
    record = Repo("_smoketest_tool_plane_live", root)
    server = mcp_server.build_server(engine, Registry([record]), session_repo=record, session_source="env")

    capped = asyncio.run(server.call_tool("many_rows", {}))
    assert capped.is_error is False
    body = capped.structured_content
    assert body["truncated"] is True and len(body["results"]) == 3
    assert {r["repo"] for r in body["results"]} == {"_smoketest_tool_plane_live"}

    with pytest.raises(ToolError, match="project tool 'slow' timed out after 1s"):
        asyncio.run(server.call_tool("slow", {}))
