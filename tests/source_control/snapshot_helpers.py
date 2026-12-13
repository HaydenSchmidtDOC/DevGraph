"""A deterministic multi-language source tree and a dump of the graph DevGraph
builds from it, compared against snapshots taken on the code before the
source-control abstraction (issue #59).

`DEVGRAPH_WRITE_SNAPSHOTS=1` rewrites a snapshot instead of comparing.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
SNAPSHOTS = FIXTURES / "snapshots"

#: Repository-level files written beside the copied TypeScript fixture.
_EXTRA_FILES = {
    "app/service.py": (
        "from app.store import save\n\n\n"
        "class Service:\n"
        "    def handle(self, item):\n"
        "        return save(item)\n"
    ),
    "app/store.py": "def save(item):\n    return item\n",
    "app/__init__.py": "",
    "docker-compose.yml": (
        "services:\n"
        "  api:\n"
        "    build: ./app\n"
        "    depends_on: [db]\n"
        "  db:\n"
        "    image: postgres:16\n"
    ),
    "README.md": "# Demo\n\nThe `Service` class calls `save`.\n",
}

#: Changes committed (git) or checked in (TFVC) one after another, oldest first:
#: (message, author, ISO date, {path: content or None to delete}).
HISTORY = (
    ("Initial import", "Ana Example", "2024-01-02T10:00:00+00:00", None),
    ("Store returns a copy", "Ben Example", "2024-02-03T11:30:00+00:00",
     {"app/store.py": "def save(item):\n    return dict(item)\n"}),
    ("Drop the readme line", "Ana Example", "2024-03-04T12:45:00+00:00",
     {"README.md": "# Demo\n"}),
)


def build_tree(root: Path) -> None:
    """The working tree at its first change: the TypeScript call-graph fixture under `web/`
    plus a small Python package, a compose file and a README.

    The fixture is copied with LF line endings whatever the checkout has
    (a Windows checkout gets CRLF): the bytes decide the commit SHAs and the
    tsconfig fingerprint, so the tree must be the same on every OS."""
    source = FIXTURES / "callgraph" / "ts"
    for path in sorted(source.rglob("*")):
        if path.is_file() and path.name != "expected.json":
            target = root / "web" / path.relative_to(source)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(path.read_bytes().replace(b"\r\n", b"\n"))
    for rel, text in _EXTRA_FILES.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")


def apply_change(root: Path, files: dict[str, str | None]) -> None:
    for rel, text in files.items():
        path = root / rel
        if text is None:
            path.unlink()
        else:
            path.write_text(text, encoding="utf-8", newline="\n")


def build_git_repo(root: Path) -> None:
    """`build_tree` committed as HISTORY, with fixed identities and dates so the SHAs are stable."""
    build_tree(root)
    _git(root, None, "init", "-q", "-b", "main")
    for message, author, date, files in HISTORY:
        if files:
            apply_change(root, files)
        _git(root, None, "add", "-A")
        _git(root, (author, date), "commit", "-q", "-m", message)


def _git(root: Path, who: tuple[str, str] | None, *args: str) -> None:
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    if who is not None:
        name, date = who
        email = f"{name.split()[0].lower()}@example.com"
        env.update(GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=email, GIT_AUTHOR_DATE=date,
                   GIT_COMMITTER_NAME=name, GIT_COMMITTER_EMAIL=email, GIT_COMMITTER_DATE=date)
    subprocess.run(["git", "-c", "core.autocrlf=false", *args], cwd=root, env=env, check=True,
                   capture_output=True)


#: Properties that differ between two scans of the same tree for reasons
#: unrelated to what was indexed (timestamps, the root path, scan bookkeeping).
_VOLATILE = {"repo_id", "last_indexed", "path", "indexed_at", "scan_owner", "scan_heartbeat", "insights_at"}


def graph_snapshot(engine, repo_id: str, with_properties: bool = True) -> dict:
    """Every node and relationship of `repo_id`, by identity, sorted: labels,
    name, file, owner (and the remaining properties), and each edge by its
    ends' identities and type."""
    nodes = engine.run_cypher(
        "MATCH (n {repo_id: $repo_id}) RETURN labels(n) AS labels, properties(n) AS props",
        {"repo_id": repo_id},
    )
    edges = engine.run_cypher(
        "MATCH (a {repo_id: $repo_id})-[r]->(b) "
        "RETURN labels(a) AS al, a.name AS an, a.file AS af, a.owner AS ao, type(r) AS t, "
        "labels(b) AS bl, b.name AS bn, b.file AS bf, b.owner AS bo, properties(r) AS props",
        {"repo_id": repo_id},
    )

    def node_row(row):
        props = row["props"]
        out = {"labels": sorted(row["labels"]), "name": props.get("name"), "file": props.get("file"),
               "owner": props.get("owner")}
        if with_properties:
            out["props"] = {k: _plain(v) for k, v in sorted(props.items()) if k not in _VOLATILE}
        return out

    def edge_row(row):
        out = {"from": [sorted(row["al"]), row["an"], row["af"], row["ao"]], "type": row["t"],
               "to": [sorted(row["bl"]), row["bn"], row["bf"], row["bo"]]}
        if with_properties:
            out["props"] = {k: _plain(v) for k, v in sorted(row["props"].items())}
        return out

    node_rows = sorted((node_row(r) for r in nodes), key=_key)
    edge_rows = sorted((edge_row(r) for r in edges), key=_key)
    counts: dict[str, int] = {}
    for row in node_rows:
        for label in row["labels"]:
            counts[label] = counts.get(label, 0) + 1
    rel_counts: dict[str, int] = {}
    for row in edge_rows:
        rel_counts[row["type"]] = rel_counts.get(row["type"], 0) + 1
    return {"node_counts": dict(sorted(counts.items())), "relationship_counts": dict(sorted(rel_counts.items())),
            "nodes": node_rows, "relationships": edge_rows}


def _plain(value):
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _key(row) -> str:
    return json.dumps(row, sort_keys=True, default=str)


def check_snapshot(name: str, actual: dict) -> None:
    """Compare `actual` with `tests/fixtures/snapshots/<name>.json` (or write it)."""
    path = SNAPSHOTS / f"{name}.json"
    text = json.dumps(actual, indent=1, sort_keys=True, default=str) + "\n"
    if os.environ.get("DEVGRAPH_WRITE_SNAPSHOTS"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        return
    expected = json.loads(path.read_text(encoding="utf-8"))
    actual = json.loads(text)
    assert actual == expected, f"graph differs from snapshot {path.name}:\n" + "\n".join(snapshot_diff(expected, actual))


def snapshot_diff(expected: dict, actual: dict, limit: int = 20) -> list[str]:
    """The first differences between two `graph_snapshot`s, readable: counts,
    then rows only in one of them (each node and edge row is its identity
    plus its properties, so a changed property shows as a -/+ pair)."""
    lines = []
    for key in ("node_counts", "relationship_counts"):
        if expected.get(key) != actual.get(key):
            lines.append(f"{key}: expected {expected.get(key)}, got {actual.get(key)}")
    for key in ("nodes", "relationships"):
        want = {_key(r) for r in expected.get(key, [])}
        got = {_key(r) for r in actual.get(key, [])}
        lines += [f"- {key[:-1]} {row}" for row in sorted(want - got)[:limit]]
        lines += [f"+ {key[:-1]} {row}" for row in sorted(got - want)[:limit]]
    return lines[:limit * 2] or ["(no difference in counts or rows; key order or types differ)"]
