"""Script and composition tools and `returns` schemas in devgraph.tools.yaml (#1, tools format)."""

import textwrap
from pathlib import Path

import pytest

from devgraph.config.global_tools import global_tools_text
from devgraph.config.project_tools import ProjectToolsError, parse_project_tools


def _parse(text: str):
    return parse_project_tools(textwrap.dedent(text), Path("devgraph.tools.yaml"))


def test_existing_cypher_tools_default_to_the_cypher_kind():
    tools = _parse("""
        version: 1
        tools:
          - name: modules
            description: List modules.
            cypher: MATCH (m:Module) WHERE m.repo_id = $repo_id RETURN m.name AS name
    """)
    assert tools.tools[0].kind == "cypher"


def test_script_tool_with_prefetch_and_returns():
    tools = _parse("""
        version: 1
        tools:
          - name: hot_files
            description: Files ranked by a script.
            kind: script
            script: tools/rank.py
            cypher: MATCH (m:Module) WHERE m.repo_id = $repo_id AND m.name STARTS WITH $prefix RETURN m.name AS name
            parameters: [{name: prefix}, {name: limit, type: integer, required: false, default: 5}]
            returns: {type: object, required: [file], properties: {file: {type: string}}}
    """)
    tool = tools.tools[0]
    assert (tool.kind, tool.script) == ("script", "tools/rank.py")


def test_composition_tool():
    tools = _parse("""
        version: 1
        tools:
          - name: overview
            description: Callers and endpoints together.
            kind: composition
            transform: merge
            parameters: [{name: target}]
            steps:
              - {name: callers, tool: find_callers, args: {function_name: $target}}
              - {name: endpoints, tool: list_endpoints}
    """)
    assert [s.tool for s in tools.tools[0].steps] == ["find_callers", "list_endpoints"]


@pytest.mark.parametrize(
    "body, message",
    [
        ("kind: script", "needs 'script'"),
        ("kind: composition", "needs 'steps'"),
        ("kind: script\n    script: a.py\n    steps: [{name: a, tool: b}]", "must not declare steps"),
        ("cypher: MATCH (n) WHERE n.repo_id = $repo_id RETURN n\n    script: a.py", "must not declare script"),
        ("kind: script\n    script: ../a.py", "script path"),
        ("kind: script\n    script: a.py\n    cypher: MATCH (n) WHERE n.repo_id = $repo_id DELETE n", "read-only"),
        ("kind: composition\n    steps: [{name: a, tool: t}]", "cannot call itself"),
        ("kind: composition\n    steps: [{name: a, tool: x, args: {q: $missing}}]", "undeclared"),
        ("kind: composition\n    steps: [{name: a, tool: x, args: {repo_id: r}}]", "supplied by DevGraph"),
        ("kind: composition\n    steps: [{name: a, tool: x}, {name: a, tool: y}]", "more than once"),
        ("cypher: MATCH (n) WHERE n.repo_id = $repo_id RETURN n\n    returns: {type: 12}", "not a valid JSON Schema"),
    ],
)
def test_tool_kinds_are_validated(body, message):
    with pytest.raises(ProjectToolsError, match=message):
        _parse(f"version: 1\ntools:\n  - name: t\n    description: d\n    {body}\n")


def test_global_store_refuses_script_tools(tmp_path):
    with pytest.raises(ProjectToolsError, match="only be declared in a repository"):
        global_tools_text([{"name": "s", "description": "d", "kind": "script", "script": "a.py"}], tmp_path / "g.json")
    assert global_tools_text(
        [{"name": "c", "description": "d", "kind": "composition", "steps": [{"name": "a", "tool": "list_services"}]}],
        tmp_path / "g.json",
    )
