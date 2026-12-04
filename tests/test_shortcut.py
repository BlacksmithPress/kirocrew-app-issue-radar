"""Shortcut identity and dispatch: URL parsing, RepoKey, terms, routing gates."""

from __future__ import annotations

import pytest

from backend import provider, shortcut_client
from backend.errors import RepoUrlError

ALL = shortcut_client.SCOPE_ALL


# ── URL parsing ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://app.shortcut.com/acme", ("acme", ALL)),
        ("https://app.shortcut.com/acme/", ("acme", ALL)),
        ("https://app.shortcut.com/Acme", ("acme", ALL)),
        ("https://APP.SHORTCUT.COM/acme", ("acme", ALL)),
        ("https://app.shortcut.com/acme/stories/space/123", ("acme", ALL)),
        ("https://app.shortcut.com/acme/story/101/login-fails", ("acme", ALL)),
        ("https://app.shortcut.com/acme/dashboard", ("acme", ALL)),
        ("https://app.shortcut.com/acme/team/engineering", ("acme", "engineering")),
        ("https://app.shortcut.com/acme/team/Engineering/", ("acme", "Engineering")),
        (
            "https://app.shortcut.com/acme/settings/team/aaaaaaaa-0000-4000-8000-000000000001",
            ("acme", "aaaaaaaa-0000-4000-8000-000000000001"),
        ),
        ("https://app.shortcut.com/my-org_2/team/qa", ("my-org_2", "qa")),
        ("https://app.shortcut.com/acme/settings/teams", ("acme", ALL)),
        ("https://app.shortcut.com/acme?x=1#y", ("acme", ALL)),
    ],
)
def test_parse_accepts(url, expected):
    assert shortcut_client.parse_shortcut_repo_url(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "",
        "http://app.shortcut.com/acme",
        "https://shortcut.com/acme",
        "https://app.shortcut.com.evil.example/acme",
        "https://evil.example/app.shortcut.com/acme",
        "https://app.shortcut.com",
        "https://app.shortcut.com/",
        "https://app.shortcut.com/-acme",
        "https://app.shortcut.com/ac%20me",
        "https://app.shortcut.com/acme/team/-x",
        "https://app.shortcut.com/acme/team/a%2Fb",
        "https://app.shortcut.com/" + "a" * 80,
        "https://[::1/acme",
    ],
)
def test_parse_refuses(url):
    with pytest.raises(RepoUrlError):
        shortcut_client.parse_shortcut_repo_url(url)


def test_provider_dispatches_a_shortcut_url():
    key = provider.parse_repo_url("https://app.shortcut.com/acme/team/engineering")
    assert key == provider.RepoKey(
        provider="shortcut", host="app.shortcut.com", owner="acme", repo="engineering"
    )


def test_provider_does_not_hand_a_lookalike_host_to_shortcut():
    with pytest.raises(RepoUrlError):
        # Not github, azure or shortcut: GitLab's allowlist refuses it.
        provider.parse_repo_url("https://app.shortcut.com.evil.example/acme")


def test_shortcut_text_elsewhere_in_a_url_does_not_route_to_shortcut():
    key = provider.parse_repo_url("https://github.com/acme/app.shortcut.com")
    assert key.provider == "github"


@pytest.mark.parametrize("pattern", ["^[a-z0-9]", "{0,63}"])
def test_identity_regexes_are_anchored(pattern):
    assert pattern in shortcut_client._SLUG_RE.pattern


@pytest.mark.parametrize(("raw", "slug"), [("acme", "acme"), (" ACME ", "acme"), ("a-b_c", "a-b_c")])
def test_check_slug(raw, slug):
    assert shortcut_client.check_slug(raw) == slug


@pytest.mark.parametrize("raw", ["", "a/b", "../x", "a b", "_x"])
def test_check_slug_refuses(raw):
    with pytest.raises(RepoUrlError):
        shortcut_client.check_slug(raw)


@pytest.mark.parametrize("raw", ["", "a/b", "..", ".hidden", "x" * 65])
def test_check_scope_refuses(raw):
    with pytest.raises(RepoUrlError):
        shortcut_client.check_scope(raw)


# ── RepoKey, host pin, terms ──────────────────────────────────────────────


def test_shortcut_is_a_registered_provider():
    assert "shortcut" in provider.PROVIDERS
    assert provider.normalize_provider("Shortcut") == "shortcut"


def test_the_host_is_pinned_whatever_the_client_sends():
    assert provider.normalize_host("evil.example", "shortcut") == "app.shortcut.com"
    key = provider.key_from_parts("acme", "all", "shortcut", "evil.example")
    assert key.host == "app.shortcut.com"


def test_client_for_shortcut_is_the_shortcut_client():
    assert provider.client_for(provider.RepoKey(provider="shortcut")) is shortcut_client


def test_shortcut_calls_take_no_host_kwarg():
    assert provider.call_kwargs(provider.RepoKey(provider="shortcut", owner="a", repo="all")) == {}


def test_web_url_is_the_workspace_page():
    key = provider.RepoKey(provider="shortcut", host="app.shortcut.com", owner="acme", repo="eng")
    assert key.web_url() == "https://app.shortcut.com/acme"


def test_tracked_items_url_is_the_stories_page():
    key = provider.RepoKey(provider="shortcut", host="app.shortcut.com", owner="acme", repo="all")
    assert provider.tracked_items_url(key) == "https://app.shortcut.com/acme/stories"


def test_terms_say_story():
    terms = provider.terms(provider.RepoKey(provider="shortcut"))
    assert terms["tracked_item"] == "story"
    assert terms["tracked_item_plural"] == "stories"
    assert terms["provider_name"] == "Shortcut"


@pytest.mark.parametrize(
    ("name", "has"), [("github", True), ("gitlab", True), ("azure", True), ("shortcut", False)]
)
def test_has_change_requests(name, has):
    assert provider.has_change_requests(provider.RepoKey(provider=name)) is has


def test_investigation_records_keep_the_issue_namespace():
    key = provider.RepoKey(provider="shortcut")
    assert provider.investigation_kind(key, "issue") == "issue"


def test_shortcut_story_url():
    from backend import shortcut_normalization as norm

    assert norm.story_url("acme", 7) == "https://app.shortcut.com/acme/story/7"
