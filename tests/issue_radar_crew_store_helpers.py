"""The crew, live-slot and ledger-write helpers the Issue Radar crew store tests share.

``test_issue_radar_crew_store.py`` and its ``_fold_bounds``, ``_progress_lines``,
``_skip_index``, ``_legacy_carry``, ``_write_refusal`` and ``_non_finite`` siblings
import what they use from here by name: ``OWNER`` and ``REPO``, the repository every
test records under; ``_crew`` and ``_live_crew``, a crew record and the crew log unit
its slot serves on, which ``_unit`` creates; ``_record``, ``_item``, ``_sweep`` and
``_pass``, which write one ledger update, a crew-level sweep or a pass the way the write
route does; ``_entries``, the ledger entries a unit holds; ``L``, the store's ledger
coroutines run to completion over this test's dashboard state; and ``_tick``, which
lets the writer's millisecond clock move so two stamps can differ.

The ledger is written and read through the host's real ``ctx.chat_slots`` over a real
dashboard state (:class:`crew_slot_helpers.CrewLogSlots`): each crew's slot is opened
through the seam under the key its record was born with, and serves on a real session
crew log. ``_isolated_crew_log`` is the autouse fixture every one of those files
imports: each test gets its own crew log data home with the crew log on, a fresh
dashboard state, this app's adoption pin row (its legacy ``crew-`` prefix and
``radar/recorded`` entry type), and no writer or fold state carried between tests.
"""

from __future__ import annotations

import time
from typing import Any

import pytest
from crew_slot_helpers import CrewLogSlots, ledger_entries, pin_this_app, run

from backend import crew_store as cs

OWNER, REPO = "kirodotdev", "KiroCrew"  # brand-ok: the repository name

#: This test's slots, set by :func:`_isolated_crew_log`.
SLOTS: CrewLogSlots | None = None


@pytest.fixture(autouse=True)
# nosemgrep: kirocrew.test-autouse-shared-monkeypatch -- pre-existing autouse fixture; no test in the modules that import it calls monkeypatch.undo()
def _isolated_crew_log(tmp_path, monkeypatch):
    """Own crew log data home, crew log on, a fresh dashboard state, no carried state."""
    global SLOTS
    from kiro_crew.apps import chat_slot_crew_log
    from kiro_crew.crew_log import emit as crew_log_emit

    monkeypatch.setenv("KIROCREW_HOME", str(tmp_path / "home"))
    monkeypatch.setenv(crew_log_emit.CREW_LOG_ENV, "1")
    crew_log_emit.reset_caches()
    chat_slot_crew_log.reset_budgets_for_tests()
    cs.forget_folds()
    pin_this_app(tmp_path, monkeypatch)
    SLOTS = CrewLogSlots(tmp_path)
    yield SLOTS
    from kiro_crew.apps import builtin_adoption_pins

    builtin_adoption_pins.load_adoption_pins.cache_clear()
    crew_log_emit.drain_for_shutdown(timeout=2.0)
    crew_log_emit.reset_caches()
    chat_slot_crew_log.reset_budgets_for_tests()
    cs.forget_folds()
    SLOTS = None


def slots() -> CrewLogSlots:
    assert SLOTS is not None, "the _isolated_crew_log fixture is not active"
    return SLOTS


class _SyncLedger:
    """``crew_store``'s ledger coroutines, each run to completion over this test's state.

    ``L.list_work_items(OWNER, REPO, cid, root)`` is
    ``await cs.list_work_items(OWNER, REPO, cid, root, state=<this test's state>)``.
    """

    def __getattr__(self, name: str) -> Any:
        target = getattr(cs, name)

        def _call(*args: Any, **kwargs: Any) -> Any:
            kwargs.setdefault("state", slots().state)
            return run(target(*args, **kwargs))

        return _call


L = _SyncLedger()


def _crew(root, name="Andromeda", **spec):
    return cs.create_crew(OWNER, REPO, {"name": name, **spec}, root)


def _key(crew_or_id: Any, root: Any = None) -> str:
    if isinstance(crew_or_id, dict):
        return cs.crew_slot_key(crew_or_id)
    crew = cs.read_crew(OWNER, REPO, crew_or_id, root) if root is not None else None
    return cs.crew_slot_key(crew or {"id": crew_or_id, "slot_key": cs.new_slot_key(crew_or_id)})


def _unit(crew_id, session_id=None, *, root=None):
    """Serve *crew_id*'s slot on a new crew log unit (opening the slot first); its id."""
    key = _key(crew_id, root)
    if slots().slot(key) is None:
        return slots().open(key, unit=session_id)
    return slots().roll(key, unit=session_id)


def _live_crew(root, name="Andromeda", **spec):
    """A crew and the id of the live unit its slot serves on."""
    crew = _crew(root, name, **spec)
    return crew, slots().open(cs.crew_slot_key(crew))


def _record(root, cid, sid, number, patch, kind="implement", text="progress", **kw):
    """One work-item update, the way the write route records it.

    *sid* is the unit the crew's slot serves on; the append resolves it itself.
    """
    del sid
    return L.commit_work_progress(OWNER, REPO, cid, number, patch, kind, text, root=root, **kw)


def _item(root, cid, sid, number, patch, kind="implement", text="progress"):
    return _record(root, cid, sid, number, patch, kind, text)["item"]


def _sweep(root, cid, sid, text="queue empty"):
    del sid
    return L.record_crew_checkpoint(OWNER, REPO, cid, text, root)


def _entries(session_id):
    """The ledger entries *session_id*'s crew log holds, oldest first."""
    return ledger_entries(session_id)


def _tick():
    """Let the writer's millisecond clock move, so two stamps can differ.

    Without this the stamp assertions are TOOTHLESS: two appends inside one
    millisecond carry an equal stamp whether the code guards it or not, and a "did
    not renew" test would pass with the guard deleted.
    """
    # flake-ok: pre-existing 4 ms sleep that lets the writer's millisecond clock move between two stamps, moved verbatim; tracked for a de-flake pass
    time.sleep(0.004)


# ── the shared skip index ───────────────────────────────────────────────────
#
# A pass is recorded as part of the update that skips the issue: the same entry
# carries the phase, the line and the skip row. The index every crew consults
# before investigating is the fold of those rows across every crew of the
# repository.


def _pass(root, cid, sid, number, reason, scope, **patch):
    return _record(
        root,
        cid,
        sid,
        number,
        {"phase": "skipped", **patch},
        "skip",
        f"passed on #{number}",
        skip_reason=reason,
        skip_scope=scope,
    )
