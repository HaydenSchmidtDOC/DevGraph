"""The global schema store layered between the built-ins and a project file (#1)."""

import json
import textwrap

import pytest

from devgraph.config import global_schema
from devgraph.config.project_schema import (
    ABSENT_SCHEMA_HASH,
    ProjectSchemaError,
    resolve_effective_schema,
    schema_file_hash,
)
from devgraph.graph.schema import NODE_LABELS

RUNBOOK = {
    "label": "Runbook", "key": ["path"], "metadata": [{"name": "path"}, {"name": "severity", "type": "integer"}],
    "source": {"provider": "docs", "paths": ["runbooks/*.md"]},
}


@pytest.fixture
def store(tmp_path, monkeypatch):
    path = tmp_path / "home" / global_schema.GLOBAL_SCHEMA_FILENAME
    monkeypatch.setattr(global_schema, "global_schema_path", lambda: path)
    return path


def test_no_store_and_no_file_is_exactly_the_builtins(store, tmp_path):
    effective = resolve_effective_schema(tmp_path)
    assert effective.node_labels == NODE_LABELS and effective.node_types == ()
    assert schema_file_hash(tmp_path) == ABSENT_SCHEMA_HASH


def test_global_types_apply_to_a_repository_without_a_file(store, tmp_path):
    global_schema.save_global_schema([RUNBOOK], [])
    effective = resolve_effective_schema(tmp_path)
    assert [n.label for n in effective.node_types] == ["Runbook"]
    assert schema_file_hash(tmp_path).startswith("sha256:")


def test_a_global_edit_changes_every_repository_hash(store, tmp_path):
    global_schema.save_global_schema([RUNBOOK], [])
    before = schema_file_hash(tmp_path)
    global_schema.save_global_schema([{**RUNBOOK, "color": "#112233"}], [])
    assert schema_file_hash(tmp_path) != before


def test_project_replaces_the_global_entry_of_the_same_label(store, tmp_path):
    global_schema.save_global_schema([RUNBOOK], [])
    (tmp_path / "devgraph.schema.yaml").write_text(textwrap.dedent("""
        version: 1
        node_types:
          - label: Runbook
            key: [path]
            metadata: [{name: path}, {name: severity, type: integer}, {name: team}]
            source: {provider: docs, paths: ["ops/*.md"]}
    """), encoding="utf-8")
    (runbook,) = resolve_effective_schema(tmp_path).node_types
    assert runbook.source.paths == ("ops/*.md",)
    assert "team" in runbook.metadata_by_name


def test_conflicting_property_types_across_layers_fail_closed(store, tmp_path):
    global_schema.save_global_schema([RUNBOOK], [])
    (tmp_path / "devgraph.schema.yaml").write_text(textwrap.dedent("""
        version: 1
        node_types:
          - label: Runbook
            key: [path]
            metadata: [{name: path}, {name: severity, type: string}]
            source: {provider: docs, paths: ["ops/*.md"]}
    """), encoding="utf-8")
    with pytest.raises(ProjectSchemaError, match="severity"):
        resolve_effective_schema(tmp_path)


def test_extends_none_ignores_the_global_store(store, tmp_path):
    global_schema.save_global_schema([RUNBOOK], [])
    (tmp_path / "devgraph.schema.yaml").write_text(
        "version: 1\nextends: none\nnode_types:\n  - {label: Thing, key: [k], metadata: [{name: k}]}\n", encoding="utf-8"
    )
    assert [n.label for n in resolve_effective_schema(tmp_path).node_types] == ["Thing"]


def test_global_store_refuses_scripts_and_extends(store):
    with pytest.raises(ProjectSchemaError, match="per repository"):
        global_schema.save_global_schema([{
            "label": "Setting", "key": ["k"], "metadata": [{"name": "k"}],
            "source": {"provider": "custom", "script": "x.py", "paths": ["*.ini"]},
        }], [])
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_text(json.dumps({"version": 1, "extends": "none", "node_types": []}), encoding="utf-8")
    with pytest.raises(ProjectSchemaError, match="extends"):
        global_schema.load_global_schema()


def test_an_invalid_store_fails_closed_for_every_repository(store, tmp_path):
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_text("{not json", encoding="utf-8")
    with pytest.raises(ProjectSchemaError):
        resolve_effective_schema(tmp_path)
