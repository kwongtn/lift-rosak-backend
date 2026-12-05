"""The moderators' To review list (`assetModerationQueue`, product spec 7.10).

Moderators only. One sync read in a fixed number of queries, at most `QUEUE_CAP`
rows per reason, oldest first; the reasons come in the order below. A unit, issue or
claim can appear under several reasons. Hidden units and dismissed issues are never
listed, except under flagged notes: a flagged note stays until a moderator decides,
whatever became of its claim, issue or unit.
"""

import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import List, Optional

import strawberry
from asgiref.sync import sync_to_async
from django.db.models import DateTimeField, Min, Q, QuerySet
from django.db.models.functions import Coalesce
from django.utils import timezone
from graphql import GraphQLError
from strawberry.types import Info

from operation.enums import AssetSource, AssetStatus
from operation.models import Asset as AssetModel
from operation.schema.scalars import Asset, visible_units
from reporting.enums import OPEN_ISSUE_STATES, IssueSeverity, ReportType
from reporting.models import Report
from reporting.schema.enums import ModerationReason
from reporting.schema.loaders import public_issues
from reporting.schema.scalars import (
    AssetIssue,
    IssueEntry,
    issue_entry,
    viewer_id,
    viewer_is_moderator,
)
from reporting.services import board, lifecycle

QUEUE_CAP = 50


@strawberry.type
class ModerationItem:
    """One thing to look at. `entry` is set for a flagged note and a team claim,
    `issue` where there is one anyone may see. `since`: the first flag not yet
    reviewed, the claim, the issue's last entry, the unit's creation or the mark's
    date. A note its writer undid has `noteState` REMOVED, and an undone added note
    its own entry ID; `moderateAssetEntry` takes the ID as given."""

    reason: ModerationReason
    asset: Asset
    issue: Optional[AssetIssue]
    entry: Optional[IssueEntry]
    since: datetime


@dataclass(frozen=True)
class _Row:
    reason: ModerationReason
    since: datetime
    asset_id: int
    issue_id: uuid.UUID | None = None
    # the claim; `shown_as` names the row of an undone note instead, whose claim may
    # have a new note by now
    entry_id: str | None = None
    shown_as: str | None = None


def _flagged_notes() -> list[_Row]:
    """Not narrowed to visible units or live claims: an undo, which can hide a unit
    or withdraw an issue, must not end a review."""
    flagged = dict(
        board.pending_flags()
        .filter(report__asset__isnull=False)
        .values("report_id")
        .annotate(since=Min("created"))
        .order_by("since", "report_id")
        .values_list("report_id", "since")[:QUEUE_CAP]
    )
    rows = [
        _Row(
            ModerationReason.FLAGGED_NOTE,
            flagged[note["pk"]],
            note["asset_id"],
            note["issue_id"],
            board.claim_entry_id(
                note["pk"], note["note_for_report_id"], note["note_for_vote_id"]
            ),
            board.report_entry_id(note["pk"]) if note["is_removed"] else None,
        )
        for note in Report.all_objects.filter(pk__in=flagged).values(
            "pk",
            "asset_id",
            "issue_id",
            "is_removed",
            "note_for_report_id",
            "note_for_vote_id",
        )
    ]
    return sorted(rows, key=lambda row: (row.since, row.entry_id))


def _team_claims(units: QuerySet[AssetModel]) -> list[_Row]:
    claims = (
        Report.available_objects.filter(
            type=ReportType.RESOLUTION,
            issue__isnull=True,
            reviewed_at__isnull=True,
            asset__in=units.filter(status=AssetStatus.UNDER_MAINTENANCE),
        )
        .order_by("occurred_at", "pk")
        .values_list("pk", "asset_id", "occurred_at")[:QUEUE_CAP]
    )
    return [
        _Row(
            ModerationReason.TEAM_MARK_CLAIM,
            at,
            asset_id,
            entry_id=board.report_entry_id(pk),
        )
        for pk, asset_id, at in claims
    ]


def _issues(reason: ModerationReason, which: Q) -> list[_Row]:
    issues = (
        public_issues()
        .filter(which, severity=IssueSeverity.BLOCKS_USE)
        .order_by("last_entry_at", "pk")
        .values_list("pk", "asset_id", "last_entry_at")[:QUEUE_CAP]
    )
    return [_Row(reason, at, asset_id, issue_id=pk) for pk, asset_id, at in issues]


def _unknown(at: datetime) -> Q:
    """Open issues whose unit shows "Status unknown" (`lifecycle.unit_status`)."""
    reported = at - timedelta(days=lifecycle.UNKNOWN_DAYS_REPORTED)
    confirmed = at - timedelta(days=lifecycle.UNKNOWN_DAYS_CONFIRMED)
    quiet = Q(confirmed_at__isnull=True, last_entry_at__lte=reported) | Q(
        confirmed_at__isnull=False, last_entry_at__lte=confirmed
    )
    marked = Q(asset__status=AssetStatus.UNDER_MAINTENANCE)
    return Q(state__in=OPEN_ISSUE_STATES) & quiet & ~marked


def _units(
    reason: ModerationReason, units: QuerySet[AssetModel], dated: str
) -> list[_Row]:
    """Units dated by the column `dated`, or by their creation where it is empty."""
    since = Coalesce(dated, "created", output_field=DateTimeField())
    rows = units.annotate(since=since).order_by("since", "pk")
    return [
        _Row(reason, at, pk) for pk, at in rows.values_list("pk", "since")[:QUEUE_CAP]
    ]


def _rows(at: datetime) -> list[_Row]:
    units = visible_units()
    new = units.filter(source=AssetSource.RIDER, is_verified=False)
    return (
        _flagged_notes()
        + _team_claims(units)
        + _issues(ModerationReason.NEEDS_REVIEW, Q(needs_review=True))
        + _issues(ModerationReason.STATUS_UNKNOWN, _unknown(at))
        + _units(ModerationReason.NEW_UNIT, new, "created")
        + _units(
            ModerationReason.OLD_TEAM_MARK,
            units.filter(board.team_marks_to_review(at)),
            "status_changed_at",
        )
    )


def _queue(viewer: int, at: datetime) -> list[ModerationItem]:
    rows = _rows(at)
    # hidden units too: only flagged notes name one, the other reasons filter them
    assets = (
        AssetModel.objects.select_related("station", "line")
        .prefetch_related("station__lines")
        .in_bulk({row.asset_id for row in rows})
    )
    issues = public_issues().in_bulk({r.issue_id for r in rows if r.issue_id})
    entries = board.claim_entries(r.entry_id for r in rows if r.entry_id)
    items = []
    for row in rows:
        asset = assets.get(row.asset_id)
        issue = issues.get(row.issue_id) if row.issue_id else None
        entry = entries.get(row.entry_id) if row.entry_id else None
        if asset is None:
            continue  # gone since its row was read
        if entry and row.shown_as:
            entry = replace(entry, id=row.shown_as)
        items.append(
            ModerationItem(
                reason=row.reason,
                asset=asset,  # type: ignore[arg-type]  # the model backs the type
                issue=AssetIssue.of(issue) if issue else None,
                entry=issue_entry(entry, viewer, asset.pk) if entry else None,
                since=row.since,
            )
        )
    return items


async def asset_moderation_queue(info: Info) -> List[ModerationItem]:
    """To review, for moderators: flagged notes (until a moderator decides, also once
    undone or removed), "works" claims on team-marked units, issues marked for review,
    "Status unknown" units, rider-added units, and team marks older than the review age
    or past their expected date. At most 50 each."""
    if not await viewer_is_moderator(info):
        raise GraphQLError("Moderators only.")
    items = await sync_to_async(_queue)(viewer_id(info), timezone.now())
    units = info.context.loaders["reporting"]["unit_loader"]
    for item in items:
        if not item.asset.is_hidden:  # the loader holds visible units only
            units.prime(item.asset.pk, item.asset)  # type: ignore[attr-defined]
    return items
