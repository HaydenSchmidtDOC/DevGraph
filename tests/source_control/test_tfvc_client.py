"""How tf.exe is found and run (issue #59)."""

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from devgraph.source_control import tfvc
from tests.source_control.fake_tf import FakeChangeset, FakeTf


def _completed(code=0, out=b"", err=b""):
    return SimpleNamespace(returncode=code, stdout=out, stderr=err)


def test_args_list_noprompt_no_shell_timeout_stdin_closed(monkeypatch, tmp_path):
    seen = {}

    def run(cmd, **kwargs):
        seen.update(cmd=cmd, **kwargs)
        return _completed(out=b"ok")

    monkeypatch.setattr(tfvc, "find_tf", lambda: ["C:/tools/tf.exe"])
    monkeypatch.setattr(tfvc.subprocess, "run", run)
    assert tfvc.run_tf(["history", str(tmp_path), "/noprompt"], tmp_path, 12) == b"ok"
    assert seen["cmd"] == ["C:/tools/tf.exe", "history", str(tmp_path), "/noprompt"]
    assert seen["cwd"] == str(tmp_path)
    assert seen["timeout"] == 12
    assert seen["stdin"] is subprocess.DEVNULL
    assert "shell" not in seen


def test_every_history_read_passes_noprompt(monkeypatch, tmp_path):
    fake = FakeTf(changesets=[FakeChangeset(1, "Ana", "2024-01-02T10:00:00", "x", [("add", "a.py")])])
    fake.install(monkeypatch)
    tfvc.latest_changeset(tmp_path)
    tfvc.read_history(tmp_path, None, 1)
    tfvc.work_items(tmp_path, 1)
    assert all("/noprompt" in call for call in fake.calls)


def test_tf_missing_clear_error(monkeypatch, tmp_path):
    monkeypatch.setattr(tfvc, "find_tf", lambda: None)
    with pytest.raises(tfvc.TfError, match="tf.exe not found.*DEVGRAPH_TF_PATH"):
        tfvc.run_tf(["info", "."], tmp_path)


def test_nonzero_exit_raises_first_stderr_line(monkeypatch, tmp_path):
    monkeypatch.setattr(tfvc, "find_tf", lambda: ["tf"])
    monkeypatch.setattr(tfvc.subprocess, "run", lambda cmd, **kw: _completed(
        100, err=b"Unable to determine the workspace. You may be able to correct this.\r\nmore\r\n"))
    with pytest.raises(tfvc.TfError, match=r"^tf history failed: Unable to determine the workspace\. You may"):
        tfvc.run_tf(["history", "."], tmp_path)


def test_partial_success_exit_1_is_success(monkeypatch, tmp_path):
    monkeypatch.setattr(tfvc, "find_tf", lambda: ["tf"])
    monkeypatch.setattr(tfvc.subprocess, "run", lambda cmd, **kw: _completed(1, out=b"partial"))
    assert tfvc.run_tf(["history", "."], tmp_path) == b"partial"


def test_timeout_is_a_tf_error(monkeypatch, tmp_path):
    monkeypatch.setattr(tfvc, "find_tf", lambda: ["tf"])

    def run(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, kw["timeout"])

    monkeypatch.setattr(tfvc.subprocess, "run", run)
    with pytest.raises(tfvc.TfError, match="timed out"):
        tfvc.run_tf(["history", "."], tmp_path, 5)


def test_tf_path_setting_and_vswhere_discovery(monkeypatch, tmp_path):
    from devgraph.config.settings import get_settings

    monkeypatch.setenv("DEVGRAPH_TF_PATH", str(tmp_path / "custom" / "tf.exe"))
    get_settings.cache_clear()
    try:
        assert tfvc.find_tf() == [str(tmp_path / "custom" / "tf.exe")]
    finally:
        monkeypatch.delenv("DEVGRAPH_TF_PATH")
        get_settings.cache_clear()
    monkeypatch.setattr(tfvc.shutil, "which", lambda name: None)
    monkeypatch.setattr(tfvc.sys, "platform", "win32")
    vswhere = tmp_path / "Microsoft Visual Studio" / "Installer" / "vswhere.exe"
    vswhere.parent.mkdir(parents=True)
    vswhere.write_bytes(b"")
    monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path))
    found = r"C:\VS\Common7\IDE\CommonExtensions\Microsoft\TeamFoundation\Team Explorer\TF.exe"
    calls = []
    monkeypatch.setattr(tfvc.subprocess, "run", lambda cmd, **kw: calls.append(cmd) or SimpleNamespace(
        returncode=0, stdout=found + "\r\n", stderr=""))
    assert tfvc.find_tf() == [found]
    assert calls[0][0] == str(vswhere) and calls[0][-2:] == ["-find", tfvc._VSWHERE_FIND]


def test_tf_never_runs_outside_registered_root(monkeypatch, tmp_path):
    """Every tf command runs in the registered folder and names only it (or
    server items under it): no path from anywhere else reaches tf."""
    fake = FakeTf(changesets=[
        FakeChangeset(1, "Ana", "2024-01-02T10:00:00", "x", [("add", "a.py"), ("add", "$/Other/b.py")]),
    ]).install(monkeypatch)
    cwds = []
    original = fake.run

    def run(args, cwd, timeout=60):
        cwds.append(Path(cwd))
        return original(args, cwd, timeout)

    monkeypatch.setattr(tfvc, "run_tf", run)
    changes = list(tfvc.TfvcProvider().iter_changes(tmp_path))
    assert set(cwds) == {tmp_path}
    paths = [arg for call in fake.calls for arg in call[1:2] if not arg.startswith("/")]
    assert all(arg == str(tmp_path) for arg in paths)
    assert changes[0].paths == ("a.py",)  # the item outside the folder's server path is dropped
