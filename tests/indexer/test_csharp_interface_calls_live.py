"""C# calls through an interface, and inheritance in impact analysis, against
a live Neo4j (devgraph/indexer/csharp/extractor.py: interfaces as Class
nodes, a class's methods IMPLEMENTS the base members they implement or
override; devgraph/mcp/tools.py `find_callers` and `impact_analysis`
following them). Fixture code is fictional: a store injected through its
interface, as dependency injection in ASP.NET Core does it."""

import textwrap
import uuid

import pytest

from devgraph.graph.engine import GraphEngine, provision_repository_schema
from devgraph.indexer.dispatch import full_scan, index_paths, remove_paths
from devgraph.mcp import tools
from tests.watcher.live_helpers import fresh_snapshot, graph_snapshot, snapshot_diff


@pytest.fixture
def engine():
    test_engine = GraphEngine(uri="bolt://127.0.0.1:7687", user="neo4j", password="devgraph-local-dev")
    try:
        test_engine.verify_connectivity()
    except Exception as e:
        pytest.skip(f"Neo4j not available: {e}")
    yield test_engine
    test_engine.close()


@pytest.fixture
def repo_id(engine):
    repo = f"zz-csiface-{uuid.uuid4().hex[:8]}"
    for each in (repo, f"{repo}_fresh"):
        engine.delete_repository(each)
    yield repo
    for each in (repo, f"{repo}_fresh"):
        engine.delete_repository(each)


def write(root, rel, text):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text))
    return path


CONTRACT = """\
namespace Harbor.Contracts;

public interface IBerthStore
{
    Berth Find(int id);
    void Save(Berth berth);
}
"""
STORE = """\
using Harbor.Contracts;

namespace Harbor.Data;

public class BerthStore : StoreBase, IBerthStore
{
    public Berth Find(int id) => Load(id);
    void IBerthStore.Save(Berth berth) { }
    private void Tidy() { }
}
"""
STORE_BASE = """\
using Harbor.Contracts;

namespace Harbor.Data;

public abstract class StoreBase
{
    public virtual Berth Load(int id) => null;
}

public class CachedStore : StoreBase
{
    public override Berth Load(int id) => null;
}
"""
MODEL = """\
namespace Harbor.Contracts;

public class Berth { }
"""
CONTROLLER = """\
using Harbor.Contracts;

namespace Harbor.Web;

public class BerthsController
{
    private readonly IBerthStore _berths;

    public BerthsController(IBerthStore berths) { _berths = berths; }

    public Berth Get(int id) => _berths.Find(id);

    public void Put(Berth berth) => _berths.Save(berth);
}
"""
REPORT = """\
using Harbor.Contracts;

namespace Harbor.Web;

public class BerthReport
{
    public string Describe(Berth berth) => berth.ToString();
}
"""


@pytest.fixture
def harbor(engine, repo_id, tmp_path):
    for rel, text in {
        "src/Contracts/IBerthStore.cs": CONTRACT, "src/Contracts/Berth.cs": MODEL, "src/Data/BerthStore.cs": STORE,
        "src/Data/StoreBase.cs": STORE_BASE, "src/Web/BerthsController.cs": CONTROLLER,
        "src/Web/BerthReport.cs": REPORT,
    }.items():
        write(tmp_path, rel, text)
    provision_repository_schema(engine, tmp_path)
    engine.upsert_repository(repo_id, repo_id, str(tmp_path))
    full_scan(engine, repo_id, tmp_path)
    return tmp_path


def _implements(engine, repo_id):
    return {
        (row["owner"], row["name"], row["base_owner"], row["base"])
        for row in engine.run_cypher(
            "MATCH (f:Function {repo_id: $r})-[:IMPLEMENTS]->(b:Function) "
            "RETURN f.owner AS owner, f.name AS name, b.owner AS base_owner, b.name AS base",
            {"r": repo_id},
        )
    }


def test_an_interface_and_its_methods_are_nodes(engine, repo_id, harbor):
    rows = engine.run_cypher(
        "MATCH (c:Class {repo_id: $r, name: 'IBerthStore'})-[:CONTAINS]->(f:Function) RETURN f.name AS name",
        {"r": repo_id},
    )
    assert sorted(row["name"] for row in rows) == ["Find", "Save"]


def test_each_method_implements_the_base_member_it_implements_or_overrides(engine, repo_id, harbor):
    assert _implements(engine, repo_id) == {
        ("BerthStore", "Find", "IBerthStore", "Find"),
        ("BerthStore", "Save", "IBerthStore", "Save"),  # an explicit implementation
        ("CachedStore", "Load", "StoreBase", "Load"),  # an override
    }


def test_a_call_through_the_interface_is_a_caller_of_the_implementation(engine, repo_id, harbor):
    found = tools.find_callers(engine, repo_id, "Find", file="src/Data/BerthStore.cs")
    assert [(row["owner"], row["name"], row.get("through")) for row in found["results"]] == [
        ("BerthsController", "Get", ["IBerthStore.Find"]),
    ]
    # The interface's own method has the same caller, made directly.
    found = tools.find_callers(engine, repo_id, "Find", file="src/Contracts/IBerthStore.cs")
    assert [(row["owner"], row["name"], row.get("through")) for row in found["results"]] == [
        ("BerthsController", "Get", None),
    ]


def test_impact_of_an_implementation_reaches_the_interface_callers(engine, repo_id, harbor):
    answer = tools.impact_analysis(engine, repo_id, "Find", file="src/Data/BerthStore.cs")
    direct = {(row["type"], row["name"], row.get("owner")) for row in answer["direct_dependents"]["results"]}
    assert ("Function", "Get", "BerthsController") in direct


def test_impact_of_an_interface_method_reaches_its_implementations(engine, repo_id, harbor):
    answer = tools.impact_analysis(engine, repo_id, "Save", file="src/Contracts/IBerthStore.cs")
    direct = {(row["type"], row["name"], row.get("owner")) for row in answer["direct_dependents"]["results"]}
    assert direct == {("Function", "Put", "BerthsController"), ("Function", "Save", "BerthStore")}


def test_impact_of_a_class_follows_subclasses_and_files_naming_it(engine, repo_id, harbor):
    answer = tools.impact_analysis(engine, repo_id, "StoreBase")
    direct = {(row["type"], row["name"]) for row in answer["direct_dependents"]["results"]}
    assert direct == {("Class", "BerthStore"), ("Class", "CachedStore"), ("Module", "src/Data/BerthStore.cs")}
    answer = tools.impact_analysis(engine, repo_id, "Berth")
    files = {row["name"] for row in answer["direct_dependents"]["results"] if row["type"] == "Module"}
    assert files == {
        "src/Contracts/IBerthStore.cs", "src/Data/BerthStore.cs", "src/Data/StoreBase.cs",
        "src/Web/BerthsController.cs", "src/Web/BerthReport.cs",
    }


def test_impact_of_an_interface_reaches_its_implementers(engine, repo_id, harbor):
    answer = tools.impact_analysis(engine, repo_id, "IBerthStore")
    direct = {(row["type"], row["name"]) for row in answer["direct_dependents"]["results"]}
    assert direct == {
        ("Class", "BerthStore"), ("Module", "src/Data/BerthStore.cs"), ("Module", "src/Web/BerthsController.cs"),
    }


def test_editing_and_removing_the_interface_equals_a_fresh_scan(engine, repo_id, harbor):
    def equals_fresh():
        expected = fresh_snapshot(engine, repo_id, harbor)
        actual = graph_snapshot(engine, repo_id)
        if actual != expected:
            pytest.fail("graph does not equal a fresh full_scan:\n" + snapshot_diff(expected, actual))

    # The interface goes: the implementations no longer IMPLEMENTS it.
    (harbor / "src/Contracts/IBerthStore.cs").unlink()
    remove_paths(engine, repo_id, harbor, [harbor / "src/Contracts/IBerthStore.cs"])
    equals_fresh()
    assert ("BerthStore", "Find", "IBerthStore", "Find") not in _implements(engine, repo_id)
    # It comes back in another file: the implementation's edge relinks.
    write(harbor, "src/Contracts/Stores.cs", CONTRACT)
    index_paths(engine, repo_id, harbor, [harbor / "src/Contracts/Stores.cs"])
    equals_fresh()
    assert ("BerthStore", "Find", "IBerthStore", "Find") in _implements(engine, repo_id)
