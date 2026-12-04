"""Shortcut payload -> Issue Radar's GitHub-shaped rows.

Pure functions, no I/O. ``members`` maps a member UUID to its mention name;
``states`` maps a workflow-state id to ``{"name", "type"}`` (``type`` is one of
Shortcut's ``backlog`` / ``unstarted`` / ``started`` / ``done``).

    Shortcut                         ->  normalized
    story id                             number
    name / description                   title / body
    completed (state type "done")        state "closed", else "open"
    workflow state name                  work_item_state
    labels[].name                        labels
    owner_ids -> mention names           assignees
    requested_by_id -> mention name      author
    comment_ids / comments               comments (count)
"""

from __future__ import annotations

from typing import Any

WEB_HOST = "app.shortcut.com"
_NEUTRAL_COLOR = "ededed"


def story_url(slug: str, number: int) -> str:
    return f"https://{WEB_HOST}/{slug}/story/{int(number)}"


def label_color(raw: object) -> str:
    """``#AbCdEf`` -> ``abcdef``; anything else -> the neutral default."""
    text = str(raw or "").strip().lstrip("#").lower()
    if len(text) == 6 and all(c in "0123456789abcdef" for c in text):
        return text
    return _NEUTRAL_COLOR


def label_names(story: dict) -> list[str]:
    return [str(row["name"]) for row in story.get("labels") or [] if isinstance(row, dict) and row.get("name")]


def shape_label(row: dict) -> dict:
    return {
        "name": str(row.get("name") or ""),
        "color": label_color(row.get("color")),
        "description": str(row.get("description") or ""),
    }


def _login(members: dict[str, str], member_id: object) -> str | None:
    return members.get(str(member_id)) if member_id else None


def _logins(members: dict[str, str], ids: object) -> list[str]:
    return [login for login in (_login(members, i) for i in ids or []) if login]


def is_closed(story: dict, states: dict[int, dict]) -> bool:
    """Closed when Shortcut says ``completed`` or the state's type is ``done``."""
    if story.get("completed") is True:
        return True
    state = states.get(story.get("workflow_state_id"))  # type: ignore[arg-type]
    return bool(state and state.get("type") == "done")


def _comment_count(story: dict) -> int:
    if isinstance(story.get("comment_ids"), list):
        return len(story["comment_ids"])
    if isinstance(story.get("comments"), list):
        return len(story["comments"])
    return int(story.get("num_comments") or 0)


def _url(story: dict, slug: str) -> str:
    url = story.get("app_url")
    number = story.get("id")
    if isinstance(url, str) and url.startswith(f"https://{WEB_HOST}/"):
        return url
    return story_url(slug, number) if isinstance(number, int) else ""


def norm_issue(story: dict, *, slug: str, members: dict[str, str], states: dict[int, dict]) -> dict:
    """One story for the shared list view.

    List rows come from slim search, which omits ``description`` (Shortcut:
    "slim omits larger fulltext fields"), so ``body`` is "" here; the detail
    read (:func:`norm_issue_detail`) carries the real text.
    """
    state = states.get(story.get("workflow_state_id")) or {}  # type: ignore[arg-type]
    return {
        "number": story.get("id"),
        "title": str(story.get("name") or ""),
        "url": _url(story, slug),
        "labels": label_names(story),
        "comments": _comment_count(story),
        "reactions": 0,
        "thumbs_up": 0,
        "author_association": None,
        "updated_at": story.get("updated_at"),
        "created_at": story.get("created_at"),
        "state": "closed" if is_closed(story, states) else "open",
        "author": _login(members, story.get("requested_by_id")),
        "assignees": _logins(members, story.get("owner_ids")),
        "body": str(story.get("description") or ""),
        "work_item_state": str(state.get("name") or ""),
        "story_type": str(story.get("story_type") or ""),
    }


def norm_issue_detail(
    story: dict, *, slug: str, members: dict[str, str], states: dict[int, dict]
) -> dict:
    """One story for the shared detail view."""
    closed = is_closed(story, states)
    return {
        "number": story.get("id"),
        "title": str(story.get("name") or ""),
        "body": str(story.get("description") or ""),
        "state": "closed" if closed else "open",
        # Shortcut has no close reason that maps onto GitHub's two.
        "state_reason": None,
        "url": _url(story, slug),
        "author": _login(members, story.get("requested_by_id")),
        "author_association": None,
        "created_at": story.get("created_at"),
        "updated_at": story.get("updated_at"),
        "closed_at": story.get("completed_at") if closed else None,
        "closed_by": None,
        "comments": _comment_count(story),
        "locked": False,
        "labels": [shape_label(row) for row in story.get("labels") or [] if isinstance(row, dict)],
        "assignees": _logins(members, story.get("owner_ids")),
        "milestone": None,
        "reactions": None,
        "work_item_state": str((states.get(story.get("workflow_state_id")) or {}).get("name") or ""),  # type: ignore[arg-type]
        "story_type": str(story.get("story_type") or ""),
        "linked_pull_requests": [
            {
                "number": pr.get("number"),
                "title": str(pr.get("title") or ""),
                "url": str(pr.get("url") or ""),
                "merged": bool(pr.get("merged")),
                "closed": bool(pr.get("closed")),
            }
            for pr in story.get("pull_requests") or []
            if isinstance(pr, dict)
        ],
    }


def norm_comment(comment: dict, members: dict[str, str]) -> dict:
    """One story comment as a timeline ``comment`` event."""
    return {
        "kind": "comment",
        "id": comment.get("id"),
        "actor": _login(members, comment.get("author_id")),
        "created_at": comment.get("created_at"),
        "updated_at": comment.get("updated_at") or comment.get("created_at"),
        "body": str(comment.get("text") or ""),
        "author_association": None,
        "reactions": None,
    }


def ref_summary(
    story: dict, *, slug: str, members: dict[str, str], states: dict[int, dict]
) -> dict:
    """Compact hover-card summary of one story. ``is_pr`` is always False."""
    closed = is_closed(story, states)
    return {
        "number": story.get("id"),
        "title": str(story.get("name") or ""),
        "state": "closed" if closed else "open",
        "state_reason": None,
        "url": _url(story, slug),
        "author": _login(members, story.get("requested_by_id")),
        "author_association": None,
        "created_at": story.get("created_at"),
        "updated_at": story.get("updated_at"),
        "closed_at": story.get("completed_at") if closed else None,
        "comments": _comment_count(story),
        "is_pr": False,
        "draft": False,
        "merged_at": None,
        "labels": [
            {"name": row["name"], "color": label_color(row.get("color"))}
            for row in story.get("labels") or []
            if isinstance(row, dict) and row.get("name")
        ],
    }


def state_map(workflows: Any) -> dict[int, dict]:
    """``GET /workflows`` -> ``{state_id: {"name", "type", "workflow_id", "position"}}``."""
    out: dict[int, dict] = {}
    for workflow in workflows or []:
        if not isinstance(workflow, dict):
            continue
        for state in workflow.get("states") or []:
            if isinstance(state, dict) and isinstance(state.get("id"), int):
                out[state["id"]] = {
                    "name": str(state.get("name") or ""),
                    "type": str(state.get("type") or ""),
                    "workflow_id": workflow.get("id"),
                    "position": state.get("position") or 0,
                }
    return out


def member_map(members: Any) -> dict[str, str]:
    """``GET /members`` -> ``{uuid: mention_name}``."""
    out: dict[str, str] = {}
    for member in members or []:
        if not isinstance(member, dict):
            continue
        profile = member.get("profile") if isinstance(member.get("profile"), dict) else {}
        mention = profile.get("mention_name") or member.get("mention_name")
        if member.get("id") and mention:
            out[str(member["id"])] = str(mention)
    return out
