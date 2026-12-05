"""Every ``gh`` call runs through ``ctx.github_cli`` and keeps the app's error taxonomy.

``github_transport.run`` hands the argv after ``gh`` to the gateway's seam, which
matches it against the declared catalog, runs the trusted ``gh`` with the person's
login and answers a ``GithubCliResult``. These pin what the app makes of each answer:
the output on success, and for every refusal and failure the exception class the
routes already map (``GhSetupError`` to the connect dialog's install guidance,
``GhCliError`` to a 502). A gateway without the seam refuses; nothing runs ``gh`` any
other way.
"""

from __future__ import annotations

import subprocess
import sys
from types import SimpleNamespace

import pytest
from kiro_crew.apps.github_cli_sdk import GithubCliResult

from backend import _host
from backend import github_client as gh
from backend import github_transport
from harness import make_ctx


class _Cli:
    """A recording ``ctx.github_cli`` answering one fixed result."""

    def __init__(self, result: GithubCliResult) -> None:
        self.result = result
        self.calls: list[tuple[list[str], dict]] = []

    def run(self, args, **kwargs):
        self.calls.append((list(args), kwargs))
        return self.result


def _bind(result: GithubCliResult) -> _Cli:
    cli = _Cli(result)
    _host.bind(make_ctx(github_cli=cli))
    return cli


def test_the_argv_after_gh_goes_to_the_seam_with_its_input_and_timeout():
    cli = _bind(GithubCliResult(returncode=0, stdout="octocat\n", command="GET user"))
    proc = github_transport.run(
        ["gh", "api", "--method", "PATCH", "repos/o/r/issues/1", "--input", "-"],
        timeout=7.0,
        input_text='{"state": "closed"}',
    )
    assert isinstance(proc, subprocess.CompletedProcess)
    assert (proc.returncode, proc.stdout, proc.stderr) == (0, "octocat\n", "")
    assert cli.calls == [
        (
            ["api", "--method", "PATCH", "repos/o/r/issues/1", "--input", "-"],
            {"timeout": 7.0, "input_text": '{"state": "closed"}'},
        )
    ]


def test_a_failed_gh_run_is_a_completed_process_the_readers_classify():
    _bind(GithubCliResult(returncode=1, stderr="HTTP 404: Not Found", command="GET user"))
    with pytest.raises(gh.GhCliError) as caught:
        gh.get_current_login()
    assert not isinstance(caught.value, gh.GhSetupError)
    assert "gh api user failed (exit 1)" in str(caught.value)


def test_an_unauthenticated_gh_is_still_a_setup_error():
    _bind(GithubCliResult(returncode=1, stderr="gh auth login to authenticate", command="GET user"))
    with pytest.raises(gh.GhSetupError) as caught:
        gh.get_current_login()
    assert caught.value.reason == "not_authenticated"


@pytest.mark.parametrize(
    "refused,phrase",
    [
        ("not_declared", "declares no gh command"),
        ("not_enabled", "not in force"),
        ("command_not_allowed", "not one of the gh commands"),
        ("command_not_approved", "approve it on Issue Radar's app page"),
        ("host_not_allowed", "host"),
        ("invalid_arguments", "arguments"),
        ("something_new", "something_new"),
    ],
)
def test_every_refusal_is_a_cli_error_naming_why(refused, phrase):
    _bind(GithubCliResult(refused=refused))
    with pytest.raises(gh.GhCliError) as caught:
        github_transport.run(["gh", "api", "user"], timeout=1.0, input_text=None)
    assert not isinstance(caught.value, gh.GhSetupError)
    assert phrase in str(caught.value)
    assert "refusing to run `gh`" in str(caught.value)


@pytest.mark.parametrize("platform,wanted", [("linux", "brew install gh"), ("win32", "GitHub.cli")])
def test_no_trusted_gh_on_the_gateway_is_install_guidance(monkeypatch, platform, wanted):
    monkeypatch.setattr(sys, "platform", platform)
    _bind(GithubCliResult(error="gh_unavailable"))
    with pytest.raises(gh.GhSetupError) as caught:
        github_transport.run(["gh", "api", "user"], timeout=1.0, input_text=None)
    assert caught.value.reason == "not_installed"
    assert wanted in str(caught.value)
    assert "gh auth login" in str(caught.value)


@pytest.mark.parametrize(
    "error,phrase",
    [
        ("audit_unavailable", "security event log could not record"),
        ("timeout", "timed out after 3.0s"),
        ("not_started", "could not be started"),
        ("undecodable_output", "not valid UTF-8"),
        ("something_new", "something_new"),
    ],
)
def test_every_failure_is_a_cli_error(error, phrase):
    _bind(GithubCliResult(error=error, command="GET user"))
    with pytest.raises(gh.GhCliError) as caught:
        github_transport.run(["gh", "api", "user"], timeout=3.0, input_text=None)
    assert not isinstance(caught.value, gh.GhSetupError)
    assert phrase in str(caught.value)


def test_a_gateway_without_the_seam_refuses():
    _host.bind(make_ctx(github_cli=None))
    with pytest.raises(gh.GhCliError, match="does not run gh for issue-radar"):
        github_transport.run(["gh", "api", "user"], timeout=1.0, input_text=None)
    _host.bind(make_ctx(sdk_level=_host.REQUIRED_SDK_LEVEL - 1))
    with pytest.raises(gh.GhCliError, match="does not run gh for issue-radar"):
        github_transport.run(["gh", "api", "user"], timeout=1.0, input_text=None)


def test_a_seam_that_raises_fails_closed():
    def _boom(args, **kwargs):
        raise RuntimeError("grant store unreadable")

    _host.bind(make_ctx(github_cli=SimpleNamespace(run=_boom)))
    with pytest.raises(gh.GhCliError, match="could not be run through the gateway"):
        github_transport.run(["gh", "api", "user"], timeout=1.0, input_text=None)


def test_the_hosts_seam_refuses_an_app_that_is_not_installed():
    """The harness context carries the host's real ``GithubCliSDK``: in a test home no
    manifest declares a command, so the call is refused before anything spawns."""
    with pytest.raises(gh.GhCliError, match="declares no gh command"):
        github_transport.run(["gh", "api", "user", "--jq", ".login"], timeout=1.0, input_text=None)
