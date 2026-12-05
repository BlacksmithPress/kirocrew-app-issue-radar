"""A crew's app-owned session.

Its slot key and title, liveness and the freshly read crew record, the scoped
auto-approve grant it runs under, attaching or launching it with its turn model, and
dispatching a turn. The slot, its title, its turns and its AutoNudge loop all go
through ``ctx.chat_slots`` (:mod:`backend.crew_slots`), and the grant through the
worker auto-approve seam (``_host.worker_grants``). Callers reach every name here
through :mod:`backend.crew_runtime`.
"""

from __future__ import annotations

import asyncio
import logging
from functools import partial
from pathlib import Path
from typing import Any

from ._host import worker_grants

from . import crew_model, crew_slots, crew_store, provider
from .crew_runtime_prompt import compose_turn_prompt_async


logger = logging.getLogger("kirocrew.app.issue-radar")


APP_NAME = "issue-radar"


#: Crews get a turn on this idle gap when the sweep has nothing to report. The
#: watcher is the real scheduler (it fires on an actual signal, new work included);
#: this is the fallback clock for whatever the watcher cannot see, so it is
#: deliberately slow. ``autonudge`` clamps it to [15s, 24h].
DEFAULT_IDLE_SECS = 300

#: The last title this process set on each crew slot: ``slot key -> (slot object id,
#: title)``. ``ctx.chat_slots.set_title`` stores the title redacted and pushes it to
#: every dashboard, so a title is set once per slot object rather than every cycle.
_titled: dict[str, tuple[int, str]] = {}


# ── session launch / attach ─────────────────────────────────────────────────


def stop_sentinel_path(owner: str, repo: str, crew_id: str, root: Path | None = None) -> Path:
    """Kill switch for the crew's loop. Lives in the crew's own item dir, which
    ``list_work_items`` globs for ``*.json`` only — so this file is invisible to it."""
    d = crew_store.crews_dir(owner, repo, root) / crew_id
    d.mkdir(parents=True, exist_ok=True)
    return d / "STOP"


def _slot_title(owner: str, repo: str, crew: dict[str, Any], slot_key: str) -> str:
    """A human title for the worker slot.

    The crew name is FREE TEXT in the create dialog, and a title is persisted and
    broadcast, so ``ctx.chat_slots.set_title`` stores it redacted and withholds it
    (the slot keeps its key as its name) when redaction is not available.
    """
    return f"{crew.get('name') or slot_key} · {owner}/{repo}"


# ── the auto-approve grant ──────────────────────────────────────────────────
#
# A crew runs with nobody watching, so its tool calls have to be approved by
# something other than a person. What that something must NOT be is
# ``slot._trust``: that flag is the interactive "trust this session" grant, it
# never expires, and nothing audits it as a grant because the human's click IS
# the record. A backend stamping it produces an unbounded auto-approval with no
# activation trail — which is why ``spec_builder`` was made to stop doing exactly
# that. Crews take the TASK RUNNER's shape instead: the record's ``unattended``
# flag is only the operator's intent, and the live decision is a scoped grant
# that is SEL-audited fail-closed before it exists, expires by itself, and is
# re-checked on every single approval. The grant is held through the App Kit's
# worker auto-approve seam, which this app declares in its manifest
# (``permissions.workerAutoApprove``); the seam lets it reach only its own crew
# slots and its own scope keys, and ends every grant when the app is disabled.

#: The app's handle on the seam.
_GRANTS = worker_grants()

# Recorded on every SEL entry for a crew grant, so an auditor can tell an
# unattended crew's grant from a human's dashboard click.
GRANT_SOURCE = _GRANTS.source

# How long ONE crew grant lives. This is not the renewal interval — the watchdog
# re-derives the grant every ``watch.POLL_INTERVAL_SEC`` (60s) — it is how long
# the grant outlives a watchdog that has STOPPED, which is the hole a bare
# in-memory flag left open: nothing clears a granted flag when the sweep dies but
# the process keeps running. Fifteen cycles of slack, so a stalled or slow sweep
# never strips trust from a crew mid-turn, while a dead watchdog stops the crew in
# minutes instead of at ``SafetyOverride``'s 6h ad-hoc default or its 24h ceiling.
TRUST_TTL_SECS = 900


def _grant_name(crew_id: str) -> str:
    """The seam's name for one crew's grant."""
    return f"crew-{crew_id}"


def autoapprove_scope(crew_id: str) -> str:
    """Scope key holding one crew's auto-approve grant.

    Built by the seam inside this app's own namespace. Enforcement is the shared
    approval path's per-approval ``is_scope_active(scope)``; the crew record's
    ``unattended`` flag carries no authority of its own.
    """
    return _GRANTS.scope(_grant_name(crew_id))


def _hold_grant(slot: Any, crew_id: str) -> bool:
    """Extend a live grant, or mint a freshly-audited one. True if usable after.

    RENEWAL IS A SLIDE, NOT A RE-ACTIVATION, and that choice is load-bearing twice
    over. Re-activating every 60s would write a critical SEL entry per cycle —
    1,440 a day per crew, burying the one activation an auditor came to find — and
    it would reset ``activated_at``, so the 24h ceiling could never be reached and
    "expiring" would be a word rather than a bound. The seam's ``hold`` slides a
    live grant (not audited per call: it extends an already-audited grant within
    its already-audited ceiling) and mints only when there is none.

    When the ceiling IS reached the slide is refused, and rather than let the grant
    lapse under a crew that is mid-turn, a NEW grant is minted — which is freshly
    audited. A crew running for a week therefore leaves one activation record per
    day, not one for all time.
    """
    return _GRANTS.hold(slot, _grant_name(crew_id), ttl_secs=TRUST_TTL_SECS)


def release_grant(crew_id: str, slot: Any = None) -> bool:
    """End one crew's grant, and clear it from *slot*. True if anything was held."""
    return _GRANTS.release(_grant_name(crew_id), slot)


def release_slot_grant(slot: Any) -> bool:
    """Clear whatever scoped grant this app's crew *slot* carries. True if any."""
    return _GRANTS.release_slot(slot)


def sync_trust(slot: Any, crew: dict[str, Any]) -> bool:
    """Hold the crew's auto-approve grant in step with its record. Returns trust.

    Called at launch AND from the watchdog every cycle, and it is an ASSIGNMENT,
    not a one-way set: a crew whose ``unattended`` flag is turned off, or which
    stops being live, loses the grant within one cycle. Liveness is re-checked here
    and not only by the caller, so this function cannot hand a grant to a paused
    crew whatever path reaches it.

    The seam carries the scope key onto the slot, because the consumer of the grant
    is the shared dashboard approval path: a grant nothing consults is a control in
    name only. A slot without it is unaffected by any of this, and the interactive
    trust a person clicks is never written here.

    What bounds the grant, stated plainly because it is a security control: it is
    SEL-audited fail-closed before it exists, it expires ``TRUST_TTL_SECS`` after
    the last watchdog cycle that touched it, it is re-checked on every approval
    rather than sampled once, and it cannot be extended past the 24h ceiling
    without a fresh audited activation. If the audit write fails, or the seam
    refuses (the app is off or does not declare the grant), there is no grant at
    all and the crew falls back to the ordinary approval path.
    """
    crew_id = str(crew.get("id") or "")
    want = bool(crew.get("unattended")) and is_live(crew)
    had = _GRANTS.holds(slot, _grant_name(crew_id))
    if not want:
        release_grant(crew_id, slot)
        if had:
            logger.info("issue-radar crew %s: trust revoked", crew.get("id"))
        return False
    granted = _hold_grant(slot, crew_id)
    if not granted:
        # The seam audits fail-closed and refuses an app that is off, so the ways
        # here are a SEL write that failed or a refused grant. Fail closed too: no
        # grant, and say so loudly, because the visible symptom is otherwise just a
        # crew that mysteriously stalls on an approval prompt nobody is watching.
        logger.error(
            "issue-radar crew %s: auto-approve grant REFUSED (its audit could not "
            "be written, or the app may not hold one); the crew will fall back to "
            "interactive approval",
            crew.get("id"),
        )
    elif not had:
        logger.info("issue-radar crew %s: trust established", crew.get("id"))
    return granted


async def ensure_crew_session(state: Any, owner: str, repo: str, crew: dict[str, Any]) -> Any:
    """Attach to (or create) the crew's app-owned slot and return it.

    Through ``ctx.chat_slots``: the live slot under the crew's key, else its saved
    conversation restored (``adopt_closed``: the app owns this slot's lifecycle, and
    idle cleanup closes such a slot on idleness alone), else a new slot opened with
    the crew record's agent, workspace and model. ``model`` OVERRIDES whatever the
    chosen agent pins, because ``open`` stamps it on a new slot: the crew's config is
    the operator's last word. The seam judges the agent the way the new-chat route
    does, and opens a legacy ``crew-<id>`` key only for a conversation this app already
    holds; a refusal raises and no slot is made.
    """
    seam = crew_slots.require_chat_slots()
    slot_key = _slot_key(crew)
    slot = crew_slots.live_slot(state, slot_key)
    if slot is None:
        slot = await seam.restore(state, slot_key, adopt_closed=True)
    if slot is None:
        slot, _created = await seam.open(
            state,
            slot_key,
            agent=str(crew.get("agent") or "kirocrew"),
            workspace=str(crew.get("workspace") or "default"),
            model=str(crew.get("model") or ""),
        )
    _set_title(state, slot, _slot_title(owner, repo, crew, slot_key))
    await asyncio.to_thread(sync_trust, slot, crew)
    return slot


def _set_title(state: Any, slot: Any, title: str) -> None:
    """Title the crew's slot once per slot object (``ctx.chat_slots.set_title``).

    Set as a title the person gave, so the loop's messages, which arrive as rows on an
    app-owned slot nobody named, never make an auto-titler rename the crew's session
    after whatever its first turn happened to do.
    """
    key = str(getattr(slot, "key", "") or "")
    if _titled.get(key) == (id(slot), title):
        return
    seam = crew_slots.chat_slots()
    try:
        if seam is not None and seam.set_title(state, slot, title):
            _titled[key] = (id(slot), title)
    except Exception:  # pragma: no cover - a title is never load-bearing
        logger.warning("issue-radar: could not title crew slot %s", key, exc_info=True)


async def _turn_model_items(
    state: Any,
    slot: Any,
    owner: str,
    repo: str,
    crew: dict[str, Any],
    root: Path | None = None,
) -> list[dict[str, Any]] | None:
    """The open work items the next turn's model is chosen from, read off the loop.

    ``None`` when there is nothing to choose: a crew with no triage model, and no
    triage model to switch off, never reads.
    """
    if slot is None:
        return None
    if not crew_model.triage_model(crew) and not crew_model.is_managed(slot):
        return None
    if crew_model.is_held(crew):
        # A person's pick holds the slot's model: there is nothing to choose.
        return None
    return await crew_store.list_work_items(
        owner,
        repo,
        str(crew.get("id")),
        root,
        open_only=True,
        state=state,
        slot_key=_slot_key(crew),
    )


async def _record_model_hold(
    owner: str, repo: str, crew: dict[str, Any], root: Path | None = None
) -> None:
    """Put a hand-picked model hold seen in this process on the crew record.

    So a gateway restart keeps the person's pick rather than switching over it.
    Off the loop, and compare-and-set on what the hold was seen under -- the model
    settings and the crew's hold release count -- so a release that lands while the
    write is queued wins.
    """
    seen = crew_model.hold_seen_at(crew)
    if seen is None or not crew_model.hold_to_record(crew):
        return
    model, triage = crew_model.work_model(crew), crew_model.triage_model(crew)
    try:
        await asyncio.to_thread(
            partial(
                crew_store.set_crew_model_held,
                owner,
                repo,
                str(crew.get("id")),
                model=model,
                triage_model=triage,
                seen_releases=seen,
                root=root,
            )
        )
    except Exception:  # pragma: no cover - the in-process hold still applies
        logger.warning(
            "issue-radar crew %s: could not record the hand-picked model hold",
            crew.get("id"),
            exc_info=True,
        )


async def _apply_turn_model(
    state: Any,
    slot: Any,
    owner: str,
    repo: str,
    crew: dict[str, Any],
    root: Path | None = None,
) -> bool:
    """Point the crew's slot at the model its next turn runs on (see ``crew_model``).

    The decision and the write are one synchronous step after the read, so a turn
    that started during the read is seen and left alone.
    """
    items = await _turn_model_items(state, slot, owner, repo, crew, root)
    if items is None:
        return False
    moved = crew_model.apply_turn_model(state, slot, crew, items)
    await _record_model_hold(owner, repo, crew, root)
    return moved


async def launch_crew(
    state: Any,
    owner: str,
    repo: str,
    crew: dict[str, Any],
    root: Path | None = None,
    key: provider.RepoKey | None = None,
) -> Any:
    """Bring a crew online: ensure its session, then arm its nudge loop.

    ``max_cycles=0``: a crew is not a bounded errand. Its brakes are the record's
    ``enabled``/``retired_at`` flags, the STOP sentinel, and the app's own enabled
    gate, all of which the watchdog re-reads every cycle. The loop is armed through
    ``ctx.chat_slots.arm_nudge``, which bounds every app loop at the owner's runtime
    ceiling (``monitoring.max_runtime_secs``) even with ``max_cycles=0``; a loop that
    reaches it stops, and the watchdog arms a fresh one on its next pass.
    """
    slot = await ensure_crew_session(state, owner, repo, crew)
    await _apply_turn_model(state, slot, owner, repo, crew, root)
    await arm_crew_loop(state, slot, owner, repo, crew, root, key)
    return slot


async def arm_crew_loop(
    state: Any,
    slot: Any,
    owner: str,
    repo: str,
    crew: dict[str, Any],
    root: Path | None = None,
    key: provider.RepoKey | None = None,
    *,
    prompt: str | None = None,
) -> bool:
    """Arm the crew's AutoNudge loop on *slot*, replacing one already there. Whether it armed.

    The message is the turn prompt composed now unless *prompt* is given. A refusal
    (AutoNudge not running, the slot not live, the stop file sensitive) is logged and
    the watchdog tries again on its next pass.
    """
    seam = crew_slots.chat_slots()
    if seam is None:
        logger.warning(
            "issue-radar crew %s: ctx.chat_slots unavailable; session exists but no loop",
            crew.get("id"),
        )
        return False
    message = prompt
    if message is None:
        message = await compose_turn_prompt_async(state, slot, owner, repo, crew, root, key)
    sentinel = await asyncio.to_thread(stop_sentinel_path, owner, repo, str(crew.get("id")), root)
    loop, error, status = await seam.arm_nudge(
        state,
        slot,
        message=message,
        idle_secs=DEFAULT_IDLE_SECS,
        max_cycles=0,
        stop_sentinel_path=str(sentinel),
    )
    if error is not None or loop is None:
        logger.warning(
            "issue-radar crew %s: its loop was not armed (%s): %s",
            crew.get("id"),
            status,
            error or "no loop",
        )
        return False
    return True


# ── turn dispatch ───────────────────────────────────────────────────────────


#: ``async (slot_key, prompt, consumed)``, set by ``crew_wake_inflight``: told when
#: the model consumed a crew turn's prompt, or the turn ended before it did.
_ADMISSION_HOOK: Any = None


async def _tell_admission(slot: Any, prompt: str, admitted: bool) -> bool:
    hook = _ADMISSION_HOOK
    if hook is None:
        return True
    try:
        await hook(str(getattr(slot, "key", "")), prompt, admitted)
    except Exception:  # never let the bookkeeping fail a turn
        logger.warning("issue-radar: crew admission hook failed", exc_info=True)
        return False
    return True


class _TurnAdmission:
    """Tells :data:`_ADMISSION_HOOK` whether one dispatched crew turn consumed its prompt.

    The hook hears ``True`` only once the model has CONSUMED the prompt: the chat
    runner's consumption callbacks (output streamed, or a real end of turn), which
    ``ctx.chat_slots.send`` passes through and which also ride any retry the runner
    queues. A turn that ends before that tells it ``False``; a restart tells it
    nothing, and the carry's process stamp hands the ask back. ``finalized`` is set
    before the shielded write, so a cancel that lands during it cannot race another
    write, and a completed failed write clears the flag so the end-of-turn settlement
    retries it.

    Each attempt is settled when it ends. The first one: consumed, or else returned
    unless a retry carrying these callbacks is queued (the slot's status,
    ``retry_queued``). A retry the queue drain runs later is watched from its own
    ``on_consumed(True)``: when that turn ends still consumed (an empty response
    retracts it), the ask is consumed.
    """

    def __init__(self, state: Any, slot: Any, prompt: str) -> None:
        self.state = state
        self.slot = slot
        self.prompt = prompt
        self.consumed = False
        self.finalized = False
        self.first_done = False
        self.watched: set[Any] = set()

    def _retry_queued(self) -> bool:
        return crew_slots.retry_queued(crew_slots.status(self.state, self.slot))

    async def finalize(self) -> None:
        if not self.finalized:
            self.finalized = True
            if not await asyncio.shield(_tell_admission(self.slot, self.prompt, True)):
                self.finalized = False

    def note_consumed(self, value: bool = True) -> None:
        self.consumed = value
        turn = asyncio.current_task()
        if value and self.first_done and turn is not None and turn not in self.watched:
            self.watched.add(turn)
            crew_slots.track(self.state, asyncio.ensure_future(self._settle_after(turn)))

    async def _settle_after(self, turn: Any) -> None:
        try:
            await turn
        except (asyncio.CancelledError, Exception):
            if not turn.done():
                raise
        if self.consumed:
            await self.finalize()

    async def settle(self, task: asyncio.Task[Any]) -> None:
        """Settle the first attempt once *task*, the turn ``send`` started, has ended."""
        try:
            await task
        except asyncio.CancelledError:
            if not task.done():
                raise  # this watcher was cancelled (shutdown), not the turn
            self.first_done = True
            if not self.finalized and (self.consumed or not self._retry_queued()):
                await asyncio.shield(_tell_admission(self.slot, self.prompt, self.consumed))
            return
        except Exception:
            # The turn failed (no background-turn permit within its wait, a backend
            # error): the gateway's guarded start shows its own card in the session.
            logger.warning(
                "issue-radar: crew turn on %s ended with an error",
                getattr(self.slot, "key", "?"),
                exc_info=True,
            )
        self.first_done = True
        if self.consumed:
            await self.finalize()
        elif not self.finalized and not self._retry_queued():
            await _tell_admission(self.slot, self.prompt, False)


def dispatch_crew_turn(state: Any, slot: Any, prompt: str) -> bool:
    """Start one crew turn. Returns True when a turn actually started.

    THE dispatch path for this app: every route by which a crew gets a turn comes
    through here, so every one of them goes through ``ctx.chat_slots.send``, which
    runs the turn under the operator's background-turn cap and the gateway's guarded
    start (its turn ceiling, and the card it shows when a turn never got a permit).
    The turn is recorded with the actor ``app``. A slot already running queues the
    message instead, with no consumption callbacks, and that answers ``False``.
    """
    seam = crew_slots.chat_slots()
    if seam is None:
        logger.warning("issue-radar: no ctx.chat_slots, so no crew turn on %s", slot.key)
        return False
    admission = _TurnAdmission(state, slot, prompt)
    try:
        task = seam.send(
            state,
            slot,
            prompt,
            append_user=True,
            user_origin=False,
            on_consumed=admission.note_consumed,
            on_irreversibly_consumed=admission.finalize,
        )
    except (PermissionError, RuntimeError, ValueError):
        logger.warning("issue-radar: crew turn on %s was refused", slot.key, exc_info=True)
        return False
    if task is None:
        return False
    crew_slots.track(state, asyncio.ensure_future(admission.settle(task)))
    return True


def _slot_key(crew: dict[str, Any]) -> str:
    """The crew's session key: the one its record was born with
    (:func:`crew_store.crew_slot_key`). One definition, because a second spelling of the
    fallback would silently address a different slot."""
    return crew_store.crew_slot_key(crew)


async def _rehydrate(state: Any, slot_key: str) -> Any:
    """Bring back a slot the gateway does not hold in memory (tab closed, restart).

    AutoNudge cannot do this for us: arming and firing both gate on the slot being
    resident, so a crew whose slot left the registry is unreachable by nudge alone.
    ``ctx.chat_slots.restore`` reads off the event loop and answers only a slot this
    app owns.
    """
    seam = crew_slots.chat_slots()
    if not slot_key or seam is None:
        return None
    try:
        return await seam.restore(state, slot_key, adopt_closed=True)
    except Exception:  # pragma: no cover - defensive
        logger.debug("issue-radar: restore failed for %s", slot_key, exc_info=True)
        return None


async def _current_crew(
    owner: str, repo: str, crew: dict[str, Any], root: Path | None = None
) -> dict[str, Any] | None:
    """The crew's record as the store holds it NOW, or ``None`` if it cannot be read.

    Liveness is durable state and every caller here holds a SNAPSHOT of it. A pause
    writes ``paused_reason`` through ``crew_store`` and can reach no snapshot any
    caller is holding, so ``is_live`` on a snapshot taken before an ``await`` reads
    live for a crew that is already stopped — and the two things that follow, the
    auto-approve grant and the turn itself, are exactly what a pause exists to
    prevent. Re-reading immediately before them is what makes the check current.

    OFF the loop, like every other store read here, and that is not a weakness of
    the check: :func:`wake_crew` documents why the read's own thread hop cannot hide
    a stop. The record carries operator free text (``extra_prompt``) that the write
    path length-checks no further than "is a string", so parsing it on the loop would
    put an unbounded blocking read on the gateway's only thread — precisely the
    hazard ``no-blocking-call-on-event-loop`` exists for.

    ``None``, never the caller's snapshot, when there is no readable record — FAIL
    CLOSED. Falling back to the snapshot would answer a governance question with the
    very value whose staleness is in question, so a record that is missing, corrupt
    or unreadable would go on authorizing turns from it. Every caller here is handed
    crews listed from the same store and root, so a readable record is the ordinary
    case and ``None`` means something is genuinely wrong; treating that as stopped
    costs at most one cycle's turn and repairs itself on the next read.
    """
    crew_id = str(crew.get("id") or "")
    if not crew_id:
        return None
    fresh = await asyncio.to_thread(crew_store.read_crew, owner, repo, crew_id, root)
    return fresh if isinstance(fresh, dict) else None


def is_live(crew: dict[str, Any]) -> bool:
    """Whether this crew should be worked at all.

    ``paused_reason`` counts as not-live even though the crew record is enabled: the
    brief tells a paused crew to read the ledger and end the turn immediately, so
    waking one buys a turn whose only outcome is the cost of the turn.
    """
    return bool(
        crew.get("enabled") and not crew.get("retired_at") and not crew.get("paused_reason")
    )
