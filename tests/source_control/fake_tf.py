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
                 contents: dict[tuple[str, int], bytes] | None = None):
        self.server_root = server_root
        self.changesets = list(changesets or [])
        self.workspace_version: int | None = None  # None: the newest changeset
        self.contents = contents or {}
        self.calls: list[list[str]] = []
        self.fail: str | None = None  # a message every command fails with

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
            if not known:
                raise tfvc.TfError(f"tf view failed: No items match {args[1]}")
            target.write_bytes(max(known)[1])
            return b""
        assert command == "history", args
        options = {a.split(":", 1)[0]: a.split(":", 1)[1] if ":" in a else "" for a in args if a.startswith("/")}
        version = options.get("/version", "W")
        if "~" in version:
            low, high = (self._version(v) for v in version.split("~"))
        else:
            low, high = 1, self._version(version)
        selected = sorted((c for c in self.changesets if low <= c.id <= high), key=lambda c: -c.id)
        if "/stopafter" in options:
            selected = selected[:int(options["/stopafter"])]
        if options.get("/sort") == "ascending":
            selected.reverse()
        if options.get("/format") == "brief":
            return render_brief(selected).encode()
        return render_detailed(selected, self).encode()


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
