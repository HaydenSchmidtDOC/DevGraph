"""Whether the user approved a repository's script (`devgraph config scripts trust`).

A script a schema or tools file names (a `custom` provider, a script tool) runs
only when its bytes hash to the sha256 the user approved for that repository
and path, recorded in the registry (`script_trust` table), never in the
repository. A changed script is untrusted again until re-approved, so
`devgraph add <cloned-repo>` never runs code that shipped with it. Reads the
registry read-only and fails closed, like `project_trust`.
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)


def script_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def trust_command(repo_id: str | None) -> str:
    return f"devgraph config scripts trust {repo_id}" if repo_id else "devgraph config scripts trust"


def untrusted_reason(rel_path: str, state: str, repo_id: str | None = None) -> str:
    command = trust_command(repo_id)
    if state == "changed":
        return f"script {rel_path} changed since it was trusted; review it and run `{command}`"
    if state == "error":
        return f"the trust state of script {rel_path} could not be read; not run"
    return f"script {rel_path} is not trusted; review it and run `{command}`"


def script_trust_state(repo_root: Path | str, rel_path: str, data: bytes) -> str:
    """"trusted", "untrusted", "changed" or "error" for `data` (the script's bytes as read)."""
    from devgraph.config.settings import get_settings

    try:
        target = Path(repo_root).expanduser().resolve()
        db = get_settings().registry_db_path
        if not db.exists():
            return "untrusted"
        if db.resolve().is_relative_to(target):
            logger.warning("the registry %s lies inside repository %s; not running its scripts", db, target)
            return "error"
        conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=0.5)
        try:
            repos = conn.execute("SELECT repo_id, path FROM repos").fetchall()
            repo_id = next(
                (rid for rid, path in repos if isinstance(path, str) and Path(path).is_absolute()
                 and Path(path).resolve() == target),
                None,
            )
            if repo_id is None:
                return "untrusted"
            row = conn.execute(
                "SELECT sha256 FROM script_trust WHERE repo_id = ? AND path = ?", (repo_id, rel_path)
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.OperationalError:
        return "untrusted"  # a registry from before scripts: no table, nothing approved
    except (sqlite3.Error, OSError, ValueError) as exc:
        logger.debug("script trust unreadable (%s); not running scripts", exc)
        return "error"
    if row is None or not row[0]:
        return "untrusted"
    return "trusted" if row[0] == script_sha256(data) else "changed"


@dataclass(frozen=True)
class ScriptStatus:
    """One script the schema or tools file names, as `config scripts`, `validate` and `doctor` show it."""

    path: str
    used_by: tuple[str, ...]
    state: str  # "trusted", "untrusted", "changed", "rejected", "missing" or "error"
    sha256: str | None = None
    detail: str = ""
    source: str | None = None


def declared_scripts(repo_root: Path | str) -> dict[str, list[str]]:
    """Repo-relative script path -> what names it (`node type X`, `relationship Y`, `tool z`).

    An invalid schema or tools file names nothing here (validate reports it)."""
    from devgraph.config.project_schema import ProjectSchemaError, resolve_effective_schema
    from devgraph.config.project_switch import project_config_enabled
    from devgraph.config.project_tools import ProjectToolsError, load_project_tools
    from devgraph.indexer.providers.custom import custom_jobs

    root = Path(repo_root)
    found: dict[str, list[str]] = {}
    try:
        for job in custom_jobs(resolve_effective_schema(root)):
            what = "relationship" if job.kind == "relationships" else "node type"
            found.setdefault(job.script, []).append(f"{what} {job.target}")
    except ProjectSchemaError:
        pass
    try:
        tools = load_project_tools(root) if project_config_enabled(root) else None
    except ProjectToolsError:
        tools = None
    for tool in tools.tools if tools else ():
        if tool.script:
            found.setdefault(tool.script, []).append(f"tool {tool.name}")
    return found


def script_statuses(repo_root: Path | str) -> list[ScriptStatus]:
    """Each declared script read, scanned and trust-checked, by path."""
    from devgraph.paths import is_within, read_bounded
    from devgraph.sandbox.scan import scan_script

    root = Path(repo_root)
    statuses: list[ScriptStatus] = []
    for rel_path, used_by in sorted(declared_scripts(root).items()):
        users = tuple(dict.fromkeys(used_by))
        path = root / rel_path
        try:
            if not is_within(path.resolve(), root.resolve()) or not path.is_file():
                statuses.append(ScriptStatus(rel_path, users, "missing", detail="missing or outside the repository"))
                continue
            data = read_bounded(path)
            source = data.decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            statuses.append(ScriptStatus(rel_path, users, "error", detail=f"cannot be read: {exc}"))
            continue
        digest = script_sha256(data)
        problems = scan_script(source)
        if problems:
            statuses.append(ScriptStatus(rel_path, users, "rejected", digest, "; ".join(problems), source))
            continue
        statuses.append(ScriptStatus(rel_path, users, script_trust_state(root, rel_path, data), digest, source=source))
    return statuses
