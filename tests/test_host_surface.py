"""``backend/_host.py``: every public seam fails closed, and the SDK names resolve.

The app reaches the gateway through the App Kit context it is handed and the backend
SDK only. Each reach has an answer for a gateway that does not offer it, and that
answer is never MORE permissive than the host: no owner gate refuses everyone, no
scrubber masks the whole string, no enabled switch reads as disabled, no admission
admits nothing, no fail-closed audit refuses the action, no SDK name refuses the
operation that needed it, no config view reads as empty.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from backend import _host
from harness import make_ctx


def _json(resp):
    return resp.status, json.loads(resp.body.decode("utf-8"))


def _no_sdk():
    """The backend SDK package absent, as on a gateway that predates it."""
    return mock.patch.object(_host, "_sdk_module", return_value=None)


def _old_sdk(**names):
    """An SDK below the level this app requires, carrying *names*."""
    module = SimpleNamespace(SDK_LEVEL=_host.REQUIRED_SDK_LEVEL - 1, **names)
    return mock.patch.object(_host, "_sdk_module", return_value=module)


class TestTheOwnerGate(unittest.TestCase):
    def test_without_the_seam_every_caller_is_refused(self) -> None:
        _host.bind(make_ctx(require_owner=None))
        resp = asyncio.run(
            _host.require_owner_dashboard_request(
                make_mocked_request("POST", "/x"), "issue_radar.connect"
            )
        )
        self.assertEqual(
            _json(resp), (403, {"error": "owner authorization required", "code": "owner_only"})
        )

    def test_the_seam_gets_the_bare_verb(self) -> None:
        seen = []

        async def gate(request, operation):
            seen.append(operation)
            return None

        _host.bind(make_ctx(require_owner=gate))
        self.assertIsNone(
            asyncio.run(
                _host.require_owner_dashboard_request(
                    make_mocked_request("GET", "/x"), "issue_radar.pull_merge"
                )
            )
        )
        self.assertEqual(seen, ["pull_merge"])

    def test_the_hosts_refusal_is_returned_unchanged(self) -> None:
        sentinel = object()

        async def gate(request, operation):
            return sentinel

        _host.bind(make_ctx(require_owner=gate))
        self.assertIs(
            asyncio.run(
                _host.require_owner_dashboard_request(make_mocked_request("GET", "/x"), "connect")
            ),
            sentinel,
        )


class TestOutboundScrub(unittest.TestCase):
    def test_the_hosts_scrubber_masks_a_credential(self) -> None:
        from kiro_crew.testing.synthetic_credentials import github_classic

        secret = github_classic(seed=141)
        out = _host.scrub_text(f"token {secret} here")
        self.assertNotIn(secret, out)

    def test_no_scrubber_masks_the_whole_string(self) -> None:
        _host.bind(make_ctx(scrub=None))
        self.assertEqual(_host.scrub_text("anything at all"), "[REDACTED]")

    def test_a_scrubber_that_raises_masks_the_whole_string(self) -> None:
        broken = mock.MagicMock()
        broken.outbound.side_effect = RuntimeError("policy load failed")
        _host.bind(make_ctx(scrub=broken))
        with self.assertLogs("kirocrew.app.issue-radar", "WARNING"):
            self.assertEqual(_host.scrub_text("anything"), "[REDACTED]")

    def test_a_scrubber_with_no_text_masks_the_whole_string(self) -> None:
        odd = mock.MagicMock()
        odd.outbound.return_value = object()
        _host.bind(make_ctx(scrub=odd))
        self.assertEqual(_host.scrub_text("anything"), "[REDACTED]")

    def test_the_tuple_forms_keep_the_built_ins_call_shape(self) -> None:
        self.assertEqual(_host.redact_credentials("plain"), ("plain", []))
        self.assertEqual(_host.redact_exfiltration_urls("plain"), ("plain", []))
        self.assertEqual(_host.redact(""), "")


class TestTheContextSeams(unittest.TestCase):
    """``seam`` answers ``None`` for anything it cannot vouch for; callers refuse."""

    def test_an_unbound_context_offers_nothing(self) -> None:
        _host.unbind()
        self.assertIsNone(_host.seam("lifecycle"))
        self.assertIsNone(_host.github_cli())
        self.assertEqual(
            _host.capability_issues(), ["no App Kit context is bound (register_routes has not run)"]
        )
        with self.assertRaises(_host.HostCapabilityMissing):
            _host.require_seam("lifecycle")

    def test_a_context_below_the_required_level_offers_nothing(self) -> None:
        ctx = make_ctx(sdk_level=_host.REQUIRED_SDK_LEVEL - 1)
        _host.bind(ctx)
        self.assertIsNotNone(ctx.lifecycle)
        for name in ("lifecycle", "chat_slots", "github_cli", "auto_approve"):
            with self.subTest(seam=name):
                self.assertIsNone(_host.seam(name))
        self.assertFalse(_host.is_app_enabled())
        self.assertFalse(asyncio.run(_host.admitted()))
        issues = _host.capability_issues()
        self.assertEqual(len(issues), 1)
        self.assertIn(f"needs level {_host.REQUIRED_SDK_LEVEL}", issues[0])

    def test_a_seam_whose_property_raises_is_not_offered(self) -> None:
        class _Ctx(type(make_ctx())):
            @property
            def turns(self):
                raise RuntimeError("not ready")

        _host.bind(_Ctx())
        self.assertIsNone(_host.turns())

    def test_a_missing_seam_is_named_in_health(self) -> None:
        _host.bind(make_ctx(github_cli=None))
        issues = _host.capability_issues()
        self.assertIn("ctx.github_cli: the gateway does not provide it to issue-radar", issues)

    def test_the_enabled_switch_is_the_lifecycle_seams(self) -> None:
        lifecycle = SimpleNamespace(is_enabled=lambda: True)
        _host.bind(make_ctx(lifecycle=lifecycle))
        self.assertTrue(_host.is_app_enabled())
        self.assertTrue(_host.is_app_enabled("issue-radar"))
        self.assertFalse(_host.is_app_enabled("other-app"))

    def test_an_unreadable_switch_reads_as_disabled(self) -> None:
        def _broken():
            raise OSError("installed.json unreadable")

        _host.bind(make_ctx(lifecycle=SimpleNamespace(is_enabled=_broken)))
        with self.assertLogs("kirocrew.app.issue-radar", "WARNING"):
            self.assertFalse(_host.is_app_enabled())
        _host.bind(make_ctx(lifecycle=None))
        self.assertFalse(_host.is_app_enabled())

    def test_admission_admits_only_what_the_seam_admits(self) -> None:
        seen = []

        async def admit(check, *, timeout):
            seen.append(timeout)
            return SimpleNamespace(admitted=True)

        _host.bind(make_ctx(lifecycle=SimpleNamespace(admit=admit)))
        self.assertTrue(asyncio.run(_host.admitted(timeout=3.0)))
        self.assertEqual(seen, [3.0])

        async def refuse(check, *, timeout):
            return SimpleNamespace(admitted=False, timed_out=True)

        _host.bind(make_ctx(lifecycle=SimpleNamespace(admit=refuse)))
        self.assertFalse(asyncio.run(_host.admitted()))

        async def broken(check, *, timeout):
            raise RuntimeError("lock gone")

        _host.bind(make_ctx(lifecycle=SimpleNamespace(admit=broken)))
        with self.assertLogs("kirocrew.app.issue-radar", "WARNING"):
            self.assertFalse(asyncio.run(_host.admitted()))

    def test_the_hosts_lifecycle_seam_admits_an_enabled_app(self) -> None:
        with mock.patch("kiro_crew.apps.manager.is_app_enabled", return_value=True):
            self.assertTrue(asyncio.run(_host.admitted()))
        with mock.patch("kiro_crew.apps.manager.is_app_enabled", return_value=False):
            self.assertFalse(asyncio.run(_host.admitted()))

    def test_the_lists_answer_503_without_their_seam(self) -> None:
        request = make_mocked_request("GET", "/x")
        for fn in (_host.model_list, _host.agent_roster):
            with self.subTest(fn=fn.__name__):
                status, body = _json(asyncio.run(fn(request)))
                self.assertEqual(status, 503)
                self.assertEqual(body["code"], "host_unavailable")

    def test_the_lists_are_the_seams_answer_to_the_same_request(self) -> None:
        answer = web.json_response({"models": []})
        seen = []

        async def model_list(request):
            seen.append(request)
            return answer

        _host.bind(make_ctx(model_list=model_list, agent_roster=model_list))
        request = make_mocked_request("GET", "/x")
        self.assertIs(asyncio.run(_host.model_list(request)), answer)
        self.assertIs(asyncio.run(_host.agent_roster(request)), answer)
        self.assertEqual(seen, [request, request])

    def test_no_token_and_no_origin_without_their_seams(self) -> None:
        self.assertEqual(asyncio.run(_host.app_token()), "")
        self.assertEqual(_host.gateway_origin(), "")

        async def broken():
            raise RuntimeError("secret store unreadable")

        _host.bind(make_ctx(app_token=broken, gateway_origin=lambda: 7))
        with self.assertLogs("kirocrew.app.issue-radar", "WARNING"):
            self.assertEqual(asyncio.run(_host.app_token()), "")
        self.assertEqual(_host.gateway_origin(), "")

        async def token():
            return "tok"

        _host.bind(make_ctx(app_token=token, gateway_origin=lambda: "http://127.0.0.1:5"))
        self.assertEqual(asyncio.run(_host.app_token()), "tok")
        self.assertEqual(_host.gateway_origin(), "http://127.0.0.1:5")

    def test_the_dashboard_state_is_only_ever_the_holders(self) -> None:
        state = object()
        app = web.Application()
        app["state"] = state
        request = make_mocked_request("GET", "/x", app=app)
        self.assertIs(_host.dashboard_state(request), state)
        _host.bind(make_ctx(http_app=app))
        self.assertIs(_host.dashboard_state(), state)
        _host.bind(make_ctx())
        self.assertIsNone(_host.dashboard_state())
        _host.bind(make_ctx(http_app=web.Application()))
        self.assertIsNone(_host.dashboard_state())


class TestTheAudit(unittest.TestCase):
    def test_no_seam_is_a_warning_not_a_failure(self) -> None:
        _host.bind(make_ctx(audit=None))
        with self.assertLogs("kirocrew.app.issue-radar", "WARNING"):
            _host.audit("glab_run", "ok")

    def test_a_best_effort_write_that_raises_is_swallowed(self) -> None:
        sink = mock.MagicMock()
        sink.record.side_effect = OSError("disk full")
        _host.bind(make_ctx(audit=sink))
        with self.assertLogs("kirocrew.app.issue-radar", "WARNING"):
            _host.audit("glab_run", "ok")

    def test_the_fail_closed_write_refuses_without_a_seam(self) -> None:
        _host.bind(make_ctx(audit=None))
        with self.assertRaises(_host.AuditUnavailable):
            _host.audit_or_raise("glab_run", "invoked")
        _host.bind(make_ctx(audit=SimpleNamespace(record=lambda *a, **k: None)))
        with self.assertRaises(_host.AuditUnavailable):
            _host.audit_or_raise("glab_run", "invoked")

    def test_the_fail_closed_write_refuses_when_the_row_did_not_land(self) -> None:
        sink = mock.MagicMock()
        sink.record_or_raise.side_effect = OSError("log unwritable")
        _host.bind(make_ctx(audit=sink))
        with self.assertRaises(_host.AuditUnavailable):
            _host.audit_or_raise("az_run", "invoked", resources="az devops invoke")

    def test_a_writer_the_gateway_did_not_name_refuses(self) -> None:
        from kiro_crew.apps.audit_sdk import AuditSDK

        _host.bind(make_ctx(audit=AuditSDK("issue-radar")))
        with self.assertRaises(_host.AuditUnavailable):
            _host.audit_or_raise("az_run", "invoked")

    def test_the_gateway_named_writer_lands_the_row(self) -> None:
        sink = mock.MagicMock()
        _host.bind(make_ctx(audit=sink))
        _host.audit_or_raise("az_run", "invoked", resources="az devops invoke", error="")
        sink.record_or_raise.assert_called_once_with(
            "az_run", "invoked", resources="az devops invoke", error=""
        )


class TestTheBackendSdkFailsClosed(unittest.TestCase):
    def test_a_missing_package_refuses_every_function(self) -> None:
        with _no_sdk():
            for fn in (
                _host.minimal_env,
                _host.atomic_write,
                _host.read_bytes_nofollow,
                _host.vetted_executable,
                _host.provider_executable_candidates,
                _host.apply_session_bus_address,
            ):
                with self.subTest(fn=repr(fn)):
                    with self.assertRaises(_host.HostCapabilityMissing):
                        fn()

    def test_an_sdk_below_the_required_level_is_not_used(self) -> None:
        with _old_sdk(minimal_env=lambda **_k: {"PATH": "/bin"}):
            self.assertIsNone(_host.sdk("minimal_env"))
            with self.assertRaises(_host.HostCapabilityMissing):
                _host.minimal_env()
            issues = _host.capability_issues()
        self.assertTrue(any("needs " + str(_host.REQUIRED_SDK_LEVEL) in i for i in issues), issues)

    def test_a_missing_namespace_name_refuses_and_an_unknown_one_is_an_attribute_error(
        self,
    ) -> None:
        with _no_sdk():
            with self.assertRaises(_host.HostCapabilityMissing):
                _host.platform_compat.file_lock
        with self.assertRaises(AttributeError):
            _host.platform_compat.no_such_name_anywhere
        self.assertFalse(hasattr(_host.platform_compat, "no_such_name_anywhere"))

    def test_the_config_views_answer_nothing_without_the_sdk(self) -> None:
        with _no_sdk():
            self.assertEqual(_host.gitlab_hosts(), frozenset())
            self.assertEqual(_host.ui_language(), "")
            self.assertEqual(_host.normalize_ui_language_tag("de"), "")
            self.assertFalse(_host.is_model_picker_id("auto"))

    def test_a_config_view_that_raises_answers_nothing(self) -> None:
        def _boom(*_a, **_k):
            raise RuntimeError("config unreadable")

        module = SimpleNamespace(
            SDK_LEVEL=_host.REQUIRED_SDK_LEVEL,
            gitlab_hosts=_boom,
            ui_language=_boom,
            normalize_ui_language_tag=_boom,
            is_model_picker_id=_boom,
        )
        with mock.patch.object(_host, "_sdk_module", return_value=module):
            with self.assertLogs("kirocrew.app.issue-radar", "WARNING"):
                self.assertEqual(_host.gitlab_hosts(), frozenset())
            self.assertEqual(_host.ui_language(), "")
            self.assertEqual(_host.normalize_ui_language_tag("de"), "")
            self.assertFalse(_host.is_model_picker_id("auto"))

    def test_without_the_path_redactor_the_whole_string_is_masked(self) -> None:
        with _no_sdk():
            self.assertEqual(_host.redact_local_paths("/home/someone/x"), ("[REDACTED]", []))
            self.assertEqual(_host.redact_local_paths(""), ("", []))

    def test_an_absent_exception_type_never_matches(self) -> None:
        with _no_sdk():
            absent = _host.file_too_large_error()
        self.assertIs(absent, _host._AbsentHostError)
        try:
            raise ValueError("x")
        except absent:  # pragma: no cover - must not match
            self.fail("matched")
        except ValueError:
            pass

    def test_the_names_resolve_on_the_pinned_host(self) -> None:
        from kiro_crew.apps import backend_sdk

        self.assertGreaterEqual(_host.sdk_package_level(), _host.REQUIRED_SDK_LEVEL)
        for name in _host.REQUIRED_SDK_NAMES:
            with self.subTest(name=name):
                self.assertIs(_host.sdk(name), getattr(backend_sdk, name))
        self.assertIs(_host.file_too_large_error(), backend_sdk.FileTooLargeError)
        self.assertEqual(_host.capability_issues(), ["ctx.turns: the gateway does not provide it to issue-radar"])

    def test_a_vetted_executable_refusal_is_none(self) -> None:
        self.assertIsNone(_host.vetted_executable("relative/glab"))
        self.assertIsInstance(_host.provider_executable_candidates("glab"), tuple)
        self.assertEqual(_host.provider_executable_candidates("../glab"), ())


class TestTheDataDirectory(unittest.TestCase):
    def test_it_is_the_contexts_and_is_created_owner_only(self) -> None:
        """Under the data home (where the gateway puts ``ctx.data_dir``) the SDK's
        ``ensure_owner_only_dir`` makes every new directory ``0700``, as the built-in's
        ``app_data_dir`` did."""
        from kiro_crew.config.paths import data_home

        ctx = make_ctx()
        _host.bind(ctx)
        target = data_home() / "apps" / "issue-radar" / "data"
        self.assertEqual(_host.app_data_dir("issue-radar"), target)
        self.assertTrue(target.is_dir())
        self.assertEqual(_host.app_dir("issue-radar"), target.parent)
        self.assertEqual(_host.data_home(), data_home())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o700)

    def test_without_the_sdk_nothing_is_created(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "a" / "b"
            _host.bind(make_ctx(data_dir=target))
            with _no_sdk(), self.assertRaises(_host.HostCapabilityMissing):
                _host.app_data_dir()
            self.assertFalse(target.exists())

    def test_another_apps_name_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            _host.app_data_dir("other-app")
        with self.assertRaises(ValueError):
            _host.app_dir("other-app")

    def test_no_context_is_refused_rather_than_guessed(self) -> None:
        _host.unbind()
        for fn in (_host.app_data_dir, _host.app_dir, _host.data_home):
            with self.subTest(fn=fn.__name__):
                with self.assertRaises(_host.HostCapabilityMissing):
                    fn()


class TestTheWorkerGrants(unittest.TestCase):
    def test_without_the_seam_nothing_is_granted(self) -> None:
        _host.bind(make_ctx(auto_approve=None))
        grants = _host.worker_grants()
        slot = SimpleNamespace(key="issue-radar-crew-1")
        with self.assertLogs("kirocrew.app.issue-radar", "INFO"):
            self.assertFalse(grants.hold(slot, "crew-1", ttl_secs=60))
        self.assertFalse(grants.holds(slot, "crew-1"))
        self.assertFalse(grants.release("crew-1", slot))
        self.assertFalse(grants.release_slot(slot))
        self.assertEqual(grants.scope("crew-1"), "app:issue-radar:grant:crew-1:autoapprove")
        with self.assertRaises(ValueError):
            grants.scope("bad name")


def test_string_field_error_refuses_only_non_text():
    assert _host.string_field_error("url", "x") is None
    resp = _host.string_field_error("url", 1)
    assert _json(resp) == (400, {"error": "url must be a string", "code": "invalid_field_type"})


@pytest.mark.parametrize(
    "op,expected",
    [("issue_radar.connect", "connect"), ("pull_merge", "pull_merge"), ("issue_radar.", "")],
)
def test_the_legacy_prefix_is_stripped_once(op, expected):
    seen = []

    async def gate(request, operation):
        seen.append(operation)

    _host.bind(make_ctx(require_owner=gate))
    asyncio.run(_host.require_owner_dashboard_request(make_mocked_request("GET", "/x"), op))
    assert seen == [expected]


class TestTheCrewLedgerVocabulary(unittest.TestCase):
    """The crew ledger's vocabulary is the app's own now (``backend/crew_vocab.py``).

    Kiro Crew declared the same values while it validated the built-in's
    ``radar/recorded`` entry, and the entries the built-in already wrote carry them, so
    while the pinned host still declares them they must be equal: the app's fold reads
    those entries with these sets. The text clamp must equal the record tool's own cap.
    """

    _NAMES = (
        "RADAR_PHASES",
        "RADAR_TERMINAL_PHASES",
        "RADAR_TTL_ACTIVE_PHASES",
        "RADAR_EDITING_PHASES",
        "RADAR_EVENT_KINDS",
        "RADAR_CREW_LEVEL_EVENT_KIND",
        "RADAR_SKIP_SCOPES",
        "RADAR_DEFAULT_SKIP_SCOPE",
        "RADAR_CLEARABLE_FIELDS",
        "RADAR_CI_KEYS",
        "RADAR_CI_BOUNDS",
        "RADAR_LABELS_LIMIT",
        "RADAR_NUMBER_BOUNDS",
    )

    def test_the_apps_vocabulary_equals_the_one_core_still_declares(self) -> None:
        from backend import crew_vocab

        entry_types = pytest.importorskip("kiro_crew.crew_log.entry_types")
        if not hasattr(entry_types, "RADAR_ENTRY_TYPE"):
            self.skipTest("the pinned host no longer declares the radar vocabulary")
        self.assertEqual(crew_vocab.LEGACY_ENTRY_TYPE, entry_types.RADAR_ENTRY_TYPE)
        for name in self._NAMES:
            with self.subTest(name=name):
                self.assertEqual(getattr(crew_vocab, name), getattr(entry_types, name))

    def test_the_fold_limits_equal_the_ones_core_folded_with(self) -> None:
        from backend import crew_vocab

        projection_radar = pytest.importorskip("kiro_crew.crew_log.projection_radar")
        for name in (
            "RADAR_EVENT_LIMIT",
            "RADAR_PHASE_LINE_LIMIT",
            "RADAR_TRIED_LIMIT",
            "RADAR_ITEM_LIMIT",
            "RADAR_SKIP_LIMIT",
            "RADAR_TEXT_LIMIT",
            "RADAR_SCHEMA_VERSION",
        ):
            with self.subTest(name=name):
                self.assertEqual(getattr(crew_vocab, name), getattr(projection_radar, name))

    def test_the_text_clamp_is_the_record_tools_text_cap(self) -> None:
        from issue_radar_agent_tools_helpers import RECORD_TOOL, shipped

        from backend import crew_vocab
        from kiro_crew.apps import app_agent_tools

        specs = {f.name: f for f in app_agent_tools.build_tool_schema(shipped(RECORD_TOOL)).fields}
        for name in ("next", "decision", "why", "tried_approach", "tried_rejected_because"):
            with self.subTest(field=name):
                self.assertEqual(specs[name].max_len, crew_vocab.RADAR_TEXT_LIMIT)
