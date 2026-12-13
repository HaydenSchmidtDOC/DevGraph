"""TFVC Function/Class recency equals git blame's on the same history (issue #63).
Live Neo4j, fake tf."""

import logging

import pytest

from devgraph.indexer.git_history import extractor
from devgraph.registry.store import RepoRegistry
from devgraph.source_control import sync_history
from tests.source_control.blame_helpers import (
    BLAME_HISTORY, _write, entity_recency, make_blame_git, make_blame_workspace,
)
from tests.source_control.fake_tf import FakeChangeset
from tests.source_control.tfvc_helpers import live_engine


@pytest.fixture(scope="module")
def engine():
    engine = live_engine()
    yield engine
    engine.close()


@pytest.fixture
def setenv(monkeypatch):
    """Set a DEVGRAPH_ setting for this test (get_settings is cached)."""
    from devgraph.config.settings import get_settings

    def set_(name, value):
        monkeypatch.setenv(name, value)
        get_settings.cache_clear()

    yield set_
    get_settings.cache_clear()


@pytest.fixture
def registry(tmp_path):
    registry = RepoRegistry(tmp_path / "registry.db")
    yield registry
    registry.close()


@pytest.fixture
def cleanup(engine):
    ids = []
    yield ids
    for repo_id in ids:
        engine.delete_repository(repo_id)


def _views(ws):
    return [c for c in ws.tf.calls if c[0] == "view"]


@pytest.mark.parametrize("track_author", [False, True], ids=["author_off", "author_on"])
def test_function_class_recency_equals_git_copy(engine, registry, cleanup, tmp_path, monkeypatch, setenv,
                                                track_author):
    setenv("DEVGRAPH_GIT_RECENCY_TRACK_AUTHOR", "true" if track_author else "false")
    ws = make_blame_workspace(tmp_path, monkeypatch, engine, registry)
    git_id = make_blame_git(tmp_path, engine, registry)
    cleanup += [ws.repo_id, git_id]
    sync_history(engine, registry, ws.repo_id)
    sync_history(engine, registry, git_id)
    tfvc_rows, git_rows = entity_recency(engine, ws.repo_id), entity_recency(engine, git_id)
    assert tfvc_rows == git_rows
    assert all(row[5] for row in tfvc_rows)
    assert any(row[6] for row in tfvc_rows) is track_author
    modules = {r["name"]: r["l"] for r in engine.run_cypher(
        "MATCH (m:Module {repo_id: $r}) RETURN m.name AS name, m.last_modified_at AS l", {"r": ws.repo_id})}
    # Finer than the file: some entity is older than its Module's last change.
    assert any(row[5] < modules[row[2]] for row in tfvc_rows)


def _check_in(ws, git_root, number, files, date, author="Ben Example"):
    """One more change: checked in on the fake server and committed to the git copy."""
    from tests.source_control.snapshot_helpers import _git

    items = [("edit", path) for path in files]
    ws.tf.changesets.append(FakeChangeset(number, author, date, "More", items))
    for path, text in files.items():
        ws.tf.contents[(f"$/Demo/Main/{path}", number)] = text.encode()
    _write(ws.root, files)
    _write(git_root, files)
    _git(git_root, None, "add", "-A")
    _git(git_root, (author, date + "+00:00"), "commit", "-q", "-m", "More")


def test_fast_sync_recency_equals_git_copy(engine, registry, cleanup, tmp_path, monkeypatch):
    from devgraph.indexer.dispatch import index_paths

    ws = make_blame_workspace(tmp_path, monkeypatch, engine, registry)
    git_id = make_blame_git(tmp_path, engine, registry)
    cleanup += [ws.repo_id, git_id]
    sync_history(engine, registry, ws.repo_id)
    sync_history(engine, registry, git_id)
    calc = BLAME_HISTORY[3][3]["app/calc.py"].replace("return a + b", "return b + a")
    _check_in(ws, tmp_path / "git", 5, {"app/calc.py": calc}, "2024-05-06T08:00:00")
    for repo_id, root in ((ws.repo_id, ws.root), (git_id, tmp_path / "git")):
        index_paths(engine, repo_id, root, {root / "app" / "calc.py"})
    ws.tf.calls.clear()
    assert sync_history(engine, registry, ws.repo_id)["mode"] == "fast"
    sync_history(engine, registry, git_id)
    assert entity_recency(engine, ws.repo_id) == entity_recency(engine, git_id)
    assert {c[1] for c in _views(ws)} == {"$/Demo/Main/app/calc.py"}  # only the touched file


def test_reconcile_recency_equals_git_copy(engine, registry, cleanup, tmp_path, monkeypatch):
    ws = make_blame_workspace(tmp_path, monkeypatch, engine, registry)
    git_id = make_blame_git(tmp_path, engine, registry)
    cleanup += [ws.repo_id, git_id]
    sync_history(engine, registry, ws.repo_id)
    engine.run_cypher("MATCH (n {repo_id: $r}) WHERE n:Function OR n:Class SET n.last_modified_at = '2030-01-01'",
                      {"r": ws.repo_id})
    assert sync_history(engine, registry, ws.repo_id, force=True)["mode"] == "reconcile"
    sync_history(engine, registry, git_id)
    assert entity_recency(engine, ws.repo_id) == entity_recency(engine, git_id)


def test_per_file_version_cap(engine, registry, cleanup, tmp_path, monkeypatch, setenv):
    setenv("DEVGRAPH_TFVC_BLAME_MAX_VERSIONS", "2")
    ws = make_blame_workspace(tmp_path, monkeypatch, engine, registry)
    cleanup.append(ws.repo_id)
    sync_history(engine, registry, ws.repo_id)
    calc = [c for c in _views(ws) if c[1].endswith("/calc.py")]
    assert [c[2] for c in calc] == ["/version:C4", "/version:C3"]
    rows = {(r[1], r[3]): r[5] for r in entity_recency(engine, ws.repo_id)}
    # add() is from C1, but C3 is the oldest version read: an upper bound.
    assert rows[("add", "")] == BLAME_HISTORY[2][2]


def test_stop_mid_blame_then_resume_skips_done_files(engine, registry, cleanup, tmp_path, monkeypatch):
    monkeypatch.setattr(extractor, "YIELD_EVERY_S", 0)
    ws = make_blame_workspace(tmp_path, monkeypatch, engine, registry)
    cleanup.append(ws.repo_id)

    def between():
        # Stop once the first file (app/calc.py, 4 versions) is done.
        return len(_views(ws)) < 5

    assert sync_history(engine, registry, ws.repo_id, between_chunks=between)["mode"] == "stopped"
    first = len(_views(ws))
    assert engine.run_cypher("MATCH (m:Module {repo_id: $r, name: 'app/calc.py'}) RETURN m.tfvc_blame AS s",
                             {"r": ws.repo_id})[0]["s"] == "C4"
    ws.tf.calls.clear()
    assert sync_history(engine, registry, ws.repo_id)["mode"] == "initial"
    assert not any(c[1].endswith("/calc.py") for c in _views(ws))  # done before the stop
    assert any(c[1].endswith("/util.py") for c in _views(ws))


def test_blame_yields_between_reads(engine, registry, cleanup, tmp_path, monkeypatch):
    monkeypatch.setattr(extractor, "YIELD_EVERY_S", 0)
    ws = make_blame_workspace(tmp_path, monkeypatch, engine, registry)
    cleanup.append(ws.repo_id)
    offered = []

    def between():
        offered.append(len(_views(ws)))
        return True

    sync_history(engine, registry, ws.repo_id, between_chunks=between)
    views = len(_views(ws))
    assert views and all(n in offered for n in range(1, views + 1))  # offered after every tf view


def test_view_failure_skips_file_logs_once(engine, registry, cleanup, tmp_path, monkeypatch, caplog):
    ws = make_blame_workspace(tmp_path, monkeypatch, engine, registry)
    cleanup.append(ws.repo_id)
    ws.tf.contents = {k: v for k, v in ws.tf.contents.items() if not k[0].endswith("/calc.py")}
    with caplog.at_level(logging.WARNING):
        assert sync_history(engine, registry, ws.repo_id)["mode"] == "initial"
    lines = [r for r in caplog.records if "tf view failed" in r.getMessage()]
    assert len(lines) == 1 and "app/calc.py" in lines[0].getMessage()
    rows = entity_recency(engine, ws.repo_id)
    assert all(r[5] is None for r in rows if r[2] == "app/calc.py")
    assert all(r[5] for r in rows if r[2] == "app/util.py")


def test_blame_starts_afresh_at_rename(engine, registry, cleanup, tmp_path, monkeypatch):
    """A documented limit: a renamed file's lines date from its rename. The
    old path's changesets `MODIFIES` no Module (it is gone), and the history's
    items don't pair the old name with the new, so the walk can't go past it."""
    util = BLAME_HISTORY[2][3]["app/util.py"]
    history = (*BLAME_HISTORY, ("Rename util", "Ben Example", "2024-06-07T10:00:00+00:00",
                                {"app/util.py": None, "app/tools.py": util}))
    ws = make_blame_workspace(tmp_path, monkeypatch, engine, registry, history=history)
    cleanup.append(ws.repo_id)
    ws.tf.changesets[-1].items = [("rename", "app/tools.py"), ("delete, source rename", "app/util.py")]
    sync_history(engine, registry, ws.repo_id)
    rows = {r[1]: r[5] for r in entity_recency(engine, ws.repo_id) if r[2] == "app/tools.py"}
    assert rows == {"clamp": history[4][2], "wrap": history[4][2]}
    assert [c[2] for c in _views(ws) if c[1].endswith("/tools.py")] == ["/version:C5"]
