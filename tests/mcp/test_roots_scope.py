"""A session with no env/cwd repository pins one from the client's roots. Stub engine."""

import asyncio
import json
import textwrap
from dataclasses import dataclass
from pathlib import Path

import anyio
import pytest
from mcp import types
from mcp.client import Client

from devgraph.config.project_tools import TOOLS_FILENAME
from devgraph.config.settings import Settings
from devgraph.mcp import server as mcp_server
from devgraph.mcp.tool_plane import repo_from_roots
from devgraph.mcp.tool_reload import ToolListNotifier, ask_roots_once

pytestmark = pytest.mark.usefixtures("trusted_project_tools")

TOOLS = """
    version: 1
    tools:
      - name: list_files
        description: List files.
        cypher: |
          MATCH (f:File {repo_id: $repo_id}) RETURN f.path AS path
"""


@dataclass
class Repo:
    repo_id: str
    path: Path
    active: bool = True


class Registry:
    def __init__(self, repos):
        self.repos = repos

    def list_repos(self, active_only=False):
        return list(self.repos)

    def get(self, repo_id):
        return next((r for r in self.repos if r.repo_id == repo_id), None)


class Engine:
    def run_cypher(self, query, params=None):
        return []

    def run_read_cypher(self, query, parameters, *, timeout_s, max_rows):
        return [], False


def _repos(tmp_path):
    repos = []
    for name in ("alpha", "beta"):
        root = tmp_path / name
        (root / "src").mkdir(parents=True)
        (root / TOOLS_FILENAME).write_text(textwrap.dedent(TOOLS))
        repos.append(Repo(name, root))
    return repos


def _unscoped(tmp_path, monkeypatch, repos):
    monkeypatch.setattr(mcp_server, "get_settings", lambda: Settings(registry_db_path=tmp_path / "r.sqlite3"))
    registry = Registry(repos)
    server = mcp_server.build_server(Engine(), registry)
    notifier = ToolListNotifier(server)
    ask_roots_once(server, registry, notifier)
    return server


def _session(server, roots):
    """Open a legacy client declaring `roots`; return the tool names it lists and the notifications it got."""
    received = []

    async def list_roots(context):
        return types.ListRootsResult(roots=[types.Root(uri=Path(r).as_uri()) for r in roots])

    async def handler(message):
        received.append(type(message).__name__)

    async def scenario():
        async with Client(server, mode="legacy", list_roots_callback=list_roots, message_handler=handler) as client:
            await anyio.sleep(0.3)
            return {t.name for t in (await client.list_tools()).tools}

    return anyio.run(scenario), received


def _scope(server):
    return json.loads(asyncio.run(server.read_resource("devgraph://project-tools"))[0].content)["scope"]


def test_one_repository_in_the_roots_is_pinned_and_its_tools_served(tmp_path, monkeypatch):
    alpha, beta = _repos(tmp_path)
    server = _unscoped(tmp_path, monkeypatch, [alpha, beta])
    names, received = _session(server, [alpha.path / "src", tmp_path / "elsewhere"])
    assert "list_files" in names
    assert any("ToolListChanged" in n for n in received)
    assert _scope(server) == {"repo_id": "alpha", "source": "roots"}


def test_roots_in_two_repositories_pin_nothing(tmp_path, monkeypatch):
    alpha, beta = _repos(tmp_path)
    server = _unscoped(tmp_path, monkeypatch, [alpha, beta])
    names, received = _session(server, [alpha.path, beta.path])
    assert "list_files" not in names
    assert not any("ToolListChanged" in n for n in received)
    assert _scope(server) == {"repo_id": None, "source": "none"}


def test_the_pin_is_fixed_for_the_session(tmp_path, monkeypatch):
    alpha, beta = _repos(tmp_path)
    server = _unscoped(tmp_path, monkeypatch, [alpha, beta])
    _session(server, [alpha.path])
    assert server.devgraph_tool_plane.pin(beta) is False
    _session(server, [beta.path])  # a later initialized is not asked again
    assert _scope(server) == {"repo_id": "alpha", "source": "roots"}


def test_a_pinned_session_defaults_builtin_repo_id_to_the_roots_repository(tmp_path, monkeypatch):
    alpha, beta = _repos(tmp_path)
    server = _unscoped(tmp_path, monkeypatch, [alpha, beta])
    tool = server._tool_manager.get_tool("search_component").fn
    with pytest.raises(Exception, match="this session has no repository"):
        tool(query="x")
    server.devgraph_tool_plane.pin(alpha)
    result = tool(query="x").structured_content
    assert result["repo_id"] == "alpha"
    assert any("from the client's roots" in n for n in result["notices"])


def test_non_file_and_unregistered_roots_resolve_to_nothing(tmp_path):
    alpha, _ = _repos(tmp_path)
    registry = Registry([alpha])
    assert repo_from_roots(registry, ["https://example.com/x", (tmp_path / "other").as_uri()]) is None
    assert repo_from_roots(registry, [(alpha.path / "src").as_uri()]) is alpha
