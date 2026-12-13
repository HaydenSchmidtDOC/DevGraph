"""Git behind `SourceControlProvider`: every method delegates to the existing
git code unchanged (devgraph/indexer/git_history/)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

from devgraph.source_control import GIT, Change, StateWatch


def _relevant(path: Path) -> bool:
    from devgraph.watcher.manager import _is_relevant_git_state_path

    return _is_relevant_git_state_path(path)


class GitProvider:
    kind = GIT

    def sync_history(self, engine, registry, repo_id: str, **kwargs) -> dict:
        from devgraph.indexer.git_history.extractor import sync_git_history

        return sync_git_history(engine, registry, repo_id, **kwargs)

    def iter_changes(self, root: Path, since: str | None = None) -> Iterator[Change]:
        from devgraph.indexer.git_history.extractor import GitHistoryExtractor

        result = GitHistoryExtractor("", root).extract_new_commits(since_sha=since)
        paths: dict[str, list[str]] = {}
        for rel in result.relationships:
            paths.setdefault(rel.source_name, []).append(rel.target_name)
        for commit in result.commits:
            yield Change(commit.sha, commit.properties["authored_date"], commit.properties.get("author"),
                         tuple(sorted(paths.get(commit.sha, ()))))

    def state_watch(self, root: Path) -> StateWatch | None:
        """`.git` and `.git/refs` (non-recursive) and `.git/refs/heads`
        (recursive), when `.git` is a folder (a linked worktree's is a file)."""
        git_dir = root / ".git"
        if not git_dir.is_dir():
            return None
        folders = [(git_dir, False)]
        refs = git_dir / "refs"
        if refs.is_dir():
            folders.append((refs, False))
        if (refs / "heads").is_dir():
            folders.append((refs / "heads", True))
        return StateWatch(tuple(folders), _relevant)

    def open_comparison(self, root: Path, repo_id: str, base_ref: str, head_ref: str, **kwargs):
        from devgraph.indexer.git_history.compare import open_comparison

        return open_comparison(root, repo_id, base_ref, head_ref, **kwargs)
