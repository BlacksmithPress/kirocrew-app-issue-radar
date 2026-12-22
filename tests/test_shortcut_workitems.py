"""Shortcut READS: stories as issues, scopes, members, labels, detail, timeline."""

from __future__ import annotations

import pytest

from backend import shortcut_client as client
from backend import shortcut_normalization as norm
from backend.errors import ProviderCliError, ProviderPermissionError, ProviderSetupError
from shortcut_fake import install, load

M1 = "11111111-1111-4111-8111-111111111111"
M2 = "22222222-2222-4222-8222-222222222222"


@pytest.fixture
def fake(monkeypatch):
    return install(monkeypatch)


@pytest.fixture
def states():
    return norm.state_map(load("workflows.json"))


@pytest.fixture
def members():
    return norm.member_map(load("members.json"))


# ── normalization ─────────────────────────────────────────────────────────


def test_state_map_reads_every_workflow(states):
    assert len(states) == 7
    assert states[500004] == {"name": "Done", "type": "done", "workflow_id": 500000, "position": 4}


def test_state_map_skips_junk():
    assert norm.state_map([None, {"states": [{"id": "x"}, "y"]}]) == {}


def test_member_map_reads_profile_mention_names(members):
    assert members[M1] == "riley"
    assert len(members) == 4


def test_member_map_accepts_a_flat_mention_name():
    assert norm.member_map([{"id": "u", "mention_name": "flat"}]) == {"u": "flat"}


@pytest.mark.parametrize(
    ("raw", "out"),
    [("#D73A4A", "d73a4a"), ("d73a4a", "d73a4a"), (None, "ededed"), ("#fff", "ededed"), ("#zzzzzz", "ededed")],
)
def test_label_color(raw, out):
    assert norm.label_color(raw) == out


def test_norm_issue_maps_the_github_shape(states, members):
    story = load("search_page1.json")["data"][0]
    row = norm.norm_issue(story, slug="acme", members=members, states=states)
    assert row["number"] == 101
    assert row["title"] == "Login fails on Safari"
    assert row["state"] == "open"
    assert row["labels"] == ["bug"]
    assert row["assignees"] == ["ada"]
    assert row["author"] == "riley"
    assert row["comments"] == 2
    assert row["url"] == "https://app.shortcut.com/acme/story/101"
    assert row["work_item_state"] == "Ready"
    assert row["story_type"] == "bug"


def test_norm_issue_keeps_every_key_the_list_view_reads(states, members):
    row = norm.norm_issue({"id": 1}, slug="acme", members=members, states=states)
    for key in ("number", "title", "url", "labels", "comments", "reactions", "thumbs_up",
                "author_association", "updated_at", "created_at", "state", "author",
                "assignees", "body"):
        assert key in row


def test_a_completed_story_is_closed(states):
    assert norm.is_closed({"completed": True}, states)


def test_a_done_state_is_closed_even_without_the_flag(states):
    assert norm.is_closed({"workflow_state_id": 500005}, states)


@pytest.mark.parametrize("state_id", [500001, 500002, 500003, 600001, 999])
def test_other_states_are_open(states, state_id):
    assert not norm.is_closed({"workflow_state_id": state_id}, states)


def test_an_unknown_owner_id_is_dropped(states, members):
    row = norm.norm_issue({"id": 1, "owner_ids": [M1, "nope"]}, slug="a", members=members, states=states)
    assert row["assignees"] == ["riley"]


def test_a_foreign_app_url_is_not_trusted(states, members):
    row = norm.norm_issue({"id": 5, "app_url": "https://evil.example/x"}, slug="acme", members=members, states=states)
    assert row["url"] == "https://app.shortcut.com/acme/story/5"


def test_comment_count_falls_back_to_the_comment_list():
    assert norm._comment_count({"comments": [{}, {}]}) == 2
    assert norm._comment_count({"num_comments": 4}) == 4
    assert norm._comment_count({}) == 0


def test_detail_carries_linked_pull_requests(states, members):
    detail = norm.norm_issue_detail(load("story_101.json"), slug="acme", members=members, states=states)
    assert detail["linked_pull_requests"] == [
        {"number": 42, "title": "Fix Safari login", "url": "https://github.com/acme/app/pull/42",
         "merged": True, "closed": True}
    ]
    assert detail["labels"] == [{"name": "bug", "color": "d73a4a", "description": "Something broken"}]
    assert detail["state_reason"] is None
    assert detail["closed_at"] is None


def test_detail_of_a_closed_story_has_closed_at(states, members):
    story = {"id": 1, "completed": True, "completed_at": "2026-12-01T00:00:00Z"}
    assert norm.norm_issue_detail(story, slug="a", members=members, states=states)["closed_at"] == "2026-12-01T00:00:00Z"


def test_norm_comment(members):
    event = norm.norm_comment({"id": 1, "author_id": M2, "text": "hi", "created_at": "t"}, members)
    assert event == {"kind": "comment", "id": 1, "actor": "ada", "created_at": "t", "updated_at": "t",
                     "body": "hi", "author_association": None, "reactions": None}


# ── lists ─────────────────────────────────────────────────────────────────


def test_open_list_for_the_whole_workspace(fake):
    rows = client.list_open_issues("acme", "all")
    assert sorted(r["number"] for r in rows) == [101, 102, 105]


def test_open_list_drops_closed_and_archived_matches(fake):
    numbers = {r["number"] for r in client.list_open_issues("acme", "all")}
    assert 103 not in numbers and 104 not in numbers


def test_open_list_is_newest_update_first(fake):
    rows = client.list_open_issues("acme", "all")
    stamps = [r["updated_at"] for r in rows]
    assert stamps == sorted(stamps, reverse=True)


def test_a_team_scope_keeps_only_that_teams_stories(fake):
    rows = client.list_open_issues("acme", "engineering")
    assert [r["number"] for r in rows] == [101]


def test_a_team_scope_by_id(fake):
    rows = client.list_open_issues("acme", "aaaaaaaa-0000-4000-8000-000000000002")
    assert [r["number"] for r in rows] == [102]


def test_the_team_name_goes_into_the_search_query(fake):
    client.list_open_issues("acme", "engineering")
    query = [c for c in fake.calls if c["path"] == "/search/stories"][0]["query"]["query"]
    assert "team:engineering" in query and "!is:done" in query and "!is:archived" in query


def test_the_workspace_scope_names_no_team(fake):
    client.list_open_issues("acme", "all")
    query = [c for c in fake.calls if c["path"] == "/search/stories"][0]["query"]["query"]
    assert "team:" not in query


def test_an_unknown_team_is_an_error(fake):
    with pytest.raises(ProviderCliError, match="no Shortcut team"):
        client.list_open_issues("acme", "nobody")


def test_first_page_is_the_newest_of_the_whole_open_set(fake):
    rows = client.list_open_issues_first_page("acme", "all")
    assert [r["number"] for r in rows] == [r["number"] for r in client.list_open_issues("acme", "all")]
    assert len([c for c in fake.calls if c["path"] == "/search/stories"]) == 4  # both lists, two pages each


def test_first_page_is_capped(fake, monkeypatch):
    monkeypatch.setattr(client, "_FIRST_PAGE", 2)
    rows = client.list_open_issues_first_page("acme", "all")
    assert [r["number"] for r in rows] == [r["number"] for r in client.list_open_issues("acme", "all")][:2]


def test_closed_list_keeps_only_closed(fake):
    rows = client.list_closed_issues("acme", "all")
    assert sorted(r["number"] for r in rows) == [103, 106]
    assert all(r["state"] == "closed" for r in rows)


def test_closed_list_asks_for_recently_completed_stories(fake):
    from datetime import datetime, timedelta, timezone

    client.list_closed_issues("acme", "all")
    search = [c for c in fake.calls if c["path"] == "/stories/search"][0]
    assert search["method"] == "POST"
    body = search["body"]
    assert body["workflow_state_types"] == ["done"]
    assert body["archived"] is False
    assert "group_id" not in body
    since = datetime.strptime(body["completed_at_start"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    age = datetime.now(timezone.utc) - since
    assert timedelta(days=89) < age < timedelta(days=91)


def test_a_team_closed_list_filters_by_group_on_the_server(fake):
    rows = client.list_closed_issues("acme", "engineering")
    body = [c for c in fake.calls if c["path"] == "/stories/search"][0]["body"]
    assert body["group_id"] == "aaaaaaaa-0000-4000-8000-000000000001"
    assert all(r["number"] in (103, 106) for r in rows)


def test_closed_list_is_newest_update_first_and_capped(fake, monkeypatch):
    monkeypatch.setattr(client, "_CLOSED_LIMIT", 1)
    rows = client.list_closed_issues("acme", "all")
    assert len(rows) == 1


def test_a_closed_search_that_is_not_a_list_is_an_error(fake):
    fake.overrides[("POST", "/stories/search")] = {"data": []}
    with pytest.raises(ProviderCliError, match="unexpected shape"):
        client.list_closed_issues("acme", "all")


def test_list_rows_carry_no_body_because_slim_search_has_none(fake):
    assert all(r["body"] == "" for r in client.list_open_issues("acme", "all"))


def test_recent_open_is_newest_created_first_and_capped(fake):
    rows = client.list_recent_open_issues("acme", "all", 2)
    assert [r["number"] for r in rows] == [105, 102]


def test_recent_open_is_one_bounded_search_of_new_stories(fake):
    client.list_recent_open_issues("acme", "all", 2)
    searches = [c for c in fake.calls if c["path"].endswith("/search/stories")]
    assert "created:" in searches[0]["query"]["query"]
    assert searches[0]["query"]["page_size"] == "250"


@pytest.mark.parametrize(("owner", "repo"), [("../x", "all"), ("acme", "a/b")])
def test_lists_refuse_a_bad_identity_before_any_request(fake, owner, repo):
    with pytest.raises(Exception):
        client.list_open_issues(owner, repo)
    assert fake.calls == []


def test_probe_counts_open_stories(fake):
    probe = client.probe_open_list("acme", "all", "issue")
    assert probe["total_count"] == 3
    assert probe["top_updated_at"].startswith("2026-12-")


def test_probe_refuses_prs_and_junk(fake):
    with pytest.raises(ProviderCliError):
        client.probe_open_list("acme", "all", "pr")
    with pytest.raises(ProviderCliError):
        client.probe_open_list("acme", "all", "commit")


# ── access, permissions, members, labels ──────────────────────────────────


def test_verify_repo_access_summary(fake):
    summary = client.verify_repo_access("acme", "engineering")
    assert summary["full_name"] == "acme/engineering"
    assert summary["private"] is True
    assert summary["open_issues_count"] == 1
    assert summary["description"] == "Engineering"
    assert summary["permissions"]["triage"] is True


def test_verify_repo_access_for_the_whole_workspace(fake):
    summary = client.verify_repo_access("acme", "all")
    assert summary["open_issues_count"] == 3
    assert "acme" in summary["description"]


def test_verify_refuses_another_workspace(fake):
    with pytest.raises(ProviderPermissionError, match="belongs to workspace 'acme'"):
        client.verify_repo_access("other", "all")


@pytest.mark.parametrize(
    ("role", "admin", "write"),
    [("owner", True, True), ("admin", True, True), ("member", False, True), ("observer", False, False)],
)
def test_permissions_follow_the_workspace_role(fake, role, admin, write):
    fake.overrides[("GET", "/member")] = {**load("member.json"), "role": role}
    perms = client.get_repo_permissions("acme", "all")
    assert perms == {"admin": admin, "maintain": admin, "push": write, "triage": write, "pull": True}
    assert fake.paths("GET") == ["/member"]  # the role comes from /member alone


def test_verify_fails_closed_when_the_token_names_no_workspace(fake):
    fake.overrides[("GET", "/member")] = {k: v for k, v in load("member.json").items() if k != "workspace2"}
    with pytest.raises(ProviderPermissionError, match="did not name the token's workspace"):
        client.verify_repo_access("acme", "all")
    assert fake.paths("GET") == ["/member"]


def test_collaborators_for_the_workspace_skip_disabled(fake):
    rows = client.list_repo_collaborators("acme", "all")
    assert rows == [
        {"login": "riley", "role_name": "admin"},
        {"login": "ada", "role_name": "write"},
        {"login": "olly", "role_name": "read"},
    ]


def test_collaborators_for_a_team_are_its_members(fake):
    rows = client.list_repo_collaborators("acme", "engineering")
    assert [r["login"] for r in rows] == ["riley", "ada"]


def test_derive_members_is_empty():
    assert client.derive_members([{"author": "x"}]) == []


def test_current_login(fake):
    assert client.get_current_login() == "riley"


def test_current_login_without_a_token_is_a_setup_error(monkeypatch, fake):
    # Re-raised so the Connect panel answers setup_required and shows the token field.
    from backend import shortcut_transport

    monkeypatch.setattr(shortcut_transport, "stored_credentials", lambda: ("", ""))
    with pytest.raises(ProviderSetupError) as exc:
        client.get_current_login()
    assert exc.value.reason == "not_authenticated"
    assert fake.calls == []


def test_current_login_is_none_when_shortcut_fails_otherwise(fake):
    from shortcut_fake import FakeResponse

    fake.overrides[("GET", "/member")] = FakeResponse(500, {"message": "boom"})
    assert client.get_current_login() is None


def test_labels_skip_archived_and_normalize_color(fake):
    assert client.list_repo_labels("acme", "all") == [
        {"name": "bug", "color": "d73a4a", "description": "Something broken"},
        {"name": "needs triage", "color": "ededed", "description": ""},
    ]


def test_contributed_repos_are_the_workspace_then_active_teams(fake):
    rows, truncated = client.list_contributed_repos("riley")
    assert [r["full_name"] for r in rows] == ["acme/all", "acme/engineering", "acme/design"]
    assert truncated is False
    assert all(r["owner"] == "acme" and r["private"] for r in rows)


# ── detail, timeline, ref ─────────────────────────────────────────────────


def test_issue_detail(fake):
    detail = client.get_issue_detail("acme", "all", 101)
    assert detail["number"] == 101
    assert detail["assignees"] == ["ada"]
    assert detail["work_item_state"] == "Ready"


def test_a_missing_story_is_an_error(fake):
    with pytest.raises(ProviderCliError):
        client.get_issue_detail("acme", "all", 999)


def test_timeline_is_comments_oldest_first_without_deleted(fake):
    events = client.list_issue_timeline("acme", "all", 101)
    assert [e["id"] for e in events] == [9002, 9001]
    assert events[0]["actor"] == "ada"
    assert events[0]["updated_at"] == "2026-12-01T09:30:00Z"


def test_ref_summary(fake):
    ref = client.get_ref_summary("acme", "all", 101)
    assert ref["is_pr"] is False
    assert ref["title"] == "Login fails on Safari"
    assert ref["labels"] == [{"name": "bug", "color": "d73a4a"}]


def test_the_story_number_is_an_int_in_the_path(fake):
    client.get_issue_detail("acme", "all", "101")  # type: ignore[arg-type]
    assert "/stories/101" in fake.paths("GET")
