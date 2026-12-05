"""The ``gh`` chokepoints every GitHub call goes through.

The provider-shared exception aliases, the call timeouts, the hardened ``gh``
spawn and the REST read runner. Callers and tests reach every name here through
:mod:`backend.github_client`, so a patch of ``_gh_run`` or ``_run_gh_api`` there
reaches every caller.
"""

from __future__ import annotations

import subprocess

from . import github_transport
from .errors import (
    ProviderCliError,
    ProviderInvalidInputError,
    ProviderMergeRefusedError,
    ProviderPermissionError,
    ProviderSetupError,
    sanitize_cli_stderr,
)

# ── exception aliases ────────────────────────────────────────────────────────
#
# The canonical classes live in ``errors`` so ``gitlab_client`` raises the SAME
# objects and ``routes.py``'s 26 ``except github_client.GhCliError`` clauses keep
# working for both providers. These are aliases, NOT subclasses: a subclass would
# mean a GitLab failure escaped those handlers as an unhandled 500.
#
# The historical names are kept because they are the documented surface every
# route and test already uses:
#
#   GhCliError        -- gh is missing, unauthenticated, timed out, or the API failed
#   GhSetupError      -- the HOST is not set up (binary absent / no auth session);
#                        carries ``reason`` ("not_installed" | "not_authenticated")
#                        so the connect dialog offers instructions, not a raw error
#   GhPermissionError -- HTTP 403 for want of a permission, so the members path can
#                        fall back to the derived roster and writes can map to 403
#   GhInvalidInputError -- the provider REJECTED a value in the request (e.g. an
#                        unassignable login, GitHub 422); maps to 400, not 502,
#                        because the forge is fine and the input is not
#   RepoUrlError      -- the URL is not a well-formed repo link (maps to 400)
GhCliError = ProviderCliError
GhSetupError = ProviderSetupError
GhPermissionError = ProviderPermissionError
GhInvalidInputError = ProviderInvalidInputError
GhMergeRefusedError = ProviderMergeRefusedError


GH_TIMEOUT_SEC = 20.0
# Open issues are loaded in FULL via --paginate, which can span many pages on a
# busy repo (kirodotdev/Kiro ~2.6k open → ~26 pages), so it gets a much larger
# budget than the single-shot calls. The result is cached, so this cost is paid
# once per refresh, not per view.
GH_PAGINATE_TIMEOUT_SEC = 120.0


# ── the gh chokepoint ───────────────────────────────────────────────────────
#
# Every gh call runs in the gateway, through ``ctx.github_cli`` (see
# ``github_transport``): the gateway picks its own trusted ``gh``, hands it a
# minimal environment and the person's login, holds the argv to the catalog
# commands this app declares, and never gives the app the token. There is no
# binary for this app to resolve, so the built-in's ``KIROCREW_ISSUE_RADAR_GH``
# override has nothing to override; the gateway's own ``KIROCREW_GH_BIN`` applies.


def _stderr_tail(proc: subprocess.CompletedProcess) -> str:
    """Last few stderr lines, sanitized for display.

    These strings travel to the browser through the routes' error bodies, so host
    paths and private hosts are stripped while the actionable phrasing (auth,
    not-found, 403, timeout) is preserved.
    """
    return github_transport.stderr_tail(proc, sanitize=sanitize_cli_stderr)


def _gh_run(
    argv: list[str], *, timeout: float, input_text: str | None = None
) -> subprocess.CompletedProcess:
    """Single Issue Radar chokepoint for every ``gh`` call: the gateway runs it
    (``ctx.github_cli``, through ``github_transport.run``) with the argv matched to
    a declared command, a bounded timeout and an audit row per call. This wrapper
    keeps Issue Radar's error taxonomy (GhSetupError/GhCliError) so routes and the
    connect dialog are untouched."""
    return github_transport.run(argv, timeout=timeout, input_text=input_text)


def _run_gh_api(
    path: str, jq_filter: str, *, timeout: float = GH_TIMEOUT_SEC, paginate: bool = True
) -> list[dict]:
    """Run ``gh api <path> --jq <filter>`` and parse JSONL stdout.

    List argv only (never ``shell=True``); ``path`` must already be built from
    charset-validated owner/repo segments by the caller. ``paginate`` follows
    ``Link`` headers to fetch every page (used for open issues/labels); pass
    ``paginate=False`` to cap at a single ``per_page`` page (used for closed
    issues, which can number in the thousands).
    """
    return github_transport.run_api(
        path,
        jq_filter,
        timeout=timeout,
        paginate=paginate,
        gh_run=_gh_run,
        auth_classifier=_raise_if_auth_failure,
        sanitize=sanitize_cli_stderr,
    )


# Markers `gh` prints when the CLI itself has no usable credentials (as opposed
# to a repo simply being out of reach for an authenticated user). Matched
# case-insensitively against the stderr tail so the connect dialog can offer
# `gh auth login` instead of echoing an opaque exit code.
_GH_AUTH_MARKERS = github_transport.GH_AUTH_MARKERS


def _raise_if_auth_failure(stderr_tail: str) -> None:
    """Re-classify an unauthenticated `gh` failure as :class:`GhSetupError`.

    No-op for every other failure, so the caller still raises its own, more
    specific ``GhCliError`` with the full context.
    """
    github_transport.raise_if_auth_failure(stderr_tail, markers=_GH_AUTH_MARKERS)
