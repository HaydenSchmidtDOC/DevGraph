"""Function and Class recency for TFVC workspaces (issue #63).

tf.exe has no console blame (`tf annotate` is a dialog), so line attribution
is rebuilt the way blame builds it: each version of a file the graph's
changesets touched (`MODIFIES`) is read with `tf view`, oldest first, and a
line keeps the changeset that last introduced it, from a line diff of each
version against the one before. The hunks feed the same Function/Class
staging git blame does (`extractor._write_entity_recency`).

Bounds: at most `tfvc_blame_max_versions` (setting) versions per file, the
newest; a line already in the oldest version read is attributed to that
version's changeset, so its date is an upper bound. A file's history is
followed only as far as the graph has it under its current path: a rename
starts it afresh (the old path's changesets `MODIFIES` no Module).
Every `tf view` is a server request; the sync offers its batch lock between
them (`pace`). Each file done is stamped `tfvc_blame: "C<n>"` on its Module
(the newest changeset attributed), so a sync stopped part way skips, when
resumed, the files it already did.
"""

from __future__ import annotations

import difflib
import logging
from datetime import datetime, timezone
from pathlib import Path

from devgraph.config.settings import get_settings
from devgraph.indexer.git_history.blame import FunctionRecency

logger = logging.getLogger(__name__)


def attribute(versions: list[tuple[int, bytes]]) -> list[int]:
    """The changeset of each line of the newest of `versions` ((changeset,
    content), oldest first): the version that last introduced it."""
    owners: list[int] = []
    previous: list[bytes] = []
    for changeset, content in versions:
        lines = _lines(content)
        matcher = difflib.SequenceMatcher(None, previous, lines, autojunk=False)
        current = [changeset] * len(lines)
        for tag, i1, i2, j1, _ in matcher.get_opcodes():
            if tag == "equal":
                current[j1:j1 + i2 - i1] = owners[i1:i2]
        owners, previous = current, lines
    return owners


def _lines(content: bytes) -> list[bytes]:
    """Lines as git counts them: split on LF, no empty line after a final LF."""
    lines = content.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    return lines


def to_hunks(owners: list[int], commits: dict[int, tuple[str, str | None]]) -> list[FunctionRecency]:
    """Runs of lines of one changeset as `FunctionRecency` hunks (1-based
    lines); `commits` maps a changeset to its (UTC ISO date, author)."""
    hunks: list[FunctionRecency] = []
    start = 0
    for index in range(1, len(owners) + 1):
        if index == len(owners) or owners[index] != owners[start]:
            date, author = commits[owners[start]]
            hunks.append(FunctionRecency(start + 1, index, _utc(date), author))
            start = index
    return hunks


def _utc(value: str) -> str:
    return datetime.fromisoformat(value).astimezone(timezone.utc).isoformat()


def apply_tfvc_function_recency(
    engine, repo_id: str, root: Path, server_root: str, latest: int, files: set[str], overwrite: bool,
    pace, failures: dict[str, Exception | None],
) -> None:
    """Stage (set, with `overwrite`) the Function/Class recency of each `.py`
    file of `files` that has such nodes, from its versions up to changeset
    `latest`. A file whose newest version can't be read is recorded in
    `failures` and skipped."""
    from devgraph.indexer.git_history.extractor import _file_entities, _write_entity_recency
    from devgraph.source_control.tfvc import TfError, view

    cap = get_settings().tfvc_blame_max_versions
    for file_path in sorted(files):
        if not file_path.endswith(".py"):
            continue
        entities = _file_entities(engine, repo_id, file_path)
        if not entities:
            continue
        rows = engine.run_cypher(
            "MATCH (c:Commit {repo_id: $repo_id})-[:MODIFIES]->(m:Module {repo_id: $repo_id, name: $file}) "
            "WHERE c.changeset <= $latest "
            "RETURN c.changeset AS changeset, c.authored_date AS date, c.author AS author, m.tfvc_blame AS stamp "
            "ORDER BY c.changeset DESC LIMIT $cap",
            {"repo_id": repo_id, "file": file_path, "latest": latest, "cap": cap},
        )
        if not rows:
            continue
        stamp = f"C{rows[0]['changeset']}"
        if not overwrite and rows[0]["stamp"] == stamp:
            continue  # done by a sync that stopped after it
        item = f"{server_root.rstrip('/')}/{file_path}"
        versions: list[tuple[int, bytes]] = []
        for row in rows:
            try:
                versions.append((row["changeset"], view(root, item, row["changeset"])))
            except TfError as exc:
                if not versions:
                    failures[file_path] = exc
                break  # an older version unreadable (deleted, or renamed): stop there
            finally:
                pace()
        if not versions:
            continue
        versions.reverse()
        commits = {row["changeset"]: (row["date"], row["author"]) for row in rows}
        hunks = to_hunks(attribute(versions), commits)
        _write_entity_recency(engine, repo_id, file_path, entities, hunks, overwrite)
        engine.run_cypher(
            "MATCH (m:Module {repo_id: $repo_id, name: $file}) SET m.tfvc_blame = $stamp",
            {"repo_id": repo_id, "file": file_path, "stamp": stamp},
        )
        failures[file_path] = None
        pace()


def log_failures(repo_id: str, failures: dict[str, Exception | None]) -> None:
    failed = sorted(path for path, exc in failures.items() if exc is not None)
    if failed:
        logger.warning(
            f"{repo_id}: tf view failed for {len(failed)} file(s), function recency skipped for them "
            f"(first {failed[0]!r}: {failures[failed[0]]})"
        )
