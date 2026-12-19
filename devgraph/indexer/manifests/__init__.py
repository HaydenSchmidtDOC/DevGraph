"""Package dependencies read from package manifests, one ecosystem at a time.

A repository turns an ecosystem on with one schema relationship
(devgraph/config/project_schema.py `MANIFEST_RELATIONSHIP`):

    - {type: DEPENDS_ON, provider: manifest, from: Module, to: Package, manifest: {ecosystem: nuget}}

Each manifest file (a NuGet project file, `packages.config`) is then a
`Module` named by its path, which `DEPENDS_ON` one built-in `Package` node per
package and version it references. A Package is a shared node (graph/schema.py
`CLAIMED_LABELS`): every manifest declaring it claims it, so it goes with its
last manifest. It is named as a package URL, lower case,
`pkg:<ecosystem>/<id>@<version>` (`pkg:<ecosystem>/<id>` when no version can
be read), and carries `ecosystem`, `package` (the id as the manifest writes
it) and `version`. Each edge carries `declared` (the version text the
manifest, or the central file standing in for it, wrote) and
`version_source`: `declared`, `central` or `lockfile` (the resolved version
a lockfile records, which the Package is then named by).

A manifest's versions can depend on other files (a central version file, a
lockfile): an ecosystem names them (`inputs`), and a change to one re-reads
the manifests it informs (`informed`). The shape is the same for every
ecosystem; only the reading differs (`nuget`).

Two options on the relationship's `manifest` block read what a package
restore left on disk (`Restore`), never calling a service:

- `advisories: true`: each security advisory the restore reported is an
  `Advisory` node (shared like a Package, named by its id, with `severity`
  and `url`), and the Package it was reported against is AFFECTED_BY it. A
  package the project only depends on transitively is then a Package of its
  own, which the Module DEPENDS_ON with `transitive: true` and
  `version_source: restore`. The Module records `audit` (`AUDIT_STATES`):
  only `audited` means the restore checked its packages; a project never
  restored is `not_restored`, never clean.
- `licences: true`: each Package carries `license_kind` (`LICENCE_KINDS`)
  and `license` (the expression, file name or URL) from the restored
  package's own metadata, when the package is in the restore's packages folder.
"""

from __future__ import annotations

import posixpath
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

from devgraph.paths import is_within

#: The `version_source` of a dependency edge.
VERSION_SOURCES: tuple[str, ...] = ("declared", "central", "lockfile", "restore")

#: A manifest Module's `audit` under the `advisories` option: its restore
#: checked its packages (`audited`), ran with auditing off (`audit_off`), or
#: left no output to read (`not_restored`); or the manifest kind leaves no
#: restore output DevGraph reads (`unsupported`).
AUDIT_STATES: tuple[str, ...] = ("audited", "audit_off", "not_restored", "unsupported")

#: A Package's `license_kind` under the `licences` option.
LICENCE_KINDS: tuple[str, ...] = ("expression", "file", "url", "none")

#: The largest restore output read (a large solution's is megabytes).
RESTORE_MAX_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True)
class Options:
    """What a manifest relationship reads beyond the manifests themselves."""

    advisories: bool = False
    licences: bool = False

    @property
    def reads_restore(self) -> bool:
        return self.advisories or self.licences


#: Ecosystem -> its options; what a repository's schema turns on.
Enabled = Mapping[str, Options]
NONE_ENABLED: Enabled = MappingProxyType({})


@dataclass(frozen=True)
class Advisory:
    """A security advisory: its id (a GHSA id, or the URL when it has none)."""

    id: str
    severity: str
    url: str


@dataclass(frozen=True)
class Finding:
    """An advisory a restore reported against one package version."""

    package: str
    version: str
    advisory: Advisory


@dataclass(frozen=True)
class Restore:
    """What a project's package restore left on disk."""

    state: str
    #: The restore's audit mode (`direct`, `all`), when it audited.
    mode: str | None = None
    findings: tuple[Finding, ...] = ()
    #: Lower-case package id -> the versions the restore resolved for it.
    resolved: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    #: The packages folder the restore used.
    packages_folder: str | None = None


@dataclass(frozen=True)
class Dependency:
    """One package a manifest depends on, at one version."""

    package: str
    version: str
    declared: str | None
    version_source: str


def package_name(ecosystem: str, package: str, version: str) -> str:
    """A Package node's name: its package URL, lower case."""
    base = f"pkg:{ecosystem}/{package}".lower()
    return f"{base}@{version.lower()}" if version else base


#: (license_kind, license) of a package version, or None when its metadata isn't at hand.
Licence = tuple[str, str | None]


def manifest_nodes(
    repo_id: str, rel_path: str, ecosystem: str, dependencies: list[Dependency],
    options: Options = Options(), restore: Restore | None = None,
    licence: Callable[[str, str], Licence | None] | None = None,
) -> tuple[list[dict], list[dict]]:
    """The nodes and edges a manifest's `replace_file_nodes` writes: its
    Module, a Package per distinct package and version (claimed through
    `source`), and the Module's DEPENDS_ON edge to each, the first of a
    repeated package and version kept. Under `options`, the advisories and
    licences of its `restore` (None: the manifest kind leaves none), a
    package version's licence looked up by `licence(package, version)`."""
    module = {"source_file": rel_path, "ecosystem": ecosystem, "audit": None, "audit_mode": None}
    if options.advisories:
        module["audit"] = restore.state if restore is not None else "unsupported"
        module["audit_mode"] = restore.mode if restore is not None else None
    nodes = [{"label": "Module", "repo_id": repo_id, "name": rel_path, "properties": module}]
    rels = []
    packages: dict[str, dict] = {}

    def depend(package: str, version: str, properties: dict) -> str:
        name = package_name(ecosystem, package, version)
        if name in packages:
            return name
        node = {"source": rel_path, "ecosystem": ecosystem, "package": package, "version": version}
        if options.licences and licence is not None:
            found = licence(package, version)
            if found is not None:
                node["license_kind"], node["license"] = found
        packages[name] = node
        nodes.append({"label": "Package", "repo_id": repo_id, "name": name, "properties": node})
        rels.append({
            "from_label": "Module", "from_name": rel_path, "rel_type": "DEPENDS_ON",
            "to_label": "Package", "to_name": name, "repo_id": repo_id,
            "properties": properties, "origin": rel_path,
        })
        return name

    direct: dict[str, list[str]] = {}
    for dep in dependencies:
        properties = {"version_source": dep.version_source}
        if dep.declared is not None:
            properties["declared"] = dep.declared
        direct.setdefault(dep.package.lower(), []).append(depend(dep.package, dep.version, properties))
    if options.advisories and restore is not None:
        advisories: set[str] = set()
        affected: set[tuple[str, str]] = set()
        for finding in restore.findings:
            names = direct.get(finding.package.lower())
            if names:
                # Reported against a package the manifest declares: its Package
                # of the reported version, or every one when none is (a range).
                exact = [n for n in names if packages[n]["version"].lower() == finding.version.lower()]
                targets = exact or names
            else:
                targets = [depend(finding.package, finding.version, {"version_source": "restore", "transitive": True})]
            advisory = finding.advisory
            if advisory.id not in advisories:
                advisories.add(advisory.id)
                nodes.append({
                    "label": "Advisory", "repo_id": repo_id, "name": advisory.id,
                    "properties": {"source": rel_path, "ecosystem": ecosystem,
                                   "severity": advisory.severity, "url": advisory.url},
                })
            for target in targets:
                if (target, advisory.id) not in affected:
                    affected.add((target, advisory.id))
                    rels.append({
                        "from_label": "Package", "from_name": target, "rel_type": "AFFECTED_BY",
                        "to_label": "Advisory", "to_name": advisory.id, "repo_id": repo_id,
                        "properties": {}, "origin": rel_path,
                    })
    return nodes, rels


class RepoFiles:
    """Reads a repository's files for a manifest reader: by repo-relative
    POSIX path, only a regular file inside the repository (a link out of it
    is absent) and no larger than `max_bytes`, each once per instance."""

    def __init__(self, repo_root: Path, max_bytes: int) -> None:
        self.root = Path(repo_root).resolve()
        self.max_bytes = max_bytes
        self._read: dict[str, bytes | None] = {}

    def read(self, rel: str, max_bytes: int | None = None) -> bytes | None:
        if rel not in self._read:
            self._read[rel] = self._load(rel, self.max_bytes if max_bytes is None else max_bytes)
        return self._read[rel]

    def exists(self, rel: str) -> bool:
        return self.read(rel) is not None

    def _load(self, rel: str, max_bytes: int) -> bytes | None:
        try:
            path = (self.root / rel).resolve()
            if not is_within(path, self.root) or not path.is_file() or path.stat().st_size > max_bytes:
                return None
            return path.read_bytes()
        except OSError:
            return None

    def nearest(self, folder: str, name: str) -> str | None:
        """The repo-relative path of the file `name` in `folder` or the
        nearest folder above it, up to the root, or None."""
        while True:
            rel = posixpath.join(folder, name) if folder else name
            if self.exists(rel):
                return rel
            if not folder:
                return None
            folder = posixpath.dirname(folder)


@dataclass(frozen=True)
class Ecosystem:
    """How one ecosystem's manifests are found and read."""

    name: str
    #: Whether a file name (its last path part) is a manifest: a Module of its own.
    is_manifest: Callable[[str], bool]
    #: Whether a file name is an input that informs other manifests' versions.
    is_input: Callable[[str], bool]
    #: The dependencies of the manifest at a repo-relative path, or None when it can't be read.
    read: Callable[[RepoFiles, str], list[Dependency] | None]
    #: Given an input's repo-relative path and the candidate manifest paths,
    #: the ones whose dependencies it can change.
    informed: Callable[[str, list[str]], set[str]]
    #: Whether a repo-relative path is a restore's output (read under the
    #: `advisories` and `licences` options); it informs its manifests as an input does.
    is_restore_output: Callable[[str], bool]
    #: The repo-relative path of a manifest's restore output, None when its kind leaves none.
    restore_output: Callable[[str], str | None]
    #: The file name of a restore output.
    restore_output_name: str
    #: What the restore of the manifest at a repo-relative path left, None
    #: when the manifest kind leaves no output DevGraph reads.
    restore: Callable[[RepoFiles, str], Restore | None]
    #: (license_kind, license) of a package version from the packages folder
    #: a restore used, None when its metadata isn't there.
    licence: Callable[[Restore | None, str, str], Licence | None]


def _ecosystems() -> dict[str, Ecosystem]:
    from devgraph.indexer.manifests import nuget

    return {nuget.ECOSYSTEM.name: nuget.ECOSYSTEM}


ECOSYSTEMS: dict[str, Ecosystem] = _ecosystems()


def enabled_by(effective) -> Enabled:
    """The ecosystems an effective schema turns on, with their options (a
    `provider: manifest` relationship); none for no schema or `extends: none`."""
    if effective is None or effective.extends == "none":
        return NONE_ENABLED
    return {
        r.manifest.ecosystem: Options(advisories=r.manifest.advisories, licences=r.manifest.licences)
        for r in effective.relationships if r.manifest is not None
    }


def describe(enabled: Enabled) -> str:
    """`nuget (advisories, licences)`, for doctor and config validate; `off` for none."""
    parts = []
    for ecosystem in sorted(enabled):
        options = [name for name, on in (("advisories", enabled[ecosystem].advisories),
                                         ("licences", enabled[ecosystem].licences)) if on]
        parts.append(f"{ecosystem} ({', '.join(options)})" if options else ecosystem)
    return ", ".join(parts) or "off"


def manifest_ecosystem(name: str, enabled: Enabled) -> str | None:
    """The enabled ecosystem whose manifest a file named `name` is, or None."""
    return next((e for e in sorted(enabled) if e in ECOSYSTEMS and ECOSYSTEMS[e].is_manifest(name)), None)


def _is_input(spec: Ecosystem, rel: str, options: Options) -> bool:
    return spec.is_input(posixpath.basename(rel)) or (options.reads_restore and spec.is_restore_output(rel))


def is_manifest_input(rel: str, enabled: Enabled) -> bool:
    """Whether the file at the repo-relative `rel` informs an enabled
    ecosystem's manifests: one of its inputs, or a restore's output when the
    ecosystem's options read it."""
    return any(_is_input(ECOSYSTEMS[e], rel, options) for e, options in enabled.items() if e in ECOSYSTEMS)


def is_restore_output(rel: str) -> bool:
    """Whether the repo-relative `rel` is any ecosystem's restore output,
    whatever a schema turns on: the watcher and the walk, which ignore the
    build output folders it is written to, let it through for this."""
    return any(spec.is_restore_output(rel) for spec in ECOSYSTEMS.values())


def is_restore_folder(rel: str) -> bool:
    """Whether the repo-relative folder `rel` is one a restore writes its
    output to (`obj/` beside a NuGet project): the watcher watches it,
    though not the build output below it, so a restore is seen."""
    return any(spec.is_restore_output(f"{rel}/{spec.restore_output_name}") for spec in ECOSYSTEMS.values())


def informed_manifests(rels: list[str], manifests: dict[str, str], enabled: Enabled) -> set[str]:
    """The manifests (path -> ecosystem) that the inputs among `rels` (changed
    or deleted repo-relative paths) inform."""
    found: set[str] = set()
    for ecosystem in sorted(enabled):
        spec = ECOSYSTEMS.get(ecosystem)
        if spec is None:
            continue
        candidates = sorted(path for path, each in manifests.items() if each == ecosystem)
        for rel in rels:
            if _is_input(spec, rel, enabled[ecosystem]):
                found |= spec.informed(rel, candidates)
    return found
