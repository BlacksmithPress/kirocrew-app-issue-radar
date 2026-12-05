"""A module-global asyncio lock that binds to each running event loop.

An ``asyncio.Lock`` binds to the event loop it is first used on, and acquiring it
from another loop raises ``RuntimeError``. A module-global lock therefore breaks
whenever one process runs more than one loop over the module's life (a test
runner's loop per test, a gateway restart in process). :class:`LoopBoundLock`
keeps one ``asyncio.Lock`` per running loop instead, created on first use inside
that loop, so it is safe to declare at import time.

Restated from Kiro Crew's ``loop_lock.LoopBoundLock``, which an installed app
cannot import: a pure helper with no host policy in it. The guarantee is mutual
exclusion within each event loop, the contract a module-global ``asyncio.Lock``
gave when it worked at all; two loops in two threads are not excluded from each
other.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import weakref

logger = logging.getLogger("kirocrew.app.issue-radar")

__all__ = ["LoopBoundLock"]


class LoopBoundLock:
    """``async with``, ``acquire()``, ``release()`` and ``locked()``, per running loop."""

    __slots__ = ("_locks", "_guard", "_warned")

    def __init__(self) -> None:
        # loop -> that loop's lock. Weak keys, so a finished loop's lock dies with it;
        # the guard is a thread lock because two loops live in two threads.
        self._locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
            weakref.WeakKeyDictionary()
        )
        self._guard = threading.Lock()
        self._warned = False

    def _sweep_closed(self) -> None:
        """Drop the entries of closed loops. The caller holds ``_guard``.

        A contended lock references its loop through its waiters, which keeps the
        weak key alive, so weak keys alone do not bound the table.
        """
        for loop in [lp for lp in self._locks if lp.is_closed()]:
            del self._locks[loop]

    def _bound(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        with self._guard:
            lock = self._locks.get(loop)
            if lock is None:
                self._sweep_closed()
                if self._locks and not self._warned:
                    # A second live loop: the two are not excluded from each other.
                    # A bare lock failed loudly here, so this says so once.
                    self._warned = True
                    logger.warning(
                        "issue-radar: a LoopBoundLock is used from a second live event "
                        "loop; the two loops are not mutually excluded"
                    )
                lock = self._locks[loop] = asyncio.Lock()
        return lock

    async def acquire(self) -> bool:
        return await self._bound().acquire()

    def release(self) -> None:
        loop = asyncio.get_running_loop()
        with self._guard:
            lock = self._locks.get(loop)
        if lock is None:
            raise RuntimeError("LoopBoundLock.release() called before any acquire on this loop")
        lock.release()

    def locked(self) -> bool:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # Outside any loop: held when any live loop's lock is held.
            with self._guard:
                self._sweep_closed()
                return any(lock.locked() for lock in self._locks.values())
        with self._guard:
            lock = self._locks.get(loop)
        return lock is not None and lock.locked()

    async def __aenter__(self) -> None:
        await self.acquire()

    async def __aexit__(self, *exc_info: object) -> None:
        self.release()

    def __repr__(self) -> str:  # pragma: no cover - debug aid only
        with self._guard:
            n = len(self._locks)
            held = sum(1 for lock in self._locks.values() if lock.locked())
        return f"<LoopBoundLock loops={n} held={held}>"
