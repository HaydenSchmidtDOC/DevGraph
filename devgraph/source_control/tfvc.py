"""TFVC workspaces behind `SourceControlProvider`, read through tf.exe (issue #59).

A registered folder is a TFVC workspace when it, or a folder above it, holds a
local workspace's hidden `$tf` folder (`.tf` with the cross-platform client),
or when `tf info` knows it (a server workspace keeps nothing on disk).

History lives on the TFS / Azure DevOps server, not in the workspace, so
unlike git every history read is a request to that server, made by tf.exe
with the user's cached credentials and `/noprompt` (it fails rather than
asks). Changesets are written exactly as git commits are (the writers are
`devgraph.indexer.git_history.extractor`'s): a `Commit` node named
`C<changeset>`, `MODIFIES` the Modules of the files under the registered
folder it touched, and Module recency from them. tf.exe has no console blame
(`tf annotate` is a dialog), so Function and Class recency are rebuilt from
the files' versions instead (`devgraph.source_control.tfvc_blame`).

tf.exe's detailed history is the only format it prints (`/format:xml` is
refused, TF10120), and its dates are in the user's culture, so they are read
back by .NET in the same culture (`parse_dates`). Its redirected output's
character set depends on its version: Visual Studio 2022's tf.exe (17.x)
writes UTF-8, often after a byte order mark, and Visual Studio 2019's (16.x)
writes Windows' ANSI code page (`decode_output`).
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from devgraph.config.settings import get_settings
from devgraph.source_control import TFVC, Change, StateWatch

logger = logging.getLogger(__name__)

#: A local workspace's hidden folder: `$tf` (Visual Studio, tf.exe), `.tf`
#: (Team Explorer Everywhere). Never indexed (devgraph/indexer/walk.py).
ADMIN_DIRS = ("$tf", ".tf")

#: Seconds tf.exe may take: a history read can be long on a big server.
HISTORY_TIMEOUT_S = 300
COMMAND_TIMEOUT_S = 60

_VSWHERE_FIND = r"Common7\IDE\CommonExtensions\Microsoft\TeamFoundation\Team Explorer\TF.exe"


class TfError(RuntimeError):
    """tf.exe is missing, failed, or printed something unreadable."""


# --- tf.exe ---------------------------------------------------------------


def find_tf() -> list[str] | None:
    """The command that runs tf: the `tf_path` setting, else `tf` on PATH,
    else the newest Visual Studio install that has it (vswhere); None when
    there is none."""
    configured = get_settings().tf_path
    if configured is not None:
        return [str(configured)]
    found = shutil.which("tf")
    if found:
        return [found]
    if sys.platform != "win32":
        return None
    vswhere = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
                   "Microsoft Visual Studio", "Installer", "vswhere.exe")
    if not vswhere.is_file():
        return None
    try:
        out = subprocess.run(
            [str(vswhere), "-latest", "-products", "*", "-find", _VSWHERE_FIND],
            capture_output=True, text=True, timeout=COMMAND_TIMEOUT_S, stdin=subprocess.DEVNULL,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    return [lines[0]] if lines else None


def _encoding() -> str:
    """The code page of tf.exe output that isn't UTF-8: Windows' ANSI code
    page, which Visual Studio 2019's tf.exe (16.171) writes redirected output
    in (cp1252 on English and German Windows). Not the console's OEM code
    page: decoding in that turned "ü" into "³" on a real server (issue #62)."""
    if sys.platform == "win32":
        import ctypes

        return f"cp{ctypes.windll.kernel32.GetACP()}"
    return "utf-8"


_BOM = b"\xef\xbb\xbf"


def output_encoding(data: bytes) -> str:
    """The character set of tf.exe output `data`: "utf-8-sig" after a byte
    order mark (Visual Studio 2022's tf.exe puts one before `tf diff`
    output), "utf-8" when it is valid UTF-8 (17.x writes UTF-8; ASCII is
    both), else the ANSI code page (`_encoding`). Text in the ANSI code page
    with a non-ASCII letter is practically never valid UTF-8."""
    if data.startswith(_BOM):
        return "utf-8-sig"
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return _encoding()
    return "utf-8"


def decode_output(data: bytes) -> str:
    """tf.exe output as text, in its own character set (`output_encoding`),
    without a byte order mark."""
    return data.decode(output_encoding(data), errors="replace")


def run_tf(args: list[str], cwd: Path, timeout: float = COMMAND_TIMEOUT_S) -> bytes:
    """Run `tf <args>` in `cwd`, never through a shell, stdin closed. Exit
    codes 0 and 1 (partial success) count as success. Returns stdout bytes."""
    command = find_tf()
    if command is None:
        raise TfError("tf.exe not found: install Visual Studio's Team Explorer or set DEVGRAPH_TF_PATH")
    try:
        proc = subprocess.run([*command, *args], cwd=str(cwd), capture_output=True, timeout=timeout,
                              stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired as exc:
        raise TfError(f"tf {args[0]} timed out after {timeout:g} s") from exc
    except OSError as exc:
        raise TfError(f"tf could not be run: {exc}") from exc
    if proc.returncode not in (0, 1):
        message = decode_output(proc.stderr or proc.stdout).strip()
        first = message.splitlines()[0] if message else f"exit code {proc.returncode}"
        raise TfError(f"tf {args[0]} failed: {first}")
    return proc.stdout


def _text(args: list[str], cwd: Path, timeout: float = COMMAND_TIMEOUT_S) -> str:
    return decode_output(run_tf(args, cwd, timeout)).replace("\r\n", "\n")


# --- workspace detection ---------------------------------------------------


def admin_dir(path: Path) -> Path | None:
    """The local workspace's `$tf`/`.tf` folder at `path` or above it."""
    for folder in (path, *path.parents):
        for name in ADMIN_DIRS:
            candidate = folder / name
            if candidate.is_dir():
                return candidate
    return None


def is_workspace(path: Path) -> bool:
    """Whether `path` is in a TFVC workspace: a local one's `$tf` folder, else
    `tf info` answering for it (a server workspace)."""
    if admin_dir(path) is not None:
        return True
    if find_tf() is None:
        return False
    try:
        return server_path(path) is not None
    except TfError:
        return False


# --- parsers -----------------------------------------------------------------


@dataclass
class Changeset:
    id: int
    user: str | None = None
    date: str | None = None  # as tf printed it
    comment: str = ""
    items: list[tuple[str, str]] = field(default_factory=list)  # (change types, server path)


_SEPARATOR = re.compile(r"^-{20,}\s*$")
_FIELD = re.compile(r"^(Changeset|User|Checked in by|Date|Comment)\s*:\s?(.*)$")
_SECTION = re.compile(r"^\S[^:]*:\s*$")
_ITEM = re.compile(r"^\s+(.*?)\s+(\$/.*?)\s*$")
_DELETION_ID = re.compile(r";X\d+$")


def parse_history(text: str) -> list[Changeset]:
    """`tf history /format:detailed`: one block per changeset, between lines
    of dashes. Unknown sections (check-in notes, policy warnings) are skipped."""
    changesets: list[Changeset] = []
    for block in _blocks(text):
        current: Changeset | None = None
        section = None
        comment: list[str] = []
        for line in block:
            match = _FIELD.match(line)
            if match and not line.startswith(" "):
                name, value = match.groups()
                section = None
                if name == "Changeset":
                    current = Changeset(int(value.strip()))
                elif current is None:
                    continue
                elif name == "User":
                    current.user = value.strip() or None
                elif name == "Date":
                    current.date = value.strip()
                elif name == "Comment":
                    section = "comment"
                    if value.strip():
                        comment.append(value.strip())
                continue
            if _SECTION.match(line):
                section = line.strip()[:-1].strip().lower()
                continue
            if current is None:
                continue
            if section == "comment":
                comment.append(line.strip())
            elif section == "items":
                item = _ITEM.match(line)
                if item:
                    current.items.append((item.group(1).strip(), _DELETION_ID.sub("", item.group(2))))
        if current is not None:
            current.comment = "\n".join(comment).strip()
            changesets.append(current)
    return changesets


def _blocks(text: str) -> Iterator[list[str]]:
    block: list[str] = []
    for line in text.splitlines():
        if _SEPARATOR.match(line):
            if block:
                yield block
            block = []
        else:
            block.append(line.rstrip())
    if block:
        yield block


_WORK_ITEM = re.compile(r"^\s+(\d+)\s+(.*?)\s*$")


_WORK_ITEM_HEADER = re.compile(r"^\s+ID\s.*\bTitle\b")


def parse_work_items(text: str) -> list[tuple[str, str]]:
    """The `Work Items:` section of `tf changeset <id>`: (id, title) pairs.
    Current clients print a column header (tf.exe's resource strings: `ID`,
    `Type`, `State`, `Assigned To`, `Title`); the title is then read from
    the `Title` column. Without a header (the docs' sample), everything
    after the id is the title."""
    items: list[tuple[str, str]] = []
    inside = False
    title_at: int | None = None
    for line in text.splitlines():
        if not line.startswith((" ", "\t")) and line.strip():
            inside = line.strip().lower().rstrip(":") == "work items"
            title_at = None
            continue
        if not inside:
            continue
        if _WORK_ITEM_HEADER.match(line):
            title_at = line.index("Title")
            continue
        match = _WORK_ITEM.match(line)
        if match:
            title = line[title_at:].strip() if title_at is not None and len(line) > title_at else match.group(2)
            items.append((match.group(1), title))
    return items


def parse_latest(text: str) -> int | None:
    """The first changeset number of `tf history /format:brief` (None: no history)."""
    for line in text.splitlines():
        match = re.match(r"^(\d+)\s", line + " ")
        if match:
            return int(match.group(1))
    return None


_SERVER_PATH = re.compile(r"^\s*Server path\s*:\s*(\$/.*?)\s*$")


def parse_server_path(text: str) -> str | None:
    """The `Server path` of `tf info`'s local information (the first one)."""
    for line in text.splitlines():
        match = _SERVER_PATH.match(line)
        if match:
            return match.group(1).rstrip("/") or "$/"
    return None


_DIFFERS = re.compile(r"^(.+?): files differ\s*$")
_ONLY_IN = re.compile(r"^(.+?) : \[(file|folder) found only (?:in|under): (.+?)\]\s*$")
_DIFF_NOISE = re.compile(r"^(?:\s*|Diff folder\s*:.*|against folder\s*:.*|File: .*|=+\s*)$")
#: A version suffix tf.exe echoes after a server path, as given (`;C74570`).
#: TFVC names can't hold `;`, so it is never part of the name.
_VERSION_SUFFIX = re.compile(r";[^;/\\]*$")
_DIFF_HEADER = re.compile(r"^Diff folder\s*:\s*(.*?)\s*$")
#: A local path (`C:\...`, `\\server\share\...`): tf.exe names a changed file in
#: a mapped folder by its path in the workspace (issue #62 lab rerun).
_LOCAL_ABSOLUTE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")


def parse_diff_brief(text: str, base: str, head: str) -> list[tuple[str, str, str]]:
    """`tf diff <base> <head> /recursive /format:brief` of two server
    folders: (path relative to the folders, kind "file"/"folder", status
    "modified"/"removed" (only in base)/"added" (only in head)). Line
    layouts are tf.exe's resource strings `FilesDiffer`, `DiffNonCommonFile`
    and `DiffNonCommonFolder`; any other line but the headers is an error,
    so an unexpected format fails rather than drops changes.

    Against a real server (issue #62, tf.exe 16.171 and 17.14 alike) the
    output has a section per subfolder present on both sides, each opened by
    a `Diff folder` header; a one-sided item is named relative to the folder
    in its brackets, which is that section's; a changed file is named by its
    local path when the folder is mapped in the workspace; and a folder or
    path carries the version it was compared at (`$/P/Main;C74570`), which
    is dropped."""
    out = []
    section = ""  # the current section's folder, relative to the compared folders
    for line in text.splitlines():
        header = _DIFF_HEADER.match(line)
        if header:
            located = _locate(header.group(1), base, head)
            section = located[1] if located else ""
            continue
        if _DIFF_NOISE.match(line):
            continue
        only = _ONLY_IN.match(line)
        if only:
            path, kind, folder = only.groups()
            located = _locate(folder, base, head)
            if located is None:
                raise TfError(f"tf diff named a folder outside the comparison: {line.strip()[:200]!r}")
            side, within = located
            out.append((_relative(path, base, head, within), kind, "removed" if side == "base" else "added"))
            continue
        differs = _DIFFERS.match(line)
        if differs:
            out.append((_relative(differs.group(1), base, head, section), "file", "modified"))
            continue
        raise TfError(f"unrecognised tf diff output line: {line.strip()[:200]!r}")
    return out


def _locate(folder: str, base: str, head: str) -> tuple[str, str] | None:
    """Which compared folder a server `folder` is, or is under ("base" or
    "head"), and its path relative to it ("" for the folder itself); None
    when it is neither (a local path, or outside the comparison)."""
    folder = _VERSION_SUFFIX.sub("", folder.strip()).rstrip("/")
    for side, root in (("base", base), ("head", head)):
        if folder.lower() == root.rstrip("/").lower():
            return side, ""
    for side, root in sorted((("base", base), ("head", head)), key=lambda pair: -len(pair[1])):
        rel = repo_relative(root, folder)
        if rel is not None:
            return side, rel
    return None


def _relative(path: str, base: str, head: str, within: str = "") -> str:
    """A tf diff path as relative to the compared folders: a server path under
    either; a local path, by its name, in the section's folder `within`; else
    (relative to `within`) with forward slashes."""
    raw = path.strip()
    path = raw.replace("\\", "/")
    if path.startswith("$/"):
        path = _VERSION_SUFFIX.sub("", path)
        for folder in (base, head):
            rel = repo_relative(folder, path)
            if rel is not None:
                return rel
        raise TfError(f"tf diff named a path outside the comparison: {path[:200]!r}")
    if _LOCAL_ABSOLUTE.match(raw):
        path = path.rstrip("/").rsplit("/", 1)[-1]
    path = path.removeprefix("./").strip("/")
    return f"{within}/{path}" if within else path


def parse_dir(text: str) -> list[str]:
    """`tf dir <folder> /recursive`: the server paths of the files listed
    (a `$/...:` line opens a folder; `$name` lines are subfolders)."""
    files, folder = [], None
    for line in text.splitlines():
        line = line.rstrip()
        if not line or re.fullmatch(r"\d+ item\(s\)", line):
            continue
        if line.startswith("$/") and line.endswith(":"):
            folder = line[:-1].rstrip("/")
        elif line.startswith("$"):
            continue
        elif folder is not None:
            files.append(f"{folder}/{line}")
    return files


# --- dates ---------------------------------------------------------------------

_PS_DATES = (
    "$d = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($env:DEVGRAPH_TF_DATES)) | ConvertFrom-Json;"
    "foreach ($s in @($d)) { [DateTime]::Parse($s, [Globalization.CultureInfo]::CurrentCulture)"
    ".ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ss') }"
)
_FALLBACK_FORMATS = ("%A, %B %d, %Y %I:%M:%S %p", "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %I:%M:%S %p", "%Y-%m-%d %H:%M:%S")


def parse_dates(raw: list[str]) -> list[str]:
    """tf's local-culture dates as UTC ISO strings. On Windows .NET reads them
    in the current culture, the one tf.exe printed them in; elsewhere a few
    invariant formats are tried, as local time."""
    if not raw:
        return []
    if sys.platform == "win32":
        payload = base64.b64encode(json.dumps(raw).encode("utf-8")).decode("ascii")
        try:
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _PS_DATES],
                capture_output=True, text=True, timeout=COMMAND_TIMEOUT_S, stdin=subprocess.DEVNULL,
                env={**os.environ, "DEVGRAPH_TF_DATES": payload},
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise TfError(f"could not read tf's dates: {exc}") from exc
        values = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        if proc.returncode != 0 or len(values) != len(raw):
            raise TfError(f"could not read tf's dates (first {raw[0]!r})")
        return [f"{value}+00:00" for value in values]
    out = []
    for value in raw:
        for fmt in _FALLBACK_FORMATS:
            try:
                moment = datetime.strptime(value, fmt).astimezone()
                break
            except ValueError:
                continue
        else:
            raise TfError(f"unreadable tf date {value!r}")
        out.append(moment.astimezone(timezone.utc).isoformat())
    return out


# --- reads ---------------------------------------------------------------------


def server_path(root: Path) -> str | None:
    return parse_server_path(_text(["info", str(root)], root))


def latest_changeset(root: Path, version: str = "W", item: str | None = None) -> int | None:
    """The newest changeset at or below `version` touching anything under
    `root`, or under server folder `item` (tf still runs in `root`)."""
    return parse_latest(_text(
        ["history", item or str(root), "/recursive", "/noprompt", "/stopafter:1", "/format:brief",
         f"/version:{version}"],
        root, HISTORY_TIMEOUT_S,
    ))


def read_history(root: Path, first: int | None, last: int, max_count: int | None = None) -> list[Changeset]:
    """Changesets `first`..`last` (None: from the beginning) under `root`,
    oldest first; `max_count` keeps the newest that many."""
    version = f"/version:C{first or 1}~C{last}"
    args = ["history", str(root), "/recursive", "/noprompt", "/format:detailed", version]
    if max_count is not None:
        args.append(f"/stopafter:{max_count}")  # newest first, then reversed
        return sorted(parse_history(_text(args, root, HISTORY_TIMEOUT_S)), key=lambda c: c.id)
    args.append("/sort:ascending")
    return sorted(parse_history(_text(args, root, HISTORY_TIMEOUT_S)), key=lambda c: c.id)


def view(root: Path, item: str, changeset: int) -> bytes:
    """The bytes of server item `item` at changeset `changeset` (`tf view`)."""
    with tempfile.TemporaryDirectory() as folder:
        target = Path(folder) / "item"
        run_tf(["view", item, f"/version:C{changeset}", f"/output:{target}", "/noprompt"], root)
        try:
            return target.read_bytes()
        except OSError as exc:
            raise TfError(f"tf view wrote no file for {item}: {exc}") from exc


def work_items(root: Path, changeset: int) -> list[tuple[str, str]]:
    return parse_work_items(_text(["changeset", str(changeset), "/noprompt"], root))


def repo_relative(server_root: str, item: str) -> str | None:
    """`item`'s path under the registered folder's server path (TFVC paths
    are case-insensitive), or None outside it."""
    root = server_root.rstrip("/")
    if item.lower().startswith(root.lower() + "/"):
        return item[len(root) + 1:]
    return None


def to_changes(changesets: list[Changeset], server_root: str) -> list[Change]:
    dates = parse_dates([c.date or "" for c in changesets])
    changes = []
    for changeset, date in zip(changesets, dates):
        paths = sorted({rel for _, item in changeset.items if (rel := repo_relative(server_root, item))})
        changes.append(Change(f"C{changeset.id}", date, changeset.user, tuple(paths)))
    return changes


# --- history sync --------------------------------------------------------------


def _changeset_id(value: str | None) -> int | None:
    match = re.fullmatch(r"C(\d+)", value or "")
    return int(match.group(1)) if match else None


def sync_tfvc_history(
    engine, registry, repo_id: str, max_count: int | None = None, force: bool = False,
    on_initial: Callable[[int], None] | None = None, between_chunks: Callable[[], bool] | None = None,
) -> dict:
    """`sync_git_history` for a TFVC workspace. Modes: "noop" (the workspace
    version is the one synced), "initial", "fast" (only newer changesets),
    "reconcile" (`force`: everything read and written again; or the workspace
    was moved back to an older version, so the newer changesets go), and
    "stopped". Raises `TfError` when tf.exe or the server fails, or Git is
    missing; the code graph is untouched by that."""
    try:
        from devgraph.indexer.git_history.extractor import (
            CommitNode, ExtractionResult, Relationship, _current_py_files, _Pacer, _reconcile_module_recency,
            _stage_module_recency, _stamp_history_format, _Stopped, _upsert_extraction_result,
        )
    except ImportError as exc:  # GitPython refuses to load without the git program
        raise TfError(
            "TFVC history needs Git installed: DevGraph's history code uses GitPython, which won't load "
            f"without the git program ({str(exc).splitlines()[0][:120]}). Install Git, then run "
            "'devgraph index-history'"
        ) from exc
    from devgraph.source_control.tfvc_blame import apply_tfvc_function_recency, log_failures
    from devgraph.indexer.walk import check_repo_root

    record = registry.get(repo_id)
    if record is None:
        raise ValueError(f"no such repo_id: {repo_id}")
    check_repo_root(record.path)
    root = record.path
    latest = latest_changeset(root)
    if latest is None:
        return {"mode": "noop", "commits_indexed": 0, "commits_deleted": 0}
    last = _changeset_id(record.last_indexed_commit)
    if last is not None and not engine.run_cypher(
        "MATCH (c:Commit {repo_id: $repo_id, name: $name}) RETURN c.name LIMIT 1",
        {"repo_id": repo_id, "name": f"C{last}"},
    ):
        last = None  # the graph was wiped since: a first sync again
    if last == latest and not force:
        return {"mode": "noop", "commits_indexed": 0, "commits_deleted": 0}

    pace = _Pacer(between_chunks)
    if last is not None and latest < last and not force:
        newer = [row["name"] for row in engine.run_cypher(
            "MATCH (c:Commit {repo_id: $repo_id}) WHERE c.changeset > $latest RETURN c.name AS name",
            {"repo_id": repo_id, "latest": latest},
        )]
        engine.delete_commits(repo_id, newer)
        failures: dict[str, Exception | None] = {}
        try:
            _reconcile_module_recency(engine, repo_id, pace)
            server_root = server_path(root)
            if server_root is None:
                raise TfError(f"tf info names no server path for {root}")
            apply_tfvc_function_recency(engine, repo_id, root, server_root, latest,
                                        _current_py_files(engine, repo_id), True, pace, failures)
        except _Stopped:
            return {"mode": "stopped", "commits_indexed": 0, "commits_deleted": 0}
        finally:
            log_failures(repo_id, failures)
        _stamp_history_format(engine, repo_id)
        registry.set_last_indexed_commit(repo_id, f"C{latest}")
        return {"mode": "reconcile", "commits_indexed": 0, "commits_deleted": len(newer)}

    mode = "reconcile" if force and last is not None else ("initial" if last is None else "fast")
    server_root = server_path(root)
    if server_root is None:
        raise TfError(f"tf info names no server path for {root}")
    changesets = read_history(root, None if mode != "fast" else last + 1, latest,
                              max_count if mode == "initial" else None)
    if mode == "initial" and on_initial is not None:
        on_initial(len(changesets))
    result = ExtractionResult()
    for changeset, change in zip(changesets, to_changes(changesets, server_root)):
        result.commits.append(CommitNode(change.change_id, repo_id, {
            "message": changeset.comment, "author": change.author, "authored_date": change.timestamp,
            "changeset": changeset.id, "source_control": TFVC,
        }))
        result.relationships.extend(
            Relationship("Commit", change.change_id, "MODIFIES", "Module", path) for path in change.paths
        )
    deleted = 0
    failures: dict[str, Exception | None] = {}
    try:
        if mode == "reconcile":
            engine.delete_commit_modifies(repo_id, [c.sha for c in result.commits])
            _upsert_extraction_result(engine, repo_id, result, pace)
            read = {c.sha for c in result.commits}
            orphans = [row["name"] for row in engine.run_cypher(
                "MATCH (c:Commit {repo_id: $repo_id}) RETURN c.name AS name", {"repo_id": repo_id},
            ) if row["name"] not in read]
            engine.delete_commits(repo_id, orphans)
            deleted = len(orphans)
            _reconcile_module_recency(engine, repo_id, pace)
            apply_tfvc_function_recency(engine, repo_id, root, server_root, latest,
                                        _current_py_files(engine, repo_id), True, pace, failures)
        else:
            _upsert_extraction_result(engine, repo_id, result, pace)
            _stage_module_recency(engine, repo_id, result, pace)
            touched = {rel.target_name for rel in result.relationships}
            apply_tfvc_function_recency(engine, repo_id, root, server_root, latest, touched, False, pace, failures)
        if record.issue_source_enabled:
            _link_work_items(engine, repo_id, root, changesets, pace)
    except _Stopped:
        return {"mode": "stopped", "commits_indexed": 0, "commits_deleted": 0}
    finally:
        log_failures(repo_id, failures)
    _stamp_history_format(engine, repo_id)
    registry.set_last_indexed_commit(repo_id, f"C{latest}")
    from devgraph.indexer.dispatch import sync_git_provider

    sync_git_provider(engine, repo_id, root)  # the schema's git relationships follow history
    return {"mode": mode, "commits_indexed": len(result.commits), "commits_deleted": deleted}


def _link_work_items(engine, repo_id: str, root: Path, changesets: list[Changeset], pace) -> None:
    """Each changeset's associated work items as `Issue` nodes (`kind:
    "work_item"`), `REFERENCES`d by its Commit: one `tf changeset` per changeset."""
    for changeset in changesets:
        linked = work_items(root, changeset.id)
        if linked:
            engine.upsert_nodes([
                {"label": "Issue", "repo_id": repo_id, "name": wid, "properties": {"title": title, "kind": "work_item"}}
                for wid, title in linked
            ])
            engine.upsert_relationships([
                {"from_label": "Commit", "from_name": f"C{changeset.id}", "rel_type": "REFERENCES",
                 "to_label": "Issue", "to_name": wid, "repo_id": repo_id}
                for wid, _ in linked
            ])
        pace()


# --- comparison ----------------------------------------------------------------

_VERSION_REF = re.compile(r"^(?:[Cc]\d+|[TtWw]|[Ll][^\s;/\\@~$]+)$")


class _TfvcBlob:
    """A git-blob-shaped view of one file version, read with `tf view` on first use."""

    mode = 0o100644

    def __init__(self, root: Path, item: str, changeset: int, missing: Callable[[str], Exception]):
        self._root, self._item, self._changeset, self._missing = root, item, changeset, missing
        self._bytes: bytes | None = None

    def _read(self) -> bytes:
        if self._bytes is None:
            try:
                self._bytes = view(self._root, self._item, self._changeset)
            except TfError as exc:
                raise self._missing(f"{self._item} at C{self._changeset}: {exc}") from exc
        return self._bytes

    @property
    def size(self) -> int:
        return len(self._read())

    @property
    def data_stream(self) -> io.BytesIO:
        return io.BytesIO(self._read())

    @property
    def hexsha(self) -> str:
        return hashlib.sha1(self._read()).hexdigest()


#: TFVC's longest server path (TF400889), and characters no item name may hold.
_MAX_SERVER_PATH = 259
_BAD_PATH_CHARS = set('"*?<>|:;\\')


def _folder_ref(arg: str, ref: str, tool: str) -> tuple[str, str]:
    """A branch-folder ref `$/<project>/<folder>[;<version>]` as (folder,
    version; "T" when none), checked without running tf. Raises CompareError."""
    from devgraph.indexer.git_history.compare import CompareError

    def bad(why: str) -> CompareError:
        return CompareError(
            f"{arg} {ref[:100]!r} is not a TFVC branch folder ({why}): {tool} takes $/<project>/<folder>, "
            "optionally ;C<changeset>, ;T, ;W or ;L<label>, or a version of the registered folder"
        )

    folder, _, version = ref.partition(";")
    version = version or "T"
    if not _VERSION_REF.match(version):
        raise bad("unknown version after ';'")
    if len(folder) > _MAX_SERVER_PATH:
        raise bad(f"longer than {_MAX_SERVER_PATH} characters")
    segments = folder[2:].rstrip("/").split("/")
    if segments == [""]:
        raise bad("no team project")
    for segment in segments:
        if segment in ("", ".", "..") or segment != segment.strip():
            raise bad("empty, '.', '..' or space-padded name")
        if any(ch in _BAD_PATH_CHARS or unicodedata.category(ch).startswith("C") for ch in segment):
            raise bad("a character TFVC paths can't hold")
    return "$/" + "/".join(segments), version


def _team_project(path: str) -> str:
    return path[2:].split("/", 1)[0].lower()


@contextmanager
def open_tfvc_comparison(
    root: Path, repo_id: str, base_ref: str, head_ref: str, *, clock: Callable[[], float] = time.monotonic,
    arg_names: tuple[str, str] = ("branch_a", "branch_b"), tool: str = "compare_branches",
):
    """`open_comparison` for a TFVC workspace. A ref is a version of the
    registered folder (`C<changeset>`, `T` latest, `W` the workspace's,
    `L<label>`), or a branch folder of the same team project,
    `$/<project>/<folder>` optionally with `;<version>` (default `T`).

    Two versions of the registered folder: TFVC has no merge base, so the
    older stands in for it, and the files are those the changesets between
    them touched. With a branch folder: a two-point diff of the two folders
    (`tf diff /format:brief`), said so in `notices`. Each file's content is
    read with `tf view` only when its symbols are needed. tf always runs in
    the registered folder, so against its workspace's collection only."""
    from devgraph.indexer.git_history.compare import _COMPARE_DEADLINE_S, CompareError, RefComparison

    deadline = clock() + _COMPARE_DEADLINE_S
    folders: list[str | None] = []
    versions: list[str] = []
    for arg, ref in zip(arg_names, (base_ref, head_ref)):
        if ref.startswith("$/"):
            folder, version = _folder_ref(arg, ref, tool)
        elif _VERSION_REF.match(ref):
            folder, version = None, ref
        else:
            raise CompareError(
                f"{arg} {ref[:100]!r} is not a TFVC version: use C<changeset>, T (latest), W (the workspace's), "
                "L<label>, or a branch folder $/<project>/<folder>[;<version>]"
            )
        folders.append(folder)
        versions.append(version)

    server_root = None
    if any(folders):
        try:
            server_root = server_path(root)
        except TfError as exc:
            raise CompareError(f"tf failed while comparing {base_ref!r} and {head_ref!r}: {exc}") from exc
        if server_root is None:
            raise CompareError(f"tf info names no server path for repository {repo_id!r}")
        for arg, ref, folder in zip(arg_names, (base_ref, head_ref), folders):
            if folder is not None and _team_project(folder) != _team_project(server_root):
                raise CompareError(
                    f"{arg} {ref[:100]!r} is outside team project {server_root[2:].split('/')[0]!r} of repository "
                    f"{repo_id!r}: {tool} compares branch folders of the registered folder's team project"
                )

    found: list[int] = []
    for arg, ref, folder, version in zip(arg_names, (base_ref, head_ref), folders, versions):
        try:
            changeset = latest_changeset(root, version, folder)
        except TfError as exc:
            raise CompareError(f"{arg} {ref[:100]!r} is unknown in repository {repo_id!r}: {exc}") from exc
        if changeset is None:
            raise CompareError(f"{arg} {ref[:100]!r} names no changeset in repository {repo_id!r}")
        found.append(changeset)
    base, head = found

    def missing(message: str) -> Exception:
        return CompareError(f"tf could not read {message}")

    notices: list[str] = []
    if server_root is not None:
        base_folder, head_folder = (folder or server_root for folder in folders)
        changes = _folder_changes(root, base_folder, base, head_folder, head, missing, base_ref, head_ref)
        merge_base = base
        notices.append(
            f"TFVC branch folders: a two-point diff of {base_folder} at C{base} and {head_folder} at C{head}. "
            "TFVC has no merge base, so changes made on the base since the branches diverged show as reversed "
            "changes on the head."
        )
    else:
        merge_base = min(base, head)
        changes = _version_changes(root, merge_base, head, missing, base_ref, head_ref, repo_id)
    yield RefComparison(
        repo=None, base_ref=base_ref, head_ref=head_ref,
        base_commit=SimpleNamespace(hexsha=f"C{base}"), head_commit=SimpleNamespace(hexsha=f"C{head}"),
        merge_base=SimpleNamespace(hexsha=f"C{merge_base}"), changes=changes, deadline=deadline, clock=clock,
        notices=notices,
    )


def _version_changes(root: Path, since: int, head: int, missing, base_ref: str, head_ref: str, repo_id: str) -> list:
    """The files the changesets after `since` up to `head` touched under the registered folder."""
    from devgraph.indexer.git_history.compare import CompareError, FileChange

    changes: list[FileChange] = []
    if head <= since:
        return changes
    try:
        server_root = server_path(root)
        changesets = read_history(root, since + 1, head)
    except TfError as exc:
        raise CompareError(f"tf failed while comparing {base_ref!r} and {head_ref!r}: {exc}") from exc
    if server_root is None:
        raise CompareError(f"tf info names no server path for repository {repo_id!r}")
    first: dict[str, str] = {}
    latest: dict[str, tuple[str, str]] = {}
    for changeset in changesets:
        for kinds, item in changeset.items:
            rel = repo_relative(server_root, item)
            if rel is None or item.endswith("/"):
                continue
            first.setdefault(rel, kinds.lower())
            latest[rel] = (kinds.lower(), item)
    for rel in sorted(latest):
        kinds, item = latest[rel]
        added = any(word in first[rel] for word in ("add", "branch", "undelete")) or (
            "rename" in first[rel] and "source rename" not in first[rel])
        removed = "delete" in kinds
        if added and removed:
            continue
        status = "added" if added else "removed" if removed else "modified"
        changes.append(FileChange(
            rel, status, None,
            None if added else _TfvcBlob(root, item, since, missing),
            None if removed else _TfvcBlob(root, item, head, missing),
        ))
    return changes


def _folder_changes(root: Path, base_folder: str, base: int, head_folder: str, head: int, missing,
                    base_ref: str, head_ref: str) -> list:
    """The files that differ between `base_folder` at `base` and `head_folder` at `head`."""
    from devgraph.indexer.git_history.compare import CompareError, FileChange

    try:
        text = _text([
            "diff", f"{base_folder};C{base}", f"{head_folder};C{head}", "/recursive", "/format:brief", "/noprompt",
        ], root, HISTORY_TIMEOUT_S)
        entries: list[tuple[str, str]] = []
        for rel, kind, status in parse_diff_brief(text, base_folder, head_folder):
            if kind == "file":
                entries.append((rel, status))
                continue
            folder, version = (base_folder, base) if status == "removed" else (head_folder, head)
            listed = parse_dir(_text(["dir", f"{folder}/{rel};C{version}", "/recursive", "/noprompt"], root,
                                     HISTORY_TIMEOUT_S))
            entries.extend((repo_relative(folder, item) or item, status) for item in listed)
    except TfError as exc:
        raise CompareError(f"tf failed while comparing {base_ref!r} and {head_ref!r}: {exc}") from exc
    changes = []
    for rel, status in sorted(set(entries)):
        changes.append(FileChange(
            rel, status, None,
            None if status == "added" else _TfvcBlob(root, f"{base_folder}/{rel}", base, missing),
            None if status == "removed" else _TfvcBlob(root, f"{head_folder}/{rel}", head, missing),
        ))
    return changes


# --- provider ------------------------------------------------------------------


def _relevant(path: Path) -> bool:
    """A get or check-in rewrites the workspace's version files; an edit only
    the pending changes (`pendingchanges.tf1`), which says nothing of history."""
    return not path.name.lower().startswith("pendingchanges")


class TfvcProvider:
    kind = TFVC

    def sync_history(self, engine, registry, repo_id: str, **kwargs) -> dict:
        return sync_tfvc_history(engine, registry, repo_id, **kwargs)

    def iter_changes(self, root: Path, since: str | None = None) -> Iterator[Change]:
        latest = latest_changeset(root)
        if latest is None:
            return
        first = _changeset_id(since)
        if first is not None and first >= latest:
            return
        server_root = server_path(root)
        if server_root is None:
            raise TfError(f"tf info names no server path for {root}")
        yield from to_changes(read_history(root, None if first is None else first + 1, latest), server_root)

    def state_watch(self, root: Path) -> StateWatch | None:
        """A local workspace's `$tf` folder (its own files); a server
        workspace has nothing to watch."""
        folder = admin_dir(root)
        return None if folder is None else StateWatch(((folder, False),), _relevant)

    def open_comparison(self, root: Path, repo_id: str, base_ref: str, head_ref: str, **kwargs):
        return open_tfvc_comparison(root, repo_id, base_ref, head_ref, **kwargs)
