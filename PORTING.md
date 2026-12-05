# Porting notes: built-in → external app

## The crews' auto-approve grant: `ctx.auto_approve`

An unattended crew's chat session runs with nobody watching, so its tool calls are
approved by a bounded, audited grant on the crew's own slot. The built-in once
minted it with its own call into the core's private `SafetyOverride`; the owner
approved a generic App Kit seam for it (#26967, ruling 1), and Kiro Crew #32667
added it (`apps/worker_auto_approve.py`, `permissions.workerAutoApprove`,
`ctx.auto_approve`). The wheel built-in now declares the permission and holds the
grant through that seam, and so does this copy:

- `app.json` declares `"workerAutoApprove": true`, as the wheel built-in's does
  (`tests/test_manifest_contract.py` compares the two).
- `backend/_host.py` `worker_grants()` is the crew modules' handle: `hold`,
  `holds`, `release`, `release_slot`, `scope` and `source`, each forwarded to the
  `ctx.auto_approve` of the context `register_routes` / `on_startup` bound. The
  crew code (`crew_runtime_session.py`, `crew_runtime_supervision.py`) keeps the
  wheel's TTL, slide, re-mint and revocation paths and the same scope keys
  (`app:issue-radar:grant:crew-<id>:autoapprove`); whether a slot holds its grant
  is `holds`, never a read of the slot.
- The seam decides every grant: the live declaration, the owner's approval and
  `enabled`, the app's own slots and scope keys only, the approval-mode ceiling, a
  fail-closed SEL audit, the 24 h cap, and every grant ended when the app is
  disabled, uninstalled or loses trust.
- Without the seam (a gateway older than #32667, or a context built while the
  owner has not approved the permission) nothing is granted: an unattended crew
  takes no turn and an attended crew's tool calls go through the ordinary approval
  prompt. A revocation still takes a grant off the slot.
- Nothing in `backend/` names the host's `SafetyOverride`
  (`tests/test_auto_approve_seam.py`, which also drives the host's real seam).

## The crews on public seams (App Kit levels 52 and 53)

The crews (their chat slots and turns, their AutoNudge loops, trust, model
switching, close hooks and the crew ledger) reach Kiro Crew only through
`ctx.chat_slots` (`permissions.chatSlots`) and `ctx.auto_approve`, read through
`backend/crew_slots.py` and `_host.worker_grants()`. Nothing reads a slot's or the
dashboard state's private attributes (`tests/test_no_host_imports.py`).

| Built-in | Here |
|---|---|
| `state.get_or_create_slot(name=crew-<id>, agent=, workspace=, model=, app=)`, `rehydrate_slot_from_history_async` | `ctx.chat_slots.get`, then `restore(state, key, adopt_closed=True)`, then `open(state, key, agent=, workspace=, model=)`; the seam judges the agent as the new-chat route does |
| `slot.title` / `slot._titled` / `conversation_log.set_title` / `push_slot_title` | `set_title` (stored redacted, pushed, persisted with the slot's save) |
| `slot.enqueue_or_run_prompt(prompt, _capped_run_chat, state)`, `state.run_background_turn`, `_run_chat(..., _turn_actor="crew")`, the app's own no-permit card | `send(state, slot, prompt, user_origin=False, on_consumed=, on_irreversibly_consumed=)`, under the background-turn cap and the guarded start, which writes the no-permit card itself |
| `slot._queue` scan for a retry carrying the turn's callbacks | `status(state, key)["retry_queued"]` |
| `autonudge.get_instance()`: `get_by_slot`, `list_all`, `add`, `update(active=)`, `update(message=)`, `remove(precondition=)` | `nudges(state)` (`get_by_slot`, `list_all`, `update(active=)`, `remove_on_slot(only_loop_id=)`), `arm_nudge(state, slot, message=, idle_secs=, max_cycles=0, stop_sentinel_path=)`, `nudge_stop_reasons()` |
| `autonudge_service.model.CONSECUTIVE_FAILURE_REASON`, `SESSION_START_FAILURE_REASON` | `nudge_stop_reasons()["consecutive_failures"]`, `["session_start_failures"]` |
| `apps.teardown.register_slot_close_hook` / `register_slot_close_undo_hook` | `set_close_hooks(on_closed, on_undone)` |
| `apps.teardown.register_app_disable_hook` | the app's own `on_shutdown`: `crew_routes` appends `crew_runtime.on_app_shutdown` to the cleanup callbacks, ahead of the watcher's |
| `slot._trust` reads, `chat_utils_slots.revoke_slot_trust` | `revoke_trust(state, slot)` (only removes; answers whether it held) |
| `slot._trust_scope` reads | `worker_grants().holds(slot, name)` |
| `state._slots` walk | `slots(state)` (this app's own live slots) |
| `slot.model =`, `_model_pick_gen += 1`, `session_control.arm_model_switch_reset` / `model_switch_deferred`, `_pending_model_pick` | `set_model(state, slot, model)`: `""` once set, else the reason it waits |
| `slot._model_pick_gen`, `_model_runtime_pick_gen`, `slot.model_withheld`, `slot.model` | `status` fields `model_pick_generation`, `model_pick_by_runtime`, `model_withheld`, `model`, named once in `crew_slots.STATUS_FIELDS` |
| `slot.messages` (the brief's presence check) | `transcript(state, key)` |
| `crew_log.emit.on_radar_recorded`, `flush`, `dropped_writes`, `overflow_writes`, `radar_entry_fits`, the read-back by content | `append_log_entry(state, key, "recorded", data)`: one `app:issue-radar/recorded` entry signed `app:issue-radar`, answered by the writer's own completion |
| `crew_log.projection` (`fold_slot_warm`, `advance`, `open_session_log`, `KNOWN_TYPES`), `projection_radar` | `read_log(state, key, since=cursor, legacy=True)` folded by the app (`backend/crew_ledger_fold.py`, the `radar` fold ported), one fold per crew slot in memory, continued from the cursor and refolded on `restarted` |
| `crew_log.entry_types.RADAR_*`, `projection_radar.RADAR_TEXT_LIMIT` | `backend/crew_vocab.py`, the same values |
| `crew_log.resolve.unit_for_session_key` (the route resolving the live unit) | the seam resolves the live unit itself |
| `crew_log.store.session_units_for_slot`, `session_ledger_control._causal_units`, `crew_store_unit_order.py` (the unit-order file and its no-follow holds) | gone: `read_log` orders units by durable succession |
| `CrewLog.exists`, `emit.enabled` (the write's precondition) | a write needs the crew's live slot; the seam answers `crew_log_unavailable` for the rest |
| `_crew_id_in_use` listing the crew log's slots | the app's own crew records only (retired ones included) |
| the threading write lock and `RESKIP_LOCK` | `asyncio` locks per crew and for a re-skip, held across the fold, the refusals and the append |

The crew store's ledger functions (`read_ledger`, `list_work_items`, `read_skips`,
`commit_work_progress`, `record_crew_checkpoint`, `fold_fabric`, ...) are coroutines
now and take the dashboard state (`state=`, else the bound context's).

The seam's refusals map onto the routes' existing codes: `crew_log_unavailable` (and
a slot the seam refuses) to 409 `crew_log_unavailable`, `entry_too_large` to 413
`ledger_entry_too_large`, and `rate_limited` (with `Retry-After`), `not_recorded`,
`crew_log_unreadable` and an append not landed to 503 `ledger_not_recorded`. Every one
fails closed: nothing is recorded and the same body may be sent again.

### What a person would notice

- **Turns are recorded with the actor `app`**, not `crew` (the seam's one actor for
  an app's turns, so admission charges the automation budget).
- **A crew turn that never got a background-turn permit shows the gateway's own
  failure card** (the guarded start writes it), not the crew's own wording.
- **A crew's loop is bounded by the owner's runtime ceiling** (`monitoring.max_runtime_secs`):
  `arm_nudge` bounds every app loop even with `max_cycles=0`. When a loop reaches it,
  the watchdog arms a fresh one on its next pass (at most a poll interval later), so
  an enabled crew keeps its clock; a loop the seam stopped for any other reason but
  the two failure stand-downs (a pause, a restart, the app's disable) is armed afresh
  too, rather than revived.
- **The idle-timer message is no longer refreshed on every wake**: the seam has no
  message update, and a re-arm starts the loop's failure count over. A wake re-arms
  only to drop a brief the session already holds, and a crew edit of its Additional
  prompt or merge rule re-arms a running loop. An idle turn's snapshot can be older
  than the last wake; the crew reads its ledger at the top of every turn.
- **New crews are born under `issue-radar-<id>`.** A crew the built-in created keeps
  its `crew-<id>` slot and conversation, reached only while Kiro Crew's pin row for
  this app carries `legacySlotKeyPrefixes: ["crew-"]`. Such a crew whose
  conversation is gone (never ran, or deleted) cannot be opened again under its key:
  the seam mints no slot under a legacy prefix.
- **Sessions from before the move keep their ledger**: the built-in's
  `radar/recorded` entries are read back with `legacy=True` (Kiro Crew's pin row
  `legacyLogEntryTypes: ["radar/recorded"]`) and folded beside the app's own entries
  in log order. Without that row they are not read and such a crew's record starts
  empty (the pre-projection files still carry over on its first write).
- **A crew slot restored after idle cleanup keeps its conversation** (`adopt_closed`):
  the app owns the slot's lifecycle, and idle cleanup closes such a slot on idleness
  alone.
- **A write is either recorded or refused**: the old "queued, not yet durable" answer
  (`durable: false`) is gone, since the append answers from its own completion; an
  append the writer did not start in time is abandoned and answered 503. The app's
  appends share one byte budget across its slots (1 MiB burst, 16 KiB/s), so a large
  pre-projection carry can take more than one write to finish.
- **Stopping the app stops the crews on every shutdown**, a gateway exit and an
  update included, not only a disable; the watchdog re-establishes the grants and
  the loops after the app starts again.
- **A triage model the model picker refuses for the crew's harness** counts as
  withheld (the crew page names it, every turn runs on the work model), as a
  backend's verdict does.
- **A stood-down loop is removed pinned to its id** (`remove_on_slot(only_loop_id=)`),
  not under the service's lock with a stood-down precondition: a loop a person
  resumed by hand in the instant between the check and the removal can be removed.
- **A crew that never ran reads as the empty record**; the seam refuses a read with no
  conversation saved under the key (one isolation denial row), and the app remembers
  that until the slot is live, so a crew page open does not write a row per read.


---

This repository was ported from Kiro Crew's built-in Issue Radar at KiroCrew
`main` `55439d87700799a8789a341da65e2e1c355e26fc`, and every later change to the
wheel copy up to `main` `46f62deab7468ec5d0ba153556a4f545b1966ec1` is ported
(see "Wheel fixes ported since the snapshot"):

- the backend, `src/kiro_crew/apps/builtins/issue_radar/` (`app.json`, the 58
  modules of `backend/` and the 13 of `backend/http_routes/`, the two Markdown
  briefs `crew_brief.md` and `crew_ledger_spec.md`), and its own 28 tests
  (`tests/`);
- the dashboard page, `website/src/apps/issue-radar/` (98 files, the pipeline
  dashboard included) and its 28 co-located tests, and its store art,
  `website/public/app-assets/issue-radar/`;
- the `apps.issueRadar.*` and `apps.autoTriagePipeline.*` strings of
  `website/src/i18n/locales/*.json` (English merged with `en.manual.json`), plus
  nine shared dashboard strings the page used;
- the tests: every `test/test_issue_radar_*.py` (51), the five
  `test/issue_radar_*_helpers.py`, `test/test_gitlab_client_boundaries.py`,
  `test/test_gitlab_client_coverage.py`, `test/test_gitlab_deps.py`, the
  Issue Radar cases of six core test files (`tests/test_ported_core_cases.py`,
  below), every `website/src/test/IssueRadar*` / `issueRadar*` test (51) and the
  eleven other dashboard tests that exercised this page.

Paths with a line number below refer to that commit. A **gap** is something the
built-in gets from Kiro Crew that an external app has no public way to get yet;
closing one is a Kiro Crew change (a generic, app-agnostic App Kit seam), not a
change here.

## What carried over unchanged

- `app.json` `name` (`issue-radar`), `version` (`0.1.6`, at or after the `0.1.2` the
  wheel built-in carries, so an adoption is never a downgrade), `author`,
  `permissions` (`api` `/api/apps/issue-radar` and `/api/apps/issue-radar/*`,
  `network`, `storage`, `workerAutoApprove`, and `githubCli`, the 37 `gh` commands this app
  runs, which Kiro Crew App Kit level 31 adds to the built-in's own manifest so the gateway
  can run them for the app through `ctx.github_cli` without handing it the token; and
  `chatSlots`, `agentTurns` and the exact `=/api/usage/turns` entry, which
  kirodotdev/KiroCrew#47399 adds to the built-in's manifest so the crews can run on
  `ctx.chat_slots`, the AI one-shots on `ctx.turns.run_oneshot`, and the pipeline's cost
  columns read the app's own usage rows through the route), `platform`, `dependencies.optionalCommands`
  (`gh`, `glab`, `az`), `notifications.channels` (`ci-failure`, kept as it was; this
  repository adds `new-issues`, see below), `defaultEnabled: false`, and every display
  field. `tests/test_manifest_contract.py` compares them with the built-in's manifest
  (`tests/fixtures/builtin-app.json`).
- Every backend module's logic, byte for byte apart from its imports: the three
  provider clients and their mirror facades, the stores and their caches, the
  crew store, ledger, carry and fabric, the crew runtime and watchdog, the
  pipeline fold, the watcher and CI watch, every route handler's method, path,
  validation, status codes and response shape, and the facade mirrors
  (`kiro_crew._facade_mirror`, vendored as `backend/_facade_mirror.py`: pure,
  stdlib-only), except where a host call moved to a public seam (the table below).
- Where the data lives: `<data home>/apps/issue-radar/data/` (`config.json`,
  `repos/<provider>/<host>/<owner>/<repo>/...`, the crews). The gateway hands the
  hooks the same directory as `ctx.data_dir`, so a user's connected repos,
  settings, caches, investigations and crews are read as they are. The crew
  ledger's entries stay in core's crew log (`<data home>/crew-log/`), outside the
  app directory, so an adoption's tree swap does not touch them.
- The vendor-CLI posture: no credential of the app's own. `gh` runs in the gateway
  through `ctx.github_cli` (owner ruling D5, option A): only the catalog commands
  `permissions.githubCli` declares and the owner approved, with the gateway's trusted
  `gh`, a minimal environment and an audit row per call; the token never reaches the
  app. `glab` and `az` keep the app's own hardened spawns, with every host control from
  the backend SDK (the provider-CLI lookup and provenance check, `minimal_env`, the
  session-bus pin) and an audit-or-deny `ctx.audit.record_or_raise` row before each
  spawn.
- The crews' chat slots keep their keys and their app provenance (`issue-radar`).

## What changed, and why

| Built-in | Here | Why |
|---|---|---|
| `"backend": {"routes": "backend.routes:register_routes"}` (`app.json:52-54`) and the package re-export (`__init__.py:13`) | `"backend": {"hooks": {"routes", "on_startup", "on_shutdown"}}`, all three in `backend/app_hooks.py` | Top-level `backend.routes` is read only by the built-in boot loop. An external app's routes go through `RouteRegistry`, its lifecycle through the hook dispatcher. |
| `register_routes(app)` adding 63 absolute routes to `app.router` and appending `app.on_startup` / `app.on_cleanup` (`backend/routes.py:742-842`, `crew_routes.py:1354`, `pipeline_routes.py:339`) | `register_routes(ctx) -> list[Route]`: the same registration body (`routes._register_on`) run against a collector that records relative route records; `on_startup(ctx)` / `on_shutdown(ctx)` await each collected callback with no argument | The `hooks.routes` contract. `Route` is the app's own frozen dataclass (`backend/_host.py`), accepted structurally from App Kit level 1. The handlers keep their one-argument shape; the registry's `(request, ctx)` call goes through an adapter. The gateway executes the hook file once per hook, so the shared state lives in `routes` (imported once). |
| `/deps` refresh registries written onto the gateway's application (`http_routes/deps.py:88-110`, `app[...] = ...`) | Held in `http_routes/deps.py` (`_APP_REGISTRIES`, a weak map keyed by the application) | The gateway's application is frozen once it serves; an app must not write to it. |
| `_require_enabled` reading `apps.manager.is_app_enabled` (`routes.py:385`, `pipeline_routes.py:25`, `watch.py`) | Kept, through `_host.is_app_enabled` (`ctx.lifecycle.is_enabled`, off the loop); a gateway that cannot say reads as disabled | Defence in depth beside the registry's own deregistration on disable. |
| `gh` through `github_runner.run_gh` with `audit_caller="core:issue-radar"` (`github_transport.py:10`, `github_client.py:23`) | `ctx.github_cli.run(args, timeout=, input_text=)` in `github_transport.run`, the one function every reader reaches; each refusal and failure is mapped to the app's own classes (`gh_unavailable` to `GhSetupError("not_installed")`, the rest to `GhCliError`) | D5. The patch seams (`github_client._gh_run`, `_run_gh_api`, `github_transport.run`) are unchanged; `tests/test_github_cli_catalog.py` holds every argv the readers build to `app.json`'s `githubCli` list with the gateway's own matcher. |
| `github_runner.parse_github_repo_url` / `RepoUrlError`, `PROVIDER_WINGET_ID`, `loop_lock.LoopBoundLock`, `llm_helpers.parse_llm_json` | Restated: `backend/github_repo_url.py` (and `errors.RepoUrlError`), `backend/provider_cli.PROVIDER_WINGET_ID`, `backend/loop_lock.py`, `backend/llm_json.py` | Pure helpers with no host policy; an installed app cannot import them. |
| `glab` / `az`: `source_providers.provider_executable_candidates` + `_validate_provider_executable`, `registry.minimal_env`, `github_runner.apply_session_bus_address`, `sel()` (`gitlab_client.py`, `azure_client_cli.py`) | `backend/provider_cli.py`: the SDK's `provider_executable_candidates` and `vetted_executable` (`None` refuses), `minimal_env`, `apply_session_bus_address`, and `ctx.audit.record_or_raise` before every spawn | D5 keeps their spawn in the app. A missing SDK name refuses the spawn (`ProviderCliError`). |
| The AI one-shots through `state.sessions` + `llm_helpers.stream_and_collect` + `run_admitted_or_raise` (`http_routes/ai.py:211-260`) | `ctx.turns.run_oneshot(prompt, label=, on_behalf_of=request)` (`_run_oneshot_model`; labels `issue-ai`, `pull-ai`, `label-reco`, `tagging`) | The level-26 seam runs the same tool-less `kirocrew-lite` session under the same admission and priority, charged to the person who clicked. Needs `permissions.agentTurns`. |
| The UI language through `KiroCrewConfig` + `context.ui_language_tag` / `normalize_ui_language_tag` (`http_routes/ai.py:21-22`), the GitLab allowlist through `KiroCrewConfig` (`gitlab_client.py:57`) | The SDK's `ui_language`, `normalize_ui_language_tag` and `gitlab_hosts` (level 26 / 22) | Read-only config views. |
| New-issue and CI-failure notifications through `state.notify` / the bus (`watch.py`, `ci_watch.py:48-50`) | `POST /api/notifications/push` with the app's own token (`backend/gateway_rest.py`), on the `new-issues` and `ci-failure` channels; the CI watch is admitted first through `ctx.lifecycle.admit` | The push route registers the declared channel, holds the app's lifecycle lock, rate limits and persists. The new-issue note gains a channel of its own (`new-issues`, added to `app.json`), so its mute and priority are the person's to set. |
| The pipeline's trail and queue under `memory.workspace_dir()`, its cost columns from `<data home>/usage/tokens` (`pipeline_fold.py:45-46`, `:1306`) | `ctx.data_dir / "pipeline"` (D10), read through the SDK's `read_bytes_nofollow`; each slot's turns from `GET /api/usage/turns?slot=` with the app token | D10: no path into the data home. The route answers only rows stamped `issue-radar`, so a session the scheduled jobs ran shows no cost (see gaps). Needs the exact `=/api/usage/turns` entry in `permissions.api`. |
| `require_owner_dashboard_request(request, "issue_radar.<verb>")` at 32 call sites (`http_routes/*.py`, `crew_routes.py:493`, `routes.py:455`) | The same name, now `_host.require_owner_dashboard_request`, which calls `ctx.require_owner(request, "<verb>")` | The App Kit level-1 owner gate, the same host gate. A denial is audited as `issue-radar.<verb>` (the built-in wrote `issue_radar.<verb>`). A gateway without the seam refuses every caller. |
| `sel().log_api_access(caller="core:issue-radar", operation="issue_radar.<op>", source="builtin-app")` for route audits (`routes.py:400-410`) | `ctx.audit.record(op, outcome, resources=..., error=...)` (`_host.audit`) | The level-0 audit seam. Rows now read caller `app:issue-radar`, operation `issue-radar.<op>`, source `app`. No seam is a logged warning, as a failed SEL write was. |
| `security.redact`, `redact_credentials`, `redact_exfiltration_urls` (`http_routes/ai.py:281`, `recommendations.py:73`, `tagging.py:151`, `pipeline_fold.py:47`, `azure_client_writes.py:12`, `crew_runtime_session.py:31`) | `ctx.scrub.outbound(text).text` (`_host.scrub_text`), under the same names | The level-0 scrub seam runs the same baseline passes and then the active policy. No scrubber, a raising one, or one that answers no text: the whole string is masked. |
| `apps.manager.app_data_dir` / `app_dir` (`store_repos.py:20`, `store.py:212`, `pipeline_fold.py:44`) | `ctx.data_dir` (created owner-only through the SDK's `ensure_owner_only_dir`; without it the read or write is refused) | The App Kit data directory, the same path. |
| `dashboard.handlers._shared.string_field_error` (`routes.py:455`) | `_host.string_field_error`, the same 400 | A few lines with no policy. |
| Absolute self-imports `kiro_crew.apps.builtins.issue_radar.backend.*` (every module) and the facades' dotted owner names (`store.py:41`, `github_client.py:68`, `azure_client.py:94`, `crew_store.py:52`, `crew_runtime.py:600`) | Relative imports; `f"{__package__}.<owner>"` | Hook files load into a synthetic package named after the app; `tests/test_manifest_contract.py` loads the hooks through the gateway's own module loader. |
| Loggers `kiro_crew.apps.builtins.issue_radar.backend.store` / `.crew_store` (`store_repos.py:23`, `crew_store_records.py:39`) and those classes' `__module__` | `<package>.store` / `<package>.crew_store` | The module's own package name; the other modules already logged as `kirocrew.app.issue-radar`. |
| SEL caller of the `gh`/`glab`/`az` spawn audits: `core:issue-radar`, source `builtin-app` | `app:issue-radar`: `gh` rows are the gateway's (`issue_radar.gh_run`, source `app_context`, the matched command id as the resource); `glab` / `az` rows are `issue-radar.glab_run` / `issue-radar.az_run`, source `app` | The rows come from the public seams, which mint the caller from the app's name. `glab` now writes an `invoked` row before the spawn and refuses when it cannot (it wrote only best-effort outcome rows). |
| (none) | `GET /gitlab-hosts`, `GET /models`, `GET /agents`, `GET /pipeline/live-slots` | The built-in page read four things from the dashboard itself: the GitLab allowlist (its config query), the model list and agent roster (its shared pickers) and which chat slots are live (its slot list). All four paths are outside an installed app's API grant, and adoption refuses a widened grant, so the app answers them under its own prefix. `/gitlab-hosts` is the allowlist `/connect` already enforces (the SDK's `gitlab_hosts`); `/models` and `/agents` are `ctx.model_list` / `ctx.agent_roster`, the gateway's own answer to the same request; `/pipeline/live-slots` answers through `ctx.chat_slots.get` for this app's own slot keys and "unknown" (503) for any other key (gap 11). |
| `iconUrl` / `heroImage*` as `/app-assets/issue-radar/*.svg`, `screenshots` `/app-assets/…` (`app.json:62-71`) | `iconPath` / `heroImage*` / `screenshots` as repo-relative PNGs under `assets/` | A registry app's art is repo-relative, and the catalog's publish step refuses SVG for a non-builtin source. The PNGs were rendered from the built-in SVGs (kept beside them): the icon at 512×512 on an opaque tile with `--ico-a` / `--ico-b` resolved to fixed colours, the heroes at 1200×675 and the detail heroes at 1200×288. |
| `ui.pages` `[{"route": "/issue-radar", "label": "Issue Radar", "icon": "Radar"}]`, page compiled into the dashboard | `ui.entry: "dist/index.mjs"` (a committed ESM bundle built from `ui/src/`), `ui.pages` `[{"route": "/apps/issue-radar", "label": "Issue Radar"}]`, no `icon` | An installed app ships its page as a bundle AppHost loads. The legacy route and the `Radar` glyph of an adopted record come from Kiro Crew's adoption pin, never from this manifest. |
| App Store copy keys in the dashboard catalogs (`website/src/components/appstore/appManifest.ts:238-255`) | `l10n` block in `app.json` for the 11 non-English locales | The listing copy travels with the app. It is the `apps.issueRadar.manifest` subtree of `ui/i18n/<locale>.json`, kept equal by a test. |
| No `minKiroCrewVersion`, no `license` | `"minKiroCrewVersion": "0.15.0"`, `"license": "Apache-2.0"` | The backend needs App Kit level 53 (`REQUIRED_SDK_LEVEL`), and 0.15.0 is the first release line whose builds reach it (0.14.2 is at level 20, 0.15.0-rc.4 at 56). Kiro Crew compares only the numeric release, so an older host's App Store refuses the install or update with its "requires a newer Kiro Crew" message and keeps the release it runs, instead of serving a backend that refuses every seam it lacks. 0.1.2 to 0.1.5 declared 0.13.0, the first line with App Kit level 1. |

## Private Kiro Crew imports and the seam each needs

Nothing in `backend/` has an `import kiro_crew` statement, and only
`backend/_host.py` names a host module: the backend SDK
(`kiro_crew.apps.backend_sdk`), looked up by name. Every other reach is a seam on the
App Kit context (`ctx`) the hooks are handed, bound by `register_routes`. Below the
required App Kit level (`_host.REQUIRED_SDK_LEVEL`, 53) or without a seam or SDK name,
the operation that needs it is refused (`HostCapabilityMissing`, or the caller's own
refusal), never run some other way, and `register_routes` names the gap in
`ctx.health` (`_host.capability_issues`). `tests/test_no_host_imports.py` pins it.

| Built-in import | Where (built-in) | Public seam it goes through now | Without it |
|---|---|---|---|
| `kiro_crew.github_runner` (`run_gh`, `resolve_gh`, `gh_env`, `parse_github_repo_url`, `RepoUrlError`, `apply_session_bus_address`) | `github_client.py:23`, `github_transport.py:10`, `errors.py:25`, `azure_client_cli.py:20`, `gitlab_client.py:58` | `ctx.github_cli` (level 32) for `gh`; the SDK's `apply_session_bus_address` (level 52) for `glab` / `az`; the URL parser and `RepoUrlError` restated (`github_repo_url.py`, `errors.py`) | Every GitHub read and write is refused; `glab` / `az` refuse to spawn |
| `kiro_crew.sel.sel` (the critical spawn audit) | `azure_client_cli.py:21`, `gitlab_client.py:59` | `ctx.audit.record_or_raise` (level 17, `_host.audit_or_raise`) | The `glab` / `az` spawn is refused unaudited |
| `kiro_crew.apps.registry.minimal_env` | `azure_client_cli.py:19`, `gitlab_client.py:56` | The SDK's `minimal_env` (level 17) | GitLab and Azure DevOps calls are refused |
| `kiro_crew.dashboard.handlers.source_providers._validate_provider_executable`, `provider_executable_candidates` | `azure_client_cli.py:210`, `gitlab_client.py:176` | The SDK's `vetted_executable` (level 46, `None` refuses) and `provider_executable_candidates` (level 52) | `glab` / `az` are not resolved (`ProviderCliError`) |
| `kiro_crew.security.redact_local_paths` | `errors.py:26` | The SDK's `redact_local_paths` (level 21) | CLI stderr is masked whole |
| `kiro_crew.platform_compat` (`IS_WINDOWS`, locks, links, replace retries) | `store.py:209`, `store_*.py:14-16`, `crew_store_records.py:22`, `crew_store_unit_order.py:15` | The SDK's `file_lock`, `open_file_no_reparse`, `is_link_or_junction`, `first_linked_ancestor`, `IS_WINDOWS` (`_host.platform_compat`) | File work is refused |
| `kiro_crew.atomic_write` (`atomic_write`, `read_json_or`, `read_bytes_with_retry`, the pinned-parent replace) | `crew_runtime.py:56`, `crew_store*.py`, `store*.py` | The SDK's `atomic_write`, `read_json_or`, `read_bytes_with_retry`, `pinned_parent_replace_supported` | Writes are refused (no unsafe fallback) |
| `kiro_crew.config.loader.KiroCrewConfig` | `gitlab_client.py:57`, `http_routes/ai.py:21`, `routes.py:88` | The SDK's `gitlab_hosts` (level 22) and `ui_language` (level 26) | The GitLab allowlist reads empty (no self-managed host), the AI language falls back to the browser's |
| `kiro_crew.context.ui_language_tag`, `normalize_ui_language_tag` | `http_routes/ai.py:22` | The SDK's `ui_language` and `normalize_ui_language_tag` (level 26) | No language directive and no hint (English prose) |
| `kiro_crew.llm_helpers.stream_and_collect`, `ToolApprovalPolicy`, `parse_llm_json`; `kiro_crew.shared_crew.admission_gate.actor_budget`, `turn_gate.run_admitted_or_raise`; `kiro_crew.dashboard.request_priority.owner_start_priority` | `http_routes/ai.py:223-234`, `:280`, `recommendations.py:209`, `tagging.py:150` | `ctx.turns.run_oneshot(..., on_behalf_of=request)` (level 26, `permissions.agentTurns`); `parse_llm_json` restated (`llm_json.py`) | AI summaries, label recommendations and tagging answer an error |
| `kiro_crew.config.paths.data_home`, `kiro_crew.constants.env_file_display` | `crew_store*.py`, `pipeline_fold.py:45` | `ctx.data_home` (level 26) where a path is named; the crew-log switch text is gone with the emitter | Crew writes and the pipeline's cost columns are refused |
| `kiro_crew.crew_log` (`emit`, `projection`, `resolve.unit_for_session_key`, `schema.Entry`, `KIND_SESSION`, `store.CrewLog`, `log_exception_text`, `session_units_for_slot`) and the `RADAR_*` vocabularies of `crew_log.entry_types` | `crew_store_carry.py:17-20`, `:456`, `:477`, `:541`, `crew_store_ledger.py:15-17`, `:243-257`, `:370`, `crew_store_log.py:17-19`, `:172`, `:205`, `crew_store_records.py:24-35`, `:707`, `crew_routes.py:219` | `ctx.chat_slots.append_log_entry` and `read_log` (level 30), with `legacy=True` (level 53) for the built-in's `radar/recorded` entries; the fold is the app's own (`crew_ledger_fold.py`) and so is the vocabulary (`crew_vocab.py`, pinned equal to core's while core declares it) | The crew ledger is unavailable (the routes answer the built-in's `crew_log_unavailable` 409) |
| `request.app["state"]` (`get_or_create_slot`, `get_slot`, `_slots`, `conversation_log`), `kiro_crew.dashboard.chat_runner._run_chat`, `chat_persistence.rehydrate_slot_from_history_async`, `chat_utils.slot_history_key`, `session_control.arm_model_switch_reset` / `model_switch_deferred` | `crew_runtime_session.py:17-19`, `:187-260`, `crew_model.py:47`, `crew_routes.py:222`, `:807`, `:861`, `:920` | `ctx.chat_slots` (`open`, `get`, `slots`, `status`, `restore`, `set_title`, `send`, `set_model`, `transcript`, levels 7 to 52; `crew_slots.py`) | Crews take no turn |
| `kiro_crew.autonudge.get_instance`, `autonudge_service.model.*_FAILURE_REASON` | `crew_runtime_session.py:26`, `crew_runtime_supervision.py:20` | `ctx.chat_slots.arm_nudge`, `nudges()` and `nudge_stop_reasons()` (levels 7, 24, 37) | Crews are not re-woken on their idle timer |
| `kiro_crew.apps.teardown` (`register_slot_close_hook`, `register_slot_close_undo_hook`, the app-disable hook registry) | `crew_runtime_supervision.py:17-19` | `ctx.chat_slots.set_close_hooks` (level 24); the app's own `on_shutdown` hook for a disable | A dismissed crew tab is resurrected by the next sweep; a disable stops crews on the next 60 s sweep |
| `kiro_crew.apps.manager.is_app_enabled`, `app_lifecycle_lock` | `routes.py:87`, `pipeline_routes.py:25`, `crew_runtime_supervision.py:18`, `ci_watch.py:48` | `ctx.lifecycle.is_enabled()` and `ctx.lifecycle.admit()` (`_host.is_app_enabled`, `_host.admitted`) | Routes answer 403, crews stand down, CI watch pushes nothing |
| `kiro_crew.apps.worker_auto_approve.WorkerAutoApprove` (the wheel's; the snapshot imported `kiro_crew.safety_override`) | `crew_runtime_session.py:17` | `ctx.auto_approve` (merged, #32667): see the first section | Not a gap |
| `kiro_crew.dashboard.chat_utils_slots.revoke_slot_trust` | `crew_runtime_supervision.py` (two stop paths, #30864) | `ctx.chat_slots.revoke_trust` (level 24) | Nothing is revoked beyond the grant (`ctx.auto_approve.release_slot`) |
| `kiro_crew.dashboard.gateway_notice` (`GATEWAY_NOTICE_CREW_TURN_NO_PERMIT`, `gateway_notice_meta`) | `crew_runtime_session.py` (#26497) | None: `ctx.chat_slots.send` runs the turn through the gateway's guarded start, which writes its own failure card | Not a gap |
| `kiro_crew.crew_log.projection_radar.RADAR_TEXT_LIMIT` | `crew_answer_store.py` (#21541) | The app's own constant (`crew_vocab.RADAR_TEXT_LIMIT`) | Not a gap |
| `kiro_crew.session_ledger_control._causal_units` | `crew_store_log.py` (#33830) | `read_log` hands the entries in the slot's durable succession (level 30); the unit-order file is gone | Not a gap |
| `kiro_crew.github_runner.PROVIDER_WINGET_ID` | `gitlab_client.py` (#34236) | Restated (`provider_cli.PROVIDER_WINGET_ID`) | Not a gap |
| `kiro_crew.dashboard.handlers.notifications_push`, `kiro_crew.notifications.bus.NotificationPayload` / `NotificationValidationError` | `ci_watch.py:49-50`, `watch.py` | `POST /api/notifications/push` with `ctx.app_token()` over `ctx.gateway_origin()` (`gateway_rest.py`) | No token or origin: the note is dropped and logged |
| `kiro_crew.hooks`, `kiro_crew.memory.workspace_dir`, `kiro_crew.config.paths.data_home` (the usage shards) | `pipeline_fold.py:42`, `:45-46` | The SDK's `read_bytes_nofollow` and `FileTooLargeError`; `ctx.data_dir / "pipeline"` (D10); `GET /api/usage/turns` with the app token | The pipeline dashboard answers 503 |
| `kiro_crew.loop_lock.LoopBoundLock` | `routes.py:93` | Restated (`loop_lock.py`) | Not a gap |
| `kiro_crew.validation.MODEL_PICKER_HIDDEN_MODEL_ID_RE` | `crew_store_records.py:35` | The SDK's `is_model_picker_id` (level 26) | No triage model id passes (a crew runs on its agent's model) |
| `kiro_crew.dashboard.handlers.api_models`, `agent_catalog.api_agent_catalog` | (new: `routes._handle_models`, `_handle_agents`) | `ctx.model_list(request)`, `ctx.agent_roster(request)` (level 26) | The crew editor's pickers answer 503 |
| `kiro_crew._facade_mirror` | `azure_client.py:61`, `crew_runtime.py:51`, `crew_store.py:34`, `github_client.py:23`, `store.py:24` | (pure, stdlib-only) | Vendored as `backend/_facade_mirror.py` |

## Remaining gaps

0. **The chat hover card for issue and pull request links is deferred (owner ruling
   D25).** Its `contributes.linkPreviews` grant (`github.com`, `gitlab.com`) is one the
   built-in copy never declared, so Kiro Crew's adoption refuses a release that
   carries it (E9, `permission_widening`). 0.1.4 drops the contribution and keeps the
   card's module built (`ui/src/linkPreview/`, `ui/dist/link-preview.mjs`); a later
   release declares it again, and an adopted record takes that release as an update
   whose new grant the owner approves on the app's page.
1. **Core still hard-codes parts of the app.** The three agent tools are this app's
   now: `app.json` declares `issue_radar_record_investigation`,
   `issue_radar_crew_read` and `issue_radar_crew_record` on the `agentTools` seam
   (route `agent-tools`; the two crew tools `strictSession`), and
   `backend/agent_tools.py` serves them, running the crew read, the crew write and
   the investigation write in-process (Kiro Crew `fix/adoption-radar-tools`, which
   deletes the core copies, their `TOOL_APPS` rows, their schemas and their three
   internal-secret paths). The tools keep their names, descriptions, arguments and
   answers; core forwards a crew call only from a directly identified session and
   sends its key, and the crew is resolved from that key on this app's own routes.
   Core reads an adopted record's own block now, held to the wheel copy's (and to
   the pin row's frozen copy once the copy is deleted). The core `radar/recorded`
   entry type and `radar` fold
   (`crew_log/entry_types_ledgers.py`, `crew_log/projection_radar.py`) stay until
   the wheel copy goes: this app writes its own `app:issue-radar/recorded` entry
   and folds it itself, and reads the old type back through the pin row's
   `legacyLogEntryTypes`. Also still in core: the `core:issue-radar`
   caller namespace in `github_runner.py`, rows in `security_posture*.py`,
   `data/mcp_tool_titles.json`, the dashboard catalogs,
   `website/src/apps/builtinRegistry.ts`, `appManifest.ts`, the module spec
   `docs/system-specs/modules/issue-radar.md`, the RFCs
   `rfc-issue-radar-crews.md` / `rfc-issue-radar-dispatch.md`, and the ratchet rows
   in `test/spawn_audit_app_spawns.py`, `test/link_screen_sites.py`,
   `test/test_chat_follow_default_slot_kinds.py`, `test/test_start_priority.py`,
   `test/test_campaign_facades_base_public_names.py` and
   `test/campaign_facade_inventories/`. The user doc and the spec belong in this
   repository once they move.
2. **Execution trust.** A built-in's in-gateway Python is exempt from the
   third-party execution gate (`apps/execution.py`, `is_builtin_app`). This copy's
   hooks load only when the operator trusts it; for an existing user, Kiro Crew's
   adoption writes that grant for this repository.
3. **Dashboard reads through private handlers.** Closed: `/models` and `/agents`
   are `ctx.model_list` / `ctx.agent_roster` (App Kit level 26).
4. **Investigate and Review open a draft, not a filed, titled, running session.**
   The built-in dispatched the dashboard's Redux thunks: it filed the session into
   a per-repo "Issue Radar - <repo>" folder, titled it, opened it in the repo's
   working copy (`workspace_path`), seeded and ran the first turn, and linked the
   new slot's key to the item's record so a repeat click resumed it. The SDK's
   `useChatLauncher().openChat` opens a new draft with the prompt staged
   (`memoryMode: 'persistent'`, `sessionFolder: false`) and does not report the
   slot it opened, so the person presses Send, the session is not filed or
   titled, the repo's working copy is named to the agent in the prompt instead of
   being the session's working directory, and a second click on an unfinished
   item opens a second draft. A record the built-in linked still resumes. A launch option that
   names the folder, title and working directory and answers the slot key would
   close this.
5. **Repo-settings working-copy picker.** The dashboard's `ProjectPicker` browses
   the gateway's filesystem and recent projects through dashboard routes; this copy
   offers a typed path (`ui/src/host/ProjectPicker.tsx`). The backend validates it
   on save, as before.
6. **Markdown reference cards.** The built-in turned `#123` links in rendered
   issue bodies into hover cards through the dashboard's `LinkOverrideCtx`, which
   the SDK's `MarkdownRenderer` does not expose; links render as plain links.
7. **Model credit badges.** The crew editor's model rows carried credit-multiplier
   pills through `SimpleSelect`'s `optionBadges`, which the SDK's `Select` does not
   take.
8. **Error hand-off report.** `ErrorNotice`'s "Ask the agent" hand-off carried the
   dashboard's journaled error report (`utils/errorReport.findReport`); a bundle
   cannot read that journal, so the hand-off carries the message alone.
9. **Styles.** The page keeps the built-in's Tailwind utility class strings. They
    render because the dashboard's stylesheet still carries them while the
    compiled built-in page ships with Kiro Crew.
10. **Store listing localization**, **sidebar icon on a fresh install** and
    **author**: as for every first-party port (the catalog's publish step does not
    carry `l10n` yet; the `Radar` glyph and `/issue-radar` route come only from
    the adoption pin; `"author": "kirocrew"` is stated on the catalog row).
11. **The pipeline's session costs and liveness.** Owner ruling D10 gives the app no
    path into the data home: the scheduled jobs write the trail and the dispatch
    queue into this app's data directory, and the per-turn cost comes from
    `GET /api/usage/turns`, which answers only rows stamped with this app. The
    gh-autofix sessions are not this app's, so their turns read as zero (the cost
    columns are empty), the read reaches back at most the route's 90 days, and the
    per-turn agent, surface, phase and stop reason the shard rows carried are not in
    the route's rows. `/pipeline/live-slots` can vouch only for this app's own slot
    keys (`ctx.chat_slots.get`), so a gh-autofix session's chat link shows as
    "unknown". A usage and liveness read the operator grants an app over another
    program's sessions would close this.
12. **The Shortcut API token is the app's own file, not a vault secret.** Shortcut
    has no vendor CLI to hold the credential, and App Kit has no seam that hands an
    app a secret from the owner's vault (`permissions.secrets` is parsed for the
    store listing only). So the owner pastes the token in the Connect panel
    (`PUT /shortcut/token`, owner only, audit-or-deny), and
    `shortcut_transport.save_token` keeps it owner-only in `<data dir>/secrets/`,
    which `app.json` declares in `credentialMasks` so every agent sandbox has it
    masked. No route answers it back. A grant seam modelled on cron script secret
    grants (the owner approves a named secret for the app) would let it move to the
    vault.

## UI

The page is `ui/src/`, the built-in's tree with the same markup, class strings
and behaviour. `npm run build` in `ui/` writes the committed `ui/dist/index.mjs`;
CI rebuilds it and fails on a difference. It imports only the seven modules the
dashboard provides (`tests/test_manifest_contract.py` checks the built file);
`framer-motion`, `react-virtuoso`, four Radix primitives, `clsx` and
`tailwind-merge` are bundled.

| Built-in | Here |
|---|---|
| `fetch('/api/apps/issue-radar/...')` in `api.ts` and `pipeline/api.ts` | `appFetch` (`ui/src/transport.ts`) over `useAppApi().raw`, which the root sets; a scoped refusal is read back as the `Response` the call sites decode |
| `i18n/t.i18nT`, `react-i18next` (`useTranslation`, `Trans`) | `ui/src/host/i18n.tsx` over the app's own catalogs (`ui/i18n/<locale>.json`) |
| `i18n/format`, `i18n/languages` | `ui/src/host/format.ts` (the dashboard's, over the host's `activeLocale`), `languages.ts` |
| `components/ui` (`Badge`, `Btn`, `Card`, `CardTitle`, `EmptyState`, `Input`, `PageHeader`, `StatCard`, `Toggle`), `ErrorNotice`, `Clickable`, `MarkdownRenderer`, `hooks/useImeGuard` | The host's, from `@kirocrew/app-sdk/ui` and `@kirocrew/app-sdk` |
| `IconButton`, `components/ui/{dialog,dropdown-menu,popover,tabs,tabsPill}`, `ConfirmDialog.useConfirm`, `ListDetailBack`, `StatusNotice`, `RadioChipGroup`, `ResizeHandle`, the provider logos, `overlayRoot.OverlayPortal`, `CopyCommandButton`, the `useColumnResize` / `useDialogFocusTrap` / `useListDetailView` / `useReducedMotion` / `useTouchReplay` hooks, `columnWidth`, `safeUrl`, `splitOnPlaceholder`, `safeStorage`, `codePoints`, `pullRequestErrors`, `gitlabHostSet`, `maskInlineCode`, `errMessage`, `formatMultiplier`, `isPricedMultiplier` | Restated in `ui/src/host/` from the dashboard's source, minus the guide's probe hooks and the remote-crew overlay scope |
| `components/SimpleSelect` | The host's level-1 `Select` (native `<select>` on an older host); see gap 7 |
| `components/ProjectPicker` | `ui/src/host/ProjectPicker.tsx`; see gap 5 |
| `react-router-dom` `useNavigate` / `Link` | The host's `useNavigate` (`ui/src/host/router.tsx`) |
| `store` + `store/chatSlice` (`createSlot`, `switchSlot`, `deleteSlot`, `requestSlotFolderOpen`), `api.chatFolders` / `createChatFolder` / `chatSlotDetail`, `chat-core/transport/sendTurn`, `utils/ensureChatFolder`, `utils/seedReceipt` (`lib/agentSession.ts`, `views/CrewPageView.tsx:400`) | `useChatLauncher().openChat` (`lib/agentSession.ts`); see gap 4. The liveness probe before a resume is `GET /pipeline/live-slots` |
| `api.chatSlots` (`pipeline/views/ItemSessionsTable.tsx:296`) | `autoTriagePipelineFoldApi.liveSlots` over `GET /pipeline/live-slots` |
| `api/dashboardConfigQuery.fetchDashboardConfig` (`ConnectPanel.tsx:377`) | `issueRadarApi.gitlabHosts` over `GET /gitlab-hosts` |
| `hooks/useAgents`, `hooks/useAvailableModels` (`components/CrewEditor.tsx:357`, `:361`) | `ui/src/lib/roster.ts` over `GET /agents` and `GET /models` |
| `utils/errorReport.findReport` | No report; see gap 8 |

## Tests

Every built-in test is here and green offline: `python -m pytest` (3,400+
backend tests) and `npm test` in `ui/` (1,600+ UI tests). Kiro Crew is a pinned
test dependency (`tests/requirements.txt`), and the suites patch its real
collaborators as the built-in's did.

| Built-in | Here | Change |
|---|---|---|
| `src/.../issue_radar/tests/*.py` (28), `test/test_issue_radar_*.py` (51), the five helpers, `test/test_gitlab_client_*.py`, `test/test_gitlab_deps.py` | `tests/` | `kiro_crew.apps.builtins.issue_radar.backend` is `backend`. The pieces of Kiro Crew's test floor they used are in `tests/conftest.py` (a per-test data home, the floor's own `monkeypatch`, the crew log off by default, the SEL session directory and `sel_private_root`, retiring the crew log's fold worker). The shared helpers they imported (`dashboard_owner_helpers`, `off_loop_helpers`, `crew_log_drain`, `turn_harness`, `chat_test_helpers`, `source_corpus`, `facade_mirror_scan`, `windows_sim`) are copied. |
| Tests that registered on a `web.Application` (`routes.register_routes(app)`) | `routes._register_on(app)`, the same body | The route-table pins gain the four added reads. |
| The deps registry tests reading `app[_DEPS_REFRESH_TASKS_APP_KEY]` | `routes._deps_refresh_registry(app)` | The registries are off the application. |
| `test_issue_radar_http_routes_seams.py::TestAuditSeam::test_audit_payload` | The same name, over `ctx.audit`, plus two cases (the SEL row, no seam) | The audit seam. |
| `test_issue_radar_facades.py` | Scans this repository's test tree; `backend.*` and the host through `backend._host` are the project homes | The tree moved. |
| `test_issue_radar_crew_triage_model.py::TestPickGenerationWriters` | Scans the pinned host minus its built-in copy of this app, plus `backend/` | The tree moved. |
| `test_issue_radar_http_routes_surface.py` (package re-export, fresh-interpreter import) | The manifest hook and `backend.app_hooks` | No package re-export. |
| `test_issue_radar_crew_runtime*.py` | Unchanged cases; the test context carries the host's real `WorkerAutoApprove` as `ctx.auto_approve` (`tests/harness.py`) | See the first section. |
| Issue Radar cases of `test/test_github_runner.py`, `test_link_screen_hold_pin.py`, `test_read_json_or_signal.py`, `test_owner_only_files.py`, `test_crew_log_routes_dispatch_fence.py`, `test_slot_close_nudge_race.py`, `test_provider_cli_invoked_name.py` | `tests/test_ported_core_cases.py` | The core cases stay in Kiro Crew. `test_mcp_apps_tool_gate.py` and the ratchet tables pin core's own tables and stay there (gap 1). |
| `src/.../issue_radar/tests/test_auto_approve_seam.py` | `tests/test_auto_approve_seam.py` | Over `ctx.auto_approve` (`_host.worker_grants`): the declaration, no `SafetyOverride` reach, the scope key, the fail-closed handle without a seam, and the host's real seam. |
| `src/.../issue_radar/tests/test_core_parity.py`, `test_config_lock_owner_only.py`, `test/test_issue_radar_crew_close_race.py`, `test_issue_radar_glab_invoked_name.py`, `test_issue_radar_read_signals_degrade.py` (#30101 moved them out of core test files) | `tests/test_ported_core_cases.py` | Already there from the snapshot's core files; the core-held tool gate's app-id pin is added. |
| (none) | `tests/test_no_host_imports.py`, `test_host_surface.py`, `test_app_hooks.py`, `test_manifest_contract.py` | The host surface pinned, the seams' fail-closed fallbacks, the hook contract and the added reads, the manifest and the bundle (the built-in's notification channels kept, `new-issues` named as the one added). |
| `src/.../issue_radar/tests/test_github_cli_catalog.py` (#45506, #45646) | `tests/test_github_cli_catalog.py` | Every argv the GitHub readers and writers build matches a command `app.json`'s `githubCli` declares, with the gateway's own matcher, and every declared command is built. |
| `src/.../issue_radar/tests/test_issue_radar_gh_bin.py` (the binary resolution) | `tests/test_github_cli_transport.py` | The gateway resolves `gh` now; the file pins what the app makes of each `ctx.github_cli` answer and that no seam refuses. |
| `test_ci_watch.py`'s bus stand-in | The gateway's real `POST /api/notifications/push` handler on a loopback test server (`tests/test_ci_watch.py`), and `tests/test_gateway_rest.py` against the real `GET /api/usage/turns` | The push and the usage read go over HTTP with the app's token. |
| `test_issue_radar_pipeline_*.py` usage-shard fixtures | `usage=` rows shaped as the usage route answers them, and the route's own refusals | D10 (gap 11). |
| The AI tests' `state.sessions` + `llm_helpers.stream_and_collect` stand-ins | A bound context whose `ctx.turns.run_oneshot` records the call (`issue_radar_routes_ai_coverage_helpers._stream`) | The session's teardown, tool rejection and admission are the seam's contract (Kiro Crew `agent_turn_sdk`). |
| `website/src/apps/issue-radar/**/*.test.*` (28), `website/src/test/IssueRadar*` / `issueRadar*` (51) and eleven others | `ui/tests/app/`, `ui/tests/ext/` | Run by vitest in the dashboard's own environment (happy-dom, UTC) with a stand-in host SDK (`ui/tests/stubs/`) whose components are restated from the dashboard's source, so the suites see the markup they were written against. Imports point at `ui/src/`; `renderWithProviders`, `MemoryRouter`, `readSource` and the `i18n/all` loader are test helpers; the dev-only `en-XA` pseudolocale is a test fixture. |
| `agentSessionConcludedNoRerun`, `agentSessionResumeMissingSlot`, `agentSessionFolderResolve`, `agentSessionSeedReceipt`, `IssueRadarSessionTitle` | `ui/tests/ext/agentSessionLauncher.test.ts` | They drove the dashboard's Redux slot flow (gap 4). Every rule of theirs this copy still owns is a case there: probe before resume, a failed probe is an error, decline a concluded item (an unknown status too, an absent one not), re-read first, a failed re-read surfaces, reattach a replacement, `force` starts over, the verdict is never cleared, the merge-request namespace. The `isMissingSlotError`, folder, title, seed-receipt and Auto Improvement cases test dashboard code and stay in Kiro Crew. |
| `ItemSessionsTable.test.tsx`, `CrewEditor.agentRoster.test.tsx`, `IssueRadarConnectFlow.test.tsx`, `IssueRadarGitLabGroups.test.tsx`, `RadioChipGroup.test.tsx`, `issueRadarPolling.test.tsx` | Same files | Mock this app's routes (`liveSlots`, `agents`, `gitlabHosts`) instead of the dashboard's client; the error hand-off is the stub host's navigation; the revert guard lists this app's one converted file; the host's cache-retention constant is pinned locally. |
| (none) | `ui/tests/port/` | The transport, the catalogs (every key the page names resolves), the level-1 fallbacks and the path picker. |

## Wheel fixes ported since the snapshot

Every change to the wheel copy (`src/kiro_crew/apps/builtins/issue_radar/`,
`website/src/apps/issue-radar/`, its tests and its catalog strings) from the
snapshot to `main` `46f62deab7468ec5d0ba153556a4f545b1966ec1`, merged three-way onto this tree, so only
the imports differ:

| Kiro Crew | What |
|---|---|
| #28667 | the PR AI summary cache is keyed to the prompt it was built from (`http_routes/ai.py`, `routes.py`) |
| #32667 | the crews' grant through the worker auto-approve seam, `permissions.workerAutoApprove` |
| `fix/adoption-radar-tools` | the three agent tools on the `agentTools` seam: the `app.json` block, `backend/agent_tools.py`, `crew_read_for_session` / `crew_work_for_session` and `put_investigation`; the tool tests drive the host's real call path |
| #21541 | a human removing the needs-human label resumes a skipped issue (`crew_answer_store.py`, the ledger, the sweep, the brief and ledger spec, Azure reads) |
| #19820 | crews work GitLab repos (the fabric, the runtime, the routes, Item lanes' `!N` pill) |
| #30864 | the crew stop paths clear the slot's shared trust and cached approval policy (`revoke_slot_trust`) |
| #26497 | the crew no-permit card carries its localization token |
| #31481, #31687 | refresh and retry buttons keep focus while busy |
| #31683, #31947, #31187, #32054 | the filter rows, label pills, rail sections and open dashboard announce their state |
| #31127 | a scroll that leaves a reference link in place keeps its card |
| #30511, #31961, #32043 | whole-sentence catalog strings on tagging, the empty panes and the settings intros |
| #30807 | `sliceCodePoints` from its own module |
| #30101, #30746, #29687 | test moves and mixins (the moved core cases were already in `tests/test_ported_core_cases.py`) |
| #33156 | the agent tools as merged: the `fix/adoption-radar-tools` port above, re-merged onto the merged wheel copy (only the route record and the host reads differ) |
| #22123 | the watcher wakes a crew on new work and on an @mention (`crew_mention_scan.py`, `crew_wake_inflight.py`, `gitlab_client_crew_reads.py`, `mention_match.py`, the two crew desk switches and their strings) |
| #28668 | dismissed GitHub reviews are left out of the PR AI summary |
| #28286 | a review verb the provider cannot record is refused with 400 |
| #28199 | a bulk approve row keeps its real head-read error |
| #37394 | `crew_store_records.py`'s settings comment names `_validated_text_setting` |
| #38050 | `tests/test_crew_store_non_utf8.py` takes pytest's `tmp_path` for the store root |
| #35514 | `tests/test_issue_radar_crew_runtime_wake_failed_reads.py`: a failed comment or open-issues read in the wake sweep wakes nobody and leaves `crew-wake-checks.json` byte-identical (on the `ctx.chat_slots` stand-in) |
| #38046 | the crew route helper, fabric, runtime and triage-model tests take their store roots and crew log homes from `tmp_path` |
| #37888 | the auto-merge test's store root from `tmp_path` |
| #37622 | the wake tests' store root from `tmp_path` |
| #45144 | the crew store's caplog reads only the logger under test (the one test it touched, the read-back miss, went with `_landed_since`; the carry's named-row check takes the filter) |
| #43419 | the agent-tool identity pin follows the shared writer into `publish_pid_tenants` |
| #13619 | the pick-generation writers table names Switch All Sessions' second commit |
| #45066 | the no-backend-trust pin names the Spec Builder app |
| #33830 | a reset's unrecorded unit is listed last on the crew ledger read (`_host.causal_units`) |
| #34236 | `glab` on Windows is offered through winget (`_host.PROVIDER_WINGET_ID`) |
| #33132, #33667 | the Investigate and Review buttons and the remaining action buttons keep focus while busy (the host's `Btn` `busy`) |
| #33029, #33204 | a failed issue refresh and a failed overview refresh show in an error notice |
| #33275, #33327, #34380 | whole-sentence catalog strings around inline code, a styled name, a label, a milestone and a repo line (`ui/tests/ext/IssueRadarMarkupSentences.test.tsx`) |
| #26777, #33539, #33542 | test-only: the glab resolution tests on Windows, folded test groups, a crew ledger spec line |
| #31713 | a crew never merges or arms auto-merge on GitLab: `crew_runtime_prompt.may_arm_auto_merge` (the crew's `auto_merge`, never on GitLab, never without a repo key) decides the one merge rule the nudge states, the brief and the ledger spec defer to it, a crew update that changes `auto_merge` refreshes the armed loop's prompt, and the crew editor shows the toggle off and locked on GitLab with its reason (`automerge_gitlab_hint`, a reworded `automerge_hint`; `tests/test_issue_radar_crew_auto_merge.py`) |
| #32503 | every bad-body 400 carries a code: `invalid_json` for a body that does not parse, `body_not_object` for one that is not an object (`http_routes/*`, `routes.py`; `tests/test_issue_radar_bad_body_codes.py`) |
| #37301 | the generic noun crew in each catalog's own script in bn, ja, ko, zh-CN and ru (the pipeline dashboard's strings) |
| #37262, #36562, #31863, #36062 | test-only: an error notice found by its alert role, two wake tests check what was woken, synthetic credentials from the host's `kiro_crew.testing.synthetic_credentials`, the Bot chat's model-pick writer on the pick-generation list |
| #37408 | test-only: credentials planted from `synthetic_credentials.github_classic` (the rule table checks the checksum, so a hand-made `ghp_` literal is no longer recognised) in `test_azure.py`, `test_issue_radar_http_routes_contracts.py`, `test_issue_radar_pipeline_fold.py`, `test_issue_radar_tagging.py`, `test_host_surface.py`; the test floor publishes redaction ON, as Kiro Crew's does |
| #38050, #38035, #38044, #38043 | test-only: store and settings roots from pytest's `tmp_path` instead of `tempfile` (`test_cache_non_utf8`, `test_ci_watch`, `test_gitlab`, `test_lock_no_truncate`, `test_pulls`, `test_store_non_object_cache`, `test_investigation`, `test_issue_detail`, `test_members`, `test_pr_actions`, `test_store_settings`, `test_write_and_ai`, `test_issue_radar_gitlab_blocker_count`, `test_issue_radar_list_probe`, `test_issue_radar_recent_repos`, `test_issue_radar_ref_summary`, `test_issue_radar_tagging`, `test_issue_radar_tagging_queue`, `test_issue_radar_deps`) |
| #45506, #45646 | `permissions.githubCli` and `tests/test_github_cli_catalog.py` (the commands the gateway runs for the app, and the host it was checked for) |

The core-only test `test/test_gitlab_merge_request_comment_wake.py` (core's
monitoring provider) and the dashboard-structure test `issueRadarBoundary.test.ts`
stay in Kiro Crew; `prBulkBarTokens.test.ts`'s rule is already
`ui/tests/ext/IssueRadarPrActions.test.tsx`'s.

## What Kiro Crew keeps doing

The release that adds adoption still ships the built-in. A user's built-in record
moves onto this repository at the commit Kiro Crew pins; a record that cannot
move keeps running the built-in copy, unchanged. Removing the built-in from Kiro
Crew is a later release, after gap 1 is settled.

## Release handoff: one commit for both pins

1. Call the full 40-hex SHA of the ported tree `C` (`git rev-parse HEAD`).
2. In the Kiro Crew release PR that adds adoption, run
   `python3 scripts/adoption_pin.py compute <this URL> C`, add the row it prints
   to `src/kiro_crew/apps/adoption-pins.json`, then
   `python3 scripts/adoption_pin.py verify`.
3. The KiroCrewApps row for `issue-radar` switches to `"type": "git"`, this URL,
   `"ref": "C"`, in the same release, never a branch name.
