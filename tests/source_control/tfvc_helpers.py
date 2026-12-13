"""A TFVC workspace with the snapshot tree checked in as HISTORY, for live tests."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from pathlib import Path

import pytest

from devgraph.graph.engine import GraphEngine
from devgraph.indexer.dispatch import full_scan
from devgraph.registry.store import RepoRegistry
from tests.source_control.fake_tf import FakeChangeset, FakeTf
from tests.source_control.snapshot_helpers import HISTORY, apply_change, build_tree


def history_changesets(root: Path) -> list[FakeChangeset]:
    """HISTORY as changesets 1..n: the first adds every file of `build_tree`."""
    first = sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file() and "$tf" not in p.parts)
    out = []
    for number, (message, author, date, files) in enumerate(HISTORY, start=1):
        if files is None:
            items = [("add", path) for path in first]
        else:
            items = [("delete" if text is None else "edit", path) for path, text in sorted(files.items())]
        out.append(FakeChangeset(number, author, date.replace("+00:00", ""), message, items))
    return out


@dataclass
class Workspace:
    root: Path
    repo_id: str
    registry: RepoRegistry
    tf: FakeTf


def live_engine():
    engine = GraphEngine(uri="bolt://127.0.0.1:7687", user="neo4j", password="devgraph-local-dev")
    try:
        engine.verify_connectivity()
    except Exception as e:
        pytest.skip(f"Neo4j not available: {e}")
    engine.init_schema()
    return engine


def make_workspace(tmp_path: Path, monkeypatch, engine, name: str = "ws") -> Workspace:
    """A local workspace (`$tf` at its root) holding the snapshot tree at its
    newest version, registered and fully scanned, with a fake tf whose
    history is HISTORY."""
    root = tmp_path / name
    (root / "$tf").mkdir(parents=True)
    build_tree(root)
    changesets = history_changesets(root)
    contents = {(f"$/Demo/Main/{path}", 1): (root / path).read_bytes() for _, path in changesets[0].items}
    for number, (_, _, _, files) in enumerate(HISTORY[1:], start=2):
        apply_change(root, files)
        contents.update({(f"$/Demo/Main/{path}", number): text.encode() for path, text in files.items() if text})
    tf = FakeTf(changesets=changesets, contents=contents).install(monkeypatch)
    registry = RepoRegistry(tmp_path / f"{name}-registry.db")
    record = registry.add_repo(root, repo_id=f"_smoketest_tfvc_{name}_{uuid.uuid4().hex[:8]}")
    engine.upsert_repository(record.repo_id, "demo", str(root))
    full_scan(engine, record.repo_id, root)
    return Workspace(root, record.repo_id, registry, tf)
