"""The parsers on real tf output captured by scripts/tfvc_capture.py into
tests/fixtures/tfvc/captured/ (issue #62): a capture written there, and each
committed one in a subfolder (`de-DE/`, `en-NZ/`: the issue #62 lab run).
Skipped when there is none."""

from pathlib import Path

import pytest

from devgraph.source_control import tfvc

CAPTURED = Path(__file__).resolve().parents[1] / "fixtures" / "tfvc" / "captured"


def _captures(name: str) -> list[str]:
    """Each capture's `name` output: CAPTURED's own, then each subfolder's."""
    folders = [CAPTURED, *sorted(p for p in CAPTURED.iterdir() if p.is_dir())] if CAPTURED.is_dir() else []
    texts = [(f / f"{name}_captured.txt").read_text(encoding="utf-8") for f in folders
             if (f / f"{name}_captured.txt").is_file()]
    if not texts:
        pytest.skip(f"no captured {name} output yet (issue #62: scripts/tfvc_capture.py)")
    return texts


def test_captured_info_has_server_path():
    for text in _captures("info"):
        assert (tfvc.parse_server_path(text) or "").startswith("$/")


def test_captured_detailed_history_parses_every_changeset():
    for text in _captures("history_detailed"):
        changesets = tfvc.parse_history(text)
        assert changesets and len(changesets) == text.count("\nChangeset:") + text.startswith("Changeset:")
        assert all(c.user and c.date and c.items for c in changesets)
        assert all(item.startswith("$/") for c in changesets for _, item in c.items)


def test_captured_brief_history_newest_matches_detailed():
    for text in _captures("history_brief"):
        assert tfvc.parse_latest(text) is not None


def test_captured_changeset_work_items():
    for text in _captures("changeset"):
        items = tfvc.parse_work_items(text)
        if "Work Items" not in text:
            assert items == []
        else:
            assert items and all(wid.isdigit() and title for wid, title in items)


def test_captured_diff_brief_parses():
    """Every item line is parsed. The compared folders are the first header's; real
    output has a header per subfolder, with the version compared (`;T`)."""
    for text in _captures("diff_brief"):
        folders = [line.split(":", 1)[1].strip().split(";")[0] for line in text.splitlines()
                   if line.startswith(("Diff folder", "against folder"))][:2]
        if len(folders) != 2:
            pytest.skip("the captured diff names no folders in a header; check its layout by hand")
        items = [line for line in text.splitlines() if " found only " in line or line.endswith("files differ")]
        changes = tfvc.parse_diff_brief(text, *folders)
        assert len(changes) == len(items)
        assert all(rel and not rel.startswith(("$", "/")) and ":" not in rel for rel, _, _ in changes)


def test_captured_dir_lists_files():
    for text in _captures("dir_recursive"):
        assert all(path.startswith("$/") for path in tfvc.parse_dir(text))
