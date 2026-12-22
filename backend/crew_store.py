"""Crew records, work items and the append-only event ledger.

One repository's crews live under its repo data dir::

    repos/<owner>/<repo>/crews/settings.json      protocol constants, repo-wide
    repos/<owner>/<repo>/crews/<crew_id>.json     one crew

Those two are operator configuration and are files. The crew's WORK (its work
items, its progress lines and its passes) is not: it is a fold of the crew's own
crew log. ``issue_radar_crew_record`` appends one ``app:issue-radar/recorded`` entry
per call to the crew log of the crew's chat slot (``ctx.chat_slots.append_log_entry``),
and every read of a work item, a progress line or the repository's shared skip index
folds those entries, and the ``radar/recorded`` entries the built-in wrote before the
move (``backend.crew_ledger_fold``). See ``crew_store_log`` for what that buys and what
it costs. Every ledger read and write is a coroutine; the record and settings reads
stay blocking functions.

Every file carries ``schema``. Issue Radar's usual versioning strategy — a schema
mismatch is a cache miss, refetch from the forge — does NOT transfer here: a crew
record has no upstream to refetch from, so readers coerce forward on read and a
real migration is required if the shape ever changes incompatibly.

Locking. ``store_issues.py``'s per-record lock is the model for the crew record. A
ledger write holds the crew's write lock (an ``asyncio`` lock) across its fold, its
refusals and its append, and every invariant the old three-file transaction held
under three locks (a phase never moves without its logged reason, an issue is never
skipped without being indexed) is a property of ONE entry instead.
"""

from __future__ import annotations

import importlib as _importlib
import sys as _sys
from typing import TYPE_CHECKING

from . import _facade_mirror

# This module is the facade of Issue Radar's crew store, and every name is reached
# through it as ``backend.crew_store.<name>``:
# a read is served by the owner that binds the name, and a write -- ``monkeypatch.setattr``,
# ``mock.patch`` -- reaches every owner holding it (:mod:`backend._facade_mirror`). Owners
# never import this module. New work goes to the owner of its responsibility:
#
#   ``crew_store_records`` -- the schema, number guards, paths, settings and crew records
#   ``crew_store_log`` -- the ledger's entry type, errors, write locks, the per-slot fold
#   ``crew_store_carry`` -- carrying the pre-projection files into the crew log
#   ``crew_store_ledger`` -- the folded work items, events and passes, and the appends
#   ``crew_store_fabric`` -- the fabric fold of every crew's work items


#: Owner modules, lowest layer first: the first holder of a name answers its reads.
_OWNERS = (
    f"{__package__}.crew_store_records",
    f"{__package__}.crew_store_log",
    f"{__package__}.crew_store_carry",
    f"{__package__}.crew_store_ledger",
    f"{__package__}.crew_store_fabric",
)
for _owner in _OWNERS:
    _importlib.import_module(_owner)
#: Name the facade serves but does not bind -> the owner that answers a read of it.
_EXPORTS: dict[str, str] = {}
_EXPORTS.update(_facade_mirror.install(_sys.modules[__name__], _OWNERS, excluded=()).served)
_sys.modules[__name__].__class__ = _facade_mirror.MirroredModule
#: What a star import binds: every public name of the unsplit module's namespace.
__all__ = sorted(n for n in set(globals()) | set(_EXPORTS) if not n.startswith("_"))

if TYPE_CHECKING:  # every owner-defined name in _EXPORTS, for type checkers and IDEs
    from .crew_store_carry import (  # noqa: F401
        _CARRIED_TEXT_FIELDS,
        _CARRY_SHRINK_STEPS,
        _ENTRY_DATA_BYTES,
        _ITEMS_CARRIED_MARKER,
        _ITEMS_CARRY_BEGUN_MARKER,
        _MAX_CARRIED_TEXT,
        _SKIPS_CARRIED_MARKER,
        _SKIPS_CARRY_BEGUN_MARKER,
        _begin_carry,
        _carried_history_complete,
        _carry_legacy_forward,
        _carry_pending,
        _entry_fits,
        _finish_carry,
        _legacy_carry_rows,
        _legacy_ci_state,
        _legacy_item_entries,
        _legacy_number,
        _legacy_preview,
        _legacy_skip_entry,
        _legacy_text,
        _mark_carry_begun,
        _read_legacy_json,
        _shrink_to_fit,
        _touch,
        _tried_key,
    )
    from .crew_store_fabric import (  # noqa: F401
        FABRIC_SCHEMA,
        OFF_SPINE_PHASES,
        SPINE_PHASES,
        _fabric_title_hints,
        _fold_one_item,
        fold_fabric,
    )
    from .crew_store_ledger import (  # noqa: F401
        _WriteView,
        _all_ledgers,
        _answer_over_own_pass,
        _answered_over,
        _append,
        _editing_item,
        _entry_data,
        _hides,
        _prepare_write,
        _record_entry,
        _require_live_slot,
        _reskip_locks,
        _skip_precedence,
        _standing_skip,
        _state,
        _write_view,
        commit_work_progress,
        is_skipped,
        list_work_items,
        normalize_forge_time,
        open_slot_count,
        read_answers,
        read_events,
        read_ledger,
        read_skips,
        read_work_item,
        recent_skips,
        record_crew_checkpoint,
        record_human_answer,
    )
    from .crew_store_log import (  # noqa: F401
        CODE_NOT_RECORDED,
        CODE_RATE_LIMITED,
        CODE_TOO_LARGE,
        CODE_UNAVAILABLE,
        CrewLedgerEntryTooLarge,
        CrewLedgerNotRecorded,
        CrewLedgerUnavailable,
        LEDGER_ENTRY_TYPE,
        T,
        _FoldCell,
        _advanced,
        _crew_write_lock,
        _fold_locks,
        _folds,
        _log_error_code,
        _loop_lock,
        _nothing_saved,
        _record_slot_key,
        _refusal,
        _step_all,
        _write_locks,
        append_entry,
        entry_legacy_type,
        fold_copy,
        forget_folds,
        is_ledger_entry,
        ledger_slot_key,
        ledger_value,
        with_fold,
    )
    from .crew_store_records import (  # noqa: F401
        ANSWERABLE_SKIP_SCOPES,
        ANSWERED_EVENT_KIND,
        CLEARABLE_FIELDS,
        CREW_LEVEL_EVENT_KIND,
        CREW_SCHEMA,
        CrewStoreError,
        DEFAULT_BACKSTOP_WAKE_SECS,
        DEFAULT_SETTINGS,
        DEFAULT_SKIP_SCOPE,
        EDITING_PHASES,
        EVENT_KINDS,
        MAX_BACKSTOP_WAKE_SECS,
        MAX_MAX_OPEN,
        MAX_SETTING_TEXT,
        MIN_BACKSTOP_WAKE_SECS,
        MIN_MAX_OPEN,
        NAME_POOL,
        PHASES,
        SKIP_SCOPES,
        TERMINAL_PHASES,
        TTL_ACTIVE_PHASES,
        _BOOL_SETTINGS,
        _CREW_ID_MINT_TRIES,
        _CREW_ID_RE,
        _DEFAULT_CREW,
        _TEXT_SETTINGS,
        _app_root,
        _coerce_crew,
        _crew_id_in_use,
        _crew_lock_path,
        _crews_path,
        _finite_int,
        _hold_releases,
        _mint_crew_id,
        _mint_lock,
        _records_lock_path,
        _require_crew_id,
        _validated_backstop_wake,
        _validated_crew_patch,
        _validated_max_open,
        _validated_model_id,
        _validated_text_setting,
        _validated_ttl_hours,
        coerce_skip_scope,
        create_crew,
        crew_path,
        crew_slot_key,
        crews_dir,
        events_path,
        hold_releases,
        is_crew_id,
        list_crews,
        logger,
        model_settings,
        new_slot_key,
        read_crew,
        read_settings,
        retire_crew,
        set_crew_model_held,
        set_crew_paused,
        settings_path,
        skips_path,
        suggest_names,
        taken_names,
        update_crew,
        work_item_path,
        write_settings,
    )

if TYPE_CHECKING:  # names it serves from outside the owner family, from their homes
    from ._host import (  # noqa: F401
        APP_NAME,
        HostCapabilityMissing,
        atomic_write,
        atomic_write_module,
        data_home,
        is_model_picker_id,
        platform_compat,
        read_json_or,
    )
    from . import (  # noqa: F401
        crew_ledger_fold as fold,
        store,
    )
    from .crew_slots import (  # noqa: F401
        LEGACY_SLOT_KEY_PREFIX,
        SLOT_KEY_PREFIX,
        chat_slots,
        dashboard_state,
        live_slot,
        require_chat_slots,
    )
    from .crew_vocab import (  # noqa: F401
        LEGACY_ENTRY_TYPE,
        RADAR_CLEARABLE_FIELDS,
        RADAR_CREW_LEVEL_EVENT_KIND,
        RADAR_DEFAULT_SKIP_SCOPE,
        RADAR_EDITING_PHASES,
        RADAR_EVENT_KINDS,
        RADAR_NUMBER_BOUNDS,
        RADAR_PHASES,
        RADAR_SKIP_SCOPES,
        RADAR_TERMINAL_PHASES,
        RADAR_TEXT_LIMIT,
        RADAR_TRIED_LIMIT,
        RADAR_TTL_ACTIVE_PHASES,
        RECORD_ACTION,
    )
