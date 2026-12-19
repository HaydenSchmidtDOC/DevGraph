"""Advisories and licences from NuGet restores end to end through dispatch,
against a live Neo4j (the manifest provider's `advisories` and `licences`
options).

The restore outputs and `.nuspec` files are the real captures under
tests/fixtures/nuget_restore/ (see tests/indexer/test_nuget_restore.py); the
project paths around them are fictional.
"""

import shutil
import textwrap
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from devgraph.graph.engine import GraphEngine, provision_repository_schema
from devgraph.indexer.dispatch import catch_up, full_scan, index_paths, remove_paths
from devgraph.mcp import tools

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "nuget_restore"
_TOKEN = uuid.uuid4().hex[:8]
REPO = f"_smoketest_nuget_restore_{_TOKEN}"

ON = """
    version: 1
    relationships:
      - {type: DEPENDS_ON, provider: manifest, from: Module, to: Package,
         manifest: {ecosystem: nuget, advisories: true, licences: true}}
"""
PLAIN = """
    version: 1
    relationships:
      - {type: DEPENDS_ON, provider: manifest, from: Module, to: Package, manifest: {ecosystem: nuget}}
"""

APP, WORKER, LIB, OFF, NEW = (
    "src/Shop.Api/Shop.Api.csproj", "src/Shop.Worker/Shop.Worker.csproj", "src/Shop.Core/Shop.Core.csproj",
    "src/Shop.Tools/Shop.Tools.csproj", "src/Shop.Next/Shop.Next.csproj",
)
LOG4NET = "pkg:nuget/log4net@2.0.8"
CRITICAL = "GHSA-2cwj-8chv-9pp9"


def project(*references: tuple[str, str]) -> str:
    items = "".join(f'<PackageReference Include="{name}" Version="{version}" />' for name, version in references)
    return f'<Project Sdk="Microsoft.NET.Sdk"><ItemGroup>{items}</ItemGroup></Project>\n'


AUDITED = project(("Newtonsoft.Json", "12.0.1"), ("System.Text.Json", "8.0.0"), ("System.Net.Requests", "4.3.0"),
                  ("log4net", "2.0.8"), ("Microsoft.Web.WebView2", "1.0.2903.40"))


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


def restore(root: Path, rel: str, capture: str | None) -> Path:
    """Put the captured restore output `capture` beside the project at `rel`
    (None: delete it); its path."""
    output = root / Path(rel).parent / "obj" / "project.assets.json"
    if capture is None:
        output.unlink()
    else:
        output.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(FIXTURES / capture / "project.assets.json", output)
    return output


@pytest.fixture
def repo(tmp_path, monkeypatch):
    # The captures' own packages folder was the container's: licences come from NUGET_PACKAGES.
    monkeypatch.setenv("NUGET_PACKAGES", str(FIXTURES / "packages"))
    root = tmp_path / "repo"
    for rel, text in ((APP, AUDITED), (WORKER, AUDITED), (LIB, project(("Newtonsoft.Json", "13.0.3"))),
                      (OFF, project(("Newtonsoft.Json", "12.0.1"))), (NEW, project(("Newtonsoft.Json", "13.0.3")))):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    (root / ".gitignore").write_text("bin/\nobj/\n")  # as a .NET repository has it
    restore(root, APP, "App")
    restore(root, WORKER, "App")
    restore(root, LIB, "Lib")
    restore(root, OFF, "Off")  # NEW is never restored
    return root


def scan(engine, root, schema=ON):
    (root / "devgraph.schema.yaml").write_text(textwrap.dedent(schema))
    provision_repository_schema(engine, root)
    engine.upsert_repository(REPO, REPO, str(root))
    full_scan(engine, REPO, root)


def affected(engine):
    rows = engine.run_cypher(
        "MATCH (p:Package {repo_id: $r})-[e:AFFECTED_BY]->(a:Advisory {repo_id: $r}) "
        "RETURN p.name AS package, a.name AS advisory, e.origins AS origins",
        {"r": REPO},
    )
    return {(r["package"], r["advisory"]): r["origins"] for r in rows}


def advisories(engine):
    rows = engine.run_cypher(
        "MATCH (a:Advisory {repo_id: $r}) RETURN a.name AS name, a.severity AS severity, a.url AS url, "
        "a.extractor AS extractor", {"r": REPO},
    )
    return {r["name"]: r for r in rows}


def audit(engine):
    rows = engine.run_cypher(
        "MATCH (m:Module {repo_id: $r}) WHERE m.ecosystem IS NOT NULL RETURN m.name AS name, m.audit AS audit",
        {"r": REPO},
    )
    return {r["name"]: r["audit"] for r in rows}


def test_scan_links_reported_packages_to_their_advisories(engine, repo):
    scan(engine, repo)
    assert audit(engine) == {APP: "audited", WORKER: "audited", LIB: "audited", OFF: "audit_off", NEW: "not_restored"}
    assert advisories(engine)[CRITICAL] == {
        "name": CRITICAL, "severity": "critical", "url": f"https://github.com/advisories/{CRITICAL}",
        "extractor": "builtin:manifest",
    }
    links = affected(engine)
    assert set(links) == {
        (LOG4NET, CRITICAL), (LOG4NET, "GHSA-4f7c-pmjv-c25w"),
        ("pkg:nuget/newtonsoft.json@12.0.1", "GHSA-5crp-9r3c-p9vr"),
        ("pkg:nuget/system.net.http@4.3.0", "GHSA-7jgj-8wvc-jh57"),
        ("pkg:nuget/system.text.json@8.0.0", "GHSA-8g4q-xg66-9fp4"),
        ("pkg:nuget/system.text.json@8.0.0", "GHSA-hh2w-p6rv-4g7w"),
    }
    assert links[(LOG4NET, CRITICAL)] == [APP, WORKER]  # each project whose restore reported it
    # Not reported by OFF's restore (auditing off), though it references a version with an advisory.
    rows = engine.run_cypher(
        "MATCH (m:Module {repo_id: $r, name: $m})-[d:DEPENDS_ON]->(p:Package {name: 'pkg:nuget/system.net.http@4.3.0'}) "
        "RETURN d.transitive AS transitive, d.version_source AS source", {"r": REPO, "m": APP},
    )
    assert rows == [{"transitive": True, "source": "restore"}]


def test_scan_reads_licences_from_the_packages_folder(engine, repo):
    scan(engine, repo)
    rows = engine.run_cypher(
        "MATCH (p:Package {repo_id: $r}) RETURN p.name AS name, p.license_kind AS kind, p.license AS license",
        {"r": REPO},
    )
    found = {r["name"]: (r["kind"], r["license"]) for r in rows}
    assert found["pkg:nuget/newtonsoft.json@12.0.1"] == ("expression", "MIT")
    assert found["pkg:nuget/microsoft.web.webview2@1.0.2903.40"] == ("file", "LICENSE.txt")
    assert found["pkg:nuget/log4net@2.0.8"] == ("url", "http://logging.apache.org/log4net/license.html")
    assert found["pkg:nuget/newtonsoft.json@13.0.3"] == (None, None)  # not in the folder: unknown


def test_a_new_restore_without_the_advisory_removes_it(engine, repo):
    scan(engine, repo)
    # WORKER is upgraded and restored clean: its claim on the edges goes, APP's stays.
    (repo / WORKER).write_text(project(("Newtonsoft.Json", "13.0.3")))
    index_paths(engine, REPO, repo, {repo / WORKER, restore(repo, WORKER, "Lib")})
    assert affected(engine)[(LOG4NET, CRITICAL)] == [APP]
    # Then APP: no project reports the advisories any more, so they go, and the
    # transitive package only the advisory brought in goes with them.
    (repo / APP).write_text(project(("Newtonsoft.Json", "13.0.3")))
    index_paths(engine, REPO, repo, {repo / APP, restore(repo, APP, "Lib")})
    assert affected(engine) == {}
    assert advisories(engine) == {}
    assert not engine.run_cypher("MATCH (p:Package {repo_id: $r}) WHERE p.name STARTS WITH 'pkg:nuget/system.net.http' "
                                 "RETURN p", {"r": REPO})


def test_restore_output_alone_rereads_its_project(engine, repo):
    scan(engine, repo)
    # The watcher hands over only the restore output: index_paths reads its project again.
    index_paths(engine, REPO, repo, {restore(repo, WORKER, "Lib")})
    assert affected(engine)[(LOG4NET, CRITICAL)] == [APP]
    assert not engine.run_cypher("MATCH (n {repo_id: $r}) WHERE n.name CONTAINS 'project.assets.json' RETURN n",
                                 {"r": REPO}), "the restore output is no file of the graph"


def test_deleted_restore_output_or_obj_folder_is_not_restored(engine, repo):
    scan(engine, repo)
    remove_paths(engine, REPO, repo, [restore(repo, APP, None)])
    assert audit(engine)[APP] == "not_restored"
    assert affected(engine)[(LOG4NET, CRITICAL)] == [WORKER]
    shutil.rmtree(repo / Path(WORKER).parent / "obj")
    remove_paths(engine, REPO, repo, [repo / Path(WORKER).parent / "obj"])
    assert audit(engine)[WORKER] == "not_restored"
    assert affected(engine) == {}


def test_catch_up_sees_a_restore_made_or_removed_while_unwatched(engine, repo):
    scan(engine, repo)
    since = datetime.now(timezone.utc) - timedelta(seconds=1)
    restore(repo, NEW, "Lib")
    restore(repo, APP, None)
    catch_up(engine, REPO, repo, since)
    assert audit(engine)[NEW] == "audited"
    assert audit(engine)[APP] == "not_restored"
    # Settled: past every change stamp (and catch-up's margin), nothing is offered again.
    assert catch_up(engine, REPO, repo, datetime.now(timezone.utc) + timedelta(hours=1)).offered == 0


def test_turning_the_options_off_clears_audit_advisories_and_licences(engine, repo):
    scan(engine, repo)
    scan(engine, repo, PLAIN)
    assert set(audit(engine).values()) == {None}
    assert advisories(engine) == {} and affected(engine) == {}
    assert not engine.run_cypher("MATCH (p:Package {repo_id: $r}) WHERE p.license_kind IS NOT NULL RETURN p",
                                 {"r": REPO})


def test_search_and_impact_cover_advisories(engine, repo):
    scan(engine, repo)
    found = tools.search_component(engine, REPO, CRITICAL)
    assert found["results"][0]["name"] == CRITICAL and "Advisory" in found["results"][0]["labels"]
    impact = tools.impact_analysis(engine, REPO, CRITICAL.upper())
    assert sorted(d["name"] for d in impact["direct_dependents"]["results"]) == [APP, WORKER]
    assert "is an advisory affecting 1 package version(s)" in impact["notices"][0]


def test_doctor_reports_the_audit_state(engine, repo):
    from devgraph.cli.main import _package_restore_findings

    scan(engine, repo)

    class Repo:
        repo_id, path = REPO, repo

    details = [f["detail"] for f in _package_restore_findings([Repo], engine)]
    assert "package audit: 3 audited, 1 audit off, 1 not restored, 0 unsupported (projects)" in details
    assert f"1 project(s) never restored here, so not audited: {NEW}" in details
    assert f"1 project(s) restored with NuGet Audit off, so not audited: {OFF}" in details
    assert any(d.startswith("package licences read from") for d in details)
    assert [f["status"] for f in _package_restore_findings([Repo], None)][-1] == "skipped"
