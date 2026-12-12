"""Composition tools (#1, tool kinds): served tools called in turn, results joined
(concat) or keyed by step (merge); no nesting, no self-calls."""

import asyncio

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from devgraph.config.project_tools import ProjectToolsError, parse_project_tools
from tests.mcp.test_tool_plane import Engine, build

pytestmark = pytest.mark.usefixtures("trusted_project_tools")

TOOLS = """
    version: 1
    tools:
      - name: kinds
        description: Node kinds.
        cypher: |
          MATCH (n {repo_id: $repo_id}) WHERE n.kind = $kind RETURN n.kind AS kind
        parameters: [{name: kind}]
      - name: both
        description: Two kinds, concatenated.
        kind: composition
        parameters: [{name: first}]
        steps:
          - {name: a, tool: kinds, args: {kind: $first}}
          - {name: b, tool: kinds, args: {kind: fixed}}
      - name: keyed
        description: Two kinds, keyed.
        kind: composition
        transform: merge
        steps:
          - {name: a, tool: kinds, args: {kind: x}}
          - {name: b, tool: kinds, args: {kind: y}}
      - name: nested
        description: Calls a composition.
        kind: composition
        steps:
          - {name: inner, tool: both, args: {first: z}}
      - name: missing
        description: Calls nothing served.
        kind: composition
        steps:
          - {name: gone, tool: not_a_tool}
"""


class EchoEngine(Engine):
    def run_read_cypher(self, query, parameters, *, timeout_s, max_rows):
        self.calls.append(dict(parameters))
        return [{"kind": parameters["kind"]}], False


def call(server, name, **args):
    return asyncio.run(server.call_tool(name, args)).structured_content


def test_composition_combines_and_rejects_cycles(tmp_path, monkeypatch):
    engine = EchoEngine()
    server, _ = build(tmp_path, monkeypatch, engine, tools=TOOLS)
    assert call(server, "both", first="svc")["results"] == [{"kind": "svc"}, {"kind": "fixed"}]
    assert all(p["repo_id"] == "demo" for p in engine.calls)        # every step gets the injected repo_id
    assert call(server, "keyed")["results"] == {
        "a": {"count": 1, "results": [{"kind": "x"}], "truncated": False},
        "b": {"count": 1, "results": [{"kind": "y"}], "truncated": False},
    }
    with pytest.raises(ToolError, match="compositions can't be nested"):
        call(server, "nested")
    with pytest.raises(ToolError, match="not served"):
        call(server, "missing")
    with pytest.raises(ProjectToolsError, match="cannot call itself"):
        parse_project_tools(
            "version: 1\ntools:\n  - {name: loop, description: d, kind: composition, steps: [{name: s, tool: loop}]}\n",
            tmp_path / "t.yaml",
        )
