"""``/azure/work-items``: Azure DevOps work items across every connected organization.

The per-repo issue list answers for ONE project, because an Azure repository's
work items are the project's. This route answers across the organization: the
items assigned to or created by the signed-in user in any project, or every item
in the projects the user has connected. Read on demand by the Work items
dashboard, never in the background.

The organizations come from the connected Azure repositories, so the route never
reaches an organization the user has not connected a repository from. Each one is
one WIQL query plus one batched hydrate through the user's existing ``az``
session. An organization whose read fails comes back with an error code instead
of failing the whole response; ``az``'s own stderr is logged, never returned.
"""

from __future__ import annotations

import asyncio
import logging
from functools import partial
from typing import Any

from aiohttp import web

from .. import azure_client, provider, store
from ..errors import ProviderSetupError

logger = logging.getLogger("kirocrew.app.issue-radar")

#: States the route accepts, mapped to the client's own.
_WORK_ITEM_STATES = ("open", "closed", "all")


def _connected_azure() -> dict[str, dict[str, list[str]]]:
    """``{org: {project: [repo, ...]}}`` for the connected Azure repositories."""
    out: dict[str, dict[str, list[str]]] = {}
    for entry in store.list_connected_repos():
        if not isinstance(entry, dict) or not entry.get("owner") or not entry.get("repo"):
            continue
        key = provider.key_from_parts(
            str(entry["owner"]), str(entry["repo"]), entry.get("provider"), entry.get("host")
        )
        if key.provider != provider.AZURE or "/" not in key.owner:
            continue
        org, project = key.owner.split("/", 1)
        out.setdefault(org, {}).setdefault(project, []).append(key.repo)
    return out


async def _handle_azure_work_items(request: web.Request) -> web.Response:
    """GET /azure/work-items?scope=assigned|created|projects&state=open|closed|all

    -> ``{"orgs": [{org, error, truncated}], "items": [...], "scope", "state"}``.

    Each item is the shared work-item list row plus ``org``, ``project``, ``type``
    and ``repo``: the first connected repository of the item's project, or
    ``None`` when none is connected, so the dashboard knows whether it can open
    the item inside Issue Radar.
    """
    scope = (request.query.get("scope") or "assigned").strip().lower()
    state = (request.query.get("state") or "open").strip().lower()
    if scope not in azure_client.ORG_WORK_ITEM_SCOPES:
        return web.json_response({"error": "unknown scope", "code": "bad_scope"}, status=400)
    if state not in _WORK_ITEM_STATES:
        return web.json_response({"error": "unknown state", "code": "bad_state"}, status=400)

    connected = await asyncio.to_thread(_connected_azure)
    orgs: list[dict[str, Any]] = []
    items: list[dict[str, Any]] = []
    for org in sorted(connected):
        projects = connected[org]
        row: dict[str, Any] = {"org": org, "error": None, "truncated": False}
        try:
            result = await asyncio.to_thread(
                partial(
                    azure_client.list_org_work_items,
                    org,
                    scope=scope,
                    state=state,
                    projects=sorted(projects),
                    host=provider.AZURE_HOST,
                )
            )
        except ProviderSetupError as exc:
            logger.warning("issue-radar work-items: az unavailable for %s: %s", org, exc)
            row["error"] = "az_setup"
        except Exception:  # noqa: BLE001 -- one organization must not fail the response
            logger.warning("issue-radar work-items failed for %s", org, exc_info=True)
            row["error"] = "provider_error"
        else:
            row["truncated"] = bool(result.get("truncated"))
            for item in result.get("items") or []:
                repos = projects.get(str(item.get("project") or ""))
                items.append({**item, "org": org, "repo": repos[0] if repos else None})
        orgs.append(row)
    items.sort(key=lambda i: str(i.get("updated_at") or ""), reverse=True)
    return web.json_response({"orgs": orgs, "items": items, "scope": scope, "state": state})
