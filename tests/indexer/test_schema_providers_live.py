"""The ast and custom providers, built-in extensions, extends: none and fixed metadata,
end to end through dispatch against a live Neo4j (#1, extraction).

Scripts run through the real worker in a host subprocess (tests/sandbox/helpers.py);
the container itself is covered by tests/sandbox/test_podman_live.py.
"""

import textwrap
import uuid
from pathlib import Path

import pytest

from devgraph.config.script_trust import script_sha256
from devgraph.config.settings import get_settings
from devgraph.graph.engine import GraphEngine
from devgraph.graph.schema import NODE_LABELS, SCHEMA_VERSION
from devgraph.indexer.dispatch import full_scan, index_paths, remove_paths
from devgraph.indexer.providers import custom
from devgraph.registry.store import RepoRegistry
from devgraph.sandbox import runner as sandbox_runner
from tests.sandbox.helpers import local_runner

_TOKEN = uuid.uuid4().hex[:8]
REPO = f"_smoketest_providers_{_TOKEN}"
FILE, SETTING = f"ZzPFile{_TOKEN}", f"ZzSetting{_TOKEN}"

SETTINGS_SCRIPT = """\
import re


def derive(ctx):
    text = ctx["content"] or ""
    if "LOOP" in text:
        n = 0
        for i in range(10 ** 12):
            n += i
    if "MANY" in text:
        return [{"key": str(i), "value": "x"} for i in range(5000)]
    rows = []
    for line in text.splitlines():
        m = re.match(r"(\\w+)=(.*)", line)
        if m:
            rows.append({"key": m.group(1), "value": m.group(2)})
    return rows
"""

OWNER_SCRIPT = """\
def derive(ctx):
    return [{"name": n["name"], "owner_team": "core"} for n in ctx["nodes"]]
"""

SCHEMA = f"""
version: 1
node_types:
  - {{label: {FILE}, key: [path], metadata: [{{name: path}}], source: {{provider: filesystem, kind: file}}}}
  - label: {SETTING}
    key: [key]
    metadata: [{{name: key}}, {{name: value}}]
    source: {{provider: custom, script: tools/settings.py, paths: ["config/*.ini"], reads: true}}
  - label: Function
    metadata: [{{name: owner_team}}]
    source: {{provider: custom, script: tools/owners.py, paths: ["app/*.py"]}}
relationships:
  - {{type: IMPORTS_FILE, provider: ast, from: {FILE}, to: {FILE}, ast: {{edge: imports}}}}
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
    for label in (FILE, SETTING):
        test_engine.run_cypher(f"DROP CONSTRAINT {label.lower()}_repo_key IF EXISTS")
        test_engine.run_cypher(f"DROP INDEX {label.lower()}_repo_name IF EXISTS")
    test_engine.close()


@pytest.fixture
def sandbox(monkeypatch):
    run = local_runner()
    calls = []

    class Counting:
        def run(self, *args, **kwargs):
            calls.append(args[1]["file"])
            return run.run(*args, **kwargs)

    monkeypatch.setattr(sandbox_runner, "default_runner", lambda: Counting())
    yield calls
    run.close()


@pytest.fixture
def repo(tmp_path):
    import git

    root = tmp_path / "repo"
    (root / "app").mkdir(parents=True)
    git.Repo.init(root).close()
    (root / "config").mkdir()
    (root / "tools").mkdir()
    (root / "app" / "__init__.py").write_text("", encoding="utf-8")
    (root / "app" / "a.py").write_text("from app import b\n\n\ndef run():\n    return b.helper()\n", encoding="utf-8")
    (root / "app" / "b.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
    (root / "config" / "main.ini").write_text("host=example\nport=80\n", encoding="utf-8")
    (root / "config" / "other.ini").write_text("mode=fast\n", encoding="utf-8")
    (root / "tools" / "settings.py").write_text(SETTINGS_SCRIPT, encoding="utf-8")
    (root / "tools" / "owners.py").write_text(OWNER_SCRIPT, encoding="utf-8")
    (root / "devgraph.schema.yaml").write_text(textwrap.dedent(SCHEMA), encoding="utf-8")
    registry = RepoRegistry(get_settings().registry_db_path)
    record = registry.add_repo(root, repo_id=REPO)
    yield root, registry, record.repo_id
    registry.remove_repo(record.repo_id)
    registry.close()


def _trust(registry, repo_id, root, rel):
    registry.set_script_sha256(repo_id, rel, script_sha256((root / rel).read_bytes()))


def _settings(engine):
    rows = engine.run_cypher(
        f"MATCH (n:{SETTING} {{repo_id: $r}}) RETURN n.key AS key, n.value AS value, n.path AS path ORDER BY key",
        {"r": REPO},
    )
    return [(r["key"], r["value"], r["path"]) for r in rows]


def _failures(engine):
    rows = engine.run_cypher("MATCH (r:Repository {repo_id: $r}) RETURN r.script_failures AS f", {"r": REPO})
    return rows[0]["f"] or [] if rows else []


def _scan(engine, root, repo_id):
    engine.upsert_repository(repo_id, repo_id, str(root))
    full_scan(engine, repo_id, root)


def test_untrusted_script_never_runs_on_add(engine, sandbox, repo):
    root, _registry, repo_id = repo
    _scan(engine, root, repo_id)
    assert sandbox == []
    assert _settings(engine) == []
    assert any("not trusted" in f for f in _failures(engine))


def test_custom_nodes_from_trusted_script(engine, sandbox, repo):
    root, registry, repo_id = repo
    _trust(registry, repo_id, root, "tools/settings.py")
    _scan(engine, root, repo_id)
    assert _settings(engine) == [
        ("host", "example", "config/main.ini"), ("mode", "fast", "config/other.ini"), ("port", "80", "config/main.ini"),
    ]
    (root / "config" / "other.ini").unlink()
    remove_paths(engine, repo_id, root, {root / "config" / "other.ini"})
    assert [k for k, _, _ in _settings(engine)] == ["host", "port"]


def test_hash_change_requires_retrust(engine, sandbox, repo):
    root, registry, repo_id = repo
    _trust(registry, repo_id, root, "tools/settings.py")
    _scan(engine, root, repo_id)
    before = _settings(engine)
    (root / "tools" / "settings.py").write_text(SETTINGS_SCRIPT + "\n# edited\n", encoding="utf-8")
    calls = len(sandbox)
    (root / "config" / "main.ini").write_text("host=changed\n", encoding="utf-8")
    index_paths(engine, repo_id, root, {root / "config" / "main.ini"})
    assert len(sandbox) == calls  # not run: its bytes changed since they were trusted
    assert _settings(engine) == before  # the last good graph stays
    assert any("changed since it was trusted" in f for f in _failures(engine))


@pytest.mark.parametrize("trigger, kind", [("LOOP", "timeout"), ("MANY", "row_cap")])
def test_runaway_script_fails_only_its_own_file(engine, sandbox, repo, monkeypatch, trigger, kind):
    root, registry, repo_id = repo
    monkeypatch.setattr(custom, "TIMEOUT_S", 2.0)
    _trust(registry, repo_id, root, "tools/settings.py")
    _scan(engine, root, repo_id)
    (root / "config" / "main.ini").write_text(f"host=new\n{trigger}\n", encoding="utf-8")
    (root / "config" / "other.ini").write_text("mode=slow\n", encoding="utf-8")
    index_paths(engine, repo_id, root, {root / "config" / "main.ini", root / "config" / "other.ini"})
    settings = _settings(engine)
    assert ("host", "example", "config/main.ini") in settings  # main.ini keeps its last good nodes
    assert ("mode", "slow", "config/other.ini") in settings  # the other file is indexed
    assert any(f.startswith("config/main.ini\t") and kind in f for f in _failures(engine))


def test_invalid_script_keeps_last_good_nodes(engine, sandbox, repo):
    root, registry, repo_id = repo
    _trust(registry, repo_id, root, "tools/settings.py")
    _scan(engine, root, repo_id)
    before = _settings(engine)
    (root / "tools" / "settings.py").write_text("import os\n\ndef derive(ctx):\n    return []\n", encoding="utf-8")
    _trust(registry, repo_id, root, "tools/settings.py")
    index_paths(engine, repo_id, root, {root / "config" / "main.ini"})
    assert _settings(engine) == before
    assert any("rejected" in f for f in _failures(engine))


def test_builtin_extension_enriches_builtin_nodes(engine, sandbox, repo):
    root, registry, repo_id = repo
    _trust(registry, repo_id, root, "tools/owners.py")
    _scan(engine, root, repo_id)
    rows = engine.run_cypher(
        "MATCH (f:Function {repo_id: $r}) WHERE f.file STARTS WITH 'app/' "
        "RETURN f.name AS name, f.owner_team AS team ORDER BY name",
        {"r": REPO},
    )
    assert [(r["name"], r["team"]) for r in rows] == [("helper", "core"), ("run", "core")]


def test_imports_lifted_to_file_nodes(engine, sandbox, repo):
    root, _registry, repo_id = repo
    _scan(engine, root, repo_id)
    rows = engine.run_cypher(
        f"MATCH (a:{FILE} {{repo_id: $r}})-[x:IMPORTS_FILE]->(b:{FILE}) RETURN a.path AS a, b.path AS b, x.extractor AS e",
        {"r": REPO},
    )
    assert ("app/a.py", "app/b.py", "ast") in [(r["a"], r["b"], r["e"]) for r in rows]


def test_removed_import_removes_lifted_edge(engine, sandbox, repo):
    root, _registry, repo_id = repo
    _scan(engine, root, repo_id)
    (root / "app" / "a.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    index_paths(engine, repo_id, root, {root / "app" / "a.py"})
    rows = engine.run_cypher(
        f"MATCH (a:{FILE} {{repo_id: $r, path: 'app/a.py'}})-[x:IMPORTS_FILE]->() RETURN count(x) AS n", {"r": REPO}
    )
    assert rows[0]["n"] == 0


def test_fixed_metadata_on_every_node(engine, sandbox, repo):
    root, registry, repo_id = repo
    _trust(registry, repo_id, root, "tools/settings.py")
    _scan(engine, root, repo_id)
    rows = engine.run_cypher(
        "MATCH (n {repo_id: $r}) RETURN labels(n)[0] AS label, n.extractor AS e, n.schema_version AS v", {"r": REPO}
    )
    assert rows and all(r["e"] and r["v"] == SCHEMA_VERSION for r in rows)
    by_label = {r["label"]: r["e"] for r in rows}
    assert by_label["Module"] == "builtin:python" and by_label[FILE] == "filesystem" and by_label[SETTING] == "custom"
    assert by_label["Repository"] == "builtin:registry"


def test_extends_none_writes_no_builtin_labels(engine, sandbox, repo):
    root, _registry, repo_id = repo
    _scan(engine, root, repo_id)
    assert engine.run_cypher("MATCH (m:Module {repo_id: $r}) RETURN count(m) AS n", {"r": REPO})[0]["n"] > 0
    (root / "devgraph.schema.yaml").write_text(textwrap.dedent(f"""
        version: 1
        extends: none
        node_types:
          - {{label: {FILE}, key: [path], metadata: [{{name: path}}], source: {{provider: filesystem, kind: file}}}}
    """), encoding="utf-8")
    _scan(engine, root, repo_id)
    labels = {r["label"] for r in engine.run_cypher(
        "MATCH (n {repo_id: $r}) RETURN DISTINCT labels(n)[0] AS label", {"r": REPO}
    )}
    assert labels == {FILE, "Repository"}
    assert not labels & (set(NODE_LABELS) - {"Repository"})
    (root / "app" / "c.py").write_text("def c():\n    pass\n", encoding="utf-8")
    index_paths(engine, repo_id, root, {root / "app" / "c.py"})
    assert engine.run_cypher("MATCH (m:Module {repo_id: $r}) RETURN count(m) AS n", {"r": REPO})[0]["n"] == 0


def test_dropped_extension_field_is_removed_on_apply(engine, sandbox, repo):
    root, registry, repo_id = repo
    _trust(registry, repo_id, root, "tools/owners.py")
    _scan(engine, root, repo_id)
    text = (root / "devgraph.schema.yaml").read_text(encoding="utf-8")
    start = text.index("  - label: Function")
    end = text.index("relationships:")
    (root / "devgraph.schema.yaml").write_text(text[:start] + text[end:], encoding="utf-8")
    _scan(engine, root, repo_id)
    rows = engine.run_cypher("MATCH (f:Function {repo_id: $r}) RETURN f.owner_team AS t", {"r": REPO})
    assert rows and all(r["t"] is None for r in rows)
