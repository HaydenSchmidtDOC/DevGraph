"""Editing devgraph.tools.yaml never costs a reindex: no schema rescan, no catch-up. Stubs only."""

from pathlib import Path
from unittest.mock import MagicMock, patch

from devgraph.agent import schema_rescan, sync
from devgraph.agent.schema_rescan import SchemaRescanScheduler
from devgraph.agent.sync import RepoSync
from devgraph.config.project_schema import schema_file_hash
from devgraph.config.project_tools import TOOLS_FILENAME
from devgraph.indexer import dispatch
from devgraph.indexer.dispatch import CatchUp
from devgraph.registry.store import RepoRecord

SCHEMA = "version: 1\nnodes:\n  - type: File\n    key: [path]\n"
TOOLS = "version: 1\ntools:\n  - name: t\n    description: d\n    cypher: MATCH (n {repo_id: $repo_id}) RETURN n\n"


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_tools_file_change_never_schedules_rescan_or_index_batch(tmp_path, monkeypatch):
    root = tmp_path / "demo"
    root.mkdir()
    (root / "devgraph.schema.yaml").write_text(SCHEMA)
    tools = root / TOOLS_FILENAME
    tools.write_text(TOOLS)
    record = RepoRecord("demo", root, True, True, "2026-10-01T00:00:00+00:00", docs_path=None)
    registry = MagicMock()
    registry.list_repos.return_value = [record]
    registry.get.return_value = record
    engine = MagicMock()
    engine.index_format.return_value = dispatch.INDEX_FORMAT
    engine.repository_owner.return_value = (False, None)
    engine.read_applied_schema.return_value = {"hash": schema_file_hash(root)}  # graph built with this schema
    scans = []
    monkeypatch.setattr(schema_rescan, "full_scan", lambda *a, **k: scans.append(a) or 1)
    monkeypatch.setattr(schema_rescan, "index_outdated", lambda e, r: False)
    monkeypatch.setattr(schema_rescan, "scan_options_pending", lambda e, r, d, m: False)

    tools.write_text(TOOLS.replace("description: d", "description: changed"))
    assert dispatch.schema_pending(engine, "demo", root) is False
    clock = Clock()
    scheduler = SchemaRescanScheduler(engine, registry, clock=clock)
    for _ in range(3):
        assert scheduler.run_once() == []
        clock.now += 600  # past the quiet period
    assert scans == []

    # The watcher's batch for the save: no catch-up, no full scan, only the saved file itself.
    with patch.object(sync, "index_paths", return_value=1) as index, \
         patch.object(sync, "remove_paths", return_value=0) as remove, \
         patch.object(sync, "catch_up", return_value=CatchUp(0, 0, 0)) as catch:
        RepoSync(engine, registry, lambda e: None, lambda *a: None).on_changes("demo", {tools}, set())
    catch.assert_not_called()
    remove.assert_not_called()
    assert [Path(p) for p in index.call_args.args[3]] == [tools]
    assert scans == []
