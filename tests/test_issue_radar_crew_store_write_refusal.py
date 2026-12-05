"""A crew's write is refused rather than validated against a record it cannot prove.

This file pins the writes that refuse, and the reads that answer empty, when the record
may be short: two editors serialize on the crew's lock; a unit listing that fails
refuses the write and empties the read, while a unit directory with nothing in it yet
does not refuse; and a log that cannot be read answers empty to every read and refuses
every write, and loses nothing. The entry one write appends and the answer it returns
live in ``test_issue_radar_crew_store.py``; the seam's own refusal codes in
``test_issue_radar_crew_ledger_seam.py``.
"""

import asyncio

import pytest
from crew_slot_helpers import run
from issue_radar_crew_store_helpers import (  # noqa: F401 -- the autouse fixture registers by import
    OWNER,
    REPO,
    L,
    _entries,
    _isolated_crew_log,
    _item,
    _live_crew,
    _pass,
    _record,
    slots,
)

from backend import crew_store as cs
from kiro_crew.crew_log.schema import KIND_SESSION


def test_a_crews_writes_are_serialized_so_two_editors_cannot_both_pass(tmp_path, monkeypatch):
    """The one-editor refusal is checked against the folded record, so two requests
    validating against the same fold could both pass and both append. Every write
    holds the crew's lock from fold to answer; the second request folds AFTER the
    first landed and is refused."""
    crew, sid = _live_crew(tmp_path)
    cid = crew["id"]
    seam = type(slots().sdk)
    real_append = seam.append_log_entry
    held: dict[str, asyncio.Event] = {}

    async def slow_append(self, state, key, action, data):
        # Hold the FIRST write inside its critical section, after its fold and its
        # refusals and before its append lands.
        if "first" not in held:
            held["first"] = asyncio.Event()
            held["entered"].set()
            await held["first"].wait()
        return await real_append(self, state, key, action, data)

    monkeypatch.setattr(seam, "append_log_entry", slow_append)

    async def both():
        held["entered"] = asyncio.Event()

        def write(number):
            return cs.commit_work_progress(
                OWNER, REPO, cid, number, {"phase": "implementing"}, "implement", "progress",
                root=tmp_path, state=slots().state,
            )

        first = asyncio.ensure_future(write(2251))
        await asyncio.wait_for(held["entered"].wait(), 10)
        # The second write starts while the first is inside its critical section.
        # Without the lock it folds the same editor-less record, passes the one-editor
        # check and appends: two editing items. With the lock it waits.
        second = asyncio.ensure_future(write(2264))
        for _ in range(20):
            await asyncio.sleep(0)
        assert not second.done(), "the second write did not wait for the crew's lock"
        assert cs._crew_write_lock(cid) is cs._crew_write_lock(cid)
        held["first"].set()
        return await asyncio.gather(first, second, return_exceptions=True)

    landed, refused = run(both())
    assert isinstance(landed, dict) and landed["item"]["phase"] == "implementing"
    assert isinstance(refused, cs.CrewStoreError) and "already editing" in str(refused)
    assert [i["number"] for i in L.list_work_items(OWNER, REPO, cid, tmp_path)] == [2251]
    assert len(_entries(sid)) == 1


def test_a_unit_listing_that_fails_refuses_the_write_and_empties_the_read(tmp_path, monkeypatch):
    """The slot's units are listed strictly by the seam, which refuses a short or failed
    listing (``crew_log_unreadable``). A READ answers the empty record then: it runs on
    every cycle, and an empty record says nothing false about what could be read. A
    WRITE is refused: folded over an empty record, the one-editor rule would admit a
    second editor."""
    from kiro_crew import session_ledger

    crew, sid = _live_crew(tmp_path)
    cid = crew["id"]
    _record(tmp_path, cid, sid, 7, {"phase": "implementing"}, "implement", "on #7")

    def listing_fails(*a, **kw):
        raise OSError("the store could not be scanned")

    monkeypatch.setattr(session_ledger, "crew_log_units", listing_fails)
    cs.forget_folds()
    assert L.list_work_items(OWNER, REPO, cid, tmp_path) == [], "a read answers the empty record"
    with pytest.raises(cs.CrewLedgerNotRecorded):
        # Issue 8 entering an editing phase would be a SECOND editor beside 7.
        _record(tmp_path, cid, sid, 8, {"phase": "implementing"}, "implement", "on #8")
    assert len(_entries(sid)) == 1, "the refused write appended nothing"


def test_a_unit_directory_with_nothing_in_it_yet_does_not_refuse_the_write(tmp_path):
    """The control, and the reason the refusal is not simply "any unprovable child":
    ``create`` makes the directory and publishes the header as a second step, so a
    scan landing in that window sees a child with no content. It holds no entries, so
    leaving it out loses nothing, and refusing on it would make every crew write
    fail whenever any session anywhere happened to be starting its log."""
    from kiro_crew.crew_log import store as crew_log_store

    crew, sid = _live_crew(tmp_path)
    cid = crew["id"]
    root = crew_log_store._checked_crew_log_root(KIND_SESSION)
    (root / "acp-mid-create").mkdir()
    crew_log_store._slot_index = None
    cs.forget_folds()

    item = _item(tmp_path, cid, sid, 11, {"phase": "implementing"})
    assert item["phase"] == "implementing", "the write went through"


def test_a_crew_whose_log_cannot_be_read_reads_as_empty_and_not_as_a_crash(tmp_path, monkeypatch):
    """The repository's skip memory and its briefing read ACROSS crews, so one crew's
    damaged log must not raise into them: the pre-projection reader answered empty on
    an index it could not parse, and this keeps that contract. The write path is the
    other half: it folds strictly, because a write validated against an empty record
    could admit a second editor."""
    crew, sid = _live_crew(tmp_path)
    cid = crew["id"]
    _record(tmp_path, cid, sid, 7, {"phase": "claimed"}, "claim", "took #7")
    _pass(tmp_path, cid, sid, 41, "already fixed on main", "already-fixed")
    assert L.is_skipped(OWNER, REPO, 41, tmp_path), "the control: the pass is readable"

    seam = type(slots().sdk)
    real_read = seam.read_log

    async def raising(self, state, key, **kw):
        error = RuntimeError("the slot's crew log could not be read")
        error.code = "crew_log_unreadable"
        raise error

    cs.forget_folds()
    monkeypatch.setattr(seam, "read_log", raising)

    assert L.read_ledger(OWNER, REPO, cid, tmp_path)["items"] == [], "reads as the empty record"
    assert L.read_skips(OWNER, REPO, tmp_path) == {}, "the repository's read still answers"
    assert L.is_skipped(OWNER, REPO, 41, tmp_path) is False
    # The write half: it folds strictly, so a fold it cannot make refuses the write
    # rather than validating this update against an empty record.
    with pytest.raises(cs.CrewLedgerNotRecorded):
        _record(tmp_path, cid, sid, 9, {"phase": "claimed"}, "claim", "took #9")

    monkeypatch.setattr(seam, "read_log", real_read)
    cs.forget_folds()
    assert L.is_skipped(OWNER, REPO, 41, tmp_path), "nothing was lost while it read as empty"


def test_a_refused_write_changed_nothing_and_the_same_body_lands_when_sent_again(
    tmp_path, monkeypatch
):
    """``ledger_not_recorded`` says "nothing changed, send it again": the refused append
    left no entry behind, and the resend is the one update the fold applies."""
    from kiro_crew.crew_log import emit as crew_log_emit

    crew, sid = _live_crew(tmp_path)
    cid = crew["id"]
    with monkeypatch.context() as refused:
        refused.setattr(crew_log_emit, "on_app_recorded", lambda *_a, **_k: (None, True))
        with pytest.raises(cs.CrewLedgerNotRecorded):
            _record(tmp_path, cid, sid, 7, {"phase": "claimed", "next": "x"}, "claim", "took #7")
    assert _entries(sid) == []
    res = _record(tmp_path, cid, sid, 7, {"phase": "claimed", "next": "x"}, "claim", "took #7")
    assert res["durable"] is True and res["item"]["next"] == "x"
    assert len(_entries(sid)) == 1
