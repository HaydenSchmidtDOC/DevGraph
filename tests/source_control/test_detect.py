"""Which source control a folder is under (issue #59)."""

import pytest

from devgraph.source_control import GIT, TFVC, detect, tfvc
from tests.source_control.fake_tf import FakeTf


@pytest.fixture
def no_tf(monkeypatch):
    monkeypatch.setattr(tfvc, "find_tf", lambda: None)


def test_detect_git_dir_is_git(tmp_path, no_tf):
    (tmp_path / ".git").mkdir()
    assert detect(tmp_path) == GIT


def test_detect_local_workspace_dollar_tf_at_root_is_tfvc(tmp_path, no_tf):
    (tmp_path / "$tf").mkdir()
    assert detect(tmp_path) == TFVC


def test_detect_dollar_tf_in_ancestor_is_tfvc(tmp_path, no_tf):
    (tmp_path / "$tf").mkdir()
    (tmp_path / "Main" / "src").mkdir(parents=True)
    assert detect(tmp_path / "Main" / "src") == TFVC


def test_detect_dot_tf_tee_layout_is_tfvc(tmp_path, no_tf):
    (tmp_path / ".tf").mkdir()
    assert detect(tmp_path) == TFVC


def test_detect_server_workspace_via_tf_info(tmp_path, monkeypatch):
    fake = FakeTf().install(monkeypatch)
    assert detect(tmp_path) == TFVC
    assert fake.calls == [["info", str(tmp_path)]]


def test_detect_tf_failing_is_not_a_workspace(tmp_path, monkeypatch):
    fake = FakeTf().install(monkeypatch)
    fake.fail = "Unable to determine the workspace."
    assert detect(tmp_path) is None


def test_detect_git_wins_when_both(tmp_path, monkeypatch):
    fake = FakeTf().install(monkeypatch)
    (tmp_path / ".git").mkdir()
    (tmp_path / "$tf").mkdir()
    assert detect(tmp_path) == GIT
    assert fake.calls == []


def test_detect_plain_folder_is_none(tmp_path, no_tf):
    assert detect(tmp_path) is None
