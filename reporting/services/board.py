"""Reads for the unit board, the unit page and the write services, in a fixed number
of queries however many units or issues are asked for.

- `load_entries(issue_ids)`: each issue's live log as `lifecycle.Entry` values (two
  queries). Feed it to `lifecycle.evaluate`, `tally`, `side` and `is_repeat`. Its
  `user_id` is the writer's ID, or a deleted account's `unlinked_key`.
- `claim_entries(entry_ids)`: those entries as `lifecycle.Entry` values, undone ones
  included, for the moderators' list (two queries).
- `status_issues(asset_ids, now)`: what `lifecycle.unit_status` needs per unit (one
  query); `unit_codes(assets, now)` gives each unit its code (the same query).
- `station_banner(assets, codes)`: the lift banner, step-free units only (no query).
- `pending_flags()` and `team_marks_to_review(now)`: what moderators have to review,
  shared by the API's list and Django admin's filters (no query until used).

Sync ORM: call through `sync_to_async` from a resolver. A read may lag the hourly
sweep by up to an hour.
"""

import uuid
from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime, timedelta

from django.db.models import F, OuterRef, Q, QuerySet, Subquery

from operation.asset_classes import REGISTRY
from operation.enums import AssetStatus
from operation.models import Asset
from reporting.enums import OPEN_ISSUE_STATES, IssueSeverity, IssueState, ReportType
from reporting.models import Issue, Report, ReportFlag, Resolution, Vote
from reporting.services import lifecycle
from reporting.services.lifecycle import (
    QUIET_CLOSE_SHOWN_DAYS,
    Entry,
    EntryKind,
    UnitStatusCode,
    banner_counts,
    unit_status,
)

# `Report.type` to the rules' entry kind. COSMETIC_BREAKDOWN ("usable", phase 2) is
# left out: nothing in phase 1a writes one on an issue.
REPORT_KINDS = {
    ReportType.FUNCTIONAL_BREAKDOWN: EntryKind.BROKEN,
    ReportType.RESOLUTION: EntryKind.WORKING,
    ReportType.AUTO_RESOLVE: EntryKind.AUTO_RESOLVE,
    ReportType.DISMISS: EntryKind.DISMISS,
    ReportType.HOLD: EntryKind.HOLD,
}
_FACTS = ("from_moderator", "from_new_account", "is_dispute", "problem")


def report_entry_id(pk: uuid.UUID) -> str:
    return f"r:{pk}"


def vote_entry_id(pk: int) -> str:
    return f"v:{pk}"


def claim_entry_id(
    pk: uuid.UUID, for_report: uuid.UUID | None, for_vote: int | None
) -> str:
    """The entry a note's row belongs to: itself, or the claim a note added later
    names (`Report.note_for_report`, `note_for_vote`)."""
    return vote_entry_id(for_vote) if for_vote else report_entry_id(for_report or pk)


_REPORT_FIELDS = (
    "id", "issue_id", "type", "occurred_at", "created", "reporter_id",
    "unlinked_key", "dismiss_reason", *_FACTS,
)  # fmt: skip
_VOTE_FIELDS = (
    "id", "report__issue_id", "is_upvote", "occurred_at", "created", "user_id",
    "unlinked_key", *_FACTS,
)  # fmt: skip


def _report_entry(row: dict) -> Entry | None:
    """A live report as the rules read it; None for a kind no rule reads (a note
    added after its claim)."""
    kind = REPORT_KINDS.get(row["type"])
    if kind is None:
        return None
    return Entry(
        id=report_entry_id(row["id"]),
        at=row["occurred_at"],
        created=row["created"],
        kind=kind,
        user_id=row["reporter_id"] or row["unlinked_key"],
        dismiss_reason=row["dismiss_reason"],
        **{name: row[name] for name in _FACTS},
    )


def _vote_entry(row: dict) -> Entry:
    return Entry(
        id=vote_entry_id(row["id"]),
        at=row["occurred_at"],
        created=row["created"],
        kind=EntryKind.BROKEN if row["is_upvote"] else EntryKind.WORKING,
        user_id=row["user_id"] or row["unlinked_key"],
        **{name: row[name] for name in _FACTS},
    )


def load_entries(issue_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, list[Entry]]:
    """The live reports and votes of each issue (two queries). A vote belongs to the
    issue of the report it points at, retracted or not."""
    ids = list(issue_ids)
    out: dict[uuid.UUID, list[Entry]] = {pk: [] for pk in ids}
    for row in Report.available_objects.filter(issue_id__in=ids).values(
        *_REPORT_FIELDS
    ):
        if entry := _report_entry(row):
            out[row["issue_id"]].append(entry)
    for row in Vote.available_objects.filter(report__issue_id__in=ids).values(
        *_VOTE_FIELDS
    ):
        out[row["report__issue_id"]].append(_vote_entry(row))
    return out


def claim_entries(entry_ids: Iterable[str]) -> dict[str, Entry]:
    """The entries named, undone ones included (a flagged note outlives its claim),
    whatever their issue, team claims included (two queries)."""
    ids = list(entry_ids)
    reports = Report.all_objects.filter(
        pk__in=[i[2:] for i in ids if i.startswith("r:")]
    ).values(*_REPORT_FIELDS)
    votes = Vote.all_objects.filter(
        pk__in=[i[2:] for i in ids if i.startswith("v:")]
    ).values(*_VOTE_FIELDS)
    entries = [_report_entry(row) for row in reports]
    entries += [_vote_entry(row) for row in votes]
    return {entry.id: entry for entry in entries if entry}


def pending_flags() -> QuerySet[ReportFlag]:
    """Flags on notes not reviewed since they were made: their notes are under To
    review until a moderator decides, hidden ones and those their writer has since
    undone or removed included."""
    return ReportFlag.objects.filter(
        Q(report__reviewed_at__isnull=True) | Q(created__gt=F("report__reviewed_at"))
    )


def team_marks_to_review(now: datetime) -> Q:
    """Units whose team mark is older than `lifecycle.TEAM_MARK_REVIEW_DAYS`, undated,
    or past its expected date."""
    return Q(status=AssetStatus.UNDER_MAINTENANCE) & (
        Q(status_changed_at__lt=now - timedelta(days=lifecycle.TEAM_MARK_REVIEW_DAYS))
        | Q(status_changed_at=None)
        | Q(status_expected_back_on__lt=now.date())
    )


def status_issues(asset_ids: Iterable[int], now: datetime) -> dict[int, list[Issue]]:
    """Per unit, its "cannot use" issues that can decide the status code: the open one
    and those resolved in the last 7 days. Each carries `resolution` (its live
    `Resolution.kind`), so it reads as `lifecycle.IssueFacts`. One query."""
    ids = list(asset_ids)
    shown_since = now - timedelta(days=QUIET_CLOSE_SHOWN_DAYS)
    live_kind = Resolution.available_objects.filter(issue=OuterRef("pk")).values(
        "kind"
    )[:1]
    issues = (
        Issue.objects.filter(asset_id__in=ids, severity=IssueSeverity.BLOCKS_USE)
        .filter(
            Q(state__in=OPEN_ISSUE_STATES)
            | Q(state=IssueState.RESOLVED, closed_at__gte=shown_since)
        )
        .annotate(resolution=Subquery(live_kind))
    )
    out: dict[int, list[Issue]] = defaultdict(list)
    for issue in issues:
        out[issue.asset_id].append(issue)
    return out


def unit_codes(assets: Iterable[Asset], now: datetime) -> dict[int, UnitStatusCode]:
    """Each unit's status code (product spec 9.1). One query; the units' `status`
    (the team mark) must be loaded."""
    units = list(assets)
    issues = status_issues((u.pk for u in units), now)
    return {
        unit.pk: unit_status(
            now,
            issues.get(unit.pk, []),
            team_marked=unit.status == AssetStatus.UNDER_MAINTENANCE,
        )
        for unit in units
    }


def station_banner(
    assets: Iterable[Asset], codes: dict[int, UnitStatusCode]
) -> tuple[int, int] | None:
    """(lifts out of service, lifts that may not work), or None: no banner. Only
    step-free classes count, so an escalator never raises it."""
    step_free = (u for u in assets if REGISTRY[u.asset_type].step_free)
    return banner_counts(codes[u.pk] for u in step_free)
