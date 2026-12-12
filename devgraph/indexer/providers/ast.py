"""AST provider: code references between declared file nodes, lifted from the built-in code graph.

A schema relationship with `provider: ast` takes `ast: {edge}`, one of
`imports`, `calls` or `extends`, and links two nodes of the filesystem file
type when code in the first file imports, calls or extends code in the second
(the built-in `IMPORTS`, `CALLS` and `EXTENDS` edges the language extractors
already write, between Modules, Functions and Classes). No source is parsed
again. A file's own references to itself are left out. Edges are rebuilt
whole per repository after each batch and full scan, carry `count` (how many
code edges back them) and are tagged `extractor = "ast"`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from devgraph.config.project_schema import EffectiveSchema

EXTRACTOR = "ast"

#: Each edge kind's built-in relationship and how its ends name their file.
_SOURCES = {
    "imports": ("IMPORTS", "a.name", "b.name", "a:Module AND b:Module"),
    "calls": ("CALLS", "a.file", "b.file", "a:Function AND b:Function"),
    "extends": ("EXTENDS", "a.file", "b.file", "a:Class AND b:Class"),
}


@dataclass(frozen=True)
class AstRelationship:
    type: str
    edge: str
    from_label: str
    to_label: str


def ast_spec(effective: EffectiveSchema) -> list[AstRelationship]:
    return [
        AstRelationship(r.type, r.ast.edge, r.from_labels[0], r.to)
        for r in effective.relationships
        if r.provider == EXTRACTOR and r.ast is not None
    ]


def sync(engine: Any, repo_id: str, effective: EffectiveSchema) -> int:
    """Rebuild every ast-provider relationship of the repository; returns the edge count written."""
    written = 0
    for spec in ast_spec(effective):
        builtin, from_file, to_file, labels = _SOURCES[spec.edge]
        engine.delete_relationship_type(repo_id, spec.type)
        # Labels and the relationship type are validated identifiers (project_schema); values are parameters.
        rows = engine.run_cypher(
            f"MATCH (a {{repo_id: $repo_id}})-[:{builtin}]->(b {{repo_id: $repo_id}}) "
            f"WHERE {labels} AND {from_file} IS NOT NULL AND {to_file} IS NOT NULL AND {from_file} <> {to_file} "
            f"WITH {from_file} AS source, {to_file} AS target, count(*) AS n "
            f"MATCH (f:`{spec.from_label}` {{repo_id: $repo_id, name: source}}) "
            f"MATCH (t:`{spec.to_label}` {{repo_id: $repo_id, name: target}}) "
            f"MERGE (f)-[r:`{spec.type}`]->(t) SET r.count = n, r.extractor = $extractor "
            "RETURN count(r) AS written",
            {"repo_id": repo_id, "extractor": EXTRACTOR},
        )
        written += rows[0]["written"] if rows else 0
    return written
