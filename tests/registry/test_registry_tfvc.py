"""The registry records each repository's source control (issue #59)."""

import sqlite3

import pytest

from devgraph.registry.store import RepoRegistry
from devgraph.source_control import tfvc


@pytest.fixture(autouse=True)
def no_tf(monkeypatch):
    monkeypatch.setattr(tfvc, "find_tf", lambda: None)


def test_add_repo_tfvc_records_source_control(tmp_path):
    (tmp_path / "ws" / "$tf").mkdir(parents=True)
    registry = RepoRegistry(tmp_path / "r.db")
    try:
        record = registry.add_repo(tmp_path / "ws")
        assert record.source_control == "tfvc"
        assert registry.get(record.repo_id).source_control == "tfvc"
    finally:
        registry.close()


def test_add_repo_git_defaults_git(tmp_path):
    (tmp_path / "g" / ".git").mkdir(parents=True)
    registry = RepoRegistry(tmp_path / "r.db")
    try:
        record = registry.add_repo(tmp_path / "g")
        assert record.source_control == "git"
        assert registry.list_repos()[0].source_control == "git"
    finally:
        registry.close()


def test_add_plain_folder_rejected_message_contains_not_a_git_repository(tmp_path):
    (tmp_path / "plain").mkdir()
    registry = RepoRegistry(tmp_path / "r.db")
    try:
        with pytest.raises(ValueError, match="not a git repository or TFVC workspace"):
            registry.add_repo(tmp_path / "plain")
    finally:
        registry.close()


def test_old_db_migrates_source_control_default_git(tmp_path):
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE repos (repo_id TEXT PRIMARY KEY, path TEXT NOT NULL UNIQUE, "
                 "active INTEGER NOT NULL DEFAULT 1, watch_enabled INTEGER NOT NULL DEFAULT 1, last_indexed TEXT)")
    conn.execute("INSERT INTO repos (repo_id, path) VALUES ('old', ?)", (str(tmp_path),))
    conn.commit()
    conn.close()
    registry = RepoRegistry(db)
    try:
        assert registry.get("old").source_control == "git"
    finally:
        registry.close()
