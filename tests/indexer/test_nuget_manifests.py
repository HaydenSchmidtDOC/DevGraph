"""The NuGet manifest reader (devgraph/indexer/manifests/nuget.py) and the
ecosystem-neutral node shape (devgraph/indexer/manifests/__init__.py), no
database. Fixture packages and paths are fictional."""

from pathlib import Path

import pytest

from devgraph.indexer.manifests import (
    NONE_ENABLED,
    Dependency,
    Options,
    RepoFiles,
    informed_manifests,
    is_manifest_input,
    manifest_ecosystem,
    manifest_nodes,
    package_name,
)
from devgraph.indexer.manifests import nuget

NUGET = {"nuget": Options()}


def write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def read(root: Path, rel: str) -> list[Dependency] | None:
    return nuget.read(RepoFiles(root, 1_000_000), rel)


def project(*items: str, sdk: str = "Microsoft.NET.Sdk", properties: str = "") -> str:
    group = f"<PropertyGroup>{properties}</PropertyGroup>" if properties else ""
    return f'<Project Sdk="{sdk}">{group}<ItemGroup>{"".join(items)}</ItemGroup></Project>'


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1.0", "1.0.0"), ("01.2.3.0", "1.2.3"), ("1.2.3.4", "1.2.3.4"), ("2.0.0-Beta.1", "2.0.0-beta.1"),
        ("1.0.0+build.7", "1.0.0"), ("[1.2.3]", "1.2.3"), ("[1.0, 2.0)", "[1.0,2.0)"), ("1.*", "1.*"),
    ],
)
def test_versions_normalise_as_nuget_compares_them(text, expected):
    assert nuget.normalize_version(text) == expected


def test_package_name_is_a_lower_case_package_url():
    assert package_name("nuget", "Acme.Logging", "2.1.0") == "pkg:nuget/acme.logging@2.1.0"
    assert package_name("nuget", "Acme.Logging", "") == "pkg:nuget/acme.logging"


def test_routing_names():
    assert manifest_ecosystem("Shop.Api.csproj", NUGET) == "nuget"
    assert manifest_ecosystem("Tools.FSPROJ", NUGET) == "nuget"
    assert manifest_ecosystem("Old.vbproj", NUGET) == "nuget"
    assert manifest_ecosystem("packages.config", NUGET) == "nuget"
    assert manifest_ecosystem("Shop.Api.csproj", NONE_ENABLED) is None
    assert manifest_ecosystem("app.config", NUGET) is None
    for name in ("Directory.Packages.props", "Directory.Build.props", "packages.lock.json", "packages.Shop.Api.lock.json"):
        assert is_manifest_input(name, NUGET)
        assert not is_manifest_input(name, NONE_ENABLED)
    assert not is_manifest_input("package-lock.json", NUGET)


def test_package_reference_versions_attribute_and_element(tmp_path):
    write(tmp_path, "App/App.csproj", project(
        '<PackageReference Include="Acme.Logging" Version="2.1" />',
        '<PackageReference Include="Acme.Json"><Version>13.0.1</Version></PackageReference>',
        '<PackageReference Include="Acme.Unversioned" />',
    ))
    assert read(tmp_path, "App/App.csproj") == [
        Dependency("Acme.Logging", "2.1.0", "2.1", "declared"),
        Dependency("Acme.Json", "13.0.1", "13.0.1", "declared"),
        Dependency("Acme.Unversioned", "", None, "declared"),
    ]


def test_old_style_project_with_xml_namespace(tmp_path):
    write(tmp_path, "Old/Old.csproj", (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<Project ToolsVersion="15.0" xmlns="http://schemas.microsoft.com/developer/msbuild/2003">'
        '<ItemGroup><PackageReference Include="Acme.Logging"><Version>1.0.0</Version></PackageReference></ItemGroup>'
        '</Project>'
    ))
    assert read(tmp_path, "Old/Old.csproj") == [Dependency("Acme.Logging", "1.0.0", "1.0.0", "declared")]


def test_properties_from_build_props_central_file_and_project(tmp_path):
    write(tmp_path, "Directory.Build.props", "<Project><PropertyGroup><A>1.0</A><B>9.9</B></PropertyGroup></Project>")
    write(tmp_path, "src/App/App.csproj", project(
        '<PackageReference Include="Acme.A" Version="$(A)" />',
        '<PackageReference Include="Acme.B" Version="$(B)" />',
        '<PackageReference Include="Acme.C" Version="$(Unknown)" />',
        properties="<B>2.0</B>",
    ))
    assert read(tmp_path, "src/App/App.csproj") == [
        Dependency("Acme.A", "1.0.0", "$(A)", "declared"),
        Dependency("Acme.B", "2.0.0", "$(B)", "declared"),  # the project's definition is the last one
        Dependency("Acme.C", "", "$(Unknown)", "declared"),
    ]


CENTRAL = """<Project>
  <PropertyGroup>
    <ManagePackageVersionsCentrally>true</ManagePackageVersionsCentrally>
    <LoggingVersion>2.1</LoggingVersion>
  </PropertyGroup>
  <ItemGroup>
    <PackageVersion Include="Acme.Logging" Version="$(LoggingVersion)" />
    <PackageVersion Include="Acme.Json" Version="13.0.1" />
    <GlobalPackageReference Include="Acme.Analyzers" Version="[1.0.0]" />
  </ItemGroup>
</Project>"""


def test_central_versions_override_and_global_references(tmp_path):
    write(tmp_path, "Directory.Packages.props", CENTRAL)
    write(tmp_path, "src/Api/Api.csproj", project(
        '<PackageReference Include="Acme.Logging" />',
        '<PackageReference Include="Acme.Json" VersionOverride="12.0.3" />',
        '<PackageReference Include="Acme.Http" />',
    ))
    assert read(tmp_path, "src/Api/Api.csproj") == [
        Dependency("Acme.Analyzers", "1.0.0", "[1.0.0]", "central"),
        Dependency("Acme.Logging", "2.1.0", "$(LoggingVersion)", "central"),
        Dependency("Acme.Json", "12.0.3", "12.0.3", "declared"),
        Dependency("Acme.Http", "", None, "declared"),
    ]


def test_nearest_central_file_wins(tmp_path):
    write(tmp_path, "Directory.Packages.props", CENTRAL)
    write(tmp_path, "tools/Directory.Packages.props", (
        "<Project><PropertyGroup><ManagePackageVersionsCentrally>true</ManagePackageVersionsCentrally>"
        '</PropertyGroup><ItemGroup><PackageVersion Include="Acme.Logging" Version="3.0.0" /></ItemGroup></Project>'
    ))
    write(tmp_path, "tools/Gen/Gen.csproj", project('<PackageReference Include="Acme.Logging" />'))
    # Only the nearest file is read: the root one's global reference does not reach tools/.
    assert read(tmp_path, "tools/Gen/Gen.csproj") == [Dependency("Acme.Logging", "3.0.0", "3.0.0", "central")]


def test_central_file_ignored_when_management_is_off(tmp_path):
    write(tmp_path, "Directory.Packages.props", CENTRAL.replace(">true<", ">false<"))
    write(tmp_path, "App/App.csproj", project('<PackageReference Include="Acme.Logging" />'))
    assert read(tmp_path, "App/App.csproj") == [Dependency("Acme.Logging", "", None, "declared")]


def test_lockfile_resolved_versions_name_the_packages(tmp_path):
    write(tmp_path, "App/App.csproj", project(
        '<PackageReference Include="Acme.Logging" Version="[2.0,3.0)" />',
        '<PackageReference Include="Acme.Json" Version="13.0.1" />',
    ))
    write(tmp_path, "App/packages.lock.json", """{
      "version": 1,
      "dependencies": {
        "net8.0": {
          "Acme.Logging": {"type": "Direct", "requested": "[2.0, 3.0)", "resolved": "2.4.0"},
          "Acme.Transitive": {"type": "Transitive", "resolved": "1.0.0"}
        },
        "net48": {"Acme.Logging": {"type": "Direct", "requested": "[2.0, 3.0)", "resolved": "2.3.1"}}
      }
    }""")
    assert read(tmp_path, "App/App.csproj") == [
        Dependency("Acme.Logging", "2.3.1", "[2.0,3.0)", "lockfile"),
        Dependency("Acme.Logging", "2.4.0", "[2.0,3.0)", "lockfile"),
        Dependency("Acme.Json", "13.0.1", "13.0.1", "declared"),
    ]


def test_project_named_lockfile_comes_first(tmp_path):
    write(tmp_path, "App/App.csproj", project('<PackageReference Include="Acme.Json" Version="13.0.1" />'))
    write(tmp_path, "App/packages.lock.json", '{"dependencies": {"net8.0": {"Acme.Json": {"type": "Direct", "resolved": "9.0.0"}}}}')
    write(tmp_path, "App/packages.App.lock.json", '{"dependencies": {"net8.0": {"Acme.Json": {"type": "Direct", "resolved": "13.0.1"}}}}')
    assert read(tmp_path, "App/App.csproj") == [Dependency("Acme.Json", "13.0.1", "13.0.1", "lockfile")]


def test_packages_config(tmp_path):
    write(tmp_path, "Legacy/packages.config", (
        '<?xml version="1.0" encoding="utf-8"?><packages>'
        '<package id="Acme.Logging" version="1.0" targetFramework="net48" />'
        '<package id="Acme.Json" version="12.0.3" developmentDependency="true" /></packages>'
    ))
    assert read(tmp_path, "Legacy/packages.config") == [
        Dependency("Acme.Logging", "1.0.0", "1.0", "declared"),
        Dependency("Acme.Json", "12.0.3", "12.0.3", "declared"),
    ]


def test_unparseable_manifest_reads_as_none(tmp_path):
    write(tmp_path, "Broken/Broken.csproj", "<Project><ItemGroup>")
    assert read(tmp_path, "Broken/Broken.csproj") is None


def test_input_outside_the_repository_is_absent(tmp_path):
    outside = tmp_path / "outside"
    write(outside, "Directory.Packages.props", CENTRAL)
    repo = tmp_path / "repo"
    write(repo, "App/App.csproj", project('<PackageReference Include="Acme.Logging" />'))
    try:
        (repo / "Directory.Packages.props").symlink_to(outside / "Directory.Packages.props")
    except OSError:
        pytest.skip("no symlinks here")
    assert read(repo, "App/App.csproj") == [Dependency("Acme.Logging", "", None, "declared")]


def test_manifest_nodes_shape():
    nodes, rels = manifest_nodes("r", "App/App.csproj", "nuget", [
        Dependency("Acme.Logging", "2.1.0", "$(V)", "central"),
        Dependency("acme.logging", "2.1.0", "2.1", "declared"),  # same package and version: kept once
        Dependency("Acme.Http", "", None, "declared"),
    ])
    assert nodes == [
        {"label": "Module", "repo_id": "r", "name": "App/App.csproj",
         # without the advisories option, audit is null: a value an earlier index wrote is removed
         "properties": {"source_file": "App/App.csproj", "ecosystem": "nuget", "audit": None, "audit_mode": None}},
        {"label": "Package", "repo_id": "r", "name": "pkg:nuget/acme.logging@2.1.0", "properties": {
            "source": "App/App.csproj", "ecosystem": "nuget", "package": "Acme.Logging", "version": "2.1.0"}},
        {"label": "Package", "repo_id": "r", "name": "pkg:nuget/acme.http", "properties": {
            "source": "App/App.csproj", "ecosystem": "nuget", "package": "Acme.Http", "version": ""}},
    ]
    assert [(r["to_name"], r["properties"]) for r in rels] == [
        ("pkg:nuget/acme.logging@2.1.0", {"version_source": "central", "declared": "$(V)"}),
        ("pkg:nuget/acme.http", {"version_source": "declared"}),
    ]
    assert {(r["from_label"], r["from_name"], r["rel_type"], r["to_label"], r["origin"]) for r in rels} == {
        ("Module", "App/App.csproj", "DEPENDS_ON", "Package", "App/App.csproj")
    }


def test_inputs_inform_the_projects_they_reach():
    known = {
        "App/App.csproj": "nuget", "App/Sub/Sub.fsproj": "nuget", "Other/Other.csproj": "nuget",
        "App/packages.config": "nuget",
    }
    assert informed_manifests(["App/Directory.Packages.props"], known, NUGET) == {"App/App.csproj", "App/Sub/Sub.fsproj"}
    assert informed_manifests(["Directory.Build.props"], known, NUGET) == {
        "App/App.csproj", "App/Sub/Sub.fsproj", "Other/Other.csproj",
    }
    assert informed_manifests(["App/packages.lock.json"], known, NUGET) == {"App/App.csproj"}
    assert informed_manifests(["App/App.cs"], known, NUGET) == set()
    assert informed_manifests(["App/packages.lock.json"], known, NONE_ENABLED) == set()
