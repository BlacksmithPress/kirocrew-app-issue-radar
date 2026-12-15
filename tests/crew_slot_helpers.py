"""The two ``ctx.chat_slots`` substrates the crew tests run on.

* :class:`CrewLogSlots` is the REAL seam over a real dashboard state: the host's own
  ``ChatSlotSDK`` (the one ``tests/harness.py`` puts on the bound context), a
  ``DashboardState`` from ``chat_test_helpers._make_state`` with a real
  ``ConversationLog``, and a real session crew log per crew slot under the test's data
  home. Only the session registry is a stand-in (a running gateway's ACP sessions):
  ``sessions.get_provider`` answers the crew log unit a slot serves on, which is how
  ``append_log_entry`` resolves the live unit. The crew store tests run on it.
* :class:`FakeChatSlots` stands in for ``ctx.chat_slots`` where the operation needs a
  running gateway (a chat turn, an AutoNudge loop, a session's model switch): it
  answers the seam's own methods, records each call, and keeps each slot's ledger
  entries in memory, in append order. The crew runtime tests install it on the bound
  context (:func:`install_fake_chat_slots`).

``run`` drives a coroutine to completion from a synchronous test, bounded so a hang
fails the test by name.
"""

from __future__ import annotations

import asyncio
import itertools
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable
from unittest.mock import MagicMock

APP = "issue-radar"
#: Every awaited call here finishes on its own signal; this only names a hang.
BOUND_SECS = 60.0
#: The longest loop message the host arms, in characters: ``autonudge_authz`` refuses
#: one over it with a 400 on every arm. Pinned here rather than read from the app, so
#: a wrong app constant fails the tests.
HOST_NUDGE_MESSAGE_MAX = 8000

_UNIT_SEQ = itertools.count(1)


def run(coro: Any) -> Any:
    """Run *coro* on a fresh event loop, bounded by :data:`BOUND_SECS`."""
    return asyncio.run(asyncio.wait_for(coro, BOUND_SECS))


# ── the real seam over a real dashboard state ───────────────────────────────


class CrewLogSlots:
    """Crew slots opened through the host's ``ChatSlotSDK``, each serving a real crew log.

    :meth:`open` opens this app's slot under a key (``issue-radar-<id>``, the key a new
    crew is born with) and creates the session crew log the slot serves on, headed with
    the slot's key, as a slot's first turn would. :meth:`roll` starts a new unit for the
    same slot (a session reset), :meth:`unserve` leaves the slot with no live session,
    and :meth:`drop` takes the slot out of the registry while its saved conversation
    stays (idle cleanup).
    """

    def __init__(self, tmp_path: Path) -> None:
        from chat_test_helpers import _make_state

        from backend import _host

        self.state = _make_state(tmp_path)
        self._units: dict[str, str] = {}
        self.state.sessions.get_provider = MagicMock(side_effect=self._provider)
        self.sdk = _host.chat_slots()
        assert self.sdk is not None, "the bound context carries no ctx.chat_slots"

    def _provider(self, session_key: str) -> Any:
        unit = self._units.get(session_key)
        return SimpleNamespace(session_id=unit) if unit else None

    def unit(self, key: str) -> str:
        """The unit *key*'s slot serves on now, ``""`` for none."""
        return self._units.get(f"dashboard:{key}", "")

    def open(self, key: str, *, unit: str | None = None) -> str:
        """Open this app's slot *key* and serve it on a new crew log unit; the unit."""
        slot, _created = run(self.sdk.open(self.state, key))
        assert slot.key == key
        return self.roll(key, unit=unit)

    def roll(self, key: str, *, unit: str | None = None) -> str:
        """Serve *key*'s slot on a NEW crew log unit (a session reset); the unit."""
        from kiro_crew.crew_log.schema import KIND_SESSION
        from kiro_crew.crew_log.store import CrewLog

        unit = unit or f"acp-{next(_UNIT_SEQ)}"
        handle = CrewLog.create(KIND_SESSION, unit, owner="owner", agent="kirocrew", slot=key)
        handle.release_ownership()
        self._units[f"dashboard:{key}"] = unit
        return unit

    def unserve(self, key: str) -> None:
        """Leave *key*'s slot live but with no live session (no unit resolves)."""
        self._units.pop(f"dashboard:{key}", None)

    def slot(self, key: str) -> Any:
        return self.sdk.get(self.state, key)

    def drop(self, key: str) -> None:
        """Take *key*'s slot out of the registry, its saved conversation kept, as idle
        cleanup does, so the crew log is read through the saved owner."""
        slot = self.slot(key)
        assert slot is not None
        log = self.state.conversation_log
        from kiro_crew.dashboard.chat_utils import _history_key_for

        meta = dict(log.get_metadata(_history_key_for(key)) or {})
        meta["app"] = APP
        log.update_metadata(_history_key_for(key), meta)
        self.state._slots.pop(key, None)
        self._units.pop(f"dashboard:{key}", None)


#: The pin row Kiro Crew carries for this app once its wheel copy is deleted: the legacy
#: slot-key prefix its crews were born under and the core entry type its ledger writer
#: appended, so ``ctx.chat_slots`` reaches both (App Kit levels 24 and 47).
PIN_ROW: dict[str, Any] = {
    "name": APP,
    "repository": "https://github.com/KiroCrewCaptain/kirocrew-app-issue-radar",
    "commit": "a" * 40,
    "version": "0.1.2",
    "treeSha256": "b" * 64,
    "archiveSha256": "c" * 64,
    "minAppSdkLevel": 1,
    "legacyNav": {"route": "/issue-radar", "icon": "Radar"},
    "legacySlotKeyPrefixes": ["crew-"],
    "legacyLogEntryTypes": ["radar/recorded"],
}


def pin_this_app(tmp_path: Path, monkeypatch: Any, row: dict[str, Any] | None = None) -> None:
    """Point the host's adoption pin table at one with this app's row (:data:`PIN_ROW`)."""
    import json

    from kiro_crew.apps import builtin_adoption_pins as pins

    table = tmp_path / "adoption-pins.json"
    table.write_text(
        json.dumps({"schemaVersion": 1, "pins": [row or PIN_ROW]}), encoding="utf-8"
    )
    monkeypatch.setenv(pins.HARNESS_PINS_ENV, str(table))
    pins.load_adoption_pins.cache_clear()


def unpin(monkeypatch: Any) -> None:
    from kiro_crew.apps import builtin_adoption_pins as pins

    monkeypatch.delenv(pins.HARNESS_PINS_ENV, raising=False)
    pins.load_adoption_pins.cache_clear()


def raw_entries(unit: str) -> list[Any]:
    """Every record *unit*'s session crew log holds, oldest first."""
    from kiro_crew.crew_log import emit as crew_log_emit
    from kiro_crew.crew_log.schema import KIND_SESSION
    from kiro_crew.crew_log.store import CrewLog

    crew_log_emit.reset_caches()
    handle = CrewLog.open(KIND_SESSION, unit)
    try:
        return list(handle.iter_from(1))
    finally:
        handle.release_ownership()


def ledger_entries(unit: str) -> list[Any]:
    """The ledger's own ``app:issue-radar/recorded`` entries *unit*'s log holds."""
    from backend import crew_store as cs

    return [e for e in raw_entries(unit) if e.type == cs.LEDGER_ENTRY_TYPE]


def plant_legacy(unit: str, data: dict[str, Any], *, src: str = "gateway") -> None:
    """Append one built-in ``radar/recorded`` entry to *unit*'s log, as its writer did."""
    from kiro_crew.crew_log.schema import KIND_SESSION
    from kiro_crew.crew_log.store import CrewLog

    handle = CrewLog.open(KIND_SESSION, unit)
    try:
        handle.append("radar/recorded", dict(data), src=src)
    finally:
        handle.release_ownership()


# ── a stand-in for the operations that need a running gateway ───────────────


@dataclass
class FakeSlot:
    """One chat slot as the crew code sees it: its public key and title, and the state
    the stand-in seam answers in ``status``."""

    key: str
    agent: str = ""
    workspace: str = ""
    model: str = ""
    title: str = ""
    running: bool = False
    #: The deliberate-pick generation ``status`` answers, and whether the runtime wrote it.
    pick_gen: int | None = 0
    pick_by_runtime: bool = False
    #: The backend's verdict on the slot's model (``model_withheld``).
    withheld: bool | None = None
    #: Whether a retry carrying a turn's consumption callbacks is queued.
    retry_queued: bool = False
    #: A person's interactive trust, which ``revoke_trust`` clears.
    trusted: bool = False
    messages: list[dict[str, Any]] = field(default_factory=list)
    #: What ``set_model`` answers while it waits (``""``: it lands).
    model_wait: str = ""


@dataclass
class FakeLoop:
    """One AutoNudge loop, the part of ``NudgeLoop`` the crew code reads."""

    id: str
    slot_key: str
    message: str = ""
    active: bool = True
    stopped_reason: str = ""
    idle_secs: int = 0
    max_cycles: int = 0
    stop_sentinel_path: str = ""


class FakeNudges:
    """``AppNudges``: this app's loops, by slot."""

    def __init__(self, seam: FakeChatSlots) -> None:
        self._seam = seam

    def get_by_slot(self, key: str) -> FakeLoop | None:
        return next((lp for lp in self._seam.loops if lp.slot_key == key), None)

    def list_all(self) -> list[FakeLoop]:
        return list(self._seam.loops)

    async def update(
        self, loop_id: str, *, active: bool | None = None, stopped_reason: str | None = None
    ) -> FakeLoop | None:
        self._seam.calls.append(("nudge_update", loop_id, active))
        for lp in self._seam.loops:
            if lp.id == loop_id:
                if active is False and lp.active:
                    lp.active = False
                    lp.stopped_reason = stopped_reason or "manual"
                    return lp
                if active is True and not lp.active and lp.stopped_reason in ("manual", "app_disabled"):
                    lp.active = True
                    lp.stopped_reason = ""
                    return lp
                return None
        return None

    async def remove_on_slot(
        self, key: str, *, only_loop_id: str | None = None, stop_reason: str = ""
    ) -> bool:
        loop = self.get_by_slot(key)
        if loop is None or (only_loop_id is not None and loop.id != only_loop_id):
            return False
        self._seam.loops.remove(loop)
        self._seam.calls.append(("nudge_remove", loop.id))
        return True


#: The stop reasons the stand-in answers, spelled as ``kiro_crew.autonudge`` does.
STOP_REASONS = {
    "stop_directive": "autonudge_stop",
    "session_start_failures": "session_start_failures",
    "consecutive_failures": "consecutive_failures",
}


class FakeChatSlots:
    """``ctx.chat_slots`` for the operations that need a running gateway.

    The dashboard state is ignored: the slots live here. Each method answers the way
    the host's seam does for this app's own slots, and records the call in
    :attr:`calls`. :attr:`turn` is the coroutine function a started turn runs, given
    ``(slot, message, on_consumed, on_irreversibly_consumed)``: by default the model
    consumes the prompt and the turn ends.
    """

    app_name = APP

    def __init__(self) -> None:
        self.live: dict[str, FakeSlot] = {}
        #: Saved conversations a ``restore`` brings back, by key.
        self.saved: dict[str, FakeSlot] = {}
        self.loops: list[FakeLoop] = []
        self.calls: list[tuple[Any, ...]] = []
        self.sent: list[tuple[str, str]] = []
        self.queued: list[tuple[str, str]] = []
        self.close_hooks: tuple[Callable[..., Any], Callable[..., Any]] | None = None
        self.log: dict[str, list[SimpleNamespace]] = {}
        self.tasks: set[asyncio.Task[Any]] = set()
        self.turn: Callable[..., Any] = _consuming_turn
        #: When set, ``arm_nudge`` answers this error.
        self.arm_error: tuple[str, int] | None = None
        self._loop_ids = itertools.count(1)
        self._seq = itertools.count(1)

    # ── slots ──────────────────────────────────────────────────────────────

    def add(self, key: str, **fields: Any) -> FakeSlot:
        slot = FakeSlot(key, **fields)
        self.live[key] = slot
        return slot

    def get(self, state: Any, key: str) -> FakeSlot | None:
        return self.live.get(key)

    def slots(self, state: Any) -> list[FakeSlot]:
        return list(self.live.values())

    def status(self, state: Any, key: str) -> dict[str, Any] | None:
        slot = self.live.get(key)
        if slot is None:
            return None
        return {
            "key": slot.key,
            "running": slot.running,
            "agent": slot.agent,
            "workspace": slot.workspace,
            "model": slot.model,
            "roles": [m.get("role", "") for m in slot.messages],
            "window_pending": False,
            "model_pick_generation": slot.pick_gen,
            "model_pick_by_runtime": slot.pick_by_runtime,
            "model_withheld": slot.withheld,
            "retry_queued": slot.retry_queued,
        }

    async def restore(self, state: Any, key: str, *, adopt_closed: bool) -> FakeSlot | None:
        self.calls.append(("restore", key, adopt_closed))
        slot = self.saved.pop(key, None)
        if slot is not None:
            self.live[key] = slot
        return slot

    async def open(
        self,
        state: Any,
        key: str,
        *,
        hidden: bool = False,
        project: str | None = None,
        model: str | None = None,
        agent: str | None = None,
        workspace: str | None = None,
    ) -> tuple[FakeSlot, bool]:
        self.calls.append(("open", key, agent, workspace, model))
        if key in self.live:
            return self.live[key], False
        slot = self.add(key, agent=agent or "", workspace=workspace or "", model=model or "")
        return slot, True

    def set_title(self, state: Any, slot: Any, title: str, *, only_untitled: bool = False) -> bool:
        self.calls.append(("set_title", slot.key, title))
        slot.title = title
        return True

    def set_model(self, state: Any, slot: Any, model: str) -> str:
        self.calls.append(("set_model", slot.key, model))
        if slot.running:
            return "turn running"
        if slot.model_wait:
            return slot.model_wait
        if slot.model != model:
            slot.model = model
            if isinstance(slot.pick_gen, int):
                slot.pick_gen += 1
            slot.pick_by_runtime = False
        return ""

    def revoke_trust(self, state: Any, slot: Any) -> bool:
        self.calls.append(("revoke_trust", slot.key))
        held, slot.trusted = slot.trusted, False
        return held

    def set_close_hooks(self, on_closed: Any, on_undone: Any) -> None:
        self.close_hooks = (on_closed, on_undone)

    def track(self, state: Any, task: asyncio.Task[Any]) -> None:
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def drain(self) -> None:
        """Await every task a turn left behind, so an assertion cannot race one."""
        for _ in range(20):
            pending = [t for t in list(self.tasks) if not t.done()]
            if not pending:
                return
            await asyncio.gather(*pending, return_exceptions=True)

    # ── turns ──────────────────────────────────────────────────────────────

    def send(
        self,
        state: Any,
        slot: Any,
        message: str,
        *,
        meta: dict[str, Any] | None = None,
        append_user: bool = True,
        user_origin: bool = False,
        typed: bool = True,
        on_consumed: Any = None,
        on_irreversibly_consumed: Any = None,
        reservation: Any = None,
    ) -> asyncio.Task[Any] | None:
        if slot.running:
            self.queued.append((slot.key, message))
            return None
        self.sent.append((slot.key, message))
        if append_user:
            slot.messages.append({"role": "user", "content": message})
        task = asyncio.ensure_future(
            self.turn(slot, message, on_consumed, on_irreversibly_consumed)
        )
        self.track(state, task)
        return task

    async def transcript(self, state: Any, key: str) -> list[Any]:
        slot = self.live.get(key) or self.saved.get(key)
        return list(slot.messages) if slot is not None else []

    # ── crew log ───────────────────────────────────────────────────────────

    def seed(self, key: str, data: dict[str, Any], *, legacy_type: str = "", at: int = 0) -> Any:
        """Put one entry in *key*'s log directly, as an earlier append left it."""
        entry = SimpleNamespace(
            action=legacy_type.split("/", 1)[1] if legacy_type else "recorded",
            data=dict(data),
            time=at or int(time.time() * 1000),
            unit=f"acp-{key}",
            seq=next(self._seq),
            legacy_type=legacy_type,
        )
        self.log.setdefault(key, []).append(entry)
        return entry

    async def append_log_entry(self, state: Any, key: str, action: str, data: dict[str, Any]) -> Any:
        if key not in self.live:
            error = RuntimeError(f"no live chat slot under {key!r}")
            error.code = "crew_log_unavailable"  # type: ignore[attr-defined]
            raise error
        self.calls.append(("append", key, action))
        return SimpleNamespace(landed=True, entry=self.seed(key, data))

    async def read_log(
        self, state: Any, key: str, *, since: Any = None, limit: int = 0, legacy: bool = False
    ) -> Any:
        entries = [e for e in self.log.get(key, []) if legacy or not e.legacy_type]
        start = since if isinstance(since, int) and since <= len(entries) else 0
        return SimpleNamespace(
            entries=tuple(entries[start:]),
            cursor=len(entries),
            restarted=start == 0,
            complete=True,
        )

    # ── AutoNudge ──────────────────────────────────────────────────────────

    def nudges(self, state: Any = None) -> FakeNudges:
        return FakeNudges(self)

    def nudge_stop_reasons(self) -> dict[str, str]:
        return dict(STOP_REASONS)

    async def arm_nudge(
        self,
        state: Any,
        slot: Any,
        *,
        message: str,
        idle_secs: int,
        max_cycles: int,
        stop_sentinel_path: str = "",
        caller: str = "",
        max_runtime_secs: int | None = None,
    ) -> tuple[FakeLoop | None, str | None, int]:
        self.calls.append(("arm", slot.key))
        if self.arm_error is not None:
            return None, self.arm_error[0], self.arm_error[1]
        if len(message) > HOST_NUDGE_MESSAGE_MAX:
            return None, f"message too long (max {HOST_NUDGE_MESSAGE_MAX} chars)", 400
        self.loops = [lp for lp in self.loops if lp.slot_key != slot.key]
        loop = FakeLoop(
            f"nl_{next(self._loop_ids)}",
            slot.key,
            message=message,
            idle_secs=idle_secs,
            max_cycles=max_cycles,
            stop_sentinel_path=stop_sentinel_path,
        )
        self.loops.append(loop)
        return loop, None, 200


async def _consuming_turn(slot: Any, message: str, on_consumed: Any, on_irreversibly: Any) -> None:
    """A turn whose model consumes the prompt and ends normally."""
    if on_consumed is not None:
        on_consumed(True)
    if on_irreversibly is not None:
        result = on_irreversibly()
        if asyncio.iscoroutine(result):
            await result


def install_fake_chat_slots(ctx: Any) -> FakeChatSlots:
    """Put a :class:`FakeChatSlots` on *ctx* (the bound context) and answer it."""
    fake = FakeChatSlots()
    ctx.chat_slots = fake
    return fake
