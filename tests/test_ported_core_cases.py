"""Issue Radar's cases from Kiro Crew test files that also cover core.

Each block below is copied from the named Kiro Crew file (``test/<file>`` at the
commit ``PORTING.md`` names), where it exercised this app beside core code. The
core cases of those files stay in Kiro Crew. Only the import of the app moved
(``backend`` is ``backend`` here).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
import threading
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from chat_test_helpers import _make_state
from windows_sim import read_sharing_violation

from kiro_crew import atomic_write as aw
from kiro_crew import autonudge, github_runner, platform_compat
from kiro_crew import github_runner as runner
from kiro_crew.autonudge import AutoNudgeService, NudgeAdmissionRefused
from kiro_crew.config.paths import config_dir
from kiro_crew.dashboard import chat_handlers as handlers

from backend import crew_runtime
from backend import gitlab_client as gl


# ── test/test_github_runner.py (TestOneHome) ──────────────────────────────────
#
# The built-in re-exported the runner's parser and error class; an installed app
# cannot import them, so the app restates the parser (``backend.github_repo_url``)
# and owns the class (``backend.errors``). These hold the restatement to one home
# in the app, and to the runner's answers.


class TestOneHome:
    def test_github_client_url_parser_is_the_apps_one_function(self):
        from backend import github_client, github_repo_url

        assert github_client.parse_github_repo_url is github_repo_url.parse_github_repo_url

    def test_repo_url_error_is_one_class_across_layers(self):
        from backend import errors, github_client, github_repo_url

        assert github_client.RepoUrlError is errors.RepoUrlError
        assert github_repo_url.RepoUrlError is errors.RepoUrlError
        with pytest.raises(errors.RepoUrlError):
            github_client.parse_github_repo_url("https://evil.example/o/r")

    @pytest.mark.parametrize(
        "link",
        [
            "https://github.com/kirodotdev/KiroCrew",
            "https://www.github.com/o/r.git",
            "https://GitHub.com/o/r/issues/1",
            "  https://github.com/a-b/c.d_e  ",
            "https://github.com/" + "a" * 39 + "/" + "r" * 100,
            "https://github.com/" + "a" * 40 + "/r",
            "https://github.com/o/" + "r" * 101,
            "https://github.com/o",
            "https://github.com/../r",
            "https://github.com/o/..",
            "https://github.com/o/r%0a",
            "https://github.com/o\n/r",
            "https://evil.example/o/r",
            "http://gitlab.com/o/r",
            "",
        ],
    )
    def test_the_restated_parser_answers_as_the_runner_does(self, link):
        from backend import errors, github_client

        try:
            want = runner.parse_github_repo_url(link)
        except runner.RepoUrlError:
            want = None
        try:
            got = github_client.parse_github_repo_url(link)
        except errors.RepoUrlError:
            got = None
        assert got == want


# ── src/kiro_crew/apps/builtins/issue_radar/tests/test_core_parity.py ──────────
#
# This app's three agent tools are declared in its ``app.json`` and served by its own
# ``agent-tools`` route; the host reads them from the manifest under the app's id, and
# no core table keys them.

_AGENT_TOOLS = frozenset(
    {"issue_radar_crew_read", "issue_radar_crew_record", "issue_radar_record_investigation"}
)


def test_the_manifest_declares_the_tools_this_app_serves_under_its_own_id():
    from issue_radar_agent_tools_helpers import declared_here
    from kiro_crew.mcp_tools import app_tools

    from backend import agent_tools, store

    declared = {t.name: t for t in declared_here()}
    assert set(declared) == _AGENT_TOOLS == set(agent_tools.TOOLS)
    assert {t.app for t in declared.values()} == {store.APP_NAME}
    assert {t.route for t in declared.values()} == {"agent-tools"}
    # No core table keys them: every tool name the core serves itself.
    assert _AGENT_TOOLS.isdisjoint(app_tools._core_tool_names())


# ── test/test_read_json_or_signal.py ──────────────────────────────────────────


@pytest.fixture
def _read_degrade_fresh(monkeypatch):
    monkeypatch.setattr(aw, "_REPLACE_BACKOFF_SECONDS", 0)
    monkeypatch.setattr(aw, "_READ_DEGRADE_SEEN", aw.OrderedDict())


@pytest.mark.usefixtures("_read_degrade_fresh")
def test_converted_site_read_signals_emits_the_degrade(tmp_path, monkeypatch, caplog):
    """issue_radar ``read_signals`` (site 14) now signals a read-degrade.

    Before this change its ``except (OSError, json.JSONDecodeError): return {}``
    folded the Windows sharing-violation window into the same silent ``{}`` a
    genuinely absent cache returns.
    """
    from backend import crew_runtime

    monkeypatch.setattr(platform_compat, "IS_WINDOWS", True)
    monkeypatch.setattr(aw, "on_event_loop", lambda: True)
    path = crew_runtime.signals_path("o", "r", tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema": crew_runtime.SIGNALS_SCHEMA, "items": {}}), "utf-8")

    with caplog.at_level(logging.WARNING, logger=crew_runtime.logger.name):
        with read_sharing_violation(match=path.name, times=10_000):
            result = crew_runtime.read_signals("o", "r", tmp_path)

    assert result == {}  # unchanged fallback
    recs = [r for r in caplog.records if r.name == crew_runtime.logger.name]
    assert len(recs) == 1
    assert "outcome=default_returned" in recs[0].getMessage()


# ── test/test_owner_only_files.py ─────────────────────────────────────────────


def _mode(path: Path | str) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


def _readable_by_others(root: Path) -> list[str]:
    """Every file or directory under *root* with a group/other bit, links excluded."""
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            path = Path(dirpath, name)
            st = os.lstat(path)
            if stat.S_ISLNK(st.st_mode):
                continue
            if stat.S_IMODE(st.st_mode) & 0o077:
                found.append(f"{oct(stat.S_IMODE(st.st_mode))} {path.relative_to(root)}")
    return found


@pytest.fixture
def home():
    """The test's (isolated) data home, created the way production creates it, umask 022."""
    previous = os.umask(0o022)
    try:
        yield config_dir()
    finally:
        os.umask(previous)


@pytest.mark.skipif(not platform_compat.IS_POSIX, reason="POSIX mode bits")
def test_the_issue_radar_config_lock_is_owner_only(home: Path) -> None:
    from backend import store_repos

    with store_repos._config_lock():
        pass

    assert _mode(store_repos.data_dir() / "config.json.lock") == 0o600
    assert _readable_by_others(home) == []


# ── test/test_crew_log_routes_dispatch_fence.py ───────────────────────────────


@pytest.mark.parametrize(
    "refusal",
    [
        "work_ledger",
        "mcp_ledger",
    ],
)
def test_every_crew_log_off_refusal_names_the_env_file_the_gateway_reads(
    monkeypatch, tmp_path, refusal
):
    """The same file, spelled once, in every place that tells an operator to edit it."""
    import importlib
    import inspect

    from kiro_crew import session_ledger
    from kiro_crew.dashboard.handlers import work_ledger
    from kiro_crew.mcp_tools import ledger as mcp_ledger

    # The crew store has no crew-log-off refusal of its own any more: its append goes
    # through ctx.chat_slots, which answers crew_log_unavailable itself.
    module = {
        "session_ledger": session_ledger,
        "work_ledger": work_ledger,
        "mcp_ledger": mcp_ledger,
    }[refusal]
    source = inspect.getsource(module)
    if refusal == "work_ledger":  # a mirror facade: code is in its owners
        source += "".join(inspect.getsource(importlib.import_module(o)) for o in module._OWNERS)
    assert "~/.kiro/crew/.env" not in source
    assert "env_file_display()" in source


# ── test/test_slot_close_nudge_race.py ────────────────────────────────────────

NAME = "chat-1-1785"


class _Req:
    """Minimal stand-in for the aiohttp request the delete handler reads.

    The race tests drive the handler directly rather than through a client: the
    interleaving has to be scheduled deterministically, and the client's own
    awaits would let the expiring timer run before the handler even started.
    """

    def __init__(self, state, slot: str) -> None:
        self.app = {"state": state}
        self.match_info = {"slot": slot}
        # Read at CONSTRUCTION, not at call time: a replacement minted later in the
        # test must not retroactively change what this request asked to archive.
        live = getattr(state, "_slots", {}).get(slot)
        self.query = {"incarnation": getattr(live, "_dashboard_card_identity", "")} if live else {}

    def get(self, key: str, default: str = "") -> str:
        del key
        return default


def _state_with_slot(tmp_path, name: str = NAME):
    state = _make_state(tmp_path)
    slot = state.get_or_create_slot(name)
    slot.append("user", "watch the PR")
    slot.append("assistant", "watching")
    slot.drain()
    return state


async def _service(tmp_path, monkeypatch, on_fire=None) -> AutoNudgeService:
    """A real AutoNudgeService registered as the process-wide instance.

    Real, not a mock: the ordering this suite asserts lives in the service's own
    remove/timer bookkeeping, and a mock would assert nothing about it.
    """
    svc = AutoNudgeService(base_dir=tmp_path, on_fire=on_fire)
    monkeypatch.setattr(autonudge, "_INSTANCE", svc)
    return svc


@pytest.mark.asyncio
async def test_issue_radar_arm_queued_behind_final_retirement_is_refused(
    tmp_path, monkeypatch
) -> None:
    """A crew launch racing the close of its slot arms nothing on the closed slot.

    The arm goes through ``ctx.chat_slots.arm_nudge``, the chokepoint that commits only
    while the slot is still the live, open slot under its key; a launch whose arm lands
    behind the close's final retirement is refused there and leaves no loop.
    """
    key = "issue-radar-c_00000001"
    state = _state_with_slot(tmp_path, key)
    slot = state._slots[key]
    slot._app = "issue-radar"
    svc = await _service(tmp_path, monkeypatch)
    hook_entered = asyncio.Event()
    release_hook = asyncio.Event()

    async def _hook(_app: str, _slot_key: str) -> bool:
        hook_entered.set()
        await release_hook.wait()
        return True

    monkeypatch.setattr("kiro_crew.apps.teardown.notify_slot_closed", _hook)
    monkeypatch.setattr(crew_runtime, "ensure_crew_session", AsyncMock(return_value=slot))
    monkeypatch.setattr(
        crew_runtime,
        "compose_turn_prompt_async",
        AsyncMock(return_value="replacement arm"),
    )
    write_entered = threading.Event()
    release_write = threading.Event()
    original_write = svc._write_state

    def _stall_empty_write(payload: dict[str, object]) -> None:
        if not payload["loops"]:
            write_entered.set()
            assert release_write.wait(timeout=5)
        original_write(payload)

    monkeypatch.setattr(svc, "_write_state", _stall_empty_write)
    close = asyncio.create_task(handlers.api_chat_slot_delete(_Req(state, key)))
    await hook_entered.wait()
    await svc.add(key, "mid-hook arm", idle_secs=300)
    release_hook.set()
    assert await asyncio.to_thread(write_entered.wait, 5)
    launch = asyncio.create_task(
        crew_runtime.launch_crew(
            state,
            "owner",
            "repo",
            {"id": "c_00000001", "slot_key": key},
            tmp_path,
        )
    )
    try:
        release_write.set()
        response = await close
        launch_result = await asyncio.gather(launch, return_exceptions=True)

        assert response.status == 200
        assert key not in state._slots
        assert not isinstance(launch_result[0], BaseException) or isinstance(
            launch_result[0], (NudgeAdmissionRefused, PermissionError)
        )
        assert svc.get_by_slot(key) is None
    finally:
        release_hook.set()
        release_write.set()
        for task in (launch, close):
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        svc.stop()


# ── test/test_provider_cli_invoked_name.py ────────────────────────────────────

# bash where it exists: a `/bin/sh` that is a launcher for another shell may not
# hand the name it was called by on to that shell.
_SHELL = Path("/bin/bash") if Path("/bin/bash").exists() else Path("/bin/sh")
_needs_a_plain_shell = pytest.mark.skipif(
    _SHELL.resolve().name == "busybox",
    reason="a busybox shell dispatches on the link name itself",
)

# The command name as a multicall binary derives it: the basename of argv[0].
_REPORT_NAME = 'printf "%s\\n" "${0##*/}"'
_REPORT_NAME_JSON = 'printf \'{"tool": "%s"}\' "${0##*/}"'


@pytest.fixture(autouse=True)
def _hermetic_resolution(_floor_monkeypatch):
    for name in (
        github_runner.GH_BIN_ENV,
        github_runner.GH_PREVALIDATED_ENV,
        github_runner.STRICT_PROVIDER_BIN_ENV,
        "KIROCREW_GLAB_BIN",
        "KIROCREW_ISSUE_RADAR_GLAB",
    ):
        _floor_monkeypatch.delenv(name, raising=False)
    _floor_monkeypatch.setattr(github_runner, "_RESOLVE_CACHE", {})
    _floor_monkeypatch.setattr(github_runner, "_REPORTED_RESOLVED_LAUNCHES", set())
    _floor_monkeypatch.setattr(github_runner, "agent_writable_roots", lambda: ())
    # The rule applies where an ACL's write shows in the mode bits. Pinning that
    # answer runs these layouts the same on every POSIX host;
    # TestWhereAnACLCanHideAWriter covers the other answer.
    _floor_monkeypatch.setattr(github_runner, "_acl_writes_show_in_mode_bits", lambda: True)


def _model_ownership(
    monkeypatch,
    *,
    user_owned: tuple[Path, ...],
    shared: tuple[Path, ...] = (),
    sticky: tuple[Path, ...] = (),
    foreign_links: tuple[Path, ...] = (),
) -> None:
    """Answer the ownership walk from a model: anything at or under a
    *user_owned* path is the gateway user's, anything at or under a *shared*
    path is root's but writable by a group the gateway user is not in, each
    *sticky* directory itself is a root-owned temp dir every account may add
    entries to, each of *foreign_links* is a symlink another account owns, and
    everything else is root's alone."""
    owned = tuple(path.resolve() for path in user_owned)
    others = tuple(path.resolve() for path in shared)
    temp_dirs = tuple(path.resolve() for path in sticky)
    foreign = tuple(link.parent.resolve() / link.name for link in foreign_links)

    def under(path: Path, roots: tuple[Path, ...]) -> bool:
        return any(path == root or root in path.parents for root in roots)

    def check(path: Path, *, label: str, uid: int, strict: bool) -> None:
        if strict and under(path, owned):
            raise ValueError(f"{label} is not root-owned")
        if strict and under(path, others):
            raise ValueError(f"{label} is writable by a group")
        if strict and path in temp_dirs:
            raise ValueError(f"{label} is writable by the gateway user")

    def who_can_change(path: Path, *, uid: int) -> tuple[bool, bool]:
        if path in temp_dirs:
            return False, True
        return under(path, owned), under(path, others)

    def symlink_owner(link: Path) -> int:
        return os.geteuid() + 1 if link in foreign else os.geteuid()

    monkeypatch.setattr(github_runner, "check_provider_path_component", check)
    monkeypatch.setattr(github_runner, "_who_can_change", who_can_change)
    monkeypatch.setattr(github_runner, "_symlink_owner", symlink_owner)


def _link(directory: Path, name: str, target: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    link = directory / name
    link.symlink_to(target)
    return link


@pytest.mark.skipif(os.name != "posix", reason="multicall links are a POSIX layout")
@_needs_a_plain_shell
class TestConsumersLaunchTheKeptName:
    """No consumer knows about the rule: each launches the resolver's answer."""

    @pytest.fixture(autouse=True)
    def _hermetic_resolution(self, _floor_monkeypatch):
        for name in (
            github_runner.GH_BIN_ENV,
            github_runner.GH_PREVALIDATED_ENV,
            github_runner.STRICT_PROVIDER_BIN_ENV,
            "KIROCREW_GLAB_BIN",
            "KIROCREW_ISSUE_RADAR_GLAB",
        ):
            _floor_monkeypatch.delenv(name, raising=False)
        _floor_monkeypatch.setattr(github_runner, "_RESOLVE_CACHE", {})
        _floor_monkeypatch.setattr(github_runner, "_REPORTED_RESOLVED_LAUNCHES", set())
        _floor_monkeypatch.setattr(github_runner, "agent_writable_roots", lambda: ())
        _floor_monkeypatch.setattr(github_runner, "_acl_writes_show_in_mode_bits", lambda: True)

    @pytest.fixture
    def installed_as(self, monkeypatch, tmp_path):
        """Install the stand-in behind a user-owned link, as a per-user tool
        distribution does, with the binary behind it the user's too."""

        def install(name: str) -> Path:
            home = tmp_path / "home"
            link = _link(home / "bin", name, _SHELL)
            _model_ownership(monkeypatch, user_owned=(home, _SHELL))
            return link

        return install

    def test_issue_radar_glab(self, monkeypatch, installed_as):
        monkeypatch.setenv("KIROCREW_ISSUE_RADAR_GLAB", str(installed_as("glab")))
        monkeypatch.setattr(gl, "_glab_bin_cache", None)
        monkeypatch.setattr(gl, "_audit", lambda *args, **kwargs: None)

        proc = gl._glab_run(["glab", "-c", _REPORT_NAME], host="gitlab.com", timeout=30.0)

        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.strip() == "glab"
