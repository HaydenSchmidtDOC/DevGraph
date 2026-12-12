"""The Config page API's #1 closing-slice additions: global node types and relationships,
script and composition tools, script trust and failures, and sandbox availability.

Neo4j-free, with the stub engine and fixtures of test_config_routes.
"""

import json
from pathlib import Path

import pytest

from devgraph.config import global_schema
from devgraph.config.project_schema import SCHEMA_FILENAME
from devgraph.config.project_tools import TOOLS_FILENAME
from devgraph.sandbox import runner as sandbox_runner
from tests.dashboard.test_config_routes import (  # noqa: F401  (fixtures)
    StubEngine, _kinds, _repo, _write, client, engine, global_store, registry,
)

pytestmark = pytest.mark.usefixtures("trusted_project_tools")

SCRIPT = "def derive(ctx):\n    return []\n"

TOOLS = """
    version: 1
    tools:
      - name: plain
        description: A query.
        cypher: |
          MATCH (n {repo_id: $repo_id}) RETURN n.name AS name
      - name: scripted
        description: A script.
        kind: script
        script: tools/answer.py
      - name: both
        description: Both.
        kind: composition
        steps:
          - {name: a, tool: plain}
          - {name: b, tool: scripted}
        transform: merge
"""

SCHEMA = """
    version: 1
    node_types:
      - label: Setting
        key: [key]
        metadata: [{name: key}]
        source: {provider: custom, script: tools/settings.py, paths: ["*.ini"]}
"""


@pytest.fixture
def global_schema_file(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "home" / global_schema.GLOBAL_SCHEMA_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(global_schema, "global_schema_path", lambda: path)
    return path


@pytest.fixture(autouse=True)
def sandbox_available(monkeypatch):
    monkeypatch.setattr(sandbox_runner, "unavailable_reason", lambda: None)


def test_global_node_types_and_relationships_are_listed_after_the_builtins(client, global_schema_file):
    global_schema_file.write_text(json.dumps({
        "version": 1,
        "node_types": [
            {"label": "Runbook", "key": ["path"], "metadata": [{"name": "path"}],
             "source": {"provider": "filesystem", "kind": "file"}},
            {"label": "Shelf", "key": ["path"], "metadata": [{"name": "path"}],
             "source": {"provider": "filesystem", "kind": "folder"}},
        ],
        "relationships": [{"type": "SHELVED_IN", "provider": "filesystem", "from": "Runbook", "to": "Shelf"}],
    }))
    glob = client.get("/api/config").json()["global"]
    runbook, shelf = glob["node_types"][-2:]
    assert runbook["label"] == "Runbook" and runbook["global"] is True and runbook["locked"] is False
    assert shelf["label"] == "Shelf" and "folder" in shelf["yaml"]
    assert all(n["locked"] for n in glob["node_types"][:-2])
    assert glob["relationship_types"][-1]["type"] == "SHELVED_IN"
    assert glob["schema"]["state"] == "valid" and glob["schema"]["file"] == "global-schema.json"
    assert "rescans" in glob["schema"]["note"]


def test_an_invalid_global_schema_is_flagged_without_host_paths(client, global_schema_file):
    global_schema_file.write_text("{not json")
    schema = client.get("/api/config").json()["global"]["schema"]
    assert schema["state"] == "invalid" and _kinds(schema["badges"]) == ["schema-invalid"]
    assert str(global_schema_file.parent) not in json.dumps(schema)


def test_no_global_schema_adds_only_builtins(client, global_schema_file):
    glob = client.get("/api/config").json()["global"]
    assert glob["schema"]["state"] == "absent"
    assert all(n["locked"] for n in glob["node_types"])


def test_script_and_composition_tools_carry_kind_badges_and_scripts_their_trust(client, registry, tmp_path):
    record = _repo(tmp_path, registry)
    root = Path(record.path)
    (root / "tools").mkdir()
    (root / "tools" / "answer.py").write_text(SCRIPT)
    (root / "tools" / "settings.py").write_text("import os\nos.system('x')\n")
    _write(root, TOOLS_FILENAME, TOOLS)
    _write(root, SCHEMA_FILENAME, SCHEMA)
    project = client.get("/api/config").json()["projects"][0]
    badges = {e["name"]: _kinds(e["badges"]) for e in project["tools"]["entries"]}
    assert "kind-script" in badges["scripted"] and "kind-composition" in badges["both"]
    assert not {"kind-script", "kind-composition"} & set(badges["plain"])
    scripts = {s["path"]: s for s in project["scripts"]}
    assert scripts["tools/answer.py"]["state"] == "untrusted"
    assert _kinds(scripts["tools/answer.py"]["badges"]) == ["not-trusted"]
    assert "devgraph config scripts trust" in scripts["tools/answer.py"]["badges"][0]["detail"]
    assert scripts["tools/answer.py"]["used_by"] == ["tool scripted"]
    assert scripts["tools/settings.py"]["state"] == "rejected"
    assert _kinds(scripts["tools/settings.py"]["badges"]) == ["script-rejected"]


def test_recorded_script_failures_are_listed(client, registry, engine, tmp_path):
    record = _repo(tmp_path, registry)
    engine.failures[record.repo_id] = ["config/main.ini\ttools/settings.py timed out after 5s"]
    project = client.get(f"/api/config/{record.repo_id}").json()
    assert project["script_failures"] == [{"file": "config/main.ini", "reason": "tools/settings.py timed out after 5s"}]


def test_a_global_script_tool_is_marked_not_served(client, global_store):
    global_store.parent.mkdir(parents=True, exist_ok=True)
    global_store.write_text(json.dumps({"version": 1, "tools": [
        {"name": "g", "description": "G.", "kind": "script", "script": "tools/x.py"}]}))
    entries = client.get("/api/config").json()["global"]["tools"]["entries"]
    assert "not-served" in _kinds(entries[0]["badges"])


def test_sandbox_availability_is_reported(client, monkeypatch):
    assert client.get("/api/config").json()["global"]["sandbox"] == {"available": True, "reason": None}
    monkeypatch.setattr(sandbox_runner, "unavailable_reason", lambda: "no Podman")
    assert client.get("/api/config").json()["global"]["sandbox"] == {"available": False, "reason": "no Podman"}
