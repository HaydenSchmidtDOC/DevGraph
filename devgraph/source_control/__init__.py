"""Source control behind one interface: git, and TFVC workspaces (issue #59).

The graph is the same whichever system a repository uses: a change is a
`Commit` node (a git commit, or a TFVC changeset named `C<id>`) that
`MODIFIES` the `Module`s of the files it touched. What differs is how history
is read, which on-disk state means it moved, and how two versions are compared;
a `SourceControlProvider` answers those for one system.

Not to be confused with the schema's node and relationship providers
(devgraph/indexer/providers/), which decide what becomes a node.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

#: `RepoRecord.source_control` values.
GIT = "git"
TFVC = "tfvc"


@dataclass(frozen=True)
class Change:
    """One change in a repository's history, whatever the system: a git
    commit or a TFVC changeset. `timestamp` is an ISO 8601 string in UTC;
    `paths` are repo-relative with forward slashes."""

    change_id: str
    timestamp: str
    author: str | None
    paths: tuple[str, ...]


@dataclass(frozen=True)
class StateWatch:
    """The folders whose changes mean the history may have moved (a git
    commit or checkout, a TFVC get or check-in): each `(folder, recursive)`,
    and which changed paths count."""

    folders: tuple[tuple[Path, bool], ...]
    relevant: Callable[[Path], bool]


class SourceControlProvider(Protocol):
    kind: str

    def sync_history(
        self, engine, registry, repo_id: str, max_count: int | None = None, force: bool = False,
        on_initial: Callable[[int], None] | None = None, between_chunks: Callable[[], bool] | None = None,
    ) -> dict:
        """Bring the repository's `Commit` graph up to date; the contract of
        `devgraph.indexer.git_history.extractor.sync_git_history`."""

    def iter_changes(self, root: Path, since: str | None = None) -> Iterator[Change]:
        """The changes after `since` (a `change_id`; None: all), oldest first."""

    def state_watch(self, root: Path) -> StateWatch | None:
        """What to watch for history moves, or None when nothing on disk shows them."""

    def open_comparison(
        self, root: Path, repo_id: str, base_ref: str, head_ref: str, **kwargs: Any
    ) -> AbstractContextManager:
        """`devgraph.indexer.git_history.compare.open_comparison`'s contract."""


def detect(path: Path) -> str | None:
    """Which source control `path` is under: git when it holds `.git`, else
    TFVC when it is in a TFVC workspace, else None."""
    if (path / ".git").exists():
        return GIT
    from devgraph.source_control import tfvc

    return TFVC if tfvc.is_workspace(path) else None


def provider_for(record: Any) -> SourceControlProvider:
    """The provider for a registry record (anything not TFVC is git)."""
    if getattr(record, "source_control", GIT) == TFVC:
        from devgraph.source_control.tfvc import TfvcProvider

        return TfvcProvider()
    from devgraph.source_control.git import GitProvider

    return GitProvider()


def sync_history(engine, registry, repo_id: str, **kwargs: Any) -> dict:
    """Sync `repo_id`'s history with its own provider (an unregistered id
    goes to git, which raises the usual error)."""
    return provider_for(registry.get(repo_id)).sync_history(engine, registry, repo_id, **kwargs)
