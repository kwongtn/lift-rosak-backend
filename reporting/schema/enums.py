"""GraphQL enums of the equipment fault API (build notes 6, phase 1a).

Most wrap the model and rule enums, so the values cannot drift. `AssetReportError` is
written out: notes (1b) add `NOTE_REJECTED` and `ACCOUNT_TOO_NEW`, which phase 1a
never returns.
"""

from enum import Enum

import strawberry

from operation.enums import AssetType
from reporting import enums
from reporting.services import lifecycle

AssetKind = strawberry.enum(AssetType, name="AssetKind")
IssueSeverity = strawberry.enum(enums.IssueSeverity)
IssueState = strawberry.enum(enums.IssueState)
IssueResolution = strawberry.enum(enums.ResolutionKind, name="IssueResolution")
AssetReportOutcome = strawberry.enum(enums.AssetReportOutcome)
strawberry.enum(lifecycle.UnitStatusCode)
UnitStatusCode = lifecycle.UnitStatusCode  # an alias, so mypy takes it as a type


@strawberry.enum
class IssueEntryKind(Enum):
    """What an entry says. Hold rows are never returned."""

    BROKEN = "BROKEN"
    WORKS = "WORKS"
    AUTO_CLOSE = "AUTO_CLOSE"  # the 72-hour close
    DISMISS = "DISMISS"


ENTRY_KINDS = {
    lifecycle.EntryKind.BROKEN: IssueEntryKind.BROKEN,
    lifecycle.EntryKind.WORKING: IssueEntryKind.WORKS,
    lifecycle.EntryKind.AUTO_RESOLVE: IssueEntryKind.AUTO_CLOSE,
    lifecycle.EntryKind.DISMISS: IssueEntryKind.DISMISS,
}


@strawberry.enum
class AssetReportError(Enum):
    """Why a write wrote nothing (`reporting.enums.AssetReportError`, phase 1a)."""

    SIMILAR_UNIT = "SIMILAR_UNIT"
    PROBLEM_REQUIRED = "PROBLEM_REQUIRED"
    LIMIT_REACHED = "LIMIT_REACHED"
    UNDO_EXPIRED = "UNDO_EXPIRED"
    UNDO_REFUSED = "UNDO_REFUSED"
    UNIT_GONE = "UNIT_GONE"
    DISABLED = "DISABLED"
    BLOCKED = "BLOCKED"
    CHANGED = "CHANGED"
