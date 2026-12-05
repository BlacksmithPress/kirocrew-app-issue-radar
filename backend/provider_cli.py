"""What the app's own ``glab`` and ``az`` spawns share: lookup, environment, audit.

``gh`` runs in the gateway (``ctx.github_cli``); ``glab`` and ``az`` keep the app's
own spawn (owner ruling D5), with every host control taken from the backend SDK:

* **Lookup.** The candidates the gateway walks for its own provider CLIs
  (``provider_executable_candidates``, level 52: the well-known install folders,
  then ``PATH`` unless the operator's strict mode is on), each judged by the
  gateway's provenance check (``vetted_executable``, level 46: ``None`` is a
  refusal). The first one accepted runs. An operator override path is judged the
  same way.
* **Environment.** The SDK's ``minimal_env`` (level 17) plus the CLI's own
  variables, then the session-bus pin (``apply_session_bus_address``, level 52), so
  the child neither inherits the gateway's secrets nor starts a bus and keyring
  daemon of its own.
* **Audit-or-deny.** An ``invoked`` row is written through
  ``ctx.audit.record_or_raise`` (level 17) before every spawn, and a spawn whose row
  could not be written does not run; the outcome row after it is best effort.

A gateway that lacks any of these refuses the spawn (``ProviderCliError``), never
runs the CLI some other way.
"""

from __future__ import annotations

import os

from . import _host
from .errors import ProviderCliError, ProviderSetupError

__all__ = [
    "PROVIDER_WINGET_ID",
    "audit_spawn",
    "find_executable",
    "minimal_env",
    "pin_session_bus",
]

#: winget package ids for the Windows arm of the setup guidance (the POSIX text says
#: ``brew install <exe>``). The values Kiro Crew's gh runner carries.
PROVIDER_WINGET_ID = {
    "gh": "GitHub.cli",
    "glab": "GLab.GLab",
}


def _refused(what: str, exc: Exception) -> ProviderCliError:
    return ProviderCliError(f"refusing to run `{what}`: {exc}")


def find_executable(name: str, *, override_env: str) -> str | None:
    """The vetted path of the provider CLI *name*, or ``None`` when none is accepted.

    *override_env* names the operator's override variable: when it is set, that one
    path is judged and nothing else is tried, and a path the gateway refuses is a
    :class:`ProviderSetupError` naming the variable. A gateway without the lookup or
    the check refuses with :class:`ProviderCliError`. Blocking (it stats every
    candidate): call it off the event loop.
    """
    try:
        override = os.environ.get(override_env)
        if override:
            vetted = _host.vetted_executable(override)
            if not vetted:
                raise ProviderSetupError(
                    f"{override_env}={override!r} failed validation: the gateway refuses "
                    "to run that file",
                    reason="not_installed",
                )
            return vetted
        for candidate in _host.provider_executable_candidates(name):
            if not os.path.isfile(candidate):
                continue
            vetted = _host.vetted_executable(candidate)
            if vetted:
                return vetted
    except _host.HostCapabilityMissing as exc:
        raise _refused(name, exc) from exc
    return None


def minimal_env(**extra: str) -> dict[str, str]:
    """The SDK's ``minimal_env`` (level 17); a gateway without it refuses the spawn."""
    try:
        return _host.minimal_env(**extra)
    except _host.HostCapabilityMissing as exc:
        raise _refused("a provider CLI", exc) from exc


def pin_session_bus(env: dict[str, str], what: str) -> dict[str, str]:
    """*env* with the session bus pinned (SDK, level 52); refused without the SDK name."""
    try:
        return _host.apply_session_bus_address(env)
    except _host.HostCapabilityMissing as exc:
        raise _refused(what, exc) from exc


def audit_spawn(op: str, target: str, outcome: str, *, error: str = "") -> None:
    """One audit row for a provider CLI spawn (caller ``app:issue-radar``).

    The ``invoked`` row is written through ``ctx.audit.record_or_raise``, the
    fail-closed write: it raises :class:`_host.AuditUnavailable` when the row did not
    land, and the caller refuses the spawn. Every other outcome is written after the
    command ran, through the best-effort ``ctx.audit.record``: raising then would
    replace the caller's real error with a logging one. Blocking (the ``invoked`` row
    is a synchronous write): every caller runs off the event loop.
    """
    resources = target[:200]
    detail = error[:200] if error else ""
    if outcome == "invoked":
        _host.audit_or_raise(op, outcome, resources=resources, error=detail)
    else:
        _host.audit(op, outcome, resources=resources, error=detail)
