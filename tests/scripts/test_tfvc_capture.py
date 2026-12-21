"""scripts/tfvc_capture.py (issue #62): real tf output becomes fixtures with
nothing identifying left, still parsed as the original is. No tf, no server."""

import getpass
import importlib.util
import socket
from pathlib import Path

import pytest

from devgraph.source_control import tfvc

_SPEC = importlib.util.spec_from_file_location(
    "tfvc_capture", Path(__file__).resolve().parents[2] / "scripts" / "tfvc_capture.py")
capture = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(capture)

# Made-up "real" values a capture could meet.
INFO = """Local information:
  Local path : C:\\Users\\jdoe\\Source\\Contoso\\Payroll
  Server path: $/Contoso/Payroll Main
  Changeset  : 812
  Change     : none
  Type       : folder
Server information:
  Server path  : $/Contoso/Payroll Main
  Changeset    : 812
  Deletion ID  : 0
  Lock         : none
  Lock owner   :
  Last modified: Montag, 4. März 2024 12:45:00
  Type         : folder
"""
HISTORY = """-------------------------------------------------------------------------------
Changeset: 812
User: Jane Doe
Checked in by: CORP\\jdoe
Date: Monday, March 4, 2024 12:45:00 PM

Comment:
  Fix Jane's payroll rounding for Contoso
  see https://tfs.contoso.com:8080/tfs/Finance/Payroll/_workitems/edit/77

Items:
  edit         $/Contoso/Payroll Main/Secret Plans/salary_calc.cs
  delete;X12   $/Contoso/Payroll Main/old_bonus.cs;X12

Check-in Notes:
  Code Reviewer:
    Richard Roe
-------------------------------------------------------------------------------
Changeset: 811
User: Richard Roe
Date: Sunday, March 3, 2024 9:00:00 AM

Comment:

Items:
  add $/Contoso/Payroll Main/Secret Plans/salary_calc.cs
"""
BRIEF = """Changeset User              Date       Comment
--------- ----------------- ---------- ------------------------------------
812       Jane Doe          3/4/2024   Fix Jane's payroll rounding for Contoso
811       Richard Roe       3/3/2024
"""
CHANGESET = """Changeset: 812
User: Jane Doe
Date: Monday, March 4, 2024 12:45:00 PM

Comment:
  Fix Jane's payroll rounding for Contoso

Items:
  edit $/Contoso/Payroll Main/Secret Plans/salary_calc.cs

Work Items:
  ID     Type        State   Assigned To   Title
  ------ ----------- ------- ------------- ------------------------------
  4711   Bug         Active  Richard Roe   Payroll for Contoso rounds down
"""
DIFF = """Diff folder   : $/Contoso/Payroll Main
against folder: $/Contoso/Payroll Dev
bonus.cs : [file found only in: $/Contoso/Payroll Dev]
Secret Plans\\salary_calc.cs: files differ
"""
REAL = ["Jane", "jdoe", "CORP", "Contoso", "Payroll", "Richard", "Roe", "tfs.contoso.com", "Finance",
        "Secret Plans", "salary_calc", "old_bonus", "bonus"]


def _clean():
    return capture.sanitize_all({"info": INFO, "history_detailed": HISTORY, "history_brief": BRIEF,
                                 "changeset": CHANGESET, "diff_brief": DIFF})


def test_sanitize_removes_names_urls_paths_projects():
    clean, sanitizer = _clean()
    text = "\n".join(clean.values()).lower()
    assert [value for value in REAL if value.lower() in text] == []
    assert capture.leaks(clean, sanitizer.seen) == []
    assert "Ana Example" in clean["history_detailed"] and "C:\\work\\Demo" in clean["info"]


def test_sanitize_preserves_parse_structure():
    clean, _ = _clean()
    before, after = tfvc.parse_history(HISTORY), tfvc.parse_history(clean["history_detailed"])
    assert [(c.id, c.date, len(c.items), [k for k, _ in c.items]) for c in after] == \
        [(c.id, c.date, len(c.items), [k for k, _ in c.items]) for c in before]
    assert after[0].user == "Ana Example" and after[0].items[0][1].startswith("$/Demo/")
    assert tfvc.parse_server_path(clean["info"]) == "$/Demo/dir1"
    assert tfvc.parse_latest(clean["history_brief"]) == 812
    assert len(clean["history_brief"].splitlines()[2]) <= len(BRIEF.splitlines()[2])
    (item,) = tfvc.parse_work_items(clean["changeset"])
    assert item[0] == "4711" and item[1].startswith("Work item title")
    assert [(rel.split("/")[-1].rsplit(".", 1)[-1], kind, status) for rel, kind, status in tfvc.parse_diff_brief(
        clean["diff_brief"], "$/Demo/dir1", "$/Demo/dir5")] == [("cs", "file", "added"), ("cs", "file", "modified")]


def test_leak_check_refuses_to_write(tmp_path, monkeypatch):
    monkeypatch.setattr(capture, "capture", lambda *a: ({"info": INFO, "history_detailed": HISTORY}, ""))
    out = tmp_path / "captured"
    # "March" stays (dates are kept), so forbidding it must stop the write.
    assert capture.main(["--workspace", str(tmp_path), "--out", str(out), "--forbid", "March"]) == 2
    assert not out.exists()
    assert capture.main(["--workspace", str(tmp_path), "--out", str(out)]) == 0
    assert sorted(p.name for p in out.iterdir()) == ["history_detailed_captured.txt", "info_captured.txt", "meta.json"]


def test_default_forbidden_has_machine_user_and_workspace_owner():
    workspaces = ("Workspace : JDOE-LAPTOP-WS\nOwner     : CORP\\jdoe\nComputer  : JDOE-LAPTOP\n"
                  "Collection: https://tfs.contoso.com/tfs/Finance\n")
    values = capture.default_forbidden(workspaces)
    assert {"JDOE-LAPTOP-WS", "CORP\\jdoe", "jdoe", "JDOE-LAPTOP"} <= values
    assert {v for v in (socket.gethostname(), getpass.getuser()) if len(v) >= 3} <= values


def test_capture_runs_only_readonly_tf_commands(tmp_path, monkeypatch):
    seen = []

    def fake(args, cwd, timeout=60):
        seen.append(list(args))
        assert Path(cwd) == tmp_path.resolve()
        return {"info": INFO, "history": BRIEF if "/format:brief" in args else HISTORY, "changeset": CHANGESET,
                "diff": DIFF, "merges": "", "dir": "", "workspaces": ""}[args[0]].encode()

    monkeypatch.setattr(tfvc, "run_tf", fake)
    raw, _ = capture.capture(tmp_path.resolve(), None, "$/Contoso/Payroll Main", "$/Contoso/Payroll Dev", "$/x", 5)
    assert {c[0] for c in seen} <= {"info", "history", "changeset", "diff", "dir", "merges", "workspaces"}
    assert all("/noprompt" in c for c in seen if c[0] not in ("info", "workspaces"))
    assert ["changeset", "812", "/noprompt"] in seen
    assert set(raw) == {"info", "history_detailed", "history_brief", "changeset", "diff_brief", "merges_brief",
                        "dir_recursive"}


@pytest.mark.parametrize("line", ["  Owner      : CORP\\jdoe", "  Workspace  : JDOE-LAPTOP-WS"])
def test_identity_fields_replaced(line):
    sanitizer = capture.Sanitizer()
    assert "jdoe" not in sanitizer.text(line + "\n").lower()


def test_captured_fixture_tests_pass_on_a_sanitized_capture(tmp_path, monkeypatch):
    """tests/source_control/test_tfvc_captured.py, run on this file's sample written as a capture would be."""
    from tests.source_control import test_tfvc_captured as captured

    clean, _ = _clean()
    for name, text in clean.items():
        (tmp_path / f"{name}_captured.txt").write_text(text, encoding="utf-8")
    (tmp_path / "dir_recursive_captured.txt").write_text("$/Demo/dir1:\n$dir2\na.cs\n\n$/Demo/dir1/dir2:\nb.cs\n\n"
                                                        "3 item(s)\n", encoding="utf-8")
    monkeypatch.setattr(captured, "CAPTURED", tmp_path)
    for name in dir(captured):
        if name.startswith("test_"):
            getattr(captured, name)()


def test_dir_listing_file_names_replaced():
    """Issue #62: file names alone on their lines of `tf dir` were left as they
    were, so the leak check refused every capture that had one."""
    raw = "$/Contoso/Payroll Main/Secret Plans:\n$Archive\nsalary_calc.cs\n\n2 item(s)\n"
    clean, sanitizer = capture.sanitize_all({"dir_recursive": raw})
    assert capture.leaks(clean, sanitizer.seen) == []
    files = tfvc.parse_dir(clean["dir_recursive"])
    assert len(files) == 1 and files[0].startswith("$/Demo/") and files[0].endswith(".cs")
    assert "2 item(s)" in clean["dir_recursive"]


def test_diff_version_suffix_kept():
    """Issue #62: the `;C<changeset>` tf.exe prints after a compared folder is
    what broke the parser on a real server, so a capture must keep it."""
    raw = DIFF.replace("Payroll Dev]", "Payroll Dev;C74570]")
    clean, _ = capture.sanitize_all({"diff_brief": raw})
    assert "[file found only in: $/Demo/dir2;C74570]" in clean["diff_brief"]
    assert tfvc.parse_diff_brief(clean["diff_brief"], "$/Demo/dir1", "$/Demo/dir2")[0][1:] == ("file", "added")


def test_diff_sections_and_local_paths_sanitized():
    """Issue #62 lab rerun: real tf diff has a section per subfolder and names a changed
    file by its local path; sanitized, both stay parseable and nothing real is left."""
    raw = ("Diff folder   : $/Contoso/Payroll Main;C21\nagainst folder: $/Contoso/Payroll Dev;C21\n" + "=" * 67 + "\n"
           "Secret Plans : [folder found only under: $/Contoso/Payroll Main;C21]\n\n"
           "Diff folder   : $/Contoso/Payroll Main/salary;C21\nagainst folder: $/Contoso/Payroll Dev/salary;C21\n"
           + "=" * 67 + "\nbonus_calc.cs : [file found only in: $/Contoso/Payroll Dev/salary;C21]\n"
           "C:\\Users\\jdoe\\Contoso\\Payroll Dev\\salary\\salary_calc.cs: files differ\n")
    clean, sanitizer = capture.sanitize_all({"diff_brief": raw})
    assert capture.leaks(clean, sanitizer.seen) == []
    text = clean["diff_brief"]
    assert "jdoe" not in text.lower() and "C:\\work\\Demo\\" in text
    folders = [line.split(":", 1)[1].strip().split(";")[0] for line in text.splitlines()[:2]]
    changes = tfvc.parse_diff_brief(text, *folders)
    assert [(kind, status) for _, kind, status in changes] == [("folder", "removed"), ("file", "added"),
                                                              ("file", "modified")]
    assert [rel.count("/") for rel, _, _ in changes] == [0, 1, 1]


def test_capture_diffs_with_versions(tmp_path, monkeypatch):
    """Without a version tf.exe prints local paths in the diff headers, unlike what DevGraph runs."""
    seen = []
    monkeypatch.setattr(tfvc, "run_tf", lambda args, cwd, timeout=60: (seen.append(list(args)), b"")[1])
    capture.capture(tmp_path.resolve(), None, "$/Demo/Main", "$/Demo/Dev;C5", None, 5)
    assert ["diff", "$/Demo/Main;T", "$/Demo/Dev;C5", "/recursive", "/format:brief", "/noprompt"] in seen
