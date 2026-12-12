"""`devgraph config schema ... --global` and `config show --global` on global-schema.json (#1)."""

import json

import pytest

from devgraph.cli.main import app
from devgraph.config import global_schema
from tests.cli import test_config_tools_cli as base
from tests.cli.test_config_tools_cli import flat, src

runner, settings = base.runner, base.settings

NODE = "label: Ticket\nkey: [path]\nmetadata: [{name: path}]\nsource: {provider: filesystem, kind: file}\n"


@pytest.fixture
def store(settings):
    return global_schema.global_schema_path()


def test_add_list_edit_delete_and_reset_the_global_store(runner, store, tmp_path):
    result = runner.invoke(app, ["config", "schema", "add", "--global", "--from", src(tmp_path, NODE)])
    assert result.exit_code == 0, result.output
    assert "Added global node type 'Ticket'" in flat(result.output) and "every repository" in flat(result.output)
    assert [n["label"] for n in json.loads(store.read_text())["node_types"]] == ["Ticket"]

    listed = json.loads(runner.invoke(app, ["config", "schema", "list", "--global", "--json"]).output)
    assert {"label": "Ticket", "origin": "global"}.items() <= next(
        n for n in listed["node_types"] if n["label"] == "Ticket"
    ).items()

    again = runner.invoke(app, ["config", "schema", "add", "--global", "--from", src(tmp_path, NODE)])
    assert again.exit_code == 1 and "already declares 'Ticket'" in flat(again.output)

    edited = NODE.replace("kind: file", "kind: folder")
    result = runner.invoke(app, ["config", "schema", "edit", "Ticket", "--global", "--from", src(tmp_path, edited, "e.yaml")])
    assert result.exit_code == 0, result.output
    assert json.loads(store.read_text())["node_types"][0]["source"]["kind"] == "folder"

    result = runner.invoke(app, ["config", "schema", "delete", "Ticket", "--global"])
    assert result.exit_code == 0 and json.loads(store.read_text())["node_types"] == []

    result = runner.invoke(app, ["config", "schema", "reset", "--global", "--yes"])
    assert result.exit_code == 0 and not store.exists()


def test_a_global_entry_naming_a_script_is_refused(runner, store, tmp_path):
    entry = "label: S\nkey: [key]\nmetadata: [{name: key}]\nsource: {provider: custom, script: s.py, paths: ['*']}\n"
    result = runner.invoke(app, ["config", "schema", "add", "--global", "--from", src(tmp_path, entry)])
    assert result.exit_code == 1 and "scripts are per repository" in flat(result.output)
    assert not store.exists()


def test_show_marks_global_and_project_origins(runner, store, tmp_path):
    runner.invoke(app, ["config", "schema", "add", "--global", "--from", src(tmp_path, NODE)])
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "devgraph.schema.yaml").write_text(
        "version: 1\nnode_types:\n  - {label: Page, key: [path], metadata: [{name: path}], source: {provider: filesystem, kind: folder}}\n"
    )
    report = json.loads(runner.invoke(app, ["config", "show", "--repo", str(repo), "--json"]).output)
    origins = {n["label"]: n["origin"] for n in report["node_types"] if n["origin"] != "built-in"}
    assert origins == {"Ticket": "global-schema.json", "Page": "devgraph.schema.yaml"}
    shown = json.loads(runner.invoke(app, ["config", "show", "--global", "--json"]).output)
    assert {n["label"]: n["origin"] for n in shown["node_types"] if n["origin"] != "built-in"} == {"Ticket": "global-schema.json"}
