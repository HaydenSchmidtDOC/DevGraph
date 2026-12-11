"""Backwards-compatibility gate for per-project config (#1): the built-in MCP
tools' wire signatures (name, description, input and output schema,
annotations) equal the snapshot taken on master before the epic's tool-plane
changes. Regenerate only for a deliberate signature change:
DEVGRAPH_UPDATE_TOOL_SNAPSHOT=1 pytest this file.
"""

import asyncio
import json
import os
from pathlib import Path

import pytest

from devgraph.config.settings import get_settings
from devgraph.graph.engine import GraphEngine
from devgraph.mcp.server import build_server

SNAPSHOT = Path(__file__).resolve().parents[1] / "fixtures" / "builtin_tools_master.json"


def _signatures() -> dict:
    # The driver connects lazily: listing tools never reaches Neo4j.
    engine = GraphEngine(uri="bolt://127.0.0.1:1", user="neo4j", password="unused")
    try:
        tools = asyncio.run(build_server(engine).list_tools())
    finally:
        engine.close()
    return {
        tool.name: {
            "description": tool.description,
            "input_schema": tool.input_schema,
            "output_schema": tool.output_schema,
            "annotations": tool.annotations.model_dump(mode="json") if tool.annotations else None,
        }
        for tool in sorted(tools, key=lambda t: t.name)
    }


@pytest.fixture
def run_cypher_enabled(monkeypatch):
    """All 27 built-ins: run_cypher is registered only when enabled."""
    monkeypatch.setenv("DEVGRAPH_ENABLE_RUN_CYPHER", "true")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_builtin_tool_schemas_match_master_snapshot(run_cypher_enabled):
    actual = json.loads(json.dumps(_signatures()))
    if os.environ.get("DEVGRAPH_UPDATE_TOOL_SNAPSHOT"):
        SNAPSHOT.write_text(json.dumps(actual, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    expected = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    assert sorted(actual) == sorted(expected)
    for name in expected:
        assert actual[name] == expected[name], name
