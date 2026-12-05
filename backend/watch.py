"""Issue Radar — in-process watcher: new tracked items, and the crews' unblock signals.

A single asyncio background loop, started by the app's ``on_startup`` hook (the
``app.on_startup`` callback ``register_routes`` collects) and cancelled by its
``on_shutdown``. Every :data:`POLL_INTERVAL_SEC` seconds (or
:data:`POLL_INTERVAL_ENV`) it makes up to three passes over the connected repos:

  1. **new-item notification** — each repo that has opted in (per-repo setting
     ``notify_on_new_issue``) is checked for tracked items (GitHub/GitLab issues,
     Azure DevOps work items) created since the last check, and a Kiro Crew
     dashboard notification is pushed on this app's ``new-issues`` channel
     (``POST /api/notifications/push`` with the app's own token: the bell, persisted
     to the notification history) when new ones appear;
  2. **crew sweep** (:func:`crew_runtime.sweep_repo`) — every repo with a live crew
     has its crews' open work items compared against the six unblock signals, and
     the owning crew is woken when one moves;
  3. **CI-failure alerts** (:func:`ci_watch.poll_ci_failures`) — the GitHub repos
     that opted in (per-repo setting ``notify_on_own_pr_ci_failure``) have the
     Actions runs on the signed-in user's own open PRs read, and a failed run
     raises a notification on the app's ``ci-failure`` channel. No repo opted in
     means no call at all.

THIS IS THE ONLY ALWAYS-ON LOOP IN THE APP, which is why the crew sweep lives here
rather than in the route layer. Everything else — including ``routes.py``'s
probe-coalescing and every cache refresh — is driven by a frontend HTTP request, so
with no dashboard tab open none of it runs and none of its caches are fresh. A crew
must keep working with the browser closed.

EVERY PASS IS PROVIDER-DISPATCHED. Each connected repo carries its own
``provider``/``host``, so a mixed install polls each one against the right server
through ``provider.client_for`` / ``provider.call_kwargs``, and the notification's
fallback link comes from ``provider.tracked_items_url``. Nothing here assumes
GitHub: this module names no client directly.

This is NOT a cron job: it lives entirely inside the gateway process and only
runs while KiroCrew is running (and the machine is awake). It is also
zero-LLM/zero-token — it shells out to the user's existing provider CLI session
(``gh`` / ``glab`` / ``az``, via the dispatched client's
``list_recent_open_issues``) and compares item numbers against a per-repo
high-water mark stored in ``watch-state.json``.

Fail-safe / best-effort by design:
  * a disabled app is silent, crews included: stopped inside the disable request
    by the app's own ``on_shutdown`` hook, with the ``is_app_enabled`` gate below as
    the backstop for a disable this process was never told about;
  * only repos with ``notify_on_new_issue`` set are polled for NEW ITEMS — the
    crew sweep deliberately does not inherit that gate (see :func:`_poll_once`);
  * any provider-CLI/network error skips that repo for the cycle and leaves its
    mark untouched, so nothing is missed and nothing is double-reported;
  * one bad cycle never kills the loop.
"""

from __future__ import annotations

import asyncio
import logging
import os
from functools import partial
from typing import Any

from . import _host, ci_watch, crew_runtime, gateway_rest, provider, store
from ._host import is_app_enabled

logger = logging.getLogger("kirocrew.app.issue-radar")

APP_NAME = "issue-radar"

# How often to poll. The user asked for ~1 minute; the tightest provider budget
# (GitHub's authenticated 5000/hr) leaves ample headroom for a handful of
# opted-in repos at one cheap single-page call each per minute.
POLL_INTERVAL_SEC = 60

#: Overrides :data:`POLL_INTERVAL_SEC` for this gateway. A faster watcher costs only
#: forge calls, never model turns -- it is how a crew reacts within seconds while its
#: own idle clock stays slow -- so it is an operator knob, read every cycle.
POLL_INTERVAL_ENV = "KIROCREW_ISSUE_RADAR_POLL_SECS"
#: The range the override is clamped to. The floor keeps a typo from hammering the
#: forge's rate limit. The ceiling is a third of an unattended crew's trust grant
#: (``crew_runtime_session.TRUST_TTL_SECS``, 900 s): the sweep's watchdog pass is what
#: renews that grant, so a slower watcher would let it lapse mid-turn.
POLL_INTERVAL_RANGE = (15, 300)

# Most-recently-created open issues pulled per poll. Issue creation almost never
# exceeds this within one interval; if it ever does, the high-water mark still
# advances past the burst (so nothing re-notifies later) — the overflow is just
# not enumerated in that one notification.
_POLL_LIMIT = 30

# How many issue titles to enumerate in a single multi-issue notification.
_NOTIFY_LIST_CAP = 4

#: Channel id of the new-issue notification, mirroring ``app.json``'s
#: ``notifications.channels``. The bus namespaces it as ``issue-radar.new-issues``.
CHANNEL_NEW_ISSUES = "new-issues"

#: The dashboard page the notification opens. Path-only: the bus refuses any
#: external link, so the issue URL travels in the note's metadata.
_APP_URL = "/issue-radar"

_MAX_TITLE_CHARS = 200
_MAX_BODY_CHARS = 1000

# Module-level strong ref so the task isn't garbage-collected mid-flight.
_watch_task: asyncio.Task | None = None

# Whether the crews have already been suspended for the CURRENT disabled stretch.
# Nothing re-establishes trust or re-arms a loop while the app is off, so the
# suspension only has to happen on the enabled -> disabled edge.
_crews_suspended = False


def poll_interval_secs() -> int:
    """The watcher's interval: :data:`POLL_INTERVAL_ENV` clamped, else the default.

    Unset, blank or not an integer reads as the default rather than an error: a bad
    value must not stop the only always-on loop in the app.
    """
    raw = os.environ.get(POLL_INTERVAL_ENV, "").strip()
    if not raw:
        return POLL_INTERVAL_SEC
    try:
        value = int(raw)
    except ValueError:
        return POLL_INTERVAL_SEC
    low, high = POLL_INTERVAL_RANGE
    return max(low, min(high, value))


async def start_watcher() -> None:
    """Startup callback: launch the single background poll loop.

    Idempotent: a second call while a loop is already running is a no-op.
    """
    global _watch_task
    if _watch_task is not None and not _watch_task.done():
        return
    _watch_task = asyncio.create_task(_watch_loop(), name="issue-radar-watch")
    logger.info("issue-radar watcher started (every %ds)", poll_interval_secs())


async def stop_watcher() -> None:
    """Cleanup callback: cancel the loop (disable, reload or gateway shutdown)."""
    global _watch_task
    task = _watch_task
    _watch_task = None
    if task is None or task.done():
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception:  # pragma: no cover - defensive
        logger.debug("issue-radar watcher shutdown raised", exc_info=True)


async def _watch_loop() -> None:
    # Register the crew dismissal hook BEFORE the first sleep. The watchdog also
    # installs it every cycle (idempotent, and its restart backstop), but that
    # first cycle is a full POLL_INTERVAL_SEC away, and until the hook exists a
    # deliberate ✕ on a crew's session is silently ignored and the sweep then
    # resurrects the crew — the exact bug the hook was added to prevent, live for
    # a minute after every gateway start. Registration is a dict write with no
    # subprocess, so it does not undo the startup-cost reason for the delay below.
    try:
        crew_runtime.install_slot_close_hook()
    except Exception:  # pragma: no cover - defensive; never block the loop
        logger.debug("issue-radar crew close hook install failed", exc_info=True)
    # First tick waits a full interval so gateway startup isn't hit with gh
    # subprocesses the moment it comes up. The interval is re-read every cycle (an
    # environment read), and a change is logged once.
    interval = poll_interval_secs()
    while True:
        try:
            current = poll_interval_secs()
            if current != interval:
                logger.info("issue-radar watcher interval now %ds", current)
                interval = current
            await asyncio.sleep(interval)
            await _poll_once()
        except asyncio.CancelledError:
            break
        except Exception:  # never let one bad cycle kill the loop
            logger.warning("issue-radar watch cycle failed", exc_info=True)


async def _poll_once() -> None:
    """One sweep across every connected repo.

    TWO independent passes per repo, and the difference between their gates is
    deliberate:

    * the new-issue notification, which only runs for repos that opted in via
      ``notify_on_new_issue``;
    * the crew sweep, which runs for every connected repo that has a live crew.
      ``notify_on_new_issue`` is a NOTIFICATION preference — whether the bell rings
      — not a fetch switch, and a crew that stopped reconciling its own pull
      requests because the user muted a bell would stall every open item with no
      trace of why. The app's enabled gate below is the switch that stops crews.

    The crews get the dashboard state ``ctx.chat_slots`` takes
    (``_host.dashboard_state``), read each cycle so a re-enable's new context is
    the one used; nothing here reads anything off it.
    """
    # A disabled app must be silent (the user turned Issue Radar off) — and that
    # includes the crews, whose whole runtime hangs off this loop. Returning here
    # is not enough on its own: a crew's auto-approval lives on its slot and its
    # nudge loop fires regardless of any app's enabled flag, so both have to be
    # taken away explicitly.
    #
    # THE BACKSTOP, not the first line. The app's own ``on_shutdown`` hook stops
    # the crews inside the disable request itself, so an operator using the
    # dashboard or the API has stopped crews by the time it returns. This branch
    # exists for the disables nothing can tell us about: ``kirocrew app disable`` in
    # another process, an ``installed.json`` edited on disk, and a gateway restart
    # that re-armed loops for an app that is off. Both paths are needed, and the
    # difference between them is a poll interval of unattended, auto-approved turns.
    #
    # In-memory only (no config read, no gh), and done once per disable transition
    # since nothing re-establishes trust or a loop while the app is off.
    global _crews_suspended
    state = _host.dashboard_state()
    if not await asyncio.to_thread(is_app_enabled, APP_NAME):
        if not _crews_suspended:
            _crews_suspended = True
            try:
                await crew_runtime.suspend_crews(state)
            except Exception:
                logger.warning("issue-radar: suspending crews failed", exc_info=True)
        return
    _crews_suspended = False
    repos = await asyncio.to_thread(store.list_connected_repos)
    ci_keys: list[provider.RepoKey] = []
    for entry in repos:
        owner = entry.get("owner")
        repo = entry.get("repo")
        if not owner or not repo:
            continue
        # Each entry carries its own provider+host, so a mixed
        # GitHub/GitLab/Azure DevOps install polls every repo against the right
        # server.
        key = provider.key_from_parts(
            str(owner), str(repo), entry.get("provider"), entry.get("host")
        )
        settings = await asyncio.to_thread(
            partial(
                store.read_repo_settings, key.owner, key.repo,
                provider=key.provider, host=key.host,
            )
        )
        if settings.get("notify_on_new_issue"):
            try:
                await _poll_repo(key)
            except Exception:
                # Per-repo failure (CLI/network/etc.) must not stop the sweep.
                logger.warning(
                    "issue-radar watch failed for %s/%s", owner, repo, exc_info=True
                )
        if ci_watch.opted_in(settings, key):
            ci_keys.append(key)
        try:
            await crew_runtime.sweep_repo(state, key)
        except Exception:
            # Same containment: one repo's crews failing must not stop the others,
            # and must not take the new-issue notification down with them.
            logger.warning(
                "issue-radar crew sweep failed for %s/%s", owner, repo, exc_info=True
            )
    if ci_keys:
        try:
            await ci_watch.poll_ci_failures(ci_keys)
        except Exception:
            logger.warning("issue-radar CI watch failed", exc_info=True)


async def _poll_repo(key: provider.RepoKey) -> None:
    """Detect issues opened in ``key``'s repo since the last poll and notify."""
    owner, repo = key.owner, key.repo
    scope = store.provider_root(root=None, provider=key.provider, host=key.host)
    recent = await asyncio.to_thread(
        partial(
            provider.client_for(key).list_recent_open_issues,
            owner, repo, _POLL_LIMIT, **provider.call_kwargs(key),
        )
    )
    numbers = [int(i["number"]) for i in recent if isinstance(i.get("number"), int)]
    if not numbers:
        return
    current_max = max(numbers)

    state = await asyncio.to_thread(store.read_watch_state, owner, repo, scope)
    last_seen = state.get("last_seen_number")

    if not isinstance(last_seen, int):
        # First observation for this repo: seed the high-water mark WITHOUT
        # notifying, so we don't announce the entire pre-existing backlog.
        await asyncio.to_thread(
            partial(store.write_watch_state, owner, repo, current_max, root=scope)
        )
        return

    # Item numbers are monotonic within the scope the provider allocates them in
    # — per repo on GitHub, per project on GitLab (the ``iid``) and on Azure
    # DevOps (work-item ids, allocated per organization and so also increasing) —
    # so anything above the mark was created since the last poll.
    new_issues = [i for i in recent if int(i["number"]) > last_seen]
    if not new_issues:
        return

    # Advance the mark BEFORE notifying so a delivery hiccup can't cause the same
    # issues to be re-announced next cycle.
    await asyncio.to_thread(
        partial(store.write_watch_state, owner, repo, current_max, root=scope)
    )
    await _notify_new_issues(key, new_issues)


def _clip(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


async def _notify_new_issues(key: provider.RepoKey, new_issues: list[dict[str, Any]]) -> None:
    """Push one dashboard notification summarizing the new issues for a repo.

    Through the gateway's ``POST /api/notifications/push`` with this app's token on
    its ``new-issues`` channel, so the channel's mute and priority settings apply.
    Best effort: the mark has already advanced, so a note the gateway refuses is
    not offered again, and nothing here raises into the poll loop.
    """
    owner, repo = key.owner, key.repo
    # Each provider addresses its tracked-item list differently (GitHub hangs it
    # off the repository, GitLab inserts /-/, Azure DevOps scopes work items to
    # the project and drops the repository entirely), so the link comes from
    # provider.tracked_items_url rather than from a branch here.
    issues_url = provider.tracked_items_url(key)

    ordered = sorted(new_issues, key=lambda i: int(i["number"]))
    count = len(ordered)
    title = f"Issue Radar · {owner}/{repo}"

    if count == 1:
        iss = ordered[0]
        body = f"New issue #{iss['number']}: {iss.get('title') or '(no title)'}"
        url = iss.get("url") or issues_url
    else:
        shown = ordered[:_NOTIFY_LIST_CAP]
        listed = ", ".join(
            f"#{i['number']} {(i.get('title') or '').strip()}".strip() for i in shown
        )
        body = f"{count} new issues in {owner}/{repo}: {listed}"
        remaining = count - len(shown)
        if remaining > 0:
            body += f" +{remaining} more"
        url = issues_url

    try:
        answer = await gateway_rest.push_notification(
            CHANNEL_NEW_ISSUES,
            title=_clip(title, _MAX_TITLE_CHARS),
            body=_clip(body, _MAX_BODY_CHARS),
            url=_APP_URL,
            group_key=f"new-issues:{key.provider}:{key.host}:{owner}/{repo}".lower(),
            meta={
                "app": APP_NAME,
                "owner": owner,
                "repo": repo,
                "issue_url": str(url or ""),
                "count": count,
            },
        )
    except Exception:  # pragma: no cover - defensive; never fatal to the poll loop
        logger.debug("issue-radar notify failed for %s/%s", owner, repo, exc_info=True)
        return
    if gateway_rest.push_outcome(answer) == gateway_rest.DELIVERED:
        logger.info("issue-radar notified %d new issue(s) in %s/%s", count, owner, repo)
    else:
        logger.warning(
            "issue-radar: the new-issue note for %s/%s was not delivered (%s)",
            owner,
            repo,
            answer.refused or answer.code or answer.status,
        )
