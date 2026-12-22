"""Issue Radar — CI-failure alerts for the signed-in user's own pull requests.

One pass of the in-process watcher (``watch._poll_once``), run only for the
connected GitHub and Azure DevOps repos whose per-repo setting
``notify_on_own_pr_ci_failure`` is on. With no repo opted in it returns before
touching ``gh`` or ``az``, so the watcher's
calls and notifications are those of the new-issue pass and the crew sweep alone.

Each cycle:

  1. one GraphQL search (per few repos, read page by page) lists the viewer's
     open PRs in the opted-in repos, with each head commit
     (``search_viewer_open_pull_heads``); repos whose search is cut off at its
     page cap are skipped for the cycle, with a warning;
  2. for each head commit, the Actions runs on it are read with the same client
     the PR pane's run actions use (``list_pr_workflow_runs``);
  3. a run that concluded ``failure`` or ``timed_out`` at an attempt not yet
     reported produces one dashboard notification per PR, pushed through the
     gateway's ``POST /api/notifications/push`` with this app's own token on its
     ``ci-failure`` channel, so the channel's mute and priority settings in
     Settings → Notifications apply to it.

Reported attempts are kept per repo in ``ci-watch-state.json`` (see
``store.read_ci_watch_state``). The first successful read of a repo seeds that
record without notifying, so turning the setting on does not announce the red
runs already present. A head commit whose runs had all completed at its last read
is re-read every :data:`SETTLED_RECHECK_SEC` rather than every cycle; that keeps
a user with many quiet open PRs from spending a request per PR per minute, and
still catches a re-run within a few minutes.

Read-only: it uses the user's existing ``gh`` or ``az`` session and never writes
to the provider. On Azure DevOps a pipeline build stands in for a workflow run,
and the own-PR list is a ``creatorId``-filtered PR read per repo. Any ``gh`` error skips the affected repo for the cycle
and leaves its record untouched, so nothing is lost or reported twice. A note
the rate limiter refuses, or that the notification history fails to persist, is
left unrecorded, so the next cycle offers it again.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from functools import partial
from typing import Any

from . import _host, azure_client, gateway_rest, github_client, provider, store

logger = logging.getLogger("kirocrew.app.issue-radar")

APP_NAME = "issue-radar"

#: Channel id, mirroring ``app.json``'s ``notifications.channels``. The bus
#: namespaces it as ``issue-radar.ci-failure``.
CHANNEL_CI_FAILURE = "ci-failure"

#: The dashboard page the notification opens. Path-only: the bus refuses any
#: external link, so the run and PR URLs travel in the note's metadata.
_APP_URL = "/issue-radar"

#: Run conclusions that count as a failure.
FAILED_CONCLUSIONS = frozenset({"failure", "timed_out"})

#: Seconds between re-reads of a head commit whose runs had all completed.
SETTLED_RECHECK_SEC = 300

#: Failed workflow names listed in one notification body before "+N more".
_NOTIFY_LIST_CAP = 3

_MAX_TITLE_CHARS = 200
_MAX_BODY_CHARS = 1000

#: Outcomes of :func:`push_ci_failure` (``gateway_rest.push_outcome``).
DELIVERED = gateway_rest.DELIVERED
DROPPED = gateway_rest.DROPPED
DEFERRED = gateway_rest.DEFERRED

# ``owner/repo@sha`` (lower-cased) -> monotonic time of the read that found every
# run on that commit completed. In memory only: a gateway restart re-reads each
# head once, which costs one request and cannot repeat a notification.
_settled: dict[str, float] = {}

# ``owner/repo@sha`` (lower-cased) -> ids of the failed runs on that commit at its
# last read. The record keeps only these, so its cap is spent on live failures.
_head_failed: dict[str, set[str]] = {}


def opted_in(settings: dict[str, Any], key: provider.RepoKey) -> bool:
    """Whether the CI-failure pass covers this repo."""
    return key.provider in _CI_CLIENTS and bool(settings.get("notify_on_own_pr_ci_failure"))


#: The providers the watch reads, and the client each one's reads go through.
_CI_CLIENTS: dict[str, Any] = {
    provider.GITHUB: github_client,
    provider.AZURE: azure_client,
}


async def poll_ci_failures(keys: list[provider.RepoKey]) -> None:
    """Run one CI-failure pass over the opted-in repos in ``keys``.

    Grouped by provider and host, because the own-PR search is one call per
    provider session: a GitHub failure cannot skip the Azure repos, or the reverse.
    """
    groups: dict[tuple[str, str], list[provider.RepoKey]] = {}
    for key in keys:
        if key.provider in _CI_CLIENTS:
            groups.setdefault((key.provider, key.host), []).append(key)
    live: set[str] = set()
    kept_slugs: set[str] = set()
    for group in groups.values():
        group_live = await _poll_group(group)
        if group_live is None:
            # The group's search failed, so nothing is known about its repos this
            # cycle: keep everything the watch remembers for them.
            kept_slugs.update(f"{k.owner}/{k.repo}".lower() for k in group)
        else:
            live |= group_live
    # One cleanup after every group has run, so no group clears another's entries
    # (each provider's heads are absent from the others' live sets). An entry is
    # dropped only when no group listed its head and its repo's group did not fail.
    def _kept(tag: str) -> bool:
        return tag in live or tag.split("@", 1)[0] in kept_slugs

    for tag in [t for t in _settled if not _kept(t)]:
        _settled.pop(tag, None)
    for tag in [t for t in _head_failed if not _kept(t)]:
        _head_failed.pop(tag, None)


async def _poll_group(keys: list[provider.RepoKey]) -> set[str] | None:
    """One CI-failure pass over opted-in repos that share a provider and host.

    Returns the head tags this group saw live, or ``None`` when its own-PR search
    failed outright (the caller then keeps all of the group's remembered state).
    """
    client = _CI_CLIENTS[keys[0].provider]
    kwargs = provider.call_kwargs(keys[0])
    try:
        found = await asyncio.to_thread(
            partial(
                client.search_viewer_open_pull_heads,
                [(k.owner, k.repo) for k in keys],
                **kwargs,
            )
        )
    except Exception:
        logger.warning("issue-radar CI watch: own-PR search failed", exc_info=True)
        return None
    # A repo whose search had more open PRs than it reads is skipped for the
    # cycle: seeding or checking it from a partial list would announce failures
    # that were already there once a hidden PR comes into view.
    truncated = {f"{o}/{r}".lower() for o, r in found["truncated"]}
    if truncated:
        logger.warning(
            "issue-radar CI watch: skipped %d repo(s) with more open own PRs than one search"
            " reads: %s",
            len(truncated),
            ", ".join(sorted(truncated)),
        )
    # A repo whose own read failed (an unreadable organization or repository) is
    # skipped the same way, and for the same reason: reading it as "no open PRs"
    # would clear its saved record, and its old failures would be announced again
    # once it came back.
    failed = {f"{o}/{r}".lower() for o, r in found.get("failed", [])}
    if failed:
        logger.warning(
            "issue-radar CI watch: skipped %d repo(s) whose own-PR read failed: %s",
            len(failed),
            ", ".join(sorted(failed)),
        )
    truncated |= failed
    by_repo: dict[str, list[dict[str, Any]]] = {}
    for pull in found["pulls"]:
        by_repo.setdefault(f"{pull['owner']}/{pull['repo']}".lower(), []).append(pull)
    live: set[str] = set()
    for key in keys:
        slug = f"{key.owner}/{key.repo}".lower()
        if slug in truncated:
            live.update(t for t in (*_settled, *_head_failed) if t.startswith(f"{slug}@"))
            continue
        pulls = by_repo.get(slug, [])
        live.update(_head_tag(key, p["head_sha"]) for p in pulls)
        try:
            await _check_repo(key, pulls)
        except Exception:
            logger.warning(
                "issue-radar CI watch failed for %s/%s", key.owner, key.repo, exc_info=True
            )
    return live


def _head_tag(key: provider.RepoKey, sha: str) -> str:
    return f"{key.owner}/{key.repo}@{sha}".lower()


async def _check_repo(key: provider.RepoKey, pulls: list[dict[str, Any]]) -> None:
    """Read the runs on each own PR's head in one repo and report new failures."""
    owner, repo = key.owner, key.repo
    scope = store.provider_root(root=None, provider=key.provider, host=key.host)
    # Read with the record, under the reset's lock: once turning the setting on
    # resets the record, this pass neither notifies nor writes, so it cannot
    # announce or restore what the reset cleared.
    record, generation = await asyncio.to_thread(store.read_ci_watch_record, owner, repo, scope)

    def current() -> bool:
        return store.ci_watch_generation(owner, repo, scope) == generation

    notified: dict[str, int] = dict(record["notified"])
    failures: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    changed = False
    for pull in pulls:
        sha = pull["head_sha"]
        tag = _head_tag(key, sha)
        last = _settled.get(tag)
        # Until the repo is seeded every head is read, so a cycle cut short by a
        # gh error cannot leave a settled head's failures out of the seed.
        if (
            record["seeded"]
            and last is not None
            and tag in _head_failed
            and time.monotonic() - last < SETTLED_RECHECK_SEC
        ):
            continue
        # Azure builds a PR's validation run from the PR's MERGE commit, not from
        # the head commit, so its row carries the merge commit to match them by.
        extra = {"merge_sha": pull["merge_sha"]} if pull.get("merge_sha") else {}
        runs = await asyncio.to_thread(
            partial(
                _CI_CLIENTS[key.provider].list_pr_workflow_runs,
                owner,
                repo,
                sha,
                **provider.call_kwargs(key),
                **extra,
            )
        )
        new_failed: list[dict[str, Any]] = []
        failed_ids: set[str] = set()
        for run in runs:
            if run.get("status") != "completed":
                continue
            if run.get("conclusion") not in FAILED_CONCLUSIONS:
                continue
            attempt = _attempt(run)
            run_id = str(run.get("id"))
            failed_ids.add(run_id)
            if notified.get(run_id, 0) >= attempt:
                continue
            notified.pop(run_id, None)
            notified[run_id] = attempt
            changed = True
            new_failed.append(run)
        _head_failed[tag] = failed_ids
        if runs and all(r.get("status") == "completed" for r in runs):
            _settled[tag] = time.monotonic()
        else:
            _settled.pop(tag, None)
        if new_failed:
            failures.append((pull, new_failed))

    # Keep only the attempts on the user's open PR heads; any other run cannot
    # come back, so its entry only takes room under the record's cap.
    live_ids: set[str] = set()
    for pull in pulls:
        live_ids |= _head_failed.get(_head_tag(key, pull["head_sha"]), set())
    notified = {run_id: n for run_id, n in notified.items() if run_id in live_ids}
    if len(notified) > store.CI_WATCH_MAX_RUNS:
        # Capping would forget live failures and announce them again later.
        logger.warning(
            "issue-radar CI watch: skipped %s/%s, %d failed runs on open own PRs exceed the %d"
            " the record keeps",
            owner,
            repo,
            len(notified),
            store.CI_WATCH_MAX_RUNS,
        )
        return

    if not record["seeded"]:
        await asyncio.to_thread(
            partial(
                store.write_ci_watch_state, owner, repo, notified, root=scope, generation=generation
            )
        )
        return
    before: dict[str, int] = record["notified"]
    if not changed and notified == before:
        return
    # Notify first, then record: a note the rate limiter refuses or whose push
    # fails stays out of the record, so the next cycle offers it again.
    for pull, runs in failures:
        if not current():
            return
        if await push_ci_failure(key, pull, runs, still_current=current) != DEFERRED:
            continue
        # Re-read this head next cycle rather than after the settled interval.
        _settled.pop(_head_tag(key, pull["head_sha"]), None)
        for run in runs:
            run_id = str(run.get("id"))
            if run_id in before:
                notified[run_id] = before[run_id]
            else:
                notified.pop(run_id, None)
    if notified != before:
        await asyncio.to_thread(
            partial(
                store.write_ci_watch_state, owner, repo, notified, root=scope, generation=generation
            )
        )


def _attempt(run: dict[str, Any]) -> int:
    value = run.get("attempt")
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return 1
    return value


def _clip(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


async def push_ci_failure(
    key: provider.RepoKey,
    pull: dict[str, Any],
    runs: list[dict[str, Any]],
    *,
    still_current: Callable[[], bool] | None = None,
) -> str:
    """Push one CI-failure note for a PR; returns DELIVERED, DROPPED or DEFERRED.

    Admitted first under this app's own lifecycle lock (``ctx.lifecycle.admit``), so
    no note is pushed for an app a disable is stopping. Then pushed through the
    gateway's ``POST /api/notifications/push`` with this app's token on the
    ``ci-failure`` channel the manifest declares; the route registers the channel
    with the manifest's default priority, draws from the per-app rate limiter and
    answers after the notification history persisted the note
    (``gateway_rest.push_outcome`` reads its answer). DEFERRED means a later cycle
    may retry; DROPPED means retrying cannot help. Never raises.
    """
    if not runs:
        return DROPPED
    try:
        owner, repo, number = key.owner, key.repo, int(pull["number"])
        names = [str(r.get("name") or "workflow") for r in runs]
        listed = ", ".join(names[:_NOTIFY_LIST_CAP])
        if len(names) > _NOTIFY_LIST_CAP:
            listed += f" +{len(names) - _NOTIFY_LIST_CAP} more"
        pr_title = str(pull.get("title") or "").strip() or "(no title)"
        note = {
            "title": _clip(f"CI failed · {owner}/{repo}#{number}", _MAX_TITLE_CHARS),
            "body": _clip(f"{listed} failed on {pr_title}", _MAX_BODY_CHARS),
            "group_key": f"ci-failure:{owner}/{repo}#{number}".lower(),
            "url": _APP_URL,
            "meta": {
                "app": APP_NAME,
                "owner": owner,
                "repo": repo,
                "number": number,
                "pr_url": str(pull.get("url") or ""),
                "run_url": str(runs[0].get("url") or ""),
                "count": len(runs),
            },
        }
    except Exception as exc:  # noqa: BLE001 — never fatal to a watch cycle
        logger.warning("issue-radar: could not build a CI-failure note: %s", exc)
        return DROPPED
    if not await _host.admitted():
        logger.info("issue-radar: not admitted, dropping a CI-failure note")
        return DROPPED
    # Checked with no await between it and the push's first step, so a reset of the
    # repo's record that landed while this note was being prepared cannot be outrun.
    if still_current is not None and not still_current():
        return DROPPED
    try:
        answer = await gateway_rest.push_notification(CHANNEL_CI_FAILURE, **note)
    except Exception as exc:  # noqa: BLE001 — never fatal to a watch cycle
        logger.warning("issue-radar: CI-failure notification failed: %s", exc)
        return DEFERRED
    outcome = gateway_rest.push_outcome(answer)
    if outcome == DELIVERED:
        logger.info(
            "issue-radar notified CI failure on %s/%s#%s", key.owner, key.repo, pull["number"]
        )
    elif outcome == DEFERRED:
        logger.info(
            "issue-radar: deferring a CI-failure note (%s)",
            answer.refused or answer.code or answer.status,
        )
    else:
        logger.warning(
            "issue-radar: dropped a CI-failure note (%s)",
            answer.refused or answer.code or answer.status,
        )
    return outcome
