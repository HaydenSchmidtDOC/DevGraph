"""Script tools (#1, tool kinds): the trusted repository script runs in the sandbox,
fed the parameters and an optional read-only prefetch with the injected repo_id."""

import asyncio
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from devgraph.config import script_trust
from devgraph.sandbox import runner as sandbox_runner
from tests.mcp.test_tool_plane import Engine, build
from tests.sandbox.helpers import local_runner

pytestmark = pytest.mark.usefixtures("trusted_project_tools")

TOOLS = """
    version: 1
    tools:
      - name: tally
        description: Count the prefetched rows per kind.
        kind: script
        script: tools/tally.py
        cypher: |
          MATCH (n {repo_id: $repo_id}) WHERE n.kind STARTS WITH $prefix RETURN n.kind AS kind
        parameters:
          - {name: prefix}
        max_rows: 5
        timeout_s: 3
        returns: {type: object, required: [kind, n], properties: {kind: {type: string}, n: {type: integer}}}
"""

TALLY = """\
def derive(ctx):
    counts = {}
    for row in ctx["rows"]:
        counts[row["kind"]] = counts.get(row["kind"], 0) + 1
    if ctx["params"]["prefix"] == "bad":
        return [{"kind": 1}]
    if ctx["params"]["prefix"] == "loop":
        n = 0
        for i in range(10 ** 12):
            n += i
    return [{"kind": k, "n": v} for k, v in sorted(counts.items())]
"""


@pytest.fixture
def worker(monkeypatch):
    run = local_runner()
    monkeypatch.setattr(sandbox_runner, "default_runner", lambda: run)
    yield run
    run.close()


def _build(tmp_path, monkeypatch, engine, script=TALLY, trusted=True):
    server, record = build(tmp_path, monkeypatch, engine, tools=TOOLS)
    (record.path / "tools").mkdir()
    (record.path / "tools" / "tally.py").write_text(script)
    monkeypatch.setattr(script_trust, "script_trust_state",
                        lambda root, path, data: "trusted" if trusted else "untrusted")
    return server


def _call(server, **args):
    return asyncio.run(server.call_tool("tally", args))


def _error(server, **args):
    with pytest.raises(ToolError) as caught:
        _call(server, **args)
    return str(caught.value)


def test_script_runs_on_the_prefetched_rows_with_the_injected_repo_id(tmp_path, monkeypatch, worker):
    engine = Engine(rows=[{"kind": "svc"}, {"kind": "svc"}, {"kind": "svx"}])
    server = _build(tmp_path, monkeypatch, engine)
    result = _call(server, prefix="sv")
    assert result.structured_content["results"] == [{"kind": "svc", "n": 2}, {"kind": "svx", "n": 1}]
    (_query, params, timeout_s, max_rows), = engine.calls
    assert params == {"prefix": "sv", "repo_id": "demo"} and (timeout_s, max_rows) == (3, 5)


def test_an_untrusted_script_never_runs(tmp_path, monkeypatch, worker):
    server = _build(tmp_path, monkeypatch, Engine(), trusted=False)
    assert "not trusted" in _error(server, prefix="sv")


def test_a_rejected_script_never_runs(tmp_path, monkeypatch, worker):
    server = _build(tmp_path, monkeypatch, Engine(), script="import os\n\ndef derive(ctx):\n    return []\n")
    assert "rejected" in _error(server, prefix="sv")


def test_a_runaway_script_times_out_as_a_tool_error(tmp_path, monkeypatch, worker):
    server = _build(tmp_path, monkeypatch, Engine())
    assert "timeout" in _error(server, prefix="loop")


def test_no_sandbox_is_a_tool_error_not_a_host_run(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox_runner, "default_runner", lambda: None)
    monkeypatch.setattr(sandbox_runner, "unavailable_reason", lambda: "the script sandbox needs Podman")
    server = _build(tmp_path, monkeypatch, Engine())
    assert "needs Podman" in _error(server, prefix="sv")


def test_returns_schema_mismatch_from_a_script_is_a_tool_error(tmp_path, monkeypatch, worker):
    server = _build(tmp_path, monkeypatch, Engine())
    assert "does not match its returns schema" in _error(server, prefix="bad")
