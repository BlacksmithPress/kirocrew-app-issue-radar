"""Shortcut (shortcut.com) client for Issue Radar.

The fourth function-for-function mirror of :mod:`github_client`: same public
names, same positional arguments, same return shapes, so the routes need no
branch for it. Normalization lives in :mod:`shortcut_normalization`, HTTPS and the
token in :mod:`shortcut_transport`.

Identity. Shortcut has no repositories, so a connection is a SCOPE inside one
workspace:

    owner = the workspace URL slug         (app.shortcut.com/<slug>/...)
    repo  = "all"                          every story in the workspace
          | a team's mention name or id    stories whose team (group) is that team

The API token decides which workspace is reachable; :func:`verify_repo_access`
refuses a URL whose slug is not the token's workspace, and every other call
refuses a connection whose slug is not the workspace saved with the token.

What Shortcut does not have. No pull requests, merges, checks, reviews or CI
runs: the PR reads answer empty, and every PR write refuses with
:class:`ProviderInvalidInputError`, which the routes map to a 400. The UI hides
those surfaces for Shortcut (``providerTerms().hasChangeRequests``). Linked PRs a
story carries are shown on the story's detail instead.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from . import comment_batch
from . import shortcut_normalization as norm
from . import shortcut_transport as transport
from ._host import redact_credentials, redact_exfiltration_urls
from .errors import (
    ProviderCliError,
    ProviderInvalidInputError,
    ProviderPermissionError,
    ProviderSetupError,
    PrSearchError,
    RepoUrlError,
)

# Historical aliases, mirroring github_client so provider-agnostic callers can
# use either module interchangeably (see errors.py for why these are aliases).
GhCliError = ProviderCliError
GhInvalidInputError = ProviderInvalidInputError
GhPermissionError = ProviderPermissionError
GhSetupError = ProviderSetupError

__all__ = ["GhCliError", "GhInvalidInputError", "GhPermissionError", "GhSetupError", "RepoUrlError"]

WEB_HOST = norm.WEB_HOST
SCOPE_ALL = "all"

TIMEOUT_SEC = transport.TIMEOUT_SEC
PAGINATE_TIMEOUT_SEC = transport.PAGINATE_TIMEOUT_SEC

# Constants the routes read off every client.
PR_SEARCH_MAX = 300
PR_MERGE_METHODS: tuple[str, ...] = ()
PR_REVIEW_EVENTS: tuple[str, ...] = ()
CONTRIB_WINDOW_DAYS = 30
MAX_WINDOW_DAYS = 3650

#: How many recently closed stories the closed list shows, and how far back it looks.
_CLOSED_LIMIT = 100
_CLOSED_WINDOW_DAYS = 90
_FIRST_PAGE = 50
#: How far back the watcher's poll looks for newly created stories.
_RECENT_WINDOW_DAYS = 7

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_SCOPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_THREAD_RE = re.compile(r"^[0-9]{1,18}$")
_LABEL_MAX = 128

_NO_PRS = "Shortcut has no pull requests"


# ── identity ───────────────────────────────────────────────────────────────


def check_slug(raw: str) -> str:
    slug = str(raw or "").strip().lower()
    if not _SLUG_RE.match(slug):
        raise RepoUrlError(f"not a Shortcut workspace slug: {raw!r}")
    return slug


def check_scope(raw: str) -> str:
    scope = str(raw or "").strip()
    if not _SCOPE_RE.match(scope):
        raise RepoUrlError(f"not a Shortcut team: {raw!r}")
    return scope


def parse_shortcut_repo_url(link: str) -> tuple[str, str]:
    """``(slug, scope)`` from a Shortcut web URL.

    Accepted:
      ``https://app.shortcut.com/<slug>``                   -> (slug, "all")
      ``https://app.shortcut.com/<slug>/<any page>``        -> (slug, "all")
      ``https://app.shortcut.com/<slug>/team/<team>``       -> (slug, team)
      ``https://app.shortcut.com/<slug>/settings/team/<team>`` -> (slug, team)
    """
    from urllib.parse import urlparse

    try:
        parsed = urlparse(str(link or "").strip())
        host = (parsed.hostname or "").lower().rstrip(".")
    except ValueError as exc:
        raise RepoUrlError(f"unparseable URL: {link!r}") from exc
    if parsed.scheme != "https" or host != WEB_HOST:
        raise RepoUrlError(f"not a Shortcut URL (expected https://{WEB_HOST}/...): {link!r}")
    parts = [p for p in parsed.path.split("/") if p]
    if not parts:
        raise RepoUrlError("a Shortcut URL needs the workspace: https://app.shortcut.com/<workspace>")
    slug = check_slug(parts[0])
    rest = [p.lower() for p in parts[1:3]]
    if rest[:1] == ["team"] and len(parts) >= 3:
        return slug, check_scope(parts[2])
    if rest[:2] == ["settings", "team"] and len(parts) >= 4:
        return slug, check_scope(parts[3])
    return slug, SCOPE_ALL


# ── shared reads ───────────────────────────────────────────────────────────


def _workspace(owner: str) -> str:
    """``owner`` as a slug, refused unless the stored token was saved for that workspace.

    A token replaced by one for another workspace must not let an old connection
    read or change the new workspace's stories by number.
    """
    slug = check_slug(owner)
    token_slug = transport.token_workspace()
    if token_slug != slug:
        raise ProviderPermissionError(
            f"the saved Shortcut token is for workspace {token_slug!r}, "
            f"but this connection is for workspace {slug!r}"
        )
    return slug


def _members(timeout: float) -> dict[str, str]:
    return norm.member_map(transport.request("GET", "/members", timeout=timeout))


def _states(timeout: float) -> dict[int, dict]:
    return norm.state_map(transport.request("GET", "/workflows", timeout=timeout))


def _group(scope: str, timeout: float) -> dict | None:
    """The team a scope names, or None for the whole workspace."""
    if scope == SCOPE_ALL:
        return None
    groups = transport.request("GET", "/groups", timeout=timeout) or []
    wanted = scope.lower()
    for group in groups:
        if not isinstance(group, dict):
            continue
        if str(group.get("id") or "").lower() == wanted or str(group.get("mention_name") or "").lower() == wanted:
            return group
    raise ProviderCliError(f"no Shortcut team {scope!r} in this workspace")


def _story(number: int, timeout: float) -> dict:
    story = transport.request("GET", f"/stories/{int(number)}", timeout=timeout)
    if not isinstance(story, dict):
        raise ProviderCliError(f"could not read Shortcut story {int(number)}")
    return story


def _query(group: dict | None) -> str:
    """The search query for one scope's open stories.

    The results are ALSO filtered locally by state and team (see
    :func:`_list`), so the query only has to be a superset.
    """
    parts = ["!is:done", "!is:archived"]
    if group is not None and group.get("mention_name"):
        parts.append(f"team:{group['mention_name']}")
    return " ".join(parts)


def _in_scope(story: dict, group: dict | None) -> bool:
    if story.get("archived"):
        return False
    return group is None or str(story.get("group_id") or "") == str(group.get("id") or "")


def _list(
    owner: str, repo: str, *, timeout: float, extra: str = "", limit: int = transport.SEARCH_RESULT_CAP
) -> list[dict]:
    """Open stories in the scope (all, or up to ``limit`` matching ``extra``), newest update first."""
    slug = _workspace(owner)
    group = _group(check_scope(repo), timeout)
    states = _states(timeout)
    members = _members(timeout)
    query = f"{_query(group)} {extra}".strip()
    stories, _ = transport.search_stories(query, timeout=timeout, limit=limit)
    rows = [
        norm.norm_issue(s, slug=slug, members=members, states=states)
        for s in stories
        if _in_scope(s, group) and not norm.is_closed(s, states)
    ]
    rows.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)
    return rows


def _closed_rows(owner: str, repo: str, *, timeout: float) -> list[dict]:
    """Stories completed in the last ``_CLOSED_WINDOW_DAYS``, newest update first.

    ``POST /stories/search`` filters by completion date on the server, so the
    newest closed stories are never cut off by an arbitrary search prefix.
    """
    slug = _workspace(owner)
    group = _group(check_scope(repo), timeout)
    states = _states(timeout)
    members = _members(timeout)
    since = datetime.now(timezone.utc) - timedelta(days=_CLOSED_WINDOW_DAYS)
    body: dict = {
        "completed_at_start": since.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "workflow_state_types": ["done"],
        "archived": False,
    }
    if group is not None:
        body["group_id"] = group.get("id")
    stories = transport.request("POST", "/stories/search", body=body, timeout=timeout) or []
    if not isinstance(stories, list):
        raise ProviderCliError("Shortcut story search returned an unexpected shape")
    rows = [
        norm.norm_issue(s, slug=slug, members=members, states=states)
        for s in stories
        if isinstance(s, dict) and _in_scope(s, group) and norm.is_closed(s, states)
    ]
    rows.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)
    return rows[:_CLOSED_LIMIT]


def _me(timeout: float) -> dict:
    me = transport.request("GET", "/member", timeout=timeout)
    if not isinstance(me, dict):
        raise ProviderCliError("Shortcut did not say who the token belongs to")
    return me


_workspace_slug = transport.workspace_slug


def _permissions(timeout: float) -> dict:
    """GitHub's permission object from the token owner's workspace role.

    Shortcut roles: ``owner`` / ``admin`` / ``member`` / ``observer``. An
    observer can read only.
    """
    role = str(_me(timeout).get("role") or "member").lower()  # MemberInfo carries the role
    can_write = role != "observer"
    is_admin = role in ("owner", "admin")
    return {"admin": is_admin, "maintain": is_admin, "push": can_write, "triage": can_write, "pull": True}


# ── reads ──────────────────────────────────────────────────────────────────


@transport.one_token
def verify_repo_access(owner: str, repo: str, *, timeout: float = TIMEOUT_SEC) -> dict:
    """Check the token reaches ``owner``'s workspace and the scope exists.

    Asks Shortcut itself (``/member``), not the slug stored beside the token.
    """
    slug = check_slug(owner)
    scope = check_scope(repo)
    me = _me(timeout)
    token_slug = _workspace_slug(me)
    if not token_slug:
        # Fail closed: an unchecked slug would save a connection to any workspace name.
        raise ProviderPermissionError("Shortcut did not name the token's workspace; cannot check the URL")
    if token_slug != slug:
        raise ProviderPermissionError(
            f"the Shortcut token belongs to workspace {token_slug!r}, not {slug!r}"
        )
    group = _group(scope, timeout)
    open_rows = _list(slug, scope, timeout=transport.PAGINATE_TIMEOUT_SEC)
    return {
        "full_name": f"{slug}/{scope}",
        "private": True,
        "open_issues_count": len(open_rows),
        "description": str(group.get("name") or "") if group else f"All stories in {slug}",
        "permissions": _permissions(timeout),
    }


@transport.one_token
def get_repo_permissions(owner: str, repo: str, *, timeout: float = TIMEOUT_SEC) -> dict:
    _workspace(owner)
    check_scope(repo)
    return _permissions(timeout)


@transport.one_token
def list_open_issues(owner: str, repo: str, *, timeout: float = PAGINATE_TIMEOUT_SEC) -> list[dict]:
    return _list(owner, repo, timeout=timeout)


@transport.one_token
def list_open_issues_first_page(owner: str, repo: str, *, timeout: float = TIMEOUT_SEC) -> list[dict]:
    """The newest ``_FIRST_PAGE`` open stories.

    Search order is not recency, so a search prefix would not be the newest
    stories: the whole open set (<= 1000) is read and sorted, then cut.
    """
    return _list(owner, repo, timeout=timeout)[:_FIRST_PAGE]


@transport.one_token
def list_closed_issues(owner: str, repo: str, *, timeout: float = TIMEOUT_SEC) -> list[dict]:
    return _closed_rows(owner, repo, timeout=timeout)


@transport.one_token
def list_recent_open_issues(
    owner: str, repo: str, limit: int = 30, *, timeout: float = TIMEOUT_SEC
) -> list[dict]:
    """Newest open stories by CREATION time (the watcher's poll).

    One search page of stories created in the last ``_RECENT_WINDOW_DAYS``,
    not the whole open set.
    shortcut: a scope creating more than one page (250) of stories in the window
    may miss its newest on a poll; narrow the window if that ever happens.
    """
    capped = max(1, min(int(limit), transport.SEARCH_PAGE_SIZE))
    since = (datetime.now(timezone.utc) - timedelta(days=_RECENT_WINDOW_DAYS)).strftime("%Y-%m-%d")
    rows = _list(owner, repo, timeout=timeout, extra=f"created:{since}..*", limit=transport.SEARCH_PAGE_SIZE)
    rows.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
    return rows[:capped]


@transport.one_token
def list_repo_labels(owner: str, repo: str, *, timeout: float = TIMEOUT_SEC) -> list[dict]:
    """Every label in the workspace (Shortcut labels are workspace-wide)."""
    _workspace(owner)
    check_scope(repo)
    rows = transport.request("GET", "/labels", params={"slim": "true"}, timeout=timeout) or []
    return [
        norm.shape_label(row)
        for row in rows
        if isinstance(row, dict) and row.get("name") and not row.get("archived")
    ]


@transport.one_token
def list_repo_collaborators(owner: str, repo: str, *, timeout: float = PAGINATE_TIMEOUT_SEC) -> list[dict]:
    """Active workspace members (only the team's, for a team scope)."""
    _workspace(owner)
    group = _group(check_scope(repo), timeout)
    team = {str(i) for i in group.get("member_ids") or []} if group else None
    members = transport.request("GET", "/members", timeout=timeout) or []
    rows = []
    for member in members:
        if not isinstance(member, dict) or member.get("disabled"):
            continue
        if team is not None and str(member.get("id")) not in team:
            continue
        login = norm.member_map([member]).get(str(member.get("id")))
        if not login:
            continue
        role = str(member.get("role") or "member").lower()
        role_name = "admin" if role in ("owner", "admin") else "read" if role == "observer" else "write"
        rows.append({"login": login, "role_name": role_name})
    return rows


def derive_members(issues: list[dict]) -> list[dict]:
    """Fallback roster: always empty (Shortcut reports no author association)."""
    del issues
    return []


@transport.one_token
def get_current_login(*, timeout: float = TIMEOUT_SEC) -> str | None:
    """The token owner's mention name, or None when unavailable.

    A missing or refused token is re-raised, as ``gitlab_client`` does, so the
    Connect panel answers ``setup_required`` and shows the token field.
    """
    try:
        return str(_me(timeout).get("mention_name") or "") or None
    except ProviderSetupError:
        raise
    except ProviderCliError:
        return None


@transport.one_token
def list_contributed_repos(
    login: str, *, within_days: int = CONTRIB_WINDOW_DAYS, timeout: float = PAGINATE_TIMEOUT_SEC
) -> tuple[list[dict], bool]:
    """The connect picker: the whole workspace, then each active team."""
    del login, within_days  # the token decides the workspace; teams have no activity date
    slug = _workspace_slug(_me(timeout))
    if not slug:
        raise ProviderCliError("Shortcut did not name the token's workspace")
    rows = [
        {
            "owner": slug,
            "repo": SCOPE_ALL,
            "full_name": f"{slug}/{SCOPE_ALL}",
            "pushed_at": None,
            "private": True,
            "description": f"All stories in {slug}",
        }
    ]
    for group in transport.request("GET", "/groups", timeout=timeout) or []:
        if not isinstance(group, dict) or group.get("archived"):
            continue
        mention = str(group.get("mention_name") or "")
        if not _SCOPE_RE.match(mention) or mention.lower() == SCOPE_ALL:
            continue
        rows.append(
            {
                "owner": slug,
                "repo": mention,
                "full_name": f"{slug}/{mention}",
                "pushed_at": None,
                "private": True,
                "description": str(group.get("name") or ""),
            }
        )
    return rows, False


@transport.one_token
def get_issue_detail(owner: str, repo: str, number: int, *, timeout: float = TIMEOUT_SEC) -> dict:
    slug = _workspace(owner)
    check_scope(repo)
    story = _story(number, timeout)
    return norm.norm_issue_detail(story, slug=slug, members=_members(timeout), states=_states(timeout))


@transport.one_token
def list_issue_timeline(
    owner: str, repo: str, number: int, *, timeout: float = PAGINATE_TIMEOUT_SEC
) -> list[dict]:
    """The story's comments, oldest first."""
    _workspace(owner)
    check_scope(repo)
    story = _story(number, timeout)
    members = _members(timeout)
    comments = [c for c in story.get("comments") or [] if isinstance(c, dict) and not c.get("deleted")]
    comments.sort(key=lambda c: str(c.get("created_at") or ""))
    return [norm.norm_comment(c, members) for c in comments]


@transport.one_token
def get_ref_summary(owner: str, repo: str, number: int, *, timeout: float = TIMEOUT_SEC) -> dict:
    slug = _workspace(owner)
    check_scope(repo)
    story = _story(number, timeout)
    return norm.ref_summary(story, slug=slug, members=_members(timeout), states=_states(timeout))


@transport.one_token
def probe_open_list(owner: str, repo: str, kind: str, *, timeout: float = TIMEOUT_SEC) -> dict:
    """``{"total_count", "top_updated_at"}`` for the scope's open stories."""
    if kind not in ("issue", "pr"):
        raise ProviderCliError(f"unsupported probe kind: {kind!r}")
    if kind == "pr":
        raise ProviderCliError(_NO_PRS)
    rows = _list(owner, repo, timeout=timeout)
    top = max((str(r.get("updated_at") or "") for r in rows), default="")
    return {"total_count": len(rows), "top_updated_at": top or None}


# ── pull-request reads: Shortcut has none ──────────────────────────────────


def list_pr_timeline(owner: str, repo: str, number: int, *, timeout: float = PAGINATE_TIMEOUT_SEC) -> list[dict]:
    del owner, repo, number, timeout
    return []


def list_open_pulls(owner: str, repo: str, *, timeout: float = PAGINATE_TIMEOUT_SEC) -> list[dict]:
    del owner, repo, timeout
    return []


def list_open_pulls_first_page(owner: str, repo: str, *, timeout: float = TIMEOUT_SEC) -> list[dict]:
    del owner, repo, timeout
    return []


def list_closed_pulls(owner: str, repo: str, *, timeout: float = TIMEOUT_SEC) -> list[dict]:
    del owner, repo, timeout
    return []


def get_pr_detail(
    owner: str, repo: str, number: int, *, timeout: float = TIMEOUT_SEC, resolve_mergeable: bool = True
) -> dict:
    del owner, repo, number, timeout, resolve_mergeable
    raise ProviderInvalidInputError(_NO_PRS)


def list_pr_checks(owner: str, repo: str, sha: str, *, timeout: float = TIMEOUT_SEC) -> list[dict]:
    del owner, repo, sha, timeout
    return []


def summarize_checks(checks: list[dict]) -> dict:
    del checks
    return {"checks_counts": None, "checks_state": None, "checks_truncated": False}


def enrich_pulls(owner: str, repo: str, pulls: list[dict], state: str) -> list[dict]:
    del owner, repo, state
    return pulls


def enrich_pulls_by_number(owner: str, repo: str, pulls: list[dict]) -> list[dict]:
    del owner, repo
    return pulls


def enrichment_complete(pulls: list[dict]) -> bool:
    del pulls
    return True


def build_pr_search_query(
    owner: str,
    repo: str,
    *,
    state: str = "open",
    author: str | None = None,
    assignee: str | None = None,
    review_requested: str | None = None,
) -> str:
    del owner, repo, state, author, assignee, review_requested
    raise PrSearchError(_NO_PRS)


def search_pulls(
    owner: str,
    repo: str,
    *,
    state: str = "open",
    author: str | None = None,
    assignee: str | None = None,
    review_requested: str | None = None,
    timeout: float = PAGINATE_TIMEOUT_SEC,
    limit: int = PR_SEARCH_MAX,
) -> list[dict]:
    del owner, repo, state, author, assignee, review_requested, timeout, limit
    return []


def list_pr_workflow_runs(owner: str, repo: str, sha: str, *, timeout: float = TIMEOUT_SEC) -> list[dict]:
    del owner, repo, sha, timeout
    return []


# ── story writes ───────────────────────────────────────────────────────────


def _check_label(name: str) -> str:
    text = str(name or "").strip()
    if not text or len(text) > _LABEL_MAX or any(ord(c) < 32 for c in text):
        raise ProviderInvalidInputError(f"not a valid Shortcut label: {name!r}", values=[str(name)])
    return text


def _put_story(number: int, body: dict, timeout: float) -> dict:
    data = transport.request("PUT", f"/stories/{int(number)}", body=body, timeout=timeout)
    if not isinstance(data, dict):
        raise ProviderCliError(f"Shortcut did not return story {int(number)} after the update")
    return data


def _bulk_update(number: int, delta: dict, timeout: float) -> dict:
    """Apply add/remove DELTAS to one story via ``PUT /stories/bulk``.

    Deltas, not a full list: an edit someone else made between our read and our
    write is kept, not overwritten.
    """
    data = transport.request(
        "PUT", "/stories/bulk", body={"story_ids": [int(number)], **delta}, timeout=timeout
    )
    story = data[0] if isinstance(data, list) and data and isinstance(data[0], dict) else None
    if story is None:
        raise ProviderCliError(f"Shortcut did not return story {int(number)} after the update")
    return story


def _label_rows(story: dict) -> list[dict]:
    return [norm.shape_label(row) for row in story.get("labels") or [] if isinstance(row, dict)]


@transport.one_token
def add_issue_labels(
    owner: str, repo: str, number: int, labels: list[str], *, timeout: float = TIMEOUT_SEC
) -> list[dict]:
    _workspace(owner)
    check_scope(repo)
    wanted = list(dict.fromkeys(_check_label(n) for n in labels))
    if not wanted:
        return _label_rows(_story(number, timeout))
    story = _bulk_update(number, {"labels_add": [{"name": n} for n in wanted]}, timeout)
    return _label_rows(story)


@transport.one_token
def remove_issue_label(
    owner: str, repo: str, number: int, label: str, *, timeout: float = TIMEOUT_SEC
) -> list[dict] | None:
    _workspace(owner)
    check_scope(repo)
    target = _check_label(label)
    return _label_rows(_bulk_update(number, {"labels_remove": [{"name": target}]}, timeout))


def _target_state(states: dict[int, dict], workflow_id: object, closed: bool) -> int:
    """The first state of ``workflow_id`` that means closed (``done``) or open."""
    order = ("done",) if closed else ("unstarted", "backlog", "started")
    candidates = [
        (sid, s) for sid, s in states.items() if s.get("workflow_id") == workflow_id
    ]
    for wanted in order:
        matches = sorted(
            (s["position"], sid) for sid, s in candidates if s.get("type") == wanted
        )
        if matches:
            return matches[0][1]
    raise ProviderCliError(f"the story's workflow has no {'done' if closed else 'open'} state")


@transport.one_token
def set_issue_state(
    owner: str,
    repo: str,
    number: int,
    state: str,
    state_reason: str | None = None,
    *,
    timeout: float = TIMEOUT_SEC,
) -> dict:
    """Close (first ``done`` state) or reopen (first ``unstarted`` state) a story.

    ``state_reason`` is accepted for parity and ignored.
    """
    del state_reason
    _workspace(owner)
    check_scope(repo)
    if state not in ("open", "closed"):
        raise ProviderCliError(f"invalid story state: {state!r}")
    story = _story(number, timeout)
    states = _states(timeout)
    current = states.get(story.get("workflow_state_id")) or {}  # type: ignore[arg-type]
    workflow_id = story.get("workflow_id") or current.get("workflow_id")
    target = _target_state(states, workflow_id, state == "closed")
    data = _put_story(number, {"workflow_state_id": target}, timeout)
    resolved = "closed" if norm.is_closed(data, states) else "open"
    return {"state": resolved, "state_reason": None}


@transport.one_token
def set_issue_assignees(
    owner: str, repo: str, number: int, assignees: list[str], *, timeout: float = TIMEOUT_SEC
) -> list[str]:
    """Make the story's owners ``assignees``. Returns the mention names that stuck.

    Sent as deltas against the story's current owners. An owner with no
    mention name in ``/members`` is invisible in the UI, so it is never removed.
    """
    _workspace(owner)
    check_scope(repo)
    members = _members(timeout)
    by_login = {login.lower(): uuid for uuid, login in members.items()}
    unknown = [a for a in assignees if str(a).lower() not in by_login]
    if unknown:
        raise ProviderInvalidInputError(
            f"not members of this Shortcut workspace: {', '.join(unknown)}", values=unknown
        )
    wanted = list(dict.fromkeys(by_login[str(a).lower()] for a in assignees))
    current = [str(i) for i in _story(number, timeout).get("owner_ids") or []]
    delta = {
        "owner_ids_add": [i for i in wanted if i not in current],
        "owner_ids_remove": [i for i in current if i in members and i not in wanted],
    }
    delta = {k: v for k, v in delta.items() if v}
    data = _bulk_update(number, delta, timeout) if delta else {"owner_ids": current}
    return [members[i] for i in data.get("owner_ids") or [] if i in members]


@transport.one_token
def create_label(
    owner: str,
    repo: str,
    name: str,
    color: str = "888888",
    description: str = "",
    *,
    timeout: float = TIMEOUT_SEC,
) -> dict:
    """Create a workspace label, or return the existing one of that name."""
    label = _check_label(name)
    existing = {row["name"]: row for row in list_repo_labels(owner, repo, timeout=timeout)}
    if label in existing:
        return existing[label]
    body = {"name": label, "color": f"#{norm.label_color(color)}"}
    if description:
        body["description"] = str(description)[:1024]
    data = transport.request("POST", "/labels", body=body, timeout=timeout)
    return norm.shape_label(data if isinstance(data, dict) else body)


def _comment_text(body: str) -> str:
    """Refuse an empty body, then redact before the text can leave the machine."""
    text = (body or "").strip()
    if not text:
        raise ProviderCliError("a comment needs a body")
    text, _ = redact_exfiltration_urls(text)
    text, _ = redact_credentials(text)
    return text


def _post_comment(number: int, body: str, timeout: float, parent_id: int | None = None) -> dict:
    payload: dict = {"text": _comment_text(body)}
    if parent_id is not None:
        payload["parent_id"] = parent_id
    data = transport.request("POST", f"/stories/{int(number)}/comments", body=payload, timeout=timeout)
    data = data if isinstance(data, dict) else {}
    return {"id": data.get("id"), "url": data.get("app_url"), "created_at": data.get("created_at")}


@transport.one_token
def add_issue_comment(
    owner: str, repo: str, number: int, body: str, *, timeout: float = TIMEOUT_SEC
) -> dict:
    _workspace(owner)
    check_scope(repo)
    return _post_comment(number, body, timeout)


@transport.one_token
def post_comment_batch(
    owner: str, repo: str, number: int, target: str, items: list[dict], *, timeout: float = TIMEOUT_SEC
) -> dict:
    """Post story comments (and replies to a comment id) one after another."""
    _workspace(owner)
    check_scope(repo)
    if target != comment_batch.TARGET_ISSUE:
        raise ProviderInvalidInputError(_NO_PRS)

    # Every reply id is checked BEFORE the first post, so a bad one cannot
    # leave half a batch on the story.
    parents = [
        int(comment_batch.require_thread_id(item["thread_id"], _THREAD_RE, "Shortcut"))
        if item.get("thread_id") else None
        for item in items
    ]
    queue = iter(parents)

    def post_one(item: dict) -> dict:
        return _post_comment(number, item["body"], timeout, next(queue))

    return comment_batch.post_sequentially(items, post_one)


# ── pull-request writes: refused ───────────────────────────────────────────


def set_pr_state(owner: str, repo: str, number: int, state: str, *, timeout: float = TIMEOUT_SEC) -> dict:
    del owner, repo, number, state, timeout
    raise ProviderInvalidInputError(_NO_PRS)


def submit_pr_review(
    owner: str, repo: str, number: int, event: str, body: str = "", head_sha: str = "",
    *, timeout: float = TIMEOUT_SEC,
) -> dict:
    del owner, repo, number, event, body, head_sha, timeout
    raise ProviderInvalidInputError(_NO_PRS)


def add_pr_comment(owner: str, repo: str, number: int, body: str, *, timeout: float = TIMEOUT_SEC) -> dict:
    del owner, repo, number, body, timeout
    raise ProviderInvalidInputError(_NO_PRS)


def merge_pull_request(
    owner: str, repo: str, number: int, method: str = "SQUASH", head_sha: str = "",
    *, timeout: float = TIMEOUT_SEC,
) -> dict:
    del owner, repo, number, method, head_sha, timeout
    raise ProviderInvalidInputError(_NO_PRS)


def enable_auto_merge(
    owner: str, repo: str, number: int, method: str = "SQUASH", *, timeout: float = TIMEOUT_SEC
) -> dict:
    del owner, repo, number, method, timeout
    raise ProviderInvalidInputError(_NO_PRS)


def disable_auto_merge(owner: str, repo: str, number: int, *, timeout: float = TIMEOUT_SEC) -> dict:
    del owner, repo, number, timeout
    raise ProviderInvalidInputError(_NO_PRS)


def cancel_workflow_run(owner: str, repo: str, run_id: int, *, timeout: float = TIMEOUT_SEC) -> dict:
    del owner, repo, run_id, timeout
    raise ProviderInvalidInputError(_NO_PRS)


def rerun_workflow_run(
    owner: str, repo: str, run_id: int, *, failed_only: bool = False, timeout: float = TIMEOUT_SEC
) -> dict:
    del owner, repo, run_id, failed_only, timeout
    raise ProviderInvalidInputError(_NO_PRS)
