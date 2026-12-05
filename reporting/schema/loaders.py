"""Reads of the equipment fault API: the shared querysets and the DataLoaders
(registered under `"reporting"` in `rosak/context.py`, one set per request).

Every resolver reads issues through `public_issues()` and units through
`operation.schema.scalars.visible_units()`, so no path returns a dismissed issue or a
hidden unit. Entries come from `board.load_entries` (live rows only); the API drops
hold rows and never returns the writer of any row, only whether it is the viewer's.
Each loader batches a whole board into a fixed number of queries.
"""

import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from functools import cached_property
from typing import Any

from asgiref.sync import sync_to_async
from django.db.models import Max, OuterRef, Q, QuerySet, Subquery
from strawberry.dataloader import DataLoader

from operation.models import Asset
from operation.schema.scalars import visible_units
from reporting.enums import IssueState, ReportType
from reporting.models import Issue, Report, Resolution, Vote
from reporting.services import board, faults, lifecycle
from reporting.services.lifecycle import Entry, EntryKind


def public_issues() -> QuerySet[Issue]:
    """The issues anyone may see: never a dismissed one (withdrawn and combined issues
    are dismissed too) and never one of a hidden unit. Each carries `resolution`, the
    kind of its live `Resolution` (None while open)."""
    live_kind = Resolution.available_objects.filter(issue=OuterRef("pk")).values(
        "kind"
    )[:1]
    return (
        Issue.objects.exclude(state=IssueState.DISMISSED)
        .filter(asset__in=visible_units())
        .annotate(resolution=Subquery(live_kind))
    )


@dataclass(frozen=True)
class ViewerClaims:
    """One viewer's claims on one unit: the latest live one (team claims included,
    claims on dismissed issues left out) and when they last sent a team claim (undone
    ones included: they count towards one per 12 hours, as in the write)."""

    latest: Entry | None = None
    team_claim_at: datetime | None = None


@dataclass
class IssueLog:
    """One issue's live entries (hold rows included: the rules need them) and what
    the fields derive from them, worked out once per request however many fields,
    aliases or objects ask (the loader hands every one the same log)."""

    entries: list[Entry]
    # (viewer, kind) -> whether that claim would count now (`viewerCanSay…`)
    can_say: dict[tuple[int, EntryKind], bool] = field(default_factory=dict)

    @cached_property
    def evaluation(self) -> lifecycle.Evaluation:
        return lifecycle.evaluate(self.entries)

    @cached_property
    def ordered(self) -> list[Entry]:
        """Oldest first."""
        return sorted(self.entries, key=lambda e: (e.at, e.created, e.id))


def _load_moderators(keys: list[int]) -> list[bool]:
    return [faults.is_moderator(user_id) for user_id in keys]


def _load_units(keys: list[int]) -> list[Asset | None]:
    units = visible_units(Asset.objects.select_related("station", "line"))
    found = units.in_bulk(keys)
    return [found.get(key) for key in keys]


def _load_texts(keys: list[str]) -> list[tuple[str, str]]:
    """(`label_seen`, `location_hint`) of each entry; votes carry none."""
    report_ids = [key[2:] for key in keys if key.startswith("r:")]
    texts = {
        str(pk): (seen, hint)
        for pk, seen, hint in Report.available_objects.filter(
            pk__in=report_ids
        ).values_list("pk", "label_seen", "location_hint")
    }
    return [
        texts.get(key[2:], ("", "")) if key.startswith("r:") else ("", "")
        for key in keys
    ]


_SHOWN_ISSUE = Q(issue__isnull=True) | ~Q(issue__state=IssueState.DISMISSED)


def _viewer_claims(user_id: int, asset_ids: list[int]) -> dict[int, ViewerClaims]:
    """Three queries for any number of units."""
    reports = (
        Report.available_objects.filter(reporter_id=user_id, asset_id__in=asset_ids)
        .filter(
            Q(issue__isnull=False, type=ReportType.FUNCTIONAL_BREAKDOWN)
            | Q(type=ReportType.RESOLUTION)
        )
        .filter(_SHOWN_ISSUE)
        .order_by("asset_id", "-occurred_at", "-created", "-id")
        .distinct("asset_id")
        .values(
            "id",
            "asset_id",
            "type",
            "occurred_at",
            "created",
            "from_moderator",
            "problem",
        )
    )
    votes = (
        Vote.available_objects.filter(
            user_id=user_id,
            report__asset_id__in=asset_ids,
            report__issue__isnull=False,
        )
        .exclude(report__issue__state=IssueState.DISMISSED)
        .order_by("report__asset_id", "-occurred_at", "-created", "-id")
        .distinct("report__asset_id")
        .values(
            "id",
            "report__asset_id",
            "is_upvote",
            "occurred_at",
            "created",
            "from_moderator",
            "problem",
        )
    )
    team_claims = dict(
        Report.all_objects.filter(
            reporter_id=user_id,
            asset_id__in=asset_ids,
            issue__isnull=True,
            type=ReportType.RESOLUTION,
        )
        .values("asset_id")
        .annotate(at=Max("occurred_at"))
        .values_list("asset_id", "at")
    )
    latest: dict[int, Entry] = {}
    claims = [
        (row["asset_id"], board.report_entry_id(row["id"]), row,
         EntryKind.BROKEN if row["type"] == ReportType.FUNCTIONAL_BREAKDOWN
         else EntryKind.WORKING)
        for row in reports
    ] + [
        (row["report__asset_id"], board.vote_entry_id(row["id"]), row,
         EntryKind.BROKEN if row["is_upvote"] else EntryKind.WORKING)
        for row in votes
    ]  # fmt: skip
    for asset_id, entry_id, row, kind in claims:
        entry = Entry(
            id=entry_id,
            at=row["occurred_at"],
            created=row["created"],
            kind=kind,
            user_id=user_id,
            from_moderator=row["from_moderator"],
            problem=row["problem"],
        )
        mine = latest.get(asset_id)
        if mine is None or (entry.at, entry.created) > (mine.at, mine.created):
            latest[asset_id] = entry
    return {
        asset_id: ViewerClaims(latest.get(asset_id), team_claims.get(asset_id))
        for asset_id in asset_ids
    }


def _load_viewer_claims(keys: list[tuple[int, int]]) -> list[ViewerClaims]:
    by_user: dict[int, list[int]] = defaultdict(list)
    for user_id, asset_id in keys:
        by_user[user_id].append(asset_id)
    found = {
        user_id: _viewer_claims(user_id, asset_ids)
        for user_id, asset_ids in by_user.items()
    }
    return [found[user_id][asset_id] for user_id, asset_id in keys]


async def batch_load_moderators(keys: list[int]) -> list[bool]:
    return await sync_to_async(_load_moderators)(keys)


async def batch_load_entries(keys: list[uuid.UUID]) -> list[IssueLog]:
    loaded = await sync_to_async(board.load_entries)(keys)
    return [IssueLog(loaded[key]) for key in keys]


async def batch_load_units(keys: list[int]) -> list[Asset | None]:
    return await sync_to_async(_load_units)(keys)


async def batch_load_texts(keys: list[str]) -> list[tuple[str, str]]:
    return await sync_to_async(_load_texts)(keys)


async def batch_load_viewer_claims(
    keys: list[tuple[int, int]],
) -> list[ViewerClaims]:
    return await sync_to_async(_load_viewer_claims)(keys)


ReportingContextLoaders: dict[str, DataLoader[Any, Any]] = {
    # user ID -> holds the ASSET_MODERATOR clearance: looked up once per request
    "moderator_loader": DataLoader(load_fn=batch_load_moderators),
    # issue ID -> IssueLog: its live entries and their evaluation, once per request
    "entries_loader": DataLoader(load_fn=batch_load_entries),
    # asset ID -> the visible unit (station and line joined), or None
    "unit_loader": DataLoader(load_fn=batch_load_units),
    # entry ID -> (label_seen, location_hint): read for moderators only
    "texts_loader": DataLoader(load_fn=batch_load_texts),
    # (user ID, asset ID) -> ViewerClaims
    "viewer_claims_loader": DataLoader(load_fn=batch_load_viewer_claims),
}
