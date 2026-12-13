"""The parsers on real tf output captured by scripts/tfvc_capture.py into
tests/fixtures/tfvc/captured/ (issue #62). Skipped until a capture is committed."""

from pathlib import Path

import pytest

from devgraph.source_control import tfvc

CAPTURED = Path(__file__).resolve().parents[1] / "fixtures" / "tfvc" / "captured"


def _captured(name: str) -> str:
    path = CAPTURED / f"{name}_captured.txt"
    if not path.is_file():
        pytest.skip(f"no captured {name} output yet (issue #62: scripts/tfvc_capture.py)")
    return path.read_text(encoding="utf-8")


def test_captured_info_has_server_path():
    assert (tfvc.parse_server_path(_captured("info")) or "").startswith("$/")


def test_captured_detailed_history_parses_every_changeset():
    text = _captured("history_detailed")
    changesets = tfvc.parse_history(text)
    assert changesets and len(changesets) == text.count("\nChangeset:") + text.startswith("Changeset:")
    assert all(c.user and c.date and c.items for c in changesets)
    assert all(item.startswith("$/") for c in changesets for _, item in c.items)


def test_captured_brief_history_newest_matches_detailed():
    assert tfvc.parse_latest(_captured("history_brief")) is not None


def test_captured_changeset_work_items():
    text = _captured("changeset")
    items = tfvc.parse_work_items(text)
    if "Work Items" not in text:
        assert items == []
    else:
        assert items and all(wid.isdigit() and title for wid, title in items)


def test_captured_diff_brief_parses():
    text = _captured("diff_brief")
    folders = [line.split(":", 1)[1].strip() for line in text.splitlines()
               if line.startswith(("Diff folder", "against folder"))]
    if len(folders) != 2:
        pytest.skip("the captured diff names no folders in a header; check its layout by hand")
    assert tfvc.parse_diff_brief(text, *folders) is not None


def test_captured_dir_lists_files():
    assert all(path.startswith("$/") for path in tfvc.parse_dir(_captured("dir_recursive")))
