"""A crew's ledger: the folded reads and the appends that record its work.

The work items, events and passes folded from the crew log, the repository's shared
skip index, and the two writes (a work item's progress and a crew-level
checkpoint), each one append under the crew's write lock. Every read and write here
goes through ``ctx.chat_slots`` (:mod:`backend.crew_store_log`), so each is a
coroutine run on the gateway's event loop; the file reads beside them (a crew record,
the answers file, the pre-projection files) run off it. *state* is the dashboard
handle the seam takes, read from the bound context when not given, and *slot_key*
the crew's slot, read from its record when not given. Callers reach every name here
through :mod:`backend.crew_store`.
"""

from __future__ import annotations

import asyncio
import weakref
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .crew_slots import chat_slots, dashboard_state, live_slot
from .crew_store_carry import _carry_legacy_forward, _carry_pending, _legacy_preview
from .crew_store_log import (
    CrewLedgerNotRecorded,
    CrewLedgerUnavailable,
    _crew_write_lock,
    _loop_lock,
    append_entry,
    fold_copy,
    ledger_slot_key,
    ledger_value,
    with_fold,
)
from .crew_store_records import (
    ANSWERABLE_SKIP_SCOPES,
    CREW_LEVEL_EVENT_KIND,
    EDITING_PHASES,
    EVENT_KINDS,
    PHASES,
    TERMINAL_PHASES,
    CrewStoreError,
    _finite_int,
    coerce_skip_scope,
    crew_slot_key,
    list_crews,
)
from .crew_vocab import RADAR_CLEARABLE_FIELDS, RADAR_NUMBER_BOUNDS


def _state(state: Any) -> Any:
    """*state*, or the bound context's dashboard state when not given."""
    return state if state is not None else dashboard_state()


async def read_ledger(
    owner: str,
    repo: str,
    crew_id: str,
    root: Path | None = None,
    *,
    state: Any = None,
    slot_key: str = "",
) -> dict[str, Any]:
    """*crew_id*'s whole ledger: its fold's rendered value.

    ``items`` newest progress first, ``events`` newest first, ``skips`` keyed by
    ``str(number)`` (this crew's own passes), ``phase_lines`` per item, ``counts``.
    The empty record when the crew has no crew log and nothing to carry forward, and
    when its log cannot be read: this is the read path, so one crew's unreadable log
    must not raise into the crew page and the pre-investigate briefing of every crew
    in the repository, which read across crews. The write path folds strictly.

    A crew upgraded from the pre-projection files reads its PENDING carry
    (:func:`_legacy_preview`) until a write consumes it, because the carry can only
    run from a write and the reads that happen first are the ones the crew acts on.
    """
    st = _state(state)
    key = await ledger_slot_key(owner, repo, crew_id, root, slot_key)
    value, seen = await with_fold(
        st, key, lambda fs: (ledger_value(fs), bool(fs["crew_id"])), strict=False
    )
    if seen and not await asyncio.to_thread(_carry_pending, owner, repo, crew_id, root):
        return value
    base = await with_fold(st, key, fold_copy, strict=False)
    preview = await asyncio.to_thread(_legacy_preview, owner, repo, crew_id, root, base)
    return preview or value


async def read_work_item(
    owner: str,
    repo: str,
    crew_id: str,
    number: int,
    root: Path | None = None,
    *,
    state: Any = None,
) -> dict[str, Any] | None:
    number = int(number)
    for record in (await read_ledger(owner, repo, crew_id, root, state=state))["items"]:
        if record.get("number") == number:
            return record
    return None


async def list_work_items(
    owner: str,
    repo: str,
    crew_id: str,
    root: Path | None = None,
    *,
    open_only: bool = False,
    state: Any = None,
    slot_key: str = "",
) -> list[dict[str, Any]]:
    """This crew's work items, newest progress first: the fold's own order."""
    ledger = await read_ledger(owner, repo, crew_id, root, state=state, slot_key=slot_key)
    items = ledger["items"]
    if open_only:
        items = [record for record in items if record.get("phase") not in TERMINAL_PHASES]
    return items


async def open_slot_count(
    owner: str, repo: str, crew_id: str, root: Path | None = None, *, state: Any = None
) -> int:
    """Work items occupying a slot: every unfinished one.

    No exemption, because there is no phase in which the crew is not the
    actor: an item it cannot progress without a human is recorded as a pass and its
    claim released, so anything still open is work this crew owes.
    """
    return len(await list_work_items(owner, repo, crew_id, root, open_only=True, state=state))


def _editing_item(items: Mapping[str, Any], *, exclude: int | None = None) -> int | None:
    """The issue number the folded crew is currently editing, if any."""
    for record in items.values():
        num = record.get("number")
        if record.get("phase") in EDITING_PHASES and num != exclude and isinstance(num, int):
            return num
    return None


async def read_events(
    owner: str,
    repo: str,
    root: Path | None = None,
    *,
    crew_id: str = "",
    limit: int = 200,
    require_phase: bool = False,
    state: Any = None,
) -> list[dict[str, Any]]:
    """Progress lines, newest first: one crew's, or every crew's in the repository.

    Each crew's fold already collapses a duplicated line and drops a malformed one,
    so the union here only merges and orders. ``require_phase`` keeps the lines that
    carry a ``phase``: the ENTRIES into a phase, which is what a dwell reader wants.
    """
    if crew_id:
        sources = [await read_ledger(owner, repo, crew_id, root, state=state)]
    else:
        sources = await _all_ledgers(owner, repo, root, state)
    rows = [line for source in sources for line in source["events"]]
    if require_phase:
        rows = [line for line in rows if line.get("phase")]
    rows.sort(key=lambda line: str(line.get("ts") or ""), reverse=True)
    return rows[: max(0, limit)]


async def read_skips(
    owner: str, repo: str, root: Path | None = None, *, state: Any = None
) -> dict[str, dict[str, Any]]:
    """The repository's shared skip index, keyed by ``str(number)``.

    The one read made ACROSS crews: every crew of the repository, retired ones
    included, contributes the passes its own fold holds, and on each number the
    FIRST decision stands -- the same first-decision-wins rule the index always had.
    Which row is first is decided by :func:`_skip_precedence`: a row recorded while
    another crew's decision already stood carries ``deferred`` and never stands over
    it, so an established decision cannot be replaced by a later pass whatever the
    clocks say; only two passes neither of which saw the other -- recorded inside the
    propagation window below -- fall back to the recorded time, and between two
    concurrent decisions neither was established.

    STALENESS. A pass another crew recorded is visible here once that crew's append
    has answered ``landed``, and each crew's fold is continued from its log on every
    read, so nothing is cached past a write. The rule above still turns on what was
    ESTABLISHED rather than on how long ago something was recorded, so no lag between
    two crews' appends can let a later pass displace a decision that already stood. A
    pass whose unit crew-log retention has already collected is gone from this index;
    that is the same bound every fold of the crew log lives under.

    HUMAN ANSWERS. A pass with a scope in ``ANSWERABLE_SKIP_SCOPES`` (``needs-decision``
    and ``needs-investigation``) stops standing once a human
    answers it -- the gateway's sweep records the answer when
    a person, not a crew, removes the needs-human label
    (:func:`record_human_answer`), into the app's own ``crew-answer-checks.json``,
    never the crew log. The pass itself is never deleted: a row older than the newest
    answer on its number is left out here, and a pass recorded AFTER the answer marks
    the answer superseded, so "still undecided, skipped again" re-indexes the number.
    The row then carries ``answered_at``, the time of that new pass, which is when
    the standing decision was last made.
    """
    ledgers = await _all_ledgers(owner, repo, root, state)
    answers = await asyncio.to_thread(read_answers, owner, repo, root)
    out: dict[str, dict[str, Any]] = {}
    for ledger in ledgers:
        for key, row in ledger["skips"].items():
            standing = out.get(key)
            if standing is None or _skip_precedence(row) < _skip_precedence(standing):
                out[key] = dict(row)
    # Precedence is settled BEFORE the answer applies: an answer hands back the row
    # that stood, so a deferred row that lost to it is never promoted in its place.
    for key, row in list(out.items()):
        answer = answers.get(key)
        if _answered_over(row, answer):
            del out[key]
        elif answer and isinstance(answer.get("pass"), dict) and _hides(row, answer):
            # The standing row predates the answer; the pass recorded after it is the
            # decision that stands now, so the index shows that one.
            fresh = answer["pass"]
            for field in ("crew_id", "reason", "scope", "decided_at"):
                if field in fresh:
                    row[field] = fresh[field]
            row["answered_at"] = str(answer.get("at") or "")
    return out


async def _all_ledgers(
    owner: str, repo: str, root: Path | None, state: Any
) -> list[dict[str, Any]]:
    """Every crew's folded ledger in the repository, retired crews included."""
    crews = await asyncio.to_thread(list_crews, owner, repo, root, include_retired=True)
    out: list[dict[str, Any]] = []
    for crew in crews:
        cid = str(crew.get("id") or "")
        if cid:
            out.append(
                await read_ledger(owner, repo, cid, root, state=state, slot_key=crew_slot_key(crew))
            )
    return out


def _hides(row: Mapping[str, Any], answer: Mapping[str, Any]) -> bool:
    """Whether *answer* came after the pass *row*, on a scope a human can answer."""
    if row.get("scope") not in ANSWERABLE_SKIP_SCOPES:
        return False
    return str(answer.get("at") or "") > str(row.get("decided_at") or "")


def _answered_over(row: Mapping[str, Any], answer: Mapping[str, Any] | None) -> bool:
    """Whether *answer* hands the pass *row* back: an answerable scope, answered later,
    and no pass recorded since (a new pass marks the answer ``superseded_at``)."""
    return answer is not None and not answer.get("superseded_at") and _hides(row, answer)


def read_answers(owner: str, repo: str, root: Path | None = None) -> dict[str, dict[str, Any]]:
    """The newest recorded human answer per number (``crew_answer_store``). Blocking."""
    from . import crew_answer_store

    return crew_answer_store.answers(owner, repo, root)


def _skip_precedence(row: dict[str, Any]) -> tuple[bool, str, str]:
    """Sort key under which the row that STANDS on a number sorts first.

    A ``deferred`` row -- recorded while another crew's decision already stood --
    sorts after every row that is not, so the writer's own observation orders the
    two and a clock stepped backward cannot re-order them. Rows that never saw each
    other order by recorded time, crew id as the tie-break.
    """
    return (
        row.get("deferred") is True,
        str(row.get("decided_at") or ""),
        str(row.get("crew_id") or ""),
    )


async def is_skipped(
    owner: str, repo: str, number: int, root: Path | None = None, *, state: Any = None
) -> bool:
    """Whether any crew in this repo has already passed on *number*."""
    return str(int(number)) in await read_skips(owner, repo, root, state=state)


async def recent_skips(
    owner: str, repo: str, root: Path | None = None, *, limit: int = 20, state: Any = None
) -> list[dict[str, Any]]:
    """The newest *limit* entries, newest first, issue number as the tie-break."""
    rows = sorted(
        (await read_skips(owner, repo, root, state=state)).values(),
        key=lambda r: (str(r.get("decided_at") or ""), int(r.get("number") or 0)),
        reverse=True,
    )
    return rows[: max(0, limit)]


def _require_live_slot(state: Any, slot_key: str) -> None:
    """Refuse a write to a crew whose slot is not live: its crew log has nothing to append to.

    ``ctx.chat_slots.append_log_entry`` appends only to the crew log of a live slot of
    this app's, so the condition is established here, before the fold and the carry,
    where the caller can be told, instead of being discovered as a refusal after them.
    """
    if chat_slots() is None:
        raise CrewLedgerUnavailable(
            "this Kiro Crew does not offer ctx.chat_slots to issue-radar, so there is no "
            "crew log to record into"
        )
    if live_slot(state, slot_key) is None:
        raise CrewLedgerUnavailable(
            "this crew has no live session, so there is no crew log to record into"
        )


def _entry_data(
    owner: str,
    repo: str,
    crew_id: str,
    number: int | None,
    patch: dict[str, Any],
    event_kind: str,
    event_text: str,
    *,
    skip_reason: str | None = None,
    skip_scope: str = "",
    skip_deferred: bool = False,
) -> dict[str, Any]:
    """The ``recorded`` entry for one update: only the fields the call set.

    An omitted field means "unchanged", which is what lets a partial patch be one
    line. An EXPLICIT null means "empty this field" and is carried as a name in
    ``clear``, because a typed field cannot hold a null: the fold empties each named
    field before applying the fields the same update sets. A number that cannot be
    read as a finite int, or that falls outside the range the record tool would have
    accepted, is left out rather than written, so a hand-typed ``pr_number`` of
    ``Infinity`` or ``0`` costs that field and not the whole entry -- and, because an
    omitted field reads as "unchanged", does not erase the number already stored.
    """
    data: dict[str, Any] = {"crew_id": crew_id, "owner": owner, "repo": repo}
    if number is not None:
        data["number"] = int(number)
    cleared = [key for key in RADAR_CLEARABLE_FIELDS if key in patch and patch[key] is None]
    if cleared:
        data["clear"] = cleared
    for key in ("decision", "why", "next", "worktree", "branch", "base_sha", "outcome"):
        if key in patch and isinstance(patch[key], str):
            data[key] = patch[key]
    if "phase" in patch:
        data["phase"] = str(patch["phase"] or "").strip()
    for key in ("pr_number", "claim_comment_id"):
        if key in patch:
            value = _finite_int(patch[key])
            # The MAGNITUDE bound belongs here, not only in the fold. An out-of-range
            # but finite number (a dashboard ``pr_number`` of 0, a comment id past the
            # forge's range) would otherwise be written, and the fold -- which applies
            # RADAR_NUMBER_BOUNDS to the bytes it reads -- drops it, so the update
            # lands and ERASES the association the item already held. Left out here it
            # reads as "unchanged", which is the same answer this entry already gives
            # a number it cannot read as a finite int at all.
            if value is not None:
                low, high = RADAR_NUMBER_BOUNDS[key]
                if not low <= value <= high:
                    value = None
            if value is not None:
                data[key] = value
    if isinstance(patch.get("ci_state"), dict):
        data["ci_state"] = dict(patch["ci_state"])
    if isinstance(patch.get("labels_applied"), list):
        data["labels_applied"] = [x for x in patch["labels_applied"] if isinstance(x, str)]
    tried = patch.get("tried_approach")
    if isinstance(tried, str) and tried.strip():
        data["tried"] = {
            "approach": tried.strip(),
            "rejected_because": str(patch.get("tried_rejected_because") or ""),
        }
    if skip_reason is not None:
        data["skip"] = {"reason": str(skip_reason or ""), "scope": coerce_skip_scope(skip_scope)}
        if skip_deferred:
            # Another crew's decision on this number already stood when this pass was
            # recorded: the token that orders the two without a clock.
            data["skip"]["deferred"] = True
    data["event"] = event_text
    data["event_kind"] = event_kind
    return data


@dataclass(frozen=True)
class _WriteView:
    """What a write validates against, read out of the fold under its lock."""

    #: Whether any ledger entry has folded into this crew's record yet.
    crew_seen: bool
    #: Each held work item's phase and number, by ``str(number)``.
    items: dict[str, dict[str, Any]]
    #: The newest progress line, or ``None``.
    last_event: dict[str, Any] | None


def _write_view(fold_state: dict[str, Any]) -> _WriteView:
    events = fold_state["events"]
    return _WriteView(
        crew_seen=bool(fold_state["crew_id"]),
        items={
            key: {"phase": record["phase"], "number": record["number"]}
            for key, record in fold_state["items"].items()
        },
        last_event=dict(events[-1]) if events else None,
    )


async def _append(
    state: Any,
    slot_key: str,
    data: dict[str, Any],
    view: _WriteView,
    root: Path | None = None,
) -> dict[str, Any]:
    """Append *data* as ONE entry to the crew slot's crew log and answer with the
    record it produces. ``{"item", "event", "skip", "coalesced", "durable"}``.

    ``skip`` is the row the SHARED index answers for the number (the first decision
    across the repository's crews), so a crew re-skipping an issue is told what stands
    rather than what it sent (:func:`_standing_skip`).

    A crew-level line landing on a crew-level line is COALESCED here, before the
    append, by the same rule the fold applies to the bytes: the existing sweep is
    answered and nothing is written, so an idle crew appends once per stretch.

    The answer is the fold advanced over the entry AS THE LOG HOLDS IT: the append
    answers only once the writer appended this very submission (its seq and the log's
    own time), and the fold then reads it back, so the line's id and ``ts`` the crew is
    handed are the ones every later reader sees. ``durable`` is ``True`` on every
    answer: an append that did not land raises :class:`CrewLedgerNotRecorded` instead.
    """
    number = data.get("number")
    last = view.last_event
    if number is None and last is not None and last.get("kind") == CREW_LEVEL_EVENT_KIND:
        return {"item": None, "event": last, "skip": None, "coalesced": True, "durable": True}
    entry = await append_entry(state, slot_key, data)
    try:
        value = await with_fold(state, slot_key, ledger_value, strict=True)
    except CrewStoreError:
        # The entry landed; only the read back failed. Answer from the fold advanced
        # over the entry as the append returned it, which the next read confirms.
        from . import crew_ledger_fold

        base = await with_fold(state, slot_key, fold_copy, strict=False)
        crew_ledger_fold.step(base, data, int(getattr(entry, "time", 0) or 0))
        value = crew_ledger_fold.render(base)
    key = str(number) if number is not None else ""
    item = next((record for record in value["items"] if str(record.get("number")) == key), None)
    skip_row = value["skips"].get(key)
    if skip_row is not None:
        skip_row = await _standing_skip(state, data["owner"], data["repo"], root, key, skip_row)
    return {
        "item": item,
        "event": value["events"][0] if value["events"] else None,
        "skip": skip_row,
        "coalesced": False,
        "durable": True,
    }


async def _standing_skip(
    state: Any, owner: str, repo: str, root: Path | None, key: str, own: dict[str, Any]
) -> dict[str, Any]:
    """The row the shared index answers for *key*, given this crew's own row *own*.

    A crew that passes on a number another crew already decided is told what
    STANDS (the first decision, with the crew that made it), not what it sent, so it
    can see its own reason was not the one kept.
    """
    shared = (await read_skips(owner, repo, root, state=state)).get(key)
    if shared is not None and shared.get("answered_at"):
        # A pass recorded after a human answer replaced the row the fold still keeps:
        # the index answers with that newer pass, so the reply does too.
        return dict(shared)
    rows: list[dict[str, Any]] = [own]
    if shared is not None:
        rows.append(shared)
    standing = min(rows, key=_skip_precedence)
    return dict(standing)


async def record_crew_checkpoint(
    owner: str,
    repo: str,
    crew_id: str,
    event_text: str,
    root: Path | None = None,
    *,
    state: Any = None,
    slot_key: str = "",
) -> dict[str, Any]:
    """Append one crew-level line: a step that belongs to no issue.

    Takes no kind: there is exactly one crew-level kind, and the route already
    refuses anything else on the numberless path. Consecutive sweeps coalesce (see
    :func:`_append`): the first sweep after real work is written and a sweep landing
    on a sweep is answered with the existing line, whose timestamp marks when the
    idle stretch BEGAN.

    The entry lands in the crew log of the crew's own live slot; a crew whose slot is
    not live is refused (:class:`CrewLedgerUnavailable`).
    """
    st = _state(state)
    key = await ledger_slot_key(owner, repo, crew_id, root, slot_key)
    _require_live_slot(st, key)
    async with _crew_write_lock(crew_id):
        view = await _prepare_write(st, owner, repo, crew_id, key, root)
        data = _entry_data(owner, repo, crew_id, None, {}, CREW_LEVEL_EVENT_KIND, event_text)
        return await _append(st, key, data, view, root)


def record_human_answer(
    owner: str,
    repo: str,
    crew_id: str,
    number: int,
    actor: str,
    at: str,
    root: Path | None = None,
) -> dict[str, Any]:
    """Record that a human answered a needs-human pass on *number*.

    Written by the gateway's sweep, never by the record tool, so a crew cannot hand
    an issue back to itself. It goes to the app's own ``crew-answer-checks.json``
    (:mod:`crew_answer_store`), not the crew log. *at* is when the forge says the
    needs-human label was removed, normalised to the crew log's own UTC spelling so
    it compares with a pass's ``decided_at`` as text. *crew_id* is the crew the sweep
    woke for it. The write is synchronous: the answer is on disk on return.
    """
    stamp = normalize_forge_time(at)
    if not stamp:
        raise CrewStoreError(f"unreadable answer time {at!r}")
    who = str(actor or "").strip()
    if not who:
        raise CrewStoreError("an answer needs the forge user who gave it")
    from . import crew_answer_store

    recorded = crew_answer_store.record(
        owner, repo, root, int(number), who[:256], stamp, str(crew_id)
    )
    return {"recorded": recorded}


def normalize_forge_time(value: Any) -> str:
    """A forge ISO-8601 stamp as the fold's ``%Y-%m-%dT%H:%M:%S.%fZ`` UTC text, or ``""``.

    GitHub answers ``...Z``, GitLab ``....123Z`` or ``+00:00``; the pass's
    ``decided_at`` is the fold's own spelling, and the two are compared as strings, so
    every answer time is brought to that one spelling first.
    """
    text = str(value or "").strip()
    if not text:
        return ""
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return ""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


async def _prepare_write(
    state: Any, owner: str, repo: str, crew_id: str, slot_key: str, root: Path | None
) -> _WriteView:
    """The fold a write validates against, with the one-time carry run: the SAME
    sequence for every writer.

    Folded strictly: a read that cannot be made refuses the write, since a write that
    validated against an empty record could admit a second editor. The carry runs
    when NO ledger entry has ever folded into this crew's record (the fold's
    ``crew_id`` is set by the first entry that names the crew, whichever kind it is),
    or when an earlier carry began and did not finish; not when the record merely
    holds no items and no passes, since a crew whose every write was an idle sweep has
    that shape for good. Called under the crew's write lock.
    """
    view = await with_fold(state, slot_key, _write_view, strict=True)
    if view.crew_seen and not await asyncio.to_thread(
        _carry_pending, owner, repo, crew_id, root
    ):
        return view
    folded = await with_fold(state, slot_key, fold_copy, strict=True)
    if await _carry_legacy_forward(state, owner, repo, crew_id, slot_key, root, folded=folded):
        view = await with_fold(state, slot_key, _write_view, strict=True)
    return view


#: One re-skip of an answered number at a time, per event loop: the answer's
#: observation, its supersede mark, the crew-log append and any rollback, so two
#: crews re-skipping the same answer cannot interleave.
_reskip_locks: weakref.WeakKeyDictionary[Any, dict[str, asyncio.Lock]] = (
    weakref.WeakKeyDictionary()
)


async def commit_work_progress(
    owner: str,
    repo: str,
    crew_id: str,
    number: int,
    patch: dict[str, Any],
    event_kind: str,
    event_text: str,
    skip_reason: str | None = None,
    skip_scope: str = "",
    root: Path | None = None,
    *,
    state: Any = None,
    slot_key: str = "",
) -> dict[str, Any]:
    """Record one work-item update: the fields it sets, its progress line and, when
    it records a pass, the skip row, as ONE entry. ``{"item", "event", "skip"}``.

    *skip_reason* is what makes this a pass: ``None`` means "no skip", and any string
    indexes one. The reason is the caller's to choose, but the COUPLING is not: an
    issue cannot be recorded as passed without the same entry carrying the item and
    the line that explain it, and there is no ordering in which a reader can see one
    without the others.

    The store's own refusals happen BEFORE anything is appended, against the crew's
    folded record: an unknown kind or phase, a crew-level kind with a number, and a
    second item entering an editing phase are all :class:`CrewStoreError`, and an
    append-only log cannot take a line back, so nothing is written until they pass.

    On a crew's FIRST write after the upgrade the pre-projection files are carried
    into the log first (:func:`_carry_legacy_forward`), so a crew upgraded mid-work
    finds its open items and the repository keeps its passes.
    """
    number = int(number)
    if event_kind not in EVENT_KINDS:
        raise CrewStoreError(f"unknown event kind {event_kind!r}")
    if event_kind == CREW_LEVEL_EVENT_KIND:
        raise CrewStoreError(f"event kind {event_kind!r} is crew-level and takes no issue number")
    st = _state(state)
    key = await ledger_slot_key(owner, repo, crew_id, root, slot_key)
    _require_live_slot(st, key)
    async with _crew_write_lock(crew_id):
        view = await _prepare_write(st, owner, repo, crew_id, key, root)
        current = view.items.get(str(number))
        if "phase" in patch:
            new_phase = str(patch["phase"] or "").strip()
            if new_phase not in PHASES:
                raise CrewStoreError(f"unknown phase {new_phase!r}")
            prev_phase = current["phase"] if current is not None else "selected"
            if new_phase in EDITING_PHASES and prev_phase not in EDITING_PHASES:
                other = _editing_item(view.items, exclude=number)
                if other is not None:
                    raise CrewStoreError(
                        f"crew {crew_id} is already editing #{other}: finish or "
                        "commit that before entering an editing phase on another issue"
                    )
        args = (st, key, owner, repo, crew_id, number, patch, event_kind, event_text, view, root)
        if skip_reason is None:
            return await _record_entry(*args, None, "")
        async with _loop_lock(_reskip_locks, "reskip"):
            return await _record_entry(*args, skip_reason, skip_scope)


async def _record_entry(
    state: Any,
    slot_key: str,
    owner: str,
    repo: str,
    crew_id: str,
    number: int,
    patch: dict[str, Any],
    event_kind: str,
    event_text: str,
    view: _WriteView,
    root: Path | None,
    skip_reason: str | None,
    skip_scope: str,
) -> dict[str, Any]:
    """Build and append one work-item entry; on a pass, observe and supersede first."""
    from . import crew_answer_store

    deferred = False
    answered_at = ""
    if skip_reason is not None:
        # Observe the shared index BEFORE recording: a pass on a number another
        # crew already decided defers to that decision, and says so in the entry,
        # so the union orders the two by what this writer saw and not by clocks.
        standing = (await read_skips(owner, repo, root, state=state)).get(str(number))
        deferred = standing is not None and str(standing.get("crew_id") or "") != crew_id
        answered_at = await asyncio.to_thread(_answer_over_own_pass, owner, repo, root, number)
    data = _entry_data(
        owner,
        repo,
        crew_id,
        number,
        patch,
        event_kind,
        event_text,
        skip_reason=skip_reason,
        skip_scope=skip_scope,
        skip_deferred=deferred,
    )
    marked = False
    if answered_at:
        # A new pass after the answer: "still undecided, skipped again". Marked
        # BEFORE the append, so a crash between the two can only leave the old
        # pass standing (the issue stays skipped), never hide a pass that landed.
        new_pass = {
            "crew_id": crew_id,
            "reason": str(skip_reason or ""),
            "scope": coerce_skip_scope(skip_scope),
            "decided_at": crew_answer_store.now_stamp(),
        }
        marked = await asyncio.to_thread(
            crew_answer_store.supersede, owner, repo, root, number, answered_at, new_pass
        )
    try:
        return await _append(state, slot_key, data, view, root)
    except (CrewLedgerNotRecorded, CrewLedgerUnavailable, CrewStoreError):
        if marked:
            # The log refused the pass ("nothing changed"): the answer still stands.
            # Only the mark this call set is undone.
            await asyncio.to_thread(
                crew_answer_store.unsupersede, owner, repo, root, number, answered_at
            )
        raise


def _answer_over_own_pass(owner: str, repo: str, root: Path | None, number: int) -> str:
    """The time of the answer on *number* that a pass recorded now comes after, else
    ``""``: the newest answer, unless a pass after it already superseded it. Blocking."""
    answer = read_answers(owner, repo, root).get(str(int(number)))
    if not answer or answer.get("superseded_at"):
        return ""
    return str(answer.get("at") or "")
