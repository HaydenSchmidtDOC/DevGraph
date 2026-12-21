"""A stand-in for tf.exe answering from a scripted changeset list, in the
output formats of tests/fixtures/tfvc/ (see its README for provenance)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from devgraph.source_control import tfvc

SEP = "-" * 79


@dataclass
class FakeChangeset:
    id: int
    user: str
    date: str  # ISO, UTC
    comment: str
    items: list[tuple[str, str]]  # (change types, repo-relative path or full $/ path)
    work_items: list[tuple[str, str]] = field(default_factory=list)


class FakeTf:
    """Install with `install(monkeypatch)`; `calls` records every command."""

    def __init__(self, server_root: str = "$/Demo/Main", changesets: list[FakeChangeset] | None = None,
                 contents: dict[tuple[str, int], bytes | None] | None = None):
        self.server_root = server_root
        self.changesets = list(changesets or [])
        self.workspace_version: int | None = None  # None: the newest changeset
        self.contents = contents or {}
        self.calls: list[list[str]] = []
        self.cwds: list[Path] = []
        self.fail: str | None = None  # a message every command fails with
        self.diff_paths = "relative"  # how `tf diff /format:brief` prints a path: "relative" or "full"
        self.diff_versions = False  # echo each folder's `;C<n>` after it, as tf.exe 16.171 does (issue #62)
        self.diff_bom = False  # a UTF-8 byte order mark first, as tf.exe 17.14 writes (issue #62)
        # "flat": one header, paths relative to the compared folders (the inferred layout);
        # "sections": as real tf.exe prints it (issue #62 lab rerun), a section per subfolder on both
        # sides, one-sided items named relative to their section, changed files by local path.
        self.diff_layout = "flat"

    def install(self, monkeypatch) -> FakeTf:
        monkeypatch.setattr(tfvc, "run_tf", self.run)
        monkeypatch.setattr(tfvc, "find_tf", lambda: ["tf"])
        monkeypatch.setattr(tfvc, "parse_dates", fake_parse_dates)
        return self

    def item(self, path: str) -> str:
        return path if path.startswith("$/") else f"{self.server_root}/{path}"

    def _version(self, spec: str) -> int:
        top = self.workspace_version or max((c.id for c in self.changesets), default=0)
        spec = spec.upper()
        if spec in ("W", "T"):
            return top if spec == "W" else max((c.id for c in self.changesets), default=0)
        if spec.startswith("C"):
            return int(spec[1:])
        raise tfvc.TfError(f"tf history failed: TF14021: The label {spec} does not exist.")

    def run(self, args: list[str], cwd: Path, timeout: float = 60) -> bytes:
        self.calls.append(list(args))
        self.cwds.append(Path(cwd))
        if self.fail:
            raise tfvc.TfError(f"tf {args[0]} failed: {self.fail}")
        command = args[0]
        if command == "info":
            return render_info(self.server_root).encode()
        if command == "changeset":
            changeset = next(c for c in self.changesets if c.id == int(args[1]))
            return render_changeset(changeset, self).encode()
        if command == "view":
            version = int(next(a for a in args if a.startswith("/version:C"))[len("/version:C"):])
            target = Path(next(a for a in args if a.startswith("/output:"))[len("/output:"):])
            known = [(cs, data) for (item, cs), data in self.contents.items() if item == args[1] and cs <= version]
            if not known or max(known)[1] is None:
                raise tfvc.TfError(f"tf view failed: No items match {args[1]}")
            target.write_bytes(max(known)[1])
            return b""
        if command == "diff":
            return (b"\xef\xbb\xbf" if self.diff_bom else b"") + self.render_diff(args).encode()
        if command == "dir":
            folder, _, version = args[1].partition(";")
            files = sorted(self.tree(folder, self._version(version)))
            return render_dir(folder, files).encode()
        assert command == "history", args
        options = {a.split(":", 1)[0]: a.split(":", 1)[1] if ":" in a else "" for a in args if a.startswith("/")}
        version = options.get("/version", "W")
        if "~" in version:
            low, high = (self._version(v) for v in version.split("~"))
        else:
            low, high = 1, self._version(version)
        selected = sorted((c for c in self.changesets if low <= c.id <= high), key=lambda c: -c.id)
        if args[1].startswith("$/"):  # a server folder: the changesets touching it
            folder = args[1].lower().rstrip("/") + "/"
            selected = [c for c in selected if any(self.item(p).lower().startswith(folder) for _, p in c.items)]
        if "/stopafter" in options:
            selected = selected[:int(options["/stopafter"])]
        if options.get("/sort") == "ascending":
            selected.reverse()
        if options.get("/format") == "brief":
            return render_brief(selected).encode()
        return render_detailed(selected, self).encode()


    def tree(self, folder: str, version: int) -> dict[str, bytes]:
        """The files under server `folder` at `version` (relative path: bytes), from `contents`."""
        latest: dict[str, tuple[int, bytes | None]] = {}
        prefix = folder.lower().rstrip("/") + "/"
        for (item, cs), data in self.contents.items():
            if item.lower().startswith(prefix) and cs <= version and cs >= latest.get(item, (-1, None))[0]:
                latest[item] = (cs, data)
        return {item[len(prefix):]: data for item, (_, data) in latest.items() if data is not None}

    def render_diff(self, args: list[str]) -> str:
        """`tf diff A;C<n> B;C<m> /recursive /format:brief` in tf.exe's resource-string layout
        (tests/fixtures/tfvc/diff_brief_inferred.txt)."""
        (base, vb), (head, vh) = ((p.split(";")[0], self._version(p.split(";")[1])) for p in args[1:3])
        left, right = self.tree(base, vb), self.tree(head, vh)
        named = {base: args[1], head: args[2]} if self.diff_versions else {base: base, head: head}
        if self.diff_layout == "sections":
            return self._render_sections(base, head, left, right, named)
        lines = [f"Diff folder   : {named[base]}", f"against folder: {named[head]}"]

        def shown(rel):
            return f"{base}/{rel}" if self.diff_paths == "full" else rel.replace("/", "\\")

        def only(paths, folder, other):
            done = set()
            for rel in sorted(paths):
                top = rel.split("/")[0]
                if "/" in rel and not any(o.split("/")[0] == top for o in other):
                    if top not in done:
                        done.add(top)
                        lines.append(f"{top} : [folder found only under: {named[folder]}]")
                else:
                    lines.append(f"{rel if self.diff_paths == 'relative' else folder + '/' + rel} : "
                                 f"[file found only in: {named[folder]}]")

        only(set(left) - set(right), base, right)
        only(set(right) - set(left), head, left)
        lines += [f"{shown(rel)}: files differ" for rel in sorted(set(left) & set(right)) if left[rel] != right[rel]]
        return "\n".join(lines) + "\n"


    @staticmethod
    def _render_sections(base: str, head: str, left: dict[str, bytes], right: dict[str, bytes],
                         named: dict[str, str]) -> str:
        """The layout real tf.exe prints (16.171 and 17.14 alike): a section per folder
        present on both sides, shallowest first; in each, the one-sided subfolders and
        files named relative to it, then the files that differ by their local path
        (the head's, in a workspace mapping `$/` to `C:\\work`)."""
        def folders(tree):
            return {rel.rsplit("/", 1)[0] if "/" in rel else "" for rel in tree} | {
                "/".join(rel.split("/")[:i]) for rel in tree for i in range(1, rel.count("/") + 1)}

        def children(tree, folder):
            prefix = folder + "/" if folder else ""
            names = [rel[len(prefix):] for rel in tree if rel.startswith(prefix)]
            return {n for n in names if "/" not in n}, {n.split("/")[0] for n in names if "/" in n}

        def at(side, folder):
            path, _, version = named[side].partition(";")
            return path + (f"/{folder}" if folder else "") + (f";{version}" if version else "")

        lines = []
        for folder in sorted(folders(left) & folders(right), key=lambda f: (f.count("/") if f else -1, f)):
            lines += [f"Diff folder   : {at(base, folder)}", f"against folder: {at(head, folder)}", "=" * 67]
            (lf, ld), (rf, rd) = children(left, folder), children(right, folder)
            lines += [f"{d} : [folder found only under: {at(base, folder)}]" for d in sorted(ld - rd)]
            lines += [f"{d} : [folder found only under: {at(head, folder)}]" for d in sorted(rd - ld)]
            lines += [f"{f} : [file found only in: {at(base, folder)}]" for f in sorted(lf - rf)]
            lines += [f"{f} : [file found only in: {at(head, folder)}]" for f in sorted(rf - lf)]
            for name in sorted(lf & rf):
                rel = f"{folder}/{name}" if folder else name
                if left[rel] != right[rel]:
                    lines.append("C:\\work" + f"{head[1:]}/{rel}".replace("/", "\\") + ": files differ")
            lines.append("")
        return "\n".join(lines) + "\n"


def render_dir(folder: str, files: list[str]) -> str:
    """`tf dir <folder> /recursive` (tests/fixtures/tfvc/dir_recursive_inferred.txt)."""
    by_folder: dict[str, list[str]] = {}
    for rel in files:
        parent, _, name = f"{folder}/{rel}".rpartition("/")
        by_folder.setdefault(parent, []).append(name)
    out = []
    for parent in sorted(by_folder):
        subs = sorted({p[len(parent) + 1:].split("/")[0] for p in by_folder if p.startswith(parent + "/")})
        out += [f"{parent}:"] + [f"${s}" for s in subs] + sorted(by_folder[parent]) + [""]
    return "\n".join(out + [f"{len(files)} item(s)"]) + "\n"


def us_date(iso: str) -> str:
    """An en-US full date/time, as the docs' samples print them."""
    moment = datetime.fromisoformat(iso)
    return f"{moment:%A}, {moment:%B} {moment.day}, {moment.year} {int(moment.strftime('%I'))}:{moment:%M:%S %p}"


def fake_parse_dates(raw: list[str]) -> list[str]:
    """`tfvc.parse_dates` for the fake's en-US dates, read as UTC."""
    return [datetime.strptime(value, "%A, %B %d, %Y %I:%M:%S %p").strftime("%Y-%m-%dT%H:%M:%S+00:00")
            for value in raw]


def render_info(server_root: str) -> str:
    text = (Path(__file__).resolve().parents[1] / "fixtures" / "tfvc" / "info_inferred.txt").read_text()
    return text.replace("$/Demo/Main", server_root)


def render_brief(changesets: list[FakeChangeset]) -> str:
    lines = ["Changeset User              Date       Comment", "--------- ----------------- ---------- --------"]
    for c in changesets:
        lines.append(f"{c.id:<9} {c.user:<17} {datetime.fromisoformat(c.date):%m/%d/%Y} {c.comment[:40]}")
    return "\n".join(lines) + "\n"


def render_detailed(changesets: list[FakeChangeset], tf: FakeTf) -> str:
    out = []
    for c in changesets:
        out += [SEP, f"Changeset: {c.id}", f"User: {c.user}", f"Date: {us_date(c.date)}", "", "Comment:"]
        out += [f"  {line}" for line in c.comment.splitlines()] + ["", "Items:"]
        width = max(len(kind) for kind, _ in c.items) if c.items else 0
        out += [f"  {kind:<{width}} {tf.item(path)}" for kind, path in c.items] + [""]
    return "\n".join(out) + "\n"


def render_changeset(c: FakeChangeset, tf: FakeTf) -> str:
    out = [f"Changeset: {c.id}", f"User: {c.user}", f"Date: {us_date(c.date)}", "", "Comment:", f"  {c.comment}",
           "", "Items:"] + [f"  {kind} {tf.item(path)}" for kind, path in c.items]
    if c.work_items:
        out += ["", "Work Items:", "  ID     Title", "  ------ ------------------------------"]
        out += [f"  {wid:<6} {title}" for wid, title in c.work_items]
    return "\n".join(out) + "\n"


def strip_deletion(item: str) -> str:
    return re.sub(r";X\d+$", "", item)
