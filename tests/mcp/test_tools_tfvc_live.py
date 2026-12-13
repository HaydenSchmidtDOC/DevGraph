"""The built-in MCP tools on a TFVC workspace answer as on a git repository
of the same tree, with changesets for commits (issue #59). Live Neo4j, fake tf."""

import json
import uuid

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from devgraph.indexer.dispatch import full_scan
from devgraph.mcp import tools
from devgraph.mcp.tool_plane import resolve_session_repo
from devgraph.registry.store import RepoRegistry
from devgraph.source_control import sync_history
from tests.source_control.fake_tf import FakeChangeset
from tests.source_control.snapshot_helpers import build_git_repo
from tests.source_control.tfvc_helpers import live_engine, make_workspace


@pytest.fixture(scope="module")
def engine():
    engine = live_engine()
    yield engine
    engine.close()


@pytest.fixture
def pair(tmp_path, monkeypatch, engine):
    """The same tree as a TFVC workspace (work items on) and as a git repository, both indexed with history."""
    ws = make_workspace(tmp_path, monkeypatch, engine)
    ws.registry.set_issue_source_enabled(ws.repo_id, True)
    ws.tf.changesets[1].work_items = [("4711", "Store must not alias its input")]
    sync_history(engine, ws.registry, ws.repo_id)
    git_root = tmp_path / "git"
    git_root.mkdir()
    build_git_repo(git_root)
    git_id = ws.registry.add_repo(git_root, repo_id=f"_smoketest_tfvc_gitcopy_{uuid.uuid4().hex[:8]}").repo_id
    engine.upsert_repository(git_id, "demo", str(git_root))
    full_scan(engine, git_id, git_root)
    sync_history(engine, ws.registry, git_id)
    yield ws, git_id
    for repo_id in (ws.repo_id, git_id):
        engine.delete_repository(repo_id)
    ws.registry.close()


def _same(result, ws_id, git_id):
    """`result` with repository ids masked and lists in a stable order."""
    plain = json.loads(json.dumps(result, sort_keys=True, default=str).replace(ws_id, "<repo>").replace(git_id, "<repo>"))
    return _normal(plain)


def _normal(value):
    if isinstance(value, dict):
        return {k: _normal(v) for k, v in value.items()}
    if isinstance(value, list):
        return sorted((_normal(v) for v in value), key=lambda v: json.dumps(v, sort_keys=True))
    return value


def test_blame_component_lists_changesets(engine, pair):
    ws, _ = pair
    result = tools.blame_component(engine, ws.repo_id, "app/store.py")
    assert [r["sha"] for r in result["results"]] == ["C2", "C1"]
    assert result["results"][0]["author"] == "Ben Example"
    assert result["results"][0]["message"] == "Store returns a copy"


def test_list_recent_changes_module_level(engine, pair):
    ws, git_id = pair
    tfvc_rows = tools.list_recent_changes(engine, ws.repo_id, within_commits=2, entity_type="Module")
    git_rows = tools.list_recent_changes(engine, git_id, within_commits=2, entity_type="Module")
    assert _same(tfvc_rows, ws.repo_id, git_id) == _same(git_rows, ws.repo_id, git_id)
    assert any(r.get("name") == "app/store.py" for r in tfvc_rows["results"])


@pytest.mark.parametrize("entity_type", ["Function", "Class"])
def test_list_recent_changes_function_class_match_git_copy(engine, pair, entity_type):
    """Function/Class recency is rebuilt from tf view versions (#63), as git blame gives it."""
    ws, git_id = pair
    tfvc_rows = tools.list_recent_changes(engine, ws.repo_id, within_commits=3, entity_type=entity_type)
    git_rows = tools.list_recent_changes(engine, git_id, within_commits=3, entity_type=entity_type)
    assert tfvc_rows["results"]
    assert _same(tfvc_rows, ws.repo_id, git_id) == _same(git_rows, ws.repo_id, git_id)


def test_modified_within_commits_function_matches_git_copy(engine, pair):
    ws, git_id = pair
    for within in (1, 2, 3):
        tfvc_found = tools.search_component(engine, ws.repo_id, "save", modified_within_commits=within)
        git_found = tools.search_component(engine, git_id, "save", modified_within_commits=within)
        assert _same(tfvc_found, ws.repo_id, git_id) == _same(git_found, ws.repo_id, git_id)
    assert any(r["name"] == "save" for r in tools.search_component(
        engine, ws.repo_id, "save", modified_within_commits=2)["results"])


def test_tfvc_blame_stamp_not_in_tool_outputs(engine, pair):
    """The Module's resume stamp (`tfvc_blame`) is bookkeeping, never shown by a tool."""
    ws, _ = pair
    assert engine.run_cypher("MATCH (m:Module {repo_id: $r}) WHERE m.tfvc_blame IS NOT NULL RETURN count(m) AS n",
                             {"r": ws.repo_id})[0]["n"] > 0
    outputs = [
        tools.describe_node(engine, ws.repo_id, "app/store.py"),
        tools.search_component(engine, ws.repo_id, "store"),
        tools.search_component(engine, ws.repo_id, "store", modified_within_commits=3),
        tools.list_recent_changes(engine, ws.repo_id, within_commits=3, entity_type="Module"),
        tools.list_recent_changes(engine, ws.repo_id, within_commits=3, entity_type="Function"),
    ]
    assert "tfvc_blame" not in json.dumps(outputs, default=str)


def test_modified_within_commits_counts_changesets(engine, pair):
    ws, git_id = pair
    found = tools.search_component(engine, ws.repo_id, "store", modified_within_commits=2)
    assert [r["name"] for r in found["results"]] == [r["name"] for r in tools.search_component(
        engine, git_id, "store", modified_within_commits=2)["results"]]


def test_issue_history_for_returns_work_items(engine, pair):
    ws, _ = pair
    result = tools.issue_history_for(engine, ws.repo_id, "app/store.py", registry=ws.registry)
    assert result["results"] == [{"number": "4711", "title": "Store must not alias its input", "state": None,
                                  "url": None}]


def test_find_related_prs_empty(engine, pair):
    ws, _ = pair
    ws.registry.set_pr_source_enabled(ws.repo_id, True)
    assert tools.find_related_prs(engine, ws.repo_id, "app/store.py", registry=ws.registry)["count"] == 0


@pytest.mark.parametrize("call", [
    lambda e, r: tools.find_callers(e, r, "save"),
    lambda e, r: tools.impact_analysis(e, r, "save"),
    lambda e, r: tools.get_service_dependencies(e, r, "api"),
    lambda e, r: tools.find_dependency_cycles(e, r),
    lambda e, r: tools.describe_node(e, r, "Service"),
    lambda e, r: tools.search_component(e, r, "user"),
    lambda e, r: tools.find_related_files(e, r, "web/src/App.tsx"),
    lambda e, r: tools.summarise_repository(e, r),
], ids=["find_callers", "impact_analysis", "get_service_dependencies", "find_dependency_cycles", "describe_node",
        "search_component", "find_related_files", "summarise_repository"])
def test_dependency_and_impact_tools_match_git_copy(engine, pair, call):
    ws, git_id = pair

    def answer(repo_id):
        try:
            return call(engine, repo_id)
        except ToolError as exc:
            return {"error": str(exc)}

    assert _same(answer(ws.repo_id), ws.repo_id, git_id) == _same(answer(git_id), ws.repo_id, git_id)


def test_trace_request_flow_matches_git_copy(engine, pair):
    ws, git_id = pair
    outcomes = []
    for repo_id in (ws.repo_id, git_id):
        try:
            outcomes.append(_same(tools.trace_request_flow(engine, repo_id, "GET /users"), ws.repo_id, git_id))
        except ToolError as exc:
            outcomes.append(str(exc).replace(repo_id, "<repo>"))
    assert outcomes[0] == outcomes[1]


def test_compare_branches_tfvc_versionspecs(engine, pair):
    ws, _ = pair
    result = tools.compare_branches(engine, ws.registry, ws.repo_id, "C1", "C3")
    assert (result["base"]["commit"], result["head"]["commit"], result["merge_base"]) == ("C1", "C3", "C1")
    files = {f["path"]: f for f in result["files"]["results"]}
    assert files["app/store.py"]["status"] == "modified"
    assert [s["name"] for s in files["app/store.py"]["symbols"]["changed"]] == ["save"]
    assert any(c["caller"] == "handle" for c in result["impacted_callers"]["results"])
    view = [c for c in ws.tf.calls if c[0] == "view"]
    assert view and all("/noprompt" in c for c in view)


def test_compare_branches_tfvc_rejects_bad_refs(engine, pair):
    ws, _ = pair
    with pytest.raises(ToolError, match="outside team project"):
        tools.compare_branches(engine, ws.registry, ws.repo_id, "$/Other/Main", "$/Demo/Dev")
    with pytest.raises(ToolError, match="not a TFVC branch folder"):
        tools.compare_branches(engine, ws.registry, ws.repo_id, "$/Demo/../Main", "$/Demo/Dev")
    with pytest.raises(ToolError, match="not a TFVC version"):
        tools.compare_branches(engine, ws.registry, ws.repo_id, "main", "C3")


def _branch_dev(ws):
    """$/Demo/Dev: Main's files branched at C4, with save() changed and a new module."""
    main = {item[len("$/Demo/Main/"):]: data for (item, _), data in sorted(ws.tf.contents.items())}
    dev = {**main, "app/store.py": b"def save(item):\n    return [item]\n",
           "app/extra.py": b"from app.store import save\n\n\ndef twice(x):\n    return save(save(x))\n"}
    ws.tf.contents.update({(f"$/Demo/Dev/{path}", 4): data for path, data in dev.items()})
    ws.tf.changesets.append(FakeChangeset(4, "Ben Example", "2024-04-05T10:00:00", "Dev",
                                          [("branch", f"$/Demo/Dev/{path}") for path in dev]))


def test_compare_branches_tfvc_branch_folders(engine, pair):
    ws, _ = pair
    _branch_dev(ws)
    result = tools.compare_branches(engine, ws.registry, ws.repo_id, "$/Demo/Main", "$/Demo/Dev")
    assert (result["base"]["commit"], result["head"]["commit"], result["merge_base"]) == ("C3", "C4", "C3")
    files = {f["path"]: f for f in result["files"]["results"]}
    assert {p: f["status"] for p, f in files.items()} == {"app/store.py": "modified", "app/extra.py": "added"}
    assert [s["name"] for s in files["app/store.py"]["symbols"]["changed"]] == ["save"]
    assert any(c["caller"] == "handle" for c in result["impacted_callers"]["results"])
    assert any("two-point diff" in n for n in result["notices"])


def test_compare_branches_tfvc_folder_with_version_suffix(engine, pair):
    ws, _ = pair
    _branch_dev(ws)
    result = tools.compare_branches(engine, ws.registry, ws.repo_id, "$/Demo/Main;C1", "$/Demo/Dev;C4")
    assert (result["base"]["commit"], result["head"]["commit"]) == ("C1", "C4")
    assert "README.md" in {f["path"] for f in result["files"]["results"]}


def test_compare_branches_tfvc_mixed_version_and_folder(engine, pair):
    ws, _ = pair
    _branch_dev(ws)
    result = tools.compare_branches(engine, ws.registry, ws.repo_id, "C3", "$/Demo/Dev")
    assert (result["base"]["commit"], result["head"]["commit"]) == ("C3", "C4")
    assert {f["path"] for f in result["files"]["results"]} == {"app/store.py", "app/extra.py"}


def test_impact_analysis_for_diff_tfvc_branch_folders(engine, pair):
    ws, _ = pair
    _branch_dev(ws)
    result = tools.impact_analysis_for_diff(engine, ws.registry, ws.repo_id, "$/Demo/Main", "$/Demo/Dev")
    assert "handle" in json.dumps(result)
    assert any("two-point diff" in n for n in result["notices"])


def test_compare_branches_tfvc_unreadable_version_names_tf(engine, pair):
    """A failed `tf view` is reported as such, not as a missing git object."""
    ws, _ = pair
    ws.tf.contents = {}
    with pytest.raises(ToolError, match="tf could not read"):
        tools.compare_branches(engine, ws.registry, ws.repo_id, "C1", "C3")


def test_impact_analysis_for_diff_tfvc(engine, pair):
    ws, _ = pair
    result = tools.impact_analysis_for_diff(engine, ws.registry, ws.repo_id, "C1", "T")
    assert "app/store.py" in json.dumps(result)
    assert "handle" in json.dumps(result)


def test_session_resolves_tfvc_repo_from_cwd(pair):
    ws, _ = pair
    record, source = resolve_session_repo(ws.registry, {}, ws.root / "app")
    assert (record.repo_id, source) == (ws.repo_id, "cwd")


def test_tfvc_and_git_repos_isolated(engine, pair):
    ws, git_id = pair
    for repo_id, other in ((ws.repo_id, git_id), (git_id, ws.repo_id)):
        text = json.dumps([tools.find_callers(engine, repo_id, "save"), tools.blame_component(engine, repo_id, "app/store.py"),
                           tools.search_component(engine, repo_id, "store")], default=str)
        assert other not in text
    git_shas = [r["sha"] for r in tools.blame_component(engine, git_id, "app/store.py")["results"]]
    assert all(len(sha) == 40 for sha in git_shas)
