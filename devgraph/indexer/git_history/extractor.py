"""Git history extractor for Phase 3.

Walks a repo's commit log via GitPython, incrementally (only commits newer
than the registry's `last_indexed_commit` for that repo_id), and creates
`Commit` nodes linked `MODIFIES` to the `Module` nodes for files each commit
touched. This is purely local (reads the repo's own `.git`) — no network
calls, unlike PR/issue ingestion.

`Module` targets are matched by file path against Module.name as set by the
Python indexer's `index_file` (which uses the file's name/relative path as
the Module node's name) — a MODIFIES edge only materializes if that Module
node already exists (same constraint as every other cross-extractor edge in
this codebase; see indexer/python/extractor.py's index_file for precedent).
"""

from __future__ import annotations

import hashlib
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from git import GitCommandError, Repo

from devgraph.config.settings import get_settings
from devgraph.indexer.git_history import open_repo
from devgraph.indexer.git_history.blame import compute_function_recency
from devgraph.indexer.walk import check_repo_root

logger = logging.getLogger(__name__)

#: Rows per batched graph write: Commit nodes, MODIFIES edges, recency.
CHUNK_ROWS = 1000
#: How often, at most, a sync offers its batch lock to waiting live
#: batches (`between_chunks`).
YIELD_EVERY_S = 0.5
#: The format of the history a sync writes, stamped on the Repository node
#: (`history_format`). 1 (unstamped): dates kept their author's UTC offset;
#: 2 (INDEX_FORMAT 22): dates in UTC, so ISO strings sort as instants. A
#: graph holding commits of an older format is reconciled by its next sync.
HISTORY_FORMAT = 2


class _Stopped(Exception):
    """`between_chunks` said to stop: the sync ends without recording HEAD."""


class _Pacer:
    """Calls `between_chunks` at a chunk boundary at most every
    YIELD_EVERY_S; raises `_Stopped` when it answers False."""

    def __init__(self, between_chunks: Callable[[], bool] | None) -> None:
        self._between = between_chunks
        self._last = time.monotonic()

    def __call__(self) -> None:
        if self._between is None or time.monotonic() - self._last < YIELD_EVERY_S:
            return
        if not self._between():
            raise _Stopped
        self._last = time.monotonic()


def _chunks(rows: list) -> list[list]:
    return [rows[i:i + CHUNK_ROWS] for i in range(0, len(rows), CHUNK_ROWS)]


@dataclass
class CommitNode:
    """A Commit node."""

    sha: str
    repo_id: str
    properties: dict = field(default_factory=dict)


@dataclass
class Relationship:
    """A MODIFIES relationship: Commit -> Module."""

    source_label: str
    source_name: str
    relationship_type: str
    target_label: str
    target_name: str


@dataclass
class ExtractionResult:
    """Result of git history extraction."""

    commits: list[CommitNode] = field(default_factory=list)
    relationships: list[Relationship] = field(default_factory=list)


class GitHistoryExtractor:
    """Walks commit history for a single repo, incrementally by SHA."""

    def __init__(self, repo_id: str, repo_path: str | Path) -> None:
        self.repo_id = repo_id
        self.repo_path = Path(repo_path)

    def extract_new_commits(self, since_sha: str | None = None, max_count: int | None = None) -> ExtractionResult:
        """Extract commits newer than `since_sha` (exclusive), oldest first.

        Args:
            since_sha: Only commits after this SHA are returned. None means
                walk the full history (first index).
            max_count: Optional cap on number of commits walked, for safety
                on very large repos during a first full scan.

        Returns:
            ExtractionResult with Commit nodes and MODIFIES relationships,
            in chronological order (oldest first) so replaying them
            preserves history order.
        """
        result = ExtractionResult()
        unreadable = 0
        repo = open_repo(self.repo_path)
        try:
            shallow = _shallow_boundary(repo)
            commits = list(repo.iter_commits(max_count=max_count))
            commits.reverse()  # iter_commits is newest-first; we want oldest-first

            if since_sha is not None:
                seen_boundary = False
                filtered = []
                for commit in commits:
                    if not seen_boundary:
                        if commit.hexsha == since_sha:
                            seen_boundary = True
                        continue
                    filtered.append(commit)
                commits = filtered

            for commit in commits:
                sha = commit.hexsha
                result.commits.append(
                    CommitNode(
                        sha=sha,
                        repo_id=self.repo_id,
                        properties={
                            "message": (commit.message or "").strip(),
                            "author": commit.author.name if commit.author else None,
                            "authored_date": commit.authored_datetime.astimezone(timezone.utc).isoformat(),
                        },
                    )
                )

                changed = _changed_paths(commit, boundary=sha in shallow)
                if changed is None:
                    unreadable += 1
                    changed = []
                for changed_path in changed:
                    # git already reports paths relative to the repo root
                    # with forward slashes — this must match how Module
                    # nodes are keyed (python/extractor.py's index_file:
                    # repo-relative path, not bare filename) or MODIFIES
                    # edges silently fail to resolve for any nested file.
                    module_name = changed_path
                    result.relationships.append(
                        Relationship(
                            source_label="Commit",
                            source_name=sha,
                            relationship_type="MODIFIES",
                            target_label="Module",
                            target_name=module_name,
                        )
                    )
        finally:
            repo.close()

        if unreadable:
            logger.warning(
                f"{self.repo_id}: {unreadable} commit(s) could not be read: their trees are missing from this "
                "clone (a partial clone, or a damaged one); recorded without MODIFIES edges (DevGraph never "
                "fetches them); after fetching them, run `devgraph rescan --full`"
            )
        return result


def _shallow_boundary(repo: Repo) -> set[str]:
    """The commits a shallow clone ends at (`.git/shallow`): their parents
    are not in the clone. Empty for a full clone."""
    try:
        return set(Path(repo.common_dir, "shallow").read_text(encoding="ascii").split())
    except OSError:
        return set()


def _shallow_digest(repo: Repo) -> str | None:
    """sha256 of `.git/shallow`, or None for a full clone: it changes when
    the clone is deepened or unshallowed."""
    try:
        data = Path(repo.common_dir, "shallow").read_bytes()
    except OSError:
        return None
    return hashlib.sha256(data).hexdigest()


def _changed_paths(commit, boundary: bool = False) -> list[str] | None:
    """Return file paths touched by a commit (diff against its first parent, or full tree for a root commit).

    A shallow clone's `boundary` commit is read like a root commit: its
    parents are not in the clone (git itself shows it without them), so every
    file it has counts as touched.

    Rename detection is off: a rename still yields both paths, and detecting it
    reads blobs a blobless partial clone lacks. None when a tree is missing
    (a `tree:0` partial clone), which the caller counts and logs.
    """
    if commit.parents and not boundary:
        try:
            diffs = commit.parents[0].diff(commit, no_renames=True)
        except GitCommandError:
            return None
    else:
        # Root commit: diff against the empty tree isn't directly exposed;
        # fall back to a tree walk. A tree that fails to traverse (missing
        # from a partial clone) is reported like a failed diff rather than
        # aborting the whole history sync.
        try:
            diffs = [d for d in commit.tree.traverse() if d.type == "blob"]
        except Exception:
            return None
        return [d.path for d in diffs]

    paths = set()
    for d in diffs:
        if d.a_path:
            paths.add(d.a_path)
        if d.b_path:
            paths.add(d.b_path)
    return list(paths)


def index_repo_history(engine, registry, repo_id: str, max_count: int | None = None) -> int:
    """Incrementally index git history for a registered repo and upsert into the graph.

    Args:
        engine: A GraphEngine instance.
        registry: A RepoRegistry instance (source of truth for repo_path/last_indexed_commit).
        repo_id: Repository ID — must already be registered.
        max_count: Optional cap for a first full scan.

    Returns:
        Number of new commits indexed.

    Raises:
        ValueError: If repo_id is not registered.
    """
    repo = registry.get(repo_id)
    if repo is None:
        raise ValueError(f"no such repo_id: {repo_id}")

    extractor = GitHistoryExtractor(repo_id, repo.path)
    result = extractor.extract_new_commits(since_sha=repo.last_indexed_commit, max_count=max_count)

    _upsert_extraction_result(engine, repo_id, result)

    if result.commits:
        registry.set_last_indexed_commit(repo_id, result.commits[-1].sha)

    return len(result.commits)


def _upsert_extraction_result(engine, repo_id: str, result: ExtractionResult, pace: _Pacer | None = None) -> None:
    """Write the Commit nodes, then their MODIFIES edges, CHUNK_ROWS per
    statement (MERGEs, so idempotent), `pace` called after each chunk."""
    for chunk in _chunks(result.commits):
        engine.upsert_nodes(
            [{"label": "Commit", "repo_id": repo_id, "name": c.sha, "properties": c.properties} for c in chunk]
        )
        if pace is not None:
            pace()
    for chunk in _chunks(result.relationships):
        engine.upsert_modifies(repo_id, [(rel.source_name, rel.target_name) for rel in chunk])
        if pace is not None:
            pace()


def _write_recency(engine, label: str, repo_id: str, rows: list[dict], overwrite: bool, pace: _Pacer) -> None:
    for chunk in _chunks(rows):
        engine.write_recency(label, repo_id, chunk, overwrite=overwrite)
        pace()


def _is_ancestor(repo: Repo, candidate_sha: str, rev_sha: str) -> bool:
    """Wrap `Repo.is_ancestor` so a pruned/garbage-collected SHA (or any other
    lookup failure) is treated as "not an ancestor" — i.e. routed to the
    reconcile path — never mistaken for the fast path.
    """
    try:
        return repo.is_ancestor(
            repo.commit(candidate_sha),
            repo.commit(rev_sha),
        )
    except Exception:
        return False


def _stage_module_recency(engine, repo_id: str, result: ExtractionResult, pace: _Pacer) -> None:
    """Ratchet Module recency from one extraction batch's own commits.

    min/max `authored_date` is computed only among *this batch's* commits —
    correct for the fast/initial path because a ratchet only ever needs to
    know "did this batch produce something more extreme than what's already
    staged," never the full history.
    """
    track_author = get_settings().git_recency_track_author
    commit_props = {c.sha: c.properties for c in result.commits}

    touched: dict[str, list[str]] = {}
    rows: list[dict] = []
    for rel in result.relationships:
        touched.setdefault(rel.target_name, []).append(rel.source_name)

    for module_name, shas in touched.items():
        dated = [
            (commit_props[sha]["authored_date"], sha) for sha in shas if sha in commit_props
        ]
        if not dated:
            continue
        min_iso = min(iso for iso, _ in dated)
        max_iso, max_sha = max(dated, key=lambda pair: pair[0])
        author = commit_props[max_sha].get("author") if track_author else None
        rows.append({"name": module_name, "file": None, "created_at": min_iso, "last_modified_at": max_iso,
                     "last_modified_by": author})
    _write_recency(engine, "Module", repo_id, rows, False, pace)


def _reconcile_module_recency(engine, repo_id: str, pace: _Pacer) -> None:
    """Recompute every tracked Module's recency from scratch (fresh Cypher
    aggregation over the full, now-reconciled Commit set) and overwrite via
    `set_recency` — the reconcile path's authoritative truth.
    """
    track_author = get_settings().git_recency_track_author
    rows = engine.run_cypher(
        "MATCH (c:Commit {repo_id: $repo_id})-[:MODIFIES]->(m:Module {repo_id: $repo_id}) "
        "WITH m, c ORDER BY c.authored_date ASC "
        "WITH m, collect(c) AS commits "
        "RETURN m.name AS module, commits[0].authored_date AS created_at, "
        "commits[-1].authored_date AS last_modified_at, "
        "commits[-1].author AS last_modified_by",
        {"repo_id": repo_id},
    )
    _write_recency(engine, "Module", repo_id, [
        {"name": row["module"], "file": None, "created_at": row["created_at"],
         "last_modified_at": row["last_modified_at"],
         "last_modified_by": row["last_modified_by"] if track_author else None}
        for row in rows
    ], True, pace)


def _current_py_files(engine, repo_id: str) -> set[str]:
    """Every `.py` file currently backing at least one Function/Class node."""
    rows = engine.run_cypher(
        "MATCH (n {repo_id: $repo_id}) WHERE (n:Function OR n:Class) "
        "AND n.file ENDS WITH '.py' "
        "RETURN DISTINCT n.file AS file",
        {"repo_id": repo_id},
    )
    return {row["file"] for row in rows if row["file"]}


def _apply_function_recency(
    engine, repo: Repo, repo_id: str, file_path: str, overwrite: bool
) -> Exception | None:
    """Blame `file_path` once and stage/set recency on each Function/Class
    node whose stored line range overlaps a blamed hunk.

    Only files that already have Function/Class nodes indexed are blamed at
    all — skip everything else (non-Python files, or Python files the
    indexer hasn't touched yet).

    Per entity, uses the *latest* overlapping hunk's date/author rather than
    calling stage_recency/set_recency once per overlapping hunk: the
    reconcile path uses `set_recency` (plain overwrite, no MAX-guard), so
    calling once per hunk in blame's line order would leave whichever hunk
    happens to be processed last as the final value — not necessarily the
    most recent one. Picking the max up front is correct for both paths.

    Returns the blame's exception when it fails (the caller logs failures
    once per sync), else None.
    """
    if not file_path.endswith(".py"):
        return

    entities = _file_entities(engine, repo_id, file_path)
    if not entities:
        return

    # Skip files git doesn't track (untracked/new files not yet committed):
    # `git blame` on them fails with "no such path in HEAD", which is noise
    # and, on the reconcile path, would otherwise log a warning per file.
    # There's no commit history to attribute recency from anyway.
    try:
        if not repo.git.ls_files("--error-unmatch", "--", file_path):
            return
    except Exception:
        return

    try:
        hunks = compute_function_recency(repo, file_path)
    except Exception as exc:
        return exc
    _write_entity_recency(engine, repo_id, file_path, entities, hunks, overwrite)
    return None


def _file_entities(engine, repo_id: str, file_path: str) -> list[dict]:
    """The Function and Class nodes of `file_path`, with their line ranges."""
    return engine.run_cypher(
        "MATCH (n {repo_id: $repo_id, file: $file_path}) WHERE n:Function OR n:Class "
        "RETURN labels(n) AS labels, n.name AS name, coalesce(n.owner, '') AS owner, "
        "n.start_line AS start_line, n.end_line AS end_line",
        {"repo_id": repo_id, "file_path": file_path},
    )


def _write_entity_recency(
    engine, repo_id: str, file_path: str, entities: list[dict], hunks: list, overwrite: bool
) -> None:
    """Stage/set each of `entities`' recency from the latest of the line
    hunks (`FunctionRecency`) overlapping its line range."""
    track_author = get_settings().git_recency_track_author
    rows: dict[str, list[dict]] = {"Function": [], "Class": []}

    for entity in entities:
        start_line, end_line = entity.get("start_line"), entity.get("end_line")
        if start_line is None or end_line is None:
            continue
        overlapping = [h for h in hunks if h.start_line <= end_line and h.end_line >= start_line]
        if not overlapping:
            continue
        latest = max(overlapping, key=lambda h: h.last_modified_at)
        label = "Function" if "Function" in entity["labels"] else "Class"
        rows[label].append({
            "name": entity["name"], "file": file_path, "owner": entity.get("owner") or "", "created_at": None,
            "last_modified_at": latest.last_modified_at,
            "last_modified_by": latest.last_modified_by if track_author else None,
        })
    # One statement per label: each row's node is its own (name, file,
    # owner), so their order does not matter.
    for label, label_rows in rows.items():
        engine.write_recency(label, repo_id, label_rows, overwrite=overwrite)


def _sync(
    engine, repo: Repo, repo_id: str, extractor: GitHistoryExtractor, mode: str, last: str | None,
    max_count: int | None, blame_failures: dict[str, Exception | None], pace: _Pacer,
) -> tuple[int, int]:
    """`sync_git_history`'s writes for `mode`: (commits indexed, commits
    deleted). Records each blamed file's failure in `blame_failures`."""
    if mode == "reconcile":
        # Full reachable-set walk, no cap — correctness matters more
        # than speed for what should be a rare event, and capping it
        # risks leaving real orphans undetected.
        result = extractor.extract_new_commits(since_sha=None, max_count=None)
        # Each commit's MODIFIES edges are written again, not added to: a
        # former shallow boundary keeps only the files it changed.
        engine.delete_commit_modifies(repo_id, [c.sha for c in result.commits])
        _upsert_extraction_result(engine, repo_id, result, pace)

        reachable_shas = {c.sha for c in result.commits}
        # Commit nodes are keyed on (repo_id, name) with the SHA stored
        # under `name`, not a separate `sha` property — see
        # GraphEngine.delete_commits's docstring.
        graphed = engine.run_cypher(
            "MATCH (c:Commit {repo_id: $repo_id}) RETURN c.name AS sha",
            {"repo_id": repo_id},
        )
        orphans = [row["sha"] for row in graphed if row["sha"] not in reachable_shas]
        engine.delete_commits(repo_id, orphans)

        _reconcile_module_recency(engine, repo_id, pace)
        for file_path in _current_py_files(engine, repo_id):
            blame_failures[file_path] = _apply_function_recency(engine, repo, repo_id, file_path, overwrite=True)
            pace()
        return len(result.commits), len(orphans)

    since_sha = None if mode == "initial" else last
    batch_max_count = max_count if mode == "initial" else None
    result = extractor.extract_new_commits(since_sha=since_sha, max_count=batch_max_count)
    _upsert_extraction_result(engine, repo_id, result, pace)
    _stage_module_recency(engine, repo_id, result, pace)

    touched_py_files = {
        rel.target_name for rel in result.relationships if rel.target_name.endswith(".py")
    }
    for file_path in touched_py_files:
        blame_failures[file_path] = _apply_function_recency(engine, repo, repo_id, file_path, overwrite=False)
        pace()
    return len(result.commits), 0


def _stamp_history_format(engine, repo_id: str) -> None:
    engine.run_cypher(
        "MATCH (r:Repository {repo_id: $repo_id}) SET r.history_format = $version",
        {"repo_id": repo_id, "version": HISTORY_FORMAT},
    )


def _log_blame_failures(repo_id: str, blame_failures: dict[str, Exception | None]) -> None:
    failed = sorted(path for path, exc in blame_failures.items() if exc is not None)
    if failed:
        # One line per sync: a blobless partial clone fails the blame of every file.
        logger.warning(
            f"{repo_id}: git blame failed for {len(failed)} file(s), recency skipped for them "
            f"(first {failed[0]!r}: {blame_failures[failed[0]]})"
        )


def _history_outdated(engine, repo_id: str) -> bool:
    """True when the graph holds the repository's commits written in a
    format older than HISTORY_FORMAT (an upgrade): the next sync migrates
    them (`_migrate_to_utc`). A graph without its commits needs no
    migration (its first sync writes the current format)."""
    rows = engine.run_cypher(
        "MATCH (r:Repository {repo_id: $repo_id}) "
        "RETURN coalesce(r.history_format, 1) >= $version "
        "OR NOT EXISTS { MATCH (:Commit {repo_id: $repo_id}) } AS current",
        {"repo_id": repo_id, "version": HISTORY_FORMAT},
    )
    return bool(rows) and not rows[0]["current"]


#: Labels whose git dates (`authored_date`, `created_at`, `last_modified_at`) a migration rewrites.
_DATED_LABELS = ("Commit", "Module", "Function", "Class")


def _utc(value: str | None) -> str | None:
    """An ISO date string in UTC (one with no offset read as UTC)."""
    if value is None:
        return None
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat()


def _migrate_to_utc(engine, repo: Repo, repo_id: str, pace: _Pacer, blame_failures: dict) -> None:
    """Rewrite history stored with its authors' UTC offsets (HISTORY_FORMAT
    1) in UTC, in place: no commit is read from git again, so a capped
    history stays capped and a long one takes seconds, not a re-walk.

    1. A `.py` file whose commits or recency carry more than one offset may have had
       its Functions' and Classes' recency picked by the offset strings, not
       the instants: it is blamed again (overwrite). Found from the offsets,
       before they are rewritten, so a migration cut short finds it again.
    2. Every date still not in UTC is rewritten, CHUNK_ROWS nodes at a
       time, until none is left. Each row converges on its own, so an
       interrupted migration resumes where it stopped.
    3. Module recency is aggregated again from the rewritten commits (its
       min/max were taken over the offset strings).

    `pace` is called between chunks and files; a stop leaves the stamp
    unset, and the next sync goes on from there."""
    offsets: dict[str, set[str]] = {}
    for row in engine.run_cypher(
        "MATCH (c:Commit {repo_id: $repo_id})-[:MODIFIES]->(m:Module {repo_id: $repo_id}) "
        "WHERE m.name ENDS WITH '.py' AND c.authored_date IS NOT NULL "
        "RETURN m.name AS file, collect(DISTINCT right(c.authored_date, 6)) AS offsets",
        {"repo_id": repo_id},
    ) + engine.run_cypher(
        # A capped history's blame also reaches commits the graph doesn't hold.
        "MATCH (n {repo_id: $repo_id}) WHERE (n:Function OR n:Class) AND n.file ENDS WITH '.py' "
        "AND n.last_modified_at IS NOT NULL "
        "RETURN n.file AS file, collect(DISTINCT right(n.last_modified_at, 6)) AS offsets",
        {"repo_id": repo_id},
    ):
        offsets.setdefault(row["file"], set()).update(row["offsets"])
    for file_path in sorted(f for f, seen in offsets.items() if len(seen) > 1):
        blame_failures[file_path] = _apply_function_recency(engine, repo, repo_id, file_path, overwrite=True)
        pace()
    for label in _DATED_LABELS:
        while True:
            rows = engine.run_cypher(
                f"MATCH (n:{label} {{repo_id: $repo_id}}) "
                "WHERE any(d IN [n.authored_date, n.created_at, n.last_modified_at] "
                "          WHERE d IS NOT NULL AND NOT d ENDS WITH '+00:00') "
                "RETURN elementId(n) AS id, n.authored_date AS a, n.created_at AS c, n.last_modified_at AS l "
                "LIMIT $limit",
                {"repo_id": repo_id, "limit": CHUNK_ROWS},
            )
            if not rows:
                break
            engine.run_cypher(
                "UNWIND $rows AS row MATCH (n) WHERE elementId(n) = row.id "
                "SET n.authored_date = row.a, n.created_at = row.c, n.last_modified_at = row.l",
                {"rows": [{"id": r["id"], "a": _utc(r["a"]), "c": _utc(r["c"]), "l": _utc(r["l"])} for r in rows]},
            )
            pace()
    _reconcile_module_recency(engine, repo_id, pace)


def sync_git_history(
    engine, registry, repo_id: str, max_count: int | None = None, force: bool = False,
    on_initial: Callable[[int], None] | None = None, between_chunks: Callable[[], bool] | None = None,
) -> dict:
    """Bring a repo's Commit graph and staged recency up to date with HEAD.

    Unlike `index_repo_history`, this is safe to call after history has been
    rewritten out from under a previous sync (rebase, reset, amend, branch
    switch to an unrelated branch) — it detects that case and reconciles
    instead of assuming append-only, linear history.

    Args:
        engine: A GraphEngine instance.
        registry: A RepoRegistry instance.
        repo_id: Repository ID — must already be registered.
        max_count: Optional cap on commits walked during a *first* full scan
            only (mirrors `extract_new_commits`'s `max_count`); ignored on
            the fast path and never applied during reconciliation, since an
            incomplete reconcile could leave real orphans undetected.
        force: When True, always do a full re-walk and reconcile, even if
            HEAD hasn't moved since the last sync. This is the escape hatch
            for repairing a graph whose MODIFIES edges were destroyed by a
            bug (e.g. the old replace_file_nodes blanket-delete) — the
            normal fast/noop path would otherwise never re-create them.
            A graph holding commits of an older `HISTORY_FORMAT` is
            migrated in place first, without reading git history again
            (`_migrate_to_utc`; mode `"upgraded"` when nothing else changed).
        on_initial: Called with the number of commits a *first* sync is about
            to read, before it reads them (the agent logs it: a first sync of
            a long history takes a while).
        between_chunks: Called between the batched writes (CHUNK_ROWS rows
            each) and the files blamed, at most every YIELD_EVERY_S: the
            agent lets waiting live batches run there
            (WatcherManager.yield_batch_lock). False stops the sync, HEAD
            unrecorded, so the next one does it again (every write is a
            MERGE or an idempotent recency write).

    Returns:
        A dict with `mode` (`"noop"`, `"upgraded"`, `"initial"`, `"fast"`, `"reconcile"`,
        or `"stopped"` when `between_chunks` stopped it), `commits_indexed`,
        and `commits_deleted`.

    Raises:
        ValueError: If repo_id is not registered.
        RepoRootUnavailable: The repository folder is missing or unreadable.
    """
    repo_record = registry.get(repo_id)
    if repo_record is None:
        raise ValueError(f"no such repo_id: {repo_id}")
    check_repo_root(repo_record.path)

    repo = open_repo(repo_record.path)
    try:
        try:
            head_sha = repo.head.commit.hexsha
        except (ValueError, TypeError):
            # Empty repo (no commits yet, unborn HEAD) -- a normal state for
            # a freshly-initialized repo, not an error. Nothing to sync.
            return {"mode": "noop", "commits_indexed": 0, "commits_deleted": 0}
        last = repo_record.last_indexed_commit
        if last is not None and not engine.run_cypher(
            "MATCH (c:Commit {repo_id: $repo_id, name: $sha}) RETURN c.name LIMIT 1",
            {"repo_id": repo_id, "sha": last},
        ):
            # The graph was wiped or replaced since that sync (the registry
            # outlives it): read the history again, as a first sync.
            last = None
        shallow = _shallow_digest(repo)
        # A shallow clone deepened (or unshallowed) since: commits read as
        # boundaries then, with every file as touched, have parents now.
        reshaped = last is not None and shallow != repo_record.last_indexed_shallow
        blame_failures: dict[str, Exception | None] = {}
        pace = _Pacer(between_chunks)
        upgraded = _history_outdated(engine, repo_id)
        if upgraded:
            try:
                _migrate_to_utc(engine, repo, repo_id, pace, blame_failures)
            except _Stopped:
                return {"mode": "stopped", "commits_indexed": 0, "commits_deleted": 0}
            _stamp_history_format(engine, repo_id)

        if last == head_sha and not force and not reshaped:
            _log_blame_failures(repo_id, blame_failures)
            return {"mode": "upgraded" if upgraded else "noop", "commits_indexed": 0, "commits_deleted": 0}

        if last is None:
            mode = "initial"
        elif force or reshaped or not _is_ancestor(repo, last, head_sha):
            mode = "reconcile"
        else:
            mode = "fast"

        if mode == "initial" and on_initial is not None:
            count = int(repo.git.rev_list("--count", "HEAD"))
            on_initial(count if max_count is None else min(count, max_count))

        extractor = GitHistoryExtractor(repo_id, repo_record.path)
        try:
            commits_indexed, commits_deleted = _sync(engine, repo, repo_id, extractor, mode, last, max_count,
                                                     blame_failures, pace)
        except _Stopped:
            return {"mode": "stopped", "commits_indexed": 0, "commits_deleted": 0}

        _log_blame_failures(repo_id, blame_failures)
        _stamp_history_format(engine, repo_id)
        registry.set_last_indexed_commit(repo_id, head_sha, shallow)
        from devgraph.indexer.dispatch import sync_git_provider

        sync_git_provider(engine, repo_id, Path(repo_record.path))  # the schema's git relationships follow history
        return {"mode": mode, "commits_indexed": commits_indexed, "commits_deleted": commits_deleted}
    finally:
        repo.close()
