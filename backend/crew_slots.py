"""The crews' handle on ``ctx.chat_slots``: their slots, their status and their loops.

A crew is one of this app's own dashboard chat slots, opened, driven and stopped
through the App Kit chat slot seam (``ctx.chat_slots``, ``permissions.chatSlots``).
This module is the one place the crew code reaches that seam from, so each read has
one spelling:

* :func:`chat_slots` and :func:`dashboard_state`, the seam and the opaque dashboard
  handle it takes (``_host.dashboard_state``);
* :func:`live_slot` and :func:`status`, a live slot of this app's and its read-only
  status, never a private attribute of the slot;
* the four status fields App Kit level 52 publishes for the model manager and the turn
  bookkeeping, read through :func:`status_field` alone (:data:`STATUS_FIELDS`), so a
  rename on the gateway side is one line here;
* :func:`nudges`, :func:`stop_reasons` and :func:`track`.

Every read answers the cautious value when the seam is absent: no slot, no status, a
slot that reads as busy, no loops. The callers then refuse the operation that needed
it (a missing seam never runs it another way).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from . import _host

logger = logging.getLogger("kirocrew.app.issue-radar")

#: The prefix every crew slot this app opens now carries (``ctx.chat_slots`` keys are
#: ``<app>-<id>``).
SLOT_KEY_PREFIX = f"{_host.APP_NAME}-"
#: The prefix the built-in opened its crews under. A crew born under it keeps it: the
#: seam reaches such a slot only while this app already holds it (the pin row's
#: ``legacySlotKeyPrefixes``), and never creates a new one under it.
LEGACY_SLOT_KEY_PREFIX = "crew-"

#: The status fields this app reads that App Kit level 52 added, by the name the crew
#: code uses -> the name ``ctx.chat_slots.status`` answers it under.
#:
#: * ``model_pick``: the slot's model pick generation (an int, or ``None``);
#: * ``model_pick_by_runtime``: whether that generation was the gateway's own write;
#: * ``model_withheld``: the backend's verdict on the slot's model (``True`` when the
#:   account cannot run it, ``False`` when it can, ``None`` before a session said);
#: * ``retry_queued``: whether the queue holds a retry carrying a turn's consumption
#:   callbacks.
STATUS_FIELDS: dict[str, str] = {
    "model_pick": "model_pick_generation",
    "model_pick_by_runtime": "model_pick_by_runtime",
    "model_withheld": "model_withheld",
    "retry_queued": "retry_queued",
}


def chat_slots() -> Any | None:
    """``ctx.chat_slots``, or ``None`` when the gateway does not offer it to this app."""
    return _host.chat_slots()


def require_chat_slots() -> Any:
    """``ctx.chat_slots``, or :class:`_host.HostCapabilityMissing`."""
    seam = chat_slots()
    if seam is None:
        raise _host.HostCapabilityMissing(
            "this Kiro Crew does not offer ctx.chat_slots to issue-radar "
            "(permissions.chatSlots, App Kit level 53 or later)"
        )
    return seam


def dashboard_state(request: Any | None = None) -> Any | None:
    """The dashboard state handle ``ctx.chat_slots`` takes (``_host.dashboard_state``)."""
    return _host.dashboard_state(request)


def is_crew_slot_key(key: object) -> bool:
    """Whether *key* is spelled as a crew slot key under either prefix.

    The spelling proves nothing about ownership: the seam decides that from the slot's
    stamp. Used where a key must be mapped back to a crew id.
    """
    return bool(crew_id_from_key(key))


def crew_id_from_key(key: object) -> str:
    """The crew id a crew slot key names, or ``""`` (the caller checks the id grammar)."""
    if not isinstance(key, str):
        return ""
    for prefix in (SLOT_KEY_PREFIX, LEGACY_SLOT_KEY_PREFIX):
        if key.startswith(prefix):
            return key[len(prefix) :]
    return ""


def live_slot(state: Any, key: str) -> Any | None:
    """This app's live slot under *key*, or ``None`` (no seam, no slot, not this app's)."""
    seam = chat_slots()
    if seam is None or state is None or not key:
        return None
    try:
        return seam.get(state, key)
    except (ValueError, PermissionError):
        return None
    except Exception:  # noqa: BLE001 - an unreadable registry holds no slot of ours
        logger.debug("issue-radar: could not look up slot %s", key, exc_info=True)
        return None


def own_slots(state: Any) -> list[Any]:
    """Every live slot this app owns (``ctx.chat_slots.slots``); ``[]`` without the seam."""
    seam = chat_slots()
    if seam is None or state is None:
        return []
    try:
        return list(seam.slots(state))
    except Exception:  # noqa: BLE001 - nothing listed is nothing touched
        logger.debug("issue-radar: could not list this app's slots", exc_info=True)
        return []


def status(state: Any, slot_or_key: Any) -> dict[str, Any] | None:
    """The read-only status of this app's live slot (``ctx.chat_slots.status``), or ``None``."""
    seam = chat_slots()
    key = slot_or_key if isinstance(slot_or_key, str) else getattr(slot_or_key, "key", "")
    if seam is None or state is None or not isinstance(key, str) or not key:
        return None
    try:
        found = seam.status(state, key)
    except (ValueError, PermissionError):
        return None
    except Exception:  # noqa: BLE001 - a status that cannot be read is no status
        logger.debug("issue-radar: could not read the status of %s", key, exc_info=True)
        return None
    return found if isinstance(found, dict) else None


def status_field(found: dict[str, Any] | None, name: str) -> Any:
    """One of the :data:`STATUS_FIELDS` out of a status, ``None`` when it is absent."""
    if not isinstance(found, dict):
        return None
    return found.get(STATUS_FIELDS[name])


def model_pick(found: dict[str, Any] | None) -> int | None:
    """The slot's model pick generation, or ``None`` when it carries no integer one."""
    value = status_field(found, "model_pick")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def model_pick_by_runtime(found: dict[str, Any] | None) -> bool:
    """Whether the slot's newest pick generation is the gateway's own write."""
    return status_field(found, "model_pick_by_runtime") is True


def withheld_verdict(found: dict[str, Any] | None) -> bool | None:
    """The backend's verdict on the slot's model: ``True``, ``False`` or ``None``."""
    value = status_field(found, "model_withheld")
    return value if isinstance(value, bool) else None


def retry_queued(found: dict[str, Any] | None) -> bool:
    """Whether the slot's queue holds a retry carrying a turn's consumption callbacks."""
    return status_field(found, "retry_queued") is True


def slot_model(found: dict[str, Any] | None) -> str:
    """The model the slot's next turn runs on, as its status names it (``""`` default)."""
    value = found.get("model") if isinstance(found, dict) else ""
    return value if isinstance(value, str) else ""


def is_running(state: Any, slot: Any) -> bool:
    """Whether a turn runs on *slot*. A slot whose status cannot be read reads as busy."""
    found = status(state, slot)
    if found is None:
        return True
    return found.get("running") is True


def nudges(state: Any) -> Any | None:
    """This app's AutoNudge loops (``ctx.chat_slots.nudges``), or ``None``."""
    seam = chat_slots()
    if seam is None:
        return None
    try:
        return seam.nudges(state)
    except Exception:  # noqa: BLE001 - no view is no loop of ours
        logger.debug("issue-radar: AutoNudge view unavailable", exc_info=True)
        return None


def stop_reasons() -> dict[str, str]:
    """The ``stopped_reason`` spellings AutoNudge writes on a loop it stopped itself."""
    seam = chat_slots()
    reader = getattr(seam, "nudge_stop_reasons", None)
    if not callable(reader):
        return {}
    try:
        reasons = reader()
    except Exception:  # noqa: BLE001 - no spelling known is no stand-down recognised
        logger.debug("issue-radar: AutoNudge stop reasons unavailable", exc_info=True)
        return {}
    return {str(k): str(v) for k, v in reasons.items()} if isinstance(reasons, dict) else {}


#: Tasks held here when the gateway's own tracking is not reachable, so a follow-up
#: task is never garbage collected mid-write.
_held_tasks: set[asyncio.Task[Any]] = set()


def track(state: Any, task: asyncio.Task[Any]) -> None:
    """Hold *task* with the gateway's background work (``ctx.chat_slots.track``)."""
    seam = chat_slots()
    if seam is not None and state is not None:
        try:
            seam.track(state, task)
            return
        except Exception:  # noqa: BLE001 - held here instead
            logger.debug("issue-radar: could not hand a task to the gateway", exc_info=True)
    _held_tasks.add(task)
    task.add_done_callback(_held_tasks.discard)
