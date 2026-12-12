"""Custom provider: nodes, relationships and metadata from trusted user scripts, run in the sandbox.

A schema entry names a repository script (`script: tools/derive_owners.py`)
and the files it runs on (`paths` globs). For each matching file the script's
`derive(ctx)` gets an immutable context (the file's repo-relative path, the
repository's file list, the declared `params`, the file's text only with
`reads: true`, and for an extension of a built-in label that label's nodes in
the file) and returns plain data:

- a custom node type: a list of nodes, each holding the declared key fields
  and any declared metadata (`path` is always the file, set by DevGraph);
- a custom relationship: a list of `{"from": <key>, "to": <key>}` (a key is
  the target's key value, or its name for a built-in label; `from_label`
  picks among several `from` labels);
- an extension of a built-in label: a list of `{"name": <node name>, <field>: value}`
  setting declared metadata on that label's nodes in the file.

A script runs only when trusted (`devgraph config scripts trust`), only in the
sandbox container, and only after its static scan passes. A file whose run
fails (untrusted, rejected, no sandbox, a timeout, the memory or row cap,
invalid output) keeps the graph that file last produced and is recorded on the
Repository node (`script_failures`, reported by `devgraph doctor`); no failure
reaches past its own file.
"""

from __future__ import annotations

import fnmatch
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from devgraph.config.project_schema import (
    INT64_MAX,
    INT64_MIN,
    CustomSource,
    EffectiveSchema,
    MetadataField,
    NodeTypeDecl,
)
from devgraph.paths import is_within, read_bounded

logger = logging.getLogger(__name__)

EXTRACTOR = "custom"
#: Paths of the repository's file list a script sees.
MAX_TREE = 20000
#: Bytes of a file's text a script sees with `reads: true`.
MAX_CONTENT_BYTES = 256 * 1024
MAX_ROWS = 1000
TIMEOUT_S = 5.0
#: Failures kept on the Repository node.
MAX_FAILURES = 200
KEY_SEPARATOR = "|"


@dataclass(frozen=True)
class CustomJob:
    """One script declaration: what it produces and from which files."""

    kind: str  # "nodes", "relationships" or "enrich"
    target: str  # the node label, or the relationship type
    script: str
    paths: tuple[str, ...]
    reads: bool
    params: dict[str, Any] = field(default_factory=dict)
    node_type: NodeTypeDecl | None = None
    from_labels: tuple[str, ...] = ()
    to_label: str = ""

    def matches(self, rel_path: str) -> bool:
        return any(_glob_match(rel_path, pattern) for pattern in self.paths)


def _glob_match(path: str, pattern: str) -> bool:
    """Segment-wise glob match; `**` matches any number of folders."""
    parts, globs = path.split("/"), pattern.split("/")

    def match(i: int, j: int) -> bool:
        if j == len(globs):
            return i == len(parts)
        if globs[j] == "**":
            return any(match(k, j + 1) for k in range(i, len(parts) + 1))
        return i < len(parts) and fnmatch.fnmatchcase(parts[i], globs[j]) and match(i + 1, j + 1)

    return match(0, 0)


def custom_jobs(effective: EffectiveSchema) -> list[CustomJob]:
    jobs: list[CustomJob] = []
    for node_type in effective.node_types:
        if isinstance(node_type.source, CustomSource):
            s = node_type.source
            jobs.append(CustomJob("nodes", node_type.label, s.script, s.paths, s.reads, dict(s.params), node_type))
    for extension in effective.extensions:
        if isinstance(extension.source, CustomSource):
            s = extension.source
            jobs.append(CustomJob("enrich", extension.label, s.script, s.paths, s.reads, dict(s.params), extension))
    for rel in effective.relationships:
        if rel.provider == "custom" and rel.custom is not None and rel.custom.script:
            c = rel.custom
            jobs.append(CustomJob("relationships", rel.type, c.script, c.paths, c.reads, dict(c.params),
                                  from_labels=rel.from_labels, to_label=rel.to))
    return jobs


def key_name(node_type: NodeTypeDecl | None, value: Any) -> str | None:
    """The node `name` a key value stands for: the value itself for a one-field key, the fields joined for more."""
    if node_type is None:
        return value if isinstance(value, str) and value else None
    if isinstance(value, dict):
        try:
            parts = [value[k] for k in node_type.key]
        except KeyError:
            return None
    elif len(node_type.key) == 1:
        parts = [value]
    else:
        return None
    if any(p is None or isinstance(p, (dict, list)) for p in parts):
        return None
    return KEY_SEPARATOR.join(str(p) for p in parts)


def _typed(field_decl: MetadataField, value: Any) -> bool:
    if value is None:
        return not field_decl.required
    if field_decl.type == "string":
        return isinstance(value, str)
    if field_decl.type == "boolean":
        return isinstance(value, bool)
    if field_decl.type == "integer":
        return isinstance(value, int) and not isinstance(value, bool) and INT64_MIN <= value <= INT64_MAX
    return isinstance(value, (int, float)) and not isinstance(value, bool)


class InvalidRow(ValueError):
    pass


def _check_metadata(node_type: NodeTypeDecl, row: dict[str, Any], allowed_extra: tuple[str, ...]) -> dict[str, Any]:
    fields = node_type.metadata_by_name
    props: dict[str, Any] = {}
    for name, value in row.items():
        if name in allowed_extra:
            continue
        decl = fields.get(name)
        if decl is None:
            raise InvalidRow(f"{node_type.label}: {name!r} is not a declared metadata field")
        if not _typed(decl, value):
            raise InvalidRow(f"{node_type.label}: {name!r} must be a {decl.type}, got {value!r}")
        props[name] = value
    return props


@dataclass
class Outcome:
    nodes: list[dict[str, Any]] = field(default_factory=list)
    rels: list[dict[str, Any]] = field(default_factory=list)
    enrich: list[tuple[str, list[dict[str, Any]]]] = field(default_factory=list)


def _to_graph(job: CustomJob, effective: EffectiveSchema, repo_id: str, rel_path: str, result: Any) -> Outcome:
    rows = result if isinstance(result, list) else [result]
    out = Outcome()
    by_label = {n.label: n for n in effective.node_types}
    if job.kind == "nodes":
        node_type = job.node_type
        for row in rows:
            name = key_name(node_type, {k: row.get(k) for k in node_type.key})
            if name is None:
                raise InvalidRow(f"{node_type.label}: every node needs its key {list(node_type.key)}")
            props = _check_metadata(node_type, {k: v for k, v in row.items() if k != "path"}, ())
            props.update(path=rel_path, extractor=EXTRACTOR)
            if "path" in node_type.metadata_by_name and node_type.key == ("path",):
                props["path"] = name
            out.nodes.append({"label": node_type.label, "repo_id": repo_id, "name": name, "properties": props})
    elif job.kind == "relationships":
        for row in rows:
            from_label = row.get("from_label") or job.from_labels[0]
            if from_label not in job.from_labels:
                raise InvalidRow(f"{job.target}: from_label {from_label!r} is not one of {list(job.from_labels)}")
            source = key_name(by_label.get(from_label), row.get("from"))
            target = key_name(by_label.get(job.to_label), row.get("to"))
            if source is None or target is None:
                raise InvalidRow(f"{job.target}: every row needs a 'from' and a 'to' key")
            out.rels.append({
                "from_label": from_label, "from_name": source, "rel_type": job.target, "to_label": job.to_label,
                "to_name": target, "repo_id": repo_id,
                "properties": {"extractor": EXTRACTOR, "custom_path": rel_path},
            })
    else:  # enrich
        for row in rows:
            name = row.get("name")
            if not isinstance(name, str):
                raise InvalidRow(f"{job.target}: every row needs the 'name' of a node in the file")
            out.enrich.append((name, [_check_metadata(job.node_type, row, ("name",))]))
    return out


class ScriptCache:
    """Each script read, trust-checked and scanned once per batch."""

    def __init__(self, repo_root: Path) -> None:
        self._root = Path(repo_root)
        self._loaded: dict[str, tuple[str | None, str | None]] = {}

    def load(self, rel_path: str) -> tuple[str | None, str | None]:
        """(source, None) for a script that may run, or (None, why not)."""
        if rel_path not in self._loaded:
            self._loaded[rel_path] = self._read(rel_path)
        return self._loaded[rel_path]

    def _read(self, rel_path: str) -> tuple[str | None, str | None]:
        from devgraph.config.script_trust import script_trust_state, untrusted_reason
        from devgraph.sandbox.scan import scan_script

        path = self._root / rel_path
        try:
            if not is_within(path.resolve(), self._root) or not path.is_file():
                return None, f"script {rel_path} is missing or outside the repository"
            data = read_bounded(path)
            source = data.decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            return None, f"script {rel_path} cannot be read: {exc}"
        problems = scan_script(source)
        if problems:
            return None, f"script {rel_path} rejected: {'; '.join(problems)}"
        state = script_trust_state(self._root, rel_path, data)
        if state != "trusted":
            return None, untrusted_reason(rel_path, state)
        return source, None


def _context(job: CustomJob, repo_root: Path, rel_path: str, tree: list[str], nodes: list[dict[str, Any]]) -> dict:
    ctx: dict[str, Any] = {"file": rel_path, "tree": tree[:MAX_TREE], "params": job.params, "kind": job.kind}
    if job.reads:
        try:
            ctx["content"] = read_bounded(repo_root / rel_path)[:MAX_CONTENT_BYTES].decode("utf-8", "replace")
        except OSError:
            ctx["content"] = None
    if job.kind == "enrich":
        ctx["nodes"] = nodes
    return ctx


def _nodes_in_file(engine: Any, repo_id: str, label: str, rel_path: str) -> list[dict[str, Any]]:
    return engine.run_cypher(
        f"MATCH (n:`{label}` {{repo_id: $repo_id}}) "
        "WHERE n.file = $path OR n.source_file = $path OR (n:Module AND n.name = $path) "
        "RETURN n.name AS name, coalesce(n.owner, '') AS owner ORDER BY name",
        {"repo_id": repo_id, "path": rel_path},
    )


def sync_files(
    engine: Any, repo_id: str, repo_root: Path, effective: EffectiveSchema, files: set[str], tree: set[str],
    runner: Any = None,
) -> dict[str, str]:
    """Run every custom job on these present files; returns `{file: failure}` for the ones that kept their last state."""
    jobs = custom_jobs(effective)
    if not jobs or not files:
        return {}
    if runner is None:
        from devgraph.sandbox.runner import SandboxError, default_runner, unavailable_reason

        try:
            runner = default_runner()
        except SandboxError as exc:
            runner, unavailable = None, str(exc)
        else:
            unavailable = None if runner is not None else unavailable_reason()
    else:
        unavailable = None
    from devgraph.sandbox.runner import SandboxError

    scripts = ScriptCache(repo_root)
    ordered_tree = sorted(tree)
    failures: dict[str, str] = {}
    for job in jobs:
        targets = sorted(f for f in files if job.matches(f))
        if not targets:
            continue
        source, why_not = scripts.load(job.script)
        why_not = why_not or (unavailable if source is not None else None)
        if why_not:
            for rel_path in targets:
                failures.setdefault(rel_path, f"{job.script}: {why_not}")
            continue
        for rel_path in targets:
            nodes = _nodes_in_file(engine, repo_id, job.target, rel_path) if job.kind == "enrich" else []
            try:
                result = runner.run(source, _context(job, repo_root, rel_path, ordered_tree, nodes),
                                    timeout_s=TIMEOUT_S, max_rows=MAX_ROWS)
                outcome = _to_graph(job, effective, repo_id, rel_path, result)
            except SandboxError as exc:
                failures.setdefault(rel_path, f"{job.script}: {exc.kind}: {exc}")
                continue
            except InvalidRow as exc:
                failures.setdefault(rel_path, f"{job.script}: invalid_output: {exc}")
                continue
            _write(engine, repo_id, job, rel_path, outcome)
    if failures:
        for rel_path, reason in sorted(failures.items()):
            logger.warning("custom provider kept the last graph of %s in %s: %s", rel_path, repo_id, reason)
    return failures


def _write(engine: Any, repo_id: str, job: CustomJob, rel_path: str, outcome: Outcome) -> None:
    if job.kind == "nodes":
        engine.run_cypher(
            f"MATCH (n:`{job.target}` {{repo_id: $repo_id, extractor: $extractor, path: $path}}) "
            "WHERE NOT n.name IN $keep DETACH DELETE n",
            {"repo_id": repo_id, "extractor": EXTRACTOR, "path": rel_path, "keep": [n["name"] for n in outcome.nodes]},
        )
        engine.upsert_nodes(outcome.nodes)
    elif job.kind == "relationships":
        engine.run_cypher(
            f"MATCH (a {{repo_id: $repo_id}})-[r:`{job.target}`]->() WHERE r.custom_path = $path DELETE r",
            {"repo_id": repo_id, "path": rel_path},
        )
        engine.upsert_relationships(outcome.rels)
    else:
        fields = [f.name for f in job.node_type.metadata]
        if fields:
            engine.run_cypher(
                f"MATCH (n:`{job.target}` {{repo_id: $repo_id}}) "
                "WHERE n.file = $path OR n.source_file = $path OR (n:Module AND n.name = $path) "
                "SET n += $cleared",
                {"repo_id": repo_id, "path": rel_path, "cleared": dict.fromkeys(fields)},
            )
        rows = [{"name": name, "props": props[0]} for name, props in outcome.enrich]
        if rows:
            engine.run_cypher(
                f"UNWIND $rows AS row MATCH (n:`{job.target}` {{repo_id: $repo_id, name: row.name}}) "
                "WHERE n.file = $path OR n.source_file = $path OR (n:Module AND n.name = $path) "
                "SET n += row.props",
                {"repo_id": repo_id, "path": rel_path, "rows": rows},
            )


def remove_files(engine: Any, repo_id: str, effective: EffectiveSchema, paths: list[str]) -> None:
    """Delete what the custom jobs produced from these deleted files."""
    jobs = custom_jobs(effective)
    if not jobs or not paths:
        return
    engine.run_cypher(
        "MATCH (n {repo_id: $repo_id, extractor: $extractor}) WHERE n.path IN $paths DETACH DELETE n",
        {"repo_id": repo_id, "extractor": EXTRACTOR, "paths": paths},
    )
    for job in jobs:
        if job.kind == "relationships":
            engine.run_cypher(
                f"MATCH (a {{repo_id: $repo_id}})-[r:`{job.target}`]->() WHERE r.custom_path IN $paths DELETE r",
                {"repo_id": repo_id, "paths": paths},
            )


def record_failures(engine: Any, repo_id: str, processed: set[str], failures: dict[str, str]) -> None:
    """Replace the recorded failures of the processed files with this run's."""
    rows = engine.run_cypher(
        "MATCH (r:Repository {repo_id: $repo_id}) RETURN coalesce(r.script_failures, []) AS f", {"repo_id": repo_id}
    )
    previous = rows[0]["f"] if rows else []
    kept = [entry for entry in previous if entry.split("\t", 1)[0] not in processed]
    current = sorted(kept + [f"{path}\t{reason}" for path, reason in failures.items()])[:MAX_FAILURES]
    if current != previous:
        engine.run_cypher(
            "MATCH (r:Repository {repo_id: $repo_id}) SET r.script_failures = $f", {"repo_id": repo_id, "f": current}
        )
