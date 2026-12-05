"""GraphQL enums of the equipment fault API (build notes 6).

They wrap the model and rule enums, so the values cannot drift.
"""

from enum import Enum

import strawberry

from operation.enums import AssetType
from reporting import enums
from reporting.services import lifecycle, notes

AssetKind = strawberry.enum(AssetType, name="AssetKind")
IssueSeverity = strawberry.enum(enums.IssueSeverity)
IssueState = strawberry.enum(enums.IssueState)
IssueResolution = strawberry.enum(enums.ResolutionKind, name="IssueResolution")
AssetReportOutcome = strawberry.enum(enums.AssetReportOutcome)
AssetReportError = strawberry.enum(enums.AssetReportError)
DismissReason = strawberry.enum(enums.DismissReason)
NoteFlagReason = strawberry.enum(enums.FlagReason, name="NoteFlagReason")
ModerationReason = strawberry.enum(enums.ModerationReason)
strawberry.enum(notes.NoteState)
NoteState = notes.NoteState  # an alias, so mypy takes it as a type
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
