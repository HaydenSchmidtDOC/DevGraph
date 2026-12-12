"""Telling MCP clients that the session's project tools changed.

`ProjectToolPlane.reload_if_changed` re-serves `devgraph.tools.yaml`; this
module polls it and notifies clients: `notifications/tools/list_changed` to
legacy-protocol clients (whose connection is captured by a middleware, since
it is only reachable from a request) and `ToolsListChanged` on the
subscription bus for `subscriptions/listen` clients. Both are sent; the bus is
a no-op for legacy clients, and modern clients are never captured (their
connections are per-request, so capturing them would leak and duplicate).

A session that starts without a repository asks the client for its roots once,
after `initialized` (`ask_roots_once`); if they name exactly one registered
repository it is pinned and the client told the tool list changed.

Relies on mcp 2.3.0 internals (`_lowlevel_server`, `_subscriptions`,
`ctx.session._connection`); tests exercise each against the real SDK.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

import anyio
from mcp.server.lowlevel.server import NotificationOptions
from mcp.server.stdio import stdio_server
from mcp.server.subscriptions import ToolsListChanged
from mcp.types import ClientCapabilities, ListRootsRequest, ListRootsResult, NotificationParams, RootsCapability

from devgraph.mcp.tool_plane import RELOAD_INTERVAL_S, ProjectToolPlane, repo_from_roots

logger = logging.getLogger(__name__)


class ToolListNotifier:
    """Sends tool-list-changed notifications to every client of `server`."""

    def __init__(self, server: Any) -> None:
        self._server = server
        self._connections: dict[int, Any] = {}
        server.middleware.append(self._capture)

    async def _capture(self, ctx: Any, call_next: Callable[[Any], Awaitable[Any]]) -> Any:
        # Only legacy clients send `initialize`, and each has one long-lived connection.
        # On 2026-07-28 every request gets a new connection: capturing those would grow
        # without bound and double-notify, since modern clients listen on the bus.
        if ctx.method == "initialize":
            connection = getattr(getattr(ctx, "session", None), "_connection", None)
            if connection is not None:
                self._connections[id(connection)] = connection
        return await call_next(ctx)

    async def notify(self) -> None:
        for connection in list(self._connections.values()):
            try:
                await connection.send_tool_list_changed()
            except Exception:
                logger.debug("could not send tools/list_changed", exc_info=True)
        await self._server._subscriptions.publish(ToolsListChanged())


async def poll_tool_reloads(
    plane: ProjectToolPlane,
    notifier: ToolListNotifier,
    *,
    interval_s: float = RELOAD_INTERVAL_S,
    sleep: Callable[[float], Awaitable[None]] = anyio.sleep,
) -> None:
    """Reload the tools file whenever it changes, until cancelled."""
    while True:
        await sleep(interval_s)
        try:
            changed = plane.reload_if_changed()
        except Exception:
            logger.warning(
                "reloading project tools failed; project tools may be unavailable until the next successful reload",
                exc_info=True,
            )
            continue
        if changed:
            await notifier.notify()


def ask_roots_once(server: Any, registry: Any, notifier: ToolListNotifier) -> None:
    """After the first `initialized`, pin the repository the client's roots name, if exactly one.

    Only for a client that declares the roots capability; later root changes are ignored.
    """
    asked = False

    async def on_initialized(ctx: Any, params: Any) -> None:
        nonlocal asked
        if asked or not ctx.session.check_client_capability(ClientCapabilities(roots=RootsCapability())):
            return
        asked = True
        try:
            result = await ctx.session.send_request(ListRootsRequest(), ListRootsResult)
        except Exception:
            logger.debug("could not list the client's roots", exc_info=True)
            return
        repo = repo_from_roots(registry, [str(root.uri) for root in result.roots])
        if repo is not None and server.devgraph_tool_plane.pin(repo):
            await notifier.notify()

    server._lowlevel_server.add_notification_handler("notifications/initialized", NotificationParams, on_initialized)


def initialization_options(server: Any, *, tools_changed: bool) -> Any:
    return server._lowlevel_server.create_initialization_options(NotificationOptions(tools_changed=tools_changed))


async def run_stdio(server: Any, registry: Any = None) -> None:
    """`MCPServer.run_stdio_async`, plus project-tool reloads when the session has a repository.

    With `registry` and no repository from env or cwd, the repository may come from the client's roots.
    """
    plane: ProjectToolPlane = server.devgraph_tool_plane
    pinnable = plane.repo is None and plane.status.source == "none" and registry is not None
    scoped = plane.repo is not None or pinnable
    notifier = ToolListNotifier(server) if scoped else None
    if pinnable:
        ask_roots_once(server, registry, notifier)
    async with stdio_server() as (read_stream, write_stream):
        async with anyio.create_task_group() as tasks:
            if notifier is not None:
                tasks.start_soon(poll_tool_reloads, plane, notifier)
            await server._lowlevel_server.run(
                read_stream, write_stream, initialization_options(server, tools_changed=scoped)
            )
            tasks.cancel_scope.cancel()
