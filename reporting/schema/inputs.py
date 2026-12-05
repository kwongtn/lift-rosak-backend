"""Inputs of the equipment fault writes (build notes 6, phases 1a and 1b).

Optional fields are `Maybe[T | None]`: omitted, a value, or an explicit null, which
the mutations treat as omitted. `position` (phase 2) is not here yet.
The services validate and cap what they receive (lengths, list sizes, patterns).
"""

import uuid
from datetime import datetime
from typing import List, Optional

import strawberry

from operation.enums import StationLevel
from reporting.schema.enums import AssetKind, DismissReason


@strawberry.input
class NewUnitInput:
    """A unit that is not listed yet, described by a rider. Empty or omitted: not
    known."""

    station_id: strawberry.ID
    kind: AssetKind
    levels: List[StationLevel]  # empty means not sure
    floor_labels: strawberry.Maybe[Optional[List[str]]] = strawberry.UNSET
    # moderators only
    location_hint: strawberry.Maybe[Optional[str]] = strawberry.UNSET
    line_id: strawberry.Maybe[Optional[strawberry.ID]] = strawberry.UNSET
    platforms: strawberry.Maybe[Optional[List[str]]] = strawberry.UNSET
    entrance: strawberry.Maybe[Optional[str]] = strawberry.UNSET
    going_up: strawberry.Maybe[Optional[bool]] = strawberry.UNSET
    inside_gates: strawberry.Maybe[Optional[bool]] = strawberry.UNSET
    is_different_unit: Optional[bool] = False


@strawberry.input
class ReportAssetProblemInput:
    """A "broken" claim. Exactly one of `assetId` and `newUnit`."""

    asset_id: strawberry.Maybe[Optional[strawberry.ID]] = strawberry.UNSET
    new_unit: strawberry.Maybe[Optional[NewUnitInput]] = strawberry.UNSET
    # send it whenever the screen shows an open issue
    issue_id: strawberry.Maybe[Optional[strawberry.ID]] = strawberry.UNSET
    # required to open an issue when the class has several
    problem: strawberry.Maybe[Optional[str]] = strawberry.UNSET
    # the number on a plate: moderators only
    label_seen: strawberry.Maybe[Optional[str]] = strawberry.UNSET
    # public; NOTE_REJECTED when refused, and then nothing is written
    note: strawberry.Maybe[Optional[str]] = strawberry.UNSET
    client_key: uuid.UUID


@strawberry.input
class ReportAssetWorkingInput:
    """An "It works now" claim."""

    asset_id: strawberry.ID
    # send it whenever there is an open issue
    issue_id: strawberry.Maybe[Optional[strawberry.ID]] = strawberry.UNSET
    # required from moderators: a newer "broken" answers CHANGED
    seen_last_broken_at: strawberry.Maybe[Optional[datetime]] = strawberry.UNSET
    # public, but only moderators read a team claim's; NOTE_REJECTED when refused
    note: strawberry.Maybe[Optional[str]] = strawberry.UNSET
    client_key: uuid.UUID


@strawberry.input
class ModerateAssetIssueInput:
    """Dismiss an open issue and/or mark it reviewed."""

    issue_id: strawberry.ID
    dismiss: strawberry.Maybe[Optional[DismissReason]] = strawberry.UNSET
    mark_reviewed: strawberry.Maybe[Optional[bool]] = strawberry.UNSET
    # required with `dismiss`: the issue's `lastBrokenAt` as the page showed it
    seen_last_broken_at: strawberry.Maybe[Optional[datetime]] = strawberry.UNSET


@strawberry.input
class ModerateAssetEntryInput:
    """Hide or keep an entry's note; with neither, mark a team claim seen."""

    entry_id: strawberry.ID
    hide_note: strawberry.Maybe[Optional[bool]] = strawberry.UNSET


@strawberry.input
class ModerateAssetUnitInput:
    """Exactly one of `verify`, `hide` and `mergeIntoAssetId`."""

    asset_id: strawberry.ID
    # false takes a verification back
    verify: strawberry.Maybe[Optional[bool]] = strawberry.UNSET
    # false shows a hidden unit again
    hide: strawberry.Maybe[Optional[bool]] = strawberry.UNSET
    # not undoable
    merge_into_asset_id: strawberry.Maybe[Optional[strawberry.ID]] = strawberry.UNSET
