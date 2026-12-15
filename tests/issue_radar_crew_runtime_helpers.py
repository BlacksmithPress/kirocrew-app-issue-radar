"""The fake dashboard state, the ``ctx.chat_slots`` stand-in, crew builders and autouse
isolation the crew runtime tests share.

``test_issue_radar_crew_runtime.py`` and its ``_wake``, ``_sweep`` and ``_trust`` siblings
import these by name: the three autouse fixtures (a private SEL root per test, the app
switched on, and the stand-in seam on the bound context), the fake slot, state, loop and
nudge registry, the seam stand-in itself (:class:`_RuntimeSeam`, reached as ``_seam()``),
the crew, work-item, pass, snapshot and prompt builders, and the readers the source pins
share (the runtime's owner modules and a crew's effective trust).

The runtime reaches the gateway only through ``ctx.chat_slots`` and the worker
auto-approve seam. A chat turn, an AutoNudge loop and a session's model switch need a
running gateway, so those answer from :class:`_RuntimeSeam`; the grant is the host's
real seam (``ctx.auto_approve``) acting on the fake slot.
"""

import asyncio
import contextlib
import importlib
import itertools
import time
from types import SimpleNamespace
from typing import Any, Callable, Iterator
from unittest import mock

import pytest
from crew_slot_helpers import HOST_NUDGE_MESSAGE_MAX, run
from off_loop_helpers import off_loop

from backend import crew_runtime as cr
from backend import crew_store as cs
from kiro_crew.apps import worker_auto_approve
from kiro_crew.dashboard import chat_runner

OWNER, REPO = "o", "r"

#: Any object stands for the dashboard state the crew store hands ``ctx.chat_slots``:
#: :class:`_RuntimeSeam` keeps the ledger itself and ignores it.
_ANY_STATE = object()


def _runtime_modules() -> list[Any]:  # the mirror facade and every owner it serves names from
    return [cr, *map(importlib.import_module, cr._OWNERS)]


def _effectively_trusted(slot: Any) -> bool:
    """Would the SHARED approval path auto-approve this slot's tools right now?

    The one assertion worth making about a crew's trust. Every alternative is a
    proxy that can pass while the crew is in fact untrusted (or vice versa): the
    ``unattended`` flag is only intent, and ``slot._trust`` is a different grant
    this module must never write. So the tests below ask the real consumer.
    """
    return chat_runner._slot_is_trusted(slot)


@pytest.fixture(autouse=True)
def _private_sel_root_per_test(sel_private_root):
    """Every test in this module gets its OWN SEL root.

    The worker auto-approve seam audits before it grants, and on the event-loop
    thread the chain lock is one non-blocking attempt. On a shared root that is a
    lock race against other tests and xdist workers.
    """
    yield


@pytest.fixture(autouse=True)
def _app_is_on():
    """The grant's predicate includes the APP gate, and the test host has no
    installed app -- so pin it on, the way ``test_watch`` does, and let the tests
    that exercise a disable flip it themselves. The worker auto-approve seam reads
    the same installed record (declared, approved, enabled), so it is pinned on for
    this app alone; ``test_apps_worker_auto_approve.py`` covers its own reads."""
    # ``create=True`` so a build without the gate makes tests FAIL rather than error in
    # fixture setup.
    with (
        mock.patch.object(cr, "is_app_enabled", return_value=True, create=True),
        mock.patch.object(
            worker_auto_approve,
            "app_holds_worker_auto_approve",
            side_effect=lambda app: app == cr.APP_NAME,
        ),
    ):
        if hasattr(cr, "_disabling"):
            cr._disabling = False
        yield
        if hasattr(cr, "_disabling"):
            cr._disabling = False


# ── fakes ───────────────────────────────────────────────────────────────────


class _FakeSlot:
    """Stand-in for _ChatSlot: the attributes ``ctx.chat_slots`` reads and writes on it.

    ``_app`` and ``key`` are what the host's worker auto-approve seam checks, and it
    writes ``_trust_scope`` here, which ``chat_runner._slot_is_trusted`` (the real
    consumer) reads. ``_trust`` is a person's interactive trust, which
    ``ctx.chat_slots.revoke_trust`` clears. The pick generation, the runtime flag, the
    withheld verdict and the queued retry are what the stand-in seam's ``status``
    answers (App Kit level 52).
    """

    def __init__(
        self,
        key: str = "crew-c_1",
        agent: str = "",
        model: str = "",
        workspace: str = "",
        app: str = cr.APP_NAME,
    ):
        self.key = key
        self._app = app
        self.title = ""
        self._titled = False
        self._trust = False
        self._trust_scope = ""
        self.agent = agent
        self.model = model
        self.workspace = workspace
        self.messages: list[dict[str, Any]] = []
        self.running = False
        #: Every prompt a turn started (or queued) with, in order.
        self.prompts: list[str] = []
        #: Prompts queued behind a running turn (they carry no consumption callbacks).
        self.queued: list[str] = []
        self._model_pick_gen: int | None = 0
        self._model_runtime_pick_gen: int | None = None
        self._pending_model_pick: Any = None
        self.model_withheld: bool | None = None
        #: Whether a retry carrying a turn's consumption callbacks is queued.
        self.retry_queued = False
        self._dirty = False

    def append(self, role: str, content: str, cls: str = "", **kw: Any) -> None:
        self.messages.append({"role": role, "content": content, "cls": cls})


class _FakeState:
    """Minimal DashboardState: slot registry plus the calls the runtime makes."""

    def __init__(self) -> None:
        self.slots: dict[str, _FakeSlot] = {}
        #: Saved conversations ``ctx.chat_slots.restore`` brings back, by key.
        self.saved: dict[str, _FakeSlot] = {}
        self.created: list[dict[str, Any]] = []
        self.pushes = 0
        #: Slot keys whose turns were charged against the background-turn cap.
        self.capped: list[str] = []
        #: When set, the cap never hands out a permit — the turn never runs.
        self.permit_timeout = False

    @property
    def _slots(self) -> dict[str, _FakeSlot]:
        """The registry under the name the host's own helpers read it by
        (``chat_utils_slots.revoke_slot_trust`` walks the slots on a session)."""
        return self.slots

    @_slots.setter
    def _slots(self, value: dict[str, _FakeSlot]) -> None:
        self.slots = value

    def get_slot(self, key: str) -> _FakeSlot | None:
        return self.slots.get(key)

    async def run_background_turn(self, slot: Any, coro: Any) -> Any:
        """The app-owned concurrency cap, recording what was charged against it.

        ``ctx.chat_slots.send`` runs every turn through it. The real one abandons a
        turn after its wait budget, so ``permit_timeout`` closes the coroutine.
        """
        self.capped.append(str(getattr(slot, "key", "")))
        if self.permit_timeout:
            coro.close()
            raise TimeoutError("queued behind the background-turn cap")
        return await coro

    def get_or_create_slot(
        self,
        name: str = "",
        agent: str = "",
        workspace: str = "default",
        model: str = "",
        app: str = "",
        **kw: Any,
    ) -> _FakeSlot:
        self.created.append(
            {"name": name, "agent": agent, "workspace": workspace, "model": model, "app": app}
        )
        slot = self.slots.get(name)
        if slot is None:
            slot = _FakeSlot(name, agent=agent, model=model, workspace=workspace)
            self.slots[name] = slot
        return slot


class _FakeLoop:
    """One armed autonudge loop — the part of ``NudgeLoop`` the runtime reads."""

    def __init__(
        self,
        loop_id: str,
        slot_key: str,
        active: bool = True,
        message: str = "",
        stopped_reason: str = "",
    ):
        self.id = loop_id
        self.slot_key = slot_key
        self.active = active
        self.message = message
        self.stopped_reason = stopped_reason


class _FakeNudge:
    """This app's AutoNudge loops, as ``ctx.chat_slots`` arms and lists them.

    ``added`` names each slot a loop was armed on (``arm_nudge``, which replaces a
    loop already there), ``updates`` each pause or revival (``AppNudges.update``) and
    ``removed`` each loop taken out (``remove_on_slot``).
    """

    def __init__(self, loops: list[_FakeLoop] | None = None) -> None:
        self.loops: list[_FakeLoop] = list(loops or [])
        self.added: list[str] = []
        self.messages: list[str] = []
        self.updates: list[tuple[str, dict[str, Any]]] = []
        self.removed: list[str] = []
        self._ids = itertools.count(len(self.loops))

    def get_by_slot(self, slot_key: str) -> _FakeLoop | None:
        return next((lp for lp in self.loops if lp.slot_key == slot_key), None)

    def list_all(self) -> list[_FakeLoop]:
        return list(self.loops)

    def arm(self, slot_key: str, message: str) -> _FakeLoop:
        self.added.append(slot_key)
        self.messages.append(message)
        self.loops = [lp for lp in self.loops if lp.slot_key != slot_key]
        loop = _FakeLoop(f"nl_{next(self._ids)}", slot_key, message=message)
        self.loops.append(loop)
        return loop

    async def update(
        self, loop_id: str, *, active: bool | None = None, stopped_reason: str | None = None
    ) -> _FakeLoop | None:
        """``AppNudges.update``: a pause of a running loop, a revival of a paused one."""
        self.updates.append((loop_id, {"active": active}))
        for lp in self.loops:
            if lp.id != loop_id:
                continue
            if active is False and lp.active:
                lp.active = False
                lp.stopped_reason = stopped_reason or "manual"
                return lp
            if active is True and not lp.active and lp.stopped_reason in ("", "manual"):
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
        self.loops.remove(loop)
        self.removed.append(loop.id)
        return True


async def _idle_turn(state: Any, slot: Any, message: str, **kw: Any) -> None:
    """The chat turn a test does not care about: it ends without consuming anything."""
    return None


class _RuntimeSeam:
    """``ctx.chat_slots`` for the crew runtime tests, over a :class:`_FakeState`.

    The dashboard state the runtime passes in is the fake's slot registry, so a test
    arranges slots on it as before. Each method answers the way the host's
    ``ChatSlotSDK`` does for this app's own slot, and the parts that need a running
    gateway are the test's:

    * ``send`` calls :attr:`turn` with the chat runner's own keywords
      (``_on_consumed``, ``_on_irreversibly_consumed``, ``_turn_actor="app"``),
      through the state's ``run_background_turn`` cap, exactly as the host's send
      composes ``_run_chat`` with the cap, and queues instead while a turn runs;
    * ``arm_nudge`` and ``nudges`` act on :attr:`nudge`: a recording
      :class:`_FakeNudge`, or a real ``AutoNudgeService``, which is then reached
      through the host's own ``AppNudges`` view exactly as ``ctx.chat_slots.nudges``
      reaches it (``None``: AutoNudge is not running). ``arm_nudge`` refuses a
      message over :data:`HOST_NUDGE_MESSAGE_MAX` characters, as the host does;
    * ``restore`` asks :attr:`restore_impl` (by default the state's ``saved``
      conversations) and registers what it brings back, as the host's does;
    * the crew log keeps each slot's ledger entries in memory, in append order
      (:meth:`seed`).
    """

    app_name = cr.APP_NAME

    def __init__(self) -> None:
        self.nudge: _FakeNudge | None = None
        self.turn: Callable[..., Any] = _idle_turn
        self.close_hooks: tuple[Any, Any] | None = None
        self.calls: list[tuple[Any, ...]] = []
        self.log: dict[str, list[SimpleNamespace]] = {}
        self.tasks: set[asyncio.Task[Any]] = set()
        #: The reason ``set_model`` answers while it waits (``""``: it lands).
        self.model_wait = ""
        #: The crew log's epoch-millisecond clock an entry is stamped with.
        self.clock: Callable[[], int] = lambda: int(time.time() * 1000)
        self._seq = itertools.count(1)

    async def restore_impl(self, state: Any, key: str) -> Any:
        saved = getattr(state, "saved", None)
        return saved.pop(key, None) if isinstance(saved, dict) else None

    # ── slots ──────────────────────────────────────────────────────────────

    @staticmethod
    def _registry(state: Any) -> dict[str, Any]:
        slots = getattr(state, "slots", None)
        return slots if isinstance(slots, dict) else {}

    def get(self, state: Any, key: str) -> Any | None:
        slot = self._registry(state).get(key)
        return slot if getattr(slot, "_app", None) == cr.APP_NAME else None

    def slots(self, state: Any) -> list[Any]:
        return [s for s in self._registry(state).values() if getattr(s, "_app", None) == cr.APP_NAME]

    def status(self, state: Any, key: str) -> dict[str, Any] | None:
        slot = self.get(state, key)
        if slot is None:
            return None
        gen = getattr(slot, "_model_pick_gen", None)
        gen = gen if isinstance(gen, int) and not isinstance(gen, bool) else None
        return {
            "key": slot.key,
            "running": bool(getattr(slot, "running", False)),
            "agent": getattr(slot, "agent", ""),
            "workspace": getattr(slot, "workspace", ""),
            "model": getattr(slot, "model", "") or "",
            "roles": [m.get("role", "") for m in getattr(slot, "messages", [])],
            "window_pending": False,
            "model_pick_generation": gen,
            "model_pick_by_runtime": gen is not None
            and getattr(slot, "_model_runtime_pick_gen", None) == gen,
            "model_withheld": getattr(slot, "model_withheld", None),
            "retry_queued": bool(getattr(slot, "retry_queued", False)),
        }

    async def restore(self, state: Any, key: str, *, adopt_closed: bool) -> Any | None:
        self.calls.append(("restore", key, adopt_closed))
        slot = await self.restore_impl(state, key)
        if slot is not None and isinstance(getattr(state, "slots", None), dict):
            state.slots[key] = slot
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
    ) -> tuple[Any, bool]:
        existing = self._registry(state).get(key)
        if existing is not None:
            return existing, False
        slot = state.get_or_create_slot(
            name=key, agent=agent or "", workspace=workspace or "", model=model or "", app=cr.APP_NAME
        )
        return slot, True

    def set_title(self, state: Any, slot: Any, title: str, *, only_untitled: bool = False) -> bool:
        self.calls.append(("set_title", slot.key, title))
        slot.title = title
        slot._titled = True
        return True

    def set_model(self, state: Any, slot: Any, model: str) -> str:
        """The host's ``switch_model`` contract: lands between turns, bumps the generation."""
        self.calls.append(("set_model", slot.key, model))
        if getattr(slot, "running", False):
            return "turn running"
        if self.model_wait:
            return self.model_wait
        if getattr(slot, "_pending_model_pick", None) is not None:
            return "pick pending"
        if (getattr(slot, "model", "") or "") != model:
            slot.model = model
            if isinstance(getattr(slot, "_model_pick_gen", None), int):
                slot._model_pick_gen += 1
            slot._dirty = True
        return ""

    def revoke_trust(self, state: Any, slot: Any) -> bool:
        """The host's revoke (``chat_utils_slots.revoke_slot_trust``, which the seam's
        ``revoke_trust`` runs): it only removes, clearing the slot's trust, that of
        every slot on its session and the session's cached policy. Whether it held it."""
        from kiro_crew.dashboard.chat_utils_slots import revoke_slot_trust

        self.calls.append(("revoke_trust", slot.key))
        held = bool(getattr(slot, "_trust", False))
        revoke_slot_trust(state, slot)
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
        slot.prompts.append(message)
        if getattr(slot, "running", False):
            slot.queued.append(message)
            return None
        if append_user:
            slot.append("user", message)
        turn = self.turn(
            state,
            slot,
            message,
            _directive_user_origin=user_origin,
            _message_is_typed=typed,
            _turn_actor="app",
            _on_consumed=on_consumed,
            _on_irreversibly_consumed=on_irreversibly_consumed,
        )
        capped = getattr(state, "run_background_turn", None)
        if callable(capped):
            turn = capped(slot, turn)
        task = asyncio.ensure_future(turn)
        self.track(state, task)
        return task

    async def transcript(self, state: Any, key: str) -> list[Any]:
        slot = self._registry(state).get(key) or getattr(state, "saved", {}).get(key)
        return list(getattr(slot, "messages", []) or [])

    # ── crew log ───────────────────────────────────────────────────────────

    def seed(self, key: str, data: dict[str, Any]) -> SimpleNamespace:
        """Put one ledger entry in *key*'s log, as an append that landed leaves it."""
        entry = SimpleNamespace(
            action="recorded",
            data=dict(data),
            time=int(self.clock()),
            unit=f"acp-{key}",
            seq=next(self._seq),
            legacy_type="",
        )
        self.log.setdefault(key, []).append(entry)
        return entry

    async def append_log_entry(self, state: Any, key: str, action: str, data: dict[str, Any]) -> Any:
        if self.get(state, key) is None:
            error = RuntimeError(f"no live chat slot under {key!r}")
            error.code = "crew_log_unavailable"  # type: ignore[attr-defined]
            raise error
        return SimpleNamespace(landed=True, entry=self.seed(key, data))

    async def read_log(
        self, state: Any, key: str, *, since: Any = None, limit: int = 0, legacy: bool = False
    ) -> Any:
        entries = list(self.log.get(key, []))
        start = since if isinstance(since, int) and 0 <= since <= len(entries) else 0
        return SimpleNamespace(
            entries=tuple(entries[start:]),
            cursor=len(entries),
            restarted=start == 0,
            complete=True,
        )

    # ── AutoNudge ──────────────────────────────────────────────────────────

    def nudges(self, state: Any = None) -> Any | None:
        if self.nudge is None or isinstance(self.nudge, _FakeNudge):
            return self.nudge
        from kiro_crew.apps.chat_slot_sdk import AppNudges, ChatSlotSDK

        return AppNudges(ChatSlotSDK(cr.APP_NAME), self.nudge, state)

    def nudge_stop_reasons(self) -> dict[str, str]:
        """The host's own spellings (``kiro_crew.autonudge``), as the seam answers them."""
        from kiro_crew.apps.chat_slot_sdk import ChatSlotSDK

        return ChatSlotSDK(cr.APP_NAME).nudge_stop_reasons()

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
    ) -> tuple[Any, str | None, int]:
        self.calls.append(("arm", slot.key, idle_secs, max_cycles, stop_sentinel_path))
        if self.nudge is None:
            return None, "AutoNudge is not running", 503
        if len(message) > HOST_NUDGE_MESSAGE_MAX:
            return None, f"message too long (max {HOST_NUDGE_MESSAGE_MAX} chars)", 400
        if isinstance(self.nudge, _FakeNudge):
            return self.nudge.arm(slot.key, message), None, 200
        # A real service: armed as the host's chokepoint arms an app's loop, replacing
        # the loop on the slot and bounded at a runtime ceiling.
        loop = await self.nudge.add(
            slot_key=slot.key,
            message=message,
            idle_secs=idle_secs,
            max_cycles=max_cycles,
            stop_sentinel_path=stop_sentinel_path,
            max_runtime_secs=max_runtime_secs or 86_400,
        )
        return loop, None, 200


#: The stand-in this test runs on, set by :func:`_runtime_seam`.
SEAM: _RuntimeSeam | None = None


@pytest.fixture(autouse=True)
def _runtime_seam(bound_ctx):
    """``ctx.chat_slots`` is the :class:`_RuntimeSeam` for every test, with no folds kept."""
    global SEAM
    SEAM = _RuntimeSeam()
    bound_ctx.chat_slots = SEAM
    cs.forget_folds()
    cr._titled.clear()
    yield SEAM
    cs.forget_folds()
    cr._titled.clear()
    SEAM = None


def _seam() -> _RuntimeSeam:
    assert SEAM is not None, "the _runtime_seam fixture is not active"
    return SEAM


@contextlib.contextmanager
def _nudges(svc: _FakeNudge | None) -> Iterator[_FakeNudge | None]:
    """Run with *svc* as this app's AutoNudge loops (``None``: AutoNudge not running)."""
    seam = _seam()
    prior, seam.nudge = seam.nudge, svc
    try:
        yield svc
    finally:
        seam.nudge = prior


def _app(state: _FakeState | None) -> Any:
    """What ``sweep_repo`` takes now: the dashboard state itself."""
    return state


async def _poll_once(watch: Any, state: Any) -> None:
    """One ``watch._poll_once`` with *state* as the gateway's dashboard state.

    The state is reached through the bound context (``_host.dashboard_state``), and
    handed over as the gateway application too where the watcher still takes one.
    """
    import inspect

    from backend import _host

    _host.bound().http_app = {"state": state}
    arguments = [{"state": state}] if inspect.signature(watch._poll_once).parameters else []
    await watch._poll_once(*arguments)


def _crew(root, name="Andromeda", **spec) -> dict[str, Any]:
    # Off the loop for the reason ``_item`` gives: most callers are async tests.
    return off_loop(cs.create_crew, OWNER, REPO, {"name": name, **spec}, root)


def _key(crew_id: str, root: Any = None) -> str:
    """The slot key *crew_id*'s record was born with."""
    found = cs.read_crew(OWNER, REPO, crew_id, root) if root is not None else None
    return cs.crew_slot_key(found) if found else cs.new_slot_key(crew_id)


def _commit(root, crew_id, number, patch, kind="claim", text="seeded", **kw) -> dict[str, Any]:
    """One ledger write through the crew store's real write path, from a sync or async test.

    ``crew_store.commit_work_progress`` over a dashboard state where the crew's slot is
    live, as the write route makes it: its refusals, its carry and its one entry, appended
    to the stand-in seam's log. The write's own answer (``item``, ``event``, ``skip``).
    """
    key = _key(crew_id, root)
    state = _FakeState()
    state.slots[key] = _FakeSlot(key)
    return off_loop(
        run,
        cs.commit_work_progress(
            OWNER, REPO, crew_id, int(number), patch, kind, text, root=root, state=state, **kw
        ),
    )


def _item(root, crew_id, number, **patch) -> dict[str, Any]:
    """Seed one work item through the real write path: one entry in the crew's log."""
    return _commit(root, crew_id, number, patch)["item"]


def _work_items(root, crew_id, *, open_only=False) -> list[dict[str, Any]]:
    """The crew's folded work items (``crew_store.list_work_items``), from a sync test."""
    return off_loop(
        run,
        cs.list_work_items(OWNER, REPO, crew_id, root, open_only=open_only, state=_ANY_STATE),
    )


def _skips(root) -> dict[str, Any]:
    """The repository's shared skip index (``crew_store.read_skips``), from a sync test."""
    return off_loop(run, cs.read_skips(OWNER, REPO, root, state=_ANY_STATE))


def _pass(root, crew_id, number, reason, scope, text="", **patch) -> dict[str, Any]:
    """Seed one pass on *number* through the real write path; the write's answer."""
    return _commit(
        root,
        crew_id,
        number,
        {"phase": "skipped", **patch},
        "skip",
        text or f"passed on #{number}",
        skip_reason=reason,
        skip_scope=scope,
    )


def _snapshot(owner, repo, crew, root=None, key=None, state=None) -> dict[str, Any]:
    """``crew_runtime.build_snapshot`` run to completion, from a sync or an async test."""
    return off_loop(run, cr.build_snapshot(owner, repo, crew, root, key, state=state or _ANY_STATE))


def _compose(slot, owner, repo, crew, root=None, key=None, state=None) -> str:
    """``crew_runtime.compose_turn_prompt_async`` for *slot* (its rows are the transcript)."""
    fake = state or _FakeState()
    if slot is not None and isinstance(getattr(fake, "slots", None), dict):
        fake.slots.setdefault(slot.key, slot)
    return off_loop(run, cr.compose_turn_prompt_async(fake, slot, owner, repo, crew, root, key))


class _FakeClient:
    """The gh layer, stubbed. Counts calls so the sweep's API cost is assertable."""

    def __init__(self, issue=None, pr=None, timeline=None, enriched=None):
        self.issue = issue or {"comments": 0, "state": "open"}
        self.pr = pr or {}
        self.timeline = timeline or []
        self.enriched = enriched or []
        self.calls: list[str] = []

    def get_issue_detail(self, owner, repo, number, **kw):
        self.calls.append(f"issue:{number}")
        return dict(self.issue)

    def get_pr_detail(self, owner, repo, number, **kw):
        self.calls.append(f"pr:{number}")
        return dict(self.pr)

    def list_issue_timeline(self, owner, repo, number, **kw):
        self.calls.append(f"timeline:{number}")
        return list(self.timeline)

    def enrich_pulls_by_number(self, owner, repo, pulls, **kw):
        self.calls.append("enrich")
        return list(self.enriched)


def _ledger(root, crew_id) -> dict[str, Any]:
    """The crew's folded ledger (``crew_store.read_ledger``), from a sync or async test."""
    return off_loop(run, cs.read_ledger(OWNER, REPO, crew_id, root, state=_ANY_STATE))


def _work_item(root, crew_id, number) -> dict[str, Any] | None:
    """One folded work item (``crew_store.read_work_item``), from a sync or async test."""
    return off_loop(run, cs.read_work_item(OWNER, REPO, crew_id, number, root, state=_ANY_STATE))
