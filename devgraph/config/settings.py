"""Security-first default settings.

Every default here is deliberately the safe/off value per the Design Brief
(Principle 2 — local-first, no cloud dependencies, no telemetry by default).
Nothing in this module should silently enable outbound network calls.
"""

import logging
import os
from functools import lru_cache
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)


def devgraph_home() -> Path:
    """Directory holding DevGraph's per-user state (registry, logs, .env).

    Follows an exported DEVGRAPH_REGISTRY_DB_PATH so the home moves with the
    registry; otherwise ~/.devgraph. ``~`` is expanded the same way as for the
    registry_db_path setting. A value that is still relative after expansion
    is ignored, since its parent would be the working directory.
    """
    registry = os.environ.get("DEVGRAPH_REGISTRY_DB_PATH")
    if registry:
        path = Path(registry).expanduser()
        if path.is_absolute():
            return path.parent
        logger.warning(
            "Ignoring relative DEVGRAPH_REGISTRY_DB_PATH %r when locating the settings home; using ~/.devgraph",
            registry,
        )
    return Path.home() / ".devgraph"


def env_files() -> tuple[Path, ...]:
    """The .env files Settings reads, lowest precedence first.

    Only fixed locations are used, never the working directory: the DevGraph
    checkout root (when running from a source checkout) and the DevGraph
    home, which wins over the checkout. Exported environment variables win
    over both.
    """
    files: list[Path] = []
    checkout_root = Path(__file__).resolve().parents[2]
    if (checkout_root / "pyproject.toml").is_file():
        files.append(checkout_root / ".env")
    files.append(devgraph_home() / ".env")
    return tuple(files)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="DEVGRAPH_", extra="ignore")

    def __init__(self, **values) -> None:
        values.setdefault("_env_file", env_files())
        super().__init__(**values)

    neo4j_uri: str = "bolt://127.0.0.1:7687"
    neo4j_user: str = "neo4j"
    neo4j_password: str = "devgraph-local-dev"
    # Neo4j's data directory as this process can see it (a read-only mount
    # of the data volume, or the volume's host path). Optional: without it
    # the dashboard reports store size as unavailable.
    neo4j_data_dir: Path | None = None

    telemetry_enabled: bool = False
    allow_cross_repo: bool = False
    cloud_sync: bool = False
    enable_run_cypher: bool = False
    git_recency_track_author: bool = False
    # tf.exe for TFVC workspaces; unset: `tf` on PATH, else the newest Visual
    # Studio install that has it (vswhere).
    tf_path: Path | None = None
    # Versions of one file `tf view` reads, newest first, to rebuild its
    # Function/Class recency in a TFVC workspace (one server request each).
    tfvc_blame_max_versions: int = 20

    mentions_ambiguous_mode: str = "all"
    # Resolved per instance, not at import, so a later HOME change is honoured.
    registry_db_path: Path = Field(default_factory=lambda: Path.home() / ".devgraph" / "registry.sqlite3")

    @field_validator("registry_db_path")
    @classmethod
    def _expand_registry_home(cls, value: Path) -> Path:
        """Expand ``~``; a value still relative after that falls back to the default, as in `devgraph_home`."""
        path = value.expanduser()
        if path.is_absolute():
            return path
        logger.warning(
            "Ignoring relative DEVGRAPH_REGISTRY_DB_PATH %r; using ~/.devgraph/registry.sqlite3", str(value)
        )
        return Path.home() / ".devgraph" / "registry.sqlite3"

    watch_debounce_ms: int = 500
    # The longest a batch of file or git events waits while events keep
    # arriving within the debounce of each other (a log or build output
    # written every few hundred milliseconds): it is flushed at least this often.
    watch_max_wait_ms: int = 5000
    # Files larger than this many bytes are not extracted (a minified bundle
    # or a generated module would otherwise become tens of thousands of nodes).
    max_file_bytes: int = 1024 * 1024
    health_check_interval_s: int = 30

    log_file: Path | None = None

    dashboard_enabled: bool = True
    dashboard_host: str = "127.0.0.1"
    dashboard_port: int = 8765

    @field_validator("neo4j_data_dir", mode="before")
    @classmethod
    def _blank_data_dir_is_unset(cls, value: object) -> object:
        # Path("") is the current directory, which would read as an
        # "unreadable" data dir rather than an unset one.
        if isinstance(value, str) and not value.strip():
            return None
        return value


# The agent's log file (`Settings.log_file`) rolls over at this size, keeping
# this many older files beside it (`devgraph.log.1` the newest of them), so a
# long-running agent can't fill the disk; `devgraph logs` reads across them.
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 3


@lru_cache
def get_settings() -> Settings:
    s = Settings()
    if s.log_file is None:
        s.log_file = Path.home() / ".devgraph" / "devgraph.log"
    return s
