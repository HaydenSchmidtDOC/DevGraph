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
