"""NuGet package dependencies (see the package docstring for the graph shape).

Manifests, each a Module of its own:

- A project file (`*.csproj`, `*.fsproj`, `*.vbproj`): each
  `<PackageReference Include="Id" Version="1.2.3">` (or a `<Version>` element).
  With central package management on (`ManagePackageVersionsCentrally` is
  `true`), a reference with no version takes the `<PackageVersion>` of the
  nearest `Directory.Packages.props` above the project (`version_source:
  central`) unless it writes a `VersionOverride`, and each
  `<GlobalPackageReference>` there is a reference of every such project.
- A `packages.config`: each `<package id version>`.

Inputs, which inform the projects below them: the nearest
`Directory.Packages.props` (central versions and global references), the
nearest `Directory.Build.props` (properties), and the project's lockfile
beside it, `packages.<project>.lock.json` or `packages.lock.json`: a direct
dependency's `resolved` version there names the Package
(`version_source: lockfile`), the declared text kept on the edge.

A `$(Property)` in a version is read from the properties the nearest
`Directory.Build.props`, the nearest `Directory.Packages.props` and the
project define, in that order, the last definition winning, as MSBuild reads
them before any item. Nothing is evaluated: an element under a `Condition`
counts as if it held (as devgraph/indexer/resolver_config.py reads project
files), and a version still holding an unknown property, or none at all, is
no version (the Package is `pkg:nuget/<id>`, `declared` keeps the text).
Plain versions are normalised as NuGet compares them (`1.0` is `1.0.0`,
`01.2.3.0` is `1.2.3`); a range or a floating version is kept as written.

A project's restore output is `obj/project.assets.json` beside it (the SDK's
default intermediate folder; one moved with `BaseIntermediateOutputPath` is
not found). NuGet Audit writes each advisory it finds there under `logs`:
`code` `NU1901` to `NU1904` gives the severity, `libraryId` the package, and
the advisory URL ends the `message`; the version is the one the same file
resolved for that package. Nothing else of the message is read, as its
wording follows the SDK's language. The file's `restoreAuditProperties` say
whether the restore audited at all. A package's licence is read from its
`.nuspec` in the packages folder the restore used (the file's
`packageFolders`, else `NUGET_PACKAGES`, else `~/.nuget/packages`):
`<license type="expression">` (an SPDX expression), `<license type="file">`,
or the deprecated `<licenseUrl>`. `packages.config` projects leave no such
file and are `unsupported`.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import xml.etree.ElementTree as ET
from pathlib import Path

from devgraph.indexer.manifests import (
    RESTORE_MAX_BYTES,
    Advisory,
    Dependency,
    Ecosystem,
    Finding,
    Licence,
    RepoFiles,
    Restore,
)

PROJECT_SUFFIXES = (".csproj", ".fsproj", ".vbproj")
PACKAGES_CONFIG = "packages.config"
CENTRAL_FILE = "Directory.Packages.props"
BUILD_PROPS = "Directory.Build.props"
LOCKFILE = "packages.lock.json"
RESTORE_FOLDER = "obj"
RESTORE_OUTPUT = "project.assets.json"

#: NuGet Audit's warning codes, by severity.
_AUDIT_CODES = {"NU1901": "low", "NU1902": "moderate", "NU1903": "high", "NU1904": "critical"}
_TRAILING_URL = re.compile(r"(https?://\S+?)[.,;)]*$")
_GHSA = re.compile(r"GHSA(?:-[23456789cfghjmpqrvwx]{4}){3}", re.IGNORECASE)
_NUSPEC_MAX_BYTES = 1024 * 1024

_PROPERTY = re.compile(r"\$\(([A-Za-z_][A-Za-z0-9_.-]*)\)")
_PLAIN_VERSION = re.compile(r"(\d+(?:\.\d+){0,3})(-[0-9A-Za-z.-]+)?(\+[0-9A-Za-z.-]+)?")
#: How many times a property reference is expanded within a version.
_MAX_EXPANSIONS = 10


def is_manifest(name: str) -> bool:
    lower = name.lower()
    return lower.endswith(PROJECT_SUFFIXES) or lower == PACKAGES_CONFIG


def is_input(name: str) -> bool:
    lower = name.lower()
    return lower in (CENTRAL_FILE.lower(), BUILD_PROPS.lower(), LOCKFILE) or (
        lower.startswith("packages.") and lower.endswith(".lock.json")
    )


def normalize_version(text: str) -> str:
    """A version as NuGet compares it (see the module docstring), lower case;
    `[1.2.3]` (exactly that version) is `1.2.3`; anything else as written,
    its spaces removed."""
    text = "".join(text.split())
    exact = text[1:-1] if text.startswith("[") and text.endswith("]") and "," not in text else text
    match = _PLAIN_VERSION.fullmatch(exact)
    if match is None:
        return text.lower()
    parts = [str(int(part)) for part in match.group(1).split(".")]
    parts += ["0"] * (3 - len(parts))
    if len(parts) == 4 and parts[3] == "0":
        parts = parts[:3]
    return ".".join(parts) + (match.group(2) or "").lower()


def _tag(element: ET.Element) -> str:
    """An element's name without its XML namespace (an old-style project's)."""
    return element.tag.rpartition("}")[2] if isinstance(element.tag, str) else ""


def _parse(data: bytes | None) -> ET.Element | None:
    if data is None:
        return None
    try:
        return ET.fromstring(data)
    except (ET.ParseError, ValueError):
        return None


def _metadata(element: ET.Element, name: str) -> str | None:
    """An item's metadata `name` (case ignored), as an attribute or a child element."""
    lower = name.lower()
    for key, value in element.attrib.items():
        if key.lower() == lower:
            return value.strip()
    for child in element:
        if _tag(child).lower() == lower:
            return (child.text or "").strip()
    return None


def _properties(root: ET.Element | None) -> dict[str, str]:
    """The properties a file's `<PropertyGroup>`s define, by lower-case name, the last one winning."""
    found: dict[str, str] = {}
    if root is None:
        return found
    for group in root.iter():
        if _tag(group) != "PropertyGroup":
            continue
        for prop in group:
            if _tag(prop):
                found[_tag(prop).lower()] = (prop.text or "").strip()
    return found


def _expand(text: str, properties: dict[str, str]) -> str:
    """`text` with its `$(Property)` references expanded; one left unknown stays."""
    for _ in range(_MAX_EXPANSIONS):
        expanded = _PROPERTY.sub(lambda m: properties.get(m.group(1).lower(), m.group(0)), text)
        if expanded == text:
            break
        text = expanded
    return text


def _version(text: str | None, properties: dict[str, str]) -> str:
    """A version text expanded and normalised; "" when there is none, or a property is unknown."""
    if not text:
        return ""
    expanded = _expand(text, properties)
    return "" if "$(" in expanded or not expanded.strip() else normalize_version(expanded)


def _items(root: ET.Element | None, tag: str) -> list[tuple[str, ET.Element]]:
    """(id, element) of each item `tag` that `Include`s ids (several split on `;`)."""
    found = []
    if root is None:
        return found
    for element in root.iter():
        if _tag(element) != tag:
            continue
        for package in (_metadata(element, "Include") or "").split(";"):
            package = package.strip()
            if package and "$(" not in package and "@(" not in package and "*" not in package:
                found.append((package, element))
    return found


def _lockfile(files: RepoFiles, rel_path: str) -> dict[str, set[str]]:
    """The resolved versions of the project's direct dependencies, by lower-case
    id, from its lockfile (`packages.<project>.lock.json`, else `packages.lock.json`
    beside it), over every target framework; empty without one."""
    folder = posixpath.dirname(rel_path)
    stem = posixpath.basename(rel_path).rsplit(".", 1)[0]
    for name in (f"packages.{stem}.lock.json", LOCKFILE):
        data = files.read(posixpath.join(folder, name) if folder else name)
        if data is None:
            continue
        try:
            document = json.loads(data.decode("utf-8-sig"))
        except (UnicodeDecodeError, ValueError):
            return {}
        resolved: dict[str, set[str]] = {}
        frameworks = document.get("dependencies") if isinstance(document, dict) else None
        for packages in (frameworks or {}).values() if isinstance(frameworks, dict) else ():
            if not isinstance(packages, dict):
                continue
            for package, entry in packages.items():
                if isinstance(entry, dict) and entry.get("type") == "Direct" and isinstance(entry.get("resolved"), str):
                    resolved.setdefault(package.lower(), set()).add(normalize_version(entry["resolved"]))
        return resolved
    return {}


def _project(files: RepoFiles, rel_path: str) -> list[Dependency] | None:
    root = _parse(files.read(rel_path))
    if root is None:
        return None
    folder = posixpath.dirname(rel_path)
    build_props = files.nearest(folder, BUILD_PROPS)
    central_path = files.nearest(folder, CENTRAL_FILE)
    central = _parse(files.read(central_path)) if central_path else None
    properties = {
        **_properties(_parse(files.read(build_props)) if build_props else None),
        **_properties(central),
        **_properties(root),
    }
    managed = properties.get("managepackageversionscentrally", "").lower() == "true" and central is not None
    central_versions = {
        package.lower(): _metadata(element, "Version") for package, element in _items(central, "PackageVersion")
    } if managed else {}

    # (id, version text, version_source) of each reference, global ones first.
    references: list[tuple[str, str | None, str]] = []
    if managed:
        references += [
            (package, _metadata(element, "Version"), "central")
            for package, element in _items(central, "GlobalPackageReference")
        ]
    for package, element in _items(root, "PackageReference"):
        override = _metadata(element, "VersionOverride")
        written = _metadata(element, "Version")
        if override:
            references.append((package, override, "declared"))
        elif written:
            references.append((package, written, "declared"))
        elif package.lower() in central_versions:
            references.append((package, central_versions[package.lower()], "central"))
        else:
            references.append((package, None, "declared"))

    locked = _lockfile(files, rel_path)
    dependencies = []
    for package, declared, source in references:
        resolved = sorted(locked.get(package.lower(), ()))
        if resolved:
            dependencies += [Dependency(package, version, declared, "lockfile") for version in resolved]
        else:
            dependencies.append(Dependency(package, _version(declared, properties), declared, source))
    return dependencies


def _packages_config(files: RepoFiles, rel_path: str) -> list[Dependency] | None:
    root = _parse(files.read(rel_path))
    if root is None:
        return None
    dependencies = []
    for element in root.iter():
        if _tag(element) != "package":
            continue
        package = (element.attrib.get("id") or "").strip()
        declared = (element.attrib.get("version") or "").strip() or None
        if package:
            dependencies.append(Dependency(package, _version(declared, {}), declared, "declared"))
    return dependencies


def read(files: RepoFiles, rel_path: str) -> list[Dependency] | None:
    """The dependencies of the manifest at `rel_path`, or None when it can't be read or parsed."""
    if posixpath.basename(rel_path).lower() == PACKAGES_CONFIG:
        return _packages_config(files, rel_path)
    return _project(files, rel_path)


def is_restore_output(rel: str) -> bool:
    """Whether `rel` is a project's restore output, `obj/project.assets.json`."""
    parts = rel.split("/")
    return len(parts) >= 2 and parts[-1].lower() == RESTORE_OUTPUT and parts[-2].lower() == RESTORE_FOLDER


def informed(rel: str, manifests: list[str]) -> set[str]:
    """The manifests an input at `rel` informs: a lockfile its folder's
    project files; a restore output the project files of the folder holding
    its `obj`; a Directory.*.props every project file at or below its folder."""
    folder = posixpath.dirname(rel)
    projects = [path for path in manifests if path.lower().endswith(PROJECT_SUFFIXES)]
    if is_restore_output(rel):
        owner = posixpath.dirname(folder)
        return {path for path in projects if posixpath.dirname(path) == owner}
    if posixpath.basename(rel).lower().endswith(".lock.json"):
        return {path for path in projects if posixpath.dirname(path) == folder}
    prefix = folder + "/" if folder else ""
    return {path for path in projects if path.startswith(prefix)}


def _advisory(log: dict) -> Advisory | None:
    severity = _AUDIT_CODES.get(str(log.get("code", "")).upper())
    match = _TRAILING_URL.search(str(log.get("message", "")).strip())
    if severity is None or match is None:
        return None
    url = match.group(1)
    ghsa = _GHSA.search(url.rsplit("/", 1)[-1])
    return Advisory("GHSA" + ghsa.group(0)[4:].lower() if ghsa else url, severity, url)


def restore_output(rel_path: str) -> str | None:
    """The restore output of the project at `rel_path`; None for a `packages.config`."""
    if not rel_path.lower().endswith(PROJECT_SUFFIXES):
        return None
    return posixpath.join(posixpath.dirname(rel_path), RESTORE_FOLDER, RESTORE_OUTPUT)


def restore(files: RepoFiles, rel_path: str) -> Restore | None:
    """What the restore of the project at `rel_path` left in its `obj/`
    (see the module docstring); None for a `packages.config`."""
    output = restore_output(rel_path)
    if output is None:
        return None
    data = files.read(output, RESTORE_MAX_BYTES)
    try:
        assets = json.loads(data) if data is not None else None
    except (json.JSONDecodeError, UnicodeDecodeError):
        assets = None
    if not isinstance(assets, dict):
        return Restore("not_restored")
    resolved: dict[str, set[str]] = {}
    spelled: dict[str, str] = {}
    for target in (assets.get("targets") or {}).values():
        for key, entry in (target or {}).items():
            package, _, version = key.partition("/")
            if version and isinstance(entry, dict) and entry.get("type") == "package":
                resolved.setdefault(package.lower(), set()).add(normalize_version(version))
                spelled.setdefault(package.lower(), package)
    folders = [folder for folder in (assets.get("packageFolders") or {}) if isinstance(folder, str)]
    settings = ((assets.get("project") or {}).get("restore") or {}).get("restoreAuditProperties")
    # An SDK older than NuGet Audit writes no audit settings: it audited nothing.
    audited = isinstance(settings, dict) and str(settings.get("enableAudit", "")).lower() != "false"
    findings = []
    for log in assets.get("logs") or [] if audited else []:
        advisory = _advisory(log) if isinstance(log, dict) else None
        package = str(log.get("libraryId") or "") if advisory is not None else ""
        for version in sorted(resolved.get(package.lower(), ())):
            findings.append(Finding(spelled[package.lower()], version, advisory))
    return Restore(
        "audited" if audited else "audit_off",
        mode=str(settings.get("auditMode")) if audited and settings.get("auditMode") else None,
        findings=tuple(findings),
        resolved={package: tuple(sorted(versions)) for package, versions in resolved.items()},
        packages_folder=folders[0] if folders else None,
    )


def packages_folders(found: Restore | None) -> list[Path]:
    folders = [found.packages_folder] if found is not None and found.packages_folder else []
    if os.environ.get("NUGET_PACKAGES"):
        folders.append(os.environ["NUGET_PACKAGES"])
    folders.append(os.path.join(os.path.expanduser("~"), ".nuget", "packages"))
    return [Path(folder) for folder in folders]


def nuspec_licence(data: bytes | None) -> Licence | None:
    """(license_kind, license) a `.nuspec` declares, None when it can't be parsed."""
    root = _parse(data)
    if root is None:
        return None
    url = None
    for element in root.iter():
        tag = _tag(element).lower()
        text = (element.text or "").strip()
        if tag == "license" and text:
            kind = (element.attrib.get("type") or "").strip().lower()
            if kind in ("expression", "file"):
                return kind, text
        elif tag == "licenseurl" and text:
            url = text
    return ("url", url) if url else ("none", None)


def licence(found: Restore | None, package: str, version: str) -> Licence | None:
    """The licence of `package` at `version` (or, for a range, at the version
    the restore resolved), from its `.nuspec` in the first packages folder
    holding it."""
    lower = package.lower()
    versions = [version.lower()] if version else []
    if found is not None:
        versions += [v for v in found.resolved.get(lower, ()) if v not in versions]
    for folder in packages_folders(found):
        for each in versions:
            path = folder / lower / each / f"{lower}.nuspec"
            try:
                if path.is_file() and path.stat().st_size <= _NUSPEC_MAX_BYTES:
                    return nuspec_licence(path.read_bytes())
            except OSError:
                continue
    return None


ECOSYSTEM = Ecosystem(
    name="nuget", is_manifest=is_manifest, is_input=is_input, read=read, informed=informed,
    is_restore_output=is_restore_output, restore_output=restore_output, restore_output_name=RESTORE_OUTPUT,
    restore=restore, licence=licence,
)
