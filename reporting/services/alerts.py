"""The moderator alerts (build notes 8, "1a, alerts"; product spec 7.10 and 9.1).

The fault services call `queue_alert` through `transaction.on_commit(..., robust=True)`,
once per transition, with IDs and a trigger only; the hourly sweep calls
`queue_quiet_close_summary` once per run that closed something. Both queue a task in
`reporting/tasks.py` that reads the state again when it runs, builds the text here
and sends it to `TELEGRAM_MODERATOR_CHAT_ID` through
`telegram_provider/utils.py::send_message`. The text names the station, the unit,
its state and two links (a flagged note's: no state, and a link to the note in
Django admin): never names, notes, flag reasons, `label_seen` or `location_hint`.
Retract all and merge send nothing. An empty `TELEGRAM_MODERATOR_CHAT_ID` turns
alerts off: nothing queued, sent or logged. With `TELEGRAM_WEBHOOK_SECRET` set, a
message may carry buttons (`telegram_provider/asset_alerts.py`).
"""

import html
import logging
import uuid
from collections.abc import Sequence
from datetime import datetime
from enum import StrEnum
from typing import Any

from django.conf import settings
from django.db.models import Exists, OuterRef
from django.urls import reverse
from django.utils import timezone

from operation.asset_classes import REGISTRY
from operation.enums import AssetSource, AssetStatus, AssetType
from operation.models import Asset
from reporting.enums import (
    OPEN_ISSUE_STATES,
    IssueState,
    ReportType,
    ResolutionKind,
)
from reporting.models import Issue, Report, Resolution
from reporting.services import board, lifecycle
from reporting.services.lifecycle import UnitStatusCode

logger = logging.getLogger(__name__)

# The enqueue runs in the rider's request after the commit: one publish attempt
# with short socket waits, so a broker that is down costs at most about 2 s.
PUBLISH_TRANSPORT_OPTIONS = {
    "max_retries": 0,
    "socket_connect_timeout": 1,
    "socket_timeout": 1,
}
# units listed in one sweep summary; the rest are counted
SUMMARY_LIMIT = 10


class AlertTrigger(StrEnum):
    # an issue opened on a lift
    NEW_LIFT_ISSUE = "NEW_LIFT_ISSUE"
    # a lift issue closed by its reporter's or two riders' "works"
    LIFT_CLOSED_BY_RIDERS = "LIFT_CLOSED_BY_RIDERS"
    # a lift issue closed by the 72-hour rule inside a rider's write (the sweep's
    # closes go into one summary per run instead)
    LIFT_CLOSED_NO_OBJECTION = "LIFT_CLOSED_NO_OBJECTION"
    # a rider added a unit, or added an exact hidden one and so showed it again;
    # `issue_id` is the issue that adding opened
    RIDER_ADDED_UNIT = "RIDER_ADDED_UNIT"
    # `Issue.needs_review` turned on
    NEEDS_REVIEW = "NEEDS_REVIEW"
    # "works" on a team-marked unit with no open issue; `entry_id` is the claim
    TEAM_MARK_CLAIM = "TEAM_MARK_CLAIM"
    # a note's first flag, unless that flag hid it; `entry_id` is the note's row
    NOTE_FLAGGED = "NOTE_FLAGGED"
    # flags hid a note; `entry_id` is the note's row
    NOTE_HIDDEN = "NOTE_HIDDEN"


QUIET_CLOSE = "closed, not confirmed: nobody objected for 72 hours"
HEADLINES = {
    AlertTrigger.NEW_LIFT_ISSUE: "New lift issue",
    AlertTrigger.LIFT_CLOSED_BY_RIDERS: "Riders closed a lift breakdown",
    AlertTrigger.LIFT_CLOSED_NO_OBJECTION: f"Lift issue {QUIET_CLOSE}",
    AlertTrigger.RIDER_ADDED_UNIT: "Unit added by a rider",
    AlertTrigger.NEEDS_REVIEW: "Issue marked for review",
    AlertTrigger.TEAM_MARK_CLAIM: '"It works now" on a team-marked unit',
    AlertTrigger.NOTE_FLAGGED: "A note was flagged",
    AlertTrigger.NOTE_HIDDEN: "A note was hidden by flags",
}
# about one note, not the unit's state
NOTE_TRIGGERS = (AlertTrigger.NOTE_FLAGGED, AlertTrigger.NOTE_HIDDEN)
# what a close alert needs to still be true
CLOSE_KINDS = {
    AlertTrigger.LIFT_CLOSED_BY_RIDERS: (
        ResolutionKind.REPORTER,
        ResolutionKind.RIDERS,
    ),
    AlertTrigger.LIFT_CLOSED_NO_OBJECTION: (ResolutionKind.NO_OBJECTION,),
}

# Product spec 9.1, the label column; {when} is filled from the unit or its issue.
STATE_LABELS = {
    UnitStatusCode.TEAM_MAINTENANCE: "Under maintenance, marked by the MLPTF team, {when}",
    UnitStatusCode.STATUS_UNKNOWN: "Status unknown, last reported broken {when}",
    UnitStatusCode.MAYBE_BROKEN: "May still be broken. A rider says it works",
    UnitStatusCode.STOPPED_WALKABLE: "Stopped, can be walked",
    UnitStatusCode.BROKEN_CONFIRMED: "Broken, confirmed",
    UnitStatusCode.REPORTED_BROKEN: "Reported broken",
    UnitStatusCode.CHECKED_WORKING: "Working, checked {when}",
    UnitStatusCode.RIDERS_SAY_WORKS: "Riders say it works again",
    UnitStatusCode.REPORTER_SAYS_WORKS: "The reporter says it works again",
    UnitStatusCode.ONE_RIDER_SAYS_WORKS: "A rider says it works again, not confirmed",
    UnitStatusCode.PROBLEM_REPORTED: "Has a problem",
    UnitStatusCode.NO_CURRENT_REPORTS: "No current reports",
}


def queue_alert(
    trigger: AlertTrigger,
    *,
    asset_id: int,
    issue_id: uuid.UUID | None,
    entry_id: str | None,
) -> None:
    """Queue one moderator alert. Runs after the write committed and never raises:
    a broker error is logged (without its text) and the alert is lost, never the
    write. One call per issue (for `TEAM_MARK_CLAIM`, per claim; for the note
    triggers, per note) and trigger. `entry_id` is `"r:<uuid>"`."""
    from reporting.tasks import send_moderator_alert  # tasks imports the services

    publish(
        send_moderator_alert,
        {
            "trigger": str(trigger),
            "asset_id": asset_id,
            "issue_id": str(issue_id) if issue_id else None,
            "entry_id": entry_id,
        },
        f"{trigger} for asset {asset_id}, issue {issue_id}",
    )


def queue_quiet_close_summary(issue_ids: Sequence[uuid.UUID]) -> None:
    """Queue the sweep's one summary of the issues it closed by the 72-hour rule; the
    task keeps the lifts. Never raises, like `queue_alert`."""
    from reporting.tasks import send_quiet_close_summary

    publish(
        send_quiet_close_summary,
        {"issue_ids": [str(pk) for pk in issue_ids]},
        f"summary of {len(issue_ids)} closes",
    )


def publish(task: Any, kwargs: dict[str, Any], what: str) -> bool:
    """One publish attempt for a task about the moderator chat; never raises. False
    when the chat is unset or the broker refused."""
    if not settings.TELEGRAM_MODERATOR_CHAT_ID:
        return False
    try:
        with task.app.connection_for_write(
            transport_options=PUBLISH_TRANSPORT_OPTIONS
        ) as connection:
            task.apply_async(kwargs=kwargs, connection=connection, retry=False)
    except Exception as exc:  # boundary: a broker error may name the broker URL
        logger.error("Moderator alert %s not queued: %s", what, type(exc).__name__)
        return False
    return True


def alert_text(
    trigger: AlertTrigger,
    *,
    asset_id: int,
    issue_id: uuid.UUID | None,
    entry_id: str | None,
    now: datetime | None = None,
) -> str | None:
    """The alert as it reads now (HTML), or None when there is nothing left to say:
    the unit is gone or hidden, or what triggered it was undone or settled since."""
    asset = (
        Asset.objects.select_related("station")
        .filter(pk=asset_id, is_hidden=False)
        .first()
    )
    if asset is None or not _still_true(trigger, asset, issue_id, entry_id):
        return None
    admin_path = None
    if trigger in NOTE_TRIGGERS:
        # the report list, filtered to the note: Hide note and Keep note are there
        admin_path = (
            f"{reverse('admin:reporting_report_changelist')}"
            f"?id__exact={_row_id(entry_id)}"
        )
    return body(trigger, asset, now or timezone.now(), admin_path)


def body(
    trigger: AlertTrigger,
    asset: Asset,
    now: datetime,
    admin_path: str | None = None,
) -> str:
    """The message about one unit (HTML): what happened, station, unit, state and
    links. `admin_path` replaces the unit's Django admin page."""
    station, unit, state, links = _describe(asset, now, admin_path)
    lines = [
        f"<b>{html.escape(HEADLINES[trigger], quote=False)}</b>",
        f"Station: {station}",
        f"Unit: {unit}",
    ]
    if trigger not in NOTE_TRIGGERS:
        lines.append(f"State: {state}")
    return "\n".join([*lines, links])


def quietly_closed_lift_issues(issue_ids: Sequence[uuid.UUID]) -> list[Issue]:
    """Of `issue_ids`, the issues on visible lifts still closed by the 72-hour rule,
    by station and unit name."""
    live_close = Resolution.available_objects.filter(
        issue=OuterRef("pk"), kind=ResolutionKind.NO_OBJECTION
    )
    return list(
        Issue.objects.filter(
            pk__in=issue_ids,
            state=IssueState.RESOLVED,
            asset__asset_type=AssetType.LIFT,
            asset__is_hidden=False,
        )
        .filter(Exists(live_close))
        .select_related("asset__station")
        .order_by("asset__station__display_name", "asset__short_description", "pk")
    )


def summary_text(issues: Sequence[Issue], now: datetime | None = None) -> str:
    """One message for the lift issues a sweep closed by the 72-hour rule, listing
    at most `SUMMARY_LIMIT` units."""
    now = now or timezone.now()
    count = len(issues)
    lines = [f"<b>{count} lift issue{'' if count == 1 else 's'} {QUIET_CLOSE}</b>"]
    for issue in issues[:SUMMARY_LIMIT]:
        station, unit, state, links = _describe(issue.asset, now)
        lines += [f"{station}, {unit}: {state}", links]
    if count > SUMMARY_LIMIT:
        lines.append(f"and {count - SUMMARY_LIMIT} more")
    return "\n".join(lines)


def _describe(
    asset: Asset, now: datetime, admin_path: str | None = None
) -> tuple[str, str, str, str]:
    """Escaped station and unit text, the state label and the links of one unit."""
    label = REGISTRY[asset.asset_type].label
    name = asset.short_description
    unit = f"{name} ({label})" if name and name != label else label
    base = settings.FRONTEND_BASE_URL.rstrip("/")
    links = [_link(f"{base}/station/{asset.station_id}/unit/{asset.pk}", "Unit page")]
    if settings.TELEGRAM_TLD:
        admin = admin_path or reverse("admin:operation_asset_change", args=[asset.pk])
        links.append(
            _link(f"{settings.TELEGRAM_TLD.rstrip('/')}{admin}", "Django admin")
        )
    return (
        html.escape(asset.station.display_name, quote=False),
        html.escape(unit, quote=False),
        _state(asset, now),
        " | ".join(links),
    )


def _link(url: str, text: str) -> str:
    return f'<a href="{html.escape(url)}">{text}</a>'


def _still_true(
    trigger: AlertTrigger,
    asset: Asset,
    issue_id: uuid.UUID | None,
    entry_id: str | None,
) -> bool:
    """Whether what the trigger reports still holds for this unit."""
    lift = asset.asset_type == AssetType.LIFT
    issue = Issue.objects.filter(pk=issue_id, asset_id=asset.pk)
    if trigger == AlertTrigger.NEW_LIFT_ISSUE:
        return lift and issue.filter(state__in=OPEN_ISSUE_STATES).exists()
    if trigger in CLOSE_KINDS:
        return (
            lift
            and Resolution.available_objects.filter(
                issue__in=issue.filter(state=IssueState.RESOLVED),
                kind__in=CLOSE_KINDS[trigger],
            ).exists()
        )
    if trigger == AlertTrigger.NEEDS_REVIEW:
        return issue.filter(needs_review=True).exists()
    if trigger == AlertTrigger.RIDER_ADDED_UNIT:
        return asset.source == AssetSource.RIDER and not asset.is_verified
    if trigger == AlertTrigger.NOTE_FLAGGED:  # still under To review
        return (
            board.pending_flags()
            .filter(report_id=_row_id(entry_id), report__asset_id=asset.pk)
            .exists()
        )
    if trigger == AlertTrigger.NOTE_HIDDEN:  # still hidden, and by flags
        return Report.all_objects.filter(
            pk=_row_id(entry_id),
            asset_id=asset.pk,
            note_hidden_at__isnull=False,
            note_hidden_by__isnull=True,
            reviewed_at__isnull=True,
        ).exists()
    # TEAM_MARK_CLAIM: the claim is live and the mark still stands
    return (
        asset.status == AssetStatus.UNDER_MAINTENANCE
        and entry_id is not None
        and Report.available_objects.filter(
            pk=_row_id(entry_id),
            asset_id=asset.pk,
            issue__isnull=True,
            type=ReportType.RESOLUTION,
        ).exists()
    )


def _row_id(entry_id: str | None) -> uuid.UUID | None:
    """The report row of `"r:<uuid>"`."""
    return uuid.UUID(entry_id.removeprefix("r:")) if entry_id else None


def _state(asset: Asset, now: datetime) -> str:
    """The unit's status label (product spec 9.1), the one riders see."""
    issues = board.status_issues([asset.pk], now).get(asset.pk, [])
    team = asset.status == AssetStatus.UNDER_MAINTENANCE
    code = lifecycle.unit_status(now, issues, team_marked=team)
    label = STATE_LABELS[code]
    when: str | None = None
    if code == UnitStatusCode.TEAM_MAINTENANCE and asset.status_changed_at:
        when = _day(asset.status_changed_at)
    elif code == UnitStatusCode.STATUS_UNKNOWN:
        when = _day(
            next(i.last_broken_at for i in issues if i.state in OPEN_ISSUE_STATES)
        )
    elif code == UnitStatusCode.CHECKED_WORKING:
        closed = max(i.closed_at for i in issues if i.state == IssueState.RESOLVED)
        when = f"{closed:%H:%M}"
    if when is None:
        # an undated team mark
        return label.replace(", {when}", "")
    return label.format(when=when)


def _day(value: datetime) -> str:
    """Like "1 Dec": naive Kuala Lumpur, as stored."""
    return f"{value.day} {value:%b}"
