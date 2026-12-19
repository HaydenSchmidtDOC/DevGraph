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
"""

from __future__ import annotations

import json
import posixpath
import re
import xml.etree.ElementTree as ET

from devgraph.indexer.manifests import Dependency, Ecosystem, RepoFiles

PROJECT_SUFFIXES = (".csproj", ".fsproj", ".vbproj")
PACKAGES_CONFIG = "packages.config"
CENTRAL_FILE = "Directory.Packages.props"
BUILD_PROPS = "Directory.Build.props"
LOCKFILE = "packages.lock.json"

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


def informed(rel: str, manifests: list[str]) -> set[str]:
    """The manifests an input at `rel` informs: a lockfile its folder's
    project files; a Directory.*.props every project file at or below its folder."""
    folder = posixpath.dirname(rel)
    projects = [path for path in manifests if path.lower().endswith(PROJECT_SUFFIXES)]
    if posixpath.basename(rel).lower().endswith(".lock.json"):
        return {path for path in projects if posixpath.dirname(path) == folder}
    prefix = folder + "/" if folder else ""
    return {path for path in projects if path.startswith(prefix)}


ECOSYSTEM = Ecosystem(name="nuget", is_manifest=is_manifest, is_input=is_input, read=read, informed=informed)
