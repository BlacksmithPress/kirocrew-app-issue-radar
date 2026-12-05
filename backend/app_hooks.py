"""The three ``backend.hooks`` entries: ``routes``, ``on_startup``, ``on_shutdown``.

The gateway executes this file once per hook entry, so it holds no state of its
own; everything the three share lives in the sibling modules (``routes``,
``watch``, ``_host``), which are imported once.
"""

from __future__ import annotations

import logging
from typing import Any

from . import _host, agent_tools, routes

logger = logging.getLogger("kirocrew.app.issue-radar")


def register_routes(ctx: Any) -> list[_host.Route]:
    """``hooks.routes``: the route records (see :func:`routes.register_routes`), and the
    ``agentTools`` route the manifest declares (:mod:`agent_tools`)."""
    return [*routes.register_routes(ctx), agent_tools.agent_tool_route()]


async def on_startup(ctx: Any) -> None:
    """Bind *ctx* and run the startup callbacks the registration collected.

    Each callback is awaited with no argument: the watcher and the crews reach the
    gateway through the bound context (``_host``), the dashboard state included,
    which they hand only to ``ctx.chat_slots``. Without that state the crews have
    no slots to drive, and health says so; the new-issue and CI-failure passes do
    not need it.
    """
    _host.bind(ctx)
    if _host.dashboard_state() is None:
        health = getattr(ctx, "health", None)
        mark = getattr(health, "mark_degraded", None)
        if callable(mark):
            mark("no dashboard state on the context: the crews are off")
        logger.warning("issue-radar: no dashboard state on the context; the crews are off")
    for callback in routes._lifecycle["startup"]:
        try:
            await callback()
        except Exception:  # noqa: BLE001 - one callback must not stop the others
            logger.warning("issue-radar: startup callback %r failed", callback, exc_info=True)


async def on_shutdown(ctx: Any) -> None:
    """Run the cleanup callbacks (disable, reload or exit), each with no argument.

    A disable runs this inside its teardown, under the app's lifecycle lock and
    before ``enabled`` is written, so the crews stop and the watcher's loop ends by
    the time the disable returns.
    """
    for callback in routes._lifecycle["cleanup"]:
        try:
            await callback()
        except Exception:  # noqa: BLE001 - one callback must not stop the others
            logger.warning("issue-radar: shutdown callback %r failed", callback, exc_info=True)
