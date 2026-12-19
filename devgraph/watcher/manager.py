"""File and git change watcher for registered repositories.

Watches only paths obtained from RepoRegistry (explicit allowlist, never arbitrary paths).
Debounces events and invokes a callback with the set of changed file paths.
"""

from __future__ import annotations

import errno
import functools
import logging
import os
import sys
import threading
import time
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from watchdog.events import (
    FileCreatedEvent,
    FileDeletedEvent,
    FileModifiedEvent,
    FileMovedEvent,
    FileSystemEvent,
    FileSystemEventHandler,
)
from watchdog.observers import Observer
from watchdog.observers.api import ObservedWatch

from devgraph.config import get_settings
from devgraph.indexer.dispatch import is_ignored_path
from devgraph.indexer.gitignore import IGNORE_FILES, is_gitignored
from devgraph.indexer.manifests import is_restore_output
from devgraph.indexer.walk import (
    _junction_inside,
    forget_manifests,
    indexable_paths_under,
    is_build_manifest,
    is_build_output,
    is_ignored_dir_name,
)
from devgraph.registry.store import RepoRegistry, RepoRecord
from devgraph.source_control import GIT, provider_for

logger = logging.getLogger(__name__)

#: `threading.Timer`'s signature: (interval_s, function) -> a startable,
#: cancellable timer with a `daemon` attribute. Injected by tests.
TimerFactory = Callable[[float, Callable[[], None]], Any]

#: How long a reconcile waits before retrying a top-level folder it couldn't
#: watch; after the last, it gives up until the next top-level change.
RECONCILE_RETRY_DELAYS_S = (0.5, 1.0, 2.0, 4.0)

#: Failed `observer.schedule` calls one reconcile run makes before leaving the
#: rest to its retry: a persistent failure must not be repeated per folder.
MAX_SCHEDULE_FAILURES_PER_RECONCILE = 3

def _inotify_supported() -> bool:
    """Linux, with the watchdog internals devgraph/watcher/inotify.py needs."""
    if not sys.platform.startswith("linux"):
        return False
    from devgraph.watcher import inotify

    if not inotify.SUPPORTED:
        logger.warning("This watchdog lacks the internals DevGraph's inotify watch needs; watching per folder")
    return inotify.SUPPORTED

#: How soon after the kernel's inotify queue overflowed its catch-up runs:
#: long enough for the burst that overflowed it to end.
OVERFLOW_CATCH_UP_DELAY_S = 2.0

#: How long after `.git/index.lock` is released a HEAD or ref change still
#: counts as part of the same git operation (W6).
GIT_LOCK_WINDOW_S = 5.0

#: How long `WatcherManager.stop` waits, by default, for a batch, catch-up or git-history
#: sync already running. The timer threads are daemons, so a job slower than
#: this (a hung database) cannot hold shutdown hostage.
STOP_WAIT_S = 3.0

#: How long `WatcherManager.yield_batch_lock` leaves the batch lock free: a
#: thread already waiting for it wakes and takes it well within this.
YIELD_S = 0.01

#: `since` for the start catch-up of a repository never indexed: everything
#: is due, and a missing or unstamped index format makes it a full scan.
NEVER_INDEXED = datetime.fromtimestamp(0, timezone.utc)


def _is_relevant_git_state_path(path: Path) -> bool:
    """Whether a path under `.git/` actually represents git *history* state.

    The non-recursive watch on `.git/` itself (see `_start_single`) is
    scheduled on the whole directory because watchdog can't filter by
    filename at schedule time, so it delivers events for every direct child
    -- not just `HEAD`/`packed-refs`. Files like `index`, `COMMIT_EDITMSG`,
    or `FETCH_HEAD` churn on routine operations (`git status` rewrites
    `index`'s stat-cache on essentially every call) without any history
    actually changing; reacting to those was firing a full
    `sync_git_history()` for no reason on every such call. `refs/heads/*`
    (branch tips) come through the separate recursive watch on that
    subdirectory and are always relevant.
    """
    return path.name in {"HEAD", "packed-refs"} or "refs" in path.parts


class _GitStateEventHandler(FileSystemEventHandler):
    """Handles git state changes (.git/HEAD, .git/refs) with debouncing.

    Also tells the manager when the burst that moved HEAD or a ref began (W6):
    checkout, pull, merge, reset and stash take `.git/index.lock` before they
    write files, so the burst starts at that lock's creation. A lock counts
    only when it was created before the HEAD/ref event and was still held, or
    released no more than `GIT_LOCK_WINDOW_S` before it: an IDE's `git status`
    takes the same lock without moving HEAD.
    """

    def __init__(
        self,
        repo_id: str,
        debounce_ms: int,
        on_burst: Callable[[str, float | None], None],
        *,
        timer_factory: TimerFactory = threading.Timer,
        now: Callable[[], float] = time.time,
        relevant: Callable[[Path], bool] = _is_relevant_git_state_path,
    ) -> None:
        self._repo_id = repo_id
        self._debounce_ms = debounce_ms
        self._on_burst = on_burst
        self._relevant = relevant
        self._timer_factory = timer_factory
        self._now = now
        self._debounce_timer: Any = None
        self._lock = threading.Lock()
        # The newest index.lock: when it was created, and released (None
        # while held). Both None when there is no record.
        self._lock_created: float | None = None
        self._lock_released: float | None = None
        # The pending burst's start, from a lock that preceded its HEAD/ref event.
        self._burst_start: float | None = None
        self._closed = False

    def on_modified(self, event: FileModifiedEvent) -> None:  # type: ignore[override]
        """Record git state change and set debounce timer."""
        if not event.is_directory and self._relevant(Path(str(event.src_path))):
            self._state_changed()

    def on_created(self, event: FileCreatedEvent) -> None:  # type: ignore[override]
        """Record git state change and set debounce timer."""
        if event.is_directory:
            return
        path = Path(str(event.src_path))
        if path.name == "index.lock":
            with self._lock:
                self._lock_created, self._lock_released = self._now(), None
        if self._relevant(path):
            self._state_changed()

    def on_deleted(self, event: FileDeletedEvent) -> None:  # type: ignore[override]
        """Record git state change and set debounce timer."""
        if event.is_directory:
            return
        path = Path(str(event.src_path))
        if path.name == "index.lock":
            self._lock_was_released()
        if self._relevant(path):
            self._state_changed()

    def on_moved(self, event: FileMovedEvent) -> None:  # type: ignore[override]
        """Record git state change and set debounce timer."""
        if event.is_directory:
            return
        if Path(str(event.src_path)).name == "index.lock":
            self._lock_was_released()  # renamed onto `index`
        if self._relevant(Path(str(event.src_path))) or self._relevant(Path(str(event.dest_path))):
            self._state_changed()

    def _lock_was_released(self) -> None:
        with self._lock:
            if self._lock_created is not None and self._lock_released is None:
                self._lock_released = self._now()

    def _state_changed(self) -> None:
        """A HEAD/ref event: tie it to the lock that preceded it, if any, and
        restart the debounce."""
        t_h = self._now()
        with self._lock:
            created, released = self._lock_created, self._lock_released
            if released is not None and t_h - released > GIT_LOCK_WINDOW_S:
                self._lock_created = self._lock_released = None  # too old to matter
            elif created is not None and created < t_h:
                self._burst_start = created if self._burst_start is None else min(self._burst_start, created)
            self._reset_debounce()

    def _reset_debounce(self) -> None:
        """Reset the debounce timer. Must hold _lock.

        No maximum wait here, unlike file batches: a rebase or a long
        checkout moves refs for as long as it runs, and a catch-up in the
        middle of it would read a half-done working tree."""
        if self._debounce_timer:
            self._debounce_timer.cancel()
        if self._closed:
            return

        self._debounce_timer = self._timer_factory(
            self._debounce_ms / 1000.0,
            self._fire_change,
        )
        self._debounce_timer.daemon = True
        self._debounce_timer.start()

    def close(self) -> None:
        """Drop a pending burst: the next start's catch-up and sync cover it."""
        with self._lock:
            self._closed = True
            if self._debounce_timer:
                self._debounce_timer.cancel()
                self._debounce_timer = None

    def _fire_change(self) -> None:
        """Invoke the callback with the repo_id and the burst's start."""
        with self._lock:
            if self._closed:
                return  # fired just as close() ran
            self._debounce_timer = None
            burst_start, self._burst_start = self._burst_start, None
        # Invoke callback outside lock to avoid deadlock
        self._on_burst(self._repo_id, burst_start)


#: How a partly-watched repository's issue starts: its watch is running, but
#: an inotify limit kept a folder created since from being watched.
#: `status`, `doctor` and the dashboard tell it from a watch that never
#: started (see `is_partly_watched`).
PARTLY_WATCHED = "partly watched: "


def is_partly_watched(issue: object) -> bool:
    """Whether a repository issue is a partial watch, not a failed one (an
    issue read back from repo_issues.json may be any JSON value)."""
    return str(issue).startswith(PARTLY_WATCHED)


def _watch_problem(error: Exception, prefix: str = "watching unavailable: ") -> str:
    """The issue `status`, `doctor` and the dashboard show for a repository
    that couldn't be watched (or, with `PARTLY_WATCHED`, only partly)."""
    if isinstance(error, OSError) and error.errno == errno.EMFILE:
        return (
            f"{prefix}inotify limit reached (too many inotify instances, "
            "fs.inotify.max_user_instances, or open files); restart the agent once others are closed"
        )
    if isinstance(error, OSError) and error.errno == errno.ENOSPC:
        return (
            f"{prefix}inotify limit reached (too many watched folders, "
            "fs.inotify.max_user_watches); raise it, then restart the agent"
        )
    return f"{prefix}{error}"


def _discard_observer(observer: Any) -> None:
    """Stop an observer whose start failed part-way, and wait for it: its
    stop stops and joins every emitter that did start, closing their watches."""
    _forget_closed_handles(observer)
    observer.stop()
    if observer.is_alive():
        observer.join(timeout=5)


def _debounce_s(debounce_ms: int, max_wait_ms: int | None, waited_s: float) -> float:
    """The next debounce timer's interval: the debounce, cut short so a
    batch whose first event came `waited_s` ago fires no later than
    `max_wait_ms` after it. Without that cap, events arriving faster than the
    debounce would hold the batch back for as long as they kept coming."""
    interval = debounce_ms / 1000.0
    if max_wait_ms is None:
        return interval
    return max(0.0, min(interval, max_wait_ms / 1000.0 - waited_s))


class _RootEventRouter(FileSystemEventHandler):
    """The root watch's one handler: an event under `.git` (only the git
    state is watched there) goes to the git handler, any other to the file
    handler, so a source file named HEAD or a folder named refs is a file."""

    def __init__(self, files: FileSystemEventHandler, git: FileSystemEventHandler | None, git_dir: Path) -> None:
        self._files = files
        self._git = git
        self._git_prefix = str(git_dir) + os.sep

    def _in_git(self, raw: Any) -> bool:
        path = os.fsdecode(raw) if raw else ""
        return path.startswith(self._git_prefix) or path == self._git_prefix[:-1]

    def dispatch(self, event: FileSystemEvent) -> None:
        if self._in_git(event.src_path) or self._in_git(getattr(event, "dest_path", "")):
            if self._git is not None:
                self._git.dispatch(event)
            return
        self._files.dispatch(event)


def _forget_closed_handle(emitter: Any) -> None:
    """Before a stopped emitter is stopped again (unscheduled, or by its
    observer's stop): watchdog's Windows emitter closes its directory handle
    in stop() (which it calls itself when its folder is deleted) but keeps
    the value, and a second stop() would close it again, by then perhaps
    another object's handle, which can crash the process. The stopped event
    is set just before that close, so it says the handle is (being) closed
    even while the thread is still winding down. No-op for other emitters."""
    if emitter.stopped_event.is_set() and getattr(emitter, "_whandle", None):
        emitter._whandle = None


def _forget_closed_handles(observer: Any) -> None:
    """`_forget_closed_handle` for each of the observer's emitters."""
    for emitter in list(getattr(observer, "_emitter_for_watch", {}).values()):
        _forget_closed_handle(emitter)


class WatcherManager:
    """Manages file watchers for active, watch-enabled repositories.

    Only watches paths explicitly registered in RepoRegistry.
    Collects file change/deletion events over a debounce window and invokes
    a callback with the repo_id, changed paths, and deleted paths.
    """

    def __init__(
        self,
        registry: RepoRegistry,
        on_changes: Callable[[str, set[Path], set[Path]], None],
        on_git_state_changed: Callable[[str], None] | None = None,
        *,
        timer_factory: TimerFactory = threading.Timer,
        reconcile_delay_s: float = 0.2,
        on_catch_up: Callable[..., None] | None = None,
        git_catch_up_delay_s: float = 2.0,
        now: Callable[[], float] = time.time,
        root_watch: bool | None = None,
        on_removed: Callable[[str], None] | None = None,
    ) -> None:
        """Initialize the watcher manager.

        Args:
            registry: RepoRegistry instance to read allowed repos from.
            on_changes: Callback(repo_id, changed_paths, deleted_paths)
                invoked when the debounce interval elapses.
            on_git_state_changed: Optional callback(repo_id) invoked when git
                state changes (.git/HEAD, .git/refs, etc.).
            timer_factory: Builds the debounce and reconcile timers.
            reconcile_delay_s: How long a top-level watch reconcile waits to
                coalesce the events that asked for it.
            on_catch_up: Optional callback(repo_id, since, reason) that
                catches up on changes made since `since` (W5). It runs under
                the repo's batch lock: when watching starts (reason "start"),
                after a git operation ("git"), and when asked through
                `request_catch_up` ("retry"). It returns False when it
                failed; then the git-history sync that follows it is skipped.
            git_catch_up_delay_s: How long after a git burst its catch-up runs.
            now: The wall clock, in seconds; tests inject it.
            root_watch: Watch each repository with one recursive watch on
                its root, not one per top-level folder. See `_start_single`.
                By default, on Linux when watchdog has the internals it needs.
            on_removed: Optional callback(repo_id) for a repo that `refresh`
                stopped watching because it is no longer registered. It runs
                on its own thread under the repo's batch lock, so after any
                job of that repo still running (`devgraph remove` deletes the
                graph from another process, maybe under a running batch) and
                before any that waits; those find the repo gone and write
                nothing. Not run once `stop` has begun.
        """
        self._registry = registry
        self._on_changes = on_changes
        self._on_git_state_changed = on_git_state_changed
        self._observers: dict[str, Observer] = {}  # type: ignore[valid-type]
        self._handlers: dict[str, _RepoEventHandler] = {}
        self._git_handlers: dict[str, _GitStateEventHandler] = {}
        self._debounce_ms = get_settings().watch_debounce_ms
        self._max_wait_ms = get_settings().watch_max_wait_ms
        self._lock = threading.Lock()
        # Track repos with path issues (e.g. missing directory) so they don't
        # crash the whole watcher. Maps repo_id -> error message.
        self._repo_issues: dict[str, str] = {}
        # Guards _repo_issues alone (innermost): an emitter reports problems
        # from watchdog's reader thread, where taking _lock could deadlock.
        self._issues_lock = threading.Lock()
        self._timer_factory = timer_factory
        self._reconcile_delay_s = reconcile_delay_s
        self._root_watch = _inotify_supported() if root_watch is None else root_watch
        # Top-level directory watches per repo: path -> (watch, the directory's
        # identity when scheduled). The root's own non-recursive watch is not
        # listed; it is never reconciled. Empty with `root_watch`.
        self._watches: dict[str, dict[Path, tuple[ObservedWatch, tuple[int, int] | None]]] = {}
        # With `root_watch`: each repo's one recursive watch on its root.
        self._root_watches: dict[str, ObservedWatch] = {}
        # One per repo, created on demand and never dropped, so a handler
        # recreated by stop/start or refresh shares it with run_exclusive (W4).
        self._batch_locks: dict[str, threading.Lock] = {}
        # The thread running a `run_exclusive` job, per repo, so only it
        # yields that repo's lock (`yield_batch_lock`).
        self._exclusive_owners: dict[str, int] = {}
        # Repos whose git state sync is running (maybe yielding its lock),
        # and those of them asked to run it again (`_sync_git_state`).
        self._git_syncing: set[str] = set()
        self._git_resync: set[str] = set()
        # Guards the reconcile bookkeeping below and _stopping. Handlers take
        # it (never _lock); it is never held while calling into an observer.
        self._reconcile_lock = threading.Lock()
        self._reconcile_pending: dict[str, Any] = {}
        self._reconcile_running: set[str] = set()
        # Top-level names deleted or moved away since the last reconcile began.
        self._reconcile_gone: dict[str, set[str]] = {}
        # Consecutive reconcile runs that couldn't watch every folder.
        self._reconcile_retries: dict[str, int] = {}
        self._stopping = False
        self._on_catch_up = on_catch_up
        self._on_removed = on_removed
        self._git_catch_up_delay_s = git_catch_up_delay_s
        self._now = now
        # Guards the catch-up bookkeeping below. Never held while taking
        # _lock or a batch lock, so request_catch_up can be called from
        # inside a batch.
        self._catch_up_lock = threading.Lock()
        # repo_id -> [earliest since, reason, timer, its delay]
        self._catch_up_pending: dict[str, list[Any]] = {}
        # repo_id -> the start-of-watching catch-up's timer, until it fires.
        self._start_catch_ups: dict[str, Any] = {}
        self._catch_up_stopped = False

    def start(self) -> None:
        """Start watchers for all active, watch-enabled repos.
        
        Repos with invalid paths are logged as warnings and skipped;
        other repos continue normally so one bad path doesn't crash the whole watcher.
        """
        with self._reconcile_lock:
            self._stopping = False
        with self._catch_up_lock:
            self._catch_up_stopped = False
        with self._lock:
            repos = self._registry.list_repos(active_only=True)
            repos_to_watch = [r for r in repos if r.watch_enabled]
            for repo in repos_to_watch:
                self._start_single(repo, index_if_never=True)

    def stop(self, timeout: float = STOP_WAIT_S) -> None:
        """Stop all watchers and clean up.

        Pending reconciles are cancelled, and one that is running finishes
        without queueing anything. Pending debounces and catch-ups are
        cancelled; the changes they held are left for the next start's
        catch-up. A batch or catch-up (and its git-history sync) that is
        running is waited for, up to `timeout`: callers close the graph
        engine next. A job still running then (say the first git-history sync
        of a large repository, which reads its whole history in one job) is
        left running: stop returns, and the engine's close refuses that job
        new sessions and waits, within its own bound, for its open one.
        """
        with self._reconcile_lock:
            self._stopping = True
            timers = list(self._reconcile_pending.values())
            self._reconcile_pending.clear()
            self._reconcile_gone.clear()
        with self._catch_up_lock:
            self._catch_up_stopped = True
            timers += [entry[2] for entry in self._catch_up_pending.values()]
            timers += list(self._start_catch_ups.values())
            self._catch_up_pending.clear()
            self._start_catch_ups.clear()
        for timer in timers:
            timer.cancel()
        with self._lock:
            for repo_id, observer in self._observers.items():
                if observer.is_alive():
                    _forget_closed_handles(observer)
                    observer.stop()
                    observer.join(timeout=5)
            for handler in self._handlers.values():
                handler.close()
            for git_handler in self._git_handlers.values():
                git_handler.close()
            self._observers.clear()
            self._handlers.clear()
            self._git_handlers.clear()
            self._watches.clear()
            self._root_watches.clear()
            batch_locks = list(self._batch_locks.values())
        # Every job that writes the graph runs under its repo's batch lock and,
        # once there, checks the flags set above, so holding each lock once
        # means no watcher job is still running and none will start.
        deadline = time.monotonic() + timeout
        for lock in batch_locks:
            if lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
                lock.release()
            else:
                logger.info("a watcher job was still running %.1f s after stop", timeout)
                break

    def run_exclusive(self, repo_id: str, fn: Callable[[], Any]) -> Any:
        """Run `fn` under the repo's batch lock, so it never interleaves with
        a live batch, unless it yields the lock (`yield_batch_lock`). `_lock`
        is held only to look the lock up."""
        with self._lock:
            lock = self._batch_locks.setdefault(repo_id, threading.Lock())
        with lock:
            me = threading.get_ident()
            self._exclusive_owners[repo_id] = me
            try:
                return fn()
            finally:
                if self._exclusive_owners.get(repo_id) == me:
                    del self._exclusive_owners[repo_id]

    def yield_batch_lock(self, repo_id: str) -> bool:
        """From a long `run_exclusive` job of `repo_id` on this thread (a
        first git-history sync): release the repo's batch lock for
        YIELD_S, so the live batches and jobs waiting for it run, then take
        it back. False once the watcher is stopping or the repository is no
        longer watched or registered (a removal's purge may have run during
        the yield): the job should end, as a job does that finds those when
        it takes the lock. On a thread running no such job, nothing is
        released."""
        with self._lock:
            lock = self._batch_locks.get(repo_id)
        me = threading.get_ident()
        if lock is not None and self._exclusive_owners.get(repo_id) == me:
            del self._exclusive_owners[repo_id]
            lock.release()
            try:
                time.sleep(YIELD_S)
            finally:
                lock.acquire()
                self._exclusive_owners[repo_id] = me
        return self._git_sync_wanted(repo_id)

    def _git_sync_wanted(self, repo_id: str) -> bool:
        """Whether a git-history sync of `repo_id` may write: the watcher is
        not stopping and the repository is still watched and registered."""
        return not (
            self._catch_up_stopped or repo_id not in self._git_handlers or self._registry.get(repo_id) is None
        )

    def _sync_git_state(self, repo_id: str) -> None:
        """`on_git_state_changed`, one at a time per repository: called while
        one is yielding its lock (a catch-up that ran then), it asks that
        one to run again once it ends, which then reads the commits made
        meanwhile, instead of syncing the same history under it."""
        if repo_id in self._git_syncing:
            self._git_resync.add(repo_id)
            return
        self._git_syncing.add(repo_id)
        try:
            while self._git_sync_wanted(repo_id):
                self._git_resync.discard(repo_id)
                self._on_git_state_changed(repo_id)
                if repo_id not in self._git_resync:
                    return
        finally:
            self._git_syncing.discard(repo_id)
            self._git_resync.discard(repo_id)

    def request_catch_up(self, repo_id: str, since: datetime, delay_s: float, reason: str = "retry") -> None:
        """Run `on_catch_up(repo_id, since)` in `delay_s`, under the repo's
        batch lock. Requests made before it runs coalesce: the earliest
        `since` is kept, and so is the pending timer, unless the new request
        asks for a shorter delay than it did (the health loop's immediate
        retry replaces a failure's 30 s one).

        Never takes `_lock` or a batch lock: `RepoSync.on_changes` calls it
        from inside a batch.
        """
        if self._on_catch_up is None:
            return
        with self._catch_up_lock:
            if self._catch_up_stopped:
                return
            entry = self._catch_up_pending.get(repo_id)
            if entry is not None:
                since = min(entry[0], since)
                if entry[1] == "git":
                    reason = "git"
                if delay_s >= entry[3]:
                    entry[0], entry[1] = since, reason
                    return
                entry[2].cancel()
            timer = self._timer_factory(delay_s, lambda: self._run_requested_catch_up(repo_id))
            timer.daemon = True
            self._catch_up_pending[repo_id] = [since, reason, timer, delay_s]
            timer.start()

    def _run_requested_catch_up(self, repo_id: str) -> None:
        with self._catch_up_lock:
            entry = self._catch_up_pending.pop(repo_id, None)
            if entry is None or self._catch_up_stopped:
                return
        since, reason = entry[0], entry[1]

        def run() -> None:
            if self._catch_up_stopped:
                return
            self._catch_up_then_sync(repo_id, since, reason)

        self.run_exclusive(repo_id, run)

    def _catch_up_then_sync(self, repo_id: str, since: datetime, reason: str) -> None:
        """Catch up, then sync git history, in one job under the batch lock.

        The sync runs after every catch-up (start, git, retry) of a repo with
        a `.git` folder, not only after a git burst's: that job is cancelled
        by a stop or pause within its delay, and a commit made while nothing
        was watching has no burst at all. It runs after the catch-up, so every
        file git wrote has its nodes (the recency writes only annotate nodes
        that exist), and not after a failed one (`on_catch_up` returned
        False): a fast-mode sync never looks at its commits again, so it
        waits for the retry. With HEAD where the last sync left it, the sync
        does nothing.
        """
        ok = self._on_catch_up(repo_id, since, reason)
        if ok is not False and self._on_git_state_changed is not None and repo_id in self._git_handlers:
            self._sync_git_state(repo_id)

    def _start_catch_up(self, repo_id: str, snapshot: datetime | None, index_if_never: bool = False) -> None:
        """The catch-up when watching starts, on its own thread (W5).

        `snapshot` is `last_indexed` as read before the observer started, so
        a live batch that wins the batch lock first cannot raise it past
        edits made while nothing was watching. A None snapshot is re-read
        under the lock: a registration in this process may just have
        finished its first scan under the same lock.

        A repository still never indexed then gets a catch-up from
        `NEVER_INDEXED` when `index_if_never` (watching started with the
        agent, so a first scan cut by its last shutdown is repaired). Not for
        one registered while the agent runs: `devgraph add` in another
        process may be scanning it right now.
        """
        with self._catch_up_lock:
            self._start_catch_ups.pop(repo_id, None)
            if self._catch_up_stopped:
                return

        def run() -> None:
            if self._catch_up_stopped:
                return  # paused while waiting for the lock
            since = snapshot if snapshot is not None else self._last_indexed(repo_id)
            if since is None:
                if not index_if_never:
                    logger.info('DevGraph hasn\'t indexed %s yet; run "devgraph rescan %s"', repo_id, repo_id)
                    return
                logger.info("DevGraph hasn't finished indexing %s; indexing it in full", repo_id)
                since = NEVER_INDEXED
            self._catch_up_then_sync(repo_id, since, "start")

        self.run_exclusive(repo_id, run)

    def _last_indexed(self, repo_id: str) -> datetime | None:
        repo = self._registry.get(repo_id)
        if repo is None or not repo.last_indexed:
            return None
        return datetime.fromisoformat(repo.last_indexed)

    def _on_git_burst(self, repo_id: str, burst_start: float | None) -> None:
        """A git burst's debounce fired: catch up from the start of the burst
        (or `last_indexed`) shortly, to repair events the OS dropped (W6),
        then sync git history in the same job, under the batch lock. Without
        a catch-up (none wired, or a never-indexed repo) the sync runs now,
        under the batch lock, so a stop waits for it or it never starts."""
        with self._catch_up_lock:
            if self._catch_up_stopped:
                return  # the next start's catch-up and sync cover it
        if self._on_catch_up is not None:
            last = self._last_indexed(repo_id)
            if last is not None:
                since = last
                if burst_start is not None:
                    since = min(last, datetime.fromtimestamp(burst_start, timezone.utc))
                self.request_catch_up(repo_id, since, self._git_catch_up_delay_s, "git")
                return
        if self._on_git_state_changed is not None:
            def run() -> None:
                if self._catch_up_stopped or repo_id not in self._git_handlers or self._registry.get(repo_id) is None:
                    return  # stopped (or the repo unwatched or removed) while waiting for the lock
                self._sync_git_state(repo_id)

            self.run_exclusive(repo_id, run)

    def refresh(self) -> None:
        """Rebuild watcher set by re-reading the registry.

        Called when the registry changes (add/remove/enable/disable).
        Skips repos with invalid paths (already logged as warnings).
        """
        with self._lock:
            # Get current state
            current_ids = set(self._observers.keys())
            repos = self._registry.list_repos(active_only=True)
            desired_ids = {r.repo_id for r in repos if r.watch_enabled}

            # Stop watchers for repos that are no longer active/watch-enabled
            for repo_id in current_ids - desired_ids:
                self._stop_single(repo_id)
                if self._on_removed is not None and self._registry.get(repo_id) is None:
                    self._start_purge(repo_id)
            # ...and forget their issues, including those of repos that never
            # started (a missing folder, an inotify limit).
            with self._issues_lock:
                for repo_id in set(self._repo_issues) - desired_ids:
                    del self._repo_issues[repo_id]

            # Start watchers for new repos
            for repo in repos:
                if repo.repo_id in (desired_ids - current_ids):
                    self._start_single(repo)

    def _start_purge(self, repo_id: str) -> None:
        """Run `on_removed` for a repo no longer registered, on its own thread
        under the batch lock (see `__init__`)."""
        def purge() -> None:
            if self._catch_up_stopped or self._registry.get(repo_id) is not None:
                return  # stopping, or registered again while waiting for the lock
            self._on_removed(repo_id)

        def run() -> None:
            try:
                self.run_exclusive(repo_id, purge)
            except Exception:
                logger.warning("couldn't delete the graph data %s left after its removal", repo_id, exc_info=True)

        timer = self._timer_factory(0.0, run)
        timer.daemon = True
        timer.start()

    def _start_single(self, repo: RepoRecord, index_if_never: bool = False) -> None:
        """Start a watcher for a single repo. Must hold _lock.

        `index_if_never`: see `_start_catch_up`.
        
        Logs and caches errors for repos with invalid paths; does not raise.
        This allows other repos to continue watching normally.
        """
        if repo.repo_id in self._observers:
            return  # Already watching

        # Validate path exists before attempting to watch
        if not repo.path.exists() or not repo.path.is_dir():
            error_msg = f"path does not exist or is not a directory: {repo.path}"
            with self._issues_lock:
                self._repo_issues[repo.repo_id] = error_msg
            logger.warning(
                f"Skipping watcher for {repo.repo_id}: {error_msg}"
            )
            return

        handler = _RepoEventHandler(
            repo.repo_id,
            repo.path,
            self._debounce_ms,
            self._on_changes,
            timer_factory=self._timer_factory,
            batch_lock=self._batch_locks.setdefault(repo.repo_id, threading.Lock()),
            request_reconcile=None if self._root_watch else self._request_reconcile,
            request_rewatch=self._request_reconcile if self._root_watch else None,
            request_catch_up=self.request_catch_up,
            max_wait_ms=self._max_wait_ms,
        )
        # Watch the history state its source control keeps on disk: git's
        # .git/HEAD and .git/refs if .git exists as a directory (not when .git
        # is a file: a linked git worktree's gitdir: ... pointer), a TFVC local
        # workspace's $tf folder (see devgraph/source_control/).
        git_dir = repo.path / ".git"
        provider = provider_for(repo)
        state = provider.state_watch(repo.path) if (self._on_git_state_changed or self._on_catch_up) else None
        git_handler: _GitStateEventHandler | None = None
        if state is not None:
            git_handler = _GitStateEventHandler(
                repo.repo_id,
                self._debounce_ms,
                self._on_git_burst,
                timer_factory=self._timer_factory,
                now=self._now,
                relevant=state.relevant,
            )
        is_git = provider.kind == GIT
        observer = self._new_observer(repo.repo_id, repo.path, watch_git=git_handler is not None and is_git)
        root_watch: ObservedWatch | None = None
        watches: dict[Path, tuple[ObservedWatch, tuple[int, int] | None]] = {}
        try:
            if self._root_watch:
                # Linux: one recursive watch on the root, whose emitter leaves
                # the folders full_scan skips (IGNORED_DIR_NAMES, .gitignore)
                # out of the kernel watch (see devgraph/watcher/inotify.py).
                # watchdog opens an inotify instance per watch, and Linux
                # allows 128 per user, so one per top-level folder (below) ran
                # out on a repository with ~100 of them. The git state below
                # rides on the same instance, so a repository costs one. One
                # instance also pairs a move between two top-level folders.
                root_watch = observer.schedule(
                    _RootEventRouter(handler, git_handler if is_git else None, git_dir), str(repo.path), recursive=True
                )
                if git_handler is not None and not is_git:
                    for folder, recursive in state.folders:
                        observer.schedule(git_handler, str(folder), recursive=recursive)
            else:
                # Elsewhere, don't hand watchdog a single recursive watch on
                # repo.path: that puts every file under .venv/.git/build/etc
                # under OS-level notification too, alongside the repo's
                # actual (much smaller) source tree. On Windows in particular,
                # a directory that busy can overflow ReadDirectoryChangesW's
                # notification buffer, which silently drops ALL pending events
                # for the watch -- including ones for real source edits -- so
                # the graph looks "live" but quietly stops picking up changes.
                # Watch the root non-recursively (for root-level files) plus
                # each non-ignored top-level subdirectory recursively,
                # mirroring full_scan's IGNORED_DIR_NAMES exclusions.
                observer.schedule(handler, str(repo.path), recursive=False)
                watches = {
                    child: self._schedule_dir(observer, handler, child)
                    for child in sorted(self._desired_dirs(repo.path))
                }
                if git_handler is not None:
                    # For git: a non-recursive watch on .git itself (catches HEAD,
                    # packed-refs) and on .git/refs (refs/stash: `git stash pop`
                    # moves neither HEAD nor a branch), and a recursive one on
                    # .git/refs/heads. Remote-tracking refs and tags stay unwatched,
                    # so a background fetch triggers nothing. (The root watch
                    # covers the same three, see folder_filter.ignored_folder_filter.)
                    for folder, recursive in state.folders:
                        observer.schedule(git_handler, str(folder), recursive=recursive)

            # Read before the observer starts (W5): see _start_catch_up.
            snapshot = self._last_indexed(repo.repo_id) if self._on_catch_up is not None else None
            # Any old issue is cleared before the start, not after it: the new
            # watch can report one (a limit) as soon as it runs.
            with self._issues_lock:
                self._repo_issues.pop(repo.repo_id, None)
            observer.start()
        except Exception as e:
            # Whatever did start (emitters, their inotify instances) is
            # stopped and closed, or it would hold them until the agent exits.
            _discard_observer(observer)
            handler.close()
            if git_handler is not None:
                git_handler.close()
            error_msg = _watch_problem(e)
            with self._issues_lock:
                self._repo_issues[repo.repo_id] = error_msg
            logger.warning(f"Skipping watcher for {repo.repo_id}: {error_msg}")
            return
        self._observers[repo.repo_id] = observer
        self._handlers[repo.repo_id] = handler
        self._watches[repo.repo_id] = watches
        if root_watch is not None:
            self._root_watches[repo.repo_id] = root_watch
        if git_handler is not None:
            self._git_handlers[repo.repo_id] = git_handler
        logger.debug(f"Started watcher for {repo.repo_id} at {repo.path}")
        if self._on_catch_up is not None:
            repo_id = repo.repo_id
            timer = self._timer_factory(0.0, lambda: self._start_catch_up(repo_id, snapshot, index_if_never))
            timer.daemon = True
            with self._catch_up_lock:
                self._start_catch_ups[repo_id] = timer
            timer.start()

    def _stop_single(self, repo_id: str) -> None:
        """Stop a watcher for a single repo. Must hold _lock."""
        if repo_id not in self._observers:
            return

        observer = self._observers.pop(repo_id)
        handler = self._handlers.pop(repo_id, None)
        git_handler = self._git_handlers.pop(repo_id, None)
        if git_handler is not None:
            git_handler.close()
        self._watches.pop(repo_id, None)
        self._root_watches.pop(repo_id, None)
        with self._reconcile_lock:
            timer = self._reconcile_pending.pop(repo_id, None)
            self._reconcile_gone.pop(repo_id, None)
        with self._catch_up_lock:
            timers = [timer, self._start_catch_ups.pop(repo_id, None)]
            entry = self._catch_up_pending.pop(repo_id, None)
            if entry is not None:
                timers.append(entry[2])
        for timer in timers:
            if timer is not None:
                timer.cancel()
        if handler is not None:
            handler.close()

        if observer.is_alive():
            _forget_closed_handles(observer)
            observer.stop()
            observer.join(timeout=5)
        logger.debug(f"Stopped watcher for {repo_id}")

    def _new_observer(self, repo_id: str, root: Path, *, watch_git: bool) -> Any:
        """The observer for one repository. On Linux (with the watchdog
        internals it needs) its emitters close what they opened when they
        fail to start and report problems (`_inotify_problem`), and with
        `root_watch` its watch on `root` skips ignored folders, except the git
        state when `watch_git`."""
        if sys.platform.startswith("linux"):
            from devgraph.watcher import inotify

            if inotify.SUPPORTED:
                return inotify.new_observer(
                    root if self._root_watch else None,
                    watch_git=watch_git,
                    report=functools.partial(self._inotify_problem, repo_id),
                )
        return Observer()

    def _inotify_problem(self, repo_id: str, kind: str, error: BaseException) -> None:
        """An emitter's report, from watchdog's reader thread (which may hold
        its inotify lock): so it takes only `_issues_lock` and the catch-up
        lock, never `_lock`."""
        if kind == "overflow":
            # The kernel dropped events: catch up from the last update, as
            # after a git operation (W6).
            since = self._last_indexed(repo_id)
            logger.warning("%s: the inotify event queue overflowed; catching up", repo_id)
            if since is not None:
                self.request_catch_up(repo_id, since, OVERFLOW_CATCH_UP_DELAY_S, "overflow")
            return
        if kind == "limit":
            # A folder found later stays unwatched until a restart; catch up
            # on what it holds now. The rest of the repository stays watched.
            problem = _watch_problem(error, PARTLY_WATCHED + "a new folder isn't watched, ")
            logger.warning("%s: %s", repo_id, problem)
            since = self._last_indexed(repo_id)
            if since is not None:
                self.request_catch_up(repo_id, since, OVERFLOW_CATCH_UP_DELAY_S, "unwatched")
        elif kind == "broken":
            problem = f"watching stopped: {error!r}; restart the agent"
            logger.error("Watching %s stopped: watchdog's reader failed", repo_id, exc_info=error)
        else:
            return
        with self._issues_lock:
            # A partial watch never hides a worse issue (a stopped reader).
            old = self._repo_issues.get(repo_id)
            if kind == "limit" and old is not None and not is_partly_watched(old):
                return
            self._repo_issues[repo_id] = problem

    def _desired_dirs(self, root: Path) -> set[Path]:
        """The root's children that get their own recursive watch: real
        directories with no ignored name, plus junctions whose target is
        inside the repository and not ignored. Symlinked directories are
        skipped, as `walk._walk` skips them. Raises OSError if the root can't
        be listed."""
        desired = set()
        resolved_root: Path | None = None
        with os.scandir(root) as entries:
            for entry in entries:
                if is_ignored_dir_name(entry.name) or is_build_output(root, entry.name, True):
                    continue
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                path = root / entry.name
                if path.is_junction():
                    resolved_root = resolved_root or root.resolve()
                    if not _junction_inside(path, resolved_root):
                        continue
                desired.add(path)
        return desired

    @staticmethod
    def _dir_identity(path: Path) -> tuple[int, int] | None:
        try:
            st = os.stat(path)
        except OSError:
            return None
        return (st.st_dev, st.st_ino)

    def _schedule_dir(
        self, observer: Any, handler: _RepoEventHandler, directory: Path
    ) -> tuple[ObservedWatch, tuple[int, int] | None]:
        """Schedule a recursive watch on a top-level directory. Must hold _lock."""
        identity = self._dir_identity(directory)
        return observer.schedule(handler, str(directory), recursive=True), identity

    def _request_reconcile(self, repo_id: str, gone: str | None = None) -> None:
        """Ask for a top-level watch reconcile (W3). Called from handler code
        on watchdog's dispatch thread, so it takes only `_reconcile_lock`;
        requests coalesce until the timer fires.

        `gone` names a top-level entry that was deleted or moved away. Its
        watch is replaced whatever its emitter and identity say: a folder
        deleted and made again can get the same inode back (ext4 reuses them
        at once) before the old emitter has read its delete."""
        with self._reconcile_lock:
            if gone is not None and not self._stopping:
                self._reconcile_gone.setdefault(repo_id, set()).add(gone)
            self._schedule_reconcile(repo_id, self._reconcile_delay_s)

    def _schedule_reconcile(self, repo_id: str, delay_s: float) -> None:
        """Start a reconcile timer unless one is pending. Must hold _reconcile_lock."""
        if self._stopping or repo_id in self._reconcile_pending:
            return
        timer = self._timer_factory(delay_s, lambda: self._reconcile(repo_id))
        timer.daemon = True
        self._reconcile_pending[repo_id] = timer
        timer.start()

    def _reconcile(self, repo_id: str) -> None:
        """Make the repo's top-level watches match its top-level directories,
        or, with a root watch, watch the folders a .gitignore no longer
        ignores, and walk them.

        Runs on its own timer thread. A watch is kept only while its emitter
        is alive and its path is still the same desired directory; any other
        is unscheduled, which covers a deleted directory (inotify's emitter
        stops itself but stays registered, so re-scheduling the same path
        would be a no-op), a renamed one whose stale emitter still reports the
        old name, and one that became ignored. Missing directories are then
        scheduled and walked, so files written before the watch existed are
        not lost.
        """
        with self._reconcile_lock:
            self._reconcile_pending.pop(repo_id, None)
            gone = self._reconcile_gone.pop(repo_id, set())
            if self._stopping:
                return
            self._reconcile_running.add(repo_id)
        try:
            with self._lock:
                if self._stopping or repo_id not in self._observers:
                    return
                observer = self._observers[repo_id]
                handler = self._handlers[repo_id]
                root = handler._repo_root
                # With a root watch there are no top-level ones: only folders
                # a .gitignore no longer ignores are watched (and walked).
                root_watch = self._root_watches.get(repo_id)
                try:
                    desired = set() if root_watch is not None else self._desired_dirs(root)
                except OSError as e:
                    logger.debug("Skipping watch reconcile for %s: %s", repo_id, e)
                    return
                watches = self._watches[repo_id]
                # watchdog's private map (pinned below 7 in pyproject). Without
                # it, a watch is judged by its folder's identity alone, and a
                # dead emitter on an unchanged folder goes unnoticed.
                emitters = getattr(observer, "_emitter_for_watch", None)
                for path, (watch, identity) in list(watches.items()):
                    emitter = emitters.get(watch) if emitters is not None else None
                    alive = emitter is not None and emitter.is_alive() if emitters is not None else True
                    if (
                        alive
                        and path in desired
                        and path.name not in gone
                        and self._dir_identity(path) == identity
                    ):
                        continue
                    if emitter is not None:
                        _forget_closed_handle(emitter)
                    if emitters is None or emitter is not None:
                        try:
                            observer.unschedule(watch)
                        except KeyError:
                            pass  # already gone from the observer
                    del watches[path]
                added = []
                failed: list[str] = []
                error: OSError | None = None
                for path in sorted(desired - watches.keys()):
                    if len(failed) >= MAX_SCHEDULE_FAILURES_PER_RECONCILE:
                        failed.append(path.name)  # left for the retry
                        continue
                    if not path.is_dir():
                        continue  # gone since the listing; its event will follow
                    try:
                        watches[path] = self._schedule_dir(observer, handler, path)
                    except OSError as e:
                        failed.append(path.name)
                        error = e
                        continue
                    added.append(path)
                if root_watch is not None:
                    added = self._add_missing_watches(repo_id, observer, root_watch)
                    # A folder newly watched below another is in its walk.
                    new = set(added)
                    added = [p for p in added if not any(parent in new for parent in p.parents)]
            files: set[Path] = set()
            for path in added:
                files |= indexable_paths_under(root, path)
            with self._reconcile_lock:
                # A handler closed by stop() or refresh() drops what it's given.
                if files and not self._stopping:
                    handler.queue_changed(files)
                self._retry_reconcile(repo_id, failed, error)
        finally:
            with self._reconcile_lock:
                self._reconcile_running.discard(repo_id)

    @staticmethod
    def _add_missing_watches(repo_id: str, observer: Any, root_watch: ObservedWatch) -> list[Path]:
        """With `root_watch`, after a .gitignore change: watch the folders no
        longer ignored. Must hold _lock."""
        emitter = getattr(observer, "_emitter_for_watch", {}).get(root_watch)
        if emitter is None:
            return []
        try:
            return emitter.add_missing_watches()
        except OSError as e:
            logger.warning("Couldn't watch every folder of %s that is no longer ignored: %s", repo_id, e)
            return []

    def _retry_reconcile(self, repo_id: str, failed: list[str], error: OSError | None) -> None:
        """Retry folders a reconcile couldn't watch, with backoff, then give
        up until the next top-level change. Must hold _reconcile_lock."""
        if not failed:
            self._reconcile_retries.pop(repo_id, None)
            return
        attempt = self._reconcile_retries.get(repo_id, 0)
        folders = ", ".join(failed)
        if attempt >= len(RECONCILE_RETRY_DELAYS_S):
            self._reconcile_retries.pop(repo_id, None)
            logger.warning(
                "Couldn't watch %s in %s (%s); changes there won't be picked up "
                "until another top-level folder changes or DevGraph restarts",
                folders, repo_id, error,
            )
            return
        delay = RECONCILE_RETRY_DELAYS_S[attempt]
        self._reconcile_retries[repo_id] = attempt + 1
        logger.info("Couldn't watch %s in %s yet (%s); retrying in %g s", folders, repo_id, error, delay)
        self._schedule_reconcile(repo_id, delay)

    def get_repo_issues(self) -> dict[str, str]:
        """Return a copy of repos with path/watcher issues.
        
        Returns:
            Dict mapping repo_id -> error message for repos that couldn't be watched.
        """
        with self._issues_lock:
            return dict(self._repo_issues.items())


#: How often a watcher that keeps dropping events warns again (RepoSync's
#: FAILURE_WARNING_INTERVAL).
DISPATCH_WARNING_INTERVAL_S = 300.0
#: How soon after a dropped event its catch-up runs.
DISPATCH_CATCH_UP_DELAY_S = 5.0


class _RepoEventHandler(FileSystemEventHandler):
    """Collects one repo's file events and hands them to `on_changes` in
    debounced batches.

    A rename is a delete of its source plus a change of its destination (W1).
    A deleted directory is queued as that directory; `remove_paths` expands it
    from the graph. A created or moved-in directory is walked for its files
    (W2). An event on a direct child of the root asks the manager to reconcile
    its top-level watches (W3).

    Runs on watchdog's dispatch thread, which holds the observer's lock, so it
    never takes the manager's `_lock`. Its own `_lock` guards only the pending
    sets: walks and `on_changes` run outside it, and a batch holds the repo's
    batch lock instead (W4), so events keep collecting while one runs.

    Pending paths are keyed by their exact string, so a case-only rename's
    source and destination never cancel each other, even where `Path`
    equality ignores case.
    """

    def __init__(
        self,
        repo_id: str,
        repo_root: Path,
        debounce_ms: int,
        on_changes: Callable[[str, set[Path], set[Path]], None],
        *,
        timer_factory: TimerFactory = threading.Timer,
        batch_lock: threading.Lock | None = None,
        request_reconcile: Callable[..., None] | None = None,
        request_rewatch: Callable[[str], None] | None = None,
        request_catch_up: Callable[[str, datetime, float, str], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        max_wait_ms: int | None = None,
    ) -> None:
        self._repo_id = repo_id
        self._repo_root = repo_root
        self._debounce_ms = debounce_ms
        self._max_wait_ms = max_wait_ms
        # When the first event of the pending batch was queued (see `_debounce_s`).
        self._pending_since: float | None = None
        # A fired batch is waiting for the batch lock: events meanwhile join
        # it, starting no timer (each would be a thread blocked on the lock).
        self._in_flight = False
        self._on_changes = on_changes
        self._timer_factory = timer_factory
        self._batch_lock = batch_lock or threading.Lock()
        self._request_reconcile = request_reconcile
        # Asked when a .gitignore changes: a folder it no longer ignores needs
        # a watch (with a root watch, which leaves ignored folders out).
        self._request_rewatch = request_rewatch
        self._changed: dict[str, Path] = {}
        self._deleted: dict[str, Path] = {}
        # Folder log lines, keyed by the folder's repo-relative path.
        self._folder_events: dict[str, str] = {}
        self._debounce_timer: Any = None
        self._closed = False
        self._lock = threading.Lock()
        self._request_catch_up = request_catch_up
        self._clock = clock
        # When the last dropped-event warning was logged, and how many events
        # were dropped since.
        self._dispatch_warned_at: float | None = None
        self._dispatch_dropped = 0

    # --- watchdog callbacks -------------------------------------------------

    def dispatch(self, event: FileSystemEvent) -> None:
        """watchdog's entry point. An exception here would end the observer
        thread, which serves every watched repository, so an event that raises
        is dropped and a catch-up is requested to recover what it carried. The
        first drop warns with the traceback; while drops continue, a warning
        with their count follows every `DISPATCH_WARNING_INTERVAL_S` (others
        are logged at debug level)."""
        try:
            super().dispatch(event)
        except Exception as exc:
            self._dropped_event(event, exc)

    def _dropped_event(self, event: FileSystemEvent, exc: Exception) -> None:
        now = self._clock()
        if self._dispatch_warned_at is None:
            self._dispatch_warned_at = now
            logger.warning("Dropped a file event for %s that could not be handled (%r); catching up",
                           self._repo_id, event, exc_info=exc)
        elif now - self._dispatch_warned_at >= DISPATCH_WARNING_INTERVAL_S:
            self._dispatch_warned_at = now
            logger.warning("Dropped %d more file events for %s that could not be handled (still failing: %s); "
                           "catching up", self._dispatch_dropped + 1, self._repo_id, exc)
            self._dispatch_dropped = 0
        else:
            self._dispatch_dropped += 1
            logger.debug("Dropped a file event for %s: %r", self._repo_id, event, exc_info=exc)
        if self._request_catch_up is not None:
            self._request_catch_up(self._repo_id, datetime.now(timezone.utc), DISPATCH_CATCH_UP_DELAY_S, "retry")

    def on_modified(self, event: FileSystemEvent) -> None:
        if event.is_directory:
            return
        path = Path(str(event.src_path))
        if self._is_tracked_path(path):
            self._queue(changed=[path])

    def on_created(self, event: FileSystemEvent) -> None:
        """A created file is a change; a created directory (new, or moved in
        from outside the repository) is walked for its files.

        Also covers the "write to a temp file, then create the real path"
        half of an atomic save."""
        path = Path(str(event.src_path))
        if event.is_directory:
            if self._should_walk(event, path):
                self._queue(changed=self._walk_dir(path))
        elif self._is_tracked_path(path):
            self._queue(changed=[path])
        self._signal_top_level(str(event.src_path))

    def on_deleted(self, event: FileSystemEvent) -> None:
        """Queue the deleted path, file or directory, unless it is ignored.

        Either kind is queued the same way: Windows reports a deleted
        directory as `FileDeletedEvent`, and `remove_paths` expands whatever
        it is given from the graph's own file list."""
        rel = self._queue_rel(str(event.src_path))
        if rel is not None:
            folders = {rel: f"Folder removed from {self._repo_id}: {rel}"} if event.is_directory else {}
            self._queue(deleted=[Path(str(event.src_path))], folders=folders)
        self._signal_top_level(gone=str(event.src_path))

    def on_moved(self, event: FileSystemEvent) -> None:
        """A move is a delete of its source plus a change of its destination.

        The source is queued for deletion unless it is empty (a Windows rename
        pair split across two reads), outside the repository or ignored. The
        destination is a change if it is a tracked file, or, for a directory,
        its walked files; otherwise the move is a delete. An atomic save
        (temp -> real path) therefore leaves the real path changed only.
        """
        src_raw, dest_raw = str(event.src_path), str(event.dest_path)
        src_rel = self._queue_rel(src_raw)
        dest = Path(dest_raw) if dest_raw else None
        deleted = [Path(src_raw)] if src_rel is not None else []
        folders: dict[str, str] = {}
        if event.is_directory:
            changed = self._walk_dir(dest) if dest is not None and self._should_walk(event, dest) else set()
            if src_rel is not None:
                dest_rel = self._queue_rel(dest_raw)
                folders[src_rel] = (
                    f"Folder renamed in {self._repo_id}: {src_rel} → {dest_rel}"
                    if dest_rel is not None
                    else f"Folder removed from {self._repo_id}: {src_rel}"
                )
        else:
            changed = [dest] if dest is not None and self._is_tracked_path(dest) else []
        self._queue(changed=changed, deleted=deleted, folders=folders)
        self._signal_top_level(dest_raw, gone=src_raw)

    # --- batching -----------------------------------------------------------

    def queue_changed(self, paths: set[Path]) -> None:
        """Queue files found outside an event (the manager's reconcile walk)."""
        self._queue(changed=paths)

    def flush(self) -> None:
        """Fire the pending batch now, if there is one."""
        self.cancel()
        self._deliver()

    def cancel(self) -> None:
        """Drop the pending debounce timer. Pending paths stay queued."""
        with self._lock:
            self._cancel_timer()

    def close(self) -> None:
        """Retire the handler (the manager stopped watching its repo): drop
        the pending timer, and queue and fire nothing from now on."""
        with self._lock:
            self._closed = True
            self._cancel_timer()

    def _cancel_timer(self) -> None:
        """Must hold _lock."""
        if self._debounce_timer is not None:
            self._debounce_timer.cancel()
            self._debounce_timer = None

    def _queue(
        self,
        changed: Iterable[Path] = (),
        deleted: Iterable[Path] = (),
        folders: dict[str, str] | None = None,
    ) -> None:
        """Record deletes, then changes, keeping the two sets disjoint, and
        restart the debounce. A delete under a directory already queued for
        deletion is covered by it (a moved directory's per-child events)."""
        changed, deleted = list(changed), list(deleted)
        if not changed and not deleted:
            return
        with self._lock:
            if self._closed:
                return
            for path in deleted:
                key = str(path)
                self._changed.pop(key, None)
                if not self._has_deleted_ancestor(path):
                    self._deleted[key] = path
            for path in changed:
                key = str(path)
                self._deleted.pop(key, None)
                self._changed[key] = path
            self._folder_events.update(folders or {})
            self._reset_debounce()
        manifests = any(is_build_manifest(p.name) for p in changed + deleted)
        if manifests:
            forget_manifests()  # before anything asks again whether a build output folder is ignored
        if self._request_rewatch is not None and (manifests or any(p.name in IGNORE_FILES for p in changed + deleted)):
            self._request_rewatch(self._repo_id)

    def _has_deleted_ancestor(self, path: Path) -> bool:
        """Must hold _lock."""
        for parent in path.parents:
            if parent == self._repo_root or len(parent.parts) < len(self._repo_root.parts):
                return False
            if str(parent) in self._deleted:
                return True
        return False

    def _reset_debounce(self) -> None:
        """Restart the debounce timer, within the maximum wait, unless a batch
        is in flight (it takes what is queued). Must hold _lock."""
        if self._in_flight:
            return
        if self._debounce_timer is not None:
            self._debounce_timer.cancel()
        now = self._clock()
        if self._pending_since is None:
            self._pending_since = now
        interval = _debounce_s(self._debounce_ms, self._max_wait_ms, now - self._pending_since)
        self._debounce_timer = self._timer_factory(interval, self._fire_changes)
        self._debounce_timer.daemon = True
        self._debounce_timer.start()

    def _fire_changes(self) -> None:
        """The debounce timer's target: mark the batch in flight, then deliver it."""
        with self._lock:
            if self._in_flight:
                return
            self._in_flight = True
            self._debounce_timer = None
        self._deliver()

    def _deliver(self) -> None:
        """Hand the pending batch to `on_changes` under the repo's batch lock.

        The sets are swapped under `_lock`, which is released before the
        callback, so the dispatch thread can keep queueing while it runs.
        Events queued from then on start a new batch."""
        with self._batch_lock:
            with self._lock:
                self._in_flight = False
                # Checked under the batch lock, so no batch starts after the
                # manager's stop() has returned.
                if self._closed or (not self._changed and not self._deleted):
                    return
                changed = set(self._changed.values())
                deleted = set(self._deleted.values())
                folders = self._folder_events
                self._changed, self._deleted, self._folder_events = {}, {}, {}
                self._pending_since = None
            for rel in sorted(folders):
                # One line per folder event, never per child of a moved or
                # removed folder.
                if not any(parent.as_posix() in folders for parent in Path(rel).parents[:-1]):
                    logger.info(folders[rel])
            self._on_changes(self._repo_id, changed, deleted)

    # --- paths --------------------------------------------------------------

    def _should_walk(self, event: FileSystemEvent, directory: Path) -> bool:
        """Whether a created or moved-in directory needs a walk here.

        Not for watchdog's synthetic per-child events (the parent's walk
        covered them; walking each would cost files x depth), and not for a
        direct child of the root, which the manager's reconcile walks once it
        has a watch on it."""
        if event.is_synthetic:
            return False
        if self._request_reconcile is not None:
            rel = self._rel(str(directory))
            if rel is not None and len(rel.parts) == 1:
                return False
        return True

    def _walk_dir(self, directory: Path) -> set[Path]:
        """The indexable files under a directory, walked outside `_lock`."""
        return indexable_paths_under(self._repo_root, directory)

    def _rel(self, raw: str) -> Path | None:
        """Repo-relative path of an event path, or None if empty or outside
        the repository. Lexical first; otherwise the parent is resolved and
        the leaf appended, so a missing leaf is never resolved."""
        if not raw:
            return None
        path = Path(raw)
        try:
            return path.relative_to(self._repo_root)
        except ValueError:
            pass
        try:
            return (path.parent.resolve() / path.name).relative_to(self._repo_root.resolve())
        except (OSError, ValueError):
            return None

    def _queue_rel(self, raw: str) -> str | None:
        """The repo-relative POSIX path of an event path that may be queued:
        inside the repository, not the root itself, and not ignored (by name
        or by a .gitignore, as the walk ignores it)."""
        rel = self._rel(raw)
        if rel is None or not rel.parts:
            return None
        project = rel.parent.parent
        if is_restore_output(rel.as_posix()) and not (project.parts and (
            is_ignored_path(project, self._repo_root)
            or is_gitignored(self._repo_root, project.as_posix(), is_dir=True)
        )):
            # A package restore's output, in a build folder: index_paths reads
            # its project again when the schema's manifest options want it.
            return rel.as_posix()
        if is_ignored_path(rel, self._repo_root):
            return None
        # A .gitignore passes even when it ignores itself (its change is what
        # makes RepoSync catch up), unless its folder is ignored, as a tool
        # cache's own `*` .gitignore is (.mypy_cache/, .ruff_cache/).
        if rel.name in IGNORE_FILES:
            parent = rel.parent.as_posix()
            if parent != "." and is_gitignored(self._repo_root, parent, is_dir=True):
                return None
        elif is_gitignored(self._repo_root, rel.as_posix()):
            return None
        return rel.as_posix()

    def _is_tracked_path(self, path: Path) -> bool:
        """A regular file inside the repository and not under an ignored
        directory. The per-child watches keep only top-level ignored
        directories out of the OS watch, and a root watch keeps out those
        ignored when it started; this is the backstop for the rest (e.g.
        some_package/build/, or a folder a .gitignore ignores since)."""
        try:
            if not path.is_file():
                return False
        except OSError:
            return False
        return self._queue_rel(str(path)) is not None

    def _signal_top_level(self, *raw_paths: str, gone: str | None = None) -> None:
        """Ask the manager to reconcile watches when an event touches a direct
        child of the root, naming it when it was deleted or moved away
        (`gone`). Called with `_lock` released."""
        if self._request_reconcile is None:
            return
        gone_rel = self._rel(gone) if gone else None
        if gone_rel is not None and len(gone_rel.parts) == 1:
            self._request_reconcile(self._repo_id, gone_rel.name)
            return
        for raw in raw_paths:
            rel = self._rel(raw)
            if rel is not None and len(rel.parts) == 1:
                self._request_reconcile(self._repo_id)
                return
