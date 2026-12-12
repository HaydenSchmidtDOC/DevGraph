"""`returns` (#1, tool kinds): each result row (or a merge's object) is checked
against the tool's JSON Schema; a mismatch is a curated ToolError."""

import asyncio

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from tests.mcp.test_tool_plane import Engine, build

pytestmark = pytest.mark.usefixtures("trusted_project_tools")

TOOLS = """
    version: 1
    tools:
      - name: paths
        description: File paths.
        cypher: |
          MATCH (f {repo_id: $repo_id}) RETURN f.path AS path
        returns: {type: object, required: [path], properties: {path: {type: string}}}
"""


def test_returns_schema_mismatch_is_tool_error(tmp_path, monkeypatch):
    server, _ = build(tmp_path, monkeypatch, Engine(rows=[{"path": "a.py"}]), tools=TOOLS)
    assert asyncio.run(server.call_tool("paths", {})).structured_content["results"] == [{"path": "a.py"}]
    server, _ = build(tmp_path, monkeypatch, Engine(rows=[{"path": "a.py"}, {"path": 7}]), tools=TOOLS, repo_id="other")
    with pytest.raises(ToolError, match=r"tool 'paths' returned data that does not match its returns schema at path"):
        asyncio.run(server.call_tool("paths", {}))
