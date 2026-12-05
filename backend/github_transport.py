"""GitHub-specific transport behind :mod:`github_client`'s patchable facade.

Every ``gh`` call runs in the gateway, through ``ctx.github_cli.run`` (App Kit level
32): the gateway resolves its trusted ``gh``, spawns it with the person's login and a
minimal environment, holds the argv to one of the frozen catalog commands this app
declares in ``permissions.githubCli`` and the owner approved, pins the host to
``github.com``, audits the call, and hands back the exit code and the redacted
output. The token never reaches the app. :func:`run` turns that answer into the
``subprocess.CompletedProcess`` the readers parse, and every refusal or failure into
this app's own exception classes, so the routes keep their status codes.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable
from typing import Any, Protocol

from . import _host
from .errors import (
    ProviderCliError,
    ProviderPermissionError,
    ProviderSetupError,
    sanitize_cli_stderr,
)
from .provider_cli import PROVIDER_WINGET_ID

GhCliError = ProviderCliError
GhPermissionError = ProviderPermissionError
GhSetupError = ProviderSetupError

GH_AUTH_MARKERS = (
    "gh auth login",
    "not logged in",
    "authentication required",
    "requires authentication",
    "bad credentials",
    "http 401",
)

#: Why ``ctx.github_cli`` refused a call (``GithubCliResult.refused``): the seam's own
#: codes, spelled here because an app cannot import them. Each reads as a sentence
#: in the error a route returns.
_REFUSALS = {
    "not_declared": "this app's manifest declares no gh command",
    "not_enabled": "the owner's enable of Issue Radar is not in force",
    "command_not_allowed": "the call is not one of the gh commands this app declares",
    "command_not_approved": (
        "the owner has not approved this gh command; approve it on Issue Radar's app page"
    ),
    "host_not_allowed": "the host is not github.com or a GitHub host the operator listed",
    "invalid_arguments": "the arguments of the call were refused",
}
#: The gateway's ``GithubCliResult.error`` codes this app maps to its own classes.
_GH_UNAVAILABLE = "gh_unavailable"
_AUDIT_UNAVAILABLE = "audit_unavailable"
_TIMED_OUT = "timeout"
_NOT_STARTED = "not_started"
_UNDECODABLE_OUTPUT = "undecodable_output"


class GhRun(Protocol):
    def __call__(
        self,
        argv: list[str],
        *,
        timeout: float,
        input_text: str | None = None,
    ) -> subprocess.CompletedProcess: ...


def stderr_tail(
    proc: subprocess.CompletedProcess, *, sanitize: Callable[[str], str] = sanitize_cli_stderr
) -> str:
    """Return the sanitized final stderr lines suitable for a response body."""
    return sanitize(" ".join((proc.stderr or "").strip().splitlines()[-3:]))


def _not_installed() -> GhSetupError:
    if sys.platform == "win32":
        install = f"`winget install --id {PROVIDER_WINGET_ID['gh']}`"
    else:
        install = "`brew install gh` or your distro's package manager"
    return GhSetupError(
        f"no usable `gh` CLI found on the gateway host -- install it ({install}) and run "
        "`gh auth login`",
        reason="not_installed",
    )


def _raise_for(result: Any, *, timeout: float) -> None:
    """Raise this app's class for a refused or failed ``ctx.github_cli`` call."""
    refused = getattr(result, "refused", "")
    if refused:
        why = _REFUSALS.get(str(refused), f"the gateway refused it ({refused})")
        raise GhCliError(f"refusing to run `gh`: {why}")
    error = getattr(result, "error", "")
    if not error:
        return
    if error == _GH_UNAVAILABLE:
        raise _not_installed()
    if error == _AUDIT_UNAVAILABLE:
        # Audit-or-deny: the gateway did not run it. Retryable host state, not setup.
        raise GhCliError("refusing to run `gh`: the security event log could not record the call")
    if error == _TIMED_OUT:
        raise GhCliError(f"`gh` timed out after {timeout}s")
    if error == _NOT_STARTED:
        raise GhCliError("`gh` could not be started on the gateway host")
    if error == _UNDECODABLE_OUTPUT:
        raise GhCliError("`gh` returned output that is not valid UTF-8")
    raise GhCliError(f"`gh` failed on the gateway ({error})")


def run(
    argv: list[str],
    *,
    timeout: float,
    input_text: str | None,
) -> subprocess.CompletedProcess:
    """Run one ``gh`` command through ``ctx.github_cli`` with this app's error mapping.

    *argv* starts with ``"gh"``; the rest is the argv the gateway matches against the
    declared catalog. Blocking (the gateway spawns ``gh``): call it off the event loop.
    A gateway that does not run ``gh`` for this app (no seam, an older App Kit level,
    no declared command) refuses the call; nothing runs ``gh`` any other way.
    """
    cli = _host.github_cli()
    run_gh = getattr(cli, "run", None)
    if not callable(run_gh):
        raise GhCliError(
            "refusing to run `gh`: this Kiro Crew does not run gh for issue-radar "
            f"(ctx.github_cli at App Kit level {_host.REQUIRED_SDK_LEVEL} is needed)"
        )
    try:
        result = run_gh(list(argv[1:]), timeout=timeout, input_text=input_text)
    except Exception as exc:  # noqa: BLE001 - the seam answers refusals; anything else fails closed
        raise GhCliError("`gh` could not be run through the gateway") from exc
    _raise_for(result, timeout=timeout)
    returncode = getattr(result, "returncode", -1)
    return subprocess.CompletedProcess(
        list(argv),
        returncode if isinstance(returncode, int) and not isinstance(returncode, bool) else -1,
        stdout=str(getattr(result, "stdout", "") or ""),
        stderr=str(getattr(result, "stderr", "") or ""),
    )


def raise_if_auth_failure(stderr: str, *, markers: tuple[str, ...] = GH_AUTH_MARKERS) -> None:
    """Classify a missing GitHub CLI session as a setup error."""
    if any(marker in (stderr or "").lower() for marker in markers):
        raise GhSetupError(
            "the `gh` CLI is not authenticated — run `gh auth login`",
            reason="not_authenticated",
        )


def run_api(
    path: str,
    jq_filter: str,
    *,
    timeout: float,
    paginate: bool,
    gh_run: GhRun,
    auth_classifier: Callable[[str], None],
    sanitize: Callable[[str], str] = sanitize_cli_stderr,
) -> list[dict]:
    """Run a read-only ``gh api`` request and parse its JSONL output."""
    argv = ["gh", "api", path]
    if paginate:
        argv.append("--paginate")
    argv += ["--jq", jq_filter]
    proc = gh_run(argv, timeout=timeout)
    if proc.returncode != 0:
        tail = stderr_tail(proc, sanitize=sanitize)
        auth_classifier(tail)
        raise GhCliError(f"gh api {path} failed (exit {proc.returncode}): {tail}")

    rows: list[dict] = []
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


def run_write(
    method: str,
    path: str,
    payload: dict | None,
    *,
    timeout: float,
    gh_run: GhRun,
    sanitize: Callable[[str], str] = sanitize_cli_stderr,
) -> dict | list | None:
    """Run a REST mutation with payload-on-stdin and write error mapping."""
    argv = ["gh", "api", "--method", method, path]
    input_text = None
    if payload is not None:
        argv += ["--input", "-"]
        input_text = json.dumps(payload)
    proc = gh_run(argv, timeout=timeout, input_text=input_text)

    if proc.returncode != 0:
        stderr = proc.stderr or ""
        tail = sanitize(" ".join(stderr.strip().splitlines()[-3:]))
        if "HTTP 403" in stderr or "HTTP 401" in stderr:
            raise GhPermissionError(
                f"GitHub refused the write ({method} {path}) — your `gh` session "
                f"lacks the required triage/push access: {tail}"
            )
        raise GhCliError(f"gh api {method} {path} failed (exit {proc.returncode}): {tail}")

    output = (proc.stdout or "").strip()
    if not output:
        return None
    try:
        return json.loads(output)
    except json.JSONDecodeError:
        return None


def run_graphql_mutation(
    query: str,
    variables: dict[str, str],
    *,
    timeout: float,
    gh_run: GhRun,
    sanitize: Callable[[str], str] = sanitize_cli_stderr,
) -> dict:
    """Run one GitHub GraphQL mutation and return its ``data`` object."""
    argv = ["gh", "api", "graphql", "-f", f"query={query}"]
    for key, value in variables.items():
        argv += ["-F", f"{key}={value}"]
    proc = gh_run(argv, timeout=timeout)
    combined = f"{proc.stdout or ''}\n{proc.stderr or ''}"
    if proc.returncode != 0 or '"errors"' in (proc.stdout or ""):
        tail = sanitize(" ".join(combined.strip().splitlines()[-3:]))
        lowered = combined.lower()
        if (
            "HTTP 403" in combined
            or "HTTP 401" in combined
            or "not authorized" in lowered
            or "must have push access" in lowered
            or "resource not accessible" in lowered
        ):
            raise GhPermissionError(
                "GitHub refused the request — your `gh` session lacks the "
                f"required access: {tail}"
            )
        raise GhCliError(f"gh api graphql failed (exit {proc.returncode}): {tail}")
    try:
        parsed = json.loads((proc.stdout or "").strip() or "{}")
    except json.JSONDecodeError as exc:
        raise GhCliError("gh returned unexpected output for a GraphQL mutation") from exc
    data = parsed.get("data") if isinstance(parsed, dict) else None
    return data if isinstance(data, dict) else {}
