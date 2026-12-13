"""Git behind SourceControlProvider changes nothing: it delegates (issue #59)."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from devgraph import source_control
from devgraph.indexer.git_history import extractor
from devgraph.source_control import Change, provider_for, sync_history
from devgraph.source_control.git import GitProvider
from devgraph.source_control.tfvc import TfvcProvider
from devgraph.watcher.manager import _is_relevant_git_state_path
from tests.source_control.snapshot_helpers import HISTORY, build_git_repo


def test_provider_for_record():
    assert isinstance(provider_for(SimpleNamespace(source_control="git")), GitProvider)
    assert isinstance(provider_for(SimpleNamespace(source_control="tfvc")), TfvcProvider)
    assert isinstance(provider_for(None), GitProvider)  # unregistered: git raises its usual error
    assert isinstance(provider_for(MagicMock()), GitProvider)


@pytest.mark.parametrize("kwargs", [{}, {"force": True}, {"max_count": 7},
                                    {"on_initial": print, "between_chunks": bool}])
def test_git_sync_delegates_with_identical_args(monkeypatch, kwargs):
    calls = []
    monkeypatch.setattr(extractor, "sync_git_history", lambda *a, **k: calls.append((a, k)) or {"mode": "noop"})
    engine, registry = object(), MagicMock()
    registry.get.return_value = SimpleNamespace(source_control="git")
    assert sync_history(engine, registry, "r1", **kwargs) == {"mode": "noop"}
    assert calls == [((engine, registry, "r1"), kwargs)]


def test_every_history_call_site_goes_through_the_provider():
    root = Path(source_control.__file__).resolve().parents[1]
    for rel in ("agent/headless.py", "agent/tray.py", "cli/main.py"):
        text = (root / rel).read_text(encoding="utf-8")
        assert "sync_git_history(" not in text, rel
        assert "sync_history(" in text, rel


def test_git_state_watch_identical_paths_and_predicate(tmp_path):
    assert GitProvider().state_watch(tmp_path) is None
    (tmp_path / ".git").write_text("gitdir: elsewhere\n")  # a linked worktree: unwatched, as before
    assert GitProvider().state_watch(tmp_path) is None
    (tmp_path / ".git").unlink()
    (tmp_path / ".git" / "refs" / "heads").mkdir(parents=True)
    watch = GitProvider().state_watch(tmp_path)
    git = tmp_path / ".git"
    assert watch.folders == ((git, False), (git / "refs", False), (git / "refs" / "heads", True))
    for name in ("HEAD", "packed-refs", "index", "COMMIT_EDITMSG", "refs/heads/main", "FETCH_HEAD"):
        path = git / name
        assert watch.relevant(path) == _is_relevant_git_state_path(path), name


def test_git_iter_changes_lists_commits_oldest_first(tmp_path):
    build_git_repo(tmp_path)
    changes = list(GitProvider().iter_changes(tmp_path))
    assert [c.author for c in changes] == [author for _, author, _, _ in HISTORY]
    assert [c.timestamp for c in changes] == [date for _, _, date, _ in HISTORY]
    assert all(isinstance(c, Change) and len(c.change_id) == 40 for c in changes)
    assert changes[1].paths == ("app/store.py",)
    assert changes[2].paths == ("README.md",)
    assert list(GitProvider().iter_changes(tmp_path, since=changes[1].change_id)) == [changes[2]]
