"""scripts/tfvc_smoke.py (issue #62) run against a fake tf, so its steps are
known to work before a user runs it against a real server. Live Neo4j."""

import importlib.util
from pathlib import Path

import pytest
from typer.testing import CliRunner

from devgraph.cli.main import app
from tests.source_control.fake_tf import FakeChangeset, FakeTf
from tests.source_control.snapshot_helpers import HISTORY, apply_change, build_tree
from tests.source_control.tfvc_helpers import history_changesets, live_engine

_SPEC = importlib.util.spec_from_file_location(
    "tfvc_smoke", Path(__file__).resolve().parents[2] / "scripts" / "tfvc_smoke.py")
smoke = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(smoke)


@pytest.fixture
def engine():
    engine = live_engine()
    yield engine
    engine.close()


@pytest.fixture
def workspace(tmp_path, monkeypatch, engine):
    """A local workspace with HISTORY on a fake server, one work item on C2, Main and Dev folders."""
    root = tmp_path / "ws"
    (root / "$tf").mkdir(parents=True)
    build_tree(root)
    changesets = history_changesets(root)
    contents = {(f"$/Demo/Main/{path}", 1): (root / path).read_bytes() for _, path in changesets[0].items}
    for number, (_, _, _, files) in enumerate(HISTORY[1:], start=2):
        apply_change(root, files)
        contents.update({(f"$/Demo/Main/{p}", number): t.encode() for p, t in files.items() if t})
    changesets[1].work_items = [("4711", "Store must not alias its input")]
    dev = {item.replace("/Main/", "/Dev/"): data for (item, _), data in sorted(contents.items())}
    dev["$/Demo/Dev/app/store.py"] = b"def save(item):\n    return [item]\n"
    contents.update({(item, 4): data for item, data in dev.items()})
    changesets.append(FakeChangeset(4, "Ben Example", "2024-04-05T10:00:00", "Branch Dev",
                                    [("branch", item) for item in dev]))
    tf = FakeTf(changesets=changesets, contents=contents).install(monkeypatch)
    yield root, tf
    for row in engine.run_cypher("MATCH (r:Repository) WHERE r.path = $p RETURN r.repo_id AS id", {"p": str(root)}):
        engine.delete_repository(row["id"])


def _in_process(args):
    result = CliRunner().invoke(app, args)
    return result.exit_code, result.output


def _repos(engine, root):
    return engine.run_cypher("MATCH (r:Repository) WHERE r.path = $p RETURN count(r) AS n", {"p": str(root)})[0]["n"]


def test_smoke_script_against_fake_tf(workspace, engine, capsys):
    root, _ = workspace
    code = smoke.main(["--workspace", str(root), "--base-ref", "$/Demo/Main", "--head-ref", "$/Demo/Dev"],
                      cli=_in_process)
    out = capsys.readouterr().out
    assert code == 0, out
    for step in ("tf.exe found", "register --full", "work items", "Function/Class recency", "blame_component",
                 "list_recent_changes Function", "issue_history_for", "find_callers",
                 "compare_branches $/Demo/Main $/Demo/Dev", "impact_analysis_for_diff C1 T", "remove"):
        assert f"PASS {step}" in out, step
    assert "\nFAIL " not in out and '"FAIL": 0' in out
    assert "Store must not alias" in out
    assert _repos(engine, root) == 0  # removed again


def test_smoke_script_reports_fail_nonzero(workspace, capsys):
    root, tf = workspace
    tf.fail = "TF400324: Team Foundation services are not available from server https://tfs.example/tfs."
    assert smoke.main(["--workspace", str(root)], cli=_in_process) == 1
    out = capsys.readouterr().out
    assert "FAIL tf info names a server path" in out
    assert "FAIL changesets as Commit nodes" in out  # the scan registers; history needs the server


def test_smoke_script_leaves_the_registry_setting_alone(workspace, monkeypatch):
    import os

    root, tf = workspace
    tf.fail = "down"
    before = os.environ.get("DEVGRAPH_REGISTRY_DB_PATH")
    smoke.main(["--workspace", str(root)], cli=_in_process)
    assert os.environ.get("DEVGRAPH_REGISTRY_DB_PATH") == before


def test_smoke_help():
    with pytest.raises(SystemExit) as exc:
        smoke.main(["--help"])
    assert exc.value.code == 0
