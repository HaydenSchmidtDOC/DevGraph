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
"""

from __future__ import annotations

import posixpath
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from devgraph.paths import is_within

#: The `version_source` of a dependency edge.
VERSION_SOURCES: tuple[str, ...] = ("declared", "central", "lockfile")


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


def manifest_nodes(
    repo_id: str, rel_path: str, ecosystem: str, dependencies: list[Dependency]
) -> tuple[list[dict], list[dict]]:
    """The nodes and edges a manifest's `replace_file_nodes` writes: its
    Module, a Package per distinct package and version (claimed through
    `source`), and the Module's DEPENDS_ON edge to each, the first of a
    repeated package and version kept."""
    nodes = [{
        "label": "Module", "repo_id": repo_id, "name": rel_path,
        "properties": {"source_file": rel_path, "ecosystem": ecosystem},
    }]
    rels = []
    seen: set[str] = set()
    for dep in dependencies:
        name = package_name(ecosystem, dep.package, dep.version)
        if name in seen:
            continue
        seen.add(name)
        nodes.append({
            "label": "Package", "repo_id": repo_id, "name": name,
            "properties": {"source": rel_path, "ecosystem": ecosystem, "package": dep.package, "version": dep.version},
        })
        properties = {"version_source": dep.version_source}
        if dep.declared is not None:
            properties["declared"] = dep.declared
        rels.append({
            "from_label": "Module", "from_name": rel_path, "rel_type": "DEPENDS_ON",
            "to_label": "Package", "to_name": name, "repo_id": repo_id,
            "properties": properties, "origin": rel_path,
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

    def read(self, rel: str) -> bytes | None:
        if rel not in self._read:
            self._read[rel] = self._load(rel)
        return self._read[rel]

    def exists(self, rel: str) -> bool:
        return self.read(rel) is not None

    def _load(self, rel: str) -> bytes | None:
        try:
            path = (self.root / rel).resolve()
            if not is_within(path, self.root) or not path.is_file() or path.stat().st_size > self.max_bytes:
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


def _ecosystems() -> dict[str, Ecosystem]:
    from devgraph.indexer.manifests import nuget

    return {nuget.ECOSYSTEM.name: nuget.ECOSYSTEM}


ECOSYSTEMS: dict[str, Ecosystem] = _ecosystems()


def manifest_ecosystem(name: str, enabled: frozenset[str]) -> str | None:
    """The enabled ecosystem whose manifest a file named `name` is, or None."""
    return next((e for e in sorted(enabled) if e in ECOSYSTEMS and ECOSYSTEMS[e].is_manifest(name)), None)


def is_manifest_input(name: str, enabled: frozenset[str]) -> bool:
    """Whether a file named `name` informs an enabled ecosystem's manifests."""
    return any(ECOSYSTEMS[e].is_input(name) for e in enabled if e in ECOSYSTEMS)


def informed_manifests(rels: list[str], manifests: dict[str, str], enabled: frozenset[str]) -> set[str]:
    """The manifests (path -> ecosystem) that the inputs among `rels` (changed
    or deleted repo-relative paths) inform."""
    found: set[str] = set()
    for ecosystem in sorted(enabled):
        spec = ECOSYSTEMS.get(ecosystem)
        if spec is None:
            continue
        candidates = sorted(path for path, each in manifests.items() if each == ecosystem)
        for rel in rels:
            if spec.is_input(posixpath.basename(rel)):
                found |= spec.informed(rel, candidates)
    return found
