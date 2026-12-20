"""Smoke test of DevGraph's TFVC support against a real TFS / Azure DevOps
Server workspace (issue #62). Read-only towards the server: tf.exe only reads
history, work items and file versions.

Registers the workspace in a throw-away registry (never your own), runs
`devgraph register --full`, turns the issue source on and re-syncs
(`rescan --full`) so work items are linked, then calls the MCP tools the
TFVC support feeds and prints PASS / FAIL / SKIP per step. Comments and
work item titles are checked for signs of a wrong character set, and for
`--expect-text` exactly when given. The repository's graph is removed at the end.

Usage (the venv's python, Neo4j running, tf.exe on PATH or DEVGRAPH_TF_PATH):
    python scripts/tfvc_smoke.py --workspace C:\\work\\Demo\\Main
    python scripts/tfvc_smoke.py --workspace C:\\work\\Demo\\Main --base-ref $/Demo/Main --head-ref $/Demo/Dev
    python scripts/tfvc_smoke.py --workspace C:\\work\\Demo\\Main --expect-text unterstützen

Exit code 0 when no step failed. See docs/tfvc-smoke-checklist.md.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path


class Smoke:
    def __init__(self) -> None:
        self.results: list[dict] = []

    def record(self, step: str, status: str, detail: str = "") -> None:
        self.results.append({"step": step, "status": status, "detail": detail})
        print(f"{status:<4} {step}" + (f": {detail}" if detail else ""), flush=True)

    def check(self, step: str, fn: Callable[[], str | None]) -> None:
        """Run `fn`: PASS with its detail; SKIP when it returns "SKIP: why"; FAIL on an exception."""
        try:
            detail = fn() or ""
        except Exception as exc:  # a smoke test reports every failure and goes on
            self.record(step, "FAIL", f"{type(exc).__name__}: {' '.join(str(exc).split())[:300]}")
            return
        if detail.startswith("SKIP:"):
            self.record(step, "SKIP", detail[5:].strip())
        else:
            self.record(step, "PASS", detail)

    @property
    def failed(self) -> int:
        return sum(r["status"] == "FAIL" for r in self.results)


def subprocess_cli(args: list[str]) -> tuple[int, str]:
    """`devgraph <args>` in a child process of this interpreter."""
    proc = subprocess.run([sys.executable, "-m", "devgraph.cli.main", *args], capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, env=os.environ.copy())
    return proc.returncode, proc.stdout + proc.stderr


def garbled(text: str) -> bool:
    """Whether `text` shows signs of being decoded in the wrong character set:
    a replacement character, box-drawing characters (UTF-8 read in an OEM
    code page: "ü" became "├╝"), or UTF-8 read in an ANSI code page ("Ã¼").
    Not every wrong decoding shows (ANSI read as OEM turned "ü" into "³"):
    `--expect-text` checks a known string exactly."""
    return bool(re.search(r"[\ufffd\u2500-\u259f]|Ã[\u0080-\u00bf]", text))


def run(workspace: Path, base_ref: str | None, head_ref: str | None, symbol: str | None,
        cli: Callable[[list[str]], tuple[int, str]] = subprocess_cli, expect_text: str | None = None) -> Smoke:
    from devgraph.config.settings import get_settings
    from devgraph.graph.engine import GraphEngine
    from devgraph.mcp import tools
    from devgraph.registry.store import RepoRegistry
    from devgraph.source_control import tfvc

    smoke = Smoke()
    workspace = workspace.resolve()
    state: dict = {}

    def cli_ok(args: list[str]) -> str:
        code, out = cli(args)
        if code != 0:
            raise RuntimeError(f"devgraph {' '.join(args[:1])} exited {code}: {out.strip()[-300:]}")
        return out

    smoke.check("tf.exe found", lambda: " ".join(tfvc.find_tf() or []) or _raise("tf.exe not found"))
    smoke.check("tf info names a server path", lambda: tfvc.server_path(workspace) or _raise("no Server path"))

    def register() -> str:
        out = cli_ok(["register", str(workspace), "--full"])
        registry = RepoRegistry(get_settings().registry_db_path)
        try:
            (record,) = [r for r in registry.list_repos() if Path(r.path).resolve() == workspace]
        finally:
            registry.close()
        if record.source_control != "tfvc":
            raise RuntimeError(f"registered as {record.source_control!r}, not tfvc")
        state["repo_id"] = record.repo_id
        if "history indexing failed" in out:  # registered all the same, and exit code 0
            raise RuntimeError(" ".join(out[out.index("history indexing failed"):].split())[:300])
        return f"repo_id {record.repo_id}, last changeset {record.last_indexed_commit}"

    smoke.check("register --full (scan + history)", register)
    if "repo_id" not in state:
        return smoke
    repo_id = state["repo_id"]
    settings = get_settings()
    engine = GraphEngine(settings.neo4j_uri, settings.neo4j_user, settings.neo4j_password)
    registry = RepoRegistry(settings.registry_db_path)

    def count(query: str) -> int:
        return engine.run_cypher(query, {"r": repo_id})[0]["n"]

    try:
        smoke.check("work items: issue-source enable + rescan --full", lambda: (
            cli_ok(["issue-source", repo_id, "enable"]), cli_ok(["rescan", repo_id, "--full"]),
            f"{count('MATCH (i:Issue {repo_id: $r}) RETURN count(i) AS n')} work item(s)")[-1])

        def commits() -> str:
            n = count("MATCH (c:Commit {repo_id: $r}) RETURN count(c) AS n")
            if not n:
                raise RuntimeError("no Commit nodes")
            dated = engine.run_cypher("MATCH (c:Commit {repo_id: $r}) RETURN c.name AS name, c.authored_date AS d "
                                      "ORDER BY c.changeset DESC LIMIT 1", {"r": repo_id})[0]
            if not str(dated["d"]).endswith("+00:00"):
                raise RuntimeError(f"date not UTC ISO: {dated['d']!r}")
            return f"{n} changeset(s), newest {dated['name']} at {dated['d']}"

        smoke.check("changesets as Commit nodes, UTC dates", commits)

        def text() -> str:
            rows = engine.run_cypher(
                "MATCH (c:Commit {repo_id: $r}) RETURN c.name AS name, c.message AS text "
                "UNION MATCH (i:Issue {repo_id: $r}) RETURN i.name AS name, i.title AS text", {"r": repo_id})
            bad = [row["name"] for row in rows if garbled(row["text"] or "")]
            if bad:
                raise RuntimeError(f"garbled characters in {', '.join(bad[:5])}: wrong character set")
            if expect_text is not None:
                found = [row["name"] for row in rows if expect_text in (row["text"] or "")]
                if not found:
                    raise RuntimeError(f"{expect_text!r} is in no changeset comment or work item title")
                return f"{len(rows)} comment(s) and title(s) clean; {expect_text!r} in {found[0]}"
            return f"{len(rows)} comment(s) and title(s) clean (no --expect-text given)"

        smoke.check("comments and work item titles read in the right character set", text)
        modules = "MATCH (m:Module {repo_id: $r}) WHERE m.last_modified_at IS NOT NULL RETURN count(m) AS n"
        entities = ("MATCH (n {repo_id: $r}) WHERE (n:Function OR n:Class) AND n.last_modified_at IS NOT NULL "
                    "RETURN count(n) AS n")
        python = ("MATCH (n {repo_id: $r}) WHERE (n:Function OR n:Class) AND n.file ENDS WITH '.py' "
                  "RETURN count(n) AS n")
        no_python = "SKIP: Function/Class recency covers Python files only, and this workspace has none"
        smoke.check("Module recency", lambda: f"{_nonzero(count(modules))} module(s)")
        smoke.check("Function/Class recency (#63)",
                    lambda: no_python if not count(python) else f"{_nonzero(count(entities))} entity(ies)")

        busiest = engine.run_cypher(
            "MATCH (c:Commit {repo_id: $r})-[:MODIFIES]->(m:Module {repo_id: $r}) "
            "RETURN m.name AS name, count(c) AS n ORDER BY n DESC, name LIMIT 1", {"r": repo_id})
        module = busiest[0]["name"] if busiest else None

        def blame() -> str:
            if module is None:
                return "SKIP: no module modified by a changeset"
            rows = tools.blame_component(engine, repo_id, module)["results"]
            if not rows or not all(str(r["sha"]).startswith("C") for r in rows):
                raise RuntimeError(f"unexpected rows {rows[:2]}")
            return f"{module}: {len(rows)} changeset(s)"

        smoke.check("blame_component", blame)
        def recent(entity_type: str) -> str:
            if entity_type == "Function" and not count(python):
                return no_python
            rows = tools.list_recent_changes(engine, repo_id, within_commits=10, entity_type=entity_type)["results"]
            return f"{_nonzero(len(rows))} row(s)"

        for entity_type in ("Module", "Function"):
            smoke.check(f"list_recent_changes {entity_type}", lambda et=entity_type: recent(et))

        def issues() -> str:
            linked = engine.run_cypher(
                "MATCH (c:Commit {repo_id: $r})-[:REFERENCES]->(:Issue), (c)-[:MODIFIES]->(m:Module) "
                "RETURN m.name AS name LIMIT 1", {"r": repo_id})
            if not linked:
                return "SKIP: no changeset with an associated work item touches an indexed file"
            rows = tools.issue_history_for(engine, repo_id, linked[0]["name"], registry=registry)["results"]
            bad = [r for r in rows if not r.get("title")]
            if not rows or bad:
                raise RuntimeError(f"rows {rows[:2]}")
            return f"{linked[0]['name']}: {len(rows)} work item(s), first titled {rows[0]['title'][:40]!r}"

        smoke.check("issue_history_for", issues)

        def callers() -> str:
            name = symbol
            if name is None:
                found = engine.run_cypher("MATCH (:Function {repo_id: $r})-[:CALLS]->(f:Function {repo_id: $r}) "
                                          "RETURN f.name AS name, count(*) AS n ORDER BY n DESC, name LIMIT 1",
                                          {"r": repo_id})
                if not found:
                    return "SKIP: no CALLS edges"
                name = found[0]["name"]
            rows = tools.find_callers(engine, repo_id, name)["results"]
            return f"{name}: {_nonzero(len(rows))} caller(s)"

        smoke.check("find_callers", callers)

        first = engine.run_cypher("MATCH (c:Commit {repo_id: $r}) RETURN min(c.changeset) AS n", {"r": repo_id})[0]["n"]
        pairs = [(f"C{first}", "T")]
        if base_ref and head_ref:
            pairs.append((base_ref, head_ref))
        for base, head in pairs:
            def compare(base=base, head=head) -> str:
                result = tools.compare_branches(engine, registry, repo_id, base, head)
                return (f"{result['base']['commit']}..{result['head']['commit']}: {result['files']['count']} file(s), "
                        f"notices {len(result['notices'])}")

            def impact(base=base, head=head) -> str:
                result = tools.impact_analysis_for_diff(engine, registry, repo_id, base, head)
                return f"risk {result['risk_level']}, {len(result['changed_components'])} changed component(s)"

            smoke.check(f"compare_branches {base} {head}", compare)
            smoke.check(f"impact_analysis_for_diff {base} {head}", impact)
    finally:
        registry.close()
        engine.close()
        smoke.check("remove (graph and registration)", lambda: cli_ok(["remove", repo_id]) and None)
    return smoke


def _raise(message: str):
    raise RuntimeError(message)


def _nonzero(n: int) -> int:
    if not n:
        raise RuntimeError("none")
    return n


def main(argv: list[str] | None = None, cli: Callable[[list[str]], tuple[int, str]] = subprocess_cli) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--workspace", required=True, type=Path, help="a folder in a TFVC workspace")
    parser.add_argument("--base-ref", help="a branch folder, e.g. $/Demo/Main (with --head-ref)")
    parser.add_argument("--head-ref", help="a branch folder, e.g. $/Demo/Dev")
    parser.add_argument("--symbol", help="the function find_callers looks up (default: the most called one)")
    parser.add_argument("--expect-text", help="non-ASCII text a changeset comment or work item title holds, "
                        "e.g. unterstützen: checked exactly, to catch a wrong character set")
    args = parser.parse_args(argv)
    if not args.workspace.is_dir():
        parser.error(f"no such folder: {args.workspace}")

    from devgraph.config.settings import get_settings

    saved = os.environ.get("DEVGRAPH_REGISTRY_DB_PATH")
    with tempfile.TemporaryDirectory(prefix="devgraph-tfvc-smoke-") as folder:
        os.environ["DEVGRAPH_REGISTRY_DB_PATH"] = str(Path(folder) / "registry.sqlite3")
        get_settings.cache_clear()
        try:
            smoke = run(args.workspace, args.base_ref, args.head_ref, args.symbol, cli, args.expect_text)
        finally:
            if saved is None:
                os.environ.pop("DEVGRAPH_REGISTRY_DB_PATH", None)
            else:
                os.environ["DEVGRAPH_REGISTRY_DB_PATH"] = saved
            get_settings.cache_clear()
    summary = {s: sum(r["status"] == s for r in smoke.results) for s in ("PASS", "FAIL", "SKIP")}
    print(json.dumps({"summary": summary, "results": smoke.results}, indent=1))
    return 1 if smoke.failed else 0


if __name__ == "__main__":
    sys.exit(main())
