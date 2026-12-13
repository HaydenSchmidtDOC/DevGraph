"""Git provider: relationships from version-control history between declared file nodes.

A schema relationship with `provider: git` takes `git: {kind, min_count}`:

- `co_change`: an edge between two nodes of the filesystem file type whose
  paths changed together in at least `min_count` changes (`count` on the
  edge; one edge per pair, from the smaller path to the larger).
- `modified_by`: an edge from a file node to each built-in `Commit` that
  changed its path (Commit nodes come from the git-history sync).

The provider reads history only through a neutral change stream, `Change`
`(change_id, timestamp, author, paths)`, so another source-control provider
can feed it the same way: a TFVC workspace's changesets come from its
`SourceControlProvider.iter_changes` (devgraph/source_control/). Edges are rebuilt whole per repository (on a full
scan and after each history sync) and tagged `extractor = "git"`.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
from itertools import combinations
from pathlib import Path
from typing import Any, NamedTuple

from devgraph.config.project_schema import EffectiveSchema

logger = logging.getLogger(__name__)

EXTRACTOR = "git"
#: Changes read per sync, newest first; older history adds little to co-change.
MAX_CHANGES = 2000
#: A change touching more paths than this (a mass rename, a vendored drop) adds no co-change pairs.
MAX_PATHS_PER_CHANGE = 100


class Change(NamedTuple):
    """One change in a source-control history: a commit, or a changeset."""

    change_id: str
    timestamp: int
    author: str | None
    paths: tuple[str, ...]


@dataclass(frozen=True)
class GitRelationship:
    type: str
    kind: str
    min_count: int
    from_labels: tuple[str, ...]
    to_label: str


def git_spec(effective: EffectiveSchema) -> list[GitRelationship]:
    return [
        GitRelationship(r.type, r.git.kind, r.git.min_count, r.from_labels, r.to)
        for r in effective.relationships
        if r.provider == EXTRACTOR and r.git is not None
    ]


def iter_git_changes(root: Path, since: str | None = None, max_count: int = MAX_CHANGES) -> Iterator[Change]:
    """The repository's commits, newest first, as `Change`s; nothing for a folder without git history."""
    from devgraph.indexer.git_history import open_repo
    from devgraph.indexer.git_history.extractor import _changed_paths

    if not (Path(root) / ".git").exists():
        return
    try:
        repo = open_repo(root)
    except Exception as exc:  # not a repository, or an unreadable one: no history to read
        logger.debug("no git history for %s: %s", root, exc)
        return
    try:
        rev = f"{since}..HEAD" if since else "HEAD"
        try:
            commits = list(repo.iter_commits(rev, max_count=max_count))
        except Exception:  # an empty repository has no HEAD
            return
        for commit in commits:
            paths = _changed_paths(commit) or []
            yield Change(
                change_id=commit.hexsha,
                timestamp=int(commit.authored_date),
                author=commit.author.name if commit.author else None,
                paths=tuple(sorted(paths)),
            )
    finally:
        repo.close()


def iter_changes(root: Path, max_count: int = MAX_CHANGES) -> Iterator[Change]:
    """The history of whichever source control `root` is under, newest first:
    git's commits, or a TFVC workspace's changesets; nothing for neither, or
    when tf.exe can't read them."""
    from devgraph.source_control import TFVC, detect

    if (Path(root) / ".git").exists():
        yield from iter_git_changes(root, max_count=max_count)
        return
    if detect(Path(root)) != TFVC:
        return
    from devgraph.source_control.tfvc import TfError, TfvcProvider

    try:
        changes = list(TfvcProvider().iter_changes(Path(root)))
    except TfError as exc:
        logger.warning("no TFVC history for the git relationships of %s: %s", root, exc)
        return
    for change in reversed(changes[-max_count:]):
        yield Change(change.change_id, int(datetime.fromisoformat(change.timestamp).timestamp()), change.author,
                     tuple(sorted(change.paths)))


def co_change_counts(changes: Iterable[Change], known: set[str]) -> Counter[tuple[str, str]]:
    counts: Counter[tuple[str, str]] = Counter()
    for change in changes:
        paths = sorted({p for p in change.paths if p in known})
        if len(paths) > MAX_PATHS_PER_CHANGE:
            continue
        counts.update(combinations(paths, 2))
    return counts


def build_edges(specs: list[GitRelationship], repo_id: str, changes: list[Change], files: set[str]) -> list[dict[str, Any]]:
    """The edges these relationships declare, for files that are nodes of the file type."""
    rels: list[dict[str, Any]] = []
    for spec in specs:
        label = spec.from_labels[0]
        if spec.kind == "co_change":
            for (a, b), count in sorted(co_change_counts(changes, files).items()):
                if count >= spec.min_count:
                    rels.append(_edge(spec, repo_id, label, a, spec.to_label, b, {"count": count}))
        else:  # modified_by
            for change in changes:
                for path in change.paths:
                    if path in files:
                        rels.append(_edge(spec, repo_id, label, path, "Commit", change.change_id, {}))
    return rels


def _edge(spec: GitRelationship, repo_id: str, from_label: str, from_name: str, to_label: str, to_name: str,
          properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "from_label": from_label, "from_name": from_name, "rel_type": spec.type, "to_label": to_label,
        "to_name": to_name, "repo_id": repo_id, "properties": {**properties, "extractor": EXTRACTOR},
    }


def sync(engine: Any, repo_id: str, repo_root: Path, effective: EffectiveSchema, files: set[str],
         changes: Iterable[Change] | None = None) -> int:
    """Rebuild every git-provider relationship of the repository; returns the edge count written."""
    specs = git_spec(effective)
    if not specs:
        return 0
    stream = list(changes if changes is not None else iter_changes(repo_root))
    rels = build_edges(specs, repo_id, stream, files)
    for spec in specs:
        engine.delete_relationship_type(repo_id, spec.type)
    engine.upsert_relationships(rels)
    return len(rels)
