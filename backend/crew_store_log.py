"""The crew log a crew's ledger is recorded in, through ``ctx.chat_slots``.

A crew's work items, its progress lines and its passes are not files of their own.
Each ``issue_radar_crew_record`` call appends ONE ``app:issue-radar/recorded`` entry
to the crew log of the crew's own chat slot
(``ctx.chat_slots.append_log_entry(state, key, "recorded", data)``), and the whole
ledger is a FOLD of those entries (:mod:`backend.crew_ledger_fold`). One entry
carries the item's delta, the event that explains it and, when the phase is
``skipped``, the skip row, so the three writes a three-file store would make under
three locks are one append that a crash cannot separate.

The read is ``ctx.chat_slots.read_log(state, key, since=cursor, legacy=True)``: the
app's own entries across every unit the slot ran under, in the slot's durable
succession, and, with ``legacy``, the ``radar/recorded`` entries the built-in's writer
(the gateway's own) appended before the move, so a crew upgraded mid-work keeps its
record. This module keeps one fold per crew slot in process memory, continues it from
the read's cursor, and refolds from scratch when the read says ``restarted``.

What else lives here: the ledger's error classes and how the seam's refusal codes map
onto them, and the per-crew write lock a write holds across its fold, its refusals
and its append. Callers reach every name here through :mod:`backend.crew_store`.
"""

from __future__ import annotations

import asyncio
import copy
import weakref
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

from . import crew_ledger_fold as fold
from ._host import APP_NAME, HostCapabilityMissing, data_home
from .crew_slots import live_slot, require_chat_slots
from .crew_store_records import CrewStoreError, crew_slot_key, logger, read_crew
from .crew_vocab import LEGACY_ENTRY_TYPE, RECORD_ACTION

T = TypeVar("T")

#: The entry type the ledger's own appends carry, as the crew log names it.
LEDGER_ENTRY_TYPE = f"app:{APP_NAME}/{RECORD_ACTION}"


class CrewLedgerUnavailable(CrewStoreError):
    """The crew's slot has no crew log to record into.

    No live slot, the crew log switched off, or the slot's session has not run its
    first turn yet. A :class:`CrewStoreError` so the crew routes' conflict mapping
    still answers it, and its own class so the write route can name the condition
    (409 ``crew_log_unavailable``) instead of a generic conflict.
    """


CrewLedgerUnavailable.__module__ = f"{__package__}.crew_store"


class CrewLedgerEntryTooLarge(CrewStoreError):
    """The update does not fit one crew log entry, so it can never land."""


CrewLedgerEntryTooLarge.__module__ = f"{__package__}.crew_store"


class CrewLedgerNotRecorded(CrewStoreError):
    """The update was not recorded: the crew log refused it, or the read it needed failed.

    Nothing was recorded, so the caller is told so (503 ``ledger_not_recorded``)
    rather than handed a record that exists nowhere; the same body may be retried.
    ``retry_after`` is the seconds the seam asked a caller to wait before trying again
    (its per-app append budget), ``0.0`` otherwise.
    """

    def __init__(self, message: str, *, retry_after: float = 0.0) -> None:
        super().__init__(message)
        self.retry_after = retry_after


CrewLedgerNotRecorded.__module__ = f"{__package__}.crew_store"


# ── the seam's refusals ─────────────────────────────────────────────────────

#: The refusal codes ``append_log_entry`` and ``read_log`` raise (``ChatSlotLogError``,
#: a ``RuntimeError`` with a ``code``).
CODE_UNAVAILABLE = "crew_log_unavailable"
CODE_TOO_LARGE = "entry_too_large"
CODE_RATE_LIMITED = "rate_limited"
CODE_NOT_RECORDED = "not_recorded"


def _log_error_code(exc: BaseException) -> str:
    """The seam's refusal code on *exc*, or ``""`` for an exception that carries none."""
    code = getattr(exc, "code", "")
    return code if isinstance(code, str) else ""


def _refusal(exc: BaseException) -> CrewStoreError:
    """The ledger error a refused append maps onto (see the routes' codes).

    ``crew_log_unavailable`` stays itself; ``entry_too_large`` is the entry that can
    never land; ``rate_limited``, ``not_recorded`` and any other code (an unreadable
    log) are an update that was not recorded and may be sent again. A refusal of the
    slot itself (``ChatSlotRefused``, a ``PermissionError``: a slot bound to a
    session or a log that is not its own) is no crew log to record into.
    """
    if isinstance(exc, PermissionError):
        return CrewLedgerUnavailable(
            f"the crew's slot cannot take a crew log entry from this app: {exc}"
        )
    code = _log_error_code(exc)
    if code == CODE_UNAVAILABLE:
        return CrewLedgerUnavailable(str(exc) or "the crew's slot has no crew log yet")
    if code == CODE_TOO_LARGE:
        return CrewLedgerEntryTooLarge(
            "this update does not fit one crew log entry; record fewer or shorter fields"
        )
    if code == CODE_RATE_LIMITED:
        wait = getattr(exc, "retry_after", 0.0)
        return CrewLedgerNotRecorded(
            "this update was not recorded: this app's crew log budget is spent for now; "
            "nothing changed, send it again shortly",
            retry_after=float(wait) if isinstance(wait, (int, float)) else 0.0,
        )
    return CrewLedgerNotRecorded(
        "this update was not recorded: the crew log did not take the append; nothing "
        "changed, the same update may be sent again"
    )


# ── the per-crew write lock ─────────────────────────────────────────────────
#
# Held across a WRITE's fold, refusals, append and answer. The refusals are checked
# against the folded record, so two requests for one crew validating against the same
# fold could both pass the one-editor rule and both append. An ``asyncio.Lock`` per
# event loop: the writes run on the gateway's loop, and a lock made on one loop cannot
# be awaited on another (a test runs each case on its own loop).

_write_locks: weakref.WeakKeyDictionary[Any, dict[tuple[str, str], asyncio.Lock]] = (
    weakref.WeakKeyDictionary()
)


def _loop_lock(table: weakref.WeakKeyDictionary[Any, dict[Any, asyncio.Lock]], key: Any) -> asyncio.Lock:
    locks = table.setdefault(asyncio.get_running_loop(), {})
    lock = locks.get(key)
    if lock is None:
        lock = locks[key] = asyncio.Lock()
    return lock


def _crew_write_lock(crew_id: str) -> asyncio.Lock:
    return _loop_lock(_write_locks, (str(data_home()), crew_id))


# ── the fold, one per crew slot ─────────────────────────────────────────────


@dataclass
class _FoldCell:
    """One slot's fold and the cursor its last read stopped at."""

    state: dict[str, Any] = field(default_factory=fold.start)
    cursor: Any = None


#: (data home, slot key) -> the slot's fold. Process memory: a restart refolds each
#: crew once, from its first entry.
_folds: dict[tuple[str, str], _FoldCell] = {}
#: The lock each fold is advanced under, per event loop (see the write locks above).
_fold_locks: weakref.WeakKeyDictionary[Any, dict[tuple[str, str], asyncio.Lock]] = (
    weakref.WeakKeyDictionary()
)
#: Slot keys a lenient read found no conversation of this app's under while no slot
#: was live: a crew created and not launched yet. Read as the empty record without
#: asking again, so a crew page open does not write an isolation denial row per read;
#: forgotten the moment the slot is live.
_nothing_saved: set[tuple[str, str]] = set()


def forget_folds() -> None:
    """Forget every crew's fold and cursor (a test's isolation, or an uninstall)."""
    _folds.clear()
    _nothing_saved.clear()


def entry_legacy_type(entry: Any) -> str:
    """The full core type a legacy entry carries, ``""`` for the app's own entry.

    The one place the read's legacy field is named (App Kit level 53,
    ``SlotLogEntry.legacy_type``).
    """
    value = getattr(entry, "legacy_type", "")
    return value if isinstance(value, str) else ""


def is_ledger_entry(entry: Any) -> bool:
    """Whether *entry* is a ledger update: the app's ``recorded`` or a legacy ``radar/recorded``."""
    legacy = entry_legacy_type(entry)
    if legacy:
        return legacy == LEGACY_ENTRY_TYPE
    return getattr(entry, "action", "") == RECORD_ACTION


def _step_all(state: dict[str, Any], entries: tuple[Any, ...]) -> None:
    for entry in entries:
        if not is_ledger_entry(entry):
            continue
        data = getattr(entry, "data", None)
        stamp = getattr(entry, "time", 0)
        if isinstance(data, Mapping) and isinstance(stamp, int) and not isinstance(stamp, bool):
            fold.step(state, data, stamp)


async def with_fold(
    state: Any,
    slot_key: str,
    use: Callable[[dict[str, Any]], T],
    *,
    strict: bool,
) -> T:
    """``use(fold state)`` for *slot_key*'s crew, the fold advanced to the log's end first.

    The read continues from the cell's cursor (``ctx.chat_slots.read_log``, paged until
    it is complete) and the entries it returns are stepped in log order, off the event
    loop; a read that says ``restarted`` refolds from the first entry. *use* runs under
    the fold's lock, on the loop, and must not keep the state it is handed: it is the
    live fold.

    *strict* is the write path: a read that cannot be made raises
    :class:`CrewLedgerNotRecorded`, since a write that validated against an empty record
    could admit a second editor. Otherwise (the read path, which runs on every cycle a
    crew wakes and on every crew page) a failed read answers ``use`` of the empty record,
    logged, and the cell is left for the next read to try again.
    """
    home = str(data_home())
    cell_key = (home, slot_key)
    async with _loop_lock(_fold_locks, cell_key):
        try:
            cell = await _advanced(state, slot_key, cell_key, strict=strict)
        except CrewLedgerNotRecorded:
            raise
        except Exception as exc:
            if strict:
                raise CrewLedgerNotRecorded(
                    "the crew's ledger could not be read, so this update was not "
                    "recorded; nothing changed, send it again"
                ) from exc
            logger.warning(
                "crew ledger: could not read crew slot %s's ledger; reading it as empty",
                slot_key,
                exc_info=True,
            )
            return use(fold.start())
        if cell is None:
            return use(fold.start())
        return use(cell.state)


async def _advanced(
    state: Any, slot_key: str, cell_key: tuple[str, str], *, strict: bool
) -> _FoldCell | None:
    """The slot's fold cell, advanced over every entry since its cursor; ``None`` for none."""
    seam = require_chat_slots()
    if state is None:
        raise HostCapabilityMissing("issue-radar has no dashboard state for the crew log")
    live = live_slot(state, slot_key) is not None
    if live:
        _nothing_saved.discard(cell_key)
    elif cell_key in _nothing_saved and not strict:
        return None
    cell = _folds.get(cell_key)
    if cell is None:
        cell = _FoldCell()
    while True:
        try:
            read = await seam.read_log(state, slot_key, since=cell.cursor, legacy=True)
        except PermissionError:
            if not live and not strict:
                # No conversation of this app's under the key and no live slot: a crew
                # created and not launched yet. Its record is empty until it runs.
                _nothing_saved.add(cell_key)
                _folds.pop(cell_key, None)
                return None
            raise
        except ValueError:
            if cell.cursor is None:
                raise
            # A cursor the seam does not accept (made by another build of it): start over.
            cell = _FoldCell()
            continue
        if read.restarted:
            fresh: dict[str, Any] = fold.start()
            await asyncio.to_thread(_step_all, fresh, tuple(read.entries))
            cell.state = fresh
        elif read.entries:
            await asyncio.to_thread(_step_all, cell.state, tuple(read.entries))
        cell.cursor = read.cursor
        _folds[cell_key] = cell
        if read.complete:
            return cell


def ledger_value(fold_state: dict[str, Any]) -> dict[str, Any]:
    """The crew's ledger, rendered (copied) out of *fold_state*."""
    return fold.render(fold_state)


def fold_copy(fold_state: dict[str, Any]) -> dict[str, Any]:
    """A private copy of *fold_state*, for a caller that steps entries the log does not hold."""
    return copy.deepcopy(fold_state)


# ── the append ──────────────────────────────────────────────────────────────


async def append_entry(state: Any, slot_key: str, data: dict[str, Any]) -> Any:
    """Append ONE ledger update to *slot_key*'s crew log; the entry as the log holds it.

    Through ``ctx.chat_slots.append_log_entry``, whose answer is the writer's own
    completion of this one submission: ``landed`` with the entry (its seq and the log's
    own time). Not landed is never a record: the writer refused it or did not start it
    in time, in which case it is abandoned and never lands, so the caller is told it was
    not recorded and may send it again. Every refusal maps onto a ledger error
    (:func:`_refusal`).
    """
    seam = require_chat_slots()
    try:
        result = await seam.append_log_entry(state, slot_key, RECORD_ACTION, data)
    except ValueError as exc:
        raise CrewStoreError(f"this update cannot be recorded: {exc}") from exc
    except (PermissionError, RuntimeError) as exc:
        raise _refusal(exc) from exc
    entry = getattr(result, "entry", None)
    if getattr(result, "landed", False) is not True or entry is None:
        logger.warning("crew ledger: the crew log did not land an update for %s", slot_key)
        raise CrewLedgerNotRecorded(
            "this update was not recorded: the crew log writer did not take it in time; "
            "nothing changed, the same update may be sent again"
        )
    return entry


# ── which slot a crew's ledger lives in ─────────────────────────────────────


def _record_slot_key(owner: str, repo: str, crew_id: str, root: Path | None) -> str:
    crew = read_crew(owner, repo, crew_id, root)
    if not isinstance(crew, dict):
        return crew_slot_key({"id": crew_id})
    return crew_slot_key(crew)


async def ledger_slot_key(
    owner: str, repo: str, crew_id: str, root: Path | None = None, slot_key: str = ""
) -> str:
    """The slot *crew_id*'s ledger is recorded in: *slot_key* when given, else its record's."""
    if slot_key:
        return slot_key
    return await asyncio.to_thread(_record_slot_key, owner, repo, crew_id, root)
