"""Loader rules for the git, ast and custom providers and built-in extensions (#1, schema format)."""

import textwrap
from pathlib import Path

import pytest

from devgraph.config.project_schema import ProjectSchemaError, parse_project_schema, resolve_declaration

FILES = """
version: 1
node_types:
  - label: File
    key: [path]
    metadata: [{name: path}]
    source: {provider: filesystem, kind: file}
"""


def _parse(text: str):
    return parse_project_schema(textwrap.dedent(text), Path("devgraph.schema.yaml"))


def _with(extra: str) -> str:
    return textwrap.dedent(FILES) + textwrap.dedent(extra)


def test_git_and_ast_relationships_between_file_nodes():
    schema = _parse(_with("""
        relationships:
          - {type: CO_CHANGED, provider: git, from: File, to: File, git: {kind: co_change, min_count: 3}}
          - {type: CHANGED_BY, provider: git, from: File, to: Commit, git: {kind: modified_by}}
          - {type: IMPORTS_FILE, provider: ast, from: File, to: File, ast: {edge: imports}}
    """))
    effective = resolve_declaration(schema)
    assert {"CO_CHANGED", "CHANGED_BY", "IMPORTS_FILE"} <= set(effective.relationship_types)
    assert schema.relationships[0].git.min_count == 3


@pytest.mark.parametrize(
    "rel, message",
    [
        ("{type: X, provider: git, from: File, to: File}", "needs a 'git' block"),
        ("{type: X, provider: ast, from: File, to: File, git: {kind: co_change}}", "only git relationships"),
        ("{type: X, provider: ast, from: File, to: File, ast: {edge: reads}}", "edge"),
        ("{type: X, provider: git, from: File, to: Commit, git: {kind: co_change}}", "must point to 'File'"),
        ("{type: X, provider: git, from: File, to: File, git: {kind: modified_by}}", "must point to 'Commit'"),
        ("{type: X, provider: ast, from: Module, to: File, ast: {edge: calls}}", "must come from"),
        ("{type: X, provider: git, from: File, to: File, git: {kind: co_change, min_count: 0}}", "min_count"),
    ],
)
def test_git_and_ast_relationships_are_validated(rel, message):
    with pytest.raises(ProjectSchemaError, match=message):
        _parse(_with(f"relationships:\n  - {rel}\n"))


def test_custom_node_source_and_relationship_script():
    schema = _parse("""
        version: 1
        node_types:
          - label: Setting
            key: [key]
            metadata: [{name: key}, {name: value}]
            source: {provider: custom, script: tools/settings.py, paths: ["config/*.ini"], reads: true}
        relationships:
          - type: CONFIGURES
            provider: custom
            from: Setting
            to: Module
            custom: {name: settings, script: tools/settings_rel.py, paths: ["config/*.ini"]}
    """)
    assert schema.node_types[0].source.script == "tools/settings.py"
    assert schema.relationships[0].custom.paths == ("config/*.ini",)


@pytest.mark.parametrize("script", ["../x.py", "/abs.py", "C:/x.py", "tools\\\\x.py", "tools/x.sh", "a//b.py"])
def test_custom_script_paths_are_repo_relative_python_files(script):
    with pytest.raises(ProjectSchemaError, match="script path"):
        _parse(f"""
            version: 1
            node_types:
              - label: Setting
                key: [key]
                metadata: [{{name: key}}]
                source: {{provider: custom, script: "{script}", paths: ["*.ini"]}}
        """)


def test_custom_relationship_without_script_stays_inert_data():
    schema = _parse("""
        version: 1
        relationships:
          - {type: OWNS, provider: custom, from: Service, to: Module, custom: {name: owners, params: {a: 1}}}
    """)
    assert schema.relationships[0].custom.script is None


def test_builtin_label_extension_adds_metadata_only():
    schema = _parse("""
        version: 1
        node_types:
          - label: Function
            metadata: [{name: owner_team}, {name: risk, type: integer}]
            source: {provider: custom, script: tools/owners.py, paths: ["**/*.py"]}
    """)
    effective = resolve_declaration(schema)
    assert effective.node_types == ()
    assert [e.label for e in effective.extensions] == ["Function"]
    assert effective.node_labels.count("Function") == 1
    # No generated constraint for an extension: the built-in identity stays.
    assert not any("function_repo_key" in s for s in effective.constraint_statements())


@pytest.mark.parametrize(
    "entry, message",
    [
        ("{label: Function, key: [team], metadata: [{name: team}]}", "remove its key"),
        ("{label: Function, metadata: []}", "must declare metadata"),
        ("{label: Module, metadata: [{name: p}], source: {provider: filesystem, kind: file}}", "only a custom source"),
        ("{label: function, key: [x], metadata: [{name: x}]}", "collides with the built-in label"),
        ("{label: Function, metadata: [{name: extractor}]}", "reserved"),
        ("{label: Function, metadata: [{name: schema_version}]}", "reserved"),
    ],
)
def test_builtin_extension_rules(entry, message):
    with pytest.raises(ProjectSchemaError, match=message):
        _parse(f"version: 1\nnode_types:\n  - {entry}\n")


def test_extension_needs_the_builtins():
    with pytest.raises(ProjectSchemaError, match="extends: none"):
        _parse("""
            version: 1
            extends: none
            node_types:
              - {label: Function, metadata: [{name: owner_team}]}
              - {label: Thing, key: [k], metadata: [{name: k}]}
        """)


def test_user_type_without_key_is_still_rejected():
    with pytest.raises(ProjectSchemaError, match="non-empty key"):
        _parse("version: 1\nnode_types:\n  - {label: Thing, metadata: [{name: k}]}\n")
