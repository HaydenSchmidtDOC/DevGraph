"""One Python history as a git repository and as a TFVC workspace (fake tf),
for comparing Function/Class recency (issue #63)."""

from __future__ import annotations

import uuid
from pathlib import Path

from devgraph.indexer.dispatch import full_scan
from devgraph.registry.store import RepoRegistry
from tests.source_control.fake_tf import FakeChangeset, FakeTf
from tests.source_control.snapshot_helpers import _git, apply_change
from tests.source_control.tfvc_helpers import Workspace

_CALC_1 = (
    "def add(a, b):\n    return a + b\n\n\n"
    "def sub(a, b):\n    return a - b\n\n\n"
    "class Meter:\n    def __init__(self):\n        self.total = 0\n\n"
    "    def read(self):\n        return self.total\n"
)
_CALC_2 = "def neg(a):\n    return -a\n\n\n" + _CALC_1.replace("return a - b", "return b - a")
_CALC_3 = _CALC_2.replace("return self.total", "return int(self.total)")
_CALC_4 = _CALC_3.replace("def sub(a, b):\n    return b - a\n\n\n", "")
_UTIL_1 = "def clamp(x, lo, hi):\n    return max(lo, min(x, hi))\n"
_UTIL_3 = _UTIL_1 + "\n\ndef wrap(x, n):\n    return x % n\n"

#: (message, author, ISO date, {path: content or None to delete}), oldest first.
BLAME_HISTORY = (
    ("Calculator", "Ana Example", "2024-01-02T10:00:00+00:00",
     {"app/__init__.py": "", "app/calc.py": _CALC_1, "app/util.py": _UTIL_1}),
    ("Negation first, sub reversed", "Ben Example", "2024-02-03T11:30:00+00:00", {"app/calc.py": _CALC_2}),
    ("Meter reads ints, wrap", "Cy Example", "2024-03-04T12:45:00+00:00",
     {"app/calc.py": _CALC_3, "app/util.py": _UTIL_3}),
    ("Drop sub", "Ana Example", "2024-04-05T09:15:00+00:00", {"app/calc.py": _CALC_4}),
)


def build_blame_git(root: Path, history=BLAME_HISTORY) -> None:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, None, "init", "-q", "-b", "main")
    for message, author, date, files in history:
        _write(root, files)
        _git(root, None, "add", "-A")
        _git(root, (author, date), "commit", "-q", "-m", message)


def _write(root: Path, files: dict) -> None:
    for rel in files:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
    apply_change(root, files)


def blame_changesets(history=BLAME_HISTORY) -> tuple[list[FakeChangeset], dict[tuple[str, int], bytes]]:
    """History as changesets 1..n and every version's bytes for `tf view`."""
    changesets, contents, seen = [], {}, set()
    for number, (message, author, date, files) in enumerate(history, start=1):
        items = []
        for path, text in sorted(files.items()):
            kind = "delete" if text is None else ("edit" if path in seen else "add")
            items.append((kind, path))
            seen.add(path)
            if text is not None:
                contents[(f"$/Demo/Main/{path}", number)] = text.encode()
        changesets.append(FakeChangeset(number, author, date.replace("+00:00", ""), message, items))
    return changesets, contents


def make_blame_workspace(tmp_path: Path, monkeypatch, engine, registry: RepoRegistry, name: str = "ws",
                         history=BLAME_HISTORY) -> Workspace:
    root = tmp_path / name
    (root / "$tf").mkdir(parents=True)
    for _, _, _, files in history:
        _write(root, files)
    changesets, contents = blame_changesets(history)
    tf = FakeTf(changesets=changesets, contents=contents).install(monkeypatch)
    record = registry.add_repo(root, repo_id=f"_smoketest_tfvcblame_{name}_{uuid.uuid4().hex[:8]}")
    engine.upsert_repository(record.repo_id, "demo", str(root))
    full_scan(engine, record.repo_id, root)
    return Workspace(root, record.repo_id, registry, tf)


def make_blame_git(tmp_path: Path, engine, registry: RepoRegistry, name: str = "git", history=BLAME_HISTORY) -> str:
    root = tmp_path / name
    build_blame_git(root, history)
    repo_id = registry.add_repo(root, repo_id=f"_smoketest_tfvcblame_{name}_{uuid.uuid4().hex[:8]}").repo_id
    engine.upsert_repository(repo_id, "demo", str(root))
    full_scan(engine, repo_id, root)
    return repo_id


def entity_recency(engine, repo_id: str) -> list[tuple]:
    return sorted(
        (r["label"], r["name"], r["file"], r["owner"], r["c"], r["l"], r["by"]) for r in engine.run_cypher(
            "MATCH (n {repo_id: $r}) WHERE n:Function OR n:Class "
            "RETURN CASE WHEN n:Function THEN 'Function' ELSE 'Class' END AS label, n.name AS name, "
            "n.file AS file, coalesce(n.owner, '') AS owner, n.created_at AS c, n.last_modified_at AS l, "
            "n.last_modified_by AS by", {"r": repo_id})
    )
