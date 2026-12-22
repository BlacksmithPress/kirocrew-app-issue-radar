"""Shortcut WRITES: labels, state, owners, comments; every PR verb refused."""

from __future__ import annotations

import pytest
from kiro_crew.testing.synthetic_credentials import github_classic

from backend import comment_batch
from backend import shortcut_client as client
from backend.errors import (
    ProviderCliError,
    ProviderInvalidInputError,
    ProviderPermissionError,
    PrSearchError,
)
from shortcut_fake import install

M1 = "11111111-1111-4111-8111-111111111111"
M2 = "22222222-2222-4222-8222-222222222222"


@pytest.fixture
def fake(monkeypatch):
    return install(monkeypatch)


def test_a_token_swapped_to_another_workspace_refuses_an_old_connection(monkeypatch, fake):
    """The owner saves a token for workspace 'globex'; the 'acme' connection must not
    comment, by story number, on whatever story 101 is in globex."""
    from backend import shortcut_transport

    monkeypatch.setattr(shortcut_transport, "stored_credentials", lambda: ("other-token", "globex"))
    for write in (
        lambda: client.add_issue_comment("acme", "all", 101, "hello"),
        lambda: client.set_issue_state("acme", "all", 101, "closed"),
        lambda: client.add_issue_labels("acme", "all", 101, ["bug"]),
    ):
        with pytest.raises(ProviderPermissionError) as exc:
            write()
        assert "'globex'" in str(exc.value) and "'acme'" in str(exc.value)
    with pytest.raises(ProviderPermissionError):
        client.list_open_issues("acme", "all")
    assert fake.calls == []


def _puts(fake):
    return [c for c in fake.calls if c["method"] == "PUT"]


# ── labels: deltas through PUT /stories/bulk ──────────────────────────────


def test_add_labels_sends_only_the_delta(fake):
    labels = client.add_issue_labels("acme", "all", 101, ["needs triage"])
    put = _puts(fake)[0]
    assert put["path"] == "/stories/bulk"
    assert put["body"] == {"story_ids": [101], "labels_add": [{"name": "needs triage"}]}
    assert [row["name"] for row in labels] == ["bug", "needs triage"]


def test_add_labels_reads_nothing_first(fake):
    client.add_issue_labels("acme", "all", 101, ["needs triage"])
    assert fake.paths() == ["/stories/bulk"]


def test_a_label_added_elsewhere_meanwhile_survives(fake):
    """The lost-update race: someone adds 'urgent' in Shortcut; our add keeps it."""
    fake.stories[101]["labels"].append({"id": 2, "name": "urgent"})
    labels = client.add_issue_labels("acme", "all", 101, ["needs triage"])
    assert [row["name"] for row in labels] == ["bug", "urgent", "needs triage"]


def test_adding_a_label_already_there_changes_nothing(fake):
    labels = client.add_issue_labels("acme", "all", 101, ["bug"])
    assert [row["name"] for row in labels] == ["bug"]


def test_add_labels_deduplicates(fake):
    client.add_issue_labels("acme", "all", 101, ["x", "x"])
    assert _puts(fake)[0]["body"]["labels_add"] == [{"name": "x"}]


def test_adding_no_labels_writes_nothing(fake):
    assert [row["name"] for row in client.add_issue_labels("acme", "all", 101, [])] == ["bug"]
    assert _puts(fake) == []


@pytest.mark.parametrize("bad", ["", "   ", "a\nb", "x" * 129])
def test_a_bad_label_is_refused_before_any_write(fake, bad):
    with pytest.raises(ProviderInvalidInputError):
        client.add_issue_labels("acme", "all", 101, [bad])
    assert _puts(fake) == []


def test_remove_label_sends_only_the_delta(fake):
    labels = client.remove_issue_label("acme", "all", 101, "bug")
    assert _puts(fake)[0]["body"] == {"story_ids": [101], "labels_remove": [{"name": "bug"}]}
    assert labels == []


def test_removing_an_absent_label_keeps_the_rest(fake):
    labels = client.remove_issue_label("acme", "all", 101, "nope")
    assert [row["name"] for row in labels] == ["bug"]


def test_a_bulk_reply_that_is_not_a_story_list_is_an_error(fake):
    fake.overrides[("PUT", "/stories/bulk")] = []
    with pytest.raises(ProviderCliError, match="did not return story 101"):
        client.add_issue_labels("acme", "all", 101, ["x"])


def test_label_shapes_carry_color(fake):
    labels = client.add_issue_labels("acme", "all", 101, ["new"])
    assert labels[0] == {"name": "bug", "color": "d73a4a", "description": ""}


def test_create_label_posts_a_hex_color(fake):
    label = client.create_label("acme", "all", "fresh", "00FF00", "desc")
    post = [c for c in fake.calls if c["method"] == "POST"][0]
    assert post["path"] == "/labels"
    assert post["body"] == {"name": "fresh", "color": "#00ff00", "description": "desc"}
    assert label == {"name": "fresh", "color": "00ff00", "description": "desc"}


def test_create_label_returns_an_existing_one(fake):
    label = client.create_label("acme", "all", "bug")
    assert label["color"] == "d73a4a"
    assert [c for c in fake.calls if c["method"] == "POST"] == []


def test_create_label_with_a_bad_color_uses_the_neutral_one(fake):
    client.create_label("acme", "all", "fresh", "not-a-color")
    post = [c for c in fake.calls if c["method"] == "POST"][0]
    assert post["body"]["color"] == "#ededed"


# ── state ─────────────────────────────────────────────────────────────────


def test_close_picks_the_first_done_state_by_position(fake):
    result = client.set_issue_state("acme", "all", 101, "closed")
    assert _puts(fake)[0]["body"] == {"workflow_state_id": 500004}
    assert result == {"state": "closed", "state_reason": None}


def test_reopen_picks_the_first_unstarted_state(fake):
    fake.stories[101]["workflow_state_id"] = 500004
    fake.stories[101]["completed"] = True
    result = client.set_issue_state("acme", "all", 101, "open")
    assert _puts(fake)[0]["body"] == {"workflow_state_id": 500002}
    assert result["state"] == "open"


def test_the_target_state_stays_in_the_storys_own_workflow(fake):
    fake.stories[101]["workflow_id"] = 600000
    fake.stories[101]["workflow_state_id"] = 600001
    client.set_issue_state("acme", "all", 101, "closed")
    assert _puts(fake)[0]["body"] == {"workflow_state_id": 600002}


def test_state_reason_is_ignored(fake):
    result = client.set_issue_state("acme", "all", 101, "closed", "not_planned")
    assert result["state_reason"] is None


@pytest.mark.parametrize("bad", ["done", "", "CLOSED"])
def test_an_unknown_target_state_is_refused(fake, bad):
    with pytest.raises(ProviderCliError):
        client.set_issue_state("acme", "all", 101, bad)
    assert _puts(fake) == []


def test_a_workflow_with_no_done_state_is_an_error(fake):
    fake.overrides[("GET", "/workflows")] = [
        {"id": 500000, "states": [{"id": 500002, "name": "Ready", "type": "unstarted", "position": 1}]}
    ]
    with pytest.raises(ProviderCliError, match="no done state"):
        client.set_issue_state("acme", "all", 101, "closed")


def test_reopen_falls_back_to_backlog_then_started():
    states = {
        1: {"type": "backlog", "workflow_id": 9, "position": 2},
        2: {"type": "started", "workflow_id": 9, "position": 1},
    }
    assert client._target_state(states, 9, closed=False) == 1
    del states[1]
    assert client._target_state(states, 9, closed=False) == 2


# ── owners ────────────────────────────────────────────────────────────────


def _owner_delta(fake):
    put = _puts(fake)[0]
    assert put["path"] == "/stories/bulk"
    return {k: v for k, v in put["body"].items() if k != "story_ids"}


def test_set_assignees_sends_adds_and_removes_against_the_current_owners(fake):
    # Story 101 is owned by ada (M2).
    result = client.set_issue_assignees("acme", "all", 101, ["riley"])
    assert _owner_delta(fake) == {"owner_ids_add": [M1], "owner_ids_remove": [M2]}
    assert result == ["riley"]


def test_set_assignees_maps_mention_names_to_ids(fake):
    result = client.set_issue_assignees("acme", "all", 101, ["riley", "Ada"])
    assert _owner_delta(fake) == {"owner_ids_add": [M1]}
    assert result == ["ada", "riley"]


def test_set_assignees_to_nobody(fake):
    assert client.set_issue_assignees("acme", "all", 101, []) == []
    assert _owner_delta(fake) == {"owner_ids_remove": [M2]}


def test_unchanged_owners_write_nothing(fake):
    assert client.set_issue_assignees("acme", "all", 101, ["ada"]) == ["ada"]
    assert _puts(fake) == []


def test_an_owner_the_ui_cannot_see_is_never_removed(fake):
    hidden = "99999999-9999-4999-8999-999999999999"  # no entry in /members
    fake.stories[101]["owner_ids"] = [M2, hidden]
    client.set_issue_assignees("acme", "all", 101, [])
    assert _owner_delta(fake) == {"owner_ids_remove": [M2]}
    assert fake.stories[101]["owner_ids"] == [hidden]


def test_an_unknown_assignee_is_named_and_nothing_written(fake):
    with pytest.raises(ProviderInvalidInputError) as exc:
        client.set_issue_assignees("acme", "all", 101, ["riley", "stranger"])
    assert exc.value.values == ["stranger"]
    assert _puts(fake) == []


def test_duplicate_assignees_collapse(fake):
    client.set_issue_assignees("acme", "all", 101, ["riley", "RILEY"])
    assert _owner_delta(fake) == {"owner_ids_add": [M1], "owner_ids_remove": [M2]}


# ── comments ──────────────────────────────────────────────────────────────


def test_add_comment(fake):
    result = client.add_issue_comment("acme", "all", 101, "  looks good  ")
    post = [c for c in fake.calls if c["method"] == "POST"][0]
    assert post["path"] == "/stories/101/comments"
    assert post["body"] == {"text": "looks good"}
    assert result["id"] == 9101
    assert result["url"].startswith("https://app.shortcut.com/acme/story/101")


def test_an_empty_comment_is_refused(fake):
    with pytest.raises(ProviderCliError):
        client.add_issue_comment("acme", "all", 101, "   ")
    assert fake.calls == []


def test_a_comment_is_redacted_before_it_leaves(fake):
    secret = github_classic(seed=141)
    client.add_issue_comment("acme", "all", 101, f"token is {secret}")
    post = [c for c in fake.calls if c["method"] == "POST"][0]
    assert secret not in post["body"]["text"]


def test_comment_batch_posts_in_order_with_replies(fake):
    result = client.post_comment_batch(
        "acme", "all", 101, "issue",
        [{"body": "one", "thread_id": None}, {"body": "two", "thread_id": "9001"}],
    )
    posts = [c["body"] for c in fake.calls if c["method"] == "POST"]
    assert posts == [{"text": "one"}, {"text": "two", "parent_id": 9001}]
    assert len(result["posted"]) == 2


def test_comment_batch_refuses_a_bad_thread_id(fake):
    with pytest.raises(ProviderCliError):
        client.post_comment_batch("acme", "all", 101, "issue", [{"body": "x", "thread_id": "abc"}])


def test_comment_batch_refuses_the_pull_target(fake):
    with pytest.raises(ProviderInvalidInputError):
        client.post_comment_batch("acme", "all", 101, comment_batch.TARGET_PULL, [{"body": "x"}])


# ── no pull requests ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("list_open_pulls", ("acme", "all")),
        ("list_open_pulls_first_page", ("acme", "all")),
        ("list_closed_pulls", ("acme", "all")),
        ("list_pr_timeline", ("acme", "all", 1)),
        ("list_pr_checks", ("acme", "all", "abc")),
        ("list_pr_workflow_runs", ("acme", "all", "abc")),
        ("search_pulls", ("acme", "all")),
    ],
)
def test_pr_reads_are_empty_without_a_request(fake, name, args):
    assert getattr(client, name)(*args) == []
    assert fake.calls == []


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("get_pr_detail", ("acme", "all", 1)),
        ("set_pr_state", ("acme", "all", 1, "closed")),
        ("submit_pr_review", ("acme", "all", 1, "APPROVE")),
        ("add_pr_comment", ("acme", "all", 1, "hi")),
        ("merge_pull_request", ("acme", "all", 1)),
        ("enable_auto_merge", ("acme", "all", 1)),
        ("disable_auto_merge", ("acme", "all", 1)),
        ("cancel_workflow_run", ("acme", "all", 1)),
        ("rerun_workflow_run", ("acme", "all", 1)),
    ],
)
def test_pr_verbs_are_refused_as_invalid_input(fake, name, args):
    with pytest.raises(ProviderInvalidInputError, match="no pull requests"):
        getattr(client, name)(*args)
    assert fake.calls == []


def test_pr_search_query_is_refused():
    with pytest.raises(PrSearchError):
        client.build_pr_search_query("acme", "all", author="riley")


def test_pr_enrichment_is_a_no_op():
    rows = [{"number": 1}]
    assert client.enrich_pulls("acme", "all", rows, "open") is rows
    assert client.enrich_pulls_by_number("acme", "all", rows) is rows
    assert client.enrichment_complete(rows) is True
    assert client.summarize_checks([])["checks_state"] is None


def test_no_merge_methods_or_review_events():
    assert client.PR_MERGE_METHODS == ()
    assert client.PR_REVIEW_EVENTS == ()
