"""Issue Radar: the app-owned human-answer store (``crew-answer-checks.json``).

Split out of ``test_issue_radar_crew_runtime_sweep.py`` (file line cap). These read and
write the store directly; the sweep's own answer tests stay beside the sweep.
"""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from crew_slot_helpers import FakeChatSlots, run
from test_issue_radar_crew_runtime_sweep import _KEY, _T0_MS, _AnswerClient, _unlabeled

from backend import crew_runtime as cr
from backend import crew_store as cs
from backend import provider
from backend import store as store_mod

OWNER, REPO = _KEY.owner, _KEY.repo


class TestAnswerStore(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_a_superseding_reason_is_clamped_to_the_fold_bound(self):
        from backend import crew_answer_store as answers
        from backend.crew_vocab import RADAR_TEXT_LIMIT

        at = "2026-01-01T00:00:00.000000Z"
        answers.record(OWNER, REPO, self.root, 7, "alice", at, "c")
        answers.supersede(OWNER, REPO, self.root, 7, at, {"reason": "x" * (RADAR_TEXT_LIMIT * 3)})
        held = answers.answers(OWNER, REPO, self.root)["7"]["pass"]["reason"]
        self.assertEqual(len(held), RADAR_TEXT_LIMIT)

    def test_superseding_marks_only_once_and_says_so(self):
        from backend import crew_answer_store as answers

        at = "2026-01-01T00:00:01.000000Z"
        answers.record(OWNER, REPO, self.root, 1, "a", at, "c")
        self.assertTrue(answers.supersede(OWNER, REPO, self.root, 1, at, {"crew_id": "x"}))
        self.assertFalse(answers.supersede(OWNER, REPO, self.root, 1, at, {"crew_id": "y"}))
        self.assertEqual(answers.answers(OWNER, REPO, self.root)["1"]["pass"]["crew_id"], "x")

    def test_an_unreadable_answer_file_is_never_written_over(self):
        from backend import crew_answer_store as answers

        file = answers.path(OWNER, REPO, self.root)
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("{not json", encoding="utf-8")
        with self.assertRaises(answers.AnswerFileUnreadable):
            cr.write_answer_checks(OWNER, REPO, {"7": {"checked_at": 1.0}}, self.root)
        self.assertEqual(file.read_text(encoding="utf-8"), "{not json")

    def test_an_evicted_answer_is_counted(self):
        from backend import crew_answer_store as answers

        with mock.patch.object(answers, "ANSWERS_LIMIT", 3):
            for n in range(3):
                at = f"2026-01-01T00:00:0{n}.000000Z"
                self.assertTrue(answers.record(OWNER, REPO, self.root, n, "a", at, "c"))
            newest = "2027-01-01T00:00:00.000000Z"
            self.assertTrue(answers.record(OWNER, REPO, self.root, 99999, "b", newest, "c"))
        held = answers.answers(OWNER, REPO, self.root)
        self.assertEqual(sorted(held), ["1", "2", "99999"])  # the oldest went
        self.assertEqual(answers.evicted(OWNER, REPO, self.root), 1)
        # The sweep's check marks share the file and survive an answer being written.
        cr.write_answer_checks(OWNER, REPO, {"7": {"checked_at": 1.0}}, self.root)
        answers.record(OWNER, REPO, self.root, 5, "c", newest, "c")
        self.assertEqual(cr.read_answer_checks(OWNER, REPO, self.root), {"7": {"checked_at": 1.0}})
        self.assertIn("5", answers.answers(OWNER, REPO, self.root))

    def test_superseded_answers_count_toward_the_bound(self):
        """Every row is bounded, superseded ones too: answered-then-re-skipped issues
        cannot grow the file past ANSWERS_LIMIT, and each eviction is counted."""
        from backend import crew_answer_store as answers

        with mock.patch.object(answers, "ANSWERS_LIMIT", 2):
            for n in (1, 2, 3, 4):
                at = f"2026-01-01T00:00:0{n}.000000Z"
                answers.record(OWNER, REPO, self.root, n, "a", at, "c")
                answers.supersede(
                    OWNER, REPO, self.root, n, at, {"crew_id": "b", "scope": "needs-decision"}
                )
        self.assertEqual(sorted(answers.answers(OWNER, REPO, self.root)), ["3", "4"])
        self.assertEqual(answers.evicted(OWNER, REPO, self.root), 2)
        # An evicted row's removal read again stays consumed: it is refused, not re-kept.
        old = "2026-01-01T00:00:01.000000Z"
        self.assertFalse(answers.record(OWNER, REPO, self.root, 1, "a", old, "c"))
        self.assertNotIn("1", answers.answers(OWNER, REPO, self.root))
        # The store has no pruning hook a partial crew-log read could drive.
        self.assertFalse(hasattr(answers, "prune_superseded"))

    def test_a_reskip_to_an_unanswerable_scope_is_pinned_within_the_bound(self):
        """Only this row holds the new scope gate (the fold keeps the original pass),
        so it is never evicted; a new answer past the bound goes instead, counted."""
        from backend import crew_answer_store as answers

        with mock.patch.object(answers, "ANSWERS_LIMIT", 2):
            for n, scope in ((1, "architecture"), (2, "needs-decision")):
                at = f"2026-01-01T00:00:0{n}.000000Z"
                answers.record(OWNER, REPO, self.root, n, "a", at, "c")
                answers.supersede(OWNER, REPO, self.root, n, at, {"scope": scope})
            answers.record(OWNER, REPO, self.root, 3, "a", "2026-01-01T00:00:03.000000Z", "c")
            self.assertEqual(sorted(answers.answers(OWNER, REPO, self.root)), ["1", "3"])
            answers.supersede(
                OWNER, REPO, self.root, 3, "2026-01-01T00:00:03.000000Z", {"scope": "duplicate"}
            )
            # Every row is pinned now: the new answer is evicted as it is written.
            self.assertFalse(
                answers.record(OWNER, REPO, self.root, 4, "a", "2026-01-01T00:00:04.000000Z", "c")
                and "4" in answers.answers(OWNER, REPO, self.root)
            )
        self.assertEqual(sorted(answers.answers(OWNER, REPO, self.root)), ["1", "3"])
        self.assertEqual(
            answers.answers(OWNER, REPO, self.root)["1"]["pass"]["scope"], "architecture"
        )
        self.assertEqual(answers.evicted(OWNER, REPO, self.root), 2)


class _ClockedSlots(FakeChatSlots):
    """The stand-in seam with the crew log's clock pinned to *now*, so a pass's
    ``decided_at`` and a label removal's time order the way the test sets them."""

    def __init__(self, now: list[int]) -> None:
        super().__init__()
        self.now = now

    async def append_log_entry(self, state, key, action, data):
        if key not in self.live:
            return await super().append_log_entry(state, key, action, data)
        return SimpleNamespace(landed=True, entry=self.seed(key, data, at=self.now[0]))


def test_the_old_removal_hides_nothing_once_its_row_is_evicted(tmp_path, bound_ctx, sel_private_root):
    """An evicted superseded answer must not let its old label removal hand the issue
    back while the crew's newer pass is still in the crew log.

    The sweep runs over the stand-in ``ctx.chat_slots`` (its watchdog arms loops and
    starts turns, which need a running gateway); the crew's passes are recorded into
    that seam's crew log through the store's real write path."""
    from backend import crew_answer_store as answers

    root = tmp_path / "radar"
    root.mkdir()
    now = [_T0_MS]
    seam = _ClockedSlots(now)
    bound_ctx.chat_slots = seam
    state = object()  # the dashboard handle: the stand-in seam holds the slots itself
    crew = cs.create_crew(OWNER, REPO, {"name": "Andromeda", "unattended": True}, root)
    cid = crew["id"]
    # Running, so its session holds the brief: no sweep's watchdog wakes it to send one.
    brief = {"role": "user", "content": cr.brief_text() + "\n\n---\n\nnudge"}
    seam.add(crew["slot_key"], messages=[brief])

    def skip(number: int) -> None:
        run(
            cs.commit_work_progress(
                OWNER,
                REPO,
                cid,
                number,
                {"phase": "skipped"},
                "skip",
                "asked which fix to take",
                skip_reason="two valid fixes; a maintainer has to pick",
                skip_scope="needs-decision",
                root=root,
                state=state,
            )
        )

    def sweep(client):
        client.forge_root = root
        with (
            mock.patch.object(provider, "client_for", return_value=client),
            mock.patch.object(cr.provider, "client_for", return_value=client),
            mock.patch.object(cr, "is_app_enabled", return_value=True, create=True),
            mock.patch.object(cr, "wake_crew", new=mock.AsyncMock(return_value=True)) as wake,
        ):
            woken = run(cr.sweep_repo(state, _KEY, root))
        return woken, wake

    try:
        skip(7)
        store_mod.write_issues_cache(
            OWNER, REPO, [{"number": 7, "state": "open", "labels": []}], root=root
        )
        client = _AnswerClient([_unlabeled("alice", _T0_MS + 60_000)])
        now[0] = _T0_MS + 120_000
        woken, _ = sweep(client)
        assert woken == {cid: [cr.SIG_HUMAN_ANSWERED]}

        now[0] = _T0_MS + 180_000
        skip(7)  # still undecided: the answer is superseded
        with mock.patch.object(answers, "ANSWERS_LIMIT", 1):
            answers.record(OWNER, REPO, root, 99, "bob", "2099-01-01T00:00:00.000000Z", "c")
        assert "7" not in answers.answers(OWNER, REPO, root)

        for _ in range(2):
            woken, wake = sweep(client)
            assert woken == {}
            wake.assert_not_awaited()
        skipped = {
            row["number"] for row in run(cs.read_skips(OWNER, REPO, root, state=state)).values()
        }
        assert 7 in skipped
    finally:
        cs.forget_folds()
