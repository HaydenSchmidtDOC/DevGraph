"""Capture real tf.exe output from a TFVC workspace as sanitized test fixtures
(issue #62). Read-only: runs only `tf info`, `history`, `changeset`, `diff`,
`dir`, `merges` and `workspaces`, never through a shell, stdin closed.

Every output is decoded as DevGraph decodes it (`tfvc.decode_output`: UTF-8,
or Windows' ANSI code page) and sanitized before anything is written: server
URLs, collection, team project, folder and file names (`tf dir`'s too), user
and display names, domains, emails, workspace, owner and computer names, local
paths, comments, check-in note values and work item titles become fictional
values; the layout, column widths, dates, numbers, change types and version
suffixes (`;C74570`) stay. A leak check then looks for
every real value seen (and this machine's name, your user name and the
workspace owner, plus any --forbid string) in the sanitized text, and
writes nothing if one is still there.

Usage (the venv's python, from the repository root):
    python scripts/tfvc_capture.py --workspace C:\\work\\Demo\\Main --changeset 1234 \\
        --base-ref $/Demo/Main --head-ref $/Demo/Dev --forbid "Jane Doe,contoso"

Writes <out>/<name>_captured.txt and <out>/meta.json; review them before
committing. See docs/tfvc-smoke-checklist.md.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import socket
import sys
from pathlib import Path

#: Folder names too generic to identify anything, kept as they are.
GENERIC = {"main", "dev", "development", "release", "releases", "trunk", "branches", "src", "source", "test",
           "tests", "lib", "bin", "docs", "app", "build", "tools", "scripts", "feature", "features"}
FAKE_USERS = ["Ana Example", "Ben Example", "Cy Example", "Dee Example", "Eli Example", "Fay Example"]
FAKE_URL = "https://tfs.example/tfs/DefaultCollection"
FAKE_LOCAL = r"C:\work\Demo"

_URL = re.compile(r"https?://[^\s'\"<>]+")
_SERVER_PATH = re.compile(r"\$/[^:;\]\r\n\"]*")
_LOCAL_PATH = re.compile(r"\b[A-Za-z]:\\[^\r\n:;\"]*")
_LOCAL_ABSOLUTE = re.compile(r"^\s*(?:[A-Za-z]:[\\/]|\\\\)")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PERSON_FIELD = re.compile(r"^(\s*)(User|Checked in by|Owner|Lock owner|Assigned To|Author)(\s*:\s*)(.*?)\s*$")
_NAME_FIELD = re.compile(r"^(\s*)(Workspace|Computer|Collection|Server|Name)(\s*:\s*)(.*?)\s*$")
_SECTION = re.compile(r"^\S[^:]*:\s*$")
_FIELD = re.compile(r"^\S[^:]*:\s?.*$")
_DIFF_ONLY = re.compile(r"^(.+?)( : \[(?:file|folder) found only (?:in|under): )(.+?)(\]\s*)$")
_DIFF_DIFFERS = re.compile(r"^(.+?)(: files differ\s*)$")


class Sanitizer:
    """One mapping of real to fictional values, kept across every output of a capture."""

    def __init__(self) -> None:
        self.users: dict[str, str] = {}
        self.segments: dict[str, str] = {}
        self.names: dict[str, str] = {}
        self.seen: set[str] = set()  # every real value replaced: the leak check's list
        self.comments = 0

    # --- values ---

    def user(self, value: str) -> str:
        value = value.strip()
        if not value or value in FAKE_USERS:
            return value
        key = value.lower()
        if key not in self.users:
            n = len(self.users)
            self.users[key] = FAKE_USERS[n] if n < len(FAKE_USERS) else f"User{n + 1} Example"
        self._see(value)
        for part in re.split(r"[\\\s@.]+", value):
            self._see(part)
        return self.users[key]

    def name(self, value: str, kind: str) -> str:
        value = value.strip()
        if not value:
            return value
        key = (kind, value.lower())
        if key not in self.names:
            self.names[key] = f"{kind}{sum(k[0] == kind for k in self.names) + 1}"
        self._see(value)
        return self.names[key]

    def segment(self, value: str, index: int) -> str:
        if not value or value.lower() in GENERIC:
            return value
        key = (index == 0, value.lower())
        if key not in self.segments:
            if index == 0:
                count = sum(1 for k in self.segments if k[0])
                self.segments[key] = "Demo" if count == 0 else f"Demo{count + 1}"
            else:
                stem, dot, ext = value.rpartition(".")
                count = sum(1 for k in self.segments if not k[0]) + 1
                self.segments[key] = f"file{count}.{ext}" if dot and stem and len(ext) <= 8 else f"dir{count}"
        self._see(value)
        return self.segments[key]

    def server_path(self, path: str) -> str:
        """A server path's names replaced; a deletion id or version suffix
        (`;X12`, `;C74570`, `;T`, `;W`) is kept, since the parsers must meet it."""
        trailing = path[len(path.rstrip()):]
        body = path.rstrip()
        suffix = re.search(r";(?:[XC]\d+|[TW])$", body, re.IGNORECASE)
        if suffix:
            body = body[:suffix.start()]
        parts = body[2:].split("/")
        mapped = [self.segment(p, i) for i, p in enumerate(parts)]
        return "$/" + "/".join(mapped) + (suffix.group(0) if suffix else "") + trailing

    def relative_path(self, path: str) -> str:
        sep = "\\" if "\\" in path else "/"
        return sep.join(self.segment(p, i + 1) for i, p in enumerate(path.strip().split(sep)))

    def url(self, match: re.Match) -> str:
        url = match.group(0)
        host = re.sub(r"^https?://", "", url).split("/")[0].split(":")[0]
        self._see(host)
        for part in host.split("."):
            self._see(part)
        for part in url.split("/")[3:]:
            self._see(part)
        return FAKE_URL

    def _see(self, value: str) -> None:
        if len(value) >= 3 and not value.isdigit():
            self.seen.add(value)

    def comment(self) -> str:
        self.comments += 1
        return f"Comment {self.comments}"

    # --- text ---

    def text(self, text: str) -> str:
        out: list[str] = []
        section = None
        columns: list[tuple[int, int, str]] | None = None
        for line in text.splitlines():
            if re.match(r"^-{20,}\s*$", line):  # between two changesets
                section, columns = None, None
                out.append(line)
                continue
            if not line.startswith((" ", "\t")) and line.strip():
                if _SECTION.match(line):
                    section = line.strip()[:-1].strip().lower()
                    columns = None
                    out.append(line)
                    continue
                if _FIELD.match(line) and section in ("comment", "check-in notes", "work items", "policy warnings"):
                    section = None
            if section == "comment" and line.strip():
                out.append(re.match(r"\s*", line).group(0) + self.comment())
            elif section == "check-in notes" and line.strip() and not line.strip().endswith(":"):
                out.append(re.match(r"\s*", line).group(0) + "Note value")
            elif section == "policy warnings" and line.strip():
                out.append(re.match(r"\s*", line).group(0) + "Policy warning")
            elif section == "work items" and line.strip():
                if re.match(r"^\s+ID\s", line):
                    columns = _header_columns(line)
                    out.append(line)
                elif re.match(r"^\s+-+[\s-]*$", line) or columns is None and not re.match(r"^\s+\d", line):
                    out.append(line)
                else:
                    out.append(self._work_item(line, columns))
            else:
                out.append(self.line(line))
        return "\n".join(out) + ("\n" if text.endswith("\n") else "")

    def _work_item(self, line: str, columns: list[tuple[int, int, str]] | None) -> str:
        if columns is None:  # id and title only (the docs' layout)
            match = re.match(r"^(\s+\d+\s+)(.*)$", line)
            self._see(match.group(2).strip())
            self.comments += 1
            return match.group(1) + f"Work item title {self.comments}"
        chars = list(line)
        for start, end, title in reversed(columns):  # right to left: the title may change length
            last = end >= 10**6
            value = line[start:None if last else end].strip() if start < len(line) else ""
            if title == "Title":
                self._see(value)
                self.comments += 1
                chars[start:] = list(f"Work item title {self.comments}")
            elif title == "Assigned To" and value:
                width = end - start
                chars[start:end] = list(self.user(value)[:width - 1].ljust(width))
        return "".join(chars).rstrip()

    def line(self, line: str) -> str:
        person = _PERSON_FIELD.match(line)
        if person:
            indent, key, sep, value = person.groups()
            return f"{indent}{key}{sep}{self.user(value) if value else ''}"
        named = _NAME_FIELD.match(line)
        if named:
            indent, key, sep, value = named.groups()
            if _URL.search(value):
                return f"{indent}{key}{sep}{_URL.sub(self.url, value)}"
            return f"{indent}{key}{sep}{self.name(value, key) if value else ''}"
        only = _DIFF_ONLY.match(line)
        if only:
            path, mid, folder, end = only.groups()
            return f"{self._any_path(path)}{mid}{self.server_path(folder)}{end}"
        differs = _DIFF_DIFFERS.match(line)
        if differs:
            return self._any_path(differs.group(1)) + differs.group(2)
        line = _URL.sub(self.url, line)
        line = _EMAIL.sub(lambda m: (self._see(m.group(0)), "user@example.com")[1], line)
        line = _LOCAL_PATH.sub(lambda m: (self._local(m.group(0)), FAKE_LOCAL)[1], line)
        line = _SERVER_PATH.sub(lambda m: self.server_path(m.group(0)), line)
        if re.match(r"^\$[^/]", line):  # a `tf dir` subfolder
            return "$" + self.segment(line[1:].strip(), 1)
        return line

    def dir_listing(self, text: str) -> str:
        """`tf dir /recursive`: a `$/...:` line per folder, `$name` subfolders,
        and file names alone on their lines, which `text` would leave as they are."""
        out = []
        for line in text.splitlines():
            name = line.strip()
            if not name or name.startswith("$") or re.fullmatch(r"\d+ item\(s\)", name):
                out.append(self.line(line))
            else:
                out.append(line[:len(line) - len(line.lstrip())] + self.segment(name, 1))
        return "\n".join(out) + ("\n" if text.endswith("\n") else "")

    def _any_path(self, path: str) -> str:
        if path.startswith("$/"):
            return self.server_path(path)
        if _LOCAL_ABSOLUTE.match(path):
            return self.local_path(path)
        return self.relative_path(path)

    def local_path(self, path: str) -> str:
        """A local path (tf diff names a changed file by its path in the
        workspace) under the fictional workspace folder, its names replaced;
        it stays a local path, which the diff parser reads by its file name."""
        self._local(path)
        parts = [p for p in re.split(r"[\\/]", path.strip()) if p][1:]
        return FAKE_LOCAL + "".join("\\" + self.segment(p, i + 1) for i, p in enumerate(parts))

    def _local(self, path: str) -> None:
        for part in re.split(r"[\\/]", path.strip()):
            if part.lower() not in GENERIC and part.lower() not in ("users", "c:", "d:", "work", "source", "repos"):
                self._see(part)

    def table(self, text: str, user_column: str, comment_column: str | None) -> str:
        """A table under a header and a dashes line (`tf history /format:brief`,
        `tf merges`): the user (and comment) column rewritten in place."""
        lines = text.splitlines()
        out, spans = [], None
        for i, line in enumerate(lines):
            if spans is None and i > 0 and re.fullmatch(r"[-\s]+", line) and "-" in line:
                spans = _dash_spans(line, lines[i - 1])
                out.append(line)
                continue
            if spans is None or not line.strip():
                out.append(self.line(line) if spans is None and i > 0 else line)
                continue
            chars = list(line)
            for start, end, title in spans:
                if title.lower() not in (user_column.lower(), (comment_column or "").lower()):
                    continue
                value = line[start:end].strip() if start < len(line) else ""
                if not value:
                    continue
                new = self.user(value) if title.lower() == user_column.lower() else self.comment()
                if title.lower() != user_column.lower():
                    self._see(value)
                width = end - start if end < len(line) else len(line) - start
                field = new[:width].ljust(width) if end < len(line) else new
                chars[start:start + width] = list(field)
            out.append("".join(chars).rstrip())
        return "\n".join(out) + ("\n" if text.endswith("\n") else "")


def _header_columns(header: str) -> list[tuple[int, int, str]]:
    """(start, end, title) of each column of a work item header (`Assigned To` is one column)."""
    titles = [(m.start(), m.group(0)) for m in re.finditer(r"Assigned To|\S+", header)]
    return [(start, titles[i + 1][0] if i + 1 < len(titles) else 10**6, title)
            for i, (start, title) in enumerate(titles)]


def _dash_spans(dashes: str, header: str) -> list[tuple[int, int, str]]:
    runs = [(m.start(), m.end()) for m in re.finditer(r"-+", dashes)]
    if len(runs) == 1:  # one dashes line under the whole header (`tf merges`): the header's words
        found = [(m.start(), m.group(0)) for m in re.finditer(r"Merged in Changeset|\S+", header)]
        runs = [(s, found[i + 1][0] if i + 1 < len(found) else 10**6) for i, (s, _) in enumerate(found)]
        return [(s, e, t) for (s, e), (_, t) in zip(runs, found)]
    return [(s, runs[i + 1][0] if i + 1 < len(runs) else 10**6, header[s:e].strip())
            for i, (s, e) in enumerate(runs)]


def leaks(texts: dict[str, str], forbidden: set[str]) -> list[tuple[str, str]]:
    """(file, value) for every forbidden value (3+ characters) still in a text, case-insensitive."""
    found = []
    for name, text in texts.items():
        low = text.lower()
        for value in sorted(forbidden, key=len, reverse=True):
            if len(value) >= 3 and value.lower() in low and value not in FAKE_USERS:
                found.append((name, value))
    return found


def default_forbidden(workspaces_text: str = "") -> set[str]:
    """This machine's name, the user's name and domain, and the workspace owners
    and computers `tf workspaces` names: never in a fixture."""
    values = {socket.gethostname(), getpass.getuser(), os.environ.get("USERDOMAIN", ""),
              os.environ.get("COMPUTERNAME", ""), os.environ.get("USERNAME", "")}
    for line in workspaces_text.splitlines():
        match = re.match(r"^\s*(Owner|Computer|Workspace)\s*:\s*(.+?)\s*$", line)
        if match:
            values.add(match.group(2))
            values.update(re.split(r"[\\\s]+", match.group(2)))
    return {v for v in values if v and len(v) >= 3}


def _versioned(ref: str) -> str:
    """A server path with `;T` (latest) unless it names a version."""
    return ref if ";" in ref else f"{ref};T"


def capture(workspace: Path, changeset: int | None, base_ref: str | None, head_ref: str | None,
            dir_folder: str | None, count: int) -> tuple[dict[str, str], str]:
    """The raw outputs, by fixture name, and `tf workspaces` (for the leak check only)."""
    from devgraph.source_control import tfvc

    def tf(*args: str) -> str:
        return tfvc._text(list(args), workspace, tfvc.HISTORY_TIMEOUT_S)

    raw = {"info": tf("info", str(workspace))}
    raw["history_detailed"] = tf("history", str(workspace), "/recursive", "/noprompt", "/format:detailed",
                                 f"/stopafter:{count}")
    raw["history_brief"] = tf("history", str(workspace), "/recursive", "/noprompt", "/format:brief",
                              f"/stopafter:{count}")
    number = changeset or tfvc.parse_latest(raw["history_brief"])
    if number is not None:
        raw["changeset"] = tf("changeset", str(number), "/noprompt")
    if base_ref and head_ref:
        # With a version on each ref, as DevGraph runs it: without one tf.exe prints the
        # mapped folders' local paths in the headers instead (issue #62 lab rerun).
        raw["diff_brief"] = tf("diff", _versioned(base_ref), _versioned(head_ref), "/recursive", "/format:brief",
                               "/noprompt")
        raw["merges_brief"] = tf("merges", base_ref, head_ref, "/recursive", "/format:brief", "/noprompt")
    if dir_folder:
        raw["dir_recursive"] = tf("dir", dir_folder, "/recursive", "/noprompt")
    try:
        workspaces = tf("workspaces", "/format:detailed")
    except tfvc.TfError:
        workspaces = ""
    return raw, workspaces


def sanitize_all(raw: dict[str, str]) -> tuple[dict[str, str], Sanitizer]:
    sanitizer = Sanitizer()
    out = {}
    for name, text in raw.items():
        if name == "history_brief":
            out[name] = sanitizer.table(text, "User", "Comment")
        elif name == "merges_brief":
            out[name] = sanitizer.table(text, "Author", None)
        elif name == "dir_recursive":
            out[name] = sanitizer.dir_listing(text)
        else:
            out[name] = sanitizer.text(text)
    return out, sanitizer


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--workspace", required=True, type=Path, help="a folder in a TFVC workspace")
    parser.add_argument("--out", type=Path, default=Path("tests/fixtures/tfvc/captured"))
    parser.add_argument("--changeset", type=int, help="a changeset with associated work items (default: newest)")
    parser.add_argument("--base-ref", help="a branch folder for tf diff/merges, e.g. $/Demo/Main")
    parser.add_argument("--head-ref", help="the other branch folder, e.g. $/Demo/Dev")
    parser.add_argument("--dir-folder", help="a small server folder for tf dir /recursive")
    parser.add_argument("--count", type=int, default=5, help="changesets of history to capture")
    parser.add_argument("--forbid", default="", help="comma-separated values that must not appear")
    args = parser.parse_args(argv)

    from devgraph.source_control import tfvc

    raw, workspaces = capture(args.workspace.resolve(), args.changeset, args.base_ref, args.head_ref,
                              args.dir_folder, args.count)
    clean, sanitizer = sanitize_all(raw)
    forbidden = sanitizer.seen | default_forbidden(workspaces) | {v.strip() for v in args.forbid.split(",") if v.strip()}
    found = leaks(clean, forbidden)
    if found:
        for name, value in found:
            print(f"LEAK {name}: {value[:2]}{'*' * max(len(value) - 2, 1)} is still in the sanitized output",
                  file=sys.stderr)
        print("Nothing written. Sanitize by hand or report the layout (issue #62).", file=sys.stderr)
        return 2
    args.out.mkdir(parents=True, exist_ok=True)
    for name, text in clean.items():
        (args.out / f"{name}_captured.txt").write_text(text, encoding="utf-8", newline="\n")
    meta = {"tf": " ".join(tfvc.find_tf() or []).rsplit("\\", 1)[-1], "codepage": tfvc._encoding(),
            "files": sorted(f"{name}_captured.txt" for name in clean)}
    (args.out / "meta.json").write_text(json.dumps(meta, indent=1) + "\n", encoding="utf-8")
    print(f"Wrote {len(clean)} sanitized file(s) to {args.out}; review them before committing.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
