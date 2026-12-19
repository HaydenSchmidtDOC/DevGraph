"""Advisories and licences read from a NuGet restore (the manifest provider's
`advisories` and `licences` options, devgraph/indexer/manifests/), no database.

The fixtures under tests/fixtures/nuget_restore/ were captured from real
restores (.NET SDK 8.0.428, NuGet Audit on): `App` references versions with
known advisories, one of them reached only transitively (System.Net.Http
through System.Net.Requests) with `NuGetAuditMode` `all`; `Lib` restored
clean; `Off` restored with `NuGetAudit` false. The `.nuspec` files are the
packages' own, one per licence form. Only `libraries` file lists and hashes
were trimmed from the assets files.
"""

import shutil
from pathlib import Path

import pytest

from devgraph.indexer.manifests import (
    Advisory,
    Dependency,
    Finding,
    Options,
    RepoFiles,
    Restore,
    informed_manifests,
    is_manifest_input,
    is_restore_folder,
    is_restore_output,
    manifest_nodes,
)
from devgraph.indexer.manifests import nuget

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "nuget_restore"
CRITICAL = Advisory("GHSA-2cwj-8chv-9pp9", "critical", "https://github.com/advisories/GHSA-2cwj-8chv-9pp9")


def restored(root: Path, project: str) -> str:
    """Lay out `project` as a project with its captured restore output; its path."""
    rel = f"src/{project}/{project}.csproj"
    (root / f"src/{project}/obj").mkdir(parents=True)
    (root / rel).write_text("<Project />", encoding="utf-8")
    shutil.copy(FIXTURES / project / "project.assets.json", root / f"src/{project}/obj/project.assets.json")
    return rel


def restore_of(root: Path, rel: str) -> Restore | None:
    return nuget.restore(RepoFiles(root, 1_000_000), rel)


def test_audited_restore_reports_each_advisory_with_its_resolved_version(tmp_path):
    found = restore_of(tmp_path, restored(tmp_path, "App"))
    assert (found.state, found.mode) == ("audited", "all")
    assert [(f.package, f.version, f.advisory.id, f.advisory.severity) for f in found.findings] == [
        ("log4net", "2.0.8", "GHSA-2cwj-8chv-9pp9", "critical"),
        ("log4net", "2.0.8", "GHSA-4f7c-pmjv-c25w", "moderate"),
        ("Newtonsoft.Json", "12.0.1", "GHSA-5crp-9r3c-p9vr", "high"),
        ("System.Net.Http", "4.3.0", "GHSA-7jgj-8wvc-jh57", "high"),
        ("System.Text.Json", "8.0.0", "GHSA-8g4q-xg66-9fp4", "high"),
        ("System.Text.Json", "8.0.0", "GHSA-hh2w-p6rv-4g7w", "high"),
    ]
    assert found.findings[0].advisory == CRITICAL
    assert found.resolved["system.net.http"] == ("4.3.0",)


def test_clean_restore_is_audited_with_no_findings(tmp_path):
    found = restore_of(tmp_path, restored(tmp_path, "Lib"))
    assert (found.state, found.mode, found.findings) == ("audited", "direct", ())


def test_restore_with_auditing_off_is_not_audited(tmp_path):
    found = restore_of(tmp_path, restored(tmp_path, "Off"))
    assert (found.state, found.findings) == ("audit_off", ())


def test_project_never_restored_is_not_restored_never_clean(tmp_path):
    (tmp_path / "src/App").mkdir(parents=True)
    (tmp_path / "src/App/App.csproj").write_text("<Project />", encoding="utf-8")
    assert restore_of(tmp_path, "src/App/App.csproj") == Restore("not_restored")


def test_unreadable_restore_output_is_not_restored(tmp_path):
    rel = restored(tmp_path, "App")
    (tmp_path / "src/App/obj/project.assets.json").write_text("{ not json", encoding="utf-8")
    assert restore_of(tmp_path, rel).state == "not_restored"


def test_packages_config_leaves_no_restore_output(tmp_path):
    assert restore_of(tmp_path, "src/Old/packages.config") is None
    assert nuget.restore_output("src/Old/packages.config") is None


def test_advisory_is_read_from_the_code_and_url_not_the_wording(tmp_path):
    # The message follows the SDK's language; only its trailing URL is read.
    log = {"code": "NU1903", "libraryId": "Acme.Json",
           "message": "Paket 'Acme.Json' 1.0.0 hat eine bekannte Sicherheitslücke, "
                      "https://github.com/advisories/GHSA-cfgh-jmpq-rvwx."}
    assert nuget._advisory(log) == Advisory(
        "GHSA-cfgh-jmpq-rvwx", "high", "https://github.com/advisories/GHSA-cfgh-jmpq-rvwx"
    )
    # Another source's advisory has no GHSA id: its URL is its id.
    other = {"code": "NU1901", "message": "Package 'Acme.Json' 1.0.0 ... https://advisories.acme.test/ACME-7"}
    assert nuget._advisory(other) == Advisory("https://advisories.acme.test/ACME-7", "low",
                                              "https://advisories.acme.test/ACME-7")
    assert nuget._advisory({"code": "NU1603", "message": "x https://example.test/a"}) is None


@pytest.mark.parametrize(
    ("package", "expected"),
    [
        ("newtonsoft.json/12.0.1", ("expression", "MIT")),
        ("microsoft.web.webview2/1.0.2903.40", ("file", "LICENSE.txt")),
        ("log4net/2.0.8", ("url", "http://logging.apache.org/log4net/license.html")),
    ],
)
def test_licence_forms(package, expected):
    nuspec = next((FIXTURES / "packages" / package).glob("*.nuspec"))
    assert nuget.nuspec_licence(nuspec.read_bytes()) == expected


def test_nuspec_without_licence_is_none_and_unparseable_is_unknown():
    assert nuget.nuspec_licence(b"<package><metadata><id>Acme.A</id></metadata></package>") == ("none", None)
    assert nuget.nuspec_licence(b"<package>") is None


def test_licence_comes_from_the_packages_folder_the_restore_used(tmp_path, monkeypatch):
    monkeypatch.delenv("NUGET_PACKAGES", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    found = Restore("audited", resolved={"newtonsoft.json": ("12.0.1",)}, packages_folder=str(FIXTURES / "packages"))
    assert nuget.licence(found, "Newtonsoft.Json", "12.0.1") == ("expression", "MIT")
    # A range is looked up at the version the restore resolved.
    assert nuget.licence(found, "Newtonsoft.Json", "[12.0.1, 13.0.0)") == ("expression", "MIT")
    assert nuget.licence(found, "Acme.Missing", "1.0.0") is None
    # No restore: NUGET_PACKAGES, then ~/.nuget/packages.
    monkeypatch.setenv("NUGET_PACKAGES", str(FIXTURES / "packages"))
    assert nuget.licence(None, "log4net", "2.0.8")[0] == "url"


def test_restore_output_paths():
    assert nuget.restore_output("src/App/App.csproj") == "src/App/obj/project.assets.json"
    assert is_restore_output("src/App/obj/project.assets.json")
    assert is_restore_output("obj/project.assets.json")
    assert not is_restore_output("src/App/project.assets.json")
    assert not is_restore_output("src/App/obj/Debug/project.assets.json")
    assert is_restore_folder("src/App/obj") and not is_restore_folder("src/App/bin")


def test_restore_output_informs_its_project_only_when_an_option_reads_it():
    known = {"src/App/App.csproj": "nuget", "src/App/Sub/Sub.csproj": "nuget", "src/Old/packages.config": "nuget"}
    output = "src/App/obj/project.assets.json"
    for options in (Options(advisories=True), Options(licences=True)):
        assert is_manifest_input(output, {"nuget": options})
        assert informed_manifests([output], known, {"nuget": options}) == {"src/App/App.csproj"}
    assert not is_manifest_input(output, {"nuget": Options()})
    assert informed_manifests([output], known, {"nuget": Options()}) == set()


def test_advisory_nodes_and_edges():
    restore = Restore("audited", mode="all", findings=(
        Finding("log4net", "2.0.8", CRITICAL),
        Finding("System.Net.Http", "4.3.0", Advisory("GHSA-7jgj-8wvc-jh57", "high", "u")),
    ))
    nodes, rels = manifest_nodes(
        "r", "src/App/App.csproj", "nuget", [Dependency("log4net", "2.0.8", "2.0.8", "declared")],
        Options(advisories=True), restore,
    )
    module = nodes[0]["properties"]
    assert (module["audit"], module["audit_mode"]) == ("audited", "all")
    assert [(n["label"], n["name"]) for n in nodes[1:]] == [
        ("Package", "pkg:nuget/log4net@2.0.8"),
        ("Advisory", "GHSA-2cwj-8chv-9pp9"),
        ("Package", "pkg:nuget/system.net.http@4.3.0"),
        ("Advisory", "GHSA-7jgj-8wvc-jh57"),
    ]
    advisory = nodes[2]["properties"]
    assert advisory == {"source": "src/App/App.csproj", "ecosystem": "nuget", "severity": "critical",
                        "url": CRITICAL.url}
    assert [(r["from_name"], r["rel_type"], r["to_name"], r["properties"]) for r in rels] == [
        ("src/App/App.csproj", "DEPENDS_ON", "pkg:nuget/log4net@2.0.8",
         {"version_source": "declared", "declared": "2.0.8"}),
        ("pkg:nuget/log4net@2.0.8", "AFFECTED_BY", "GHSA-2cwj-8chv-9pp9", {}),
        # Reached only transitively: a Package of its own, marked so.
        ("src/App/App.csproj", "DEPENDS_ON", "pkg:nuget/system.net.http@4.3.0",
         {"version_source": "restore", "transitive": True}),
        ("pkg:nuget/system.net.http@4.3.0", "AFFECTED_BY", "GHSA-7jgj-8wvc-jh57", {}),
    ]
    assert {r["origin"] for r in rels} == {"src/App/App.csproj"}


def test_advisory_on_a_range_reference_goes_to_the_declared_package():
    restore = Restore("audited", findings=(Finding("log4net", "2.0.8", CRITICAL),))
    _, rels = manifest_nodes(
        "r", "a.csproj", "nuget", [Dependency("log4net", "[2.0.0,3.0.0)", "[2.0.0, 3.0.0)", "declared")],
        Options(advisories=True), restore,
    )
    assert [(r["from_name"], r["to_name"]) for r in rels if r["rel_type"] == "AFFECTED_BY"] == [
        ("pkg:nuget/log4net@[2.0.0,3.0.0)", "GHSA-2cwj-8chv-9pp9")
    ]


def test_options_off_write_no_audit_advisories_or_licences():
    restore = Restore("audited", findings=(Finding("log4net", "2.0.8", CRITICAL),))
    nodes, rels = manifest_nodes(
        "r", "a.csproj", "nuget", [Dependency("log4net", "2.0.8", "2.0.8", "declared")],
        Options(), restore, lambda package, version: ("expression", "MIT"),
    )
    assert nodes[0]["properties"]["audit"] is None
    assert [n["label"] for n in nodes] == ["Module", "Package"]
    assert "license" not in nodes[1]["properties"]
    assert [r["rel_type"] for r in rels] == ["DEPENDS_ON"]


def test_licences_option_sets_licence_properties():
    nodes, _ = manifest_nodes(
        "r", "a.csproj", "nuget",
        [Dependency("Acme.A", "1.0.0", "1.0.0", "declared"), Dependency("Acme.B", "1.0.0", "1.0.0", "declared")],
        Options(licences=True), None,
        lambda package, version: ("expression", "MIT") if package == "Acme.A" else None,
    )
    a, b = nodes[1]["properties"], nodes[2]["properties"]
    assert (a["license_kind"], a["license"]) == ("expression", "MIT")
    assert "license_kind" not in b  # not restored on this machine: unknown, not "none"


def test_packages_config_under_advisories_is_unsupported():
    nodes, _ = manifest_nodes("r", "packages.config", "nuget", [], Options(advisories=True), None)
    assert nodes[0]["properties"]["audit"] == "unsupported"
