"""NuGet package dependencies end to end through dispatch, against a live Neo4j (#69).

A repository opts in with one schema relationship; each project file's Module
then DEPENDS_ON a Package per package and version. Fixture packages and paths
are fictional.
"""

import textwrap
import uuid

import pytest

from devgraph.graph.engine import GraphEngine, provision_repository_schema
from devgraph.indexer.dispatch import catch_up, full_scan, index_paths, remove_paths
from devgraph.mcp import tools

_TOKEN = uuid.uuid4().hex[:8]
REPO = f"_smoketest_nuget_{_TOKEN}"
OTHER = f"{REPO}_other"

SCHEMA = """
    version: 1
    relationships:
      - {type: DEPENDS_ON, provider: manifest, from: Module, to: Package, manifest: {ecosystem: nuget}}
"""

CENTRAL = """<Project>
  <PropertyGroup>
    <ManagePackageVersionsCentrally>true</ManagePackageVersionsCentrally>
  </PropertyGroup>
  <ItemGroup>
    <PackageVersion Include="Acme.Logging" Version="2.1.0" />
    <GlobalPackageReference Include="Acme.Analyzers" Version="1.0.0" />
  </ItemGroup>
</Project>
"""


def project(*references: str) -> str:
    return '<Project Sdk="Microsoft.NET.Sdk"><ItemGroup>' + "".join(references) + "</ItemGroup></Project>\n"


@pytest.fixture
def engine():
    test_engine = GraphEngine(uri="bolt://127.0.0.1:7687", user="neo4j", password="devgraph-local-dev")
    try:
        test_engine.verify_connectivity()
    except Exception as e:
        pytest.skip(f"Neo4j not available: {e}")
    for repo_id in (REPO, OTHER):
        test_engine.delete_repository(repo_id)
    yield test_engine
    for repo_id in (REPO, OTHER):
        test_engine.delete_repository(repo_id)
    test_engine.close()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / "src" / "Shop.Api").mkdir(parents=True)
    (root / "src" / "Shop.Core").mkdir(parents=True)
    (root / "legacy").mkdir()
    (root / "Directory.Packages.props").write_text(CENTRAL)
    (root / "src" / "Shop.Api" / "Shop.Api.csproj").write_text(project(
        '<PackageReference Include="Acme.Logging" />',
        '<PackageReference Include="Acme.Json" VersionOverride="13.0.1" />',
    ))
    (root / "src" / "Shop.Core" / "Shop.Core.csproj").write_text(project('<PackageReference Include="Acme.Logging" />'))
    (root / "legacy" / "packages.config").write_text(
        '<?xml version="1.0" encoding="utf-8"?><packages><package id="Acme.Logging" version="1.0" /></packages>\n'
    )
    (root / "src" / "Shop.Api" / "Program.cs").write_text("namespace Shop.Api;\npublic class Program { }\n")
    return root


def with_schema(root, text=SCHEMA):
    (root / "devgraph.schema.yaml").write_text(textwrap.dedent(text))
    return root


def scan(engine, root, repo_id=REPO):
    provision_repository_schema(engine, root)
    engine.upsert_repository(repo_id, repo_id, str(root))
    full_scan(engine, repo_id, root)


def packages(engine, repo_id=REPO):
    rows = engine.run_cypher(
        "MATCH (p:Package {repo_id: $r}) RETURN p.name AS name, p.version AS version, p.extractor AS extractor, "
        "p.sources AS sources",
        {"r": repo_id},
    )
    return {row["name"]: row for row in rows}


def edges(engine, repo_id=REPO):
    rows = engine.run_cypher(
        "MATCH (m:Module {repo_id: $r})-[d:DEPENDS_ON]->(p:Package {repo_id: $r}) "
        "RETURN m.name AS module, p.name AS package, d.version_source AS source, d.declared AS declared",
        {"r": repo_id},
    )
    return sorted((r["module"], r["package"], r["source"], r["declared"]) for r in rows)


API, CORE, LEGACY = "src/Shop.Api/Shop.Api.csproj", "src/Shop.Core/Shop.Core.csproj", "legacy/packages.config"


def test_off_by_default(engine, repo):
    scan(engine, repo)
    assert packages(engine) == {}
    assert engine.run_cypher(
        "MATCH (m:Module {repo_id: $r}) WHERE m.name ENDS WITH '.csproj' OR m.ecosystem IS NOT NULL RETURN m",
        {"r": REPO},
    ) == []


def test_full_scan_writes_one_package_per_version_linked_from_each_manifest(engine, repo):
    scan(engine, with_schema(repo))
    assert edges(engine) == [
        (LEGACY, "pkg:nuget/acme.logging@1.0.0", "declared", "1.0"),
        (API, "pkg:nuget/acme.analyzers@1.0.0", "central", "1.0.0"),
        (API, "pkg:nuget/acme.json@13.0.1", "declared", "13.0.1"),
        (API, "pkg:nuget/acme.logging@2.1.0", "central", "2.1.0"),
        (CORE, "pkg:nuget/acme.analyzers@1.0.0", "central", "1.0.0"),
        (CORE, "pkg:nuget/acme.logging@2.1.0", "central", "2.1.0"),
    ]
    found = packages(engine)
    assert set(found) == {
        "pkg:nuget/acme.analyzers@1.0.0", "pkg:nuget/acme.json@13.0.1", "pkg:nuget/acme.logging@1.0.0",
        "pkg:nuget/acme.logging@2.1.0",
    }
    assert found["pkg:nuget/acme.logging@2.1.0"]["sources"] == [API, CORE]
    assert {row["extractor"] for row in found.values()} == {"builtin:manifest"}
    (module,) = engine.run_cypher(
        "MATCH (m:Module {repo_id: $r, name: $n}) RETURN m.extractor AS extractor, m.source_file AS file",
        {"r": REPO, "n": API},
    )
    assert module == {"extractor": "builtin:manifest", "file": API}


def test_version_change_updates_on_the_next_incremental_index(engine, repo):
    scan(engine, with_schema(repo))
    (repo / API).write_text(project(
        '<PackageReference Include="Acme.Logging" />', '<PackageReference Include="Acme.Json" VersionOverride="13.0.3" />',
    ))
    index_paths(engine, REPO, repo, {repo / API})
    assert "pkg:nuget/acme.json@13.0.1" not in packages(engine)  # orphaned: gone
    assert (API, "pkg:nuget/acme.json@13.0.3", "declared", "13.0.3") in edges(engine)


def test_central_file_change_rereads_the_projects_it_informs(engine, repo):
    scan(engine, with_schema(repo))
    (repo / "Directory.Packages.props").write_text(CENTRAL.replace('Version="2.1.0"', 'Version="2.2.0"'))
    index_paths(engine, REPO, repo, {repo / "Directory.Packages.props"})
    found = edges(engine)
    assert (API, "pkg:nuget/acme.logging@2.2.0", "central", "2.2.0") in found
    assert (CORE, "pkg:nuget/acme.logging@2.2.0", "central", "2.2.0") in found
    assert "pkg:nuget/acme.logging@2.1.0" not in packages(engine)
    assert (LEGACY, "pkg:nuget/acme.logging@1.0.0", "declared", "1.0") in found  # packages.config: no central file


def test_lockfile_resolved_version_comes_and_goes(engine, repo):
    scan(engine, with_schema(repo))
    lockfile = repo / "src" / "Shop.Core" / "packages.lock.json"
    lockfile.write_text(
        '{"version": 1, "dependencies": {"net8.0": {"Acme.Logging": {"type": "Direct", "resolved": "2.1.4"}}}}'
    )
    index_paths(engine, REPO, repo, {lockfile})
    assert (CORE, "pkg:nuget/acme.logging@2.1.4", "lockfile", "2.1.0") in edges(engine)
    assert (API, "pkg:nuget/acme.logging@2.1.0", "central", "2.1.0") in edges(engine)  # not beside it
    lockfile.unlink()
    remove_paths(engine, REPO, repo, {lockfile})
    assert (CORE, "pkg:nuget/acme.logging@2.1.0", "central", "2.1.0") in edges(engine)
    assert "pkg:nuget/acme.logging@2.1.4" not in packages(engine)


def test_deleted_manifest_takes_its_edges_and_orphaned_packages(engine, repo):
    scan(engine, with_schema(repo))
    (repo / API).unlink()
    remove_paths(engine, REPO, repo, {repo / API})
    assert all(module != API for module, *_ in edges(engine))
    found = packages(engine)
    assert "pkg:nuget/acme.json@13.0.1" not in found  # only the deleted project declared it
    assert found["pkg:nuget/acme.logging@2.1.0"]["sources"] == [CORE]  # still claimed by Shop.Core


def test_turning_it_off_prunes_the_manifests(engine, repo):
    scan(engine, with_schema(repo))
    scan(engine, with_schema(repo, "version: 1\n"))
    assert packages(engine) == {}
    assert engine.run_cypher("MATCH (m:Module {repo_id: $r}) WHERE m.ecosystem IS NOT NULL RETURN m", {"r": REPO}) == []
    assert engine.run_cypher(
        "MATCH (m:Module {repo_id: $r, name: 'src/Shop.Api/Program.cs'}) RETURN m", {"r": REPO}
    ), "code Modules stay"


def test_catch_up_rereads_after_a_central_file_changed_unwatched(engine, repo):
    from datetime import datetime, timedelta, timezone

    scan(engine, with_schema(repo))
    # Changed while nothing watched: the central file has no node, so catch-up
    # offers it by its change stamp and index_paths reads its projects again.
    (repo / "Directory.Packages.props").write_text(CENTRAL.replace('Version="2.1.0"', 'Version="2.5.0"'))
    catch_up(engine, REPO, repo, datetime.now(timezone.utc) - timedelta(seconds=1))
    assert (CORE, "pkg:nuget/acme.logging@2.5.0", "central", "2.5.0") in edges(engine)


def test_repositories_are_isolated(engine, repo, tmp_path):
    other = tmp_path / "other"
    (other / "App").mkdir(parents=True)
    (other / "App" / "App.csproj").write_text(project('<PackageReference Include="Acme.Logging" Version="2.1.0" />'))
    scan(engine, with_schema(repo))
    scan(engine, with_schema(other), OTHER)
    assert packages(engine, OTHER).keys() == {"pkg:nuget/acme.logging@2.1.0"}
    assert packages(engine)["pkg:nuget/acme.logging@2.1.0"]["sources"] == [API, CORE]
    engine.delete_repository(OTHER)
    assert "pkg:nuget/acme.logging@2.1.0" in packages(engine)


def test_search_and_impact_cover_packages(engine, repo):
    scan(engine, with_schema(repo))
    found = tools.search_component(engine, REPO, "Acme.Logging")
    # Every version of the package first (the name holds the whole query), then other Acme ones (a word of it).
    assert sorted(row["name"] for row in found["results"][:2]) == [
        "pkg:nuget/acme.logging@1.0.0", "pkg:nuget/acme.logging@2.1.0",
    ]
    assert all("Package" in row["labels"] for row in found["results"][:2])
    assert found["results"][0]["file"] in (API, CORE, LEGACY)
    one = tools.impact_analysis(engine, REPO, "pkg:nuget/acme.logging@2.1.0")
    assert sorted(d["name"] for d in one["direct_dependents"]["results"]) == [API, CORE]
    every = tools.impact_analysis(engine, REPO, "pkg:nuget/Acme.Logging")
    assert sorted(d["name"] for d in every["direct_dependents"]["results"]) == [LEGACY, API, CORE]
    assert "2 package version(s)" in every["notices"][0]
