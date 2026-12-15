"""Tests for the crew runtime — session, brief injection, nudge, watcher sweep.

Nothing here spawns a real session or touches the network: the dashboard state is a
fake that records what was asked of it, ``ctx.chat_slots`` is a stand-in that answers
as the host's seam does for the operations that need a running gateway
(``issue_radar_crew_runtime_helpers._RuntimeSeam``), the provider client is patched,
and every store read/write is scoped to ``tmp_path``.

A crew runs unwatched, so the weight is on SILENT failures: a compaction summary that only
quotes the sentinel must not pass the brief's length guard.

This module covers brief injection, nudge composition, provider vocabulary and
scoping, session launch and a pause racing the wake. Trust and revocation are in
``test_issue_radar_crew_runtime_trust.py``; dispatch, triage, unblock signals and the sweep
in ``test_issue_radar_crew_runtime_sweep.py``; shared fakes in
``issue_radar_crew_runtime_helpers.py``.
"""

import ast
import asyncio
import contextlib
import inspect
import itertools
import re
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from crew_slot_helpers import HOST_NUDGE_MESSAGE_MAX
from off_loop_helpers import off_loop
from issue_radar_crew_runtime_helpers import (  # noqa: F401 -- the autouse fixtures register by import
    OWNER,
    REPO,
    _app_is_on,
    _compose,
    _crew,
    _effectively_trusted,
    _FakeLoop,
    _FakeNudge,
    _FakeSlot,
    _FakeState,
    _item,
    _nudges,
    _pass,
    _private_sel_root_per_test,
    _runtime_modules,
    _runtime_seam,
    _seam,
    _skips,
    _snapshot,
)

from backend import crew_runtime as cr
from backend import crew_store as cs
from backend import provider
from backend import store as store_mod
from kiro_crew.safety_override import reset_singleton, safety_override


# ── brief injection ─────────────────────────────────────────────────────────


class _TmpPathCase:
    @pytest.fixture(autouse=True)
    def _per_test_dirs(self, tmp_path):
        """Hand ``setUp`` pytest's per-test directory for the radar store root.

        Background writers (the crew-log writer, the store's ``mkdir`` on read) can
        re-create a self-removed directory after cleanup; pytest owns ``tmp_path``.
        """
        self._tmp_path = tmp_path


class TestBriefInjection(unittest.TestCase):
    def test_brief_carries_the_sentinel(self):
        self.assertTrue(cr.brief_text().startswith(cr.BRIEF_SENTINEL))

    def test_injects_when_sentinel_absent(self):
        slot = _FakeSlot()
        slot.append("nudge", "[crew turn] Andromeda · o/r — advance one item")
        self.assertFalse(cr.brief_is_present(slot.messages))

    def test_does_not_inject_when_brief_present(self):
        slot = _FakeSlot()
        slot.append("user", cr.brief_text() + "\n\n---\n\nnudge body")
        self.assertTrue(cr.brief_is_present(slot.messages))

    def test_injects_when_only_a_short_quote_of_the_sentinel_is_present(self):
        """THE length guard.

        A compaction summary quotes the marker it saw. It contains the sentinel and
        it is far shorter than the brief, so it must NOT count as a hit — otherwise
        the crew keeps running on a summary of its own instructions.
        """
        slot = _FakeSlot()
        slot.append(
            "assistant",
            "Summary of earlier turns: the session opened with "
            f"{cr.BRIEF_SENTINEL} and a work list, then claimed #2201.",
        )
        self.assertFalse(cr.brief_is_present(slot.messages))

    def test_a_padded_summary_still_needs_the_sentinel(self):
        """The guard is length AND sentinel, not length alone."""
        slot = _FakeSlot()
        slot.append("assistant", "x" * (len(cr.brief_text()) + 500))
        self.assertFalse(cr.brief_is_present(slot.messages))

    def test_the_brief_says_publish_and_move_on_instead_of_waiting(self):
        """The brief is the only place the crew learns what to do with a decision.

        Comment without release still holds the claim; release without comment leaves a
        label nobody can act on. Coming back to poll is holding the issue too.
        """
        brief = cr.brief_text()
        for phrase in (
            "never hold an issue waiting",
            "Release your claim",
            "needs-decision",
            "needs-investigation",
            "do not come back to poll for a reply",
            "what decision you believe",
        ):
            self.assertIn(phrase, brief)

    def test_the_brief_carries_no_escalation_concept(self):
        crew_words = ("escalat", "hand back", "hand-back", "handback", "crew: needs decision")
        lowered = cr.brief_text().lower()
        for word in crew_words:
            self.assertNotIn(word, lowered)

    def test_turn_prompt_carries_the_brief_only_on_a_miss(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            crew = _crew(root)
            slot = _FakeSlot()
            first = _compose(slot, OWNER, REPO, crew, root)
            self.assertIn(cr.BRIEF_SENTINEL, first)
            # The carrying message is brief + nudge, so it satisfies its own guard.
            slot.append("user", first)
            second = _compose(slot, OWNER, REPO, crew, root)
            self.assertNotIn(cr.BRIEF_SENTINEL, second)
            self.assertIn("[crew turn]", second)

    def test_extra_prompt_follows_the_brief_on_every_turn(self):
        """The operator's Additional prompt is sent after the brief, never instead."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            extra = "Ask the requester when an issue needs a product decision."
            crew = _crew(root, extra_prompt=extra)
            slot = _FakeSlot()
            first = _compose(slot, OWNER, REPO, crew, root)
            self.assertTrue(first.startswith(cr.BRIEF_SENTINEL))
            self.assertIn(extra, first)
            self.assertLess(first.index(cr.BRIEF_SENTINEL), first.index(extra))
            self.assertLess(first.index(extra), first.index("[crew turn]"))
            # The carrying message still satisfies the brief's own presence guard.
            slot.append("user", first)
            self.assertTrue(cr.brief_is_present(slot.messages))
            # A later turn has no brief but still carries the extra prompt.
            second = _compose(slot, OWNER, REPO, crew, root)
            self.assertNotIn(cr.BRIEF_SENTINEL, second)
            self.assertIn(extra, second)
            self.assertLess(second.index(extra), second.index("[crew turn]"))

    def test_blank_extra_prompt_adds_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plain = _crew(root, name="Andromeda")
            blank = _crew(root, name="Bode", extra_prompt="  \n\t ")
            for crew in (plain, blank):
                slot = _FakeSlot()
                prompt = _compose(slot, OWNER, REPO, crew, root)
                self.assertNotIn("Additional instructions", prompt)
                nudge = cr.compose_nudge(_snapshot(OWNER, REPO, crew, root))
                self.assertEqual(prompt, cr.brief_text() + "\n\n---\n\n" + nudge)


# ── nudge composition ───────────────────────────────────────────────────────


class TestNudge(_TmpPathCase, unittest.TestCase):
    def setUp(self):
        self.root = self._tmp_path / "radar-root"
        self.root.mkdir()

    def test_nudge_carries_the_volatile_fields(self):
        crew = _crew(self.root, labels=["bug", "area:cli"], max_open=3)
        cid = crew["id"]
        _item(self.root, cid, 2201, phase="implementing", next="add the Windows branch")
        _item(self.root, cid, 2244, phase="awaiting-ci", next="round 3")
        nudge = cr.compose_nudge(_snapshot(OWNER, REPO, crew, self.root))

        self.assertIn("Andromeda", nudge)
        self.assertIn(f"{OWNER}/{REPO}", nudge)
        self.assertIn(cid, nudge)                       # crew id, not just the name
        self.assertIn("bug, area:cli", nudge)           # label scope
        self.assertIn("Open 2/3", nudge)
        self.assertIn("#2201 implementing", nudge)
        self.assertIn("add the Windows branch", nudge)  # the `next` of every open item
        self.assertIn("#2244 awaiting-ci", nudge)
        self.assertIn("round 3", nudge)
        for label in cr.writable_labels(cs.read_settings(OWNER, REPO, self.root)):
            self.assertIn(label, nudge)

    def test_the_nudge_names_exactly_the_writable_labels_and_no_others(self):
        """The `Writable labels:` line is the crew's whole authority on labels.

        An EQUALITY, not membership: one label too few blocks a hand-off to a human, one
        too many invents a label on someone else's repository.
        """
        crew = _crew(self.root)
        nudge = cr.compose_nudge(_snapshot(OWNER, REPO, crew, self.root))
        line = next(ln for ln in nudge.splitlines() if ln.startswith("Writable labels:"))
        named = re.findall(r"`([^`]+)`", line)
        resolved = list(cr.writable_labels(cs.read_settings(OWNER, REPO, self.root)))
        self.assertEqual(named, resolved)
        self.assertEqual(named, ["crew: in progress", "crew: needs human"])
        # The two labels escalation owned are gone, and neither may be written now.
        for retired in ("crew: needs decision", "crew: awaiting reply"):
            self.assertNotIn(retired, nudge)

    def test_a_renamed_needs_human_label_reaches_the_nudge(self):
        """The label is a repo setting, so a rename has to reach the crew.

        A constant would keep telling every crew in every install to write
        `crew: needs human`, which on this repo is a label nobody is watching — the
        crew would believe it had handed the issue over and nothing would have.
        """
        cs.write_settings(OWNER, REPO, {"needs_human_label": "triage: human"}, self.root)
        crew = _crew(self.root)
        nudge = cr.compose_nudge(_snapshot(OWNER, REPO, crew, self.root))
        line = next(ln for ln in nudge.splitlines() if ln.startswith("Writable labels:"))
        self.assertEqual(re.findall(r"`([^`]+)`", line), ["crew: in progress", "triage: human"])
        # The Never block travels on every turn and must agree with that line.
        self.assertIn("other than `crew: in progress`, `triage: human`", nudge)
        self.assertNotIn("crew: needs human", nudge)

    def test_the_nudge_never_mentions_escalation(self):
        """A crew must not be told a concept the protocol does not have.

        The nudge is re-sent every turn and is the most recent instruction in the
        window, so a stale counter here outranks the brief: a crew reading
        `escalated 0/3` would look for the mechanism, not find it, and improvise.
        """
        crew = _crew(self.root, labels=["bug"])
        _item(self.root, crew["id"], 2201, phase="awaiting-reply", next="asked for a repro")
        nudge = cr.compose_nudge(_snapshot(OWNER, REPO, crew, self.root))
        lowered = nudge.lower()
        for word in ("escalat", "needs decision", "hand back", "handback"):
            self.assertNotIn(word, lowered)

    def test_an_empty_label_scope_means_every_open_issue(self):
        """A crew is created with no labels by default and none are required.

        Read as "pick up nothing", a default crew idles forever with no error. The
        backend does not filter on this list, so this wording IS the contract.
        """
        crew = _crew(self.root, labels=[])
        nudge = cr.compose_nudge(_snapshot(OWNER, REPO, crew, self.root))
        self.assertIn("every open issue", nudge)
        self.assertNotIn("pick up nothing", nudge)

    def test_nudge_carries_the_never_block(self):
        crew = _crew(self.root)
        settings = cs.read_settings(OWNER, REPO, self.root)
        nudge = cr.compose_nudge(_snapshot(OWNER, REPO, crew, self.root))
        self.assertIn(cr.never_block(cr.writable_labels(settings)), nudge)
        for fragment in (
            "CI or gate configuration",
            "Never write any label other than",
            "Never push to main",
            "two worktrees",
            "without writing the ledger",
            "absolute path",
            "exit code",
        ):
            self.assertIn(fragment, nudge)
        # The prefix rule it replaces cannot express a configurable label, and would
        # read as permission for any `crew:`-prefixed label this protocol dropped.
        self.assertNotIn("outside the `crew:` prefix", nudge)

    def test_never_block_is_compressed(self):
        # It rides on EVERY turn, so its size is a running cost. The ceiling is a
        # bloat alarm rather than a budget: the labels it names are configurable, so
        # a few of these words belong to whatever this repository called them. Every
        # merge rule is measured, because each forge and setting renders a different one.
        for kwargs in ({}, {"arm_auto_merge": True}, {"forge": provider.GITLAB}):
            with self.subTest(**kwargs):
                self.assertLess(len(cr.never_block(**kwargs).split()), 140)

    def test_writable_labels_falls_back_rather_than_naming_an_empty_label(self):
        """A blank or missing setting must not render as an empty backtick pair.

        `` `` in the nudge reads as "you may write a label with no name", which is
        the one wrong answer worse than either real one.
        """
        self.assertEqual(cr.writable_labels({"needs_human_label": "   "}), cr.writable_labels())
        self.assertEqual(cr.writable_labels(None)[0], cr.CLAIM_LABEL)
        for label in cr.writable_labels({}):
            self.assertTrue(label.strip())

    def test_item_without_a_next_says_so(self):
        crew = _crew(self.root)
        _item(self.root, crew["id"], 7, phase="claimed")
        nudge = cr.compose_nudge(_snapshot(OWNER, REPO, crew, self.root))
        self.assertIn("no next step recorded", nudge)


# ── provider vocabulary in the prompt ───────────────────────────────────────


class TestProviderVocabulary(_TmpPathCase, unittest.TestCase):
    """The nudge and the Never block must speak the repo's forge, not GitHub's.

    ``#12`` and ``!12`` are DIFFERENT items on GitLab and Azure DevOps, and "Never merge
    a PR" in the wrong forge's words reads as being about something else.
    """

    def setUp(self):
        self.root = self._tmp_path / "radar-root"
        self.root.mkdir()

    def _nudge(self, provider_name: str) -> str:
        key = provider.key_from_parts(OWNER, REPO, provider_name, "gitlab.example")
        # Crew names are unique per repo, and these fixtures share one root.
        crew = _crew(self.root, name=f"Andromeda-{provider_name}-{len(self.root.name)}", labels=[])
        _item(self.root, crew["id"], 2201, phase="awaiting-ci", pr_number=88, next="round 3")
        return cr.compose_nudge(_snapshot(OWNER, REPO, crew, self.root, key))

    def test_github_rendering_is_unchanged(self):
        nudge = self._nudge("github")
        self.assertIn("(PR #88)", nudge)
        self.assertIn("merge a PR yourself", nudge)
        self.assertIn("every open issue", nudge)

    def test_gitlab_says_merge_request_with_its_own_sigil(self):
        nudge = self._nudge("gitlab")
        self.assertIn("(MR !88)", nudge)
        self.assertIn("merge a MR yourself", nudge)
        self.assertNotIn("(PR #88)", nudge)
        # The tracked item keeps `#` on every provider — only the change-request
        # sequence diverges — so the item's own number must NOT gain a `!`.
        self.assertIn("- #2201 awaiting-ci", nudge)

    def test_azure_says_work_item_and_uses_its_pull_request_sigil(self):
        nudge = self._nudge("azure")
        self.assertIn("(PR !88)", nudge)
        self.assertIn("every open work item", nudge)
        # Azure DevOps has no `issue` primitive, so naming one sends the crew
        # looking for a work item TYPE it was never told to filter on.
        self.assertNotIn("every open issue", nudge)
        self.assertIn("- #2201 awaiting-ci", nudge)

    def test_the_ci_clause_names_no_provider_path(self):
        """``.github/`` was wrong on two of three providers, and a per-provider path
        would still be wrong: a GitHub repo can be gated from outside ``.github/``
        and an Azure pipeline file can be named anything. The prohibition is about
        the files the gates run from, not a location."""
        for name in ("github", "gitlab", "azure"):
            nudge = self._nudge(name)
            self.assertIn("CI or gate configuration", nudge)
            self.assertNotIn(".github", nudge)
            self.assertNotIn("azure-pipelines", nudge)
            self.assertNotIn(".gitlab-ci", nudge)

    def test_an_unknown_or_absent_provider_falls_back_to_github(self):
        """A snapshot built before this field existed, or a corrupted record, must
        still render a complete prompt rather than raising mid-turn."""
        self.assertEqual(cr.vocabulary(), provider.terms(provider.RepoKey()))
        crew = _crew(self.root)
        snapshot = _snapshot(OWNER, REPO, crew, self.root)
        snapshot.pop("provider")
        self.assertIn("merge a PR yourself", cr.compose_nudge(snapshot))

    def test_the_snapshot_carries_the_provider(self):
        crew = _crew(self.root)
        key = provider.key_from_parts(OWNER, REPO, "azure")
        self.assertEqual(
            _snapshot(OWNER, REPO, crew, self.root, key)["provider"], "azure"
        )

    def test_every_prompt_path_forwards_the_key(self):
        """A path that drops ``key`` silently renders GitHub's vocabulary, which is
        indistinguishable from a correctly-rendered GitHub repo — so the seam is
        pinned by signature rather than by output."""
        for fn in (
            cr.build_snapshot,
            cr.compose_turn_prompt_async,
            cr.launch_crew,
            cr.wake_crew,
            cr.watchdog_cycle,
        ):
            self.assertIn("key", inspect.signature(fn).parameters, fn.__name__)
        # The sweep is the only production caller, and it holds the real key.
        source = inspect.getsource(cr.sweep_repo)
        self.assertIn("watchdog_cycle(state, key.owner, key.repo, crews, scope, key)", source)
        # Wakes go through one helper, so the key it forwards is pinned there.
        self.assertIn("_wake_and_settle(state, key,", source)
        self.assertIn("_wake_for(state, key,", inspect.getsource(cr._wake_and_settle))
        self.assertRegex(
            inspect.getsource(cr._wake_for),
            r"wake_crew\(\s*state,\s*key\.owner,\s*key\.repo,[\s\S]*?\bkey,",
        )


# ── provider scoping of the crew ledger ─────────────────────────────────────


class TestCrewStoreScoping(unittest.TestCase):
    """Every crew-ledger path is provider-separated ONLY by its ``root=``.

    No ``crew_store`` signature carries a provider, so scoping is a CALLER discipline.
    On public GitHub the scoped root IS the base data dir, so the store cannot tell
    "unscoped" from "scoped"; the guard checks the call sites instead.
    """

    #: ``crew_store`` members that are not per-repo and take no ``root``: the slot key
    #: a crew record carries is read off the record itself.
    _ROOTLESS = frozenset({"is_crew_id", "normalize_forge_time", "crew_slot_key", "new_slot_key"})

    def _offenders(self, module: Any) -> list[str]:
        tree = ast.parse(Path(inspect.getfile(module)).read_text(encoding="utf-8"))
        bad: list[str] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            if not (
                isinstance(fn, ast.Attribute)
                and isinstance(fn.value, ast.Name)
                and fn.value.id == "crew_store"
            ):
                continue
            if fn.attr in self._ROOTLESS:
                continue
            scoped = any(
                self._is_scope(arg) for arg in node.args
            ) or any(
                kw.arg in {"root", "scope"} for kw in node.keywords
            )
            if not scoped:
                bad.append(f"{fn.attr} at line {node.lineno}")
        return bad

    @staticmethod
    def _is_scope(arg: Any) -> bool:
        """Whether an argument is plausibly the provider-scoped root.

        A NAME (``root`` / ``scope``) or a call to the scope helper. Deliberately
        syntactic: what this gate can prove is that the scope was passed at all,
        which is the mistake with no symptom. Whether the name holds the right value
        is what ``routes._scope`` and ``store.provider_root`` are tested for.
        """
        if isinstance(arg, ast.Name):
            return arg.id in {"root", "scope"}
        if isinstance(arg, ast.Attribute):
            return arg.attr in {"root", "scope"}
        if isinstance(arg, ast.Call):
            fn = arg.func
            return isinstance(fn, ast.Attribute) and fn.attr in {"_scope", "provider_root"}
        return False

    def test_no_unscoped_crew_store_call_survives(self):
        from backend import crew_routes

        for module in (crew_routes, *_runtime_modules()):
            offenders = self._offenders(module)
            self.assertEqual(
                offenders, [], f"unscoped crew_store calls in {module.__name__}: {offenders}"
            )

    def test_the_skip_index_is_separated_only_by_the_scoped_root(self):
        """The property the gate protects, demonstrated rather than asserted about.

        Two providers, same ``owner/repo`` — which is entirely ordinary, the same
        slug exists on github.com and on a self-managed GitLab. Scoped, their skip
        indexes are independent; handed the same root they are ONE index, and the
        second crew reads the first's decision as its own repository's.
        """
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            gh = store_mod.provider_root(root=base, provider="github", host="github.com")
            gl = store_mod.provider_root(root=base, provider="gitlab", host="gitlab.example")
            self.assertNotEqual(cs.crews_dir(OWNER, REPO, gh), cs.crews_dir(OWNER, REPO, gl))

            crew = _crew(gh)
            _pass(gh, crew["id"], 7, "architecture call", "architecture")
            # The index is a fold across the crews UNDER A ROOT, so the scoped roots
            # are independent indexes.
            self.assertEqual(_skips(gl), {})
            self.assertIn("7", _skips(gh))

            # The same call with the scope forgotten. It cannot raise and cannot be
            # detected downstream: for public GitHub the scoped root and the base
            # data dir are the same path.
            self.assertEqual(cs.crews_dir(OWNER, REPO, base), cs.crews_dir(OWNER, REPO, gh))


# ── session launch / trust ──────────────────────────────────────────────────


class TestSession(_TmpPathCase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = self._tmp_path / "radar-root"
        self.root.mkdir()
        # Scoped grants live in the process-wide singleton, so one test's grant
        # would otherwise still be active in the next one.
        reset_singleton()
        self.addCleanup(reset_singleton)

    async def test_session_key_agent_workspace_and_model_come_from_the_record(self):
        crew = _crew(self.root, agent="kirocrew", model="claude-opus-5")
        state = _FakeState()
        slot = await cr.ensure_crew_session(state, OWNER, REPO, crew)
        self.assertEqual(slot.key, crew["slot_key"])
        created = state.created[-1]
        self.assertEqual(created["name"], crew["slot_key"])
        self.assertEqual(created["agent"], "kirocrew")
        self.assertEqual(created["app"], "issue-radar")
        # The record's model is passed EXPLICITLY, which is what overrides the
        # agent's own pin.
        self.assertEqual(created["model"], "claude-opus-5")

    async def test_title_is_locked_so_the_auto_titler_never_fires(self):
        crew = _crew(self.root)
        state = _FakeState()
        slot = await cr.ensure_crew_session(state, OWNER, REPO, crew)
        self.assertTrue(slot._titled)
        self.assertIn("Andromeda", slot.title)
        self.assertIn(f"{OWNER}/{REPO}", slot.title)

    async def test_trust_only_when_unattended(self):
        state = _FakeState()
        unattended = _crew(self.root, name="Whirlpool", unattended=True)
        attended = _crew(self.root, name="Draco", unattended=False)
        hot = await cr.ensure_crew_session(state, OWNER, REPO, unattended)
        cold = await cr.ensure_crew_session(state, OWNER, REPO, attended)
        self.assertTrue(_effectively_trusted(hot))
        self.assertFalse(_effectively_trusted(cold))

    async def test_trust_comes_from_the_scope_and_never_from_the_session_flag(self):
        """THE finding. An unattended crew must end up auto-approved, and the thing
        that makes it so must be an expiring audited grant — not ``slot._trust``,
        which never expires and which only a human's click should ever set."""
        crew = _crew(self.root, unattended=True)
        slot = await cr.ensure_crew_session(_FakeState(), OWNER, REPO, crew)
        self.assertTrue(_effectively_trusted(slot))
        self.assertFalse(slot._trust)  # the unbounded flag was NOT stamped
        scope = cr.autoapprove_scope(crew["id"])
        self.assertEqual(slot._trust_scope, scope)
        self.assertTrue(safety_override().is_scope_active(scope))
        # And it is genuinely bounded, rather than a scope with no deadline.
        self.assertGreater(safety_override().scope_remaining_secs(scope), 0)
        self.assertLessEqual(safety_override().scope_remaining_secs(scope), cr.TRUST_TTL_SECS)

    async def test_trust_is_reestablished_every_cycle(self):
        """The grant is in-memory only, so a restart drops it — the watchdog is
        what makes it restart-durable."""
        crew = _crew(self.root, unattended=True)
        state = _FakeState()
        slot = await cr.ensure_crew_session(state, OWNER, REPO, crew)
        # As a gateway restart leaves it: slot rehydrated, grant gone.
        safety_override().deactivate_scope(cr.autoapprove_scope(crew["id"]))
        slot._trust_scope = ""
        self.assertFalse(_effectively_trusted(slot))
        await cr.watchdog_cycle(state, OWNER, REPO, [crew], self.root)
        self.assertTrue(_effectively_trusted(slot))

    async def test_trust_is_revoked_when_unattended_is_turned_off(self):
        crew = _crew(self.root, unattended=True)
        state = _FakeState()
        slot = await cr.ensure_crew_session(state, OWNER, REPO, crew)
        self.assertTrue(_effectively_trusted(slot))
        flipped = cs.update_crew(OWNER, REPO, crew["id"], {"unattended": False}, self.root)
        await cr.watchdog_cycle(state, OWNER, REPO, [flipped], self.root)
        self.assertFalse(_effectively_trusted(slot))
        # Revoked at the SOURCE, not merely unhooked from the slot: a stale scope
        # left live would re-trust the crew the moment any slot picked the key up.
        self.assertFalse(safety_override().is_scope_active(cr.autoapprove_scope(crew["id"])))

    async def test_a_lapsed_grant_is_not_trusted(self):
        """What the finding was actually about: with nothing renewing it, the grant
        RUNS OUT. Driven by making the scope inactive, never by sleeping."""
        crew = _crew(self.root, unattended=True)
        slot = await cr.ensure_crew_session(_FakeState(), OWNER, REPO, crew)
        self.assertTrue(_effectively_trusted(slot))
        # The slot still names the scope — the record still says unattended — and
        # that must not be enough on its own.
        self.assertEqual(slot._trust_scope, cr.autoapprove_scope(crew["id"]))
        with mock.patch.object(
            type(safety_override()), "is_scope_active", return_value=False
        ):
            self.assertFalse(_effectively_trusted(slot))

    async def test_a_grant_whose_audit_fails_is_never_usable(self):
        """Fail-closed. ``activate_scoped`` audits to the SEL BEFORE committing, so
        a SEL that cannot be written must leave the crew untrusted rather than
        auto-approving tools with no record that it was ever allowed to."""
        crew = _crew(self.root, unattended=True)
        with mock.patch(
            "kiro_crew.safety_override.sel", side_effect=OSError("SEL unavailable")
        ):
            slot = await cr.ensure_crew_session(_FakeState(), OWNER, REPO, crew)
        self.assertFalse(_effectively_trusted(slot))
        self.assertEqual(slot._trust_scope, "")
        self.assertFalse(slot._trust)  # and no fallback onto the unbounded flag
        self.assertFalse(safety_override().is_scope_active(cr.autoapprove_scope(crew["id"])))

    async def test_watchdog_revokes_trust_for_a_paused_or_retired_crew(self):
        crew = _crew(self.root, unattended=True)
        state = _FakeState()
        slot = await cr.ensure_crew_session(state, OWNER, REPO, crew)
        paused = cs.update_crew(
            OWNER, REPO, crew["id"], {"paused_reason": "operator paused"}, self.root
        )
        self.assertFalse(cr.is_live(paused))
        await cr.watchdog_cycle(state, OWNER, REPO, [paused], self.root)
        self.assertFalse(_effectively_trusted(slot))

    async def test_sync_trust_refuses_a_crew_that_is_not_live_whatever_calls_it(self):
        """Liveness is re-checked inside the grant, not only by the watchdog that
        usually calls it — so no future caller can hand a paused crew a grant."""
        crew = _crew(self.root, unattended=True)
        paused = cs.update_crew(
            OWNER, REPO, crew["id"], {"paused_reason": "operator paused"}, self.root
        )
        slot = _FakeSlot(crew["slot_key"])
        self.assertFalse(cr.sync_trust(slot, paused))
        self.assertFalse(_effectively_trusted(slot))

    async def test_wake_runs_a_turn_carrying_the_brief_and_the_nudge(self):
        crew = _crew(self.root, unattended=True)
        state = _FakeState()
        slot = await cr.ensure_crew_session(state, OWNER, REPO, crew)
        _item(self.root, crew["id"], 2201, phase="awaiting-ci", next="round 3")
        runner = mock.AsyncMock()
        # The turn is ``ctx.chat_slots.send``'s: the chat runner under the
        # background-turn cap, recorded with the actor ``app`` -- see
        # :class:`TestTurnDispatch` in ``test_issue_radar_crew_runtime_sweep.py``.
        with mock.patch.object(_seam(), "turn", runner):
            started = await cr.wake_crew(
                state, OWNER, REPO, crew, "#2201 ci-changed", self.root
            )
            await _seam().drain()
        self.assertTrue(started)
        runner.assert_awaited_once()
        self.assertEqual(runner.call_args.kwargs["_turn_actor"], "app")
        self.assertEqual(state.capped, [slot.key])
        self.assertEqual(len(slot.prompts), 1)
        prompt = slot.prompts[0]
        self.assertIn("[crew wake: #2201 ci-changed]", prompt)
        self.assertIn(cr.BRIEF_SENTINEL, prompt)     # first turn — brief injected
        self.assertIn("#2201 awaiting-ci", prompt)
        settings = cs.read_settings(OWNER, REPO, self.root)
        self.assertIn(cr.never_block(cr.writable_labels(settings)), prompt)

    async def test_wake_is_dropped_not_queued_while_the_crew_is_mid_turn(self):
        """A queued wake can carry the whole brief. Three busy sweeps would hand the
        crew three stacked copies of its own instructions, so a wake it cannot use
        is dropped — the refreshed loop message and the crew's own per-turn
        reconciliation both still cover the signal."""
        crew = _crew(self.root, unattended=True)
        state = _FakeState()
        slot = await cr.ensure_crew_session(state, OWNER, REPO, crew)
        slot.running = True
        with mock.patch.object(_seam(), "turn", mock.AsyncMock()):
            started = await cr.wake_crew(state, OWNER, REPO, crew, "ci-changed", self.root)
        self.assertFalse(started)
        self.assertEqual(slot.prompts, [])
        self.assertEqual(slot.queued, [])

    async def test_wake_without_a_session_is_not_a_crash(self):
        crew = _crew(self.root)
        state = _FakeState()
        with mock.patch.object(cr, "_rehydrate", return_value=None):
            self.assertFalse(
                await cr.wake_crew(state, OWNER, REPO, crew, "signal", self.root)
            )

    # ── the snapshot never runs on the event loop ──────────────────────────

    @contextlib.contextmanager
    def _snapshot_threads(self):
        """Record which thread each store file read behind :func:`build_snapshot` ran on.

        The snapshot is a coroutine now: its ledger read goes through ``ctx.chat_slots``
        on the loop, and the file reads beside it (the repository's settings) run off it.
        """
        seen: list[int] = []
        real = cs.read_settings

        def _record(*a: Any, **kw: Any) -> dict[str, Any]:
            seen.append(threading.get_ident())
            return real(*a, **kw)

        with mock.patch.object(cs, "read_settings", _record):
            yield seen

    def _assert_off_loop(self, seen: list[int], loop_thread: int) -> None:
        self.assertTrue(seen, "the snapshot's settings read never ran")
        self.assertNotIn(loop_thread, seen)

    async def test_launch_composes_the_prompt_off_the_event_loop(self):
        """The snapshot globs the crew's item dir and parses every open item, and it
        grows with the crew's workload — on the loop it stalls the gateway and the
        always-on poll loop that is the only thing able to wake a crew when CI
        turns red."""
        crew = _crew(self.root, unattended=True)
        state = _FakeState()
        _item(self.root, crew["id"], 2201, phase="awaiting-ci", next="round 3")
        svc = _FakeNudge()
        loop_thread = threading.get_ident()
        with _nudges(svc):
            with self._snapshot_threads() as seen:
                await cr.launch_crew(state, OWNER, REPO, crew, self.root)
        self._assert_off_loop(seen, loop_thread)
        self.assertEqual(svc.added, [crew["slot_key"]])

    async def test_wake_composes_the_prompt_off_the_event_loop(self):
        crew = _crew(self.root, unattended=True)
        state = _FakeState()
        slot = await cr.ensure_crew_session(state, OWNER, REPO, crew)
        _item(self.root, crew["id"], 2201, phase="awaiting-ci", next="round 3")
        loop_thread = threading.get_ident()
        with self._snapshot_threads() as seen:
            started = await cr.wake_crew(state, OWNER, REPO, crew, "ci-changed", self.root)
        self._assert_off_loop(seen, loop_thread)
        self.assertTrue(started)
        # Off-loop composition must still produce the same prompt: brief + nudge.
        self.assertIn(cr.BRIEF_SENTINEL, slot.prompts[0])
        self.assertIn("#2201 awaiting-ci", slot.prompts[0])

    async def test_the_presence_check_stays_on_the_event_loop(self):
        """``slot.messages`` is loop-affine — a running turn appends to it — so only
        the store read is hoisted, the same split ``rehydrate_slot_from_history_async``
        documents."""
        crew = _crew(self.root, unattended=True)
        state = _FakeState()
        slot = await cr.ensure_crew_session(state, OWNER, REPO, crew)
        loop_thread = threading.get_ident()
        seen: list[int] = []
        real = cr.brief_is_present

        def _record(arg: Any) -> bool:
            seen.append(threading.get_ident())
            return real(arg)

        with mock.patch.object(cr, "brief_is_present", _record):
            await cr.compose_turn_prompt_async(state, slot, OWNER, REPO, crew, self.root)
        self.assertEqual(seen, [loop_thread])

    # ── restart: a persisted loop that outlived its slot ───────────────────

    async def test_watchdog_rehydrates_and_trusts_a_crew_whose_loop_outlived_its_slot(self):
        """The silent one. An armed loop is PERSISTED and fires against the slot key
        whether or not the gateway still holds the slot, while the auto-approve grant
        is in-memory and does not survive a restart. Skipping the rehydrate here left
        the crew's first post-restart turn untrusted, and an unattended crew then
        parks on an approval nobody is there to answer — no error, no symptom, until
        someone notices the crew stopped."""
        crew = _crew(self.root, unattended=True)
        slot_key = crew["slot_key"]
        state = _FakeState()  # no resident slot, as a restart leaves it
        revived = _FakeSlot(slot_key)
        svc = _FakeNudge([_FakeLoop("nl_0", slot_key, active=True)])
        with _nudges(svc), mock.patch.object(_seam(), "restore_impl", new=mock.AsyncMock(return_value=revived)) as rehydrate:
            await cr.watchdog_cycle(state, OWNER, REPO, [crew], self.root)
        rehydrate.assert_awaited_once()
        self.assertTrue(_effectively_trusted(revived))
        # The loop already existed, so it must NOT be re-armed — a second loop on
        # one slot would double every crew's turn rate.
        self.assertEqual(svc.added, [])

    async def test_watchdog_creates_the_session_when_there_is_no_history_to_rehydrate(self):
        """A crew armed and then never given a turn has nothing on disk. The loop
        still needs a trusted session to fire into, so the session is created."""
        crew = _crew(self.root, unattended=True)
        slot_key = crew["slot_key"]
        state = _FakeState()
        svc = _FakeNudge([_FakeLoop("nl_0", slot_key, active=True)])
        with _nudges(svc), mock.patch.object(_seam(), "restore_impl", new=mock.AsyncMock(return_value=None)):
            await cr.watchdog_cycle(state, OWNER, REPO, [crew], self.root)
        self.assertIn(slot_key, state.slots)
        self.assertTrue(_effectively_trusted(state.slots[slot_key]))
        self.assertEqual(svc.added, [])  # still no second loop

    async def test_watchdog_rearms_a_stopped_loop_after_rehydrating(self):
        """Re-arming and rehydration are independent: a crew that came back with no
        resident slot AND a stopped loop needs both, so neither branch may shadow the
        other. The stopped loop is armed again as a fresh one (``ctx.chat_slots`` never
        revives a loop whose bound is spent), replacing it."""
        crew = _crew(self.root, unattended=True)
        slot_key = crew["slot_key"]
        state = _FakeState()
        revived = _FakeSlot(slot_key)
        svc = _FakeNudge([_FakeLoop("nl_0", slot_key, active=False)])
        with _nudges(svc), mock.patch.object(_seam(), "restore_impl", new=mock.AsyncMock(return_value=revived)):
            await cr.watchdog_cycle(state, OWNER, REPO, [crew], self.root)
        self.assertTrue(_effectively_trusted(revived))
        self.assertTrue(svc.get_by_slot(slot_key).active)
        self.assertEqual(svc.added, [slot_key])
        self.assertEqual([lp.slot_key for lp in svc.loops], [slot_key])

    async def test_watchdog_does_not_rehydrate_a_crew_that_is_not_live(self):
        """A retired or paused crew must not be brought back into memory — the
        rehydrate exists to keep an armed loop trusted, and a dead crew has no
        business holding a session."""
        crew = _crew(self.root, unattended=True)
        retired = cs.update_crew(
            OWNER, REPO, crew["id"], {"paused_reason": "operator paused"}, self.root
        )
        svc = _FakeNudge([_FakeLoop("nl_0", crew["slot_key"], active=True)])
        with _nudges(svc), mock.patch.object(_seam(), "restore_impl", new=mock.AsyncMock()) as rehydrate:
            await cr.watchdog_cycle(_FakeState(), OWNER, REPO, [retired], self.root)
        rehydrate.assert_not_awaited()
        self.assertEqual(svc.updates, [("nl_0", {"active": False})])


# ── a pause that lands while a crew is being woken ──────────────────────────


class TestPauseRacesTheWake(_TmpPathCase, unittest.IsolatedAsyncioTestCase):
    """The operator pauses a crew DURING the wake that is about to run it.

    A pause writes only the store, so a check against the caller's snapshot reads live.
    Each test drives the pause into one ``await``, where disk says paused and the
    snapshot still says live.
    """

    def setUp(self):
        self.root = self._tmp_path / "radar-root"
        self.root.mkdir()
        reset_singleton()
        self.addCleanup(reset_singleton)

    def _pause_mid_flight(self, crew_id: str, result: Any) -> Any:
        """An async stand-in that pauses *crew_id* and then returns *result*.

        The pause is taken through ``crew_store`` — the same call the pause route
        and the tab-close hook make — so the test reproduces the real interleaving
        rather than hand-editing the snapshot the code under test is holding.
        """

        async def _paused(*_a: Any, **_kw: Any) -> Any:
            cs.set_crew_paused(OWNER, REPO, crew_id, True, "operator paused", self.root)
            return result

        return _paused

    async def test_a_pause_during_the_rehydrate_gets_no_trust_and_no_turn(self):
        """The window the wake opens BEFORE it grants: the crew's slot is not
        resident, so the wake rehydrates it, and the pause lands in that await."""
        crew = _crew(self.root, unattended=True)
        slot_key = crew["slot_key"]
        revived = _FakeSlot(slot_key)
        state = _FakeState()  # no resident slot, as a closed tab leaves it
        with mock.patch.object(
            _seam(), "restore_impl", new=self._pause_mid_flight(crew["id"], revived)
        ), mock.patch.object(_seam(), "turn", mock.AsyncMock()):
            started = await cr.wake_crew(state, OWNER, REPO, crew, "ci-changed", self.root)
        self.assertFalse(started)
        self.assertEqual(revived.prompts, [])  # and nothing was queued either
        self.assertFalse(_effectively_trusted(revived))
        self.assertFalse(safety_override().is_scope_active(cr.autoapprove_scope(crew["id"])))

    async def test_a_pause_after_the_grant_takes_the_grant_back_and_runs_nothing(self):
        """The second window, which a single re-read would miss: composing the
        prompt and refreshing the loop message are both awaits AFTER the grant, so a
        pause landing there leaves a live grant on a stopped crew — and its armed
        loop can fire into it long before a watchdog cycle notices."""
        crew = _crew(self.root, unattended=True)
        state = _FakeState()
        slot = await cr.ensure_crew_session(state, OWNER, REPO, crew)
        self.assertTrue(_effectively_trusted(slot))
        real = cr.compose_turn_prompt_async

        async def _pause_then_compose(*a: Any, **kw: Any) -> str:
            cs.set_crew_paused(OWNER, REPO, crew["id"], True, "operator paused", self.root)
            return await real(*a, **kw)

        with mock.patch.object(
            cr, "compose_turn_prompt_async", new=_pause_then_compose
        ), mock.patch.object(_seam(), "turn", mock.AsyncMock()):
            started = await cr.wake_crew(state, OWNER, REPO, crew, "ci-changed", self.root)
        self.assertFalse(started)
        self.assertEqual(slot.prompts, [])
        self.assertFalse(_effectively_trusted(slot))
        self.assertFalse(safety_override().is_scope_active(cr.autoapprove_scope(crew["id"])))

    async def test_a_resume_between_the_reads_leaves_the_crew_TRUSTED_for_its_turn(self):
        """The mirror of the test above, and what reconciling rather than
        hand-checking buys: a crew paused when the wake started and resumed before it
        dispatched had its grant taken away by the first read, and the pre-dispatch
        reconciliation gives it back. Dispatching an unattended crew with no grant
        would park it on an approval prompt nobody is watching."""
        crew = _crew(self.root, unattended=True)
        state = _FakeState()
        slot = await cr.ensure_crew_session(state, OWNER, REPO, crew)
        paused = cs.set_crew_paused(
            OWNER, REPO, crew["id"], True, "operator paused", self.root
        )
        real = cr.compose_turn_prompt_async

        async def _resume_then_compose(*a: Any, **kw: Any) -> str:
            cs.set_crew_paused(OWNER, REPO, crew["id"], False, "", self.root)
            return await real(*a, **kw)

        with mock.patch.object(
            cr, "compose_turn_prompt_async", new=_resume_then_compose
        ), mock.patch.object(_seam(), "turn", mock.AsyncMock()):
            started = await cr.wake_crew(state, OWNER, REPO, paused, "ci-changed", self.root)
        self.assertTrue(started)
        self.assertEqual(len(slot.prompts), 1)
        self.assertTrue(_effectively_trusted(slot))

    async def test_a_pause_inside_the_grants_own_thread_hop_dispatches_nothing(self):
        """The residue every ORDERING leaves, and why the last read before the
        dispatch is taken on the event loop. ``sync_trust`` runs in a worker thread,
        so the loop is free while it runs: a pause committing there revokes, the
        worker then re-mints the grant from its pre-pause record, and a liveness
        check made before that hop reads live. Only a read with no suspension point
        before ``dispatch_crew_turn`` sees it."""
        crew = _crew(self.root, unattended=True)
        state = _FakeState()
        slot = await cr.ensure_crew_session(state, OWNER, REPO, crew)
        real = cr.sync_trust

        def _pause_then_sync(slot_arg: Any, crew_arg: dict[str, Any]) -> bool:
            # Runs on the worker thread, exactly where the real pause interleaves.
            cs.set_crew_paused(OWNER, REPO, crew["id"], True, "operator paused", self.root)
            return real(slot_arg, crew_arg)

        with mock.patch.object(cr, "sync_trust", _pause_then_sync), mock.patch.object(_seam(), "turn", mock.AsyncMock()):
            started = await cr.wake_crew(state, OWNER, REPO, crew, "ci-changed", self.root)
        self.assertFalse(started)
        self.assertEqual(slot.prompts, [])
        self.assertFalse(_effectively_trusted(slot))
        self.assertFalse(safety_override().is_scope_active(cr.autoapprove_scope(crew["id"])))

    def _pause_and_revoke_inside_sync_trust(self, crew_id: str) -> Any:
        """A ``sync_trust`` stand-in that plays the pause route's whole move first.

        The route writes the record and then revokes execution BEFORE it answers, and
        both happen on the event loop while the real ``sync_trust`` runs on a worker
        thread. Reproducing the revoke as well as the write is what makes the
        resurrection observable: the grant is gone when the worker re-mints it.
        """
        real = cr.sync_trust

        def _paused(slot_arg: Any, crew_arg: dict[str, Any]) -> bool:
            cs.set_crew_paused(OWNER, REPO, crew_id, True, "operator paused", self.root)
            safety_override().deactivate_scope(cr.autoapprove_scope(crew_id))
            return real(slot_arg, crew_arg)

        return _paused

    async def test_a_pause_during_the_grant_does_not_survive_a_MID_TURN_wake(self):
        """The exit that skips the dispatch gate entirely. A busy crew's wake is
        dropped and returns early, so a grant re-minted from a pre-pause record
        outlives the operator's stop — and the in-flight turn keeps auto-approving
        its tools. Mid-turn is the normal state of a working crew, so this is the
        common case rather than a corner of one."""
        crew = _crew(self.root, unattended=True)
        state = _FakeState()
        slot = await cr.ensure_crew_session(state, OWNER, REPO, crew)
        slot.running = True
        with mock.patch.object(
            cr, "sync_trust", self._pause_and_revoke_inside_sync_trust(crew["id"])
        ), mock.patch.object(_seam(), "turn", mock.AsyncMock()):
            started = await cr.wake_crew(state, OWNER, REPO, crew, "ci-changed", self.root)
        self.assertFalse(started)
        self.assertEqual(slot.prompts, [])
        self.assertFalse(_effectively_trusted(slot))
        self.assertFalse(safety_override().is_scope_active(cr.autoapprove_scope(crew["id"])))

    async def test_a_pause_during_a_wake_that_RAISES_still_loses_the_grant(self):
        """The exit no per-return guard can ever cover, which is why the check sits in
        a ``finally``. The sweep catches a failed wake and moves on, so without this
        an exception mid-wake leaves a resurrected grant behind with nothing to
        report it."""
        crew = _crew(self.root, unattended=True)
        state = _FakeState()
        slot = await cr.ensure_crew_session(state, OWNER, REPO, crew)

        async def _raise(*_a: Any, **_kw: Any) -> str:
            raise RuntimeError("the forge went away mid-compose")

        # The pause (and its revocation) lands inside the grant's thread hop, so the
        # grant is genuinely resurrected — and THEN the wake fails, before any exit
        # that re-checks. Without the finally the resurrected grant is what remains.
        with mock.patch.object(
            cr, "sync_trust", self._pause_and_revoke_inside_sync_trust(crew["id"])
        ), mock.patch.object(
            cr, "compose_turn_prompt_async", new=_raise
        ), mock.patch.object(_seam(), "turn", mock.AsyncMock()):
            with self.assertRaises(RuntimeError):
                await cr.wake_crew(state, OWNER, REPO, crew, "ci-changed", self.root)
        self.assertEqual(slot.prompts, [])
        self.assertFalse(_effectively_trusted(slot))
        self.assertFalse(safety_override().is_scope_active(cr.autoapprove_scope(crew["id"])))

    async def test_turning_UNATTENDED_off_mid_wake_takes_the_grant_away(self):
        """The half of the grant's predicate a liveness check cannot see. ``is_live``
        reads enabled/retired/paused, so a crew whose ``unattended`` flag is switched
        off stays live — and the downgrade is exactly as much a governance decision as
        a pause. The wake must end with the grant the CURRENT record calls for, which
        means reconciling through ``sync_trust`` rather than checking liveness."""
        crew = _crew(self.root, unattended=True)
        state = _FakeState()
        slot = await cr.ensure_crew_session(state, OWNER, REPO, crew)
        self.assertTrue(_effectively_trusted(slot))
        real = cr.compose_turn_prompt_async

        async def _downgrade_then_compose(*a: Any, **kw: Any) -> str:
            # ONLY the record changes. Revoking here by hand would make the assertion
            # below true whatever the code did.
            cs.update_crew(OWNER, REPO, crew["id"], {"unattended": False}, self.root)
            return await real(*a, **kw)

        with mock.patch.object(
            cr, "compose_turn_prompt_async", new=_downgrade_then_compose
        ), mock.patch.object(_seam(), "turn", mock.AsyncMock()):
            started = await cr.wake_crew(state, OWNER, REPO, crew, "ci-changed", self.root)
        # The crew is still LIVE, so it legitimately gets its turn — attended.
        self.assertTrue(started)
        self.assertFalse(_effectively_trusted(slot))
        self.assertFalse(safety_override().is_scope_active(cr.autoapprove_scope(crew["id"])))
        self.assertEqual(slot._trust_scope, "")
        self.assertFalse(slot._trust)  # and never a fallback onto the unbounded flag

    async def test_turning_UNATTENDED_off_mid_cycle_takes_the_grant_away(self):
        """Same rule on the watchdog pass, whose trailing guard was liveness-only
        too."""
        crew = _crew(self.root, unattended=True)
        state = _FakeState()
        slot = await cr.ensure_crew_session(state, OWNER, REPO, crew)
        svc = _FakeNudge([_FakeLoop("nl_0", slot.key, active=False)])
        real_arm = svc.arm

        def _downgrade_then_arm(slot_key: str, message: str) -> _FakeLoop:
            # Lands while the cycle arms the stopped loop again.
            cs.update_crew(OWNER, REPO, crew["id"], {"unattended": False}, self.root)
            return real_arm(slot_key, message)

        svc.arm = _downgrade_then_arm  # type: ignore[method-assign]
        with _nudges(svc):
            await cr.watchdog_cycle(state, OWNER, REPO, [crew], self.root)
        self.assertFalse(_effectively_trusted(slot))
        # Still live, so its clock stays on — only the grant went away.
        self.assertTrue(svc.get_by_slot(slot.key).active)

    def _stop_inside_the_grant(self, state: Any, crew: dict[str, Any], stop: Any) -> Any:
        """A ``sync_trust`` stand-in that runs *stop* on the EVENT LOOP mid-mint.

        The real ``sync_trust`` runs in a worker; the stop paths run on the loop.
        Reproducing that means the stop has to execute on the loop while the worker
        is inside the mint, so it is scheduled there with ``call_soon_threadsafe``
        and the worker waits for it before it mints from its (now stale) record.
        """
        loop = asyncio.get_running_loop()
        real = cr.sync_trust

        def _synced(slot_arg: Any, crew_arg: dict[str, Any]) -> bool:
            done = threading.Event()

            def _on_loop() -> None:
                try:
                    stop()
                finally:
                    done.set()

            loop.call_soon_threadsafe(_on_loop)
            done.wait(5)
            return real(slot_arg, crew_arg)

        return _synced

    async def test_a_pause_completing_inside_the_mint_still_wins(self):
        """THE resurrection. The pause route writes the record and revokes -- on the
        loop, while the worker is inside ``sync_trust`` holding a pre-pause record.
        The worker then mints. Without a revocation the mint could observe, that
        grant outlives the stop and the crew's next approval is automatic."""
        crew = _crew(self.root, unattended=True)
        state = _FakeState()
        slot = await cr.ensure_crew_session(state, OWNER, REPO, crew)

        def _pause() -> None:
            # Exactly what the route does before it answers: write, then revoke.
            cs.set_crew_paused(OWNER, REPO, crew["id"], True, "operator paused", self.root)
            asyncio.get_running_loop().create_task(
                cr.revoke_crew_execution(state, crew, "paused")
            )

        with mock.patch.object(
            cr, "sync_trust", self._stop_inside_the_grant(state, crew, _pause)
        ), mock.patch.object(_seam(), "turn", mock.AsyncMock()):
            started = await cr.wake_crew(state, OWNER, REPO, crew, "ci-changed", self.root)
        self.assertFalse(started)
        self.assertEqual(slot.prompts, [])
        self.assertFalse(_effectively_trusted(slot))
        self.assertFalse(safety_override().is_scope_active(cr.autoapprove_scope(crew["id"])))

    async def test_an_APP_DISABLE_completing_inside_the_mint_still_wins(self):
        """The half the crew record cannot express. ``revoke_crew_grants`` runs
        synchronously on the loop and reads no record, so a re-read cannot see it --
        only the generation can."""
        crew = _crew(self.root, unattended=True)
        state = _FakeState()
        slot = await cr.ensure_crew_session(state, OWNER, REPO, crew)
        slot._app = cr.APP_NAME
        state._slots = {slot.key: slot}

        with mock.patch.object(
            cr,
            "sync_trust",
            self._stop_inside_the_grant(state, crew, lambda: cr.revoke_crew_grants(state)),
        ), mock.patch.object(_seam(), "turn", mock.AsyncMock()):
            started = await cr.wake_crew(state, OWNER, REPO, crew, "ci-changed", self.root)
        self.assertFalse(started)
        self.assertEqual(slot.prompts, [])
        self.assertFalse(_effectively_trusted(slot))
        self.assertFalse(safety_override().is_scope_active(cr.autoapprove_scope(crew["id"])))

    async def test_the_watchdog_honours_a_stop_that_lands_inside_its_own_mint(self):
        crew = _crew(self.root, unattended=True)
        state = _FakeState()
        slot = await cr.ensure_crew_session(state, OWNER, REPO, crew)
        slot._app = cr.APP_NAME
        state._slots = {slot.key: slot}
        svc = _FakeNudge([_FakeLoop("nl_0", slot.key, active=True)])
        with _nudges(svc), mock.patch.object(
            cr,
            "sync_trust",
            self._stop_inside_the_grant(state, crew, lambda: cr.revoke_crew_grants(state)),
        ):
            await cr.watchdog_cycle(state, OWNER, REPO, [crew], self.root)
        self.assertFalse(_effectively_trusted(slot))
        self.assertFalse(safety_override().is_scope_active(cr.autoapprove_scope(crew["id"])))

    async def test_an_app_disable_that_COMPLETED_before_the_wake_never_regrants(self):
        """The disable finished, the record still says unattended and live, and the
        counter has already absorbed the bump -- so neither the record nor the
        generation can see it. Only the gate can, and the gate is what the grant now
        consults. Without it the wake re-minted a grant on a switched-off app."""
        crew = _crew(self.root, unattended=True)
        state = _FakeState()
        slot = await cr.ensure_crew_session(state, OWNER, REPO, crew)
        slot._app = cr.APP_NAME
        state._slots = {slot.key: slot}
        cr.revoke_crew_grants(state)  # the disable, in full, BEFORE the wake
        self.assertFalse(_effectively_trusted(slot))
        with mock.patch.object(cr, "is_app_enabled", return_value=False), mock.patch.object(_seam(), "turn", mock.AsyncMock()):
            started = await cr.wake_crew(state, OWNER, REPO, crew, "ci-changed", self.root)
        self.assertFalse(started)
        self.assertEqual(slot.prompts, [])
        self.assertFalse(_effectively_trusted(slot))
        self.assertFalse(safety_override().is_scope_active(cr.autoapprove_scope(crew["id"])))

    async def test_an_app_disable_landing_INSIDE_the_hop_is_seen_by_the_generation(self):
        """The gate read ON in the hop (the disable had not landed yet), and no file
        is re-read on the loop afterwards -- so the only thing that can see the
        disable is the generation ``revoke_crew_grants`` bumped for this crew."""
        crew = _crew(self.root, unattended=True)
        state = _FakeState()
        slot = await cr.ensure_crew_session(state, OWNER, REPO, crew)
        slot._app = cr.APP_NAME
        state._slots = {slot.key: slot}
        with mock.patch.object(
            cr,
            "sync_trust",
            self._stop_inside_the_grant(state, crew, lambda: cr.revoke_crew_grants(state)),
        ):
            self.assertFalse(await cr._reconcile_trust(state, slot, crew))
        self.assertFalse(_effectively_trusted(slot))
        self.assertFalse(safety_override().is_scope_active(cr.autoapprove_scope(crew["id"])))

    async def test_the_watchdog_reconciles_a_session_it_just_CREATED(self):
        """A crew with a loop but no resident slot and nothing to rehydrate has its
        session created inside the pass. The trailing reconciliation must reach that
        session: a stop landing during the pass otherwise leaves the one grant the
        pass minted standing, because the local ``slot`` still reads None."""
        crew = _crew(self.root, unattended=True)
        slot_key = crew["slot_key"]
        state = _FakeState()
        svc = _FakeNudge([_FakeLoop("nl_0", slot_key, active=True)])
        real_ensure = cr.ensure_crew_session

        async def _create_then_downgrade(*a: Any, **kw: Any) -> Any:
            created = await real_ensure(*a, **kw)
            # The stop lands after the session (and its grant) exist.
            cs.update_crew(OWNER, REPO, crew["id"], {"unattended": False}, self.root)
            return created

        with _nudges(svc), mock.patch.object(_seam(), "restore_impl", new=mock.AsyncMock(return_value=None)), mock.patch.object(cr, "ensure_crew_session", _create_then_downgrade):
            await cr.watchdog_cycle(state, OWNER, REPO, [crew], self.root)
        self.assertIn(slot_key, state.slots)
        self.assertFalse(_effectively_trusted(state.slots[slot_key]))

    async def test_another_crews_stop_does_not_de_trust_this_one(self):
        """The generation is per crew. A process-wide counter made crew B's pause
        tear down crew A's freshly-minted grant -- fail-closed, but it parked a live
        unattended crew on an approval prompt for a whole cycle."""
        a = _crew(self.root, name="Andromeda", unattended=True)
        b = _crew(self.root, name="Draco", unattended=True)
        state = _FakeState()
        slot_a = await cr.ensure_crew_session(state, OWNER, REPO, a)
        await cr.ensure_crew_session(state, OWNER, REPO, b)

        def _pause_b() -> None:
            cs.set_crew_paused(OWNER, REPO, b["id"], True, "operator paused", self.root)
            asyncio.get_running_loop().create_task(cr.revoke_crew_execution(state, b, "paused"))

        with mock.patch.object(cr, "sync_trust", self._stop_inside_the_grant(state, a, _pause_b)):
            self.assertTrue(await cr._reconcile_trust(state, slot_a, a))
        self.assertTrue(_effectively_trusted(slot_a))

    async def test_a_disable_whose_flag_is_not_yet_written_still_denies(self):
        """The window between the two other sources. The disable HOOK has run --
        grants cleared, generation bumped -- but ``installed.json`` is not written
        yet, so the gate still reads on. A reconciliation starting HERE samples the
        already-bumped generation and an enabled gate, and without the latch it
        re-mints a grant on an app whose disable is in flight."""
        crew = _crew(self.root, unattended=True)
        state = _FakeState()
        slot = await cr.ensure_crew_session(state, OWNER, REPO, crew)
        slot._app = cr.APP_NAME
        state._slots = {slot.key: slot}
        cr.revoke_crew_grants(state)  # the hook's synchronous half; gate still True
        self.assertFalse(_effectively_trusted(slot))
        with mock.patch.object(_seam(), "turn", mock.AsyncMock()):
            started = await cr.wake_crew(state, OWNER, REPO, crew, "ci-changed", self.root)
        self.assertFalse(started)
        self.assertEqual(slot.prompts, [])
        self.assertFalse(_effectively_trusted(slot))
        self.assertFalse(safety_override().is_scope_active(cr.autoapprove_scope(crew["id"])))

    async def test_re_enabling_the_app_releases_the_latch_through_the_watchdog(self):
        """One-way until the store agrees: only a watchdog pass -- which the sweep
        runs solely while the app reads enabled -- clears it, and the crew is then
        trusted again."""
        crew = _crew(self.root, unattended=True)
        state = _FakeState()
        slot = await cr.ensure_crew_session(state, OWNER, REPO, crew)
        slot._app = cr.APP_NAME
        state._slots = {slot.key: slot}
        cr.revoke_crew_grants(state)
        self.assertFalse(await cr._reconcile_trust(state, slot, crew))  # latched
        await cr.watchdog_cycle(state, OWNER, REPO, [crew], self.root)  # re-enabled
        self.assertTrue(_effectively_trusted(slot))

    async def test_a_quiet_reconciliation_keeps_the_grant(self):
        """The generation check must not cost a grant when nothing revoked."""
        crew = _crew(self.root, unattended=True)
        state = _FakeState()
        slot = await cr.ensure_crew_session(state, OWNER, REPO, crew)
        self.assertTrue(await cr._reconcile_trust(state, slot, crew))
        self.assertTrue(_effectively_trusted(slot))

    async def test_the_watchdog_neither_trusts_nor_re_arms_a_crew_paused_mid_cycle(self):
        """The same window in the cycle that is supposed to be the RECOVERY for it.
        Its roster is read before the pass, and its own rehydrate is an await — so a
        pause landing there is granted trust and has its loop switched back on,
        which hands the crew a turn on its next idle fire."""
        crew = _crew(self.root, unattended=True)
        slot_key = crew["slot_key"]
        revived = _FakeSlot(slot_key)
        svc = _FakeNudge([_FakeLoop("nl_0", slot_key, active=False)])
        with _nudges(svc), mock.patch.object(
            _seam(), "restore_impl", new=self._pause_mid_flight(crew["id"], revived)
        ):
            await cr.watchdog_cycle(_FakeState(), OWNER, REPO, [crew], self.root)
        self.assertFalse(_effectively_trusted(revived))
        self.assertFalse(svc.get_by_slot(slot_key).active)
        self.assertEqual(svc.added, [])  # and no new loop was armed for it

    async def test_the_watchdog_does_not_regrant_a_RESIDENT_crew_paused_since_the_roster_read(self):
        """The window has nothing to do with rehydration: a crew whose slot the
        gateway still holds skips that branch entirely, and its snapshot is exactly
        as stale — the roster was read before the pass and every crew ahead of it in
        the loop awaited. So the re-read cannot be conditional on rehydrating."""
        crew = _crew(self.root, unattended=True)
        state = _FakeState()
        slot = await cr.ensure_crew_session(state, OWNER, REPO, crew)  # resident
        svc = _FakeNudge([_FakeLoop("nl_0", slot.key, active=False)])
        # The pause lands after the roster was read: the store says stopped while
        # the snapshot the cycle is holding still says live.
        cs.set_crew_paused(OWNER, REPO, crew["id"], True, "operator paused", self.root)
        with _nudges(svc):
            await cr.watchdog_cycle(state, OWNER, REPO, [crew], self.root)
        self.assertFalse(_effectively_trusted(slot))
        self.assertFalse(svc.get_by_slot(slot.key).active)

    async def test_the_watchdog_undoes_its_own_pass_when_the_pause_lands_inside_it(self):
        """The residue a single early re-read leaves: the pass itself awaits — the
        grant, the launch, the re-arm — so a pause landing between them is still
        answered by trusting the crew and switching its clock on. The trailing read
        makes the cycle undo its own work, which is what makes the guard total rather
        than merely earlier."""
        crew = _crew(self.root, unattended=True)
        state = _FakeState()
        slot = await cr.ensure_crew_session(state, OWNER, REPO, crew)
        svc = _FakeNudge([_FakeLoop("nl_0", slot.key, active=False)])
        real_arm = svc.arm

        def _pause_then_arm(slot_key: str, message: str) -> _FakeLoop:
            # The pause lands while the cycle is re-arming the crew's clock.
            cs.set_crew_paused(OWNER, REPO, crew["id"], True, "operator paused", self.root)
            return real_arm(slot_key, message)

        svc.arm = _pause_then_arm  # type: ignore[method-assign]
        with _nudges(svc):
            await cr.watchdog_cycle(state, OWNER, REPO, [crew], self.root)
        self.assertFalse(_effectively_trusted(slot))
        self.assertFalse(svc.get_by_slot(slot.key).active)

    async def test_a_live_crew_is_still_woken_when_no_pause_lands(self):
        """The re-reads must not cost a wake. Same path, same rehydrate, nothing
        paused — the crew is trusted and gets its turn."""
        crew = _crew(self.root, unattended=True)
        slot_key = crew["slot_key"]
        revived = _FakeSlot(slot_key)
        with mock.patch.object(_seam(), "restore_impl", new=mock.AsyncMock(return_value=revived)), mock.patch.object(_seam(), "turn", mock.AsyncMock()):
            started = await cr.wake_crew(
                _FakeState(), OWNER, REPO, crew, "ci-changed", self.root
            )
        self.assertTrue(started)
        self.assertEqual(len(revived.prompts), 1)
        self.assertTrue(_effectively_trusted(revived))

    async def test_a_record_that_cannot_be_read_FAILS_CLOSED(self):
        """Liveness is what authorizes the grant, so a record nothing can read is not
        permission to keep granting from a snapshot. Falling back to the caller's
        snapshot would answer the governance question with the very value whose
        staleness is in question — a deleted or corrupt record would go on authorizing
        unattended turns forever."""
        crew = _crew(self.root, unattended=True)
        state = _FakeState()
        slot = await cr.ensure_crew_session(state, OWNER, REPO, crew)
        self.assertTrue(_effectively_trusted(slot))
        cs.crew_path(OWNER, REPO, crew["id"], self.root).unlink()
        with mock.patch.object(_seam(), "turn", mock.AsyncMock()):
            started = await cr.wake_crew(state, OWNER, REPO, crew, "ci-changed", self.root)
        self.assertFalse(started)
        self.assertEqual(slot.prompts, [])
        self.assertFalse(_effectively_trusted(slot))
        self.assertFalse(safety_override().is_scope_active(cr.autoapprove_scope(crew["id"])))

    async def test_a_corrupt_record_fails_closed_in_the_watchdog_too(self):
        """Same rule on the cycle that re-establishes trust: unreadable is stopped,
        so a crew whose record went bad does not keep its grant and its clock."""
        crew = _crew(self.root, unattended=True)
        state = _FakeState()
        slot = await cr.ensure_crew_session(state, OWNER, REPO, crew)
        svc = _FakeNudge([_FakeLoop("nl_0", slot.key, active=True)])
        cs.crew_path(OWNER, REPO, crew["id"], self.root).write_text("{not json")
        with _nudges(svc):
            await cr.watchdog_cycle(state, OWNER, REPO, [crew], self.root)
        self.assertFalse(_effectively_trusted(slot))
        self.assertFalse(svc.get_by_slot(slot.key).active)


class TestAStoodDownLoopStaysDown(_TmpPathCase, unittest.IsolatedAsyncioTestCase):
    """A crew loop that stood down on its own failures is not revived by the watchdog.

    Driven against the REAL ``AutoNudgeService``, reached through the host's own
    ``AppNudges`` view: the defect was the interaction between the watchdog bringing a
    loop back and the service's revival, which zeroes the failure streak, so a fake
    that only records calls cannot show it. The loop is armed by the watchdog itself
    (no loop yet -> ``launch_crew``), as on a gateway that just started.
    """

    async def asyncSetUp(self):
        self.root = self._tmp_path / "radar-root"
        self.root.mkdir()
        reset_singleton()
        self.addCleanup(reset_singleton)
        from kiro_crew.autonudge import AutoNudgeService

        self.svc = AutoNudgeService(base_dir=self.root / "autonudge")
        await self.svc.start()
        self.state = _FakeState()
        self.crew = _crew(self.root, unattended=True)
        self.slot_key = self.crew["slot_key"]
        _seam().nudge = self.svc
        await self._watchdog()
        self.loop_id = self.svc.get_by_slot(self.slot_key).id

    async def asyncTearDown(self):
        # Settle every task that can still write under the temporary store before
        # the directory is removed. A detached persist (``_persist_soon``) writes
        # from a worker thread that cancelling its task does not stop, so those are
        # awaited, not cancelled. Timers and the reconciler are cancelled by
        # ``stop()`` and awaited until they have actually finished.
        await asyncio.gather(*list(self.svc._inflight_adds), return_exceptions=True)
        tasks = list(self.svc._timers.values())
        if self.svc._reconciler is not None:
            tasks.append(self.svc._reconciler)
        self.svc.stop()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.gather(*list(self.svc._inflight_adds), return_exceptions=True)

    async def _watchdog(self) -> None:
        record = cs.read_crew(OWNER, REPO, self.crew["id"], self.root)
        await cr.watchdog_cycle(self.state, OWNER, REPO, [record], self.root)

    async def _stand_down(self, failures_field: str) -> None:
        """Five failed cycles, then the tick that stands the loop down."""
        setattr(self.svc._loops[self.loop_id], failures_field, 5)
        self.svc._cancel_timer(self.loop_id)
        self.svc._arm_timer(self.svc._loops[self.loop_id], delay=0)
        await self.svc._timers[self.loop_id]
        self.assertFalse(self.svc._loops[self.loop_id].active)

    async def test_a_failure_stand_down_pauses_the_crew_instead_of_reviving(self):
        from kiro_crew.autonudge import CONSECUTIVE_FAILURE_REASON

        await self._stand_down("consecutive_failed_cycles")
        self.assertEqual(
            self.svc._loops[self.loop_id].stopped_reason, CONSECUTIVE_FAILURE_REASON
        )

        await self._watchdog()

        # The loop is NOT running again with a fresh streak -- that revival is what
        # turned five failed turns into an endless series of five.
        self.assertIsNone(self.svc.get_by_slot(self.slot_key))
        record = cs.read_crew(OWNER, REPO, self.crew["id"], self.root)
        self.assertFalse(cr.is_live(record))
        self.assertEqual(record["paused_reason"], cr.STOOD_DOWN_PAUSE_REASON)
        # Paused means paused: the unattended grant is gone too.
        self.assertFalse(_effectively_trusted(self.state.slots[self.slot_key]))

        # And later passes leave it that way.
        await self._watchdog()
        self.assertIsNone(self.svc.get_by_slot(self.slot_key))

    async def test_a_start_failure_stand_down_pauses_the_crew_too(self):
        from kiro_crew.autonudge import SESSION_START_FAILURE_REASON

        await self._stand_down("consecutive_start_failures")
        self.assertEqual(
            self.svc._loops[self.loop_id].stopped_reason, SESSION_START_FAILURE_REASON
        )

        await self._watchdog()

        self.assertIsNone(self.svc.get_by_slot(self.slot_key))
        record = cs.read_crew(OWNER, REPO, self.crew["id"], self.root)
        self.assertEqual(record["paused_reason"], cr.STOOD_DOWN_PAUSE_REASON)

    async def test_resuming_the_crew_relaunches_a_fresh_loop(self):
        await self._stand_down("consecutive_failed_cycles")
        await self._watchdog()
        off_loop(cs.set_crew_paused, OWNER, REPO, self.crew["id"], False, "", self.root)

        await self._watchdog()

        relaunched = self.svc.get_by_slot(self.slot_key)
        self.assertIsNotNone(relaunched)
        self.assertTrue(relaunched.active)
        self.assertNotEqual(relaunched.id, self.loop_id)
        self.assertEqual(relaunched.consecutive_failed_cycles, 0)
        self.assertTrue(_effectively_trusted(self.state.slots[self.slot_key]))

    async def test_a_crew_paused_by_hand_after_the_stand_down_resumes_fresh(self):
        """The person got there first: the crew was paused before any pass saw the
        stand-down. Its Resume must relaunch the crew, not meet the spent loop and
        be paused again."""
        await self._stand_down("consecutive_failed_cycles")
        off_loop(cs.set_crew_paused, OWNER, REPO, self.crew["id"], True, "lunch", self.root)
        await self._watchdog()
        self.assertIsNone(self.svc.get_by_slot(self.slot_key))

        off_loop(cs.set_crew_paused, OWNER, REPO, self.crew["id"], False, "", self.root)
        await self._watchdog()

        record = cs.read_crew(OWNER, REPO, self.crew["id"], self.root)
        self.assertTrue(cr.is_live(record))
        relaunched = self.svc.get_by_slot(self.slot_key)
        self.assertIsNotNone(relaunched)
        self.assertTrue(relaunched.active)

    async def test_any_other_deactivation_is_still_switched_back_on(self):
        """The unchanged half: a loop deactivated for any other reason (a crew that
        was paused and then resumed, a stop from the loop popover, the owner's runtime
        ceiling) is armed again as a fresh loop, which is what makes "enabled" mean
        enabled."""
        await self.svc.update(self.loop_id, active=False)
        self.assertFalse(self.svc._loops[self.loop_id].active)

        await self._watchdog()

        rearmed = self.svc.get_by_slot(self.slot_key)
        self.assertTrue(rearmed.active)
        self.assertNotEqual(rearmed.id, self.loop_id)
        record = cs.read_crew(OWNER, REPO, self.crew["id"], self.root)
        self.assertTrue(cr.is_live(record))

    async def test_an_unwritable_record_leaves_the_loop_stopped(self):
        """Fail closed: when the pause cannot be written the loop is neither revived
        nor removed. Removing it would let the next pass relaunch a crew whose
        record still reads live."""
        await self._stand_down("consecutive_failed_cycles")
        with mock.patch.object(cs, "set_crew_paused", side_effect=OSError("disk full")):
            await self._watchdog()

        loop = self.svc.get_by_slot(self.slot_key)
        self.assertIsNotNone(loop)
        self.assertEqual(loop.id, self.loop_id)
        self.assertFalse(loop.active)


class TestTheChatSlotSeam(_TmpPathCase, unittest.IsolatedAsyncioTestCase):
    """What the port onto ``ctx.chat_slots`` changed about a crew's slot and loop."""

    def setUp(self):
        self.root = self._tmp_path / "radar-root"
        self.root.mkdir()
        reset_singleton()
        self.addCleanup(reset_singleton)

    async def test_a_cold_slot_is_restored_closed_included_before_one_is_opened(self):
        """The crew's lifecycle is the app's, and idle cleanup closes an app's slot on
        idleness alone, so the conversation is restored with ``adopt_closed``."""
        crew = _crew(self.root)
        state = _FakeState()
        saved = _FakeSlot(crew["slot_key"])
        saved.append("user", "an earlier turn")
        state.saved[crew["slot_key"]] = saved
        slot = await cr.ensure_crew_session(state, OWNER, REPO, crew)
        self.assertIs(slot, saved)
        self.assertIn(("restore", crew["slot_key"], True), _seam().calls)
        self.assertEqual(state.created, [])

    async def test_a_crew_born_under_the_legacy_key_keeps_it(self):
        crew = _crew(self.root)
        legacy = {**crew, "slot_key": f"crew-{crew['id']}"}
        slot = await cr.ensure_crew_session(_FakeState(), OWNER, REPO, legacy)
        self.assertEqual(slot.key, f"crew-{crew['id']}")

    async def test_the_title_is_set_once_per_slot_object(self):
        crew = _crew(self.root)
        state = _FakeState()
        await cr.ensure_crew_session(state, OWNER, REPO, crew)
        await cr.ensure_crew_session(state, OWNER, REPO, crew)
        titles = [c for c in _seam().calls if c[0] == "set_title"]
        self.assertEqual(len(titles), 1)

    async def test_launch_arms_an_unbounded_errand_at_the_idle_clock_with_the_stop_file(self):
        """``max_cycles=0``: the seam bounds the loop at the owner's runtime ceiling,
        and the watchdog arms a fresh one when it stops."""
        crew = _crew(self.root, unattended=True)
        svc = _FakeNudge()
        with _nudges(svc):
            await cr.launch_crew(_FakeState(), OWNER, REPO, crew, self.root)
        (arm,) = [c for c in _seam().calls if c[0] == "arm"]
        self.assertEqual(arm[1:4], (crew["slot_key"], cr.DEFAULT_IDLE_SECS, 0))
        self.assertTrue(arm[4].endswith("STOP"))
        # The brief went as the crew's first turn; the loop carries the nudge.
        self.assertTrue(svc.messages[0].startswith("[crew turn]"))

    async def test_a_loop_stopped_at_the_runtime_ceiling_is_armed_again(self):
        crew = _crew(self.root, unattended=True)
        state = _FakeState()
        slot = await cr.ensure_crew_session(state, OWNER, REPO, crew)
        svc = _FakeNudge([_FakeLoop("nl_0", slot.key, active=False, stopped_reason="max_runtime")])
        with _nudges(svc):
            await cr.watchdog_cycle(state, OWNER, REPO, [crew], self.root)
        self.assertEqual(svc.added, [slot.key])
        self.assertTrue(svc.get_by_slot(slot.key).active)
        self.assertNotEqual(svc.get_by_slot(slot.key).id, "nl_0")

    async def test_a_wake_re_arms_only_to_drop_a_brief_the_session_holds(self):
        """The seam offers no update of a loop's message, so a wake re-arms the loop
        when its stored message still carries the brief the session now holds, and
        leaves it alone when only the snapshot moved."""
        crew = _crew(self.root, unattended=True)
        state = _FakeState()
        slot = await cr.ensure_crew_session(state, OWNER, REPO, crew)
        slot.append("user", cr.brief_text() + "\n\n---\n\nnudge")
        svc = _FakeNudge([_FakeLoop("nl_0", slot.key, message=cr.brief_text() + " stale")])
        with _nudges(svc):
            self.assertTrue(await cr.wake_crew(state, OWNER, REPO, crew, "ci-changed", self.root))
        self.assertEqual(svc.added, [slot.key])
        self.assertNotIn(cr.BRIEF_SENTINEL, svc.get_by_slot(slot.key).message)
        with _nudges(svc):
            self.assertTrue(await cr.wake_crew(state, OWNER, REPO, crew, "ci-changed", self.root))
        self.assertEqual(svc.added, [slot.key], "a snapshot-only change re-armed the loop")

    async def test_an_edit_re_arms_a_running_loop_and_leaves_a_stopped_one(self):
        crew = _crew(self.root, unattended=True, extra_prompt="be brief")
        state = _FakeState()
        slot = await cr.ensure_crew_session(state, OWNER, REPO, crew)
        slot.append("user", cr.brief_text() + "\n\n---\n\nnudge")  # running: it has the brief
        svc = _FakeNudge([_FakeLoop("nl_0", slot.key)])
        with _nudges(svc):
            self.assertTrue(
                await cr.refresh_crew_loop_message(state, OWNER, REPO, crew, self.root)
            )
        self.assertIn("be brief", svc.get_by_slot(slot.key).message)
        svc.get_by_slot(slot.key).active = False
        with _nudges(svc):
            self.assertFalse(
                await cr.refresh_crew_loop_message(state, OWNER, REPO, crew, self.root)
            )
        self.assertEqual(svc.added, [slot.key])

    async def test_a_disable_revokes_every_slot_this_app_owns(self):
        """The walk is ``ctx.chat_slots.slots``: this app's own slots, each revoked
        whatever its key spells."""
        state = _FakeState()
        odd = _FakeSlot("issue-radar-not-a-crew-id")
        odd._trust = True
        theirs = _FakeSlot("chat-1", app="")
        theirs._trust = True
        state.slots.update({odd.key: odd, theirs.key: theirs})
        self.assertEqual(await cr.suspend_crews(state), 1)
        self.assertFalse(odd._trust)
        self.assertTrue(theirs._trust)

    async def test_a_shutdown_stops_the_crews_from_the_bound_dashboard_state(self):
        from backend import _host

        crew = _crew(self.root, unattended=True)
        state = _FakeState()
        slot = await cr.ensure_crew_session(state, OWNER, REPO, crew)
        self.assertTrue(_effectively_trusted(slot))
        svc = _FakeNudge([_FakeLoop("nl_0", slot.key)])
        _host.bound().http_app = {"state": state}
        with _nudges(svc):
            self.assertEqual(await cr.on_app_shutdown(), 1)
        self.assertFalse(_effectively_trusted(slot))
        self.assertFalse(svc.get_by_slot(slot.key).active)


#: The first line of the wake that carries a new crew's brief.
WAKE = "[crew wake: the brief]\n"


class TestABriefTooLongForTheLoopGoesAsATurn(_TmpPathCase, unittest.IsolatedAsyncioTestCase):
    """Kiro Crew arms no loop message over 8,000 characters, and the shipped brief is
    several times that. A new crew's brief goes once, as a wake of its own, and its loop
    is armed after it with the nudge alone."""

    def setUp(self):
        self.root = self._tmp_path / "radar-root"
        self.root.mkdir()
        reset_singleton()
        self.addCleanup(reset_singleton)

    async def _launch(self, crew, state, svc):
        """Launch *crew*: its slot, and the prompts that slot had been sent at each arm."""
        at_arm: list[list[str]] = []
        real_arm = svc.arm

        def _arm(slot_key: str, message: str) -> _FakeLoop:
            at_arm.append(list(state.slots[slot_key].prompts))
            return real_arm(slot_key, message)

        svc.arm = _arm  # type: ignore[method-assign]
        with _nudges(svc):
            slot = await cr.launch_crew(state, OWNER, REPO, crew, self.root)
            await _seam().drain()
        return slot, at_arm

    async def test_a_new_crew_gets_the_brief_as_its_first_turn_and_a_loop_under_the_cap(self):
        larger = cr.brief_text() + "\n" + "One more rule the crew follows. " * 2000
        for name, brief in (("Andromeda", cr.brief_text()), ("Bode", larger)):
            with self.subTest(brief=len(brief)), mock.patch.object(cr, "_brief_cache", brief):
                crew = _crew(self.root, name=name, unattended=True)
                state, svc = _FakeState(), _FakeNudge()
                slot, at_arm = await self._launch(crew, state, svc)
                loop = svc.get_by_slot(slot.key)
                self.assertIsNotNone(loop, "the loop was not armed")
                self.assertLessEqual(len(loop.message), HOST_NUDGE_MESSAGE_MAX)
                self.assertNotIn(cr.BRIEF_SENTINEL, loop.message)
                # The whole brief went once, ahead of the nudge the loop carries, as a
                # wake that started before the loop was armed.
                self.assertEqual(slot.prompts, [WAKE + brief + "\n\n---\n\n" + loop.message])
                self.assertEqual(at_arm, [slot.prompts])
                self.assertEqual(state.capped, [slot.key])
                self.assertTrue(cr.brief_is_present(slot.messages))
                # Every later prompt is the nudge alone, as the loop already carries it.
                self.assertEqual(
                    _compose(slot, OWNER, REPO, crew, self.root, state=state), loop.message
                )

    async def test_the_cap_counts_characters_the_way_kiro_crew_does(self):
        """A prompt exactly at the cap is armed whole, as before; one character over, the
        brief goes as a turn. ``é`` is two bytes in UTF-8, so a byte count would split
        a prompt Kiro Crew accepts."""
        sep = "\n\n---\n\n"
        for n, (filler, over) in enumerate(itertools.product("bé", (0, 1))):
            with self.subTest(filler=filler, over=over):
                crew = _crew(self.root, name=f"Crew {n}", unattended=True)
                nudge = cr.compose_nudge(_snapshot(OWNER, REPO, crew, self.root))
                fill = HOST_NUDGE_MESSAGE_MAX + over - len(sep) - len(nudge)
                brief = cr.BRIEF_SENTINEL + filler * (fill - len(cr.BRIEF_SENTINEL))
                prompt = brief + sep + nudge
                self.assertEqual(len(prompt), HOST_NUDGE_MESSAGE_MAX + over)
                if filler == "é":
                    self.assertGreater(len(prompt.encode("utf-8")), HOST_NUDGE_MESSAGE_MAX)
                state, svc = _FakeState(), _FakeNudge()
                with mock.patch.object(cr, "_brief_cache", brief):
                    slot, _ = await self._launch(crew, state, svc)
                loop = svc.get_by_slot(slot.key)
                self.assertIsNotNone(loop, "the loop was not armed")
                if over:
                    self.assertEqual((slot.prompts, loop.message), ([WAKE + prompt], nudge))
                else:
                    self.assertEqual((slot.prompts, loop.message), ([], prompt))

    async def test_a_crew_whose_session_holds_the_brief_arms_as_before(self):
        crew = _crew(self.root, unattended=True)
        state, svc = _FakeState(), _FakeNudge()
        slot = await cr.ensure_crew_session(state, OWNER, REPO, crew)
        slot.append("user", cr.brief_text() + "\n\n---\n\nan earlier nudge")
        await self._launch(crew, state, svc)
        self.assertEqual(slot.prompts, [])
        self.assertEqual(svc.messages, [_compose(slot, OWNER, REPO, crew, self.root, state=state)])

    async def test_a_refused_brief_turn_arms_nothing_and_the_next_pass_sends_it_once(self):
        crew = _crew(self.root, unattended=True)
        state, svc = _FakeState(), _FakeNudge()
        refused = RuntimeError("open() the slot first")
        with mock.patch.object(_seam(), "send", side_effect=refused):
            slot, _ = await self._launch(crew, state, svc)
        self.assertEqual(svc.added, [])
        self.assertFalse(cr.brief_is_present(slot.messages))
        for _ in range(2):  # the retry, then a pass that finds the crew armed
            with _nudges(svc):
                await cr.watchdog_cycle(state, OWNER, REPO, [crew], self.root)
                await _seam().drain()
        self.assertEqual(svc.added, [slot.key])
        self.assertEqual(len(slot.prompts), 1)
        self.assertTrue(slot.prompts[0].startswith(WAKE + cr.BRIEF_SENTINEL))
        self.assertNotIn(cr.BRIEF_SENTINEL, svc.get_by_slot(slot.key).message)

    async def test_a_running_turn_gets_no_queued_brief_and_the_pass_after_it_sends_one(self):
        """The wake drops rather than queues, so passes while a turn runs stack nothing."""
        crew = _crew(self.root, unattended=True)
        state, svc = _FakeState(), _FakeNudge()
        slot = await cr.ensure_crew_session(state, OWNER, REPO, crew)
        slot.running = True
        with _nudges(svc):
            await cr.watchdog_cycle(state, OWNER, REPO, [crew], self.root)
            await cr.watchdog_cycle(state, OWNER, REPO, [crew], self.root)
        self.assertEqual((slot.prompts, slot.queued, svc.added), ([], [], []))
        slot.running = False
        with _nudges(svc):
            await cr.watchdog_cycle(state, OWNER, REPO, [crew], self.root)
            await _seam().drain()
        self.assertEqual(len(slot.prompts), 1)
        self.assertEqual(svc.added, [slot.key])

    async def test_a_restart_after_the_brief_turn_arms_the_loop_without_a_second_brief(self):
        """The brief turn went and the arm did not land (AutoNudge stopped with the
        gateway). The saved transcript holds the brief, so the restarted watchdog arms
        the nudge alone."""
        crew = _crew(self.root, unattended=True)
        state, svc = _FakeState(), _FakeNudge()
        with _nudges(None):
            slot = await cr.launch_crew(state, OWNER, REPO, crew, self.root)
            await _seam().drain()
        self.assertEqual(len(slot.prompts), 1)
        restarted = _FakeState()
        restarted.saved[slot.key] = slot
        with _nudges(svc):
            await cr.watchdog_cycle(restarted, OWNER, REPO, [crew], self.root)
            await _seam().drain()
        self.assertIs(restarted.slots.get(slot.key), slot)
        self.assertEqual(len(slot.prompts), 1)
        self.assertEqual(svc.added, [slot.key])
        self.assertNotIn(cr.BRIEF_SENTINEL, svc.get_by_slot(slot.key).message)

    async def test_a_crew_paused_before_its_brief_turn_gets_no_turn_and_no_loop(self):
        crew = _crew(self.root, unattended=True)
        state, svc = _FakeState(), _FakeNudge()
        cs.update_crew(OWNER, REPO, crew["id"], {"paused_reason": "operator paused"}, self.root)
        with _nudges(svc):
            # ``crew`` is the caller's record, read before the pause landed.
            slot = await cr.launch_crew(state, OWNER, REPO, crew, self.root)
        self.assertEqual((slot.prompts, svc.added), ([], []))
        self.assertFalse(_effectively_trusted(slot))

    async def test_operator_text_that_quotes_the_sentinel_starts_no_turn(self):
        """Only a brief the prompt leads with goes as a wake. An extra prompt that quotes
        the brief's first line, in a prompt over the cap, is refused as on main."""
        extra = cr.BRIEF_SENTINEL + "x" * HOST_NUDGE_MESSAGE_MAX
        crew = _crew(self.root, unattended=True, extra_prompt=extra)
        state, svc = _FakeState(), _FakeNudge()
        slot = await cr.ensure_crew_session(state, OWNER, REPO, crew)
        slot.append("user", cr.brief_text() + "\n\n---\n\nan earlier nudge")
        for _ in range(2):
            with _nudges(svc):
                await cr.watchdog_cycle(state, OWNER, REPO, [crew], self.root)
                await _seam().drain()
        self.assertEqual((slot.prompts, svc.added), ([], []))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
