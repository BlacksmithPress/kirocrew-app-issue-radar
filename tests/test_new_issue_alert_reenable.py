"""Turning new-issue alerts back on does not announce the issues opened while off."""
from unittest import mock

import pytest

from backend import gateway_rest, provider, store, watch

_KEY = provider.key_from_parts("o", "r")
_GITLAB = provider.key_from_parts("o", "r", "gitlab", "gitlab.com")
_DELIVERED = gateway_rest.GatewayAnswer(status=200, body={"ok": True, "note": {}})


def _issues(*numbers):
    return [{"number": n, "title": f"t{n}", "url": f"u{n}"} for n in sorted(numbers, reverse=True)]


async def _poll(recent, notes, key=_KEY):
    async def push(channel, **note):
        notes.append({"channel": channel, **note})
        return _DELIVERED

    with mock.patch.object(provider.client_for(key), "list_recent_open_issues", return_value=recent), \
         mock.patch.object(watch.gateway_rest, "push_notification", push):
        await watch._poll_repo(key)


def _set_alerts(on, key=_KEY, owner=None, repo=None):
    where = {"provider": key.provider, "host": key.host}
    owner, repo = owner or key.owner, repo or key.repo
    revision = store.read_repo_settings(owner, repo, **where)["revision"]
    store.write_repo_settings(owner, repo, {"notify_on_new_issue": on}, expected_revision=revision, **where)


async def _reenable_then_poll(key=_KEY, owner=None, repo=None):
    store.add_connected_repo(key.owner, key.repo, provider=key.provider, host=key.host)
    _set_alerts(True, key)
    notes: list[dict] = []
    await _poll(_issues(5, 4), notes, key)
    assert notes == []

    _set_alerts(False, key, owner, repo)
    _set_alerts(True, key, owner, repo)
    await _poll(_issues(9, 8, 7, 6, 5), notes, key)
    assert notes == [], [n["body"] for n in notes]

    await _poll(_issues(10, 9, 8, 7, 6), notes, key)
    assert len(notes) == 1 and "#10" in notes[0]["body"]


@pytest.mark.asyncio
async def test_alerts_turned_back_on_seed_again_instead_of_announcing_the_gap():
    await _reenable_then_poll()


@pytest.mark.asyncio
async def test_a_gitlab_project_seeds_again_under_its_own_scope():
    await _reenable_then_poll(_GITLAB)


@pytest.mark.asyncio
async def test_a_github_case_variant_resets_the_stored_spelling():
    # GitHub names match without case, so the write may name the repo in
    # another case than the one stored and polled.
    await _reenable_then_poll(owner="O", repo="R")


@pytest.mark.asyncio
async def test_a_save_that_keeps_alerts_on_keeps_the_mark():
    store.add_connected_repo("o", "r")
    _set_alerts(True)
    notes: list[dict] = []
    await _poll(_issues(5), notes)
    _set_alerts(True)
    await _poll(_issues(6, 5), notes)
    assert len(notes) == 1 and "#6" in notes[0]["body"]
