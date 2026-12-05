"""The crew ledger's vocabulary: its entry type and the closed sets its fields hold.

Issue Radar owns these values. Kiro Crew declared them in its crew log registry only
while it validated the built-in's ``radar/recorded`` entry; the app now appends its
own ``app:issue-radar/recorded`` entry through ``ctx.chat_slots.append_log_entry``
and folds it itself (:mod:`backend.crew_ledger_fold`), so the values live here, with
the same spellings, so every record already written keeps its meaning.

Every reader and writer in the app takes these names from here: the crew store's
schema constants, the write route's checks, the fold's shape gates and the carry of
the pre-projection files.
"""

from __future__ import annotations

from typing import Final

#: The action this app appends a ledger update under. The crew log stores it as
#: ``app:issue-radar/recorded``, signed ``app:issue-radar``.
RECORD_ACTION: Final[str] = "recorded"

#: The core entry type the built-in's ledger writer appended before the move. The
#: gateway's legacy read returns these entries (signed by its own writer) beside the
#: app's own, and the fold reads both the same way.
LEGACY_ENTRY_TYPE: Final[str] = "radar/recorded"

#: Work-item phases. Two classifications hang off this enum and do not coincide:
#: the TTL-active phases age toward the claim TTL, and the editing phases are the
#: ones a crew may hold at most ONE item in.
RADAR_PHASES: tuple[str, ...] = (
    "selected",
    "claimed",
    "investigating",
    "implementing",
    "awaiting-ci",
    "addressing-review",
    "awaiting-merge",
    "awaiting-reply",
    "resolved",
    "skipped",
    "yielded",
    "handed-back",
    "preempted",
)
RADAR_TERMINAL_PHASES: frozenset[str] = frozenset(
    {"resolved", "skipped", "yielded", "handed-back", "preempted"}
)
RADAR_TTL_ACTIVE_PHASES: frozenset[str] = frozenset({"claimed", "investigating", "implementing"})
RADAR_EDITING_PHASES: frozenset[str] = frozenset({"implementing", "addressing-review"})

#: Progress-line kinds. ``sweep`` is the one kind that belongs to no issue: it
#: records that the crew looked at the queue and took nothing, so it is the only
#: kind an entry without ``number`` may carry, and it never carries one.
RADAR_EVENT_KINDS: tuple[str, ...] = (
    "claim",
    "investigate",
    "reply",
    "implement",
    "ci",
    "review",
    "conflict",
    "merge",
    "handback",
    "skip",
    "yield",
    "sweep",
)
RADAR_CREW_LEVEL_EVENT_KIND: Final[str] = "sweep"

#: Why an issue was passed over. Closed, and an unrecognised value is coerced to
#: ``other`` by the writer before the entry is built.
RADAR_SKIP_SCOPES: tuple[str, ...] = (
    "architecture",
    "new-feature",
    "needs-design",
    "needs-decision",
    "needs-investigation",
    "duplicate",
    "already-fixed",
    "not-reproducible",
    "wrong-root-cause",
    "breaking-change",
    "gate-config",
    "other",
)
RADAR_DEFAULT_SKIP_SCOPE: Final[str] = "other"

#: Work-item fields an update may CLEAR by name: a typed field cannot carry a null,
#: so the writer lists the cleared names in ``clear`` and the fold empties each one.
RADAR_CLEARABLE_FIELDS: tuple[str, ...] = (
    "decision",
    "why",
    "next",
    "worktree",
    "branch",
    "base_sha",
    "pr_number",
    "claim_comment_id",
    "ci_state",
    "labels_applied",
    "outcome",
)

#: The members a CI reading carries. The fold keeps these and no other key.
RADAR_CI_KEYS: tuple[str, ...] = ("state", "passed", "total", "round", "inherited_reds")

#: Each CI member's type and ceiling: the record tool's own bounds on its ``ci_*``
#: arguments (``app.json`` ``agentTools``), re-applied to the bytes the fold reads.
RADAR_CI_BOUNDS: dict[str, tuple[type, int]] = {
    "state": (str, 32),
    "passed": (int, 100_000),
    "total": (int, 100_000),
    "round": (int, 1_000),
    "inherited_reds": (int, 100_000),
}

#: The most labels an item retains: the record tool's own ``max_items``.
RADAR_LABELS_LIMIT: Final[int] = 20

#: Each retained numeric field's inclusive range: the record tool's own
#: ``min_val``/``max_val``, so the fold bounds the magnitude of a number it reads.
RADAR_NUMBER_BOUNDS: dict[str, tuple[int, int]] = {
    "number": (1, 1_000_000_000),
    "pr_number": (1, 1_000_000_000),
    "claim_comment_id": (1, 10**18),
}

#: Clamp for every free-text field the fold reads. A shape gate on bytes a reader
#: does not control, so it equals the largest value the record tool accepts (its
#: ``maxLength`` on ``next``, ``decision``, ``why`` and the tried fields).
RADAR_TEXT_LIMIT: Final[int] = 5000

#: Ceilings on the state one crew's fold retains (see :mod:`backend.crew_ledger_fold`).
RADAR_EVENT_LIMIT: Final[int] = 500
RADAR_PHASE_LINE_LIMIT: Final[int] = 200
RADAR_TRIED_LIMIT: Final[int] = 100
RADAR_ITEM_LIMIT: Final[int] = 500
RADAR_SKIP_LIMIT: Final[int] = 5000
RADAR_SCHEMA_VERSION: Final[int] = 1
