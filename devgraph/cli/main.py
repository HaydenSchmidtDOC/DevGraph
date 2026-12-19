"""DevGraph CLI: register repositories, manage watch settings, check status."""

import contextlib
import importlib.metadata
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import click
import typer
from rich.console import Console
from rich.table import Table
from typer.core import TyperGroup

from devgraph.agent import lifecycle
from devgraph.cli._env import resolve_podman, resolve_repo_root, resolve_venv_python
from devgraph.cli.exporters import export_cypher, export_dot, export_json
from devgraph.cli.markup import escape
from devgraph.config import get_settings
from devgraph.config.edits import GLOBAL_TOOLS_NOTE as _GLOBAL_TOOLS_NOTE
from devgraph.config.edits import SCHEMA_SECTIONS as _SCHEMA_SECTIONS
from devgraph.config.edits import project_config_notes as _project_config_notes
from devgraph.config.edits import removed_types as _removed_types  # noqa: F401  (kept importable from here)
from devgraph.config.schema_findings import project_schema_findings as _project_schema_findings
from devgraph.dashboard import queries as dashboard_queries
from devgraph.dashboard.url import dashboard_url, probe_dashboard
from devgraph.graph.engine import (
    GraphEngine,
    foreign_graph_data,
    provision_repository_schema,
    taken_by_another_repository,
)
from devgraph.indexer.dispatch import full_scan, full_scan_elsewhere
from devgraph.indexer.docs.extractor import index_file as index_doc_file
from devgraph.source_control import sync_history
from devgraph.indexer.walk import TOO_LARGE, RepoRootUnavailable, check_repo_root, repo_root_problem
from devgraph.paths import is_within, is_within_directory, read_bounded, same_directory
from devgraph.registry.store import RepoRegistry

app = typer.Typer(help="DevGraph: local-first developer knowledge graph")

# Arguments for launching the MCP server with the venv python. -P keeps the
# working directory off sys.path, so a `devgraph/` directory in the repo the
# client starts in cannot shadow the installed package.
MCP_SERVER_ARGS = ("-P", "-m", "devgraph.mcp.server")
tray_app = typer.Typer(help="Manage the DevGraph tray app (live watcher + incremental indexer) as a background process.")
app.add_typer(tray_app, name="tray")
console = Console(emoji=False)


@app.callback()
def _cli() -> None:
    # A command reports a Neo4j failure as one line; each retry before it is detail.
    from devgraph.graph import engine as engine_module

    engine_module.RETRY_LOG_LEVEL = logging.INFO


def _get_registry() -> RepoRegistry:
    """Get or create the registry from configured path."""
    settings = get_settings()
    return RepoRegistry(settings.registry_db_path)


def _is_login_refusal(exc: Exception) -> bool:
    """Neo4j answered and refused the login: a wrong password, too many failed
    attempts, expired credentials (any `Neo.ClientError.Security.*`)."""
    from neo4j.exceptions import AuthError

    code = getattr(exc, "code", None)
    return isinstance(exc, AuthError) or (isinstance(code, str) and code.startswith("Neo.ClientError.Security."))


def _neo4j_problem(exc: Exception, settings) -> str:
    """One line for a failed Neo4j call, naming the setting to check and the file it lives in."""
    from neo4j.exceptions import AuthError, ServiceUnavailable

    from devgraph.config.settings import devgraph_home

    env_file = devgraph_home() / ".env"
    if isinstance(exc, AuthError):
        return (
            f"Neo4j at {settings.neo4j_uri} refused the username or password; check "
            f"DEVGRAPH_NEO4J_USER and DEVGRAPH_NEO4J_PASSWORD in {env_file} (or the environment)"
        )
    if _is_login_refusal(exc):
        # Too many failed logins, expired credentials and the like
        reason = " ".join(str(getattr(exc, "message", None) or exc).split())
        return (
            f"Neo4j at {settings.neo4j_uri} refused the login ({reason}); check "
            f"DEVGRAPH_NEO4J_USER and DEVGRAPH_NEO4J_PASSWORD in {env_file} (or the environment)"
        )
    if isinstance(exc, ServiceUnavailable):
        return (
            f"nothing answers at {settings.neo4j_uri}; start Neo4j, or set DEVGRAPH_NEO4J_URI in {env_file} "
            "(or the environment)"
        )
    return " ".join(str(exc).split())


@app.command()
@app.command(name="register")
def add(
    path: str = typer.Argument(
        ".", help="Path to a git repository or a folder in a TFVC workspace (defaults to the current directory)."
    ),
    full: bool = typer.Option(
        False, "--full",
        help="Also run incremental history indexing after the file scan. Git: local-only, no network. TFVC: "
        "tf.exe reads the changesets from the TFS/Azure DevOps server, with your cached credentials.",
    ),
) -> None:
    """Register a repository and run its initial full scan.

    A TFVC workspace's history lives on its server: indexing it (here with
    --full, by the agent, `rescan` and `index-history`) runs tf.exe, which
    contacts that server. Git history is read from the local .git only.

    No-op (with a status message) if this path is already registered.

    Args:
        path: Absolute or relative path to a git repository or TFVC workspace folder.
    """
    try:
        registry = _get_registry()
        try:
            resolved = Path(path).resolve()
            existing = next((r for r in registry.list_repos() if r.path == resolved), None)
            if existing is not None:
                console.print(f"[green][OK][/green] Already registered: {escape(existing.repo_id)} at {escape(str(existing.path))}")
                return
            settings = get_settings()
            engine = GraphEngine(settings.neo4j_uri, settings.neo4j_user, settings.neo4j_password)
            try:
                held: list[str] = []
                record = registry.add_repo(path, is_taken=taken_by_another_repository(engine, resolved, held))
                console.print(
                    f"[green][OK][/green] Registered: {escape(record.repo_id)} at {escape(str(record.path))}"
                )
                if held:
                    console.print(
                        f"[yellow]The graph already holds another repository's data under "
                        f"{escape(', '.join(held))}[/yellow], so this one is {escape(record.repo_id)}. That data is "
                        "left in place: if no other DevGraph install on this Neo4j uses it, 'devgraph prune' deletes it.",
                        soft_wrap=True,
                    )

                try:
                    # Registration counts an id it couldn't check (Neo4j slow
                    # or down) as free: never scan into another repository's data.
                    problem = foreign_graph_data(engine, record.repo_id, record.path)
                    if problem:
                        console.print(f"[red][X] Error:[/red] {escape(problem)}", soft_wrap=True)
                        raise typer.Exit(code=1)
                    provision_repository_schema(engine, record.path)
                    engine.upsert_repository(record.repo_id, record.repo_id, str(record.path))
                    started = datetime.now(timezone.utc)
                    skipped: dict[str, str] = {}
                    count = full_scan(
                        engine, record.repo_id, record.path, docs_path=record.docs_path,
                        mentions_enabled=record.mentions_enabled, skipped=skipped,
                    )
                    registry.mark_indexed(record.repo_id, at=started)
                    console.print(f"[green][OK][/green] Indexed {count} file(s)")
                    _print_skipped(skipped)

                    if full:
                        try:
                            result = sync_history(engine, registry, record.repo_id)
                            console.print(f"[green][OK][/green] Indexed {result['commits_indexed']} commit(s)")
                        except Exception as e:
                            console.print(
                                f"[yellow]Full scan complete but history indexing failed:[/yellow] {escape(str(e))}\n"
                                f"  Run 'devgraph index-history {escape(record.repo_id)}' to retry."
                            )
                except typer.Exit:
                    raise
                except Exception as e:
                    # Registration already succeeded (SQLite committed above) — an
                    # indexing failure (e.g. Neo4j unreachable) shouldn't undo that.
                    # `devgraph rescan <repo_id>` retries the scan once Neo4j is up.
                    console.print(
                        f"[yellow]Registered but initial scan failed:[/yellow] {escape(_neo4j_problem(e, settings))}\n"
                        f"  Fix that, then run 'devgraph rescan {escape(record.repo_id)}' to index it.",
                        soft_wrap=True,
                    )
                    raise typer.Exit(code=1)
            finally:
                engine.close()
        finally:
            registry.close()
    except typer.Exit:
        raise
    except ValueError as e:
        console.print(f"[red][X] Error:[/red] {escape(str(e))}")
        raise typer.Exit(code=1)
    except Exception as e:
        console.print(f"[red][X] Unexpected error:[/red] {escape(str(e))}")
        raise typer.Exit(code=1)


def _refuse_foreign_graph_data(engine: GraphEngine, repo: Any) -> None:
    """Exit 1 before the first write to a never-indexed repository whose id
    holds another repository's graph data (`foreign_graph_data`): it was
    registered while that couldn't be checked, and is never merged into it."""
    problem = None if repo.last_indexed else foreign_graph_data(engine, repo.repo_id, repo.path)
    if problem:
        console.print(f"[red][X] Error:[/red] {escape(problem)}", soft_wrap=True)
        raise typer.Exit(code=1)


#: How many skipped files `_print_skipped` names before summarising the rest.
_SKIPPED_SHOWN = 20


def _print_skipped(skipped: dict[str, str]) -> None:
    """The files a scan left out (too large, binary, minified or generated),
    each with why. Files a .gitignore ignores are not walked, so not listed."""
    if not skipped:
        return
    console.print(f"[yellow]Skipped {len(skipped)} file(s)[/yellow] (not indexed):")
    for rel in sorted(skipped)[:_SKIPPED_SHOWN]:
        console.print(f"  {escape(rel)} ({escape(skipped[rel])})", soft_wrap=True)
    if len(skipped) > _SKIPPED_SHOWN:
        console.print(f"  … and {escape(str(len(skipped) - _SKIPPED_SHOWN))} more")
    if TOO_LARGE in skipped.values():
        console.print("  Set DEVGRAPH_MAX_FILE_BYTES to index larger files.")


@app.command()
def remove(
    repo_id: str,
    keep_graph: bool = typer.Option(
        False, "--keep-graph",
        help="Only unregister: leave the repository's graph data in Neo4j (for when Neo4j is down).",
    ),
) -> None:
    """Unregister a repository and delete its graph data.

    Args:
        repo_id: The repository ID (shown by 'devgraph list').
    """
    try:
        registry = _get_registry()
        try:
            if registry.get(repo_id) is None:
                raise ValueError(f"no such repo_id: {repo_id}")

            if keep_graph:
                registry.remove_repo(repo_id)
                console.print(
                    f"[green][OK][/green] Removed: {escape(repo_id)} (registry entry; graph data kept). "
                    "Run 'devgraph prune' once Neo4j is up to delete its graph data.",
                    soft_wrap=True,
                )
                return

            settings = get_settings()
            engine = None
            try:
                engine = GraphEngine(settings.neo4j_uri, settings.neo4j_user, settings.neo4j_password)
                recorded = engine.read_applied_schema(repo_id) or {}
                engine.delete_repository(repo_id)
                _release_labels(engine, recorded.get("labels") or [])
            except Exception as e:
                console.print(
                    f"[red][X] Could not delete the graph data of {escape(repo_id)}:[/red] "
                    f"{escape(_neo4j_problem(e, settings))}\n"
                    f"  {escape(repo_id)} is still registered. To unregister it and leave its graph data, "
                    f"run 'devgraph remove {escape(repo_id)} --keep-graph'.",
                    soft_wrap=True,
                )
                raise typer.Exit(code=1)
            finally:
                if engine is not None:
                    engine.close()

            registry.remove_repo(repo_id)
            console.print(f"[green][OK][/green] Removed: {escape(repo_id)} (registry entry and graph data)")
        finally:
            registry.close()
    except typer.Exit:
        raise
    except ValueError as e:
        console.print(f"[red][X] Error:[/red] {escape(str(e))}")
        raise typer.Exit(code=1)
    except Exception as e:
        console.print(f"[red][X] Unexpected error:[/red] {escape(str(e))}")
        raise typer.Exit(code=1)


def _release_labels(engine: GraphEngine, labels: list[str]) -> None:
    """After deleting a repository's graph data: drop the generated constraints/indexes
    of its labels no other repository uses. A failure is a warning; the data is gone either way."""
    from devgraph.indexer.schema_constraints import release_labels

    try:
        for name in release_labels(engine, labels):
            console.print(f"[green][OK][/green] Dropped {escape(name)} (no repository declares it any more)")
    except Exception as e:
        console.print(f"[yellow]Warning:[/yellow] could not drop unused schema constraints: {escape(str(e))}")


@app.command(name="list")
def list_repos() -> None:
    """List all registered repositories and their status."""
    try:
        registry = _get_registry()
        try:
            repos = registry.list_repos()
            if not repos:
                console.print("No repositories registered.")
                return

            table = Table(title="Registered Repositories")
            table.add_column("Repo ID", style="cyan")
            table.add_column("Path", style="magenta")
            table.add_column("Source", style="magenta")
            table.add_column("Active", style="green")
            table.add_column("Watch", style="blue")
            table.add_column("Project config", style="blue")
            table.add_column("Last Indexed", style="yellow")

            # Load repo issues for display
            settings = get_settings()
            issues_path = settings.registry_db_path.parent / "repo_issues.json"
            repo_issues = {}
            if issues_path.exists():
                try:
                    import json
                    repo_issues = json.loads(issues_path.read_text(encoding="utf-8"))
                except Exception:
                    pass

            for repo in repos:
                active_str = "[OK]" if repo.active else "[X]"
                watch_str = "[OK]" if repo.watch_enabled else "[X]"
                last_indexed = repo.last_indexed or "-"
                table.add_row(
                    escape(repo.repo_id),
                    escape(str(repo.path)),
                    escape(str(repo.source_control)),
                    active_str,
                    watch_str,
                    "on" if repo.project_config_enabled else "off",
                    escape(str(last_indexed)),
                )

            console.print(table)
            
            # Show any issues
            if repo_issues:
                console.print("\n[bold]⚠️  Repository Issues[/bold]")
                for repo_id, error_msg in repo_issues.items():
                    console.print(f"  [yellow]{escape(str(repo_id))}:[/yellow] {escape(str(error_msg))}")
        finally:
            registry.close()
    except Exception as e:
        console.print(f"[red][X] Error:[/red] {escape(str(e))}")
        raise typer.Exit(code=1)


@app.command()
def rescan(
    repo_id: str,
    full: bool = typer.Option(
        False, "--full", help="Also run git-history indexing after the file scan, forcing a full re-sync even if HEAD hasn't moved (local-only, no network)."
    ),
    now: bool = typer.Option(
        False, "--now",
        help="Apply a changed devgraph.schema.yaml right away instead of waiting for the agent's "
        "5-minute quiet period. A CLI rescan always applies immediately; this states it explicitly.",
    ),
    force: bool = typer.Option(
        False, "--force",
        help="Rescan even though the repository folder has no indexable files while the graph has files "
        "for it, pruning them all. Without it such a rescan is refused, since that is what an unmounted "
        "drive looks like.",
    ),
) -> None:
    """Run a full re-index of a registered repository.

    Walks every file under the repo's root and re-runs every extractor that
    recognizes it (Python, docs, containers, APIs, datastores). Idempotent —
    safe to run repeatedly; existing nodes are updated in place via MERGE.

    Reconciles the graph to disk: file nodes whose source file no longer
    exists are pruned, and git history is always re-synced (cheap no-op when
    HEAD hasn't moved; full reconcile when history was rewritten, e.g. a
    force-push or pruned branch). With --full, git history is force
    re-synced even when HEAD hasn't moved — the escape hatch for repairing
    a graph whose MODIFIES edges were destroyed by a bug.

    A changed devgraph.schema.yaml is applied by this command immediately;
    --now says so explicitly (the agent applies it only after a quiet period).

    A repository folder that is missing or unreadable is refused with a
    non-zero exit and nothing changed; so is one with no indexable files
    while the graph has files for it, unless --force.

    While another DevGraph process (usually the agent) is running a full
    scan of the repository, the rescan says so and waits for it to finish.

    Args:
        repo_id: The repository ID to rescan.
    """
    try:
        registry = _get_registry()
        try:
            repo = registry.get(repo_id)
            if not repo:
                console.print(f"[red][X] Error:[/red] no such repo_id: {escape(repo_id)}")
                raise typer.Exit(code=1)
            check_repo_root(repo.path)

            settings = get_settings()
            engine = GraphEngine(settings.neo4j_uri, settings.neo4j_user, settings.neo4j_password)
            try:
                _refuse_foreign_graph_data(engine, repo)
                provision_repository_schema(engine, repo.path)
                engine.upsert_repository(repo_id, repo_id, str(repo.path))
                holder = full_scan_elsewhere(engine, repo_id)
                if holder:
                    # full_scan waits for it: scanning together, the two
                    # deadlocked in Neo4j and did the work twice.
                    console.print(
                        f"[yellow]Another DevGraph process ({escape(holder)}), usually the agent, is already "
                        f"running a full scan of {escape(repo_id)}.[/yellow] Waiting for it to finish, then "
                        "rescanning; press Ctrl+C to stop waiting.",
                        soft_wrap=True,
                    )
                started = datetime.now(timezone.utc)
                skipped: dict[str, str] = {}
                count = full_scan(
                    engine, repo_id, repo.path, docs_path=repo.docs_path, mentions_enabled=repo.mentions_enabled,
                    force=force, skipped=skipped,
                )
                registry.mark_indexed(repo_id, at=started)
                console.print(f"[green][OK][/green] Rescanned {escape(repo_id)}: {count} file(s) indexed")
                _print_skipped(skipped)

                # Always reconcile git history on a rescan — not just with
                # --full. A history sync is a cheap no-op when HEAD hasn't
                # moved, and it's the only path that heals a rewritten
                # history (force-push, pruned branch): without it, orphaned
                # Commit nodes linger forever. --full additionally forces a
                # full re-sync even when HEAD hasn't moved, repairing
                # MODIFIES edges destroyed by the old replace_file_nodes
                # blanket-delete bug.
                try:
                    result = sync_history(engine, registry, repo_id, force=full)
                    if result["commits_indexed"] or result["commits_deleted"]:
                        console.print(
                            f"[green][OK][/green] History: {result['commits_indexed']} commit(s) indexed, "
                            f"{result['commits_deleted']} pruned"
                        )
                except Exception as e:
                    console.print(
                        f"[yellow]Rescan complete but history indexing failed:[/yellow] {escape(str(e))}\n"
                        f"  Run 'devgraph index-history {escape(repo_id)}' to retry."
                    )
            finally:
                engine.close()
        finally:
            registry.close()
    except typer.Exit:
        raise
    except RepoRootUnavailable as e:
        console.print(f"[red][X] Error:[/red] {escape(str(e))}", soft_wrap=True)
        raise typer.Exit(code=1)
    except Exception as e:
        console.print(f"[red][X] Error:[/red] {escape(str(e))}")
        raise typer.Exit(code=1)


@app.command()
def insights(repo_id: str) -> None:
    """Compute graph insights (communities, PageRank, betweenness) for a repository now.

    The DevGraph agent recomputes them automatically after indexing; this
    runs the same computation on demand, with or without the agent.

    Args:
        repo_id: The repository ID.
    """
    # Imported here so networkx only loads for this command, not every CLI call.
    from devgraph.analytics.insights import refresh_insights

    try:
        registry = _get_registry()
        try:
            if registry.get(repo_id) is None:
                console.print(f"[red][X] Error:[/red] no such repo_id: {escape(repo_id)}")
                raise typer.Exit(code=1)
            settings = get_settings()
            engine = GraphEngine(settings.neo4j_uri, settings.neo4j_user, settings.neo4j_password)
            try:
                summary = refresh_insights(engine, repo_id)
            finally:
                engine.close()
        finally:
            registry.close()
    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red][X] Error:[/red] {escape(str(e))}")
        raise typer.Exit(code=1)
    console.print(
        f"[green][OK][/green] Insights for {escape(repo_id)}: {summary['community_count']} communities "
        f"(modularity {summary['modularity']:.2f}) over {summary['node_count']} nodes"
    )


@app.command()
def watch(action: str, repo_id: str) -> None:
    """Enable or disable file watching for a repository.

    Args:
        action: 'enable' or 'disable'.
        repo_id: The repository ID.
    """
    try:
        if action not in ("enable", "disable"):
            console.print("[red][X] Error:[/red] action must be 'enable' or 'disable'")
            raise typer.Exit(code=1)

        registry = _get_registry()
        try:
            repo = registry.get(repo_id)
            if not repo:
                console.print(f"[red][X] Error:[/red] no such repo_id: {escape(repo_id)}")
                raise typer.Exit(code=1)

            if action == "enable":
                registry.enable_watch(repo_id)
                console.print(f"[green][OK][/green] Watch enabled for {escape(repo_id)}")
            else:
                registry.disable_watch(repo_id)
                console.print(f"[green][OK][/green] Watch disabled for {escape(repo_id)}")
        finally:
            registry.close()
    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red][X] Error:[/red] {escape(str(e))}")
        raise typer.Exit(code=1)


@tray_app.command("start")
def tray_start() -> None:
    """Launch the tray app (watcher + incremental indexer) as a detached background process.

    No-op if a tray process (per the PID file) is already running. This does
    not register the process to survive reboots/logout — rerun after each
    login, or wire it into your own Startup-folder/Task Scheduler entry.

    Note: connecting an MCP client (e.g. Claude Code) also auto-starts this
    the same way, so most workflows never need to run this by hand — it's
    here for manual control (checking in on it, or running it without an
    MCP client attached).

    With no display or no system tray (a server, an SSH session), the same
    process runs the headless agent instead: no icon, same watcher, indexer
    and dashboard. Reports OK only once the agent has written its first
    heartbeat; exits non-zero if it exits or stays silent.
    """
    problem = lifecycle.tray_ui_problem()
    since = datetime.now(timezone.utc)
    started_pid = lifecycle.start_tray_if_not_running()
    if started_pid is None:
        existing_pid = lifecycle.read_tray_pid()
        console.print(f"[yellow]Tray app already running[/yellow] (pid {existing_pid})")
        return

    what = "Tray app"
    if problem is not None:
        what = "Headless agent"
        console.print(
            f"[yellow]No system tray available[/yellow] ({escape(problem)}); running the headless agent "
            "instead: no icon, same watcher, indexer and dashboard. Stop it with 'devgraph tray stop'."
        )
    console.print(f"Waiting for the agent's first heartbeat (pid {started_pid})...")
    outcome = lifecycle.wait_for_tray(started_pid, since)
    if outcome == "running":
        console.print(f"[green][OK][/green] {what} started (pid {started_pid})")
        return
    if outcome == "exited":
        console.print(f"[red][X] {what} exited during startup[/red] (pid {started_pid}). See 'devgraph logs'.")
    else:
        console.print(
            f"[red][X] {what} sent no heartbeat within {lifecycle.TRAY_START_TIMEOUT_S:.0f}s[/red] (pid {started_pid}). "
            "See 'devgraph logs'; 'devgraph tray status' shows whether it is still up."
        )
    raise typer.Exit(code=1)


@tray_app.command("stop")
def tray_stop() -> None:
    """Force-stop the background tray process, regardless of any connected MCP clients.

    Every connected MCP client's server process holds a "hold" on the tray
    (see devgraph/agent/lifecycle.py) so a single client disconnecting
    doesn't stop indexing for the others — this command overrides that and
    stops it outright. The holds are kept: 'devgraph update' stops and
    starts the agent under sessions that stay open and never register again.
    """
    pid = lifecycle.read_tray_pid()
    if pid is None:
        console.print("[yellow]Tray app is not running[/yellow] (no live agent on record)")
        return

    try:
        os.kill(pid, signal.SIGTERM)
        console.print(f"[green][OK][/green] Sent stop signal to tray app (pid {pid})")
    except OSError as e:
        console.print(f"[red][X] Error:[/red] failed to stop pid {pid}: {escape(str(e))}")
        raise typer.Exit(code=1)
    finally:
        lifecycle.tray_pid_path().unlink(missing_ok=True)


@tray_app.command("status")
def tray_status() -> None:
    """Report whether the background tray process (per the PID file) is alive.

    The PID counts only while it is still the agent that file recorded (same
    start time and command); a stale record is removed. Exits non-zero when
    it is not running.
    """
    pid = lifecycle.read_tray_pid()
    if pid is not None:
        console.print(f"[green][OK] running[/green] (pid {pid})")
    else:
        console.print("[yellow]not running[/yellow] (start with 'devgraph tray start')")
        raise typer.Exit(code=1)


@app.command()
def annotate(
    repo_id: str,
    docs_path: Optional[str] = typer.Option(
        None, "--docs-path", help="Repo-relative path to the docs folder (e.g. 'devgraph/docs')."
    ),
    note: Optional[str] = typer.Option(
        None, "--note", help="Index a single Markdown note file immediately (path relative to the repo root)."
    ),
) -> None:
    """Configure or use Phase 2 doc annotations for a repository.

    With --docs-path: register/update the repo's docs folder (registry-scoped
    only — never a path outside the repo); a full scan applies it (the agent
    runs one for a watched repository, or run 'devgraph rescan').
    With --note: parse and upsert one Markdown note (Requirement /
    DesignDecision / ArchitectureNote front-matter) into the graph immediately.
    """
    try:
        registry = _get_registry()
        try:
            repo = registry.get(repo_id)
            if not repo:
                console.print(f"[red][X] Error:[/red] no such repo_id: {escape(repo_id)}")
                raise typer.Exit(code=1)

            if docs_path is not None:
                registry.set_docs_path(repo_id, docs_path)
                console.print(f"[green][OK][/green] Docs path set for {escape(repo_id)}: {escape(docs_path)}")
                _print_rescan_hint(repo_id)

            if note is not None:
                note_path = repo.path / note
                if not is_within(note_path.resolve(), repo.path):
                    console.print("[red][X] Error:[/red] note path must be inside the repository")
                    raise typer.Exit(code=1)
                # A scan indexes notes under the docs path only, and removes any
                # other: one indexed here would be gone at the next catch-up.
                current_docs = docs_path if docs_path is not None else repo.docs_path
                if not current_docs:
                    console.print(
                        "[red][X] Error:[/red] no docs path is set; set it first with "
                        f"'devgraph annotate {escape(repo_id)} --docs-path <folder>' (notes are indexed only under it)"
                    )
                    raise typer.Exit(code=1)
                if not is_within(note_path.resolve(), (repo.path / current_docs).resolve()):
                    console.print(
                        f"[red][X] Error:[/red] the note is outside the docs path ({escape(current_docs)}); "
                        "move it there, or change the docs path with --docs-path (notes are indexed only under it)"
                    )
                    raise typer.Exit(code=1)

                settings = get_settings()
                engine = GraphEngine(
                    settings.neo4j_uri, settings.neo4j_user, settings.neo4j_password
                )
                try:
                    _refuse_foreign_graph_data(engine, repo)
                    engine.init_schema()
                    index_doc_file(engine, repo_id, note_path, repo.path)
                    console.print(f"[green][OK][/green] Indexed note: {escape(note)}")
                finally:
                    engine.close()

            if docs_path is None and note is None:
                console.print(f"docs_path: {escape(str(repo.docs_path or '(not set)'))}")
        finally:
            registry.close()
    except typer.Exit:
        raise
    except (ValueError, FileNotFoundError) as e:
        console.print(f"[red][X] Error:[/red] {escape(str(e))}")
        raise typer.Exit(code=1)
    except Exception as e:
        console.print(f"[red][X] Unexpected error:[/red] {escape(str(e))}")
        raise typer.Exit(code=1)


@app.command(name="index-history")
def index_history(
    repo_id: str,
    max_count: Optional[int] = typer.Option(
        None, "--max-count", help="Cap the number of commits walked (useful for a first scan of a large repo)."
    ),
) -> None:
    """Incrementally index a repo's commit (git) or changeset (TFVC) history (Phase 3).

    Git: purely local, reads the repo's own .git directory, no network calls.
    TFVC: tf.exe reads the changesets from the workspace's server.
    Walks only commits newer than the last indexed one for this repo_id.

    Args:
        repo_id: The repository ID to index history for.
    """
    try:
        registry = _get_registry()
        try:
            repo = registry.get(repo_id)
            if not repo:
                console.print(f"[red][X] Error:[/red] no such repo_id: {escape(repo_id)}")
                raise typer.Exit(code=1)

            settings = get_settings()
            engine = GraphEngine(settings.neo4j_uri, settings.neo4j_user, settings.neo4j_password)
            try:
                _refuse_foreign_graph_data(engine, repo)
                engine.init_schema()
                result = sync_history(engine, registry, repo_id, max_count=max_count)
                console.print(f"[green][OK][/green] Indexed {result['commits_indexed']} new commit(s) for {escape(repo_id)}")
            finally:
                engine.close()
        finally:
            registry.close()
    except typer.Exit:
        raise
    except ValueError as e:
        console.print(f"[red][X] Error:[/red] {escape(str(e))}")
        raise typer.Exit(code=1)
    except Exception as e:
        console.print(f"[red][X] Unexpected error:[/red] {escape(str(e))}")
        raise typer.Exit(code=1)


@app.command(name="pr-source")
def pr_source(repo_id: str, action: str) -> None:
    """Enable or disable PR ingestion opt-in for a repository (Phase 3).

    Off by default (Design Brief Principle 2). This command only flips the
    registry flag — it does not itself contact GitHub/GitLab/etc.

    Args:
        repo_id: The repository ID.
        action: 'enable' or 'disable'.
    """
    _set_external_source_flag(repo_id, action, "pr_source_enabled", "PR")


@app.command(name="issue-source")
def issue_source(repo_id: str, action: str) -> None:
    """Enable or disable issue ingestion opt-in for a repository (Phase 3).

    Off by default (Design Brief Principle 2). This command only flips the
    registry flag — it does not itself contact GitHub/GitLab/etc.

    Args:
        repo_id: The repository ID.
        action: 'enable' or 'disable'.
    """
    _set_external_source_flag(repo_id, action, "issue_source_enabled", "Issue")


@app.command(name="mentions")
def mentions(repo_id: str, action: str) -> None:
    """Enable or disable mentions indexing for a repository.

    Off by default (Design Brief Principle 2). When enabled, Markdown files
    are scanned for references to entities in the graph. A full scan applies
    the change (the agent runs one for a watched repository, or run
    'devgraph rescan').

    Args:
        repo_id: The repository ID.
        action: 'enable' or 'disable'.
    """
    _set_external_source_flag(repo_id, action, "mentions_enabled", "Mentions")


def _print_rescan_hint(repo_id: str) -> None:
    """Say when a changed docs path or mentions setting takes effect: only a
    full scan indexes or removes the notes and Documents it decides."""
    console.print(
        f"Takes effect at the next full scan: the agent runs one within about a minute while it watches "
        f"{escape(repo_id)}, or run 'devgraph rescan {escape(repo_id)}' now."
    )


def _set_external_source_flag(repo_id: str, action: str, setter_flag: str, label: str) -> None:
    if action not in ("enable", "disable"):
        console.print("[red][X] Error:[/red] action must be 'enable' or 'disable'")
        raise typer.Exit(code=1)

    try:
        registry = _get_registry()
        try:
            repo = registry.get(repo_id)
            if not repo:
                console.print(f"[red][X] Error:[/red] no such repo_id: {escape(repo_id)}")
                raise typer.Exit(code=1)

            enabled = action == "enable"
            if setter_flag == "pr_source_enabled":
                registry.set_pr_source_enabled(repo_id, enabled)
            elif setter_flag == "issue_source_enabled":
                registry.set_issue_source_enabled(repo_id, enabled)
            elif setter_flag == "mentions_enabled":
                registry.set_mentions_enabled(repo_id, enabled)

            verb = "enabled" if enabled else "disabled"
            console.print(f"[green][OK][/green] {label} {verb} for {escape(repo_id)}")
            if setter_flag == "mentions_enabled":
                _print_rescan_hint(repo_id)
        finally:
            registry.close()
    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red][X] Error:[/red] {escape(str(e))}")
        raise typer.Exit(code=1)


def _tray_liveness_text(settings) -> str:
    """Read the tray heartbeat file (item 7) and classify liveness.

    Returns one of "running" / "stale (process may have crashed)" / "not running".
    Shared between `status` and `doctor` so the read/compare logic isn't duplicated.
    """
    heartbeat_path = settings.registry_db_path.parent / "tray_heartbeat.txt"
    if not heartbeat_path.exists():
        return "not running"
    try:
        raw = heartbeat_path.read_text(encoding="utf-8").strip()
        last_beat = datetime.fromisoformat(raw)
    except (ValueError, OSError):
        return "not running"
    age_s = (datetime.now(timezone.utc) - last_beat).total_seconds()
    if age_s <= 2 * settings.health_check_interval_s:
        return "running"
    return "stale (process may have crashed)"


def _watcher_issues(settings) -> dict[str, str]:
    """The repositories the running agent's watcher isn't watching, or only
    partly, and why (a missing folder, an inotify limit), from the
    repo_issues.json it writes
    with its heartbeat; only those still registered, active and watched (the
    file can predate a `remove` or `watch disable`)."""
    try:
        issues = json.loads((settings.registry_db_path.parent / "repo_issues.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(issues, dict):
        return {}
    try:
        registry = RepoRegistry(settings.registry_db_path)
        try:
            watched = {r.repo_id for r in registry.list_repos(active_only=True) if r.watch_enabled}
        finally:
            registry.close()
    except Exception:
        watched = set(map(str, issues))
    return {str(k): str(v) for k, v in issues.items() if str(k) in watched}


def _print_unwatched_repos(settings, mark: str) -> tuple[int, int]:
    """Under a running watcher: the repositories it isn't watching, each
    flagged with `mark`, then those it watches only partly (an inotify limit
    reached on a folder created since), each flagged `[!]`. Returns how many
    of each."""
    from devgraph.watcher.manager import is_partly_watched

    issues = _watcher_issues(settings)
    unwatched = {k: v for k, v in issues.items() if not is_partly_watched(v)}
    partly = {k: v for k, v in issues.items() if is_partly_watched(v)}
    for found, flag, what in ((unwatched, mark, "not watching"), (partly, "[!]", "only partly watching")):
        if found:
            noun = "repository" if len(found) == 1 else "repositories"
            console.print(f"  [yellow][!] running, but {what} {len(found)} {noun}[/yellow]")
            for repo_id, problem in sorted(found.items()):
                console.print(f"    [yellow]{escape(flag)} {escape(repo_id)}:[/yellow] {escape(problem)}", soft_wrap=True)
    return len(unwatched), len(partly)


@app.command()
def status() -> None:
    """Check DevGraph status: Neo4j connectivity and repository counts.

    Exits non-zero when Neo4j is unreachable or the registry cannot be read.
    """
    settings = get_settings()
    console.print()

    # Check Neo4j connectivity
    console.print("[bold]Neo4j Connection[/bold]")
    engine = GraphEngine(settings.neo4j_uri, settings.neo4j_user, settings.neo4j_password)
    try:
        engine.verify_connectivity()
        console.print(f"  [green][OK] Reachable[/green] at {escape(str(settings.neo4j_uri))}")
        reachable = True
    except Exception as e:
        console.print(f"  [red][X] Not reachable:[/red] {escape(_neo4j_problem(e, settings))}", soft_wrap=True)
        reachable = False
    try:
        if reachable:
            _print_graph_index(engine)
    finally:
        engine.close()

    # Repository counts
    console.print("[bold]Registered Repositories[/bold]")
    registry_ok = True
    try:
        registry = _get_registry()
        try:
            repos = registry.list_repos()
            active_repos = [r for r in repos if r.active]
            console.print(f"  Total: {len(repos)}")
            console.print(f"  Active: {len(active_repos)}")
        finally:
            registry.close()
    except Exception as e:
        console.print(f"  [red]Error:[/red] {escape(str(e))}", soft_wrap=True)
        registry_ok = False

    # Live watcher (tray app) liveness
    console.print("[bold]Live Watcher[/bold]")
    liveness = _tray_liveness_text(settings)
    if liveness == "running":
        if not any(_print_unwatched_repos(settings, "[!]")):
            console.print("  [green][OK] running[/green]")
    elif liveness == "not running":
        console.print("  [yellow]not running[/yellow] (no heartbeat file — start with 'devgraph tray start')")
    else:
        console.print(f"  [red]{liveness}[/red]")

    _print_dashboard_status(settings)

    console.print()
    # Non-zero when DevGraph cannot work: Neo4j or the registry is unusable.
    if not (reachable and registry_ok):
        raise typer.Exit(code=1)


def _dashboard_port_hint(settings) -> str:
    from devgraph.config.settings import devgraph_home

    return f"set DEVGRAPH_DASHBOARD_PORT in {devgraph_home() / '.env'} and restart the agent"


_OUTDATED_AGENT_HINT = "restart it to update it ('devgraph tray stop', then 'devgraph tray start')"


def _print_dashboard_status(settings) -> None:
    """The `status` "Dashboard" section: whether DevGraph's dashboard answers on its port."""
    console.print("[bold]Dashboard[/bold]")
    if not settings.dashboard_enabled:
        console.print("  disabled (DEVGRAPH_DASHBOARD_ENABLED)")
        return
    url = dashboard_url(settings)
    found = probe_dashboard(url)
    if found == "devgraph":
        console.print(f"  [green][OK] serving[/green] at {escape(url)}")
    elif found == "outdated":
        console.print(f"  [yellow]an older DevGraph agent is serving[/yellow] at {escape(url)}; {escape(_OUTDATED_AGENT_HINT)}")
    elif found == "other":
        console.print(
            f"  [red][X] port {escape(str(settings.dashboard_port))} is held by another program[/red]; "
            f"{escape(_dashboard_port_hint(settings))}"
        )
    else:
        console.print(f"  [yellow]not serving[/yellow] at {escape(url)} (it runs inside the agent: 'devgraph tray start')")


def _pending_rescans(engine: GraphEngine, repos: list[Any]) -> list[Any]:
    """The active, indexed `repos` whose graph index predates the current
    format (or is gone: a wiped graph), and so await a rescan. A never-indexed
    repo's first scan (add/rescan) stamps the format."""
    from devgraph.indexer.dispatch import index_outdated

    return [r for r in repos if r.active and r.last_indexed and index_outdated(engine, r.repo_id)]


def _rescan_hint(repo: Any) -> str:
    # The agent's automatic upgrade skips repositories it does not watch.
    if repo.watch_enabled:
        return "(the agent rescans it automatically, or run 'devgraph rescan')"
    return "(not watched: run 'devgraph rescan')"


def _index_state(engine: GraphEngine, repo_id: str) -> str:
    """Why a repository's graph index awaits a rescan (`_pending_rescans`): its
    recorded format is older than the current one; it records none (an index
    from before formats were stamped); or it is gone (a wiped graph)."""
    from devgraph.indexer.dispatch import INDEX_FORMAT

    found = engine.index_format(repo_id)
    if found is not None:
        return f"index format {found} < {INDEX_FORMAT}"
    rows = engine.run_cypher(
        "MATCH (r:Repository {repo_id: $repo_id}) RETURN count(r) > 0 AS present", {"repo_id": repo_id}
    )
    return "no index format recorded" if rows and rows[0]["present"] else "no index in the graph"


def _print_graph_index(engine: GraphEngine) -> None:
    """The `status` "Graph Index" section: active, indexed repositories whose
    index predates the current format and so await an automatic rescan."""
    console.print("[bold]Graph Index[/bold]")
    try:
        registry = _get_registry()
        try:
            repos = registry.list_repos()
        finally:
            registry.close()
        pending = _pending_rescans(engine, repos)
    except Exception as e:
        console.print(f"  [red]Error:[/red] {escape(str(e))}")
        return
    for repo in pending:
        console.print(f"  [yellow]{escape(repo.repo_id)}: rescan pending[/yellow] {_rescan_hint(repo)}")
    if not pending:
        console.print("  up to date")


def _registered_repo_id(root: Path) -> str:
    """The registry id of the repository at `root`, or the `<repo_id>` placeholder."""
    target = root.resolve()
    registry = _get_registry()
    try:
        for repo in registry.list_repos():
            if same_directory(Path(repo.path).expanduser().resolve(), target):
                return repo.repo_id
    finally:
        registry.close()
    return "<repo_id>"


def _project_tools_findings(repos: list[Any]) -> list[dict[str, Any]]:
    """Per-repository `devgraph.tools.yaml` state, in the same shape as
    `_project_schema_findings`. A tool named like a built-in is a non-failing
    warning: the built-in is always used, as the tool plane will report."""
    from devgraph.config.project_switch import project_config_enabled
    from devgraph.config.project_tools import TOOLS_FILENAME, ProjectToolsError, load_project_tools
    from devgraph.config.project_trust import untrusted_reason
    from devgraph.mcp.catalog import builtin_tool_names

    builtin = builtin_tool_names()
    findings: list[dict[str, Any]] = []
    for repo in sorted(repos, key=lambda r: r.repo_id):
        try:
            declared = load_project_tools(repo.path)
        except ProjectToolsError as exc:
            findings.append({"repo_id": repo.repo_id, "status": "invalid", "detail": str(exc), "failed": True})
            continue
        if declared is None:
            findings.append({"repo_id": repo.repo_id, "status": "absent", "detail": f"no {TOOLS_FILENAME}", "failed": False})
            continue
        names = ", ".join(tool.name for tool in declared.tools)
        trust = _trust_state(repo.path)
        if project_config_enabled(repo.path) and trust == "trusted":
            findings.append({"repo_id": repo.repo_id, "status": "valid", "detail": f"tools: {names or 'none'}", "failed": False})
        elif project_config_enabled(repo.path):
            findings.append({
                "repo_id": repo.repo_id,
                "status": "warning",
                "detail": f"tools: {names or 'none'} (not served: {untrusted_reason(repo.repo_id, trust or 'untrusted')})",
                "failed": False,
            })
        else:
            # The file is checked, but the MCP tool plane serves none of it.
            findings.append({
                "repo_id": repo.repo_id,
                "status": "disabled",
                "detail": f"tools: {names or 'none'} (not served: project config disabled)",
                "failed": False,
            })
        for tool in declared.tools:
            if tool.name in builtin:
                findings.append({
                    "repo_id": repo.repo_id,
                    "status": "warning",
                    "detail": f"{TOOLS_FILENAME}: tool {tool.name!r} shadows a locked tool; the fixed implementation is used",
                    "failed": False,
                })
    return findings


def _global_tools_findings(repos: list[Any]) -> list[dict[str, Any]]:
    """The global tools store's state, plus a non-failing notice for each project
    tool that overrides a global one. No finding when there is no store."""
    from devgraph.config.global_tools import GLOBAL_TOOLS_FILENAME, load_global_tools
    from devgraph.config.project_switch import project_config_enabled
    from devgraph.config.project_tools import ProjectToolsError, load_project_tools
    from devgraph.mcp.catalog import builtin_tool_names

    try:
        declared = load_global_tools()
    except ProjectToolsError as exc:
        return [{"repo_id": "global", "status": "invalid", "detail": str(exc), "failed": True}]
    if declared is None:
        return []
    names = {tool.name for tool in declared.tools}
    findings: list[dict[str, Any]] = [{
        "repo_id": "global",
        "status": "valid",
        "detail": f"tools: {', '.join(tool.name for tool in declared.tools) or 'none'}",
        "failed": False,
    }]
    builtin = builtin_tool_names()
    for tool in declared.tools:
        if tool.name in builtin:
            findings.append({
                "repo_id": "global",
                "status": "warning",
                "detail": f"{GLOBAL_TOOLS_FILENAME}: tool {tool.name!r} shadows a locked tool; the fixed implementation is used",
                "failed": False,
            })
    for repo in sorted(repos, key=lambda r: r.repo_id):
        try:
            project = load_project_tools(repo.path) if project_config_enabled(repo.path) else None
        except ProjectToolsError:
            continue  # reported by the project tools check
        for tool in project.tools if project else ():
            if tool.name in names and tool.name not in builtin:
                findings.append({
                    "repo_id": repo.repo_id,
                    "status": "notice",
                    "detail": f"tool {tool.name!r} overrides the global tool of the same name",
                    "failed": False,
                })
    return findings


def _script_findings(repos: list[Any], engine: Any = None, sandbox: bool = False) -> list[dict[str, Any]]:
    """Per-repository scripts the schema and tools files name, in the shape of
    `_project_tools_findings`: a rejected or missing script fails (it can never
    run); an untrusted or changed one is a warning. With `engine`, the failures
    the last index recorded (`script_failures`); with `sandbox`, whether the
    sandbox can run at all when any script is declared."""
    from devgraph.config.script_trust import script_statuses, trust_command

    findings: list[dict[str, Any]] = []
    any_script = False
    for repo in sorted(repos, key=lambda r: r.repo_id):
        statuses = script_statuses(repo.path)
        any_script = any_script or bool(statuses)
        for status in statuses:
            where = f"script {status.path} ({', '.join(status.used_by)})"
            if status.state == "trusted":
                findings.append({"repo_id": repo.repo_id, "status": "valid", "detail": f"{where}: trusted", "failed": False})
            elif status.state in ("untrusted", "changed"):
                why = "changed since it was trusted" if status.state == "changed" else "not trusted"
                findings.append({
                    "repo_id": repo.repo_id, "status": "warning", "failed": False,
                    "detail": f"{where}: {why}; not run until you review it and run `{trust_command(getattr(repo, 'hint_id', repo.repo_id))}`",
                })
            else:
                label = "rejected" if status.state == "rejected" else "unusable"
                findings.append({"repo_id": repo.repo_id, "status": label, "detail": f"{where}: {status.detail}", "failed": True})
        if engine is not None and statuses:
            try:
                rows = engine.run_cypher(
                    "MATCH (r:Repository {repo_id: $repo_id}) RETURN coalesce(r.script_failures, []) AS f",
                    {"repo_id": repo.repo_id},
                )
            except Exception as exc:
                rows = []
                findings.append({"repo_id": repo.repo_id, "status": "warning", "failed": False,
                                 "detail": f"could not read the recorded script failures: {exc}"})
            for entry in rows[0]["f"] if rows else []:
                file, _, reason = entry.partition("\t")
                findings.append({
                    "repo_id": repo.repo_id, "status": "warning", "failed": False,
                    "detail": f"{file}: last index kept its previous graph: {reason}",
                })
    if sandbox and any_script:
        from devgraph.sandbox.runner import unavailable_reason

        reason = unavailable_reason()
        if reason:
            findings.append({"repo_id": "sandbox", "status": "warning", "failed": False,
                             "detail": reason})
        else:
            findings.append(_sandbox_image_finding())
    return findings


def _sandbox_image_finding() -> dict[str, Any]:
    """Whether the sandbox image is built from this DevGraph's sources (a missing or stale one is
    rebuilt on the next script run, so it is a warning, not a failure)."""
    from devgraph.sandbox.runner import IMAGE, SandboxUnavailable, image_state

    rebuild = "it is rebuilt when a script next runs, or run `devgraph config scripts build-image`"
    try:
        state = image_state(str(resolve_podman()))
    except SandboxUnavailable as exc:
        return {"repo_id": "sandbox", "status": "warning", "failed": False,
                "detail": f"Podman available, but {exc}"}
    if state == "current":
        return {"repo_id": "sandbox", "status": "valid", "failed": False, "detail": "Podman available; sandbox image current"}
    why = "missing" if state == "missing" else "stale (built from another DevGraph version's sandbox)"
    return {"repo_id": "sandbox", "status": "warning", "failed": False, "detail": f"sandbox image {IMAGE} is {why}; {rebuild}"}

def _stale_schema_objects(engine: Any, repos: list[Any]) -> list[Any]:
    """Generated constraints/indexes no repository uses (schema_constraints.stale_generated_objects),
    also counting the labels registered repositories' files declare but have not applied yet."""
    from devgraph.config.project_schema import ProjectSchemaError, resolve_effective_schema
    from devgraph.indexer.schema_constraints import stale_generated_objects

    declared: set[str] = set()
    for repo in repos:
        try:
            effective = resolve_effective_schema(repo.path)
        except ProjectSchemaError:
            continue  # what it applied is in the graph's recorded state
        declared.update(node_type.label.casefold() for node_type in effective.node_types)
    return stale_generated_objects(engine, declared)


def _schema_drift_findings(engine: Any, repos: list[Any]) -> list[dict[str, Any]]:
    """Per active repository: is the graph built with the schema the file hashes to?

    `applied`, `pending` (a warning, fixed by the next rescan) or `never
    applied` (a schema exists but no rescan recorded one). Mirrors
    `schema_pending`: no recorded state and no schema is in sync.
    """
    from devgraph.config.project_schema import ABSENT_SCHEMA_HASH, schema_file_hash
    from devgraph.config.project_switch import project_config_enabled

    findings: list[dict[str, Any]] = []
    for repo in sorted(repos, key=lambda r: r.repo_id):
        if not repo.active:
            continue
        current = schema_file_hash(repo.path)
        try:
            recorded = engine.read_applied_schema(repo.repo_id)
        except Exception as exc:
            findings.append({"repo_id": repo.repo_id, "status": "error", "detail": f"could not read the applied schema: {exc}"})
            continue
        disabled = not project_config_enabled(repo.path)
        if current.startswith("unreadable:"):
            status, detail = "unreadable", "schema file unreadable"
        elif recorded is None and current == ABSENT_SCHEMA_HASH:
            status, detail = "applied", "no schema; graph is in sync"
        elif recorded is None:
            status, detail = "never applied", f"a schema exists but no rescan has applied one; run `devgraph rescan {repo.repo_id} --now`"
        elif disabled and current == recorded["hash"]:
            status, detail = "applied", "project config disabled; built-in schema applied"
        elif disabled:
            status, detail = "pending", (
                f"project config disabled; built-in schema applied at the next rescan "
                f"(devgraph rescan {repo.repo_id} --now)"
            )
        elif current == recorded["hash"]:
            status, detail = "applied", "graph is in sync with the schema file"
        else:
            status, detail = "pending", (
                f"the schema changed since the graph was built; applied at the next rescan, "
                f"or `devgraph rescan {repo.repo_id} --now`"
            )
        findings.append({"repo_id": repo.repo_id, "status": status, "detail": detail})
    return findings


def _docs_source_findings(repos: list[Any], engine: Any) -> list[dict[str, Any]]:
    """Doctor lines for each repository's node types sourced from Markdown front matter.

    Per repository whose valid, enabled schema has docs sources: how many
    files match and become entries, and which files have problems
    (`docs.source_report`). Front-matter values that name no node are a graph
    question: they are checked when `engine` is given, else reported skipped.
    """
    from devgraph.config.project_schema import ProjectSchemaError, resolve_effective_schema
    from devgraph.indexer.providers import docs

    findings: list[dict[str, Any]] = []
    for repo in sorted(repos, key=lambda r: r.repo_id):
        try:
            effective = resolve_effective_schema(repo.path)
        except ProjectSchemaError:
            continue  # reported above as invalid
        spec = docs.docs_spec(effective)
        if spec is None:
            continue

        def add(status: str, detail: str, repo_id: str = repo.repo_id) -> None:
            findings.append({"repo_id": repo_id, "status": status, "detail": detail})

        try:
            by_rel = docs.files_by_rel(repo.path)
            # each matched file is read once, for both the report and the links
            selected = docs.read_selected(spec, by_rel)
            claims = docs.keyed_claims(spec, selected)
            for line in docs.source_report(
                repo.path, effective, by_rel.values(), selected=selected, claims=claims, by_rel=by_rel
            ):
                add(line["status"], line["detail"])
            if not spec.relationships:
                continue
            if engine is None:
                add("skipped", "links named in front matter not checked: Neo4j is not reachable")
                continue
            edges = docs.build_edges(spec, repo.repo_id, selected, owners=docs.keyed_owners(claims))
            present = {
                label: engine.existing_node_names(repo.repo_id, label, names)
                for label, names in docs.edge_targets(edges).items()
            }
            for line in docs.unmatched_report(spec, edges, present):
                add(line["status"], line["detail"])
        except Exception as exc:
            add("warning", f"could not check the Markdown front-matter sources: {exc}")
    return findings


def _package_restore_findings(repos: list[Any], engine: Any) -> list[dict[str, Any]]:
    """Doctor lines for each repository whose schema reads package restores
    (a manifest relationship's `advisories` or `licences`,
    indexer/manifests/): how many of its projects' restores were audited,
    which were never restored or ran with auditing off, and the packages
    folder licences fall back to. Project states are a graph question,
    reported skipped without `engine`."""
    from devgraph.config.project_schema import ProjectSchemaError, resolve_effective_schema
    from devgraph.indexer import manifests
    from devgraph.indexer.manifests import nuget

    findings: list[dict[str, Any]] = []
    for repo in sorted(repos, key=lambda r: r.repo_id):
        try:
            enabled = manifests.enabled_by(resolve_effective_schema(repo.path))
        except ProjectSchemaError:
            continue  # reported above as invalid
        reading = {ecosystem: options for ecosystem, options in enabled.items() if options.reads_restore}
        if not reading:
            continue

        def add(status: str, detail: str, repo_id: str = repo.repo_id) -> None:
            findings.append({"repo_id": repo_id, "status": status, "detail": detail})

        if any(options.licences for options in reading.values()):
            folders = [str(folder) for folder in nuget.packages_folders(None) if folder.is_dir()]
            if folders:
                add("ok", f"package licences read from the restore's packages folder, else {folders[0]}")
            else:
                add("warning", "package licences: no NuGet packages folder on this machine "
                    "(NUGET_PACKAGES or ~/.nuget/packages); a package not restored here has none")
        if not any(options.advisories for options in reading.values()):
            continue
        if engine is None:
            add("skipped", "package audit state not checked: Neo4j is not reachable")
            continue
        try:
            rows = engine.run_cypher(
                "MATCH (m:Module) USING INDEX SEEK m:Module(repo_id, name) "
                "WHERE m.repo_id = $repo_id AND m.name IS NOT NULL AND m.audit IS NOT NULL "
                "RETURN m.name AS name, m.audit AS audit ORDER BY name",
                {"repo_id": repo.repo_id},
            )
        except Exception as exc:
            add("warning", f"could not read the package audit state: {exc}")
            continue
        by_state: dict[str, list[str]] = {}
        for row in rows:
            by_state.setdefault(row["audit"], []).append(row["name"])
        counts = ", ".join(f"{len(by_state.get(state, []))} {state.replace('_', ' ')}" for state in manifests.AUDIT_STATES)
        add("ok", f"package audit: {counts} (projects)")
        for state, why in (("not_restored", "never restored here, so not audited"),
                           ("audit_off", "restored with NuGet Audit off, so not audited")):
            names = by_state.get(state, [])
            if names:
                shown = ", ".join(names[:5]) + (f" and {len(names) - 5} more" if len(names) > 5 else "")
                add("warning", f"{len(names)} project(s) {why}: {shown}")
    return findings


def _wait_for_neo4j(settings, timeout_s: float) -> None:
    """Wait up to `timeout_s` for Neo4j to answer, saying so every 10 s."""
    from devgraph.graph.engine import wait_for_bolt

    said = [-1]

    def progress(elapsed: float) -> None:
        if said[0] < 0:
            console.print(
                f"  Waiting for Neo4j at {escape(str(settings.neo4j_uri))} to answer (up to {timeout_s:.0f} s)..."
            )
        elif int(elapsed) // 10 > said[0] // 10:
            console.print(f"  still waiting ({elapsed:.0f} s)")
        said[0] = int(elapsed)

    started = time.monotonic()
    answered = wait_for_bolt(
        settings.neo4j_uri, settings.neo4j_user, settings.neo4j_password, timeout_s, on_wait=progress
    )
    waited = time.monotonic() - started
    if not answered:
        console.print(f"  Neo4j did not answer after waiting {waited:.0f} s")
    elif said[0] >= 0:
        console.print(f"  Neo4j answered after {waited:.0f} s")


@app.command()
def doctor(
    wait: float = typer.Option(
        0, "--wait", metavar="SECONDS",
        help="First wait up to SECONDS for Neo4j to answer (a container just started takes about 20 s).",
    ),
) -> None:
    """Run a heavier environment-drift diagnostic than `status`.

    Checks Python version, the installed `mcp` package, MCP server
    importability, Neo4j reachability + schema, Podman container state, the
    repo registry, each registered repository's folder (present and
    readable), each repository's optional `devgraph.schema.yaml`, graph data
    of unregistered repositories, each indexed repository's graph index (a
    wiped or outdated one awaits a rescan, and doctor then says so instead of
    "All checks passed"), and tray liveness — continuing past
    non-fatal failures so one run surfaces everything at once. Intended for bootstrap/troubleshooting moments;
    `status` stays the fast/lightweight command for quick glances.
    """
    settings = get_settings()
    any_failed = False
    console.print()

    # 1. Python version
    console.print("[bold]Python[/bold]")
    py_ok = sys.version_info >= (3, 13)
    marker = "[green][OK][/green]" if py_ok else "[red][X][/red]"
    console.print(f"  {marker} {sys.version.split()[0]} ({escape(str(sys.executable))})")
    any_failed = any_failed or not py_ok

    # 2. mcp package version
    console.print("[bold]mcp package[/bold]")
    try:
        mcp_version = importlib.metadata.version("mcp")
        console.print(f"  [green][OK][/green] mcp {escape(mcp_version)} (pyproject.toml requires >=2.0)")
    except importlib.metadata.PackageNotFoundError:
        console.print("  [red][X] Not installed[/red]")
        any_failed = True

    # 3. MCP server importability smoke check
    console.print("[bold]MCP server import[/bold]")
    try:
        from devgraph.mcp.server import build_server  # noqa: F401

        console.print("  [green][OK][/green] devgraph.mcp.server.build_server imports cleanly")
    except Exception as e:
        console.print(f"  [red][X] Import failed:[/red] {escape(str(e))}")
        any_failed = True

    # 3b. Indexer extractors importability smoke check
    console.print("[bold]Indexer extractors[/bold]")
    try:
        import devgraph.indexer.dispatch  # noqa: F401  # eagerly imports every language extractor

        console.print("  [green][OK][/green] devgraph.indexer.dispatch imports cleanly (all language extractors)")
    except ModuleNotFoundError as e:
        console.print(f"  [red][X] Missing dependency:[/red] {escape(str(e))}")
        console.print("       Run `pip install -e '.[dev]'` to install all declared grammars.")
        any_failed = True
    except Exception as e:
        console.print(f"  [red][X] Import failed:[/red] {escape(str(e))}")
        any_failed = True

    # 4 & 5. Neo4j reachability + schema
    console.print("[bold]Neo4j[/bold]")
    neo4j_reachable = False
    # Neo4j answers but refuses the login: running, so Podman is not the problem.
    neo4j_answers = False
    engine = GraphEngine(settings.neo4j_uri, settings.neo4j_user, settings.neo4j_password)
    try:
        if wait > 0:
            _wait_for_neo4j(settings, wait)
        engine.verify_connectivity()
        neo4j_reachable = True
        console.print(f"  [green][OK] Reachable[/green] at {escape(str(settings.neo4j_uri))}")
        try:
            engine.init_schema()
            console.print("  [green][OK][/green] Schema present (init_schema is idempotent)")
        except Exception as e:
            console.print(f"  [red][X] Schema init failed:[/red] {escape(str(e))}")
            any_failed = True
    except Exception as e:
        if _is_login_refusal(e):
            neo4j_answers = True
            console.print(f"  [red][X] Refused the login:[/red] {escape(_neo4j_problem(e, settings))}", soft_wrap=True)
        else:
            console.print(f"  [red][X] Not reachable:[/red] {escape(_neo4j_problem(e, settings))}", soft_wrap=True)
        any_failed = True
    finally:
        engine.close()

    # 6. Podman container state. Only a problem when Neo4j isn't answering:
    # with it reachable, Neo4j runs some other way (Docker, a native install).
    console.print("[bold]Podman[/bold]")
    podman_path = resolve_podman()
    neo4j_up = neo4j_reachable or neo4j_answers
    if podman_path is None and neo4j_up:
        console.print("  podman not found (not needed: Neo4j is reachable)")
    elif podman_path is None:
        console.print("  [red][X] podman not found[/red] on PATH or %LOCALAPPDATA%\\Programs\\Podman")
        any_failed = True
    else:
        try:
            result = subprocess.run(
                [str(podman_path), "ps", "-a", "--filter", "name=^devgraph-neo4j$", "--format", "{{.Names}}\t{{.State}}"],
                capture_output=True, text=True, timeout=15,
            )
            output = result.stdout.strip()
            state = output.split("\t", 1)[1].strip() if "\t" in output else ""
            if result.returncode != 0:
                # Exit 125 with the Podman machine stopped (Windows and macOS
                # after every reboot; --restart=always can't restart the VM).
                detail = " ".join(result.stderr.split()) or f"exit {result.returncode}"
                if neo4j_up:
                    console.print(f"  podman ps failed (not needed: Neo4j is reachable): {escape(detail)}", soft_wrap=True)
                else:
                    console.print(f"  [red][X] podman ps failed:[/red] {escape(detail)}", soft_wrap=True)
                    if "machine" in detail.lower():
                        console.print(
                            "       The Podman machine is stopped. Start it with 'podman machine start', "
                            "then 'podman start devgraph-neo4j'."
                        )
                    elif sys.platform in ("win32", "darwin"):
                        console.print(
                            "       If the Podman machine is stopped (it does not start again after a reboot), "
                            "start it with 'podman machine start', then 'podman start devgraph-neo4j'."
                        )
                    any_failed = True
            elif not output:
                console.print("  [yellow]devgraph-neo4j container not found[/yellow]")
            elif state != "running" and not neo4j_up:
                console.print(
                    f"  [red][X] devgraph-neo4j is {escape(state or 'not running')}[/red]: "
                    "start it with 'podman start devgraph-neo4j'"
                )
                any_failed = True
            elif state != "running":
                console.print(f"  devgraph-neo4j is {escape(state)} (not needed: Neo4j is reachable)")
            else:
                console.print(f"  [green][OK][/green] {escape(output)}")
        except Exception as e:
            if neo4j_up:
                console.print(f"  podman ps failed (not needed: Neo4j is reachable): {escape(str(e))}")
            else:
                console.print(f"  [red][X] podman ps failed:[/red] {escape(str(e))}")
                any_failed = True

    # 7. Registry reachability
    console.print("[bold]Registry[/bold]")
    registered_repos: list[Any] = []
    registry_read = False
    try:
        registry = _get_registry()
        try:
            registered_repos = registry.list_repos()
            registry_read = True
            console.print(f"  [green][OK][/green] {len(registered_repos)} repo(s) registered at {escape(str(settings.registry_db_path))}")
        finally:
            registry.close()
    except Exception as e:
        console.print(f"  [red][X] Registry error:[/red] {escape(str(e))}")
        any_failed = True

    # 7a. Every registered repository's folder must exist and be readable: a
    # missing one (an unmounted drive, a moved folder) is refused by every scan.
    console.print("[bold]Repository folders[/bold]")
    if not registered_repos:
        console.print("  [green][OK][/green] no registered repositories to check")
    missing_ids: set[str] = set()
    for repo in sorted(registered_repos, key=lambda r: r.repo_id):
        problem = repo_root_problem(repo.path)
        subject = escape(str(repo.repo_id))
        if problem is None:
            console.print(f"  [green][OK][/green] {subject}: {escape(str(repo.path))}", soft_wrap=True)
            continue
        missing_ids.add(repo.repo_id)
        console.print(
            f"  [red][X] {subject}:[/red] path missing: repository folder {escape(problem)}: {escape(str(repo.path))}",
            soft_wrap=True,
        )
        any_failed = True
    # The file-based checks below would misreport a missing folder as having no
    # schema or tools file, so they look only at the folders that are there.
    present_repos = [r for r in registered_repos if r.repo_id not in missing_ids]
    nothing_to_check = "no reachable repositories to check" if registered_repos else "no registered repositories to check"

    # 7b. Per-repository project schemas. Filesystem-only, and reuses the list
    # section 7 already read: an unreadable registry is reported once, there,
    # and leaves this section with nothing to check rather than crashing.
    console.print("[bold]Project schemas[/bold]")
    schema_findings = _project_schema_findings(present_repos)
    if not schema_findings:
        console.print(f"  [green][OK][/green] {escape(nothing_to_check)}")
    for finding in schema_findings:
        subject = escape(str(finding["repo_id"] or "conflict"))
        if finding["status"] == "disabled":
            console.print(f"  [yellow][!] {subject}:[/yellow] {escape(finding['detail'])}")
        elif finding["failed"]:
            console.print(f"  [red][X] {subject}:[/red] {escape(finding['detail'])}")
            any_failed = True
        else:
            console.print(f"  [green][OK][/green] {subject}: {escape(finding['detail'])}")
    # Markdown front-matter sources: links are checked against the graph only when it is up.
    docs_engine = GraphEngine(settings.neo4j_uri, settings.neo4j_user, settings.neo4j_password) if neo4j_reachable else None
    try:
        docs_findings = _docs_source_findings(present_repos, docs_engine)
        docs_findings += _package_restore_findings(present_repos, docs_engine)
    finally:
        if docs_engine is not None:
            docs_engine.close()
    for finding in docs_findings:
        subject, detail = escape(str(finding["repo_id"])), escape(finding["detail"])
        if finding["status"] == "ok":
            console.print(f"  [green][OK][/green] {subject}: {detail}", soft_wrap=True)
        elif finding["status"] == "skipped":
            console.print(f"  [yellow]skipped[/yellow] {subject}: {detail}", soft_wrap=True)
        else:
            console.print(f"  [yellow][!] {subject}:[/yellow] {detail}", soft_wrap=True)

    console.print("[bold]Project tools[/bold]")
    tools_findings = _project_tools_findings(present_repos)
    if not tools_findings:
        console.print(f"  [green][OK][/green] {escape(nothing_to_check)}")
    for finding in tools_findings:
        subject = escape(str(finding["repo_id"]))
        if finding["failed"]:
            console.print(f"  [red][X] {subject}:[/red] {escape(finding['detail'])}")
            any_failed = True
        elif finding["status"] in ("warning", "disabled"):
            console.print(f"  [yellow][!] {subject}:[/yellow] {escape(finding['detail'])}")
        else:
            console.print(f"  [green][OK][/green] {subject}: {escape(finding['detail'])}")

    console.print("[bold]Global tools[/bold]")
    global_findings = _global_tools_findings(present_repos)
    if not global_findings:
        console.print("  [green][OK][/green] no global tools")
    for finding in global_findings:
        subject = escape(str(finding["repo_id"]))
        if finding["failed"]:
            console.print(f"  [red][X] {subject}:[/red] {escape(finding['detail'])}")
            any_failed = True
        elif finding["status"] in ("warning", "notice"):
            console.print(f"  [yellow][!] {subject}:[/yellow] {escape(finding['detail'])}")
        else:
            console.print(f"  [green][OK][/green] {subject}: {escape(finding['detail'])}")

    console.print("[bold]Scripts[/bold]")
    scripts_engine = GraphEngine(settings.neo4j_uri, settings.neo4j_user, settings.neo4j_password) if neo4j_reachable else None
    try:
        script_findings = _script_findings(present_repos, scripts_engine, sandbox=True)
    finally:
        if scripts_engine is not None:
            scripts_engine.close()
    if not script_findings:
        console.print("  [green][OK][/green] no scripts declared")
    for finding in script_findings:
        subject = escape(str(finding["repo_id"]))
        if finding["failed"]:
            console.print(f"  [red][X] {subject}:[/red] {escape(finding['detail'])}", soft_wrap=True)
            any_failed = True
        elif finding["status"] == "warning":
            console.print(f"  [yellow][!] {subject}:[/yellow] {escape(finding['detail'])}", soft_wrap=True)
        else:
            console.print(f"  [green][OK][/green] {subject}: {escape(finding['detail'])}", soft_wrap=True)

    # 7c. Schema drift: needs the graph, so it is skipped when Neo4j is down.
    console.print("[bold]Schema drift[/bold]")
    if not neo4j_reachable:
        console.print("  [yellow]skipped[/yellow]: Neo4j is not reachable")
    else:
        drift_engine = GraphEngine(settings.neo4j_uri, settings.neo4j_user, settings.neo4j_password)
        try:
            drift = _schema_drift_findings(drift_engine, present_repos)
        finally:
            drift_engine.close()
        if not drift:
            console.print("  [green][OK][/green] no active repositories to check")
        for finding in drift:
            subject = escape(str(finding["repo_id"]))
            if finding["status"] == "applied":
                console.print(f"  [green][OK][/green] {subject}: applied ({escape(finding['detail'])})")
            else:
                console.print(f"  [yellow][!] {subject}:[/yellow] {finding['status']}: {escape(finding['detail'])}")

    # 7d. Stale generated constraints/indexes: also needs the graph.
    console.print("[bold]Schema constraints[/bold]")
    if not neo4j_reachable:
        console.print("  [yellow]skipped[/yellow]: Neo4j is not reachable")
    else:
        from devgraph.indexer.schema_constraints import constraint_drift, recorded_declarations

        constraint_engine = GraphEngine(settings.neo4j_uri, settings.neo4j_user, settings.neo4j_password)
        recorded_keys: dict[tuple[str, str], tuple[str, tuple[str, ...] | None]] = {}
        try:
            stale = _stale_schema_objects(constraint_engine, registered_repos)
            # registered repositories only: one left in the graph by a removed
            # repository or an interrupted test run is not the user's to fix
            drift = constraint_drift(constraint_engine, {r.repo_id for r in registered_repos})
            if any(finding["status"] == "conflict" for finding in drift):
                for folded, entries in recorded_declarations(constraint_engine).items():
                    recorded_keys.update(((repo, folded), (label, key)) for repo, label, key in entries)
        except Exception as e:
            stale = drift = None
            console.print(f"  [yellow][!][/yellow] could not check: {escape(str(e))}")
        finally:
            constraint_engine.close()
        if stale == [] and drift == []:
            console.print("  [green][OK][/green] generated constraints and indexes match the applied schemas")
        for obj in stale or []:
            console.print(
                f"  [yellow][!] {escape(obj.name)}:[/yellow] stale {obj.kind} on {escape(obj.label)} "
                f"(no repository declares it); remove with `devgraph config schema prune-constraints`",
                soft_wrap=True,
            )
        for finding in drift or []:
            subject, label = escape(finding["repo_id"]), escape(finding["label"])
            key = escape(", ".join(finding["key"]))
            if finding["status"] == "missing":
                detail = (
                    f"applied {label} has no uniqueness constraint; re-provision with "
                    f"`devgraph rescan {subject} --now`"
                )
            elif finding["status"] == "conflict":
                # each disagreeing repository with its own recorded key (None when unknown);
                # one with the same key spells the label differently (realign_keys
                # weighs the label's exact spelling too)
                reasons = []
                for other in finding["declared_by"]:
                    other_label, other_key = recorded_keys.get((other, finding["label"].casefold()), (None, None))
                    if other_key is None:
                        reasons.append(f"{escape(other)} hasn't recorded how")
                    elif tuple(other_key) == tuple(finding["key"]):
                        reasons.append(f"{escape(other)} spells the type '{escape(other_label)}'")
                    else:
                        reasons.append(f"{escape(other)} identifies them differently (by {escape(', '.join(other_key))})")
                detail = (
                    f"{label}: this repository identifies entries by {key}, but the database's uniqueness rule "
                    f"still uses {escape(', '.join(finding['constraint_key']))} because {' and '.join(reasons)}. "
                    f"Make every repository that uses the {label} type agree, then rescan."
                )
            else:
                detail = (
                    f"key change blocked by duplicate nodes: {label} nodes share a (repo_id, {key}) value, "
                    f"so the constraint keeps its old key; remove the duplicates, then "
                    f"`devgraph rescan {subject} --now`"
                )
            console.print(f"  [yellow][!] {subject}:[/yellow] {detail}", soft_wrap=True)

    # 7e. Graph data of repositories no longer registered: a removal while
    # Neo4j was down (`remove --keep-graph`), or a write that landed after
    # `devgraph remove` deleted the graph. Needs the graph and the registry.
    console.print("[bold]Orphaned graph data[/bold]")
    if not neo4j_reachable or not registry_read:
        console.print("  [yellow]skipped[/yellow]: needs both Neo4j and the registry")
    else:
        orphan_engine = GraphEngine(settings.neo4j_uri, settings.neo4j_user, settings.neo4j_password)
        try:
            orphaned = sorted(orphan_engine.graph_repo_ids() - {r.repo_id for r in registered_repos})
        except Exception as e:
            orphaned = None
            console.print(f"  [yellow][!][/yellow] could not check: {escape(str(e))}")
        finally:
            orphan_engine.close()
        if orphaned == []:
            console.print("  [green][OK][/green] no graph data of unregistered repositories")
        elif orphaned:
            console.print(
                f"  [yellow][!][/yellow] graph data of {len(orphaned)} unregistered repo_id(s): "
                f"{escape(', '.join(orphaned))}; delete it with `devgraph prune`",
                soft_wrap=True,
            )

    # 7f. Each indexed repository's graph index: wiped, or older than the
    # current format, it answers from nothing or from outdated extraction
    # until rescanned (`status` says so too). Needs the graph.
    console.print("[bold]Graph index[/bold]")
    pending_rescans: list[Any] = []
    if not neo4j_reachable:
        console.print("  [yellow]skipped[/yellow]: Neo4j is not reachable")
    else:
        from devgraph.indexer.dispatch import INDEX_FORMAT

        index_engine = GraphEngine(settings.neo4j_uri, settings.neo4j_user, settings.neo4j_password)
        try:
            pending_rescans = _pending_rescans(index_engine, present_repos)
            states = {repo.repo_id: _index_state(index_engine, repo.repo_id) for repo in pending_rescans}
        except Exception as e:
            pending_rescans, states = [], None
            console.print(f"  [yellow][!][/yellow] could not check: {escape(str(e))}")
        finally:
            index_engine.close()
        if states == {}:
            current = f"every indexed repository is at index format {INDEX_FORMAT}"
            console.print(f"  [green][OK][/green] {escape(current if present_repos else nothing_to_check)}")
        for repo in pending_rescans:
            state = escape(states[repo.repo_id])
            console.print(
                f"  [yellow][!] {escape(repo.repo_id)}:[/yellow] {state}, rescan pending {_rescan_hint(repo)}",
                soft_wrap=True,
            )

    # 8. Tray/watcher liveness
    console.print("[bold]Live Watcher[/bold]")
    liveness = _tray_liveness_text(settings)
    if liveness == "running":
        unwatched, partly = _print_unwatched_repos(settings, "[X]")
        if unwatched:
            any_failed = True
        elif not partly:
            console.print("  [green][OK] running[/green]")
    elif liveness == "not running":
        console.print("  [yellow]not running[/yellow] (expected if the tray app isn't started)")
    else:
        console.print(f"  [red]{liveness}[/red]")

    console.print()
    if any_failed:
        console.print("[red]doctor found one or more failing checks above.[/red]")
        raise typer.Exit(code=1)
    if pending_rescans:
        count = len(pending_rescans)
        console.print(
            f"[yellow]No failing checks, but {count} {'repository awaits' if count == 1 else 'repositories await'} "
            "a rescan (see Graph index above).[/yellow]"
        )
        return
    console.print("[green]All checks passed.[/green]")


def _vscode_mcp_config_path() -> Path:
    """Default user-level VS Code MCP config path for the current platform."""
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        if not appdata:
            raise RuntimeError("%APPDATA% is not set; cannot locate VS Code's user config directory")
        config_home = Path(appdata)
    elif sys.platform == "darwin":
        config_home = Path.home() / "Library" / "Application Support"
    elif sys.platform == "linux":
        config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    else:
        raise RuntimeError(f"VS Code config location is unsupported on {sys.platform}")
    return config_home / "Code" / "User" / "mcp.json"


#: VS Code's working folder for the server: the open workspace, so the session
#: answers for the repository being edited (as Claude Code's does), not for
#: the DevGraph checkout.
VSCODE_SERVER_CWD = "${workspaceFolder}"


def _register_vscode(python_path: Path) -> bool:
    """Upsert a 'devgraph' entry into VS Code's user-level mcp.json.

    Merges into any existing file rather than overwriting it — other
    registered servers must survive this call untouched. Returns True on
    success; prints its own error and returns False on failure so callers
    (e.g. a multi-target loop) can report per-target status instead of
    aborting the whole run.
    """
    config_path = _vscode_mcp_config_path()
    try:
        if config_path.exists():
            data = json.loads(config_path.read_text(encoding="utf-8"))
        else:
            data = {}
    except (OSError, json.JSONDecodeError) as exc:
        console.print(f"[red][X] Error:[/red] could not read {escape(str(config_path))}: {escape(str(exc))}")
        return False

    data.setdefault("servers", {})
    data["servers"]["devgraph"] = {
        "type": "stdio",
        "command": str(python_path),
        "args": list(MCP_SERVER_ARGS),
        "cwd": VSCODE_SERVER_CWD,
    }

    try:
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        console.print(f"[red][X] Error:[/red] could not write {escape(str(config_path))}: {escape(str(exc))}")
        return False

    console.print(f"[green][OK][/green] VS Code: registered 'devgraph' in {escape(str(config_path))}")
    return True


#: Claude Code scope DevGraph registers in: one registration serves every
#: project. A bare `claude mcp add` registers in local scope, which is tied to
#: the directory it ran in (the DevGraph checkout) and so serves no other repository.
CLAUDE_MCP_SCOPE = "user"


def _claude_mcp_add_line(python_path: Path) -> str:
    return f'claude mcp add -s {CLAUDE_MCP_SCOPE} devgraph -- "{python_path}" {" ".join(MCP_SERVER_ARGS)}'


def _claude_mcp_registration(claude_path: str, repo_root: Path) -> tuple[str | None, str]:
    """Where Claude Code has 'devgraph' registered, and `claude mcp get`'s output.

    The scope is "user", "local", "project", "unknown" (registered, but the
    output names no scope this recognises, or `claude mcp get` did not answer
    within 60 seconds) or None (not registered). Run from
    the checkout so a local registration made there by an older `mcp add` is
    seen, the same answer for `mcp add` and `mcp doctor` wherever they start.
    """
    try:
        # `mcp get` health-checks the server, which can hang
        result = subprocess.run(
            [claude_path, "mcp", "get", "devgraph"], cwd=str(repo_root), capture_output=True, text=True,
            timeout=60,
        )
    except subprocess.TimeoutExpired:
        return "unknown", "'claude mcp get devgraph' did not answer within 60s"
    if result.returncode != 0:
        return None, ""
    output = result.stdout if isinstance(result.stdout, str) else ""
    for line in output.splitlines():
        if line.strip().lower().startswith("scope:"):
            described = line.split(":", 1)[1].strip().lower()
            for scope in ("user", "local", "project"):
                if described.startswith(scope):
                    return scope, output
    return "unknown", output


def _wrong_scope_help(scope: str, repo_root: Path) -> str:
    """How to move a non-user 'devgraph' registration to user scope."""
    return (
        f"'devgraph' is registered with Claude Code in {scope} scope, which serves only "
        f"{'this checkout' if scope == 'local' else 'projects with that .mcp.json'}, not every repository. "
        f"To move it to user scope, run 'claude mcp remove devgraph -s {scope}' in {repo_root}, "
        "then 'devgraph mcp add'."
    )


def _registered_command(output: str) -> str | None:
    """The server command in `claude mcp get`'s output (its `Command:` line), or None."""
    for line in output.splitlines():
        if line.strip().lower().startswith("command:"):
            command = line.split(":", 1)[1].strip()
            # An output that puts the arguments on the same line
            marker = f" {' '.join(MCP_SERVER_ARGS)}"
            return command.split(marker, 1)[0].strip().strip('"') or None
    return None


def _registered_args(output: str) -> list[str]:
    """The server arguments in `claude mcp get`'s output (its `Args:` line)."""
    for line in output.splitlines():
        if line.strip().lower().startswith("args:"):
            return line.split(":", 1)[1].split()
    return []


def _same_venv(command: str, python_path: Path) -> bool:
    """Whether `command` is an interpreter of the same environment as
    `python_path`: the same folder (`python` and `python3` in one .venv are the
    same), compared as written, since every venv's python links to the same
    base interpreter."""
    def folder(path) -> str:
        return os.path.normcase(os.path.abspath(Path(path).parent))

    return folder(command) == folder(python_path)


def _is_python(command: str) -> bool:
    return Path(command).name.lower().startswith("python")


#: Re-registers a user-scope entry that names another checkout's Python.
MCP_REPLACE_HINT = "devgraph mcp add --replace"


def _stale_registration(output: str, python_path: Path) -> tuple[str, str] | None:
    """How the user-scope entry's command differs from this checkout's Python,
    as (kind, command), or None when it runs this checkout's environment.

    "missing": an absolute path to a Python that no longer exists (its
    checkout or .venv was moved or deleted), so Claude Code can't start the
    server. "other": another existing environment's Python. "custom": anything
    else, such as `uv`, `uvx`, `pipx` or a console script, which the user set
    up on purpose and DevGraph leaves alone. A command without a folder is
    looked up on PATH first.
    """
    command = _registered_command(output)
    if command is None:
        return None
    if not os.path.isabs(command):
        found = shutil.which(command)
        if found is None or not _is_python(found):
            return "custom", command
        command = found
    if _same_venv(command, python_path):
        return None
    if not _is_python(command):
        return "custom", command
    return ("other" if Path(command).exists() else "missing"), command


def _stale_help(kind: str, command: str, python_path: Path) -> str:
    if kind == "missing":
        return (
            f"'devgraph' is registered with Claude Code to run {command}, which no longer exists, so the "
            f"server can't start. To register this checkout ({python_path}) instead, run '{MCP_REPLACE_HINT}'."
        )
    if kind == "other":
        return (
            f"'devgraph' is registered with Claude Code to run another checkout's Python ({command}), not this "
            f"one ({python_path}). To switch to this checkout, run '{MCP_REPLACE_HINT}'."
        )
    return f"'devgraph' is registered with Claude Code to run {command}, a command set up outside DevGraph; left as it is."


def _replace_claude_registration(claude_path: str, python_path: Path, repo_root: Path, output: str) -> bool:
    """Swap the user-scope entry for this checkout's. Claude Code refuses a
    second entry of the same name, so the old one is removed first, and added
    back as it was when the new one can't be added."""
    old = [_registered_command(output) or "", *_registered_args(output)]
    console.print(f"\n[bold]Running:[/bold] claude mcp remove -s {CLAUDE_MCP_SCOPE} devgraph")
    removed = subprocess.run([claude_path, "mcp", "remove", "-s", CLAUDE_MCP_SCOPE, "devgraph"], cwd=str(repo_root))
    if removed.returncode != 0:
        return False
    console.print(f"\n[bold]Running:[/bold] {escape(_claude_mcp_add_line(python_path))}")
    added = subprocess.run(
        [claude_path, "mcp", "add", "-s", CLAUDE_MCP_SCOPE, "devgraph", "--", str(python_path), *MCP_SERVER_ARGS],
        cwd=str(repo_root),
    )
    if added.returncode == 0:
        return True
    restored = subprocess.run(
        [claude_path, "mcp", "add", "-s", CLAUDE_MCP_SCOPE, "devgraph", "--", *old], cwd=str(repo_root),
    )
    restore_note = "restored" if restored.returncode == 0 else "could not be restored"
    console.print(
        f"[red][X][/red] Claude Code: adding this checkout failed; the previous entry {restore_note}: "
        f"{escape(' '.join(old))}",
        soft_wrap=True,
    )
    return False


def _run_claude_mcp_add(claude_path: str, python_path: Path, repo_root: Path, replace: bool = False) -> bool:
    """Register 'devgraph' with Claude Code in user scope via `claude mcp add`.

    Skips an existing user-scope registration of this checkout. One that runs
    another checkout's Python is reported with the fix (failing when that
    Python no longer exists), or with `replace` swapped for this checkout's.
    A command set up outside DevGraph (`uvx`, a console script) is left
    alone. A local- or project-scope one is reported with how to move it, and
    nothing is added: Claude Code prefers it over a user-scope entry in that
    folder.
    """
    scope, output = _claude_mcp_registration(claude_path, repo_root)
    if scope == "user":
        stale = _stale_registration(output, python_path)
        if stale is None:
            console.print("[green][OK][/green] Claude Code: 'devgraph' already registered")
            return True
        kind, command = stale
        if replace and kind != "custom":
            return _replace_claude_registration(claude_path, python_path, repo_root, output)
        marker = {"missing": "[red][X][/red]", "other": "[yellow][!][/yellow]"}.get(kind, "[green][OK][/green]")
        console.print(f"{marker} {escape(_stale_help(kind, command, python_path))}", soft_wrap=True)
        return kind != "missing"
    if scope == "unknown":
        # registered in a scope this can't read, or `mcp get` timed out: leave it alone
        console.print(f"[yellow][!][/yellow] Claude Code: not adding 'devgraph'; its registration is unclear: {escape(output.strip())}", soft_wrap=True)
        return True
    if scope is not None:
        console.print(f"[yellow][!][/yellow] {escape(_wrong_scope_help(scope, repo_root))}", soft_wrap=True)
        return False
    console.print(f"\n[bold]Running:[/bold] {escape(_claude_mcp_add_line(python_path))}")
    result = subprocess.run(
        [claude_path, "mcp", "add", "-s", CLAUDE_MCP_SCOPE, "devgraph", "--", str(python_path), *MCP_SERVER_ARGS],
        cwd=str(repo_root),
    )
    return result.returncode == 0


mcp_app = typer.Typer(help="Manage DevGraph's MCP registration with Claude Code.")
app.add_typer(mcp_app, name="mcp")


@mcp_app.command(name="add")
def mcp_add(
    replace: bool = typer.Option(
        False, "--replace",
        help="Replace a user-scope registration that runs another checkout's Python (or one that no longer exists).",
    ),
) -> None:
    """Register DevGraph as an MCP server for every Claude Code project (runs 'claude mcp add -s user')."""
    claude_path = shutil.which("claude")
    if claude_path is None:
        console.print("[red][X] Error:[/red] 'claude' not found on PATH")
        raise typer.Exit(code=1)
    if not _run_claude_mcp_add(claude_path, resolve_venv_python(), resolve_repo_root(), replace=replace):
        raise typer.Exit(code=1)


@mcp_app.command(name="remove")
def mcp_remove() -> None:
    """Unregister DevGraph's user-scope MCP server from Claude Code (runs 'claude mcp remove -s user')."""
    claude_path = shutil.which("claude")
    if claude_path is None:
        console.print("[red][X] Error:[/red] 'claude' not found on PATH")
        raise typer.Exit(code=1)
    result = subprocess.run([claude_path, "mcp", "remove", "-s", CLAUDE_MCP_SCOPE, "devgraph"])
    if result.returncode != 0:
        raise typer.Exit(code=1)
    console.print("[green][OK][/green] Removed 'devgraph' from Claude Code")


@mcp_app.command(name="doctor")
def mcp_doctor() -> None:
    """Diagnose the DevGraph <-> Claude Code MCP registration."""
    any_failed = False

    claude_path = shutil.which("claude")
    if claude_path is None:
        console.print("[red][X][/red] 'claude' CLI not found on PATH")
        any_failed = True
    else:
        console.print(f"[green][OK][/green] claude CLI at {escape(claude_path)}")
        repo_root = resolve_repo_root()
        scope, output = _claude_mcp_registration(claude_path, repo_root)
        stale = _stale_registration(output, resolve_venv_python()) if scope == "user" else None
        if stale is not None:
            kind, command = stale
            marker = {"missing": "[red][X][/red]", "other": "[yellow][!][/yellow]"}.get(kind, "[green][OK][/green]")
            console.print(f"{marker} {escape(_stale_help(kind, command, resolve_venv_python()))}", soft_wrap=True)
            console.print(escape(output.strip()))
            any_failed = any_failed or kind == "missing"
        elif scope in ("user", "unknown"):
            console.print(f"[green][OK][/green] 'devgraph' registered{' (user scope)' if scope == 'user' else ''}")
            console.print(escape(output.strip()))
        elif scope is not None:
            console.print(f"[red][X][/red] {escape(_wrong_scope_help(scope, repo_root))}", soft_wrap=True)
            any_failed = True
        else:
            console.print("[red][X][/red] 'devgraph' not registered (run 'devgraph mcp add')")
            any_failed = True

    try:
        from devgraph.mcp.server import build_server  # noqa: F401

        console.print("[green][OK][/green] devgraph.mcp.server imports cleanly")
    except Exception as e:
        console.print(f"[red][X] Import failed:[/red] {escape(str(e))}")
        any_failed = True

    if any_failed:
        raise typer.Exit(code=1)
    console.print("[green]All checks passed.[/green]")


@app.command(name="client-config")
def client_config(
    claude_mcp_add_only: bool = typer.Option(
        False, "--claude-mcp-add-only", help="Print just the 'claude mcp add' one-liner."
    ),
    run: bool = typer.Option(
        False, "--run", help="Execute registration for the selected --target(s) (opt-in; print-only is the default)."
    ),
    target: str = typer.Option(
        "both", "--target", help="Which client(s) to print/run registration for: 'claude', 'vscode', or 'both'."
    ),
) -> None:
    """Print (or optionally run) the MCP registration command for this machine's checkout.

    Resolves sys.executable and the repo root so the output is portable across
    machines instead of hardcoding a literal path — copy/paste this into any
    client repo's docs instead of a fixed path that only works on one machine.
    """
    if target not in ("claude", "vscode", "both"):
        console.print(f"[red][X] Error:[/red] --target must be 'claude', 'vscode', or 'both' (got '{escape(target)}')")
        raise typer.Exit(code=1)

    python_path = resolve_venv_python()
    repo_root = resolve_repo_root()
    mcp_add_line = _claude_mcp_add_line(python_path)
    want_claude = target in ("claude", "both")
    want_vscode = target in ("vscode", "both")

    if claude_mcp_add_only:
        console.print(escape(mcp_add_line), soft_wrap=True)
    else:
        console.print("## Connect DevGraph as an MCP server\n")
        console.print(f"- **command**: {escape(str(python_path))}")
        console.print(f"- **args**: {' '.join(MCP_SERVER_ARGS)}")
        console.print("- **cwd**: the repository you are working in (VS Code: ${workspaceFolder})\n")
        if want_claude:
            console.print("```bash")
            console.print(escape(mcp_add_line), soft_wrap=True)
            console.print("```")
        if want_vscode:
            console.print(f"\nVS Code (user mcp.json at {escape(str(_vscode_mcp_config_path()))}):")
            console.print("```json")
            console.print(escape(json.dumps(
                {"servers": {"devgraph": {
                    "type": "stdio",
                    "command": str(python_path),
                    "args": list(MCP_SERVER_ARGS),
                    "cwd": VSCODE_SERVER_CWD,
                }}},
                indent=2,
            )))
            console.print("```")

    if run:
        any_failed = False
        if want_claude:
            claude_path = shutil.which("claude")
            if claude_path is None:
                console.print("[red][X] Error:[/red] 'claude' not found on PATH; skipping Claude Code registration")
                any_failed = True
            elif not _run_claude_mcp_add(claude_path, python_path, repo_root):
                any_failed = True
        if want_vscode:
            if not _register_vscode(python_path):
                any_failed = True
        if any_failed:
            raise typer.Exit(code=1)


@app.command()
def version() -> None:
    """Print the installed DevGraph version."""
    try:
        ver = importlib.metadata.version("devgraph")
    except importlib.metadata.PackageNotFoundError:
        # Fallback: read pyproject.toml
        try:
            repo_root = resolve_repo_root()
            pyproject = repo_root / "pyproject.toml"
            if pyproject.exists():
                import tomllib
                data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
                ver = data.get("project", {}).get("version", "unknown")
            else:
                ver = "unknown"
        except Exception:
            ver = "unknown"
    console.print(escape(str(ver)))


@app.command()
def dashboard(
    open_browser: bool = typer.Option(
        True, "--open/--no-open", help="Open the dashboard in the default browser."
    ),
    url_only: bool = typer.Option(
        False, "--url-only", help="Just print the dashboard URL, don't open."
    ),
) -> None:
    """Open the DevGraph dashboard in the default browser, or print its URL."""
    settings = get_settings()
    url = dashboard_url(settings)

    # Check tray liveness
    liveness = _tray_liveness_text(settings)
    if liveness != "running":
        console.print("[yellow]Dashboard may not be running[/yellow] (tray app is not alive)")
        console.print("  Start it with: devgraph tray start")

    if url_only:
        console.print(escape(url))
    elif open_browser:
        found = probe_dashboard(url)
        if found == "outdated":
            console.print(f"[yellow]An older DevGraph agent is serving the dashboard;[/yellow] {escape(_OUTDATED_AGENT_HINT)}")
        if found == "other":
            console.print(
                f"[red][X] Port {escape(str(settings.dashboard_port))} is held by another program,[/red] not DevGraph's "
                f"dashboard; not opening it. {escape(_dashboard_port_hint(settings))}."
            )
            raise typer.Exit(code=1)
        console.print(f"Opening {escape(url)} ...")
        webbrowser.open(url)
    else:
        console.print(escape(url))


@app.command()
def stats(
    repo_id: Optional[str] = typer.Argument(
        None, help="Repository ID. Omit for aggregate stats across all registered repos."
    ),
    as_json: bool = typer.Option(
        False, "--json", help="Output as JSON instead of a table."
    ),
) -> None:
    """Print summary statistics for one or all registered repositories."""
    settings = get_settings()
    engine = GraphEngine(settings.neo4j_uri, settings.neo4j_user, settings.neo4j_password)
    try:
        engine.verify_connectivity()
    except Exception as e:
        console.print(f"[red][X] Neo4j not reachable:[/red] {escape(str(e))}")
        raise typer.Exit(code=1)

    try:
        if repo_id:
            registry = _get_registry()
            try:
                if registry.get(repo_id) is None:
                    console.print(f"[red][X] Error:[/red] no such repo_id: {escape(repo_id)}")
                    raise typer.Exit(code=1)
            finally:
                registry.close()

            data = dashboard_queries.summary_counts(engine, repo_id)
            total_nodes = sum(data["nodes_by_label"].values())
            total_rels = sum(data["relationships_by_type"].values())
        else:
            registry = _get_registry()
            try:
                registered_ids = [r.repo_id for r in registry.list_repos()]
            finally:
                registry.close()
            data = dashboard_queries.total_counts(engine, registered_ids)
            total_nodes = sum(data["nodes_by_label"].values())
            total_rels = sum(data["relationships_by_type"].values())

        if as_json:
            console.print_json(json.dumps({
                "total_nodes": total_nodes,
                "total_relationships": total_rels,
                **data,
            }))
        else:
            console.print(f"\n[bold]Stats{escape(' for ' + repo_id, before_tag=True) if repo_id else ''}[/bold]")
            console.print(f"  Total nodes: {total_nodes}")
            console.print(f"  Total relationships: {total_rels}")

            if data["nodes_by_label"]:
                node_table = Table(title="Nodes by Label")
                node_table.add_column("Label", style="cyan")
                node_table.add_column("Count", style="green")
                for label, count in sorted(data["nodes_by_label"].items()):
                    node_table.add_row(escape(label), str(count))
                console.print(node_table)

            if data["relationships_by_type"]:
                rel_table = Table(title="Relationships by Type")
                rel_table.add_column("Type", style="cyan")
                rel_table.add_column("Count", style="green")
                for rtype, count in sorted(data["relationships_by_type"].items()):
                    rel_table.add_row(escape(rtype), str(count))
                console.print(rel_table)
    finally:
        engine.close()


@app.command()
def info(
    repo_id: str,
    as_json: bool = typer.Option(
        False, "--json", help="Output as JSON instead of a table."
    ),
) -> None:
    """Show detailed information about a registered repository."""
    settings = get_settings()
    registry = _get_registry()
    try:
        repo = registry.get(repo_id)
        if not repo:
            console.print(f"[red][X] Error:[/red] no such repo_id: {escape(repo_id)}")
            raise typer.Exit(code=1)

        # Node count from Neo4j; None (shown as unknown, never 0) when it can't be read.
        node_count: int | None = None
        engine = GraphEngine(settings.neo4j_uri, settings.neo4j_user, settings.neo4j_password)
        try:
            node_count = dashboard_queries.count_nodes(engine, repo_id)
        except Exception:
            pass
        finally:
            engine.close()
        path_problem = repo_root_problem(repo.path)

        # Git status
        git_status: dict[str, Any] = {}
        try:
            from devgraph.dashboard.git_info import TFVC_STATUS, get_git_status
            git_status = TFVC_STATUS if repo.source_control == "tfvc" else get_git_status(repo.path)
        except Exception:
            pass

        # Issues
        issues_path = settings.registry_db_path.parent / "repo_issues.json"
        repo_issues: dict[str, str] = {}
        if issues_path.exists():
            try:
                repo_issues = json.loads(issues_path.read_text(encoding="utf-8"))
            except Exception:
                pass

        if as_json:
            console.print_json(json.dumps({
                "repo_id": repo.repo_id,
                "path": str(repo.path),
                "active": repo.active,
                "watch_enabled": repo.watch_enabled,
                "last_indexed": repo.last_indexed,
                "last_indexed_commit": repo.last_indexed_commit,
                "source_control": repo.source_control,
                "docs_path": repo.docs_path,
                "mentions_enabled": repo.mentions_enabled,
                "pr_source_enabled": repo.pr_source_enabled,
                "issue_source_enabled": repo.issue_source_enabled,
                "node_count": node_count,
                "path_missing": path_problem is not None,
                "git_branch": git_status.get("branch"),
                "uncommitted_changes": len(git_status.get("uncommitted", [])),
                "issue": repo_issues.get(repo_id),
            }, default=str))
        else:
            console.print(f"\n[bold]Repository: {escape(repo.repo_id, before_tag=True)}[/bold]")
            console.print(f"  Path: {escape(str(repo.path))}")
            if path_problem:
                console.print(f"  [red]Path missing:[/red] repository folder {escape(path_problem)}")
            console.print(f"  Active: {'[OK]' if repo.active else '[X]'}")
            console.print(f"  Watch: {'[OK]' if repo.watch_enabled else '[X]'}")
            console.print(f"  Last indexed: {escape(str(repo.last_indexed or '-'))}")
            console.print(f"  Source control: {escape(str(repo.source_control))}")
            console.print(f"  Last indexed commit: {escape(str(repo.last_indexed_commit or '-'))}")
            console.print(f"  Docs path: {escape(str(repo.docs_path or '(not set)'))}")
            console.print(f"  Mentions: {'[OK]' if repo.mentions_enabled else '[X]'}")
            console.print(f"  PR source: {'[OK]' if repo.pr_source_enabled else '[X]'}")
            console.print(f"  Issue source: {'[OK]' if repo.issue_source_enabled else '[X]'}")
            console.print(f"  Nodes in graph: {'unknown (Neo4j unreachable)' if node_count is None else node_count}")
            console.print(f"  Git branch: {escape(str(git_status.get('branch', '-')))}")
            uncommitted = git_status.get("uncommitted", [])
            console.print(f"  Uncommitted changes: {len(uncommitted)}")
            if uncommitted:
                for entry in uncommitted[:10]:
                    console.print(f"    {escape(str(entry['state'])):>10}  {escape(str(entry['path']))}")
                if len(uncommitted) > 10:
                    console.print(f"    ... and {len(uncommitted) - 10} more")
            issue = repo_issues.get(repo_id)
            if issue:
                console.print(f"  [yellow]Issue:[/yellow] {escape(str(issue))}")
    finally:
        registry.close()


def _git_pull_command(remote_branch: str) -> list[str]:
    """Build a pull command from the CLI's REMOTE/BRANCH value."""
    remote, separator, branch = remote_branch.partition("/")
    if not separator or not remote or not branch:
        raise ValueError("update branch must use REMOTE/BRANCH format")
    return ["git", "pull", "--ff-only", remote, branch]


_UPDATE_WAIT_PID = "DEVGRAPH_UPDATE_WAIT_PID"


@app.command()
def update(
    force: bool = typer.Option(
        False, "--force", help="Allow update with a dirty working tree (stash first)."
    ),
    branch: str = typer.Option(
        "origin/master", "--branch", help="Remote branch to pull from."
    ),
) -> None:
    """Pull latest from git, reinstall dependencies, and verify.

    Port of scripts/update.ps1 into Python. Runs git pull --ff-only,
    reinstalls the editable package (`uv sync` in a uv environment, else
    pip), runs doctor, and restarts the tray if it was running, even when
    the reinstall or doctor fails.
    """
    if _hand_off_update_from_launcher():
        return
    wait_pid = os.environ.pop(_UPDATE_WAIT_PID, None)
    if wait_pid and not _wait_for_process_exit(int(wait_pid)):
        console.print("[red][X] devgraph.exe is still running, so it can't be replaced.[/red] Close it and run the update again.")
        raise typer.Exit(code=1)
    repo_root = resolve_repo_root()
    python_path = resolve_venv_python()
    reinstall = _reinstall_command(Path(sys.prefix), python_path)

    # 1. Check working tree. uv sync writes uv.lock, which the repository
    # does not track, so an untracked uv.lock is not a local change.
    if not force:
        result = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(repo_root), capture_output=True, text=True,
        )
        changes = [line for line in result.stdout.splitlines() if line.strip() and line.strip() != "?? uv.lock"]
        if changes:
            console.print("[red][X] Local changes present[/red] — commit, stash, or use --force.")
            console.print(escape("\n".join(changes)))
            raise typer.Exit(code=1)

    # 2. Check tray liveness
    settings = get_settings()
    was_running = _tray_liveness_text(settings) == "running"
    if was_running:
        console.print("[yellow]Tray app is running — will restart after update.[/yellow]")

    # 3. Pull
    console.print("[bold]Pulling latest...[/bold]")
    try:
        pull_command = _git_pull_command(branch)
    except ValueError as exc:
        console.print(f"[red][X] {escape(str(exc), before_tag=True)}[/red]")
        raise typer.Exit(code=2) from exc
    result = subprocess.run(
        pull_command, cwd=str(repo_root), capture_output=True, text=True,
    )
    if result.returncode != 0:
        console.print(f"[red][X] git pull failed:[/red] {escape(result.stderr.strip())}")
        raise typer.Exit(code=1)
    console.print(f"[green][OK][/green] {escape(result.stdout.strip())}")

    # 4. Stop tray if running
    if was_running:
        console.print("[bold]Stopping tray app...[/bold]")
        subprocess.run(
            [str(python_path), "-P", "-m", "devgraph.cli.main", "tray", "stop"],
            cwd=str(repo_root),
        )

    try:
        # 5. Reinstall
        console.print(f"[bold]Reinstalling dependencies[/bold] ({escape(' '.join(reinstall[1:3]))})...")
        # UV_PROJECT_ENVIRONMENT: sync the environment DevGraph runs from,
        # not a fresh .venv, when that is somewhere else
        result = subprocess.run(
            reinstall, cwd=str(repo_root), capture_output=True, text=True,
            env={**os.environ, "UV_PROJECT_ENVIRONMENT": sys.prefix},
        )
        if result.returncode != 0:
            console.print(f"[red][X] {escape(' '.join(reinstall[1:3]))} failed:[/red] {escape(result.stderr.strip())}")
            raise typer.Exit(code=1)
        console.print("[green][OK][/green] Dependencies reinstalled.")

        # 6. Doctor
        console.print("[bold]Verifying environment...[/bold]")
        result = subprocess.run(
            [str(python_path), "-P", "-m", "devgraph.cli.main", "doctor"],
            cwd=str(repo_root), capture_output=True, text=True,
        )
        if result.returncode != 0:
            console.print("[red]doctor reported issues:[/red]")
            console.print(escape(result.stdout))
            raise typer.Exit(code=1)
        console.print("[green][OK][/green] All checks passed.")
    finally:
        # 7. Restart the tray this command stopped, whatever happened above:
        # a failed reinstall used to leave it stopped.
        if was_running:
            console.print("[bold]Restarting tray app...[/bold]")
            subprocess.run(
                [str(python_path), "-P", "-m", "devgraph.cli.main", "tray", "start"],
                cwd=str(repo_root),
            )

    console.print("[green]Update complete.[/green]")


def _running_from_windows_launcher() -> bool:
    """True when this process was started through `devgraph.exe` on Windows.

    The launcher passes its own path as `sys.argv[0]`, with the `.exe` dropped.
    """
    if os.name != "nt":
        return False
    argv0 = Path(sys.argv[0])
    return argv0.suffix.lower() in ("", ".exe") and argv0.with_suffix(".exe").is_file()


def _wait_for_process_exit(pid: int, timeout_s: float = 120.0) -> bool:
    """True once `pid` has exited (or is already gone); False on timeout."""
    import ctypes

    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    synchronize = 0x00100000
    handle = kernel32.OpenProcess(synchronize, False, pid)
    if not handle:
        return True
    try:
        return kernel32.WaitForSingleObject(handle, int(timeout_s * 1000)) == 0
    finally:
        kernel32.CloseHandle(handle)


def _hand_off_update_from_launcher() -> bool:
    """Windows won't let pip replace a running `devgraph.exe`: the reinstall
    fails with WinError 32 halfway and leaves the package uninstalled. So
    `update` run through the exe starts itself again as `python -m` and exits
    (the exe's launcher then exits too); the new process waits for that exit
    before it reinstalls. Returns True when the caller should stop.
    """
    if os.environ.get(_UPDATE_WAIT_PID):
        return False
    if not _running_from_windows_launcher():
        return False
    env = {**os.environ, _UPDATE_WAIT_PID: str(os.getppid())}
    subprocess.Popen([str(resolve_venv_python()), "-m", "devgraph.cli.main", *sys.argv[1:]], env=env)
    console.print("Continuing the update in a new process so the running devgraph.exe can be replaced...")
    return True


def _reinstall_command(venv: Path, python_path: Path) -> list[str]:
    """How `update` reinstalls DevGraph into the environment at `venv`.

    `uv sync --extra dev` when uv created it (its pyvenv.cfg has a `uv`
    line; such an environment has no pip) and uv is on PATH, else
    `python -m pip install -e .[dev]`.
    """
    uv = shutil.which("uv")
    try:
        cfg = (venv / "pyvenv.cfg").read_text(encoding="utf-8")
    except OSError:
        cfg = ""
    made_by_uv = any(line.split("=", 1)[0].strip() == "uv" for line in cfg.splitlines())
    if uv and made_by_uv:
        return [uv, "sync", "--extra", "dev"]
    return [str(python_path), "-m", "pip", "install", "-e", ".[dev]"]


class _ConfigGroup(TyperGroup):
    """`devgraph config` once took a setting name positionally; point that
    old form at `config settings` instead of a bare "No such command"."""

    def resolve_command(self, ctx: typer.Context, args: list[str]):  # type: ignore[override]
        if args and args[0] not in self.commands and not args[0].startswith("-"):
            from devgraph.config.settings import Settings

            if args[0] in Settings.model_fields:
                ctx.fail(
                    f"'{args[0]}' is a setting, not a subcommand: use "
                    f"`devgraph config settings {args[0]}`"
                )
        return super().resolve_command(ctx, args)


config_app = typer.Typer(
    cls=_ConfigGroup,
    invoke_without_command=True,
    help="View DevGraph settings, inspect and scaffold a repository's devgraph.schema.yaml, or enable/disable a repository's project config.",
)
app.add_typer(config_app, name="config")

# Substrings that mark a setting as secret: masked wherever settings are shown.
_SECRET_MARKERS = ("password", "secret", "token")


def _is_secret_setting(name: str) -> bool:
    return any(marker in name.lower() for marker in _SECRET_MARKERS)


def _shown_value(name: str, value: Any) -> Any:
    if _is_secret_setting(name):
        return "****" if value else "(empty)"
    return value


def _show_settings(key: str | None, show_defaults: bool, as_json: bool) -> None:
    """The settings view behind `devgraph config` and `devgraph config settings`."""
    settings = get_settings()

    fields: list[tuple[str, Any, Any]] = []
    model_fields = type(settings).model_fields
    for field_name in model_fields:
        field_info = model_fields[field_name]
        fields.append((field_name, getattr(settings, field_name), field_info.get_default(call_default_factory=True)))

    if key:
        fields = [(n, v, d) for n, v, d in fields if n == key]
        if not fields:
            console.print(f"[red][X] Unknown setting:[/red] {escape(key)}")
            raise typer.Exit(code=1)

    if as_json:
        data = {n: _shown_value(n, v) for n, v, _ in fields}
        console.print_json(json.dumps(data, default=str))
        return

    table = Table(title="DevGraph Configuration")
    table.add_column("Key", style="cyan")
    table.add_column("Value", style="green")
    if show_defaults:
        table.add_column("Default", style="yellow")
    for field_name, value, default in fields:
        row = [field_name, escape(str(_shown_value(field_name, value)))]
        if show_defaults:
            row.append(escape(str(_shown_value(field_name, default))))
        table.add_row(*row)
    console.print(table)


@config_app.callback()
def config(
    ctx: typer.Context,
    show_defaults: bool = typer.Option(False, "--show-defaults", help="Also show the default value for each setting."),
    as_json: bool = typer.Option(False, "--json", help="Output as JSON."),
) -> None:
    """With no subcommand, show DevGraph's settings (same as `config settings`)."""
    if ctx.invoked_subcommand is not None:
        if as_json or show_defaults:
            ctx.fail("--json/--show-defaults go after the subcommand, e.g. `devgraph config show --json`")
        return
    _show_settings(None, show_defaults, as_json)


@config_app.command("settings")
def config_settings(
    key: Optional[str] = typer.Argument(None, help="Setting key to show (e.g. 'neo4j_uri'). Omit to show all."),
    show_defaults: bool = typer.Option(False, "--show-defaults", help="Also show the default value for each setting."),
    as_json: bool = typer.Option(False, "--json", help="Output as JSON."),
) -> None:
    """Show DevGraph's settings, or one setting. Secrets are masked."""
    _show_settings(key, show_defaults, as_json)


def _repo_dir(repo: Path) -> Path:
    """`--repo` as an absolute directory, or exit 1 with a plain message."""
    root = repo.expanduser().resolve()
    if not root.is_dir():
        console.print(f"[red][X] Error:[/red] {escape(str(root))} is not a directory")
        raise typer.Exit(code=1)
    return root


def _registered_repos() -> list[Any]:
    """Every registered repository; [] when there is no registry yet (it is not created)."""
    if not get_settings().registry_db_path.exists():
        return []
    registry = _get_registry()
    try:
        return registry.list_repos()
    finally:
        registry.close()


def _containing_repo(repos: list[Any], target: Path) -> Any | None:
    """The deepest of `repos` whose root contains `target` (as the MCP session scope is chosen)."""
    best = None
    for repo in repos:
        root = Path(repo.path).expanduser().resolve()
        if is_within_directory(target, root):
            if best is None or len(root.parts) > len(Path(best.path).expanduser().resolve().parts):
                best = repo
    return best


def _default_repo_root() -> tuple[Path, bool]:
    """The scope when no `--repo` is given: the deepest active registered repository
    containing the current directory, else the current directory. Also: was one found."""
    cwd = _repo_dir(Path("."))
    match = _containing_repo([r for r in _registered_repos() if r.active], cwd)
    return (_repo_dir(Path(match.path)), True) if match is not None else (cwd, False)


def _git_toplevel(directory: Path) -> Path | None:
    """`git rev-parse --show-toplevel` from `directory`; None outside a git
    repository or without git installed."""
    try:
        top = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"], cwd=str(directory), capture_output=True, text=True,
        )
    except OSError:
        return None
    return Path(top.stdout.strip()).resolve() if top.returncode == 0 and top.stdout.strip() else None


@config_app.command("eject")
def config_eject(
    repo: Optional[Path] = typer.Option(
        None, "--repo",
        help="Repository root (default: the git repository containing the current directory when it is "
        "not registered or nests inside a registered one, else the registered repository, else the current directory).",
    ),
) -> None:
    """Write a commented starter devgraph.schema.yaml. Never overwrites an existing file."""
    from devgraph.config.project_schema import project_schema_path, starter_schema_text

    if repo is not None:
        root = _repo_dir(repo)
    else:
        root, registered = _default_repo_root()
        # The git repository containing the current directory, where
        # registering it will read the file, when no registered repository
        # contains it or it is a repository nested deeper inside one.
        top = _git_toplevel(_repo_dir(Path(".")))
        if top is not None and (not registered or (top != root and is_within(top, root))):
            root = top
    path = project_schema_path(root)
    try:
        # Exclusive create: also refuses a symlink or a file that appeared
        # after any check we could have made.
        with open(path, "x", encoding="utf-8") as handle:
            handle.write(starter_schema_text())
    except FileExistsError:
        console.print(
            f"[red][X] Error:[/red] {escape(str(path))} already exists; eject never overwrites a "
            f"project schema. Edit it, or move it aside and eject again."
        )
        raise typer.Exit(code=1)
    console.print(f"[green][OK][/green] Wrote {escape(str(path))}")
    console.print("  Edit it, then run `devgraph config validate` and `devgraph rescan <repo_id>`.")


def _set_project_config(repo_id: str, enabled: bool) -> None:
    word = "enabled" if enabled else "disabled"
    registry = _get_registry()
    try:
        repo = registry.get(repo_id)
        if repo is None:
            console.print(f"[red][X] Error:[/red] no such repo_id: {escape(repo_id)}")
            raise typer.Exit(code=1)
        if repo.project_config_enabled == enabled:
            console.print(f"Project config for {escape(repo_id)} is already {word}.")
            return
        registry.set_project_config_enabled(repo_id, enabled)
    finally:
        registry.close()
    console.print(f"[green][OK][/green] Project config {word} for {escape(repo_id)}.")
    for note in _project_config_notes(repo_id):
        console.print(f"  {escape(note)}")


@config_app.command("enable")
def config_enable(repo_id: str = typer.Argument(..., help="Registered repo id.")) -> None:
    """Use the repository's devgraph.schema.yaml and devgraph.tools.yaml (the default)."""
    _set_project_config(repo_id, True)


@config_app.command("disable")
def config_disable(repo_id: str = typer.Argument(..., help="Registered repo id.")) -> None:
    """Ignore the repository's devgraph.schema.yaml and devgraph.tools.yaml, as if they did not exist.

    The files stay on disk. Use it to compare behaviour with and without them.
    """
    _set_project_config(repo_id, False)


def _schema_report(repo_root: Path | None) -> dict[str, Any]:
    """The effective schema and where each entry comes from.

    `repo_root=None` reports the built-in schema alone. Raises
    ProjectSchemaError for an unreadable or invalid project file.
    """
    from devgraph.config.project_schema import (
        SCHEMA_FILENAME,
        load_project_schema,
        project_schema_path,
        resolve_declaration,
    )
    from devgraph.config.project_switch import project_config_enabled
    from devgraph.graph.schema import BUILTIN_LABELS, RELATIONSHIP_TYPES

    from devgraph.config.global_schema import GLOBAL_SCHEMA_FILENAME, load_global_schema, merge_declarations

    enabled = True if repo_root is None else project_config_enabled(repo_root)
    declaration = None if repo_root is None else load_project_schema(repo_root)
    origin = None if repo_root is None else str(project_schema_path(repo_root))
    global_declaration = load_global_schema()
    effective = resolve_declaration(
        merge_declarations(global_declaration, declaration, origin=origin or SCHEMA_FILENAME), origin=origin or SCHEMA_FILENAME
    )
    inherits = effective.extends == "default"
    project_names = set() if declaration is None else (
        {n.label for n in declaration.node_types} | {r.type for r in declaration.relationships}
    )

    def entry_origin(name: str) -> str:
        return SCHEMA_FILENAME if name in project_names or global_declaration is None else GLOBAL_SCHEMA_FILENAME

    node_types: list[dict[str, Any]] = [
        {"label": label, "origin": "built-in", "key": None, "color": None} for label in (BUILTIN_LABELS if inherits else ())
    ]
    node_types += [
        {"label": n.label, "origin": entry_origin(n.label), "key": list(n.key), "color": n.color} for n in effective.node_types
    ]
    relationships: list[dict[str, Any]] = [
        {"type": rel, "origin": "built-in", "from": None, "to": None, "provider": "builtin", "color": None}
        for rel in (RELATIONSHIP_TYPES if inherits else ())
    ]
    relationships += [
        {"type": r.type, "origin": entry_origin(r.type), "from": r.from_, "to": r.to, "provider": r.provider, "color": r.color}
        for r in effective.relationships
    ]
    if repo_root is None:
        status = "global"
    elif not enabled:
        status = "disabled"
    else:
        status = "absent" if declaration is None else "valid"
    return {
        "repo": None if repo_root is None else str(repo_root),
        "project_config": None if repo_root is None else ("enabled" if enabled else "disabled"),
        "schema_file": origin if declaration is not None else None,
        "status": status,
        "extends": effective.extends,
        "node_types": node_types,
        "relationships": relationships,
    }


def _global_tools_report(repo_root: Path | None) -> dict[str, Any]:
    """The global tools store for `config show`, with the ones a project tool overrides. Raises ProjectToolsError."""
    from devgraph.config.global_tools import global_tools_path, load_global_tools
    from devgraph.config.project_switch import project_config_enabled
    from devgraph.config.project_tools import load_project_tools

    declared = load_global_tools()
    if declared is None:
        return {"status": "absent", "tools_file": None, "tools": []}
    project = None
    if repo_root is not None and project_config_enabled(repo_root):
        project = load_project_tools(repo_root)
    overriding = {tool.name for tool in project.tools} if project else set()
    return {
        "status": "valid",
        "tools_file": str(global_tools_path()),
        "tools": [
            {"name": tool.name, "description": tool.description, "overridden": tool.name in overriding}
            for tool in declared.tools
        ],
    }


def _tools_report(repo_root: Path) -> dict[str, Any]:
    """A repository's project tools for `config show`. Raises ProjectToolsError."""
    from devgraph.config.project_switch import project_config_enabled
    from devgraph.config.project_tools import load_project_tools, tools_file_path

    if not project_config_enabled(repo_root):
        return {"status": "disabled", "tools_file": None, "tools": []}
    declared = load_project_tools(repo_root)
    if declared is None:
        return {"status": "absent", "tools_file": None, "tools": []}
    return {
        "status": "valid",
        "tools_file": str(tools_file_path(repo_root)),
        "tools": [
            {
                "name": tool.name,
                "description": tool.description,
                "parameters": [
                    {"name": p.name, "type": p.type, "required": p.required, "default": p.default}
                    for p in tool.parameters
                ],
                "max_rows": tool.max_rows,
                "timeout_s": tool.timeout_s,
            }
            for tool in declared.tools
        ],
    }


@config_app.command("show")
def config_show(
    ctx: typer.Context,
    repo: Optional[Path] = typer.Option(None, "--repo", help="Repository root (default: current directory)."),
    global_only: bool = typer.Option(False, "--global", help="Show only DevGraph's built-in schema and the global schema store."),
    as_json: bool = typer.Option(False, "--json", help="Output as JSON."),
) -> None:
    """Show the effective graph schema for a repository and where each entry comes from.

    Built-in node types are keyed by DevGraph's own identity rules (JSON `key: null`).
    Also shows the repository's project tools.
    """
    from devgraph.config.project_schema import SCHEMA_FILENAME, ProjectSchemaError
    from devgraph.config.project_tools import TOOLS_FILENAME, ProjectToolsError

    if global_only and repo is not None:
        ctx.fail("use either --global or --repo, not both")
    root = None if global_only else (_repo_dir(repo) if repo is not None else _default_repo_root()[0])
    try:
        report = _schema_report(root)
    except ProjectSchemaError as exc:
        console.print(f"[red][X] Invalid project schema:[/red] {escape(str(exc))}")
        raise typer.Exit(code=1)

    if root is None:
        report["tools"] = None
    else:
        try:
            report["tools"] = _tools_report(root)
        except ProjectToolsError as exc:
            console.print(f"[red][X] Invalid project tools:[/red] {escape(str(exc))}")
            raise typer.Exit(code=1)

    try:
        report["global_tools"] = _global_tools_report(root)
    except ProjectToolsError as exc:
        console.print(f"[red][X] Invalid global tools:[/red] {escape(str(exc))}")
        raise typer.Exit(code=1)

    if as_json:
        typer.echo(json.dumps(report, indent=2))
        return

    if report["status"] == "global":
        console.print("Built-in schema (no global config file yet)")
    elif report["status"] == "disabled":
        console.print(
            f"{escape(report['repo'])}: project config disabled — built-in schema "
            f"(`devgraph config enable {escape(_registered_repo_id(root))}` to use {SCHEMA_FILENAME})"
        )
    elif report["status"] == "absent":
        console.print(f"{escape(report['repo'])}: no {SCHEMA_FILENAME} — built-in schema")
    else:
        console.print(f"{escape(report['repo'])}: {escape(report['schema_file'])} (valid, extends: {escape(str(report['extends']))})")

    nodes = Table(title="Node types")
    nodes.add_column("Label", style="cyan")
    nodes.add_column("Origin")
    nodes.add_column("Key")
    nodes.add_column("Colour")
    for node in report["node_types"]:
        nodes.add_row(
            escape(node["label"]), escape(node["origin"]), escape(", ".join(node["key"])) if node["key"] else "built-in identity",
            escape(node["color"] or "\u2014"),
        )
    console.print(nodes)

    rels = Table(title="Relationships")
    rels.add_column("Type", style="cyan")
    rels.add_column("From")
    rels.add_column("To")
    rels.add_column("Provider")
    rels.add_column("Origin")
    rels.add_column("Colour")
    for rel in report["relationships"]:
        rels.add_row(
            escape(rel["type"]), escape(rel["from"] or "any"), escape(rel["to"] or "any"), escape(rel["provider"]),
            escape(rel["origin"]), escape(rel["color"] or "\u2014"),
        )
    console.print(rels)

    tools = report["tools"]
    if tools is not None:
        if tools["status"] == "disabled":
            console.print("Project config disabled — no project tools")
        elif tools["status"] == "absent":
            console.print(f"No {TOOLS_FILENAME} — no project tools")
        else:
            table = Table(title=f"Project tools ({escape(tools['tools_file'])})")
            table.add_column("Name", style="cyan")
            table.add_column("Parameters")
            table.add_column("Max rows")
            table.add_column("Timeout")
            for tool in tools["tools"]:
                params = ", ".join(p["name"] + ("" if p["required"] else "?") for p in tool["parameters"]) or "—"
                table.add_row(escape(tool["name"]), escape(params), str(tool["max_rows"]), f"{tool['timeout_s']}s")
            console.print(table)

    global_tools = report["global_tools"]
    if global_tools["status"] == "absent":
        console.print("No global tools")
    else:
        table = Table(title=f"Global tools ({escape(global_tools['tools_file'])})")
        table.add_column("Name", style="cyan")
        table.add_column("Description")
        table.add_column("Overridden by project")
        for tool in global_tools["tools"]:
            table.add_row(escape(tool["name"]), escape(tool["description"]), "yes" if tool["overridden"] else "")
        console.print(table)


@config_app.command("validate")
def config_validate(
    ctx: typer.Context,
    repo: Optional[Path] = typer.Option(None, "--repo", help="Repository root (default: current directory)."),
    all_repos: bool = typer.Option(False, "--all", help="Check every registered repository, and conflicts between them."),
) -> None:
    """Fail-closed check of devgraph.schema.yaml and devgraph.tools.yaml. Exits 1 if anything is invalid or conflicting."""
    from types import SimpleNamespace

    from devgraph.config.project_switch import project_config_enabled

    if all_repos and repo is not None:
        ctx.fail("use either --repo or --all, not both")
    if all_repos:
        registry = _get_registry()
        try:
            repos = registry.list_repos()
        finally:
            registry.close()
        if not repos:
            console.print("No registered repositories.")
            return
    else:
        root = _repo_dir(repo) if repo is not None else _default_repo_root()[0]
        # `hint_id` is only needed (and the registry only opened) for a disabled repo,
        # which is necessarily registered.
        hint_id = "<repo_id>" if project_config_enabled(root) else _registered_repo_id(root)
        repos = [SimpleNamespace(repo_id=str(root), path=root, hint_id=hint_id)]

    findings = (
        _project_schema_findings(repos) + _project_tools_findings(repos) + _global_tools_findings(repos)
        + _script_findings(repos)
    )
    for finding in findings:
        colour = "red" if finding["failed"] else ("yellow" if finding["status"] in ("warning", "disabled", "notice") else "green")
        subject = escape(str(finding["repo_id"] or "cross-repository"))
        console.print(f"[{colour}]{finding['status']}[/{colour}] {subject}: {escape(finding['detail'])}")
    if any(finding["failed"] for finding in findings):
        raise typer.Exit(code=1)


scripts_app = typer.Typer(
    help="Approve the repository scripts a schema or tools file names (custom providers, script tools). "
    "A script runs only once trusted, pinned to its bytes.",
    no_args_is_help=True,
)
config_app.add_typer(scripts_app, name="scripts")

_SCRIPT_BLOCKED = ("rejected", "missing", "error")


def _script_line(status: Any) -> str:
    colour = "green" if status.state == "trusted" else ("yellow" if status.state in ("untrusted", "changed") else "red")
    line = f"[{colour}]{status.state}[/{colour}] {escape(status.path)} ({escape(', '.join(status.used_by))})"
    if status.sha256:
        line += f" sha256 {status.sha256[:12]}"
    if status.detail:
        line += f": {escape(status.detail)}"
    return line


@scripts_app.command("list")
def config_scripts_list(
    repo: Optional[str] = typer.Argument(None, help="Registered repo id or path (default: the repository containing the current directory)."),
) -> None:
    """List the scripts a repository's schema and tools files name, with their trust state."""
    from devgraph.config.script_trust import script_statuses

    record = _trust_target(repo)
    statuses = script_statuses(record.path)
    if not statuses:
        console.print(f"No scripts named in {escape(record.repo_id)}'s schema or tools file.")
        return
    for status in statuses:
        console.print(_script_line(status), highlight=False, soft_wrap=True)


@scripts_app.command("trust")
def config_scripts_trust(
    repo: Optional[str] = typer.Argument(None, help="Registered repo id or path (default: the repository containing the current directory)."),
    sha256: Optional[list[str]] = typer.Option(
        None, "--sha256",
        help="For CI: approve without asking, only the script given as path=hex, and only if that is its sha256. Repeatable.",
    ),
) -> None:
    """Approve a repository's untrusted or changed scripts: shows each one's source and sha256, then pins exactly those bytes.

    Rejected (static check) or missing scripts can't be trusted; fix them first.
    """
    from devgraph.config.script_trust import script_statuses

    record = _trust_target(repo)
    statuses = {s.path: s for s in script_statuses(record.path)}
    for status in statuses.values():
        if status.state in _SCRIPT_BLOCKED:
            console.print(_script_line(status) + " (can't be trusted until fixed)", highlight=False, soft_wrap=True)
    if sha256:
        chosen = []
        for pin in sha256:
            path, sep, digest = pin.partition("=")
            status = statuses.get(path.strip().replace("\\", "/"))
            if not sep or status is None:
                raise _tools_fail(f"--sha256 {pin!r} does not name a script of {record.repo_id} as path=hex; nothing was trusted")
            if status.state in _SCRIPT_BLOCKED or status.sha256 != digest.strip().lower():
                raise _tools_fail(f"--sha256 does not match {status.path}; nothing was trusted")
            chosen.append(status)
    else:
        chosen = [s for s in statuses.values() if s.state in ("untrusted", "changed")]
        if not chosen:
            console.print(f"No untrusted scripts in {escape(record.repo_id)}; nothing to trust.")
            if any(s.state in _SCRIPT_BLOCKED for s in statuses.values()):
                raise typer.Exit(code=1)
            return
        for status in chosen:
            console.print(f"\n[cyan]{escape(status.path)}[/cyan] ({escape(', '.join(status.used_by))}), {escape(status.state)}")
            console.print(f"sha256: {escape(status.sha256)}")
            console.print(escape((status.source or "").rstrip()), highlight=False, soft_wrap=True)
        console.print(
            "\nA trusted script runs in the devgraph-sandbox container on every index of the files it names. "
            "The sandbox is defence in depth, not a security boundary.", soft_wrap=True,
        )
        if not _stdin_is_tty():
            raise _tools_fail("no terminal to confirm on: approving scripts needs the user at a terminal to review them "
                              f"and run `devgraph config scripts trust {record.repo_id}` (or pass --sha256 path=hex)")
        if not typer.confirm(f"Trust these scripts for {record.repo_id}?", default=False):
            console.print("Not trusted.")
            raise typer.Exit(code=1)
    registry = _get_registry()
    try:
        for status in chosen:
            registry.set_script_sha256(record.repo_id, status.path, status.sha256)
    finally:
        registry.close()
    names = ", ".join(s.path for s in chosen)
    console.print(f"[green][OK][/green] Trusted {escape(names)} for {escape(record.repo_id)}; "
                  f"`devgraph rescan {escape(record.repo_id)}` indexes with them now.", soft_wrap=True)


@scripts_app.command("untrust")
def config_scripts_untrust(
    repo: Optional[str] = typer.Argument(None, help="Registered repo id or path (default: the repository containing the current directory)."),
    path: Optional[list[str]] = typer.Option(None, "--path", help="Only this repo-relative script (repeatable; default: all)."),
) -> None:
    """Stop running a repository's scripts until they are trusted again."""
    record = _trust_target(repo)
    registry = _get_registry()
    try:
        approved = registry.script_trust(record.repo_id)
        targets = [p.replace("\\", "/") for p in path] if path else sorted(approved)
        revoked = [p for p in targets if p in approved]
        for p in revoked:
            registry.set_script_sha256(record.repo_id, p, None)
    finally:
        registry.close()
    if not revoked:
        console.print(f"No matching trusted scripts in {escape(record.repo_id)}; nothing to do.")
        return
    console.print(f"[green][OK][/green] Revoked trust in {escape(', '.join(revoked))} for {escape(record.repo_id)}.",
                  soft_wrap=True)



@scripts_app.command("build-image")
def config_scripts_build_image() -> None:
    """Build (or rebuild) the devgraph-sandbox image scripts run in. Also done on first use and after an upgrade."""
    from devgraph.sandbox.runner import IMAGE, SandboxUnavailable, build_image

    podman = resolve_podman()
    if podman is None:
        console.print("[red][X][/red] the script sandbox needs Podman, which was not found", soft_wrap=True)
        raise typer.Exit(code=1)
    try:
        source = build_image(str(podman))
    except SandboxUnavailable as exc:
        console.print(f"[red][X][/red] {escape(str(exc))}", soft_wrap=True)
        raise typer.Exit(code=1) from None
    console.print(f"[green][OK][/green] Built {escape(IMAGE)} (sources {escape(source)}).", highlight=False, soft_wrap=True)

tools_app = typer.Typer(
    help="List, add, edit, delete or reset tools: a repository's devgraph.tools.yaml, or with --global the user's global tools.",
    no_args_is_help=True,
)
config_app.add_typer(tools_app, name="tools")


def _tools_scope(
    ctx: typer.Context,
    repo: Optional[Path],
    global_: bool,
    consequence: str = "MCP sessions won't serve its tools",
) -> Path | None:
    """The repository root for a `config tools` command, or None for the global store.

    Without `--repo`: the registered repository containing the current directory, else
    the current directory itself (with a warning on stderr).
    """
    if global_ and repo is not None:
        ctx.fail("use either --global or --repo, not both")
    if global_:
        return None
    if repo is not None:
        return _repo_dir(repo)
    root, registered = _default_repo_root()
    if not registered:
        Console(stderr=True, emoji=False).print(
            f"[yellow]Warning:[/yellow] {escape(str(root))} is not a registered repository (nor inside one), "
            f"so {consequence}; register it with `devgraph add`.",
            soft_wrap=True,
        )
    return root


def _scope_record(root: Path):
    """The registry record for the repository at `root` (active or not), else None."""
    return next((r for r in _registered_repos() if same_directory(Path(r.path).expanduser().resolve(), root)), None)


def _tools_scope_note(root: Path | None) -> str:
    """Whether running MCP sessions will serve what is in this scope's file."""
    from devgraph.config.edits import tools_effect_note

    return tools_effect_note(root, None if root is None else _scope_record(root))


@contextlib.contextmanager
def _edit_errors(edit_command: str | None = None):
    """Report a refused config edit as the CLI's error line and exit 1.

    `edit_command` (e.g. "devgraph config tools edit x") replaces a taken-name
    refusal's generic "edit it instead" with the command that does it.
    """
    from devgraph.config.edits import EDIT_INSTEAD, ConfigEditError

    try:
        yield
    except ConfigEditError as exc:
        message = exc.message
        if edit_command and message.endswith(EDIT_INSTEAD):
            message = message[: -len(EDIT_INSTEAD)] + f"; use `{edit_command}`"
        raise _tools_fail(message) from None


def _tools_fail(message: str) -> typer.Exit:
    console.print(f"[red][X] Error:[/red] {escape(message)}")
    return typer.Exit(code=1)


def _read_tool_source(source: str) -> dict:
    """One tool mapping from a YAML/JSON file, or stdin for `-`."""
    try:
        text = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise _tools_fail(f"cannot read {source}: {exc}")
    return _parse_tool_text(text, "stdin" if source == "-" else source)


def _parse_tool_text(text: str, label: str, what: str = "one tool") -> dict:
    from devgraph.config.project_tools import YAML_LOAD_ERRORS
    from devgraph.config.yaml_bound import bounded_safe_load

    try:
        tool = bounded_safe_load(text)
    except YAML_LOAD_ERRORS as exc:
        raise _tools_fail(f"{label}: malformed YAML: {exc}")
    if not isinstance(tool, dict):
        raise _tools_fail(f"{label}: expected {what} as a YAML mapping")
    return tool


def _tools_done(verb: str, name: str, path: Path, root: Path | None) -> None:
    console.print(f"[green]{verb}[/green] tool {escape(repr(name))}: {escape(str(path))}", soft_wrap=True)
    console.print(escape(_tools_scope_note(root)), soft_wrap=True)


@tools_app.command("list")
def config_tools_list(
    ctx: typer.Context,
    repo: Optional[Path] = typer.Option(None, "--repo", help="Repository root (default: current directory)."),
    global_: bool = typer.Option(False, "--global", help="List only the global tools store."),
    as_json: bool = typer.Option(False, "--json", help="Output as JSON."),
) -> None:
    """List the tools in effect: built-in (locked), global, and project, with overrides marked."""
    from devgraph.config.global_tools import load_global_tools
    from devgraph.config.project_switch import project_config_enabled
    from devgraph.config.project_tools import ProjectToolsError, load_project_tools
    from devgraph.mcp.catalog import builtin_tool_names

    root = _tools_scope(ctx, repo, global_)
    builtin = builtin_tool_names()
    try:
        declared_global = load_global_tools()
        declared_project = None if root is None or not project_config_enabled(root) else load_project_tools(root)
    except ProjectToolsError as exc:
        raise _tools_fail(str(exc))
    global_tools = {t.name: t for t in (declared_global.tools if declared_global else ())}
    project_names = [t.name for t in (declared_project.tools if declared_project else ())]
    ignored = {"ignored": "shadows a locked tool"}  # a built-in name in a tools file: MCP serves the built-in

    rows: list[dict[str, Any]] = []
    if root is None:
        rows = [{"name": name, "origin": "global", "locked": False, **(ignored if name in builtin else {})}
                for name in global_tools]
    else:
        # run_cypher is served (and so in effect) only with enable_run_cypher.
        served_builtin = builtin if get_settings().enable_run_cypher else builtin - {"run_cypher"}
        rows = [{"name": name, "origin": "built-in", "locked": True} for name in sorted(served_builtin)]
        rows += [{"name": n, "origin": "global", "locked": False} for n in global_tools if n not in project_names and n not in builtin]
        for name in project_names:
            if name in builtin:
                continue
            origin = "project (overrides global)" if name in global_tools else "project"
            rows.append({"name": name, "origin": origin, "locked": False})
        rows += [{"name": n, "origin": "global", "locked": False, **ignored} for n in global_tools if n in builtin]
        rows += [{"name": n, "origin": "project", "locked": False, **ignored} for n in project_names if n in builtin]
    kinds = {t.name: t.kind for t in global_tools.values()}
    kinds.update({t.name: t.kind for t in (declared_project.tools if declared_project else ())})
    for row in rows:
        if not row["locked"]:
            row["kind"] = kinds[row["name"]]  # cypher, script or composition

    record = None if root is None else _scope_record(root)
    serves = record is not None and record.active and record.project_config_enabled
    trust = _trust_state(root) if serves else None
    if as_json:
        typer.echo(json.dumps({"tools": rows, **({"trust": trust} if root is not None else {})}, indent=2))
        return
    table = Table(title="Global tools" if root is None else escape(f"Tools for {root}"))
    table.add_column("Name", style="cyan")
    table.add_column("Origin")
    table.add_column("Kind")
    for row in rows:
        origin = row["origin"] + (" (locked)" if row["locked"] else "")
        if row.get("ignored"):
            origin += f" — ignored: {row['ignored']}"
        table.add_row(escape(row["name"]), origin, escape(row.get("kind", "\u2014")))
    console.print(table)
    if not serves:  # unregistered or disabled; or the global note for --global
        console.print(escape(_tools_scope_note(root)), soft_wrap=True)
    elif not project_config_enabled(root):
        console.print("Project config disabled: project tools are not served")
    elif trust == "trusted":
        console.print("Project tools: trusted (devgraph.tools.yaml matches the approved sha256)", soft_wrap=True)
    elif trust is not None:
        from devgraph.config.project_trust import untrusted_reason

        console.print(escape(f"Project tools are not served: {untrusted_reason(record.repo_id, trust)}"), soft_wrap=True)
    if root is not None:
        console.print(_GLOBAL_TOOLS_NOTE, soft_wrap=True)


def _trust_state(root: Path) -> str | None:
    """The trust state of the repository's tools file as it is now (see `project_trust`); None without a regular file."""
    from devgraph.config import project_trust
    from devgraph.config.project_tools import tools_file_outside, tools_file_path

    path = tools_file_path(Path(root))
    try:
        if tools_file_outside(Path(root)) or not path.is_file():
            return None
        data = read_bounded(path)
    except OSError:
        return None
    return project_trust.project_tools_trust(root, data)


def _global_tool_names() -> set[str]:
    """Names in the global tools store; empty when it is absent or invalid."""
    from devgraph.config.global_tools import load_global_tools
    from devgraph.config.project_tools import ProjectToolsError

    try:
        store = load_global_tools()
    except ProjectToolsError:
        return set()
    return {t.name for t in store.tools} if store is not None else set()


def _stdin_is_tty() -> bool:
    return sys.stdin.isatty()


def _trust_target(repo: Optional[str]) -> Any:
    """The registered repository `repo` names (a repo id, or a path inside one), else the one containing the current directory."""
    repos = _registered_repos()
    if repo is not None:
        match = next((r for r in repos if r.repo_id == repo), None)
        target = Path(repo).expanduser()
        if match is None and target.is_dir():
            match = _containing_repo(repos, target.resolve())
    else:
        match = _containing_repo([r for r in repos if r.active], _repo_dir(Path(".")))
    if match is None:
        raise _tools_fail(f"{repo or 'the current directory'} is not a registered repository (nor inside one); "
                          "register it with `devgraph add`")
    return match


@tools_app.command("trust")
def config_tools_trust(
    repo: Optional[str] = typer.Argument(None, help="Registered repo id or path (default: the repository containing the current directory)."),
    sha256: Optional[str] = typer.Option(None, "--sha256", help="For CI: approve without asking, only if this is the file's sha256 (hex)."),
) -> None:
    """Serve a repository's devgraph.tools.yaml: shows its tools and sha256, then approves exactly those bytes.

    Project tools are off until trusted, and any change to the file needs trusting again.
    """
    from devgraph.config.project_tools import ProjectToolsError, parse_project_tools, tools_file_outside, tools_file_path
    from devgraph.config.project_trust import tools_sha256

    record = _trust_target(repo)
    path = tools_file_path(Path(record.path))
    if tools_file_outside(Path(record.path)):
        raise _tools_fail(f"{path.name} in {record.path} resolves outside the repository; nothing was trusted")
    try:
        if not path.is_file():
            raise _tools_fail(f"no {path.name} in {record.path}; nothing to trust")
        data = read_bounded(path)
    except OSError as exc:
        raise _tools_fail(f"cannot read {path}: {exc}")
    try:
        declared = parse_project_tools(data.decode("utf-8"), path)
    except (UnicodeDecodeError, ProjectToolsError) as exc:
        raise _tools_fail(f"{path.name} is invalid; fix it before trusting it: {str(exc).splitlines()[0]}")
    digest = tools_sha256(data)
    global_names = _global_tool_names()
    console.print(f"Tools in {escape(str(path))}:", soft_wrap=True)
    for tool in declared.tools:
        console.print(f"\n[cyan]{escape(tool.name, before_tag=True)}[/cyan]")
        if tool.name in global_names:
            console.print(f"  overrides the global tool {escape(repr(tool.name))} in this repository", soft_wrap=True)
        console.print(f"  description: {escape(tool.description)}", highlight=False, soft_wrap=True)
        for p in tool.parameters:
            shape = f"{p.type}, " + ("required" if p.required else f"optional, default {p.default!r}")
            line = f"  parameter {p.name} ({shape})" + (f": {p.description}" if p.description else "")
            console.print(escape(line), highlight=False, soft_wrap=True)
        if tool.kind != "cypher":
            console.print(escape(f"  kind: {tool.kind}"), highlight=False)
        if tool.script:
            console.print(escape(f"  script: {tool.script} (runs only once trusted with `devgraph config scripts trust`)"),
                          highlight=False, soft_wrap=True)
        for step in tool.steps:
            console.print(escape(f"  step {step.name}: {step.tool} {step.args}"), highlight=False, soft_wrap=True)
        if tool.cypher:
            console.print(escape(tool.cypher.rstrip()), highlight=False, soft_wrap=True)
    if not declared.tools:
        console.print("(no tools)")
    console.print(f"\nsha256: {escape(digest)}")
    console.print(
        "An enabled project tool can read the whole graph, every registered repository's data and not only this "
        "one's: the $repo_id rule is a convention, not a sandbox.", soft_wrap=True,
    )
    if sha256 is not None:
        if sha256.strip().lower() != digest:
            raise _tools_fail(f"--sha256 does not match {path.name}; nothing was trusted")
    elif not _stdin_is_tty():
        raise _tools_fail("no terminal to confirm on: approving project tools needs the user at a terminal "
                          f"to review them and run `devgraph config tools trust {record.repo_id}`")
    elif not typer.confirm(f"Trust these tools for {record.repo_id}?", default=False):
        console.print("Not trusted.")
        raise typer.Exit(code=1)
    registry = _get_registry()
    try:
        registry.set_project_tools_sha256(record.repo_id, digest)
    finally:
        registry.close()
    console.print(f"[green][OK][/green] Trusted {escape(path.name)} for {escape(record.repo_id)}; "
                  "running MCP sessions serve its tools within 2 seconds.", soft_wrap=True)
    if not record.project_config_enabled:
        console.print(f"Project config is disabled for {escape(record.repo_id)}, so its tools are still not served; "
                      f"enable it with `devgraph config enable {escape(record.repo_id)}`.", soft_wrap=True)


@tools_app.command("untrust")
def config_tools_untrust(
    repo: Optional[str] = typer.Argument(None, help="Registered repo id or path (default: the repository containing the current directory)."),
) -> None:
    """Stop serving a repository's project tools until they are trusted again."""
    record = _trust_target(repo)
    if record.project_tools_sha256 is None:
        console.print(f"Project tools for {escape(record.repo_id)} are not trusted; nothing to do.")
        return
    registry = _get_registry()
    try:
        registry.set_project_tools_sha256(record.repo_id, None)
    finally:
        registry.close()
    console.print(f"[green][OK][/green] Revoked trust in {escape(record.repo_id)}'s project tools; "
                  "running MCP sessions stop serving them within 2 seconds.", soft_wrap=True)


@tools_app.command("add")
def config_tools_add(
    ctx: typer.Context,
    source: str = typer.Option(..., "--from", help="YAML or JSON file holding one tool, or - for stdin."),
    repo: Optional[Path] = typer.Option(None, "--repo", help="Repository root (default: current directory)."),
    global_: bool = typer.Option(False, "--global", help="Add to the global tools store."),
) -> None:
    """Add one tool. Fails if the name exists (use `edit`) or is a built-in name."""
    from devgraph.config.edits import add_tool

    root = _tools_scope(ctx, repo, global_)
    tool = _read_tool_source(source)
    with _edit_errors(f"devgraph config tools edit {tool.get('name')}"):
        result = add_tool(root, tool)
    _tools_done("Added", str(tool.get("name")), result.path, root)


@tools_app.command("edit")
def config_tools_edit(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Tool to replace."),
    source: Optional[str] = typer.Option(None, "--from", help="YAML or JSON file holding the new tool, or - for stdin. Default: open $EDITOR."),
    repo: Optional[Path] = typer.Option(None, "--repo", help="Repository root (default: current directory)."),
    global_: bool = typer.Option(False, "--global", help="Edit a global tool."),
) -> None:
    """Replace one tool, from a file or in $EDITOR. Nothing is written if the result is unchanged or invalid."""
    from devgraph.config.edits import find_tool, replace_tool
    from devgraph.config.tools_edit import dump_tool

    root = _tools_scope(ctx, repo, global_)
    with _edit_errors():
        current = find_tool(root, name)
    if source is not None:
        tool = _read_tool_source(source)
    else:
        original = dump_tool(current)
        edited = click.edit(original, extension=".yaml")
        if edited is None or edited == original:
            console.print("No changes.")
            return
        tool = _parse_tool_text(edited, "edited tool")
        if tool == current:
            console.print("No changes.")
            return
    with _edit_errors():
        result = replace_tool(root, name, tool)
    _tools_done("Updated", name, result.path, root)


@tools_app.command("delete")
def config_tools_delete(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Tool to remove."),
    repo: Optional[Path] = typer.Option(None, "--repo", help="Repository root (default: current directory)."),
    global_: bool = typer.Option(False, "--global", help="Delete a global tool."),
) -> None:
    """Remove one tool. Unknown names exit 1."""
    from devgraph.config.edits import delete_tool

    root = _tools_scope(ctx, repo, global_)
    with _edit_errors():
        result = delete_tool(root, name)
    _tools_done("Deleted", name, result.path, root)


@tools_app.command("reset")
def config_tools_reset(
    ctx: typer.Context,
    repo: Optional[Path] = typer.Option(None, "--repo", help="Repository root (default: current directory)."),
    global_: bool = typer.Option(False, "--global", help="Empty the global tools store."),
    yes: bool = typer.Option(False, "--yes", help="Do not ask for confirmation."),
) -> None:
    """Remove every tool in the scope: delete devgraph.tools.yaml, or empty the global store."""
    from devgraph.config.edits import reset_tools, tools_path

    root = _tools_scope(ctx, repo, global_)
    path = tools_path(root)
    if not os.path.lexists(path):
        console.print(f"Nothing to reset: {escape(str(path))} does not exist.", soft_wrap=True)
        return
    if not yes:
        typer.confirm(f"Remove every tool in {path}?", abort=True)
    with _edit_errors():
        reset_tools(root)
    console.print(f"[green]Reset[/green] {escape(str(path))}", soft_wrap=True)
    console.print(escape(_tools_scope_note(root)), soft_wrap=True)


schema_app = typer.Typer(
    help="List, add, edit, delete or reset node types and relationships in a repository's devgraph.schema.yaml, or with --global in the global schema store.",
    no_args_is_help=True,
)
config_app.add_typer(schema_app, name="schema")

def _schema_scope(ctx: typer.Context, repo: Optional[Path]) -> Path:
    return _tools_scope(ctx, repo, False, "DevGraph does not index it")


def _schema_record(root: Path):
    """The registered, active repository record for `root`, else None."""
    record = _scope_record(root)
    return record if record is not None and record.active else None


def _schema_effect_note(root: Path) -> str:
    """When a schema change takes effect for this repository."""
    from devgraph.config.edits import schema_effect_note

    return schema_effect_note(root, _schema_record(root))


def _schema_text(path: Path) -> str:
    from devgraph.config.edits import read_text

    with _edit_errors():
        return read_text(path)


def _read_schema_entry(source: str) -> dict:
    if source == "-":
        return _parse_tool_text(sys.stdin.read(), "stdin", "one schema entry")
    try:
        text = Path(source).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise _tools_fail(f"cannot read {source}: {exc}")
    return _parse_tool_text(text, source, "one schema entry")


def _schema_done(verb: str, section: str, name: str, path: Path, root: Path) -> None:
    noun = _SCHEMA_SECTIONS[section][1]
    console.print(f"[green]{verb}[/green] {noun} {escape(repr(name))}: {escape(str(path))}", soft_wrap=True)
    console.print(escape(_schema_effect_note(root)), soft_wrap=True)


def _schema_follow_up(root: Path, result) -> None:
    """Warnings and notes after a successful write: lost nodes, unpopulated types, key changes, conflicts."""
    for warning in result.warnings:
        console.print(f"[yellow]Warning:[/yellow] {escape(warning)}", soft_wrap=True)
    for note in result.notes:
        console.print(escape(note), soft_wrap=True)
    record = _schema_record(root)
    if record is None or result.after is None:
        return
    for finding in _project_schema_findings(_registered_repos()):
        if finding["status"] == "conflict" and record.repo_id in finding.get("repo_ids", ()):
            console.print(f"[yellow]Warning:[/yellow] {escape(finding['detail'])}", soft_wrap=True)


def _global_schema_done(verb: str, section: str, name: str) -> None:
    from devgraph.config.global_schema import GLOBAL_SCHEMA_NOTE, global_schema_path

    noun = _SCHEMA_SECTIONS[section][1]
    console.print(f"[green]{verb}[/green] global {noun} {escape(repr(name))}: {escape(str(global_schema_path()))}", soft_wrap=True)
    console.print(escape(GLOBAL_SCHEMA_NOTE), soft_wrap=True)


@contextlib.contextmanager
def _global_schema_errors():
    from devgraph.config.project_schema import ProjectSchemaError

    try:
        yield
    except ProjectSchemaError as exc:
        raise _tools_fail(str(exc))


@schema_app.command("prune-constraints")
def config_schema_prune_constraints(
    labels: Optional[list[str]] = typer.Option(None, "--label", help="Only this label (repeatable)."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would be dropped without dropping it."),
) -> None:
    """Drop DevGraph-generated constraints/indexes no repository declares any more.

    Database-wide. Stale means: no repository's applied schema records the
    label, no registered repository's schema file declares it, and no node
    carries it. Built-in constraints are never touched.
    """
    from devgraph.indexer.schema_constraints import release_labels

    settings = get_settings()
    engine = GraphEngine(settings.neo4j_uri, settings.neo4j_user, settings.neo4j_password)
    try:
        engine.verify_connectivity()
        stale = _stale_schema_objects(engine, _registered_repos())
        if labels:
            wanted = {label.casefold() for label in labels}
            stale = [obj for obj in stale if obj.label.casefold() in wanted]
        if not stale:
            console.print("[green]No stale generated constraints or indexes.[/green]")
            return
        for obj in stale:
            console.print(f"  {obj.kind} {escape(obj.name)} on {escape(obj.label)}")
        if dry_run:
            console.print("[yellow]Dry run — nothing dropped.[/yellow]")
            return
        dropped = release_labels(engine, [obj.label for obj in stale])
        for name in dropped:
            console.print(f"[green][OK][/green] Dropped {escape(name)}")
    except Exception as e:
        console.print(f"[red][X] Error:[/red] {escape(str(e))}")
        raise typer.Exit(code=1)
    finally:
        engine.close()


@schema_app.command("list")
def config_schema_list(
    ctx: typer.Context,
    repo: Optional[Path] = typer.Option(None, "--repo", help="Repository root (default: current directory)."),
    global_: bool = typer.Option(False, "--global", help="List only the built-ins and the global schema store."),
    as_json: bool = typer.Option(False, "--json", help="Output as JSON."),
) -> None:
    """List the effective node types and relationships, marked built-in, global or project."""
    from devgraph.config.global_schema import load_global_schema, merge_declarations
    from devgraph.config.project_schema import ProjectSchemaError, load_project_schema, resolve_declaration
    from devgraph.config.project_switch import project_config_enabled
    from devgraph.graph.schema import BUILTIN_LABELS, RELATIONSHIP_TYPES

    if global_ and repo is not None:
        ctx.fail("use either --global or --repo, not both")
    root = None if global_ else _schema_scope(ctx, repo)
    try:
        global_declaration = load_global_schema()
        declaration = None if root is None else load_project_schema(root)
        effective = resolve_declaration(merge_declarations(global_declaration, declaration))
    except ProjectSchemaError as exc:
        raise _tools_fail(str(exc))
    project_names = set() if declaration is None else (
        {n.label for n in declaration.node_types} | {r.type for r in declaration.relationships}
    )

    def entry_origin(name: str) -> str:
        return "project" if name in project_names or global_declaration is None else "global"

    node_types: list[dict[str, Any]] = []
    relationships: list[dict[str, Any]] = []
    if declaration is None or declaration.extends == "default":
        node_types += [{"label": n, "origin": "built-in", "key": None, "source": None, "color": None} for n in BUILTIN_LABELS]
        relationships += [
            {"type": t, "from": None, "to": None, "provider": "builtin", "field": None, "origin": "built-in", "color": None}
            for t in RELATIONSHIP_TYPES
        ]
    node_types += [
        {
            "label": n.label,
            "origin": entry_origin(n.label),
            "key": list(n.key),
            "source": n.source.model_dump(mode="json", by_alias=True, exclude_none=True) if n.source else None,
            "color": n.color,
        }
        for n in effective.node_types
    ]
    relationships += [
        {
            "type": r.type, "from": list(r.from_labels), "to": r.to, "provider": r.provider, "field": r.field,
            "origin": entry_origin(r.type), "color": r.color,
        }
        for r in effective.relationships
    ]

    if as_json:
        typer.echo(json.dumps({"node_types": node_types, "relationships": relationships}, indent=2))
        return
    nodes = Table(title=escape(f"Node types for {root}" if root is not None else "Global node types"))
    nodes.add_column("Label", style="cyan")
    nodes.add_column("Origin")
    nodes.add_column("Key")
    nodes.add_column("Source")
    nodes.add_column("Colour")
    for row in node_types:
        source = row["source"]
        nodes.add_row(
            escape(row["label"]), row["origin"], escape(", ".join(row["key"] or ())),
            escape(f"{source['provider']} ({source.get('kind') or ', '.join(source.get('paths', ()))})") if source else "\u2014",
            escape(row["color"] or "\u2014"),
        )
    console.print(nodes)
    rels = Table(title="Relationships")
    for column in ("Type", "Origin", "From", "To", "Provider", "Colour"):
        rels.add_column(column, style="cyan" if column == "Type" else None)
    for row in relationships:
        rels.add_row(
            escape(row["type"]), row["origin"], escape(", ".join(row["from"] or ())), escape(row["to"] or ""),
            escape(f"{row['provider']} ({row['field']})" if row["field"] else row["provider"]), escape(row["color"] or "\u2014")
        )
    console.print(rels)
    if root is not None and not project_config_enabled(root):
        console.print("Project config is disabled: only the built-in schema is in effect.")


@schema_app.command("add")
def config_schema_add(
    ctx: typer.Context,
    source: str = typer.Option(..., "--from", help="YAML or JSON file holding one node type (`label`) or relationship (`type`), or - for stdin."),
    repo: Optional[Path] = typer.Option(None, "--repo", help="Repository root (default: current directory)."),
    global_: bool = typer.Option(False, "--global", help="Add to the global schema store (every repository; no scripts)."),
) -> None:
    """Add one node type or relationship. Fails if the label exists (use `edit`)."""
    from devgraph.config.edits import add_schema_entry, entry_section

    if global_:
        if repo is not None:
            ctx.fail("use either --global or --repo, not both")
        from devgraph.config.global_schema import add_global_entry

        entry = _read_schema_entry(source)
        with _global_schema_errors():
            section = add_global_entry(entry)
        _global_schema_done("Added", section, str(entry[_SCHEMA_SECTIONS[section][0]]))
        return
    root = _schema_scope(ctx, repo)
    entry = _read_schema_entry(source)
    with _edit_errors(f"devgraph config schema edit {entry.get('label')}"):
        section = entry_section(entry)
        result = add_schema_entry(root, entry, record=_schema_record(root))
    _schema_done("Added", section, str(entry[_SCHEMA_SECTIONS[section][0]]), result.path, root)
    _schema_follow_up(root, result)


@schema_app.command("edit")
def config_schema_edit(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Node type label or relationship type to replace."),
    source: Optional[str] = typer.Option(None, "--from", help="YAML or JSON file holding the new entry, or - for stdin. Default: open $EDITOR."),
    repo: Optional[Path] = typer.Option(None, "--repo", help="Repository root (default: current directory)."),
    node_type: bool = typer.Option(False, "--node-type", help="NAME is a node type label."),
    relationship: bool = typer.Option(False, "--relationship", help="NAME is a relationship type."),
    global_: bool = typer.Option(False, "--global", help="Edit an entry of the global schema store."),
) -> None:
    """Replace one entry, from a file or in $EDITOR. Nothing is written if the result is unchanged or invalid."""
    from devgraph.config.edits import find_schema_entry, locate_entry, replace_schema_entry
    from devgraph.config.list_edit import dump_entry
    from devgraph.config.project_schema import project_schema_path

    if global_:
        if repo is not None:
            ctx.fail("use either --global or --repo, not both")
        if node_type and relationship:
            ctx.fail("use either --node-type or --relationship, not both")
        from devgraph.config.global_schema import global_schema_entry, replace_global_entry

        wanted = "node_types" if node_type else ("relationships" if relationship else None)
        with _global_schema_errors():
            section, current = global_schema_entry(name, wanted)
        if source is not None:
            entry = _read_schema_entry(source)
        else:
            original = dump_entry(current)
            edited = click.edit(original, extension=".yaml")
            if edited is None or edited == original:
                console.print("No changes.")
                return
            entry = _parse_tool_text(edited, "edited entry", "one schema entry")
        if entry == current:
            console.print("No changes.")
            return
        with _global_schema_errors():
            replace_global_entry(name, entry, section)
        _global_schema_done("Updated", section, name)
        return
    root = _schema_scope(ctx, repo)
    path = project_schema_path(root)
    text = _schema_text(path)
    with _edit_errors():
        section = locate_entry(text, name, node_type, relationship)
        current = find_schema_entry(text, name, section)
    if source is not None:
        entry = _read_schema_entry(source)
    else:
        original = dump_entry(current)
        edited = click.edit(original, extension=".yaml")
        if edited is None or edited == original:
            console.print("No changes.")
            return
        entry = _parse_tool_text(edited, "edited entry", "one schema entry")
        if entry == current:
            console.print("No changes.")
            return
    with _edit_errors():
        result = replace_schema_entry(
            root, name, entry, node_type=node_type, relationship=relationship, record=_schema_record(root)
        )
    _schema_done("Updated", section, name, result.path, root)
    _schema_follow_up(root, result)


@schema_app.command("delete")
def config_schema_delete(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Node type label or relationship type to remove."),
    repo: Optional[Path] = typer.Option(None, "--repo", help="Repository root (default: current directory)."),
    node_type: bool = typer.Option(False, "--node-type", help="NAME is a node type label."),
    relationship: bool = typer.Option(False, "--relationship", help="NAME is a relationship type."),
    global_: bool = typer.Option(False, "--global", help="Delete an entry of the global schema store."),
) -> None:
    """Remove one node type or relationship. Unknown names exit 1."""
    from devgraph.config.edits import delete_schema_entry, locate_entry
    from devgraph.config.project_schema import project_schema_path

    if global_:
        if repo is not None:
            ctx.fail("use either --global or --repo, not both")
        if node_type and relationship:
            ctx.fail("use either --node-type or --relationship, not both")
        from devgraph.config.global_schema import delete_global_entry

        with _global_schema_errors():
            section = delete_global_entry(name, "node_types" if node_type else ("relationships" if relationship else None))
        _global_schema_done("Deleted", section, name)
        return
    root = _schema_scope(ctx, repo)
    with _edit_errors():
        section = locate_entry(_schema_text(project_schema_path(root)), name, node_type, relationship)
        result = delete_schema_entry(
            root, name, node_type=node_type, relationship=relationship, record=_schema_record(root)
        )
    _schema_done("Deleted", section, name, result.path, root)
    _schema_follow_up(root, result)


@schema_app.command("reset")
def config_schema_reset(
    ctx: typer.Context,
    repo: Optional[Path] = typer.Option(None, "--repo", help="Repository root (default: current directory)."),
    yes: bool = typer.Option(False, "--yes", help="Do not ask for confirmation."),
    global_: bool = typer.Option(False, "--global", help="Delete the global schema store instead."),
) -> None:
    """Delete devgraph.schema.yaml, returning the repository to the built-in schema."""
    from devgraph.config.edits import reset_schema
    from devgraph.config.project_schema import project_schema_path

    if global_:
        if repo is not None:
            ctx.fail("use either --global or --repo, not both")
        from devgraph.config.global_schema import GLOBAL_SCHEMA_NOTE, global_schema_path

        path = global_schema_path()
        if not path.exists():
            console.print(f"Nothing to reset: {escape(str(path))} does not exist.", soft_wrap=True)
            return
        if not yes:
            typer.confirm(f"Delete {path}, removing every global node type and relationship?", abort=True)
        path.unlink()
        console.print(f"[green]Reset[/green] {escape(str(path))}", soft_wrap=True)
        console.print(escape(GLOBAL_SCHEMA_NOTE), soft_wrap=True)
        return
    root = _schema_scope(ctx, repo)
    path = project_schema_path(root)
    if not os.path.lexists(path):
        console.print(f"Nothing to reset: {escape(str(path))} does not exist.", soft_wrap=True)
        return
    if not yes:
        typer.confirm(f"Delete {path} and return to the built-in schema?", abort=True)
    with _edit_errors():
        result = reset_schema(root, record=_schema_record(root))
    console.print(f"[green]Reset[/green] {escape(str(path))}", soft_wrap=True)
    console.print(escape(_schema_effect_note(root)), soft_wrap=True)
    _schema_follow_up(root, result)


_LOG_LEVELS = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}
#: Other names `logging` gives those levels.
_LOG_LEVEL_ALIASES = {"WARN": logging.WARNING, "FATAL": logging.CRITICAL}

#: A record's first line as the agent writes it, `%(asctime)s %(levelname)s
#: %(name)s: %(message)s` (agent/tray.py, agent/headless.py): the level is the
#: word after the timestamp's date and time. A level name not listed above
#: (a custom one) still starts a record, counted as INFO.
_LOG_RECORD_START = re.compile(r"^\d{4}-\d{2}-\d{2}(?: \S+)? ([A-Z]+) ")


def _log_level(name: str) -> int | None:
    name = name.upper()
    return _LOG_LEVELS.get(name, _LOG_LEVEL_ALIASES.get(name))


def _log_records(text: str) -> list[tuple[int, list[str]]]:
    """`text` as (level, lines) records: a line that doesn't start a record (a
    traceback's) belongs to the one before it; lines before any record count
    as INFO."""
    records: list[tuple[int, list[str]]] = []
    for line in text.splitlines():
        start = _LOG_RECORD_START.match(line)
        if start is not None:
            level = _log_level(start.group(1))
            records.append((logging.INFO if level is None else level, [line]))
        elif records:
            records[-1][1].append(line)
        else:
            records.append((logging.INFO, [line]))
    return records


@app.command()
def logs(
    lines: int = typer.Option(
        50, "--lines", "-n",
        help="Number of recent lines to show; the oldest record shown is shown whole, traceback included.",
    ),
    level: str = typer.Option(
        "INFO", "--level", "-l",
        help="Minimum log level filter (DEBUG, INFO, WARNING or WARN, ERROR, CRITICAL or FATAL).",
    ),
) -> None:
    """Show recent log output from the DevGraph tray/dashboard process."""
    min_level = _log_level(level)
    if min_level is None:
        raise typer.BadParameter(
            f"{level!r} is not one of {', '.join([*_LOG_LEVELS, *_LOG_LEVEL_ALIASES])}.", param_hint="'--level'"
        )
    settings = get_settings()
    log_path = settings.log_file
    if not log_path or not log_path.exists():
        console.print("[yellow]No log file found.[/yellow]")
        console.print(f"  Expected at: {escape(str(log_path))}")
        console.print("  The tray app must be started with file logging enabled.")
        return

    # The agent rotates the file (see LOG_MAX_BYTES): just after a rollover the
    # current file holds only a few lines, so the newest older file is read
    # before it, oldest first. A rollover in progress, or one whose last
    # rename failed, holds the former current file as `.rolling`, newer than
    # `.1` (agent/log_file.py). Read as one text, a record a rollover split
    # (a traceback at the top of the current file) stays whole. A byte that
    # isn't UTF-8 (a write cut short) is shown replaced, not fatal.
    older = [log_path.with_name(log_path.name + suffix) for suffix in (".1", ".rolling")]
    try:
        text = ""
        for path in (*older, log_path):
            try:
                content = path.read_text(encoding="utf-8", errors="replace")
            except FileNotFoundError:  # absent, or renamed by a rollover since
                continue
            text += content if not content or content.endswith("\n") else content + "\n"
    except OSError as e:
        console.print(f"[red][X] Error reading log file:[/red] {escape(str(e))}")
        raise typer.Exit(code=1)

    # The newest records of at least `min_level`, whole, until `lines` lines.
    shown: list[list[str]] = []
    count = 0
    for record_level, record_lines in reversed(_log_records(text)):
        if lines > 0 and count >= lines:
            break
        if record_level >= min_level:
            shown.append(record_lines)
            count += len(record_lines)
    for record_lines in reversed(shown):
        for line in record_lines:
            console.print(escape(line), soft_wrap=True)  # unfolded, so `devgraph logs | grep` sees whole lines


@app.command()
def prune(
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show what would be deleted without actually deleting."
    ),
    yes: bool = typer.Option(False, "--yes", help="Delete without asking for confirmation."),
) -> None:
    """Delete the graph data of every repo id this registry doesn't hold.

    That includes the repositories of any other DevGraph registry sharing the
    same Neo4j: the ids are listed first, and deleting needs a confirmation at
    a terminal or --yes.
    """
    settings = get_settings()
    registry = _get_registry()
    try:
        registered_ids = {r.repo_id for r in registry.list_repos()}
    finally:
        registry.close()

    engine = GraphEngine(settings.neo4j_uri, settings.neo4j_user, settings.neo4j_password)
    try:
        engine.verify_connectivity()
    except Exception as e:
        console.print(f"[red][X] Neo4j not reachable:[/red] {escape(str(e))}")
        raise typer.Exit(code=1)

    try:
        # Every repo_id in the graph, including nodes left without their
        # Repository node by a write that landed after a removal.
        orphaned = engine.graph_repo_ids() - registered_ids

        if not orphaned:
            console.print("[green]No orphaned repos found.[/green]")
            return

        counts = engine.repo_node_counts(orphaned)
        console.print(f"Found {len(orphaned)} repo id(s) in Neo4j that this registry doesn't hold:")
        for rid in sorted(orphaned):
            console.print(f"  {escape(str(rid))} ({escape(str(counts.get(rid, 0)))} node(s))", soft_wrap=True)
        console.print(
            "[yellow]If another DevGraph install (another user, WSL, a container deployment, a test run) "
            "uses this Neo4j, these may be its repositories: deleting them deletes its data.[/yellow]",
            soft_wrap=True,
        )

        if dry_run:
            console.print("[yellow]Dry run — no data deleted.[/yellow]")
            return
        if not yes:
            if not _stdin_is_tty():
                console.print(
                    "[red][X] Not deleted:[/red] no terminal to confirm on; review the list above, "
                    "then run 'devgraph prune --yes'.",
                    soft_wrap=True,
                )
                raise typer.Exit(code=1)
            if not typer.confirm(f"Delete the graph data of these {len(orphaned)} repo id(s)?", default=False):
                console.print("Nothing deleted.")
                raise typer.Exit(code=1)

        for rid in sorted(orphaned):
            # Read again right before each delete: a registration since the
            # list was read (the dashboard, another `devgraph add`) owns it now.
            registry = _get_registry()
            try:
                registered_now = registry.get(rid) is not None
            finally:
                registry.close()
            if registered_now:
                console.print(f"[yellow]Skipped {escape(str(rid))}:[/yellow] registered since the list was read.")
                continue
            recorded = engine.read_applied_schema(rid) or {}
            engine.delete_repository(rid)
            console.print(f"[green][OK][/green] Deleted: {escape(str(rid))}")
            _release_labels(engine, recorded.get("labels") or [])
    finally:
        engine.close()


@app.command(name="self-test")
def self_test(
    repo_id: Optional[str] = typer.Argument(
        None, help="Repository ID to test. Omit to test all registered repos."
    ),
) -> None:
    """Run internal consistency checks against the graph data."""
    settings = get_settings()
    engine = GraphEngine(settings.neo4j_uri, settings.neo4j_user, settings.neo4j_password)
    try:
        engine.verify_connectivity()
    except Exception as e:
        console.print(f"[red][X] Neo4j not reachable:[/red] {escape(str(e))}")
        raise typer.Exit(code=1)

    registry = _get_registry()
    try:
        if repo_id:
            if registry.get(repo_id) is None:
                console.print(f"[red][X] Error:[/red] no such repo_id: {escape(repo_id)}")
                raise typer.Exit(code=1)
            repo_ids = [repo_id]
        else:
            repo_ids = [r.repo_id for r in registry.list_repos()]
    finally:
        registry.close()

    all_passed = True

    for rid in repo_ids:
        console.print(f"\n[bold]Checking: {escape(str(rid), before_tag=True)}[/bold]")

        # 1. Every Module node has a source_file property (Modules carry no `file`)
        try:
            bad = engine.run_cypher(
                "MATCH (n:Module {repo_id: $rid}) WHERE n.source_file IS NULL "
                "RETURN count(*) AS c", {"rid": rid}
            )
            count = bad[0]["c"] if bad else 0
            if count:
                console.print(f"  [red][X] {count} Module(s) missing 'source_file' property[/red]")
                all_passed = False
            else:
                console.print("  [green][OK][/green] All Module nodes have 'source_file'")
        except Exception as e:
            console.print(f"  [red][X] Check failed:[/red] {escape(str(e))}")
            all_passed = False

        # 2. No dangling CONTAINS edges
        try:
            bad = engine.run_cypher(
                "MATCH (a {repo_id: $rid})-[r:CONTAINS]->(b) "
                "WHERE b.repo_id <> $rid OR b IS NULL "
                "RETURN count(*) AS c", {"rid": rid}
            )
            count = bad[0]["c"] if bad else 0
            if count:
                console.print(f"  [red][X] {count} dangling CONTAINS edge(s)[/red]")
                all_passed = False
            else:
                console.print("  [green][OK][/green] All CONTAINS edges valid")
        except Exception as e:
            console.print(f"  [red][X] Check failed:[/red] {escape(str(e))}")
            all_passed = False

        # 3. No dangling CALLS edges
        try:
            bad = engine.run_cypher(
                "MATCH (a {repo_id: $rid})-[r:CALLS]->(b) "
                "WHERE b.repo_id <> $rid OR b IS NULL "
                "RETURN count(*) AS c", {"rid": rid}
            )
            count = bad[0]["c"] if bad else 0
            if count:
                console.print(f"  [red][X] {count} dangling CALLS edge(s)[/red]")
                all_passed = False
            else:
                console.print("  [green][OK][/green] All CALLS edges valid")
        except Exception as e:
            console.print(f"  [red][X] Check failed:[/red] {escape(str(e))}")
            all_passed = False

        # 4. Registry ↔ Neo4j consistency
        try:
            repo_nodes = engine.run_cypher(
                "MATCH (n:Repository) RETURN n.repo_id AS rid"
            )
            neo4j_ids = {r["rid"] for r in repo_nodes if r.get("rid")}
            registry = _get_registry()
            try:
                reg_ids = {r.repo_id for r in registry.list_repos()}
            finally:
                registry.close()
            orphaned = neo4j_ids - reg_ids
            missing = reg_ids - neo4j_ids
            if orphaned:
                console.print(f"  [red][X] {len(orphaned)} orphaned repo(s) in Neo4j: {escape(', '.join(sorted(orphaned)), before_tag=True)}[/red]")
                all_passed = False
            if missing:
                console.print(f"  [yellow]{len(missing)} repo(s) in registry but not in Neo4j: {escape(', '.join(sorted(missing)), before_tag=True)}[/yellow]")
            if not orphaned and not missing:
                console.print("  [green][OK][/green] Registry ↔ Neo4j consistent")
        except Exception as e:
            console.print(f"  [red][X] Check failed:[/red] {escape(str(e))}")
            all_passed = False

    console.print()
    if all_passed:
        console.print("[green]All checks passed.[/green]")
    else:
        console.print("[red]One or more checks failed.[/red]")
        raise typer.Exit(code=1)


@app.command()
def export(
    repo_id: str,
    fmt: str = typer.Option(
        "json", "--format", "-f", help="Output format: json, cypher, or dot."
    ),
    output: Optional[str] = typer.Option(
        None, "--output", "-o", help="File path to write to (default: stdout)."
    ),
    limit: int = typer.Option(
        500, "--limit", "-n", help="Maximum number of nodes to export (0 for every node).", min=0
    ),
) -> None:
    """Export graph data for a repository in a portable format.

    Every relationship between the exported nodes is included. When the node
    limit leaves nodes out, a notice on stderr says how many.
    """
    if fmt not in ("json", "cypher", "dot"):
        console.print("[red][X] Error:[/red] --format must be 'json', 'cypher', or 'dot'")
        raise typer.Exit(code=1)

    settings = get_settings()
    registry = _get_registry()
    try:
        if registry.get(repo_id) is None:
            console.print(f"[red][X] Error:[/red] no such repo_id: {escape(repo_id)}")
            raise typer.Exit(code=1)
    finally:
        registry.close()

    engine = GraphEngine(settings.neo4j_uri, settings.neo4j_user, settings.neo4j_password)
    try:
        engine.verify_connectivity()
    except Exception as e:
        console.print(f"[red][X] Neo4j not reachable:[/red] {escape(str(e))}")
        raise typer.Exit(code=1)

    try:
        nodes, edges, total = dashboard_queries.export_slice(engine, repo_id, limit)

        if fmt == "json":
            result = export_json(nodes, edges)
        elif fmt == "cypher":
            result = export_cypher(nodes, edges)
        else:
            result = export_dot(nodes, edges)

        if output:
            Path(output).write_text(result, encoding="utf-8")
            console.print(f"[green][OK][/green] Exported {len(nodes)} nodes, {len(edges)} edges to {escape(output)}")
        else:
            # Written as is: the console folds long lines at its width (80
            # columns when stdout is not a terminal), which breaks JSON strings.
            typer.echo(result)
        if len(nodes) < total:
            Console(stderr=True, emoji=False).print(
                f"[yellow]Exported {escape(str(len(nodes)))} of {escape(str(total))} nodes[/yellow] (the --limit); "
                "use --limit 0 to export every node.",
                soft_wrap=True,
            )
    finally:
        engine.close()


if __name__ == "__main__":
    app()
