"""``GET /crew`` says when its work-log window left older ledger lines out.

The crew page reads the newest ``_DEFAULT_EVENTS`` lines and the route widens to
``_MAX_EVENTS`` on ``?limit=``; ``has_more`` is what tells the page there is
something older to ask for, the way a chat slot read answers ``has_more`` for the
app chat embed's "Load earlier messages".
"""

from issue_radar_crew_routes_helpers import OWNER, REPO, _CrewRouteCase, _payload, _tick


ROUNDS = 4


class TestCrewWorkLogHasMore(_CrewRouteCase):
    def _seed(self, crew_id: str) -> int:
        """The claim plus ``ROUNDS`` CI rounds; returns how many lines that wrote."""
        self.work(crew_id, 7, "implementing")
        for i in range(ROUNDS):
            _tick()
            self.progress(crew_id, 7, kind="ci", text=f"round {i}")
        return ROUNDS + 1

    async def _page(self, crew_id: str, limit: int) -> dict:
        res = await self.call(
            "GET", "/crew", query={"owner": OWNER, "repo": REPO, "id": crew_id, "limit": str(limit)}
        )
        self.assertEqual(res.status, 200)
        return _payload(res)

    async def test_a_window_that_left_lines_out_says_so(self):
        crew = self.crew("Andromeda")
        total = self._seed(crew["id"])
        limit = total - 2
        page = await self._page(crew["id"], limit)
        newest = [f"round {i}" for i in reversed(range(ROUNDS))][:limit]
        self.assertEqual([e["text"] for e in page["events"]], newest)
        self.assertIs(page["has_more"], True)

    async def test_a_window_that_holds_the_whole_log_says_nothing_more(self):
        crew = self.crew("Andromeda")
        total = self._seed(crew["id"])
        page = await self._page(crew["id"], total)
        self.assertEqual(len(page["events"]), total)
        self.assertIs(page["has_more"], False)
