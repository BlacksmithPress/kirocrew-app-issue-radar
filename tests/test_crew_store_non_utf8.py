"""crew_store's changed readers must degrade to their default on a non-UTF-8 file.

Every read site in this file decodes with an explicit ``path.read_text(encoding=
"utf-8")`` rather than the platform-default codec, so a Windows host does not
silently mis-decode a crew record written with the platform's own default
codec. That explicit codec, without more, makes ``UnicodeDecodeError`` a way to
fail on a file that was written by any process using a different encoding -- a
hand-edited file, or one restored from a backup written by another version,
both explicitly called out in this module's own docstrings as things these
readers must survive.

Every changed reader already treats ``(OSError, json.JSONDecodeError)`` as "this
file is not usable, fall back to the default" rather than a crash; a real
``UnicodeDecodeError`` (a ``ValueError`` subclass, so NOT already covered by
``OSError``) must degrade the same way, not escape as an unhandled exception.
"""

import unittest

import pytest
from issue_radar_crew_store_helpers import (  # noqa: F401 -- the autouse fixture registers by import
    L,
    _isolated_crew_log,
    slots,
)

from backend import crew_store

OWNER = "o"
REPO = "r"
CREW_ID = "c_deadbeef"

# Latin-1 bytes that are not valid UTF-8 on their own (0x80 is a continuation byte
# with no leading byte before it), so ``.decode("utf-8")`` raises deterministically.
_NON_UTF8_BYTES = b'{"claim_ttl_hours": 5, "note": "caf\x80"}'


class TestCrewStoreReadersSurviveNonUtf8Files(unittest.TestCase):
    @pytest.fixture(autouse=True)
    def _per_test_dirs(self, tmp_path):
        """Hand the test pytest's per-test directory for the radar store root.

        The store ``mkdir``s its root on read, so a late reader can re-create a
        self-removed directory after cleanup; pytest owns ``tmp_path``.
        """
        self._tmp_path = tmp_path

    def setUp(self):
        self.tmp = self._tmp_path

    def test_read_settings_degrades_to_default_on_non_utf8(self):
        path = crew_store.settings_path(OWNER, REPO, self.tmp)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(_NON_UTF8_BYTES)

        out = crew_store.read_settings(OWNER, REPO, self.tmp)

        self.assertEqual(out, dict(crew_store.DEFAULT_SETTINGS))

    def test_read_crew_returns_none_on_non_utf8(self):
        path = crew_store.crew_path(OWNER, REPO, CREW_ID, self.tmp)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(_NON_UTF8_BYTES)

        self.assertIsNone(crew_store.read_crew(OWNER, REPO, CREW_ID, self.tmp))

    def test_list_crews_skips_a_non_utf8_record_rather_than_raising(self):
        d = crew_store.crews_dir(OWNER, REPO, self.tmp)
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{CREW_ID}.json").write_bytes(_NON_UTF8_BYTES)

        self.assertEqual(crew_store.list_crews(OWNER, REPO, self.tmp), [])


class TestTheCarrySurvivesNonUtf8PreProjectionFiles(unittest.TestCase):
    """The ledger's own files -- work items and the skip index -- are read only once
    more, by the carry into the crew log on a crew's first write; a non-UTF-8 one is
    never silently dropped there. The write that would have carried it is refused,
    retryably, with the file named: dropping it would discard that row's stored state
    for good once the carry was marked finished, and folding without it could let a
    second item into an editing phase the omitted row still holds. Nothing crashes
    and nothing is lost -- the files stay where they are until they can be read.

    The crew log data home, the crew log switch and the crew's slot come from the
    crew store helpers' autouse fixture (``_isolated_crew_log``): the crew's slot is
    opened through ``ctx.chat_slots`` and serves on a real session crew log."""

    @pytest.fixture(autouse=True)
    def _per_test_dirs(self, tmp_path):
        """Hand the test pytest's per-test directory for the radar store root.

        The store ``mkdir``s its root on read, so a late reader can re-create a
        self-removed directory after cleanup; pytest owns ``tmp_path``.
        """
        self._tmp_path = tmp_path

    def setUp(self):
        self.tmp = self._tmp_path / "radar-root"
        self.tmp.mkdir()

    def _crew_with_a_log(self) -> tuple[str, str]:
        crew = crew_store.create_crew(OWNER, REPO, {"name": "Andromeda"}, self.tmp)
        return crew["id"], slots().open(crew["slot_key"])

    def test_a_non_utf8_work_item_file_refuses_the_write(self):
        cid, sid = self._crew_with_a_log()
        path = crew_store.work_item_path(OWNER, REPO, cid, 1, self.tmp)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(_NON_UTF8_BYTES)

        # A file the reader cannot decode is a row that could not be carried, so the
        # write is refused rather than folding a record that is missing it.
        with self.assertRaises(crew_store.CrewLedgerNotRecorded) as caught:
            L.commit_work_progress(
                OWNER, REPO, cid, 7, {"phase": "claimed"}, "claim", "took #7", root=self.tmp
            )
        self.assertIn("1.json", str(caught.exception))
        self.assertIsNone(L.read_work_item(OWNER, REPO, cid, 1, self.tmp))
        self.assertEqual(L.list_work_items(OWNER, REPO, cid, self.tmp), [])

        # Moved aside, the same update goes through.
        path.unlink()
        out = L.commit_work_progress(
            OWNER, REPO, cid, 7, {"phase": "claimed"}, "claim", "took #7", root=self.tmp
        )
        self.assertEqual(out["item"]["phase"], "claimed")
        self.assertEqual(
            [i["number"] for i in L.list_work_items(OWNER, REPO, cid, self.tmp)], [7]
        )

    def test_a_non_utf8_skip_index_refuses_the_write(self):
        cid, sid = self._crew_with_a_log()
        path = crew_store.skips_path(OWNER, REPO, self.tmp)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(_NON_UTF8_BYTES)

        with self.assertRaises(crew_store.CrewLedgerNotRecorded):
            L.commit_work_progress(
                OWNER, REPO, cid, 7, {"phase": "claimed"}, "claim", "took #7", root=self.tmp
            )

        self.assertEqual(L.read_skips(OWNER, REPO, self.tmp), {})
