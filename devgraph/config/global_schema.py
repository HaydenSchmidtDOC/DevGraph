"""The global schema store: `global-schema.json` in the user's DevGraph directory.

Node types and relationships the user declares for every repository, between
DevGraph's built-ins and each repository's `devgraph.schema.yaml`. It lives
next to the registry database (never in the install location), holds
`{"version": 1, "node_types": [...], "relationships": [...]}`, and is
validated by the project schema loader. A global entry can't name a script
(scripts are repository files, trusted per repository) or set `extends`.

A project file layers over it (`extends: default`): a project entry replaces
the global one of the same label or relationship type, and a label both
declare with a metadata field of different types fails closed. With
`extends: none` the project ignores it. A change to the store changes every
repository's schema hash, so each is rescanned after the usual quiet period.

Import this module directly, like `devgraph.config.global_tools`.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from devgraph.config.project_schema import (
    SCHEMA_VERSION,
    CustomSource,
    ProjectSchema,
    ProjectSchemaError,
    parse_project_schema,
)
from devgraph.config.settings import get_settings
from devgraph.paths import read_bounded

GLOBAL_SCHEMA_FILENAME = "global-schema.json"


def global_schema_path() -> Path:
    """Where the global schema store lives."""
    return get_settings().registry_db_path.parent / GLOBAL_SCHEMA_FILENAME


def _check_global(schema: ProjectSchema, path: Path) -> ProjectSchema:
    for node_type in schema.node_types:
        if isinstance(node_type.source, CustomSource):
            raise ProjectSchemaError(f"{path}: node type {node_type.label!r} names a script; scripts are per repository")
    for relationship in schema.relationships:
        if relationship.custom is not None and relationship.custom.script:
            raise ProjectSchemaError(
                f"{path}: relationship {relationship.type!r} names a script; scripts are per repository"
            )
    return schema


def parse_global_schema(text: str, path: Path) -> ProjectSchema:
    try:
        document = json.loads(text)
    except ValueError as exc:
        raise ProjectSchemaError(f"{path}: malformed JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise ProjectSchemaError(f"{path}: expected a JSON object")
    if "extends" in document:
        raise ProjectSchemaError(f"{path}: the global schema always extends the built-ins; remove 'extends'")
    return _check_global(parse_project_schema(text, path), path)


def global_schema_bytes(path: Path | None = None) -> bytes | None:
    """The store's bytes, or None when absent. Raises ProjectSchemaError when unreadable."""
    path = path or global_schema_path()
    try:
        if not path.exists():
            return None
        if not path.is_file():
            raise ProjectSchemaError(f"{path}: global schema store is not a regular file")
        return read_bounded(path)
    except OSError as exc:
        raise ProjectSchemaError(f"{path}: cannot be read: {exc}") from exc


def load_global_schema(path: Path | None = None) -> ProjectSchema | None:
    """Load and validate the store; None if and only if it is absent."""
    path = path or global_schema_path()
    data = global_schema_bytes(path)
    if data is None:
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ProjectSchemaError(f"{path}: is not valid UTF-8: {exc}") from exc
    return parse_global_schema(text, path)


def _entry(model: Any) -> dict[str, Any]:
    return model.model_dump(mode="json", by_alias=True, exclude_defaults=True)


def merge_declarations(
    global_schema: ProjectSchema | None, project: ProjectSchema | None, *, origin: str = "the project schema"
) -> ProjectSchema | None:
    """The project declaration layered over the global one (see the module docstring)."""
    if global_schema is None or (project is not None and project.extends == "none"):
        return project
    if project is None:
        return global_schema
    nodes = {n.label: n for n in global_schema.node_types}
    for node_type in project.node_types:
        base = nodes.get(node_type.label)
        if base is not None:
            for name, field_decl in node_type.metadata_by_name.items():
                other = base.metadata_by_name.get(name)
                if other is not None and other.type != field_decl.type:
                    raise ProjectSchemaError(
                        f"{origin}: node type {node_type.label!r} declares {name!r} as {field_decl.type}, but the "
                        f"global schema declares it as {other.type}; make them agree"
                    )
        nodes[node_type.label] = node_type
    relationships = {r.type: r for r in global_schema.relationships}
    relationships.update({r.type: r for r in project.relationships})
    document = {
        "version": SCHEMA_VERSION,
        "extends": project.extends,
        "node_types": [_entry(n) for n in nodes.values()],
        "relationships": [_entry(r) for r in relationships.values()],
    }
    try:
        return ProjectSchema.model_validate(document)
    except Exception as exc:  # pydantic's ValidationError: the layers don't fit together
        raise ProjectSchemaError(f"{origin} does not fit the global schema: {exc}") from exc


def global_schema_text(node_types: list[dict], relationships: list[dict], path: Path | None = None) -> str:
    """The store's file text for these entries, validated; raises ProjectSchemaError. Writes nothing."""
    path = path or global_schema_path()
    document = {"version": SCHEMA_VERSION, "node_types": node_types, "relationships": relationships}
    try:
        text = json.dumps(document, indent=2, ensure_ascii=False) + "\n"
    except (TypeError, ValueError) as exc:
        raise ProjectSchemaError(f"{path}: an entry holds a value JSON cannot store: {exc}") from exc
    parse_global_schema(text, path)
    return text


def save_global_schema(node_types: list[dict], relationships: list[dict], path: Path | None = None) -> None:
    """Validate and atomically write the store; the existing file is untouched on any failure."""
    path = path or global_schema_path()
    text = global_schema_text(node_types, relationships, path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


GLOBAL_SCHEMA_NOTE = (
    "A global schema change is a schema change in every repository that doesn't set `extends: none`: "
    "the agent rescans each after its quiet period (or run `devgraph rescan <repo_id> --now`)."
)


def _sections(path: Path) -> dict[str, list[dict]]:
    data = global_schema_bytes(path)
    if data is None:
        return {"node_types": [], "relationships": []}
    load_global_schema(path)  # an invalid store is never edited over
    document = json.loads(data.decode("utf-8"))
    return {"node_types": list(document.get("node_types") or []), "relationships": list(document.get("relationships") or [])}


def _section_of(entry: dict) -> tuple[str, str]:
    if not isinstance(entry, dict) or ("label" in entry) == ("type" in entry):
        raise ProjectSchemaError("a schema entry needs exactly one of `label` (a node type) or `type` (a relationship)")
    return ("node_types", "label") if "label" in entry else ("relationships", "type")


def _find(sections: dict[str, list[dict]], name: str, section: str | None) -> tuple[str, int]:
    found = [
        (s, i) for s, ident in (("node_types", "label"), ("relationships", "type")) if section in (None, s)
        for i, e in enumerate(sections[s]) if isinstance(e, dict) and e.get(ident) == name
    ]
    if not found:
        raise ProjectSchemaError(f"no global node type or relationship named {name!r}")
    if len(found) > 1:
        raise ProjectSchemaError(f"{name!r} is both a node type and a relationship; say which with --node-type or --relationship")
    return found[0]


def global_schema_entry(name: str, section: str | None = None, path: Path | None = None) -> tuple[str, dict]:
    """(section, entry) of one global node type (`label`) or relationship (`type`)."""
    sections = _sections(path or global_schema_path())
    found, index = _find(sections, name, section)
    return found, sections[found][index]


def add_global_entry(entry: dict, path: Path | None = None) -> str:
    """Append one entry to the store, validated; returns its section. A taken name is refused."""
    path = path or global_schema_path()
    section, ident = _section_of(entry)
    sections = _sections(path)
    if any(isinstance(e, dict) and e.get(ident) == entry[ident] for e in sections[section]):
        raise ProjectSchemaError(f"the global schema already declares {entry[ident]!r}; edit it instead")
    sections[section].append(entry)
    save_global_schema(sections["node_types"], sections["relationships"], path)
    return section


def replace_global_entry(name: str, entry: dict, section: str | None = None, path: Path | None = None) -> str:
    path = path or global_schema_path()
    new_section, _ = _section_of(entry)
    sections = _sections(path)
    found, index = _find(sections, name, section)
    if new_section != found:
        raise ProjectSchemaError(f"{name!r} is a {'node type' if found == 'node_types' else 'relationship'}; the new entry must be one too")
    sections[found][index] = entry
    save_global_schema(sections["node_types"], sections["relationships"], path)
    return found


def delete_global_entry(name: str, section: str | None = None, path: Path | None = None) -> str:
    path = path or global_schema_path()
    sections = _sections(path)
    found, index = _find(sections, name, section)
    del sections[found][index]
    save_global_schema(sections["node_types"], sections["relationships"], path)
    return found
