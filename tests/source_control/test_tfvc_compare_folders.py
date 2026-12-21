"""TFVC branch folders in compare_branches / impact_analysis_for_diff (issue #64). Fake tf, no Neo4j."""

from pathlib import Path

import pytest

from devgraph.indexer.git_history.compare import CompareError
from devgraph.source_control import tfvc
from tests.source_control.fake_tf import FakeChangeset, FakeTf

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "tfvc"

_MAIN = {"app/store.py": b"def save(item):\n    return item\n", "README.md": b"# Demo\n",
         "legacy.py": b"def old():\n    return 1\n"}
_DEV = {"app/store.py": b"def save(item):\n    return dict(item)\n", "README.md": b"# Demo\n",
        "app/extra.py": b"def twice(x):\n    return x * 2\n", "newpkg/__init__.py": b"",
        "newpkg/sub/leaf.py": b"def leaf():\n    return 0\n"}


@pytest.fixture
def tf(monkeypatch):
    """Main at C1; Dev branched at C2 with its own edits at C3."""
    contents = {(f"$/Demo/Main/{p}", 1): data for p, data in _MAIN.items()}
    contents.update({(f"$/Demo/Dev/{p}", 2): _MAIN[p] for p in _MAIN if p != "legacy.py"})
    contents.update({(f"$/Demo/Dev/{p}", 3): data for p, data in _DEV.items()})
    changesets = [
        FakeChangeset(1, "Ana Example", "2024-01-02T10:00:00", "Main", [("add", p) for p in _MAIN]),
        FakeChangeset(2, "Ana Example", "2024-01-03T10:00:00", "Branch Dev",
                      [("branch", f"$/Demo/Dev/{p}") for p in _MAIN if p != "legacy.py"]),
        FakeChangeset(3, "Ben Example", "2024-01-04T10:00:00", "Dev work",
                      [("edit", f"$/Demo/Dev/{p}") for p in _DEV]),
    ]
    return FakeTf(changesets=changesets, contents=contents).install(monkeypatch)


def _compare(root, base, head, **kwargs):
    with tfvc.open_tfvc_comparison(root, "demo", base, head, **kwargs) as comparison:
        return comparison, {c.path: c for c in comparison.changes}


def test_parse_diff_brief_fixture():
    text = (FIXTURES / "diff_brief_inferred.txt").read_text()
    assert tfvc.parse_diff_brief(text, "$/Demo/Main", "$/Demo/Dev") == [
        ("legacy.py", "file", "removed"), ("newpkg", "folder", "added"), ("app/extra.py", "file", "added"),
        ("app/store.py", "file", "modified"), ("README.md", "file", "modified"),
    ]


def test_parse_dir_fixture():
    assert tfvc.parse_dir((FIXTURES / "dir_recursive_inferred.txt").read_text()) == [
        "$/Demo/Dev/newpkg/__init__.py", "$/Demo/Dev/newpkg/mod.py", "$/Demo/Dev/newpkg/sub/leaf.py"]


@pytest.mark.parametrize("line", ["Comparing two folders", "x.py : [file found only in: $/Other/Dev]",
                                  "$/Other/x.py: files differ"])
def test_unknown_diff_line_raises(line):
    with pytest.raises(tfvc.TfError):
        tfvc.parse_diff_brief(line + "\n", "$/Demo/Main", "$/Demo/Dev")


@pytest.mark.parametrize("fixture", ["diff_brief_tf16_issue62.txt", "diff_brief_tf17_issue62.txt"])
def test_parse_diff_brief_real_server_layout(monkeypatch, fixture):
    """Issue #62: tf.exe 16.171 names the folders with their `;C<changeset>`
    (the first issue #62 report: "folder found only under: $/<Project>/<Repo>/Main;C74570"),
    and 17.14 writes UTF-8 after a byte order mark."""
    monkeypatch.setattr(tfvc, "_encoding", lambda: "cp1252")  # Windows' ANSI code page, English/German
    text = tfvc.decode_output((FIXTURES / fixture).read_bytes()).replace("\r\n", "\n")
    assert tfvc.parse_diff_brief(text, "$/Demo/Main", "$/Demo/Dev") == [
        ("Documentation", "folder", "removed"), ("tools/Größe.txt", "file", "added"),
        ("app/store.cs", "file", "modified"),
    ]


@pytest.mark.parametrize("fixture", ["diff_brief_tf16_sections.txt", "diff_brief_tf17_sections.txt"])
def test_parse_diff_brief_sections_and_local_paths(monkeypatch, fixture):
    """Issue #62 lab rerun: real tf.exe (16.171 and 17.14 alike) prints a section per
    subfolder present on both sides, names a one-sided item relative to its section's
    folder (`staffel.py : [file found only in: $/P/Dev/py/billing;C21]`), and names a
    changed file by its local path in the workspace (`C:\\...\\Dev\\py\\billing\\tax.py: files differ`)."""
    monkeypatch.setattr(tfvc, "_encoding", lambda: "cp1252")
    text = tfvc.decode_output((FIXTURES / fixture).read_bytes()).replace("\r\n", "\n")
    assert tfvc.parse_diff_brief(text, "$/Demo/Main", "$/Demo/Dev") == [
        ("Documentation", "folder", "removed"), ("app/export", "folder", "added"), ("src/Legacy.cs", "file", "removed"),
        ("app/billing/Größe.txt", "file", "added"), ("app/billing/invoice.py", "file", "modified"),
        ("app/billing/tax.py", "file", "modified"),
    ]


def test_parse_diff_brief_one_sided_item_outside_comparison_raises():
    text = ("Diff folder   : $/Demo/Main;C2\nagainst folder: $/Demo/Dev;C2\n"
            "x.py : [file found only in: $/Other/Dev/app;C2]\n")
    with pytest.raises(tfvc.TfError):
        tfvc.parse_diff_brief(text, "$/Demo/Main", "$/Demo/Dev")


@pytest.mark.parametrize("paths", ["relative", "full"])
@pytest.mark.parametrize("versions, bom, layout", [
    (False, False, "flat"), (True, False, "flat"), (True, True, "flat"), (True, False, "sections"),
    (True, True, "sections"),
], ids=["inferred", "tf16-versions", "tf17-bom", "tf16-real-sections", "tf17-real-sections"])
def test_folder_refs_statuses_and_views(tf, tmp_path, paths, versions, bom, layout):
    tf.diff_paths, tf.diff_versions, tf.diff_bom, tf.diff_layout = paths, versions, bom, layout
    comparison, changes = _compare(tmp_path, "$/Demo/Main", "$/Demo/Dev")
    assert {p: c.status for p, c in changes.items()} == {
        "app/store.py": "modified", "app/extra.py": "added", "legacy.py": "removed",
        "newpkg/__init__.py": "added", "newpkg/sub/leaf.py": "added"}
    assert (comparison.base_commit.hexsha, comparison.head_commit.hexsha) == ("C1", "C3")
    store = changes["app/store.py"]
    assert store.base_blob.data_stream.read() == _MAIN["app/store.py"]
    assert store.head_blob.data_stream.read() == _DEV["app/store.py"]
    views = [c for c in tf.calls if c[0] == "view"]
    assert ["view", "$/Demo/Main/app/store.py", "/version:C1"] == views[0][:3]
    assert ["view", "$/Demo/Dev/app/store.py", "/version:C3"] == views[1][:3]


def test_folder_only_on_one_side_lists_files_via_dir(tf, tmp_path):
    _compare(tmp_path, "$/Demo/Main", "$/Demo/Dev")
    assert [c for c in tf.calls if c[0] == "dir"] == [["dir", "$/Demo/Dev/newpkg;C3", "/recursive", "/noprompt"]]


def test_branch_folder_compare_notice_two_point(tf, tmp_path):
    comparison, _ = _compare(tmp_path, "$/Demo/Main", "$/Demo/Dev")
    assert comparison.merge_base.hexsha == comparison.base_commit.hexsha == "C1"
    assert len(comparison.notices) == 1 and "two-point diff" in comparison.notices[0]


def test_version_refs_have_no_notice(tf, tmp_path):
    comparison, _ = _compare(tmp_path, "C1", "C3")
    assert comparison.notices == []


def test_folder_with_version_suffix_and_mixed_refs(tf, tmp_path):
    comparison, changes = _compare(tmp_path, "C1", "$/Demo/Dev;C2")
    assert (comparison.base_commit.hexsha, comparison.head_commit.hexsha) == ("C1", "C2")
    assert {p: c.status for p, c in changes.items()} == {"legacy.py": "removed"}
    diff = next(c for c in tf.calls if c[0] == "diff")
    assert diff[1:3] == ["$/Demo/Main;C1", "$/Demo/Dev;C2"]


@pytest.mark.parametrize("ref", [
    "$/", "$/Demo/../Main", "$/Demo/./Main", "$/Demo//Main", "$/Demo/Dev;X1", "$/Demo/Dev;C1;C2", "$/Demo/D*",
    '$/Demo/"x', "$/Demo/a:b", "$/Demo/a\x07b", "$/Demo/" + "x" * 260, "$/Demo/ Dev", "-$/Demo/Dev",
    "/collection:http://tfs.example", "main",
])
def test_rejects_bad_folder_refs(tf, tmp_path, ref):
    with pytest.raises(CompareError):
        _compare(tmp_path, "$/Demo/Main", ref)
    assert tf.calls == []


def test_unrelated_team_project_rejected_after_tf_info_only(tf, tmp_path):
    with pytest.raises(CompareError, match="outside team project"):
        _compare(tmp_path, "$/Other/Main", "$/Demo/Dev")
    assert [c[0] for c in tf.calls] == ["info"]


def test_tf_calls_cwd_root_no_collection_no_login(tf, tmp_path):
    _compare(tmp_path, "$/Demo/Main", "$/Demo/Dev")
    with tfvc.open_tfvc_comparison(tmp_path, "demo", "$/Demo/Main", "$/Demo/Dev") as comparison:
        for change in comparison.changes:
            for blob in (change.base_blob, change.head_blob):
                if blob is not None:
                    blob.data_stream.read()
    assert tf.calls and set(tf.cwds) == {tmp_path}
    flat = [arg.lower() for call in tf.calls for arg in call]
    assert not any(arg.startswith(("/collection", "/login", "-collection", "-login")) for arg in flat)
    assert all("/noprompt" in call for call in tf.calls if call[0] in ("diff", "dir", "view", "history"))
