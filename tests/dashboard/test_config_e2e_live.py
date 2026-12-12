"""BC4: a repository indexed before this slice keeps working through the Config page, the CLI and
project tools, with nothing new declared. Live Neo4j."""

import asyncio
import textwrap
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from devgraph.cli.main import app
from devgraph.config import project_trust
from devgraph.config.project_tools import TOOLS_FILENAME
from devgraph.config.settings import get_settings
from devgraph.dashboard import routes
from devgraph.dashboard.events import EventBroadcaster
from devgraph.graph.engine import GraphEngine
from devgraph.indexer.dispatch import full_scan
from devgraph.mcp import server as mcp_server
from devgraph.registry.store import RepoRegistry
from devgraph.sandbox import runner as sandbox_runner

REPO = f"_smoketest_config_e2e_{uuid.uuid4().hex[:8]}"

TOOLS = """
    version: 1
    tools:
      - name: module_names
        description: Every module's name.
        cypher: |
          MATCH (m:Module {repo_id: $repo_id}) RETURN m.name AS name ORDER BY name
"""


@pytest.fixture
def engine():
    test_engine = GraphEngine(uri="bolt://127.0.0.1:7687", user="neo4j", password="devgraph-local-dev")
    try:
        test_engine.verify_connectivity()
    except Exception as e:
        pytest.skip(f"Neo4j not available: {e}")
    test_engine.delete_repository(REPO)
    yield test_engine
    test_engine.delete_repository(REPO)
    test_engine.close()


def test_existing_repo_through_ui_cli_and_custom_tools(engine, tmp_path, monkeypatch, real_project_trust):
    import git

    root = tmp_path / "repo"
    (root / "app").mkdir(parents=True)
    git.Repo.init(root).close()
    (root / "app" / "main.py").write_text("def run():\n    return 1\n")
    registry = RepoRegistry(get_settings().registry_db_path)
    monkeypatch.setattr(project_trust, "_registry_db_path", lambda: get_settings().registry_db_path)
    monkeypatch.setattr(sandbox_runner, "unavailable_reason", lambda: "no Podman")
    record = registry.add_repo(root, repo_id=REPO)
    try:
        engine.upsert_repository(REPO, REPO, str(root))
        full_scan(engine, REPO, root)

        # The Config page: no schema, no tools, no scripts, so no sandbox banner data to act on.
        web = FastAPI()
        web.include_router(routes.build_router(engine, registry, EventBroadcaster()))
        client = TestClient(web, base_url="http://127.0.0.1")
        block = client.get(f"/api/config/{REPO}").json()
        assert block["schema"]["state"] == "absent" and block["schema"]["node_types"] == []
        assert block["tools"]["state"] == "absent" and block["scripts"] == [] and block["script_failures"] == []
        assert all(not n.get("global") for n in client.get("/api/config").json()["global"]["node_types"])

        # The CLI validates it as before.
        runner = CliRunner(env={"COLUMNS": "200"})
        validated = runner.invoke(app, ["config", "validate", "--repo", str(root)])
        assert validated.exit_code == 0, validated.output

        # A project tool added and trusted afterwards is served against the existing graph.
        (root / TOOLS_FILENAME).write_text(textwrap.dedent(TOOLS))
        registry.set_project_tools_sha256(REPO, project_trust.tools_sha256((root / TOOLS_FILENAME).read_bytes()))
        record = registry.get(REPO)
        server = mcp_server.build_server(engine, registry, session_repo=record, session_source="env")
        result = asyncio.run(server.call_tool("module_names", {}))
        assert result.is_error is False
        assert "app/main.py" in [r["name"] for r in result.structured_content["results"]]
        assert client.get(f"/api/config/{REPO}").json()["tools"]["trust"]["state"] == "trusted"
    finally:
        registry.remove_repo(REPO)
        registry.close()
