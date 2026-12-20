"""Parsing tf.exe output (issue #59). Fixture provenance: tests/fixtures/tfvc/README.md."""

import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from devgraph.source_control import tfvc
from tests.source_control.fake_tf import FakeChangeset, FakeTf, render_detailed

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "tfvc"


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def test_parse_detailed_history_doc_sample():
    changesets = tfvc.parse_history(_fixture("history_detailed_docs.txt"))
    assert [c.id for c in changesets] == [30, 29, 20]
    first = changesets[0]
    assert first.user == "Raisa Pokrovskaya (Fabrikam)"
    assert first.date == "Monday, April 23, 2012 1:23:05 PM"
    assert first.comment == "Much better name for this file"
    assert first.items == [
        ("rename", "$/SiteApp/Main/SolutionA/Project1/programBig.cs"),
        ("delete, source rename", "$/SiteApp/Main/SolutionA/Project1/program3.cs"),
    ]
    assert changesets[1].items == [("edit", "$/SiteApp/Main/SolutionA/Project1/program1.cs"),
                                   ("edit", "$/SiteApp/Main/SolutionA/Project1/program2.cs")]


def test_notes_and_policy_sections_ignored():
    last = tfvc.parse_history(_fixture("history_detailed_docs.txt"))[2]
    assert last.comment == "Add new method, add program2.cs to Project1"
    assert last.items == [("add", "$/SiteApp/Main/SolutionA/Project1/program2.cs")]


def test_parse_multiline_and_empty_comments():
    tf = FakeTf(changesets=[
        FakeChangeset(5, "Ana Example", "2024-01-02T10:00:00", "First line\nsecond line", [("edit", "a.py")]),
        FakeChangeset(6, "Ana Example", "2024-01-03T10:00:00", "", [("add", "b.py")]),
    ])
    five, six = tfvc.parse_history(render_detailed(tf.changesets, tf))
    assert five.comment == "First line\nsecond line"
    assert six.comment == ""
    assert six.items == [("add", "$/Demo/Main/b.py")]


def test_parse_items_strips_deletion_id_and_change_types():
    items = tfvc.parse_history(_fixture("history_detailed_docs.txt"))[0].items
    assert all(";X" not in path for _, path in items)
    assert tfvc.repo_relative("$/SiteApp/Main", items[1][1]) == "SolutionA/Project1/program3.cs"
    assert tfvc.repo_relative("$/siteapp/main", "$/SiteApp/Main/a.cs") == "a.cs"  # case-insensitive
    assert tfvc.repo_relative("$/SiteApp/Main", "$/SiteApp/Mainline/a.cs") is None
    assert tfvc.repo_relative("$/SiteApp/Main", "$/SiteApp/Main") is None


def test_parse_changeset_work_items():
    assert tfvc.parse_work_items(_fixture("changeset_docs.txt")) == [
        ("34527", 'The "Access Denied" message isn\'t descriptive enough.'),
        ("35628", "The UI flickers when I press the '8', 'y', 'Ctrl', and 'End' buttons at the same time."),
    ]


def test_parse_work_items_typed_columns_resource_layout():
    """tf.exe's work item columns are ID, Type, State, Assigned To and Title
    (resource strings WorkItemHeader*): the title is the Title column only."""
    assert tfvc.parse_work_items(_fixture("changeset_work_items_inferred.txt")) == [
        ("4711", "Readme claims too much"),
        ("4712", "Trim docs"),
    ]


def test_parse_changeset_without_work_items():
    text = _fixture("changeset_docs.txt").split("Work Items:")[0]
    assert tfvc.parse_work_items(text) == []


def test_parse_tf_info():
    assert tfvc.parse_server_path(_fixture("info_inferred.txt")) == "$/Demo/Main"
    assert tfvc.parse_server_path("Unable to determine the workspace.") is None


def test_parse_brief_latest_id():
    assert tfvc.parse_latest(_fixture("history_brief_docs.txt")) == 31
    assert tfvc.parse_latest("No history entries were found for the item and version combination specified.\n") is None


def test_decode_fallback_codepage_non_ascii(monkeypatch, tmp_path):
    tf = FakeTf(changesets=[FakeChangeset(7, "Zoë Exämple", "2024-01-02T10:00:00", "Café: naïve fix", [("edit", "a.py")])])
    monkeypatch.setattr(tfvc, "_encoding", lambda: "cp850")
    monkeypatch.setattr(tfvc, "run_tf", lambda args, cwd, timeout=60: render_detailed(tf.changesets, tf).encode("cp850"))
    [changeset] = tfvc.read_history(tmp_path, None, 7)
    assert (changeset.user, changeset.comment) == ("Zoë Exämple", "Café: naïve fix")


@pytest.mark.parametrize("version", ["tf16", "tf17"])
def test_decode_real_server_character_sets(monkeypatch, tmp_path, version):
    """Issue #62: tf.exe 16.171 writes Windows' ANSI code page (cp1252 here),
    17.14 UTF-8; both decoded to the same text, accented file names included."""
    monkeypatch.setattr(tfvc, "_encoding", lambda: "cp1252")
    history = (FIXTURES / f"history_detailed_{version}_de.txt").read_bytes()
    changeset = (FIXTURES / f"changeset_{version}_de.txt").read_bytes()
    monkeypatch.setattr(tfvc, "run_tf", lambda args, cwd, timeout=60: history if args[0] == "history" else changeset)
    newest = tfvc.read_history(tmp_path, None, 74570)[-1]
    assert newest.comment == "Umlaute in Dateinamen unterstützen"
    assert newest.items[0] == ("add", "$/Demo/Main/tools/Größe.txt")
    assert newest.date == "20.12.2026 10:15:30"
    assert tfvc.work_items(tmp_path, 74570) == [("4712", "Größe der Ablage prüfen")]


@pytest.mark.parametrize("data, encoding", [
    (b"\xef\xbb\xbfa.cs: files differ\r\n", "utf-8-sig"),
    ("unterstützen".encode(), "utf-8"),
    (b"plain ascii", "utf-8"),
    ("unterstützen".encode("cp1252"), "cp1252"),
])
def test_output_encoding(monkeypatch, data, encoding):
    monkeypatch.setattr(tfvc, "_encoding", lambda: "cp1252")
    assert tfvc.output_encoding(data) == encoding
    assert not tfvc.decode_output(data).startswith("\ufeff")


def test_dates_converted_to_utc_via_parser(monkeypatch):
    changesets = tfvc.parse_history(_fixture("history_detailed_docs.txt"))
    seen = []
    monkeypatch.setattr(tfvc, "parse_dates", lambda raw: seen.extend(raw) or ["2012-04-23T11:23:05+00:00"] * len(raw))
    changes = tfvc.to_changes(changesets, "$/SiteApp/Main")
    assert seen == [c.date for c in changesets]
    assert changes[0].change_id == "C30" and changes[0].timestamp == "2012-04-23T11:23:05+00:00"
    assert changes[0].paths == ("SolutionA/Project1/program3.cs", "SolutionA/Project1/programBig.cs")


@pytest.mark.skipif(sys.platform != "win32", reason="tf.exe's dates are read by .NET on Windows only")
@pytest.mark.parametrize("culture", ["en-US", "en-NZ", "de-DE"])
def test_dotnet_date_parser_reads_current_culture(monkeypatch, culture):
    """A date printed in `culture`'s full pattern (as tf.exe prints its dates)
    reads back as the same instant, in UTC."""
    moment = datetime(2024, 3, 4, 12, 45, 0, tzinfo=timezone.utc)
    script = (
        f"$c = [Globalization.CultureInfo]::GetCultureInfo('{culture}');"
        "[Threading.Thread]::CurrentThread.CurrentCulture = $c;"
        "([DateTime]::new(2024,3,4,12,45,0,[DateTimeKind]::Utc)).ToLocalTime().ToString('F', $c)"
    )
    printed = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                             capture_output=True, text=True, encoding="utf-8", check=True).stdout.strip()
    original = tfvc._PS_DATES
    monkeypatch.setattr(tfvc, "_PS_DATES", (
        f"[Threading.Thread]::CurrentThread.CurrentCulture = [Globalization.CultureInfo]::GetCultureInfo('{culture}');"
        "[Console]::OutputEncoding = [Text.Encoding]::UTF8;" + original
    ))
    assert tfvc.parse_dates([printed]) == [moment.strftime("%Y-%m-%dT%H:%M:%S+00:00")]
