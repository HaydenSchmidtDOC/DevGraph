"""Every built-in MCP tool keeps the name, description and input schema it had
on master b47583b (issue #59: TFVC support changes no tool signature)."""

import asyncio
import json
import os
from pathlib import Path

from devgraph.graph.engine import GraphEngine
from devgraph.mcp.server import build_server
from devgraph.registry.store import RepoRegistry

SNAPSHOT = Path(__file__).resolve().parents[1] / "fixtures" / "snapshots" / "mcp_builtin_tools.json"


def _tools(tmp_path: Path) -> list[dict]:
    engine = GraphEngine(uri="bolt://127.0.0.1:7687", user="neo4j", password="devgraph-local-dev")
    registry = RepoRegistry(tmp_path / "registry.db")
    try:
        tools = asyncio.run(build_server(engine, registry).list_tools())
    finally:
        registry.close()
        engine.close()
    return sorted(
        ({"name": t.name, "description": t.description, "input_schema": t.input_schema} for t in tools),
        key=lambda t: t["name"],
    )


def test_builtin_tool_schemas_match_master_snapshot(tmp_path):
    tools = _tools(tmp_path)
    if os.environ.get("DEVGRAPH_WRITE_SNAPSHOTS"):
        SNAPSHOT.write_text(json.dumps(tools, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    assert tools == json.loads(SNAPSHOT.read_text(encoding="utf-8"))
