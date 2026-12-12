"""Watching a TFVC workspace (issue #59): its files like any repository's,
and its `$tf` folder for gets and check-ins, as `.git` is watched."""

import time
from pathlib import Path

import pytest

from devgraph.indexer.walk import indexable_paths
from devgraph.registry.store import RepoRegistry
from devgraph.source_control import tfvc
from devgraph.watcher.manager import WatcherManager


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(tfvc, "find_tf", lambda: None)
    root = tmp_path / "ws"
    (root / "$tf").mkdir(parents=True)
    (root / "$tf" / "pendingchanges.tf1").write_bytes(b"\0")
    (root / "$tf" / "localversion.tf1").write_bytes(b"\0")
    (root / "src").mkdir()
    registry = RepoRegistry(tmp_path / "r.db")
    record = registry.add_repo(root)
    yield root, record, registry
    registry.close()


def _watch(registry, on_git=None):
    changes, history = {}, []

    def on_changes(repo_id, paths, deleted):
        changes.setdefault(repo_id, set()).update(p.resolve() for p in paths)

    watcher = WatcherManager(registry, on_changes, on_git or (lambda repo_id: history.append(repo_id)))
    watcher.start()
    time.sleep(0.3)
    return watcher, changes, history


def test_file_edit_in_tfvc_workspace_batches(workspace):
    root, record, registry = workspace
    watcher, changes, _ = _watch(registry)
    try:
        target = root / "src" / "app.py"
        target.write_text("x = 1\n")
        time.sleep(1.2)
        assert target.resolve() in changes.get(record.repo_id, set())
    finally:
        watcher.stop()


def test_dollar_tf_localversion_change_fires_history_burst(workspace):
    root, record, registry = workspace
    watcher, changes, history = _watch(registry)
    try:
        history.clear()  # the start catch-up's sync
        (root / "$tf" / "localversion.tf1").write_bytes(b"\1\2")  # a tf get
        time.sleep(1.5)
        assert record.repo_id in history
        assert not any("$tf" in p.parts for p in changes.get(record.repo_id, set()))
    finally:
        watcher.stop()


def test_pendingchanges_change_ignored(workspace):
    root, record, registry = workspace
    watcher, _, history = _watch(registry)
    try:
        time.sleep(0.5)
        history.clear()
        (root / "$tf" / "pendingchanges.tf1").write_bytes(b"\1\2\3")  # an edit, not history
        time.sleep(1.5)
        assert record.repo_id not in history
    finally:
        watcher.stop()


def test_dollar_tf_not_watched_as_source(workspace):
    root, _, _ = workspace
    (root / "$tf" / "1").mkdir()
    (root / "$tf" / "1" / "baseline.py").write_text("x = 1\n")
    (root / ".tf").mkdir()
    (root / ".tf" / "other.py").write_text("y = 1\n")
    (root / "src" / "real.py").write_text("z = 1\n")
    found = {p.relative_to(root).as_posix() for p in indexable_paths(root)}
    assert found == {"src/real.py"}


def test_server_workspace_has_no_state_watch(tmp_path):
    assert tfvc.TfvcProvider().state_watch(tmp_path) is None
    (tmp_path / "$tf").mkdir()
    watch = tfvc.TfvcProvider().state_watch(tmp_path / "sub")
    assert watch.folders == ((tmp_path / "$tf", False),)
    assert watch.relevant(Path("localversion.tf1")) and not watch.relevant(Path("PendingChanges.tf1"))


@pytest.mark.parametrize("deleted", [False, True])
def test_tfignore_edit_triggers_rescan(tmp_path, deleted):
    """A .tfignore edit, like a .gitignore one, is followed by a catch-up."""
    from unittest.mock import MagicMock, patch

    from devgraph.agent import sync
    from devgraph.indexer import dispatch
    from devgraph.indexer.dispatch import CatchUp
    from devgraph.registry.store import RepoRecord

    registry, engine = MagicMock(), MagicMock()
    registry.get.return_value = RepoRecord("r", tmp_path, True, True, None, source_control="tfvc")
    engine.index_format.return_value = dispatch.INDEX_FORMAT
    engine.repository_owner.return_value = (False, None)
    repo_sync = sync.RepoSync(engine, registry, lambda event: None, lambda *a: None)
    tfignore = tmp_path / "src" / ".tfignore"
    changed, gone = (set(), {tfignore}) if deleted else ({tfignore}, set())
    with patch.object(sync, "index_paths", return_value=1), patch.object(sync, "remove_paths", return_value=1), \
         patch.object(sync, "catch_up", return_value=CatchUp(0, 0, 1)) as catch_up:
        repo_sync.on_changes("r", changed, gone)
    catch_up.assert_called_once()
