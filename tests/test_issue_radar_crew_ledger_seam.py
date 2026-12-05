"""The crew ledger through ``ctx.chat_slots``: the append, the read and the fold.

These pin what the port onto the public crew log seam changed and what it must keep:
a ledger update is one ``app:issue-radar/recorded`` entry signed by this app, written
only into the crew log of the crew's own live slot; a read folds the app's own entries
and the built-in's gateway-written ``radar/recorded`` entries in log order, continues
from its cursor, and refolds from scratch when the read restarts; each refusal code
maps onto the ledger error the routes answer; and a crew that never ran reads as the
empty record without an isolation denial row on every read.

Everything runs on the host's real seam over a real dashboard state
(``crew_slot_helpers.CrewLogSlots``).
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from crew_slot_helpers import plant_legacy, raw_entries, run
from issue_radar_crew_store_helpers import (  # noqa: F401 -- the autouse fixture registers by import
    OWNER,
    REPO,
    L,
    _crew,
    _isolated_crew_log,
    _item,
    _live_crew,
    slots,
)

from backend import crew_store as cs
from backend import crew_store_log


def test_a_new_crew_is_born_under_the_apps_own_key(tmp_path):
    crew = _crew(tmp_path)
    assert crew["slot_key"] == f"issue-radar-{crew['id']}"
    assert cs.crew_slot_key(crew) == crew["slot_key"]
    # A record the built-in wrote without a key keeps the key its crews were born with.
    assert cs.crew_slot_key({"id": crew["id"]}) == f"crew-{crew['id']}"


def test_an_update_is_one_entry_signed_by_the_app_in_its_own_namespace(tmp_path):
    crew, unit = _live_crew(tmp_path)
    item = _item(tmp_path, crew["id"], unit, 7, {"phase": "claimed", "next": "read it"})
    assert item["phase"] == "claimed" and item["next"] == "read it"
    mine = [e for e in raw_entries(unit) if e.type == "app:issue-radar/recorded"]
    assert len(mine) == 1
    assert mine[0].src == "app:issue-radar"
    assert mine[0].data["number"] == 7 and mine[0].data["event_kind"] == "implement"


def test_a_read_continues_from_its_cursor(tmp_path):
    crew, unit = _live_crew(tmp_path)
    _item(tmp_path, crew["id"], unit, 1, {"phase": "claimed"})
    first = L.read_ledger(OWNER, REPO, crew["id"], tmp_path)
    assert [i["number"] for i in first["items"]] == [1]
    cell = crew_store_log._folds[(str(cs.data_home()), crew["slot_key"])]
    cursor = cell.cursor
    _item(tmp_path, crew["id"], unit, 2, {"phase": "claimed"})
    second = L.read_ledger(OWNER, REPO, crew["id"], tmp_path)
    assert sorted(i["number"] for i in second["items"]) == [1, 2]
    assert crew_store_log._folds[(str(cs.data_home()), crew["slot_key"])].cursor is not cursor


def test_a_restarted_read_refolds_from_the_first_entry(tmp_path, monkeypatch):
    crew, unit = _live_crew(tmp_path)
    _item(tmp_path, crew["id"], unit, 1, {"phase": "claimed"})
    L.read_ledger(OWNER, REPO, crew["id"], tmp_path)
    seam = type(slots().sdk)
    real = seam.read_log

    async def _restarting(self, state, key, **kw):
        read = await real(self, state, key, since=None, limit=kw.get("limit", 0), legacy=True)
        return SimpleNamespace(
            entries=read.entries, cursor=read.cursor, restarted=True, complete=True
        )

    monkeypatch.setattr(seam, "read_log", _restarting)
    again = L.read_ledger(OWNER, REPO, crew["id"], tmp_path)
    # Folded once from the first entry, not stacked on the earlier fold.
    assert [i["number"] for i in again["items"]] == [1]
    assert len(again["events"]) == 1


def test_the_builtins_entries_fold_beside_the_apps_own_in_log_order(tmp_path):
    crew, unit = _live_crew(tmp_path)
    base = {"crew_id": crew["id"], "owner": OWNER, "repo": REPO}
    plant_legacy(unit, {**base, "number": 3, "phase": "claimed", "event": "old", "event_kind": "claim"})
    _item(tmp_path, crew["id"], unit, 3, {"phase": "implementing"})
    ledger = L.read_ledger(OWNER, REPO, crew["id"], tmp_path)
    (item,) = ledger["items"]
    assert item["phase"] == "implementing", "the app's later entry folds over the built-in's"
    assert [e["text"] for e in reversed(ledger["events"])] == ["old", "progress"]


def test_a_crew_born_under_the_legacy_prefix_keeps_its_slot_and_its_record(tmp_path):
    """A crew the built-in created runs on ``crew-<id>``: the seam reaches that key only
    for a conversation this app already holds, and the record keeps the key."""
    crew = _crew(tmp_path)
    legacy = f"crew-{crew['id']}"
    record = {**crew, "slot_key": legacy}
    cs.atomic_write(cs.crew_path(OWNER, REPO, crew["id"], tmp_path), json.dumps(record))
    # The seam refuses to mint a new slot under a legacy key.
    with pytest.raises(PermissionError):
        run(slots().sdk.open(slots().state, legacy))
    assert cs.crew_slot_key(cs.read_crew(OWNER, REPO, crew["id"], tmp_path)) == legacy


def test_a_legacy_entry_another_writer_signed_is_not_folded(tmp_path):
    crew, unit = _live_crew(tmp_path)
    base = {"crew_id": crew["id"], "owner": OWNER, "repo": REPO}
    plant_legacy(
        unit,
        {**base, "number": 9, "phase": "claimed", "event": "planted", "event_kind": "claim"},
        src="acp",
    )
    assert L.list_work_items(OWNER, REPO, crew["id"], tmp_path) == []


def test_a_crew_that_never_ran_reads_empty_without_a_denial_row_per_read(tmp_path, monkeypatch):
    crew = _crew(tmp_path)
    denials: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        type(slots().sdk),
        "_audit_denial",
        lambda self, op, key, reason: denials.append((op, key, reason)),
    )
    for _ in range(3):
        assert L.list_work_items(OWNER, REPO, crew["id"], tmp_path) == []
    assert len(denials) <= 1


def test_a_write_to_a_crew_with_no_live_slot_is_crew_log_unavailable(tmp_path):
    crew = _crew(tmp_path)
    with pytest.raises(cs.CrewLedgerUnavailable):
        L.commit_work_progress(OWNER, REPO, crew["id"], 1, {"phase": "claimed"}, "claim", "x", root=tmp_path)


def test_a_write_to_a_slot_with_no_live_session_is_crew_log_unavailable(tmp_path):
    crew, _unit = _live_crew(tmp_path)
    slots().unserve(crew["slot_key"])
    with pytest.raises(cs.CrewLedgerUnavailable):
        L.commit_work_progress(OWNER, REPO, crew["id"], 1, {"phase": "claimed"}, "claim", "x", root=tmp_path)


@pytest.mark.parametrize(
    ("code", "error"),
    [
        ("crew_log_unavailable", cs.CrewLedgerUnavailable),
        ("entry_too_large", cs.CrewLedgerEntryTooLarge),
        ("rate_limited", cs.CrewLedgerNotRecorded),
        ("not_recorded", cs.CrewLedgerNotRecorded),
        ("crew_log_unreadable", cs.CrewLedgerNotRecorded),
    ],
)
def test_each_refusal_code_maps_onto_the_routes_ledger_error(tmp_path, monkeypatch, code, error):
    crew, _unit = _live_crew(tmp_path)

    async def _refuse(self, state, key, action, data):
        exc = RuntimeError(f"refused: {code}")
        exc.code = code
        exc.retry_after = 2.5
        raise exc

    monkeypatch.setattr(type(slots().sdk), "append_log_entry", _refuse)
    with pytest.raises(error) as raised:
        L.commit_work_progress(OWNER, REPO, crew["id"], 1, {"phase": "claimed"}, "claim", "x", root=tmp_path)
    if code == "rate_limited":
        assert raised.value.retry_after == 2.5


def test_an_append_that_did_not_land_is_not_recorded(tmp_path, monkeypatch):
    crew, _unit = _live_crew(tmp_path)

    async def _abandoned(self, state, key, action, data):
        return SimpleNamespace(landed=False, entry=None)

    monkeypatch.setattr(type(slots().sdk), "append_log_entry", _abandoned)
    with pytest.raises(cs.CrewLedgerNotRecorded):
        L.commit_work_progress(OWNER, REPO, crew["id"], 1, {"phase": "claimed"}, "claim", "x", root=tmp_path)


def test_a_write_folds_strictly_and_a_failed_read_refuses_it(tmp_path, monkeypatch):
    crew, _unit = _live_crew(tmp_path)

    async def _unreadable(self, state, key, **kw):
        exc = RuntimeError("damaged")
        exc.code = "crew_log_unreadable"
        raise exc

    monkeypatch.setattr(type(slots().sdk), "read_log", _unreadable)
    with pytest.raises(cs.CrewLedgerNotRecorded):
        L.commit_work_progress(OWNER, REPO, crew["id"], 1, {"phase": "claimed"}, "claim", "x", root=tmp_path)
    # The read path answers the empty record instead.
    assert L.list_work_items(OWNER, REPO, crew["id"], tmp_path) == []


def test_without_the_seam_a_write_is_refused_and_a_read_is_empty(tmp_path, bound_ctx, monkeypatch):
    crew, _unit = _live_crew(tmp_path)
    monkeypatch.setattr(bound_ctx, "chat_slots", None)
    with pytest.raises(cs.CrewLedgerUnavailable):
        L.commit_work_progress(OWNER, REPO, crew["id"], 1, {"phase": "claimed"}, "claim", "x", root=tmp_path)
    assert L.list_work_items(OWNER, REPO, crew["id"], tmp_path) == []


def test_two_writes_for_one_crew_cannot_both_pass_the_one_editor_rule(tmp_path):
    crew, unit = _live_crew(tmp_path)

    async def _both():
        import asyncio

        first = cs.commit_work_progress(
            OWNER, REPO, crew["id"], 1, {"phase": "implementing"}, "implement", "a",
            root=tmp_path, state=slots().state,
        )
        second = cs.commit_work_progress(
            OWNER, REPO, crew["id"], 2, {"phase": "implementing"}, "implement", "b",
            root=tmp_path, state=slots().state,
        )
        return await asyncio.gather(first, second, return_exceptions=True)

    results = run(_both())
    refused = [r for r in results if isinstance(r, cs.CrewStoreError)]
    assert len(refused) == 1 and "already editing" in str(refused[0])
