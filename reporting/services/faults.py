"""Writes for station equipment faults (build notes 5.1, 5.2, 5.4 and 5.5).

Every change to `Issue`, `Report`, `Vote`, `Resolution` and a unit's listing goes
through here. Each public write is one sync function: one `transaction.atomic`, the
advisory locks first (user, then asset; station and class when adding a unit), then
the rules of `lifecycle.py`, the `Issue` projection, its `Resolution`, the unit's
`is_hidden` and, on commit, the moderator alerts. Call it through one
`sync_to_async`: a transaction and its locks cannot span awaits. Every change also
moves the version of the Telegram messages with buttons about the unit
(`telegram_provider/asset_alerts.py`); flags and account unlinking, which change
nothing such a message shows, do not.

Expected outcomes come back in a `FaultResult` and are never raised. Malformed input
raises `FaultInputError` (the GraphQL layer turns it into its usual error); a rider
calling a moderator write raises `PermissionError`. Times are naive Kuala Lumpur, as
the database stores them (`USE_TZ = False`); `now` defaults to the current time. A
write that dates rows reads it once its last lock is held, so the times it writes
follow the order the locks were granted (a "works" that committed while retract all
waited stays older than its hold row).

The log is append-only: rows are added or retracted (`is_removed`), never rewritten,
except that combining and merging move reports to another issue or unit, a note is
hidden, removed or marked reviewed, and deleting an account unlinks its rows. Hold
rows (`HOLD`) and automatic closes (`AUTO_RESOLVE`) are `source=SYSTEM` reports with
no reporter; Django admin rows have no reporter, `from_moderator` and `source=ADMIN`.
A deleted account's rows have no user either, and alone carry `unlinked_key`
(`unlink_account`).
"""

import hashlib
import re
import uuid
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from functools import wraps
from typing import ParamSpec, TypeVar
from zoneinfo import ZoneInfo

from cachalot.api import cachalot_disabled
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.models import Manager, Min, Model, Q
from django.utils import timezone

from operation.asset_classes import REGISTRY
from operation.enums import AssetSource, AssetStatus, AssetType, StationLevel
from operation.models import Asset, AssetMedia, OsmElement, Station, StationLine
from operation.unit_names import unit_name_for
from reporting.enums import (
    OPEN_ISSUE_STATES,
    AssetReportError,
    AssetReportOutcome,
    DismissReason,
    FlagReason,
    IssueSeverity,
    IssueState,
    ReportSource,
    ReportType,
    ResolutionKind,
)
from reporting.models import (
    Issue,
    Report,
    ReportFlag,
    ReportResolution,
    Resolution,
    Vote,
)
from reporting.services import alerts, lifecycle, notes
from reporting.services.alerts import AlertTrigger
from reporting.services.board import (
    claim_entry_id,
    load_entries,
    report_entry_id,
    vote_entry_id,
)
from reporting.services.lifecycle import Entry, EntryKind, Evaluation

ERR = AssetReportError
OUT = AssetReportOutcome

# Two-integer advisory lock classes, `pg_advisory_xact_lock(class, id)`: the
# single-key space belongs to incident/services/feed_links.py and does not overlap.
LOCK_USER = 0x4641_0001
LOCK_ASSET = 0x4641_0002
# plus the class's position in sorted(REGISTRY)
LOCK_STATION_CLASS = 0x4641_0100
_INT4 = 0x7FFF_FFFF

DAY = timedelta(days=1)
REPEAT = timedelta(hours=lifecycle.REPEAT_HOURS)
TEXT_MAX_LENGTH = 120  # Report.label_seen and location_hint
# list caps for a new unit (GraphQL caps them too)
MAX_LEVELS = len(StationLevel)
MAX_FLOOR_LABELS = 6
MAX_PLATFORMS = 8
_CLAIMS = (EntryKind.BROKEN, EntryKind.WORKING)
_KL = ZoneInfo(settings.TIME_ZONE)
_ENTRY_ID = re.compile(r"^(r):([0-9a-fA-F-]{32,36})$|^(v):([0-9]{1,18})$")


class FaultInputError(ValueError):
    """Malformed input: shown as the GraphQL layer's usual error, or in admin."""


@dataclass(frozen=True)
class Writer:
    """Who writes. A signed-in user is a rider or a moderator: the service reads the
    `ASSET_MODERATOR` clearance itself. `Writer.admin()` is Django admin, whose
    permission checks happened in admin; nothing else may write without a user."""

    user_id: int | None
    source: ReportSource

    @classmethod
    def user(cls, user_id: int, source: ReportSource = ReportSource.WEB) -> "Writer":
        if source not in (ReportSource.WEB, ReportSource.TELEGRAM):
            raise FaultInputError("A user writes from the web or Telegram.")
        return cls(user_id, source)

    @classmethod
    def admin(cls) -> "Writer":
        return cls(None, ReportSource.ADMIN)


@dataclass(frozen=True)
class NewUnit:
    """A unit a rider describes (`NewUnitInput`). Empty or None means not known."""

    station_id: int
    kind: str  # an AssetType value
    levels: Sequence[str] = ()
    floor_labels: Sequence[str] = ()
    location_hint: str = ""  # moderators only
    line_id: int | None = None
    platforms: Sequence[str] = ()
    entrance: str = ""
    going_up: bool | None = None
    inside_gates: bool | None = None
    is_different_unit: bool = False


@dataclass(frozen=True)
class FaultResult:
    """`AssetReportResult`: `outcome` when it worked, else `error`. `entry_id` is
    `"r:<uuid>"` (a report) or `"v:<id>"` (a vote), None when nothing was written.
    `issue_id` names the issue even when it is dismissed: the API answers
    `issue: null` for those."""

    outcome: AssetReportOutcome | None = None
    error: AssetReportError | None = None
    issue_id: uuid.UUID | None = None
    entry_id: str | None = None
    asset_id: int | None = None
    joined_existing: bool = False
    similar_asset_ids: tuple[int, ...] = ()


@dataclass
class RetractAllResult:
    """What "retract all and block" did (or, with `dry_run`, would do)."""

    reports: int = 0
    votes: int = 0
    # closed issues that are open again
    reopened: list[uuid.UUID] = field(default_factory=list)
    # issues with no "broken" left
    withdrawn: list[uuid.UUID] = field(default_factory=list)
    # (emptied issue, the issue it was combined into)
    combined: list[tuple[uuid.UUID, uuid.UUID]] = field(default_factory=list)
    # with `expected`: the result was not the one shown, so nothing was kept
    changed: bool = False

    def digest(self) -> str:
        """What a confirmation page shows, whatever order the rows came in; the
        POST passes it back as `retract_all_by_user(expected=...)`."""
        shown = (
            self.reports,
            self.votes,
            sorted(map(str, self.reopened)),
            sorted(map(str, self.withdrawn)),
            sorted((str(a), str(b)) for a, b in self.combined),
        )
        return hashlib.sha256(repr(shown).encode()).hexdigest()


@dataclass
class _Who:
    user_id: int | None
    source: str
    moderator: bool
    first_seen: datetime | None
    flag_on: bool

    @property
    def rider(self) -> bool:
        return not self.moderator


def _changed(**kw: object) -> FaultResult:
    return FaultResult(error=ERR.CHANGED, **kw)  # type: ignore[arg-type]


P = ParamSpec("P")
R = TypeVar("R")


def _fresh_reads(func: Callable[P, R]) -> Callable[P, R]:
    """Run a write with cachalot off. Cachalot clears its shared cache only after a
    commit, so a writer that has just taken a lock could otherwise read rows from
    before the previous holder's commit. (`cachalot_disabled` restores its switch
    only on a normal exit, so exceptions leave the block first.)"""

    @wraps(func)
    def inner(*args: P.args, **kwargs: P.kwargs) -> R:
        failure: BaseException | None = None
        with cachalot_disabled():
            try:
                return func(*args, **kwargs)
            except BaseException as exc:  # noqa: BLE001 - re-raised below
                failure = exc
        raise failure

    return inner


# for a caller outside this module that reads under `lock_unit`
fresh_reads = _fresh_reads


# -- small helpers -----------------------------------------------------------------


def _now(now: datetime | None) -> datetime:
    return timezone.now() if now is None else _naive_kl(now)


def _naive_kl(value: datetime) -> datetime:
    """Naive Kuala Lumpur time, the frame the database reads back."""
    return timezone.make_naive(value, _KL) if timezone.is_aware(value) else value


def _ms(value: datetime) -> datetime:
    """Browsers send milliseconds: compare at that precision."""
    return value.replace(microsecond=value.microsecond // 1000 * 1000)


def _lock(kind: int, key: int) -> None:
    """A transaction-scoped advisory lock. IDs are bigint: folded into int4, a
    collision only makes two unrelated writes wait for each other."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(%s::int4, %s::int4)", [kind, key & _INT4]
        )


def _lock_station_class(station_id: int, kind: str) -> None:
    _lock(LOCK_STATION_CLASS + sorted(REGISTRY).index(kind), station_id)


# for a caller outside this module that adds a unit to a station
lock_station_class = _lock_station_class


def lock_unit(user_id: int | None, asset_id: int) -> None:
    """The locks of a write on a unit, in order (the user's, then the unit's), for a
    caller that reads and writes under them in its own transaction. The services take
    them again, which a transaction may."""
    if user_id is not None:
        _lock(LOCK_USER, user_id)
    _lock(LOCK_ASSET, asset_id)


def _text(value: str, name: str) -> str:
    value = (value or "").strip()
    if len(value) > TEXT_MAX_LENGTH:
        raise FaultInputError(f"{name} is longer than {TEXT_MAX_LENGTH} characters.")
    return value


def _on_commit(
    trigger: AlertTrigger,
    asset_id: int,
    issue_id: uuid.UUID | None = None,
    entry_id: str | None = None,
) -> None:
    # Looked up when it runs, so tests can replace it; robust: a failure is logged
    # and never undoes the committed write.
    def send() -> None:
        alerts.queue_alert(
            trigger, asset_id=asset_id, issue_id=issue_id, entry_id=entry_id
        )

    transaction.on_commit(send, robust=True)


def _alerts_changed(asset_id: int, *issue_ids: uuid.UUID | None) -> None:
    """The unit or one of its issues changed: the Telegram messages with buttons about
    it are out of date. Their version goes up in this transaction, so a tap on one is
    refused, and each is redrawn after the commit."""
    from telegram_provider import asset_alerts  # no module-level cross-app import

    asset_alerts.bump(asset_id, [pk for pk in issue_ids if pk is not None])


def assets_enabled() -> bool:
    """The `ASSET_FAULTS` flag. A missing row means off."""
    from common.enums import FeatureFlagType  # no module-level reporting -> common
    from common.models import FeatureFlag

    return FeatureFlag.objects.filter(
        name=FeatureFlagType.ASSET_FAULTS, enabled=True
    ).exists()


def notes_enabled() -> bool:
    """The `ASSET_NOTES` flag. A missing row means off."""
    from common.enums import FeatureFlagType
    from common.models import FeatureFlag

    return FeatureFlag.objects.filter(
        name=FeatureFlagType.ASSET_NOTES, enabled=True
    ).exists()


def _note_held(user_id: int, now: datetime) -> bool:
    """Whether one of the account's notes was hidden in the last `NOTE_HOLD_HOURS` and
    not kept since, undone and removed ones included: else an undo and a resend would
    put a hidden note back."""
    since = now - timedelta(hours=lifecycle.NOTE_HOLD_HOURS)
    return Report.all_objects.filter(
        reporter_id=user_id, note_hidden_at__gt=since
    ).exists()


def _note_error(
    user_id: int | None, note: str, now: datetime
) -> AssetReportError | None:
    """Why this note cannot be stored; None when it can, or there is none. Stored only
    while `ASSET_NOTES` is on (`NOTE_REJECTED`), while no note of the writer's is held
    for a moderator (`NOTE_HELD`), and if it passes the filter (`NOTE_REJECTED`)."""
    if not note:
        return None
    if not notes_enabled():
        return ERR.NOTE_REJECTED
    if user_id is not None and _note_held(user_id, now):
        return ERR.NOTE_HELD
    return None if notes.is_acceptable(note) else ERR.NOTE_REJECTED


def is_moderator(user_id: int) -> bool:
    """Whether the user holds the `ASSET_MODERATOR` clearance."""
    from common.enums import ClearanceType
    from common.models import UserClearance

    return UserClearance.objects.filter(
        user_id=user_id, clearance__name=ClearanceType.ASSET_MODERATOR
    ).exists()


def parse_entry_id(entry_id: str) -> tuple[str, str]:
    """("r", report UUID) or ("v", vote ID); FaultInputError otherwise."""
    match = _ENTRY_ID.match(entry_id or "")
    if match is None:
        raise FaultInputError("Unknown entry.")
    kind, pk = (match.group(1), match.group(2)) if match.group(1) else match.group(3, 4)
    if kind == "r":
        try:
            uuid.UUID(pk)
        except ValueError:
            raise FaultInputError("Unknown entry.") from None
    return kind, pk


# -- who writes ----------------------------------------------------------------------


def _start(writer: Writer, *, paused_ok: bool = False) -> "_Who | FaultResult":
    """Steps 1 and 2 of a write: lock the user, then check the block and the flag.
    The flag stops riders only, and not with `paused_ok` (a flag on a note); a
    blocked account stops whoever it is."""
    flag_on = assets_enabled()
    if writer.user_id is None:
        if writer.source != ReportSource.ADMIN:
            raise FaultInputError("Only Django admin writes without a user.")
        return _Who(None, ReportSource.ADMIN, True, None, flag_on)
    from common.models import User

    _lock(LOCK_USER, writer.user_id)
    user = (
        User.objects.filter(pk=writer.user_id).values("created", "is_blocked").first()
    )
    if user is None:
        raise FaultInputError("Unknown user.")
    moderator = is_moderator(writer.user_id)
    if user["is_blocked"]:
        return FaultResult(error=ERR.BLOCKED)
    if not flag_on and not moderator and not paused_ok:
        return FaultResult(error=ERR.DISABLED)
    return _Who(writer.user_id, writer.source, moderator, user["created"], flag_on)


def _start_moderator(writer: Writer) -> "_Who | FaultResult":
    who = _start(writer)
    if isinstance(who, _Who) and not who.moderator:
        raise PermissionError("Moderators only.")
    return who


def _replay(
    who: _Who, client_key: uuid.UUID | None, note_on: str | None = None
) -> FaultResult | None:
    """Step 3: a key this user already used, in either table and retracted or not,
    answers with the earlier result and writes nothing. It answers only its own kind
    of send, else the new one would look saved: `note_on` is the claim `add_note`
    writes on, which only that claim's note answers; a claim's send (None) is never
    answered by a note. Anything else is a `FaultInputError`."""
    if who.user_id is None or client_key is None:
        return None
    used = FaultInputError("This clientKey was used for another send.")
    report = Report.all_objects.filter(
        reporter_id=who.user_id, client_key=client_key
    ).first()
    if report is not None:
        written_on = None
        if report.type == ReportType.NOTE:
            written_on = claim_entry_id(
                report.pk, report.note_for_report_id, report.note_for_vote_id
            )
        if written_on != note_on:
            raise used
        if report.issue_id is None:
            outcome = OUT.SENT_TO_MODERATORS
        elif report.type == ReportType.RESOLUTION and report.from_new_account:
            outcome = OUT.RECORDED_NOT_COUNTED
        else:
            outcome = OUT.RECORDED
        return FaultResult(
            outcome=outcome,
            issue_id=report.issue_id,
            entry_id=report_entry_id(report.pk),
            asset_id=report.asset_id,
            joined_existing=report.issue_id is not None and not report.opened_issue,
        )
    vote = (
        Vote.all_objects.select_related("report")
        .filter(user_id=who.user_id, client_key=client_key)
        .first()
    )
    if vote is None:
        return None
    if note_on is not None:
        raise used
    not_counted = not vote.is_upvote and vote.from_new_account
    return FaultResult(
        outcome=OUT.RECORDED_NOT_COUNTED if not_counted else OUT.RECORDED,
        issue_id=vote.report.issue_id,
        entry_id=vote_entry_id(vote.pk),
        asset_id=vote.report.asset_id,
        joined_existing=True,
    )


def _limit_reached(who: _Who, opening: bool, now: datetime) -> bool:
    """Step 5: per rider per 24 hours, 5 new issues and 60 reports and votes, from
    both tables with undone rows included. Moderators are exempt."""
    if who.moderator:
        return False
    since = now - DAY
    reports = Report.all_objects.filter(reporter_id=who.user_id, occurred_at__gt=since)
    if opening and (
        reports.filter(opened_issue=True).count() >= lifecycle.NEW_ISSUES_PER_DAY
    ):
        return True
    votes = Vote.all_objects.filter(user_id=who.user_id, occurred_at__gt=since)
    return reports.count() + votes.count() >= lifecycle.ENTRIES_PER_DAY


def _problem_code(asset_type: str, problem: str, opening: bool) -> str | None:
    """Step 7: the problem a claim names. None means PROBLEM_REQUIRED. A lift has
    one problem: its opening report stores it, its votes store none."""
    codes = [p.code for p in REGISTRY[asset_type].problems if p.blocks]
    if problem and problem not in codes:
        raise FaultInputError("Unknown problem for this kind of unit.")
    if len(codes) == 1:
        return codes[0] if opening else ""
    if opening and not problem:
        return None
    return problem


# -- the issue projection ----------------------------------------------------------


def _open_issue(asset_id: int) -> Issue | None:
    return Issue.objects.filter(
        asset_id=asset_id,
        severity=IssueSeverity.BLOCKS_USE,
        state__in=OPEN_ISSUE_STATES,
    ).first()


def _previous_closed_at(issue: Issue, opened_at: datetime) -> datetime | None:
    """When the unit's previous resolved issue closed (for `needs_review`)."""
    return (
        Issue.objects.filter(
            asset_id=issue.asset_id,
            severity=IssueSeverity.BLOCKS_USE,
            state=IssueState.RESOLVED,
            closed_at__lte=opened_at,
        )
        .exclude(pk=issue.pk)
        .order_by("-closed_at")
        .values_list("closed_at", flat=True)
        .first()
    )


def _project(issue: Issue, entries: list[Entry], ev: Evaluation, now: datetime) -> bool:
    """Write the evaluation into `issue` (unsaved) and sync its `Resolution`; True
    when `needs_review` turned on. With no "broken" left the issue is withdrawn:
    dismissed at `now`, keeping its stored times (a dismissed issue stays as it is)."""
    if ev.opened_at is None:
        if issue.state != IssueState.DISMISSED:
            issue.state = IssueState.DISMISSED
            issue.closed_at = now
            issue.rider_count = 0
            issue.needs_review = False
            _sync_resolution(issue, ResolutionKind.WITHDRAWN, ())
        return False
    before = issue.needs_review
    issue.state = IssueState(ev.state)
    issue.problem = ev.problem
    issue.rider_count = ev.rider_count
    issue.opened_at = ev.opened_at
    issue.last_broken_at = ev.last_broken_at or issue.last_broken_at
    issue.last_entry_at = ev.last_entry_at or issue.last_entry_at
    issue.confirmed_at = ev.confirmed_at
    issue.first_working_at = ev.first_working_at
    issue.closed_at = ev.closed_at
    issue.needs_review = _needs_review(issue, entries)
    closed = issue.state in (IssueState.RESOLVED, IssueState.DISMISSED)
    kind = ResolutionKind(ev.resolution) if closed and ev.resolution else None
    _sync_resolution(issue, kind, ev.resolves)
    return issue.needs_review and not before


def _needs_review(issue: Issue, entries: list[Entry]) -> bool:
    """Rule 14 for a projected issue; reads the unit's previous resolved issue as
    stored, so that one must be saved first."""
    if issue.state == IssueState.DISMISSED or issue.opened_at is None:
        return False
    previous = _previous_closed_at(issue, issue.opened_at)
    return lifecycle.needs_review(entries, issue.reviewed_at, previous)


def _sync_resolution(
    issue: Issue, kind: ResolutionKind | None, resolves: Sequence[str]
) -> None:
    """One live `Resolution` per closed issue, linking the live "broken" reports it
    resolves; soft-deleted when the issue reopens or closes another way."""
    live = Resolution.available_objects.filter(issue=issue).first()
    report_ids = {uuid.UUID(e[2:]) for e in resolves if e.startswith("r:")}
    if live is not None:
        linked = set(
            ReportResolution.objects.filter(resolution=live).values_list(
                "report_id", flat=True
            )
        )
        if live.kind == kind and linked == report_ids:
            return
        Resolution.available_objects.filter(pk=live.pk).update(is_removed=True)
    if kind is None:
        return
    resolution = Resolution.objects.create(issue=issue, kind=kind)
    ReportResolution.objects.bulk_create(
        ReportResolution(resolution=resolution, report_id=pk) for pk in report_ids
    )


def _recompute(issue: Issue, now: datetime) -> tuple[Evaluation, bool]:
    """Re-read `issue`'s live entries and store what they decide. Returns the
    evaluation and whether `needs_review` turned on."""
    entries = load_entries([issue.pk])[issue.pk]
    ev = lifecycle.evaluate(entries)
    flagged = _project(issue, entries, ev, now)
    issue.save()
    return ev, flagged


def _system_row(issue: Issue, kind: ReportType, at: datetime) -> Report:
    return Report.objects.create(
        type=kind,
        issue=issue,
        asset_id=issue.asset_id,
        reporter=None,
        source=ReportSource.SYSTEM,
        occurred_at=at,
    )


def _apply_due_close(
    asset_id: int, flag_on: bool, now: datetime, *, alert: bool = False
) -> uuid.UUID | None:
    """Step 4 (and the sweep): close the unit's open issue if its 72-hour close is
    due, dated when it fell due; returns its ID. Closes nothing while the flag is
    off. The asset lock must be held; the issue is re-read and re-evaluated here.
    `alert`: a rider's write tells the moderators (the task keeps lifts only)."""
    issue = _open_issue(asset_id) if flag_on else None
    if issue is None:
        return None
    ev = lifecycle.evaluate(load_entries([issue.pk])[issue.pk])
    due = lifecycle.auto_close_due(ev)
    if due is None or due > now:
        return None
    _system_row(issue, ReportType.AUTO_RESOLVE, due)
    _recompute(issue, now)
    _alerts_changed(asset_id, issue.pk)
    if alert:
        _on_commit(AlertTrigger.LIFT_CLOSED_NO_OBJECTION, asset_id, issue.pk)
    return issue.pk


@_fresh_reads
def close_if_due(asset_id: int) -> None:
    """Apply a due 72-hour close now, as any write on the unit would. The caller holds
    the unit's lock."""
    _apply_due_close(asset_id, assets_enabled(), _now(None), alert=True)


def _refresh_hidden(asset_id: int) -> None:
    """Hide an unverified rider unit with no issue other than dismissed ones and no
    team mark; show a hidden unit once an issue is open on it. So a unit a moderator
    hid (`set_unit_hidden`: closed issues, or an imported unit) stays hidden through
    later writes. `.update()`: no history row per rider write."""
    unit = (
        Asset.objects.filter(pk=asset_id)
        .values("source", "is_verified", "status", "is_hidden")
        .first()
    )
    if unit is None:
        return
    issues = Issue.objects.filter(asset_id=asset_id)
    if unit["is_hidden"]:
        hide = not issues.filter(state__in=OPEN_ISSUE_STATES).exists()
    else:
        hide = (
            unit["source"] == AssetSource.RIDER
            and not unit["is_verified"]
            and unit["status"] != AssetStatus.UNDER_MAINTENANCE
            and not issues.exclude(state=IssueState.DISMISSED).exists()
        )
    if hide != unit["is_hidden"]:
        Asset.objects.filter(pk=asset_id).update(is_hidden=hide)


def _retract_auto_closes(issue_ids: Iterable[uuid.UUID]) -> None:
    Report.available_objects.filter(
        issue_id__in=list(issue_ids), type=ReportType.AUTO_RESOLVE
    ).update(is_removed=True)


@dataclass
class _Settled:
    # every re-evaluated issue's state after the settle
    states: dict[uuid.UUID, str]
    # (emptied issue, the issue it was combined into)
    combined: list[tuple[uuid.UUID, uuid.UUID]]
    # issues whose `needs_review` turned on
    flagged: list[uuid.UUID]


def _settle(
    asset_id: int,
    touched: set[uuid.UUID],
    were_open: set[uuid.UUID],
    *,
    combine: bool,
    flag_on: bool,
    now: datetime,
) -> _Settled | None:
    """After an undo, a removal or a merge (build notes 5.2): re-evaluate the unit's
    touched and open issues; hold open any issue that was open before and would now
    be closed or overdue; combine two open issues into the older one (or, when
    `combine` is False, return None and let the caller roll back); hold again; save;
    then apply a due automatic close. The asset lock must be held. Issues opened
    after a touched one are re-projected too: their `needs_review` reads when the
    previous issue closed."""
    since = Issue.objects.filter(pk__in=touched).aggregate(at=Min("opened_at"))["at"]
    later = Q(opened_at__gte=since) if since is not None else Q(pk__in=())
    issues = list(
        Issue.objects.filter(asset_id=asset_id).filter(
            Q(pk__in=touched | were_open) | Q(state__in=OPEN_ISSUE_STATES) | later
        )
    )
    logs = load_entries(i.pk for i in issues)
    evs = {pk: lifecycle.evaluate(log) for pk, log in logs.items()}
    were_open = set(were_open)

    def hold(issue: Issue) -> None:
        if issue.pk in were_open and lifecycle.needs_hold(evs[issue.pk], now):
            _system_row(issue, ReportType.HOLD, now)
            logs[issue.pk] = load_entries([issue.pk])[issue.pk]
            evs[issue.pk] = lifecycle.evaluate(logs[issue.pk])

    for issue in issues:
        hold(issue)
    opens = sorted((i for i in issues if evs[i.pk].is_open), key=lambda i: i.created)
    combined: list[tuple[uuid.UUID, uuid.UUID]] = []
    if len(opens) > 1:
        if not combine:
            return None
        keep = opens[0]
        for other in opens[1:]:
            _dismiss_as_duplicate(other, now)
            # retracted reports too: the votes on them follow
            Report.all_objects.filter(issue=other).update(issue=keep)
            combined.append((other.pk, keep.pk))
            issues.remove(other)
        _retract_auto_closes([keep.pk])
        logs[keep.pk] = load_entries([keep.pk])[keep.pk]
        evs[keep.pk] = lifecycle.evaluate(logs[keep.pk])
        were_open.add(keep.pk)
        hold(keep)
    reviewed_before = {i.pk: i.needs_review for i in issues}
    # Closed ones first: the one-open-issue index is checked row by row.
    for issue in sorted(issues, key=lambda i: evs[i.pk].is_open):
        _project(issue, logs[issue.pk], evs[issue.pk], now)
        issue.save()
    _apply_due_close(asset_id, flag_on, now)
    # `needs_review` reads the previous issue's close: settle it once all are saved.
    flagged = []
    stored = list(Issue.objects.filter(pk__in=[i.pk for i in issues]))
    logs = load_entries(i.pk for i in stored)
    for issue in stored:
        review = _needs_review(issue, logs[issue.pk])
        if review != issue.needs_review:
            Issue.objects.filter(pk=issue.pk).update(needs_review=review)
        if review and not reviewed_before[issue.pk]:
            flagged.append(issue.pk)
    states = {issue.pk: issue.state for issue in stored}
    return _Settled(states, combined, flagged)


def _dismiss_as_duplicate(issue: Issue, now: datetime) -> None:
    """An issue emptied into another: saved as dismissed (duplicate) before its
    reports move, because the one-open-issue index is checked at once."""
    issue.state = IssueState.DISMISSED
    issue.closed_at = now
    issue.rider_count = 0
    issue.needs_review = False
    issue.save()
    _sync_resolution(issue, ResolutionKind.DUPLICATE, ())


# -- rider and moderator claims ------------------------------------------------------


def _new_entry(
    who: _Who,
    kind: EntryKind,
    entries: Sequence[Entry],
    now: datetime,
    *,
    problem: str = "",
    dispute: bool = False,
) -> Entry:
    """The claim about to be written, with the facts it will store. A rider's
    `from_new_account`: first seen less than a day ago, on an issue somebody else
    also reported broken."""
    others = any(
        e.kind is EntryKind.BROKEN and e.user_id != who.user_id for e in entries
    )
    new = (
        who.rider
        and who.first_seen is not None
        and lifecycle.is_new_account(who.first_seen, now)
        and others
    )
    return Entry(
        id="new",
        at=now,
        created=now,
        kind=kind,
        user_id=who.user_id,
        from_moderator=who.moderator,
        from_new_account=bool(new),
        is_dispute=dispute,
        problem=problem,
    )


def would_be_repeat(
    user_id: int,
    *,
    first_seen: datetime,
    moderator: bool,
    kind: EntryKind,
    entries: Sequence[Entry],
    now: datetime,
) -> bool:
    """Whether a claim (`BROKEN` or `WORKING`, naming no problem) this user sent now
    on the open issue whose live entries are `entries` would be ignored as a repeat
    (`ALREADY_SENT`). Read-only, for the API's `viewerCanSay…`: the same facts the
    write stores, so the two never disagree. `first_seen` is `User.created`."""
    who = _Who(user_id, ReportSource.WEB, moderator, first_seen, True)
    return lifecycle.is_repeat(entries, _new_entry(who, kind, entries, now))


def _write_claim(
    who: _Who,
    issue: Issue,
    entry: Entry,
    client_key: uuid.UUID | None,
    *,
    opened: bool = False,
    label_seen: str = "",
    location_hint: str = "",
    note: str = "",
) -> str:
    """Step 8: a `Vote` for a claim on an open issue with nothing typed; a `Report`
    when it opens the issue, carries typed text (a note too), or has no user (Django
    admin). Returns the entry ID."""
    facts = dict(
        problem=entry.problem,
        from_moderator=entry.from_moderator,
        from_new_account=entry.from_new_account,
        is_dispute=entry.is_dispute,
        client_key=client_key,
        occurred_at=entry.at,
    )
    broken = entry.kind is EntryKind.BROKEN
    if who.user_id is not None and not (opened or label_seen or location_hint or note):
        # A new vote points at the issue's oldest "broken" report, removed or not.
        oldest = (
            Report.all_objects.filter(issue=issue, type=ReportType.FUNCTIONAL_BREAKDOWN)
            .order_by("occurred_at", "created", "id")
            .first()
        )
        if oldest is None:
            raise RuntimeError(f"issue {issue.pk} has no broken report")
        vote = Vote.objects.create(
            report=oldest, user_id=who.user_id, is_upvote=broken, source=who.source,
            **facts,
        )  # fmt: skip
        return vote_entry_id(vote.pk)
    report = Report.objects.create(
        type=ReportType.FUNCTIONAL_BREAKDOWN if broken else ReportType.RESOLUTION,
        issue=issue,
        asset_id=issue.asset_id,
        reporter_id=who.user_id,
        source=who.source,
        opened_issue=opened,
        label_seen=label_seen,
        location_hint=location_hint,
        description=note,
        **facts,
    )
    return report_entry_id(report.pk)


def _report_broken(
    who: _Who,
    asset: Asset,
    *,
    client_key: uuid.UUID | None,
    issue_id: uuid.UUID | None,
    problem: str,
    label_seen: str,
    location_hint: str,
    note: str,
    now: datetime,
) -> FaultResult:
    """Steps 4 to 11 of a "broken" on a unit whose lock is held."""
    _apply_due_close(asset.pk, who.flag_on, now, alert=True)
    if (
        issue_id is not None
        and not Issue.objects.filter(pk=issue_id, asset_id=asset.pk).exists()
    ):
        return _changed(asset_id=asset.pk)
    issue = _open_issue(asset.pk)
    opening = issue is None
    if _limit_reached(who, opening, now):
        return FaultResult(error=ERR.LIMIT_REACHED, asset_id=asset.pk)
    code = _problem_code(asset.asset_type, problem, opening)
    if code is None:
        return FaultResult(error=ERR.PROBLEM_REQUIRED, asset_id=asset.pk)
    if issue is None:
        issue = Issue(
            asset=asset,
            severity=IssueSeverity.BLOCKS_USE,
            problem=code,
            state=IssueState.REPORTED,
            opened_at=now,
            last_broken_at=now,
            last_entry_at=now,
        )
        try:
            with transaction.atomic():
                issue.save()
        except IntegrityError:
            # another write opened one without the asset lock
            return _changed(asset_id=asset.pk)
        entries: list[Entry] = []
    else:
        entries = load_entries([issue.pk])[issue.pk]
    dispute = (
        not opening and lifecycle.evaluate(entries).state == IssueState.FIX_REPORTED
    )
    new = _new_entry(who, EntryKind.BROKEN, entries, now, problem=code, dispute=dispute)
    if not opening and lifecycle.is_repeat(entries, new):
        return FaultResult(
            outcome=OUT.ALREADY_SENT,
            issue_id=issue.pk,
            asset_id=asset.pk,
            joined_existing=True,
        )
    entry_id = _write_claim(
        who,
        issue,
        new,
        client_key,
        opened=opening,
        label_seen=label_seen,
        location_hint=location_hint,
        note=note,
    )
    _, flagged = _recompute(issue, now)
    _refresh_hidden(asset.pk)
    _alerts_changed(asset.pk, issue.pk)
    if opening and asset.asset_type == AssetType.LIFT:
        _on_commit(AlertTrigger.NEW_LIFT_ISSUE, asset.pk, issue.pk)
    if flagged:
        _on_commit(AlertTrigger.NEEDS_REVIEW, asset.pk, issue.pk)
    return FaultResult(
        outcome=OUT.RECORDED,
        issue_id=issue.pk,
        entry_id=entry_id,
        asset_id=asset.pk,
        joined_existing=not opening,
    )


def _visible_unit(asset_id: int) -> Asset | None:
    """Lock and read a unit riders may report; None if deleted or hidden."""
    _lock(LOCK_ASSET, asset_id)
    return Asset.objects.filter(pk=asset_id, is_hidden=False).first()


@_fresh_reads
def report_problem(
    writer: Writer,
    *,
    client_key: uuid.UUID | None,
    asset_id: int | None = None,
    new_unit: NewUnit | None = None,
    issue_id: uuid.UUID | None = None,
    problem: str = "",
    label_seen: str = "",
    note: str = "",
    now: datetime | None = None,
) -> FaultResult:
    """A "broken" claim (`reportAssetProblem`): opens an issue, or joins the open one
    as a confirmation (rule 1). Exactly one of `asset_id` and `new_unit`; with
    `new_unit` the unit is found or added first (`SIMILAR_UNIT` while listed units
    may be the same one and `is_different_unit` is false). `problem` is required to
    open an issue on a class with several. A `note` is public; when it cannot be
    stored (`_note_error`: `NOTE_REJECTED` or `NOTE_HELD`) nothing is written.
    """
    if (asset_id is None) == (new_unit is None):
        raise FaultInputError("Send exactly one of assetId and newUnit.")
    label_seen = _text(label_seen, "labelSeen")
    note = notes.tidy(note)
    unit = _clean_new_unit(new_unit) if new_unit is not None else None
    with transaction.atomic():
        who = _start(writer)
        if isinstance(who, FaultResult):
            return who
        if (earlier := _replay(who, client_key)) is not None:
            return earlier
        if error := _note_error(who.user_id, note, _now(now)):
            return FaultResult(error=error)
        if unit is not None:
            return _report_new_unit(
                who, unit, client_key, problem, label_seen, note, now
            )
        asset = _visible_unit(asset_id)  # type: ignore[arg-type]
        if asset is None:
            return FaultResult(error=ERR.UNIT_GONE)
        return _report_broken(
            who,
            asset,
            client_key=client_key,
            issue_id=issue_id,
            problem=problem,
            label_seen=label_seen,
            location_hint="",
            note=note,
            now=_now(now),
        )


@_fresh_reads
def report_working(
    writer: Writer,
    *,
    asset_id: int,
    client_key: uuid.UUID | None,
    issue_id: uuid.UUID | None = None,
    seen_last_broken_at: datetime | None = None,
    note: str = "",
    now: datetime | None = None,
) -> FaultResult:
    """An "It works now" claim (`reportAssetWorking`). On the open issue it may close
    it (product spec 8.1); a moderator's closes it at once, if `seen_last_broken_at`
    still matches (else `CHANGED`). With nothing open, a team-marked unit takes it as
    a team claim for the moderators; any other unit answers `CHANGED`. A `note` is
    refused as on a "broken"; a team claim's is read by moderators only, so one sent
    without `issue_id` while an issue is open answers `CHANGED`."""
    note = notes.tidy(note)
    with transaction.atomic():
        who = _start(writer)
        if isinstance(who, FaultResult):
            return who
        if (earlier := _replay(who, client_key)) is not None:
            return earlier
        if error := _note_error(who.user_id, note, _now(now)):
            return FaultResult(error=error)
        asset = _visible_unit(asset_id)
        if asset is None:
            return FaultResult(error=ERR.UNIT_GONE)
        now = _now(now)
        _apply_due_close(asset.pk, who.flag_on, now, alert=True)
        issue = _open_issue(asset.pk)
        if issue_id is not None and (issue is None or issue.pk != issue_id):
            return _changed(asset_id=asset.pk)
        if issue is None:
            if asset.status != AssetStatus.UNDER_MAINTENANCE:
                return _changed(asset_id=asset.pk)
            return _team_claim(who, asset, client_key, note, now)
        # A screen with nothing open says only moderators read the note; on an
        # issue opened since, it would be public.
        if note and issue_id is None:
            return _changed(asset_id=asset.pk, issue_id=issue.pk)
        if _limit_reached(who, False, now):
            return FaultResult(error=ERR.LIMIT_REACHED, asset_id=asset.pk)
        if who.moderator and seen_last_broken_at is None:
            return _changed(asset_id=asset.pk, issue_id=issue.pk)
        if seen_last_broken_at is not None and _ms(issue.last_broken_at) > _ms(
            _naive_kl(seen_last_broken_at)
        ):
            return _changed(asset_id=asset.pk, issue_id=issue.pk)
        entries = load_entries([issue.pk])[issue.pk]
        new = _new_entry(who, EntryKind.WORKING, entries, now)
        if lifecycle.is_repeat(entries, new):
            return FaultResult(
                outcome=OUT.ALREADY_SENT,
                issue_id=issue.pk,
                asset_id=asset.pk,
                joined_existing=True,
            )
        entry_id = _write_claim(who, issue, new, client_key, note=note)
        ev, flagged = _recompute(issue, now)
        _alerts_changed(asset.pk, issue.pk)
        riders_closed = ev.resolution in (
            ResolutionKind.REPORTER,
            ResolutionKind.RIDERS,
        )
        if riders_closed and asset.asset_type == AssetType.LIFT:
            _on_commit(AlertTrigger.LIFT_CLOSED_BY_RIDERS, asset.pk, issue.pk)
        if flagged:
            _on_commit(AlertTrigger.NEEDS_REVIEW, asset.pk, issue.pk)
        outcome = OUT.RECORDED_NOT_COUNTED if new.from_new_account else OUT.RECORDED
        return FaultResult(
            outcome=outcome,
            issue_id=issue.pk,
            entry_id=entry_id,
            asset_id=asset.pk,
            joined_existing=True,
        )


def _team_claim(
    who: _Who,
    asset: Asset,
    client_key: uuid.UUID | None,
    note: str,
    now: datetime,
) -> FaultResult:
    """ "Works" on a team-marked unit with nothing open: a `RESOLUTION` report with no
    issue for the moderators, once per rider per unit per 12 hours, undone claims
    included (an undo does not buy another claim and alert). The mark stays."""
    if _limit_reached(who, False, now):
        return FaultResult(error=ERR.LIMIT_REACHED, asset_id=asset.pk)
    recent = Report.all_objects.filter(
        reporter_id=who.user_id,
        asset_id=asset.pk,
        issue__isnull=True,
        type=ReportType.RESOLUTION,
        occurred_at__gt=now - REPEAT,
    )
    if who.rider and recent.exists():
        return FaultResult(outcome=OUT.ALREADY_SENT, asset_id=asset.pk)
    claim = Report.objects.create(
        type=ReportType.RESOLUTION,
        asset_id=asset.pk,
        reporter_id=who.user_id,
        source=who.source,
        from_moderator=who.moderator,
        client_key=client_key,
        description=note,
        occurred_at=now,
    )
    entry_id = report_entry_id(claim.pk)
    _alerts_changed(asset.pk)
    _on_commit(AlertTrigger.TEAM_MARK_CLAIM, asset.pk, entry_id=entry_id)
    return FaultResult(
        outcome=OUT.SENT_TO_MODERATORS, entry_id=entry_id, asset_id=asset.pk
    )


# -- undo, retract all, merge (build notes 5.2) --------------------------------------


@_fresh_reads
def retract(
    writer: Writer, entry_id: str, *, now: datetime | None = None
) -> FaultResult:
    """Undo (`retractAssetEntry`): the caller's own entry, at most 15 minutes old.
    Retracts it, any note added to it and its issue's automatic closes, holds open an
    issue that was open and would now close, then applies a due close.
    `UNDO_REFUSED` if the unit would have two open issues. A note added later is
    undone alone, with nothing recomputed. A dismissal is undone by the moderator who
    made it, while still a moderator. "Not found" and "not yours" answer alike
    (`CHANGED`), and so does an entry a merge or a combine moved while this waited
    for the unit's lock; an entry already undone answers as the first undo did."""
    kind, pk = parse_entry_id(entry_id)
    if writer.user_id is None:
        raise FaultInputError("Only a signed-in user undoes their own entry.")
    with transaction.atomic():
        who = _start(writer)
        if isinstance(who, FaultResult):
            return who
        row = _entry_place(kind, pk, writer.user_id)
        if row is None:
            return _changed()
        asset_id, issue_id = row
        _lock(LOCK_ASSET, asset_id)
        if _entry_place(kind, pk, writer.user_id) != row:
            return _changed()
        now = _now(now)
        model = Report if kind == "r" else Vote
        entry = model.all_objects.get(pk=pk)
        result = FaultResult(
            outcome=OUT.RECORDED,
            issue_id=issue_id,
            entry_id=entry_id,
            asset_id=asset_id,
        )
        if entry.is_removed:
            return result
        if not lifecycle.can_undo(entry.occurred_at, now):
            return FaultResult(
                error=ERR.UNDO_EXPIRED, issue_id=issue_id, asset_id=asset_id
            )
        row_type = entry.type if kind == "r" else None
        if row_type == ReportType.DISMISS and not who.moderator:
            return _changed()
        if row_type == ReportType.NOTE or issue_id is None:  # or a team claim
            model.all_objects.filter(pk=pk).update(is_removed=True)
            _retract_note_of(kind, pk)
            _alerts_changed(asset_id, issue_id)
            return result
        _apply_due_close(asset_id, who.flag_on, now, alert=True)
        open_issue = _open_issue(asset_id)
        were_open = {open_issue.pk} if open_issue else set()
        if row_type == ReportType.DISMISS:
            were_open.add(issue_id)  # it was open when dismissed: it stays open
        point = transaction.savepoint()
        model.all_objects.filter(pk=pk).update(is_removed=True)
        _retract_note_of(kind, pk)
        _retract_auto_closes([issue_id])
        settled = _settle(
            asset_id, {issue_id}, were_open, combine=False, flag_on=who.flag_on, now=now
        )
        if settled is None:
            transaction.savepoint_rollback(point)
            return FaultResult(
                error=ERR.UNDO_REFUSED, issue_id=issue_id, asset_id=asset_id
            )
        transaction.savepoint_commit(point)
        _refresh_hidden(asset_id)
        _alerts_changed(asset_id, issue_id, *settled.states)
        for flagged in settled.flagged:
            _on_commit(AlertTrigger.NEEDS_REVIEW, asset_id, flagged)
        return result


def _retract_note_of(kind: str, pk: str) -> None:
    """An undone claim takes the note added to it with it."""
    link = "note_for_report_id" if kind == "r" else "note_for_vote_id"
    Report.available_objects.filter(**{link: pk}).update(is_removed=True)


def _entry_place(
    kind: str, pk: str, user_id: int | None = None
) -> tuple[int, uuid.UUID | None] | None:
    """(asset ID, issue ID) of a report or vote, removed or not; with `user_id`,
    only that account's own."""
    if kind == "r":
        rows = Report.all_objects.filter(pk=pk)
        if user_id is not None:
            rows = rows.filter(reporter_id=user_id)
        found = rows.values_list("asset_id", "issue_id")
    else:
        rows = Vote.all_objects.filter(pk=pk)
        if user_id is not None:
            rows = rows.filter(user_id=user_id)
        found = rows.values_list("report__asset_id", "report__issue_id")
    row = found.first()
    if row is None or row[0] is None:
        return None
    return row


@_fresh_reads
def retract_all_by_user(
    user_id: int,
    *,
    now: datetime | None = None,
    dry_run: bool = False,
    expected: str | None = None,
) -> RetractAllResult:
    """Django admin's "retract all and block" (product spec 8.4): block the account,
    retract its reports and votes and the automatic closes on those issues, hold
    open what would close, combine two open issues of a unit into the older one,
    withdraw an issue with no "broken" left, then apply due closes. Never closes an
    issue that still has a "broken". With `dry_run` it reports what it would do and
    changes nothing. With `expected` (the `digest()` a confirmation page showed) it
    keeps nothing unless the result has that digest, and sets `changed` if not; the
    check runs under the locks, which a separate dry run would have released.
    Sends no alerts."""
    from common.models import User

    result = RetractAllResult()
    with transaction.atomic():
        _lock(LOCK_USER, user_id)
        if not User.objects.filter(pk=user_id).update(is_blocked=True):
            raise FaultInputError("Unknown user.")
        flag_on = assets_enabled()
        reports = Report.available_objects.filter(reporter_id=user_id)
        votes = Vote.available_objects.filter(user_id=user_id)
        # shortcut: the account's units are read before they are locked, so a merge
        # committing in between can leave moved entries live. The only caller passes
        # `expected`, which rolls such a run back; lock, then re-read, before adding
        # another caller.
        asset_ids = set(reports.exclude(asset=None).values_list("asset_id", flat=True))
        asset_ids |= set(
            votes.exclude(report__asset=None).values_list("report__asset_id", flat=True)
        )
        for asset_id in sorted(asset_ids):
            _lock(LOCK_ASSET, asset_id)
        now = _now(now)
        for asset_id in sorted(asset_ids):
            _apply_due_close(asset_id, flag_on, now)
            mine = reports.filter(asset_id=asset_id)
            my_votes = votes.filter(report__asset_id=asset_id)
            touched = set(mine.exclude(issue=None).values_list("issue_id", flat=True))
            touched |= set(
                my_votes.exclude(report__issue=None).values_list(
                    "report__issue_id", flat=True
                )
            )
            before = dict(
                Issue.objects.filter(asset_id=asset_id).values_list("pk", "state")
            )
            were_open = {pk for pk, s in before.items() if s in OPEN_ISSUE_STATES}
            result.reports += mine.update(is_removed=True)
            result.votes += Vote.available_objects.filter(
                pk__in=list(my_votes.values_list("pk", flat=True))
            ).update(is_removed=True)
            _retract_auto_closes(touched)
            settled = _settle(
                asset_id, touched, were_open, combine=True, flag_on=flag_on, now=now
            )
            if settled is None:
                raise RuntimeError("combine=True never refuses")
            emptied = {gone for gone, _ in settled.combined}
            for pk, state in settled.states.items():
                was = before.get(pk)
                if pk in emptied:
                    continue
                if state in OPEN_ISSUE_STATES and was not in OPEN_ISSUE_STATES:
                    result.reopened.append(pk)
                if state == IssueState.DISMISSED and was != IssueState.DISMISSED:
                    result.withdrawn.append(pk)
            result.combined += settled.combined
            _refresh_hidden(asset_id)
            # `states` leaves out an issue combined away, touched or not
            _alerts_changed(asset_id, *touched, *settled.states, *emptied)
        result.changed = expected is not None and result.digest() != expected
        if dry_run or result.changed:
            transaction.set_rollback(True)
    return result


@_fresh_reads
def merge_units(
    source_id: int, target_id: int, *, now: datetime | None = None
) -> FaultResult:
    """Django admin's "merge into another unit" (not undoable): `source` must be an
    unverified, unmarked unit of the target's station and class. Moves its issues,
    reports (team claims and retracted rows included) and photos (`AssetMedia`,
    dropping ones the target already has), combines two open issues into the older
    one, holds open what would close, applies a due close, then deletes `source`.
    Sends no alerts."""
    if source_id == target_id:
        raise FaultInputError("A unit cannot be merged into itself.")
    with transaction.atomic():
        for pk in sorted((source_id, target_id)):
            _lock(LOCK_ASSET, pk)
        now = _now(now)
        units = Asset.objects.in_bulk([source_id, target_id])
        source, target = units.get(source_id), units.get(target_id)
        if source is None or target is None:
            return FaultResult(error=ERR.UNIT_GONE)
        if (source.station_id, source.asset_type) != (
            target.station_id,
            target.asset_type,
        ):
            raise FaultInputError("Both units must be of one station and class.")
        if source.is_verified or source.status == AssetStatus.UNDER_MAINTENANCE:
            raise FaultInputError("Only an unverified unit without a team mark merges.")
        flag_on = assets_enabled()
        for unit in (source, target):
            _apply_due_close(unit.pk, flag_on, now)
        opens = [i for i in (_open_issue(source.pk), _open_issue(target.pk)) if i]
        if len(opens) == 2:
            # Combine before the move: the one-open-issue index is checked at once.
            keep, other = sorted(opens, key=lambda i: i.created)
            _dismiss_as_duplicate(other, now)
            Report.all_objects.filter(issue=other).update(issue=keep)
            _retract_auto_closes([keep.pk])
        moved = set(Issue.objects.filter(asset=source).values_list("pk", flat=True))
        Issue.objects.filter(asset=source).update(asset=target)
        Report.all_objects.filter(asset=source).update(asset=target)
        AssetMedia.objects.filter(
            asset=source,
            media__in=AssetMedia.objects.filter(asset=target).values("media"),
        ).delete()
        AssetMedia.objects.filter(asset=source).update(asset=target)
        OsmElement.objects.filter(asset=source).update(asset=target)
        were_open = {i.pk for i in opens}
        _settle(
            target.pk, moved | were_open, were_open, combine=True, flag_on=flag_on,
            now=now,
        )  # fmt: skip
        from telegram_provider import asset_alerts  # no module-level cross-app import

        asset_alerts.move_to_merged_unit(source.pk, target.pk)  # before the delete
        source.delete()
        _refresh_hidden(target.pk)
        _alerts_changed(target.pk, *moved, *were_open)
        kept = _open_issue(target.pk)
        return FaultResult(
            outcome=OUT.RECORDED,
            asset_id=target.pk,
            issue_id=kept.pk if kept else None,
        )


# -- a deleted account -----------------------------------------------------------------


def _every(model: type[Model]) -> Manager:
    """All rows, soft-deleted ones included."""
    return getattr(model, "all_objects", model._default_manager)


def _account_rows(
    user_id: int,
) -> list[tuple[type[Model], uuid.UUID | int, int | None, int | None]]:
    """(model, row ID, unit ID, station ID) of every report, vote, resolution and
    flag that names the account, removed ones included."""
    out: list[tuple[type[Model], uuid.UUID | int, int | None, int | None]] = []
    for model, mine, unit in (
        (Report, Q(reporter_id=user_id), "asset"),
        (Vote, Q(user_id=user_id), "report__asset"),
        (Resolution, Q(user_id=user_id), "issue__asset"),
        (ReportFlag, Q(user_id=user_id), "report__asset"),
    ):
        rows = (
            _every(model)
            .filter(mine)
            .values_list("pk", f"{unit}_id", f"{unit}__station_id")
        )
        out += [(model, *row) for row in rows]
    return out


@_fresh_reads
def unlink_account(user_id: int) -> None:
    """Runs inside an account's delete (`reporting.signals`): gives every row naming
    it an `unlinked_key`, and the delete's `SET_NULL` then empties the user. The
    rules take the key for the rider, so no count or state changes and nothing is
    recomputed. Its notes are hidden (a moderator can restore one), unless the admin
    chose to keep them showing (`common.deletion`). Nothing else is written
    (`modified` stays).

    A key is random and shared by the account's rows at one station: the rules only
    join rows of one station (an issue is one unit's, and units merge within their
    station). A row with no unit gets its own, and so does a flag: it only has to
    differ from the note's other flags."""
    # shortcut: a delete of many accounts locks them one after another and holds every
    # lock to its commit, so a write by a later one can deadlock with it (Postgres
    # aborts one of the two: try again) and a few thousand at once could fill the
    # lock table (each takes a lock, with rows or without). Reads take no lock: one straddling the commit can count the account
    # twice in that answer (nothing stored). A unit moved to another station in admin,
    # then merged there, could count a deleted account twice. Revisit if a job deletes
    # accounts in bulk, or units change station.
    with transaction.atomic():
        _lock(LOCK_USER, user_id)  # waits for the account's write in flight
        # Its units too: someone else's write must not read a log with the account
        # half unlinked, or one rider would count as two.
        locked: set[int] = set()
        while True:
            rows = _account_rows(user_id)
            units = {unit for _, _, unit, _ in rows if unit is not None} - locked
            if not units:
                break
            for unit in sorted(units):
                _lock(LOCK_ASSET, unit)
            locked |= units  # then read again: a merge may have moved rows
        keys: defaultdict[int, uuid.UUID] = defaultdict(uuid.uuid4)
        same_key: defaultdict[tuple[type[Model], uuid.UUID], list] = defaultdict(list)
        for model, pk, _, station in rows:
            own = station is None or model is ReportFlag
            key = uuid.uuid4() if own else keys[station]
            same_key[model, key].append(pk)
        for (model, key), pks in same_key.items():
            _every(model).filter(pk__in=pks).update(unlinked_key=key)
        from common.deletion import keeps_notes  # no module-level reporting -> common

        if not keeps_notes():
            Report.all_objects.filter(
                reporter_id=user_id,
                note_hidden_at__isnull=True,
                note_removed_at__isnull=True,
            ).exclude(description="").update(note_hidden_at=_now(None))


# -- moderation ------------------------------------------------------------------------


@_fresh_reads
def moderate_issue(
    writer: Writer,
    issue_id: uuid.UUID,
    *,
    dismiss: DismissReason | None = None,
    mark_reviewed: bool = False,
    seen_last_broken_at: datetime | None = None,
    now: datetime | None = None,
) -> FaultResult:
    """Dismiss an open issue (wrong report or duplicate) and/or mark it reviewed
    (`moderateAssetIssue`). A dismissal needs the `last_broken_at` the moderator's
    page showed: a newer "broken", or an issue no longer open, answers `CHANGED`
    and changes nothing; so does an issue a merge moved to another unit while this
    waited for the unit's lock. `entry_id` is the dismissal's, for undo. Moderators
    and Django admin only."""
    if dismiss is None and not mark_reviewed:
        raise FaultInputError("Nothing to do.")
    if dismiss is not None and seen_last_broken_at is None:
        raise FaultInputError("Dismissing needs the time the page showed.")
    with transaction.atomic():
        who = _start_moderator(writer)
        if isinstance(who, FaultResult):
            return who
        unit = Issue.objects.filter(pk=issue_id).values_list("asset_id", flat=True)
        asset_id = unit.first()
        if asset_id is None:
            return _changed()
        _lock(LOCK_ASSET, asset_id)
        if unit.first() != asset_id:
            return _changed(issue_id=issue_id)
        now = _now(now)
        entry_id = None
        if dismiss is not None:
            _apply_due_close(asset_id, who.flag_on, now)
            issue = Issue.objects.get(pk=issue_id)
            seen = _ms(_naive_kl(seen_last_broken_at))  # type: ignore[arg-type]
            if issue.state not in OPEN_ISSUE_STATES or _ms(issue.last_broken_at) > seen:
                return _changed(issue_id=issue_id, asset_id=asset_id)
            dismissal = Report.objects.create(
                type=ReportType.DISMISS,
                dismiss_reason=dismiss,
                issue=issue,
                asset_id=asset_id,
                reporter_id=who.user_id,
                source=who.source,
                from_moderator=True,
                occurred_at=now,
            )
            entry_id = report_entry_id(dismissal.pk)
            _recompute(issue, now)
            _refresh_hidden(asset_id)
        if mark_reviewed:
            issue = Issue.objects.get(pk=issue_id)
            issue.reviewed_at = now
            _recompute(issue, now)
        _alerts_changed(asset_id, issue_id)
        return FaultResult(
            outcome=OUT.RECORDED,
            issue_id=issue_id,
            entry_id=entry_id,
            asset_id=asset_id,
        )


@_fresh_reads
def settle_team_claim(entry_id: str, *, now: datetime | None = None) -> FaultResult:
    """Mark a team claim seen (`reviewed_at`): a "works" on a team-marked unit with
    no issue. Anything else answers `CHANGED`. Django admin in 1a."""
    now = _now(now)
    kind, pk = parse_entry_id(entry_id)
    claims = Report.all_objects.filter(
        pk=pk if kind == "r" else None,
        type=ReportType.RESOLUTION,
        issue__isnull=True,
        asset__isnull=False,
    )
    if kind != "r" or not claims.update(reviewed_at=now):
        return _changed()
    return FaultResult(outcome=OUT.RECORDED, entry_id=entry_id)


@_fresh_reads
def verify_unit(asset_id: int, *, now: datetime | None = None) -> FaultResult:
    """A moderator checked a rider or imported unit: verified, and never hidden
    again. Saved with history. Django admin in 1a."""
    now = _now(now)
    with transaction.atomic():
        _lock(LOCK_ASSET, asset_id)
        unit = Asset.objects.filter(pk=asset_id).first()
        if unit is None:
            return FaultResult(error=ERR.UNIT_GONE)
        if not unit.is_verified or unit.is_hidden:
            unit.is_verified, unit.is_hidden = True, False
            unit.verified_at = unit.verified_at or now
            unit.save(update_fields=["is_verified", "is_hidden", "verified_at"])
        return FaultResult(outcome=OUT.RECORDED, asset_id=asset_id)


@_fresh_reads
def set_unit_hidden(asset_id: int, hidden: bool) -> FaultResult:
    """Django admin's "Hide unit" and "Show again" (build notes 12: a rollback hides
    unverified units). Hides only an unverified rider or imported unit with no team
    mark and, while the flag is on, no open issue; it then stays hidden until a
    moderator shows, verifies or marks it, or a rider adds the same unit again.
    Shows any hidden unit. Saved with history. Nothing to do raises
    `FaultInputError` with the reason; a deleted unit answers `UNIT_GONE`."""
    with transaction.atomic():
        _lock(LOCK_ASSET, asset_id)
        unit = Asset.objects.filter(pk=asset_id).first()
        if unit is None:
            return FaultResult(error=ERR.UNIT_GONE)
        if unit.is_hidden == hidden:
            raise FaultInputError(
                "It is already hidden." if hidden else "It is not hidden."
            )
        if hidden:
            if unit.source == AssetSource.TEAM or unit.is_verified:
                raise FaultInputError(
                    "Only an unverified rider or imported unit can be hidden."
                )
            if unit.status == AssetStatus.UNDER_MAINTENANCE:
                raise FaultInputError("A unit with a team mark is never hidden.")
            # A rollback (flag off) must hide reported units too, or the old pages
            # show them as "In service"; no rider write can touch them then.
            if (
                assets_enabled()
                and Issue.objects.filter(
                    asset_id=asset_id, state__in=OPEN_ISSUE_STATES
                ).exists()
            ):
                raise FaultInputError(
                    "It has an open issue: dismiss the issue first, or merge the unit."
                )
        unit.is_hidden = hidden
        unit.save(update_fields=["is_hidden"])
        return FaultResult(outcome=OUT.RECORDED, asset_id=asset_id)


@_fresh_reads
def unverify_unit(asset_id: int) -> FaultResult:
    """Take a verification back. A rider unit with nothing but dismissed issues is
    then hidden again. A unit the team listed stays verified. Saved with history."""
    with transaction.atomic():
        _lock(LOCK_ASSET, asset_id)
        unit = Asset.objects.filter(pk=asset_id).first()
        if unit is None:
            return FaultResult(error=ERR.UNIT_GONE)
        if unit.source == AssetSource.TEAM:
            raise FaultInputError("A unit the team listed stays verified.")
        if unit.is_verified:
            unit.is_verified, unit.verified_at = False, None
            unit.save(update_fields=["is_verified", "verified_at"])
            _refresh_hidden(asset_id)
        return FaultResult(outcome=OUT.RECORDED, asset_id=asset_id)


@_fresh_reads
def moderate_unit(
    writer: Writer,
    asset_id: int,
    *,
    verify: bool | None = None,
    hide: bool | None = None,
    merge_into: int | None = None,
    now: datetime | None = None,
) -> FaultResult:
    """`moderateAssetUnit`, moderators only: exactly one of verify (or take it back),
    hide (or show again) and merge into another unit (not undoable). The rules of
    `verify_unit`, `set_unit_hidden` and `merge_units` apply."""
    if sum(value is not None for value in (verify, hide, merge_into)) != 1:
        raise FaultInputError("Send exactly one of verify, hide and mergeIntoAssetId.")
    with transaction.atomic():
        who = _start_moderator(writer)
        if isinstance(who, FaultResult):
            return who
        if merge_into is not None:
            return merge_units(asset_id, merge_into, now=now)
        if hide is not None:
            return set_unit_hidden(asset_id, hide)
        if verify:
            return verify_unit(asset_id, now=now)
        return unverify_unit(asset_id)


# -- notes and flags (product spec 7.7 and 8.4, build notes 5.6) -----------------------


def _note_of(kind: str, pk: str) -> Report | None:
    """The row holding the note of the claim `pk`: the claim's own report, else the
    note added to it (not an undone one). A note-only row's ID finds itself."""
    if kind == "r":
        report = Report.all_objects.filter(pk=pk).first()
        if report is None:
            return None
        if report.description:
            return report
        return Report.available_objects.filter(note_for_report_id=report.pk).first()
    return Report.available_objects.filter(note_for_vote_id=pk).first()


def _says_works(note: Report) -> bool:
    """Whether the claim a note belongs to says the unit works."""
    if note.note_for_vote_id is not None:
        return Vote.all_objects.filter(
            pk=note.note_for_vote_id, is_upvote=False
        ).exists()
    claim = note.note_for_report_id or note.pk
    return Report.all_objects.filter(pk=claim, type=ReportType.RESOLUTION).exists()


def note_targets(
    user_id: int, asset_ids: Iterable[int], now: datetime
) -> dict[int, str]:
    """Per unit, the entry ID of the claim the account may add a note to now (product
    spec 1.1a): its latest claim on the open issue while a new claim of that kind
    would be ignored as a repeat. With nothing open: its claim that closed the latest
    issue, for `UNDO_MINUTES`, or on a team-marked unit its latest unsettled team
    claim of the last 12 hours, whichever is later. A claim with a note (a removed one
    too) takes no other. Nothing unless both switches are on, for a rider whose
    account is not blocked and has no note held (`_note_held`). The write and the API
    (`viewerCanAddNote`) both ask here, so they cannot disagree. A fixed number of
    queries for any number of units."""
    from common.models import User

    ids = list(set(asset_ids))
    user = User.objects.filter(pk=user_id).values("created", "is_blocked").first()
    if (
        not ids
        or user is None
        or user["is_blocked"]
        or not (assets_enabled() and notes_enabled())
        or is_moderator(user_id)
        or _note_held(user_id, now)
    ):
        return {}
    issues = Issue.objects.filter(asset_id__in=ids, severity=IssueSeverity.BLOCKS_USE)
    open_issues = dict(
        issues.filter(state__in=OPEN_ISSUE_STATES).values_list("asset_id", "pk")
    )
    idle = [pk for pk in ids if pk not in open_issues]
    # per idle unit, its latest issue closed in time for an undo
    closed = {
        asset_id: (issue_id, closed_at)
        for asset_id, issue_id, closed_at in issues.filter(
            asset_id__in=idle,
            state=IssueState.RESOLVED,
            closed_at__gte=now - timedelta(minutes=lifecycle.UNDO_MINUTES),
        )
        .order_by("asset_id", "-closed_at", "-opened_at", "-id")
        .distinct("asset_id")
        .values_list("asset_id", "pk", "closed_at")
    }
    logs = load_entries([*open_issues.values(), *(pk for pk, _ in closed.values())])
    targets: dict[int, str] = {}
    for asset_id, issue_id in open_issues.items():
        entries = logs[issue_id]
        mine = [e for e in entries if e.user_id == user_id and e.kind in _CLAIMS]
        due = lifecycle.auto_close_due(lifecycle.evaluate(entries))
        if not mine or (due is not None and due <= now):
            continue
        latest = max(mine, key=lambda e: (e.at, e.created, e.id))
        if would_be_repeat(
            user_id,
            first_seen=user["created"],
            moderator=False,
            kind=latest.kind,
            entries=entries,
            now=now,
        ):
            targets[asset_id] = latest.id
    for asset_id, (issue_id, closed_at) in closed.items():
        for e in logs[issue_id]:
            # `closed_at` is the closing claim's own time
            if e.at == closed_at and e.user_id == user_id and e.kind in _CLAIMS:
                targets[asset_id] = e.id
    team_claims = (
        Report.available_objects.filter(
            reporter_id=user_id,
            asset_id__in=idle,
            asset__status=AssetStatus.UNDER_MAINTENANCE,
            issue__isnull=True,
            type=ReportType.RESOLUTION,
            reviewed_at__isnull=True,
            occurred_at__gt=now - REPEAT,
        )
        .order_by("asset_id", "-occurred_at", "-created", "-id")
        .distinct("asset_id")
        .values_list("asset_id", "pk", "occurred_at")
    )
    for asset_id, pk, occurred_at in team_claims:
        # a closing claim made after the team claim is the one just sent
        if asset_id not in targets or occurred_at > closed[asset_id][1]:
            targets[asset_id] = report_entry_id(pk)
    if not targets:
        return {}
    reports = [e[2:] for e in targets.values() if e.startswith("r:")]
    votes = [e[2:] for e in targets.values() if e.startswith("v:")]
    noted = {
        report_entry_id(pk)
        for pk in Report.all_objects.filter(pk__in=reports)
        .exclude(description="")
        .values_list("pk", flat=True)
    }
    for report_pk, vote_pk in Report.available_objects.filter(
        Q(note_for_report_id__in=reports) | Q(note_for_vote_id__in=votes)
    ).values_list("note_for_report_id", "note_for_vote_id"):
        noted.add(report_entry_id(report_pk) if report_pk else vote_entry_id(vote_pk))
    return {a: entry for a, entry in targets.items() if entry not in noted}


@_fresh_reads
def add_note(
    writer: Writer,
    entry_id: str,
    note: str,
    *,
    client_key: uuid.UUID | None,
    now: datetime | None = None,
) -> FaultResult:
    """A note added to the caller's claim after it was sent (`addMyAssetNote`,
    product spec 1.1a): a `NOTE` row naming the claim, which no rule, count or time
    reads. `NOTE_REJECTED` or `NOTE_HELD` as for a note sent with a claim, `CHANGED`
    when `note_targets` no longer names this claim, `ALREADY_SENT` when it has a note
    already."""
    kind, pk = parse_entry_id(entry_id)
    if writer.user_id is None:
        raise FaultInputError("Only a signed-in user adds a note.")
    note = notes.tidy(note)
    if not note:
        raise FaultInputError("The note is empty.")
    claim_id = report_entry_id(uuid.UUID(pk)) if kind == "r" else vote_entry_id(int(pk))
    with transaction.atomic():
        who = _start(writer)
        if isinstance(who, FaultResult):
            return who
        if (earlier := _replay(who, client_key, claim_id)) is not None:
            return earlier
        if error := _note_error(who.user_id, note, _now(now)):
            return FaultResult(error=error)
        row = _entry_place(kind, pk, writer.user_id)
        if row is None:
            return _changed()
        asset_id, issue_id = row
        if _visible_unit(asset_id) is None:
            return FaultResult(error=ERR.UNIT_GONE)
        if _entry_place(kind, pk, writer.user_id) != row:
            return _changed()
        now = _now(now)
        _apply_due_close(asset_id, who.flag_on, now, alert=True)
        place = dict(asset_id=asset_id, issue_id=issue_id)
        if _note_of(kind, pk) is not None:
            return FaultResult(outcome=OUT.ALREADY_SENT, **place)
        if note_targets(writer.user_id, [asset_id], now).get(asset_id) != claim_id:
            return _changed(**place)
        if _limit_reached(who, False, now):
            return FaultResult(error=ERR.LIMIT_REACHED, **place)
        link = "note_for_report_id" if kind == "r" else "note_for_vote_id"
        added = Report.objects.create(
            type=ReportType.NOTE,
            reporter_id=writer.user_id,
            source=who.source,
            description=note,
            client_key=client_key,
            occurred_at=now,
            **place,
            **{link: pk},
        )
        _alerts_changed(asset_id, issue_id)
        return FaultResult(
            outcome=OUT.SENT_TO_MODERATORS if issue_id is None else OUT.RECORDED,
            entry_id=report_entry_id(added.pk),
            joined_existing=issue_id is not None,
            **place,
        )


@_fresh_reads
def remove_note(
    writer: Writer, entry_id: str, *, now: datetime | None = None
) -> FaultResult:
    """ "Remove my note" (`removeMyAssetNote`), by the claim's entry ID or the note's
    own. The writer may always do it: also while reporting is paused, notes are off
    or the account is blocked. The claim still counts; the text is kept but served
    to nobody. "Not found", "not yours" and "no note" answer alike (`CHANGED`)."""
    kind, pk = parse_entry_id(entry_id)
    if writer.user_id is None:
        raise FaultInputError("Only a signed-in user removes their own note.")
    with transaction.atomic():
        _lock(LOCK_USER, writer.user_id)
        row = _entry_place(kind, pk, writer.user_id)
        if row is None:
            return _changed()
        asset_id, issue_id = row
        _lock(LOCK_ASSET, asset_id)
        note = _note_of(kind, pk)
        if _entry_place(kind, pk, writer.user_id) != row or note is None:
            return _changed()
        if note.note_removed_at is None:
            note.note_removed_at = _now(now)
            note.save(update_fields=["note_removed_at"])
            _alerts_changed(asset_id, issue_id)
        return FaultResult(
            outcome=OUT.RECORDED,
            issue_id=issue_id,
            entry_id=entry_id,
            asset_id=asset_id,
        )


def _riders_see(note: Report, asset: Asset, issue: Issue | None) -> bool:
    """Whether riders other than the writer are shown this note now."""
    if issue is not None and issue.state == IssueState.DISMISSED:
        return False
    state, _ = notes.seen_by(
        text=note.description,
        removed=note.note_removed_at is not None,
        hidden=note.note_hidden_at is not None,
        team_claim=issue is None,
        notes_on=notes_enabled(),
        withheld=notes.withheld(
            issue_open=issue is not None and issue.state in OPEN_ISSUE_STATES,
            step_free=REGISTRY[asset.asset_type].step_free,
            says_works=_says_works(note),
        ),
        is_writer=False,
        moderator=False,
    )
    return state is notes.NoteState.SHOWN


@_fresh_reads
def flag_note(
    writer: Writer,
    entry_id: str,
    reason: FlagReason,
    *,
    now: datetime | None = None,
) -> FaultResult:
    """`flagAssetNote`: an account at least a day old and not blocked, once per note,
    never its own, at most `FLAGS_PER_DAY` a day (moderators excepted); also while
    reporting is paused. Every flag lists the note under To review. One
    `PERSONAL_INFO` flag, or flags from two accounts, hide it at once until a
    moderator decides; a note a moderator reviewed is never hidden by flags again. A
    flag is never a vote."""
    kind, pk = parse_entry_id(entry_id)
    if writer.user_id is None:
        raise FaultInputError("Only a signed-in user flags a note.")
    reason = FlagReason(reason)
    with transaction.atomic():
        who = _start(writer, paused_ok=True)
        if isinstance(who, FaultResult):
            return who
        if lifecycle.is_new_account(who.first_seen, _now(now)):  # type: ignore[arg-type]
            return FaultResult(error=ERR.ACCOUNT_TOO_NEW)
        row = _entry_place(kind, pk)
        if row is None:
            return _changed()
        asset_id, issue_id = row
        asset = _visible_unit(asset_id)
        if asset is None:
            return FaultResult(error=ERR.UNIT_GONE)
        note = _note_of(kind, pk)
        if _entry_place(kind, pk) != row or note is None or note.is_removed:
            return _changed()
        now = _now(now)
        done = FaultResult(
            outcome=OUT.RECORDED,
            issue_id=issue_id,
            entry_id=entry_id,
            asset_id=asset_id,
        )
        flags = ReportFlag.objects.filter(report=note)
        # before the visibility check: a retry of the flag that hid it is not a change
        if flags.filter(user_id=writer.user_id).exists():
            return replace(done, outcome=OUT.ALREADY_SENT)
        issue = Issue.objects.filter(pk=issue_id).first()
        if note.reporter_id == writer.user_id or not _riders_see(note, asset, issue):
            return _changed(asset_id=asset_id, issue_id=issue_id)
        today = ReportFlag.objects.filter(user_id=writer.user_id, created__gt=now - DAY)
        if who.rider and today.count() >= lifecycle.FLAGS_PER_DAY:
            return FaultResult(error=ERR.LIMIT_REACHED, asset_id=asset_id)
        first = not flags.exists()
        ReportFlag.objects.create(
            report=note, user_id=writer.user_id, reason=reason, created=now
        )
        # The moderators hear of a note's first flag, or that flags hid it.
        trigger = AlertTrigger.NOTE_FLAGGED if first else None
        if note.reviewed_at is None and note.note_hidden_at is None:
            accounts = {
                a or key for a, key in flags.values_list("user", "unlinked_key")
            }
            if (
                reason == FlagReason.PERSONAL_INFO
                or len(accounts) >= lifecycle.FLAG_ACCOUNTS_TO_HIDE
            ):
                note.note_hidden_at = now
                note.save(update_fields=["note_hidden_at"])
                trigger = AlertTrigger.NOTE_HIDDEN
        if trigger is not None:
            _on_commit(trigger, asset_id, issue_id, report_entry_id(note.pk))
        return done


@_fresh_reads
def moderate_entry(
    writer: Writer,
    entry_id: str,
    *,
    hide_note: bool | None = None,
    now: datetime | None = None,
) -> FaultResult:
    """`moderateAssetEntry` and Django admin, moderators only: hide the entry's note
    or keep (restore) it, either way marking it reviewed; and mark a team claim seen,
    which needs no `hide_note`. A note its writer undid or removed is decided the same
    way if it was flagged or hidden (an undone added note by its own entry ID).
    `CHANGED` otherwise for an undone claim or a removed note, and for a missing note
    or an unknown entry."""
    kind, pk = parse_entry_id(entry_id)
    with transaction.atomic():
        who = _start_moderator(writer)
        if isinstance(who, FaultResult):
            return who
        row = _entry_place(kind, pk)
        if row is None:
            return _changed()
        asset_id, issue_id = row
        _lock(LOCK_ASSET, asset_id)
        model = Report if kind == "r" else Vote
        claim = model.all_objects.get(pk=pk)
        if _entry_place(kind, pk) != row:
            return _changed()
        note = None if hide_note is None else _note_of(kind, pk)
        taken_back = claim.is_removed or (
            note is not None and (note.is_removed or note.note_removed_at is not None)
        )
        # taking back a note that was flagged or hidden does not end its review
        decidable = note is not None and (
            note.note_hidden_at is not None or note.flags.exists()
        )
        if taken_back and not decidable:
            return _changed(asset_id=asset_id, issue_id=issue_id)
        now = _now(now)
        team = kind == "r" and issue_id is None and claim.type == ReportType.RESOLUTION
        if hide_note is None and not team:
            raise FaultInputError("Say whether to hide the note.")
        result = FaultResult(
            outcome=OUT.RECORDED,
            issue_id=issue_id,
            entry_id=entry_id,
            asset_id=asset_id,
        )
        if hide_note is not None:
            if note is None:
                return _changed(asset_id=asset_id, issue_id=issue_id)
            if not hide_note:
                note.note_hidden_at = note.note_hidden_by_id = None
            else:
                note.note_hidden_at = note.note_hidden_at or now
                note.note_hidden_by_id = who.user_id
            note.reviewed_at = now
            note.save(update_fields=["note_hidden_at", "note_hidden_by", "reviewed_at"])
        if team:
            Report.all_objects.filter(pk=pk).update(reviewed_at=now)
        _alerts_changed(asset_id, issue_id)
        return result


# -- adding a unit (build notes 5.5) ---------------------------------------------------


def _clean_items(name: str, values: Sequence[str], cap: int) -> list[str]:
    """Upper-cased, de-duplicated items checked with the model's own validators."""
    if len(values) > cap:
        raise FaultInputError(f"{name}: at most {cap}.")
    base = Asset._meta.get_field(name).base_field  # type: ignore[union-attr]
    out: list[str] = []
    for raw in values:
        value = str(raw).strip().upper()
        try:
            base.run_validators(value)
        except ValidationError as exc:
            raise FaultInputError(f"{name}: {exc.messages[0]}") from None
        if value not in out:
            out.append(value)
    return out


def _clean_new_unit(unit: NewUnit) -> NewUnit:
    """Step 1: well-formed details (no query). The station and line are checked
    under the lock."""
    if unit.kind not in REGISTRY:
        raise FaultInputError("Unknown kind of unit.")
    levels = _clean_items("levels", unit.levels, MAX_LEVELS)
    if set(levels) - set(StationLevel.values):
        raise FaultInputError("Unknown level.")
    entrance = (unit.entrance or "").strip().upper()
    if entrance:
        try:
            Asset._meta.get_field("entrance").run_validators(entrance)
        except ValidationError as exc:
            raise FaultInputError(f"entrance: {exc.messages[0]}") from None
    if unit.going_up is not None and unit.kind != AssetType.ESCALATOR:
        raise FaultInputError("Only escalators have a direction.")
    return NewUnit(
        station_id=unit.station_id,
        kind=unit.kind,
        levels=levels,
        floor_labels=_clean_items("floor_labels", unit.floor_labels, MAX_FLOOR_LABELS),
        location_hint=_text(unit.location_hint, "locationHint"),
        line_id=unit.line_id,
        platforms=_clean_items("platforms", unit.platforms, MAX_PLATFORMS),
        entrance=entrance,
        going_up=unit.going_up,
        inside_gates=unit.inside_gates,
        is_different_unit=unit.is_different_unit,
    )


def _check_place(unit: NewUnit) -> None:
    if not Station.objects.filter(pk=unit.station_id).exists():
        raise FaultInputError("Unknown station.")
    if (
        unit.line_id is not None
        and not StationLine.objects.filter(
            station_id=unit.station_id, line_id=unit.line_id
        ).exists()
    ):
        raise FaultInputError("That line does not serve this station.")


def _rules_out(asset: Asset, unit: NewUnit) -> bool:
    """A listed unit is not the described one if a detail known on both sides
    differs: line, platforms (nothing in common), entrance, side of the gates, or
    floors or floor labels where neither set contains the other. Direction never
    rules out."""
    if asset.line_id and unit.line_id and asset.line_id != unit.line_id:
        return True
    if (
        asset.platforms
        and unit.platforms
        and not set(asset.platforms) & set(unit.platforms)
    ):
        return True
    if asset.entrance and unit.entrance and asset.entrance != unit.entrance:
        return True
    gates = (asset.inside_gates, unit.inside_gates)
    if None not in gates and gates[0] != gates[1]:
        return True
    for mine, theirs in (
        (asset.levels, unit.levels),
        (asset.floor_labels, unit.floor_labels),
    ):
        a, b = set(mine), set(theirs)
        if a and b and not (a <= b or b <= a):
            return True
    return False


def _same_details(asset: Asset, unit: NewUnit) -> bool:
    return (
        asset.line_id == unit.line_id
        and set(asset.levels) == set(unit.levels)
        and set(asset.floor_labels) == set(unit.floor_labels)
        and set(asset.platforms) == set(unit.platforms)
        and asset.entrance == unit.entrance
        and asset.going_up == unit.going_up
        and asset.inside_gates == unit.inside_gates
    )


def similar_units(unit: NewUnit) -> list[Asset]:
    """Visible units of the station and class that nothing rules out (the
    `similarAssets` query): candidates before anything is written. Validates."""
    unit = _clean_new_unit(unit)
    _check_place(unit)
    return _candidates(unit)


def _candidates(unit: NewUnit) -> list[Asset]:
    listed = Asset.objects.filter(
        station_id=unit.station_id, asset_type=unit.kind, is_hidden=False
    ).order_by("pk")
    return [a for a in listed if not _rules_out(a, unit)]


def _report_new_unit(
    who: _Who,
    unit: NewUnit,
    client_key: uuid.UUID | None,
    problem: str,
    label_seen: str,
    note: str,
    now: datetime | None,
) -> FaultResult:
    """Steps 3 to 6 of build notes 5.5, after the replay check. An exact hidden
    unverified rider unit is reported (and so shown again) instead of adding one."""
    _check_place(unit)
    _lock_station_class(unit.station_id, unit.kind)
    candidates = _candidates(unit)
    if candidates and not unit.is_different_unit:
        return FaultResult(
            error=ERR.SIMILAR_UNIT, similar_asset_ids=tuple(a.pk for a in candidates)
        )
    if _problem_code(unit.kind, problem, True) is None:
        return FaultResult(error=ERR.PROBLEM_REQUIRED)
    hidden = Asset.objects.filter(
        station_id=unit.station_id,
        asset_type=unit.kind,
        is_hidden=True,
        source=AssetSource.RIDER,
        is_verified=False,
    ).order_by("pk")
    asset = next((a for a in hidden if _same_details(a, unit)), None)
    if asset is not None:
        _lock(LOCK_ASSET, asset.pk)
        # a merge or a verify may have taken it while this waited
        asset = hidden.filter(pk=asset.pk).first()
    now = _now(now)
    if _limit_reached(who, True, now):
        return FaultResult(error=ERR.LIMIT_REACHED)
    point = transaction.savepoint()
    if asset is None:
        asset = Asset(
            station_id=unit.station_id,
            asset_type=unit.kind,
            status=AssetStatus.IN_OPERATION,
            source=AssetSource.RIDER,
            is_verified=False,
            line_id=unit.line_id,
            levels=list(unit.levels),
            floor_labels=list(unit.floor_labels),
            platforms=list(unit.platforms),
            entrance=unit.entrance,
            going_up=unit.going_up,
            inside_gates=unit.inside_gates,
        )
        asset.short_description = unit_name_for(asset)
        asset.save()
    result = _report_broken(
        who,
        asset,
        client_key=client_key,
        issue_id=None,
        problem=problem,
        label_seen=label_seen,
        location_hint=unit.location_hint,
        note=note,
        now=now,
    )
    if result.error is not None:
        transaction.savepoint_rollback(point)
        return result
    transaction.savepoint_commit(point)
    # Added or shown again, riders see a unit appear. Keyed by the issue it opened,
    # so an earlier alert for the same unit does not silence this one.
    _on_commit(AlertTrigger.RIDER_ADDED_UNIT, asset.pk, result.issue_id)
    return result


# -- the hourly sweep (build notes 5.4) ---------------------------------------------


@_fresh_reads
def sweep(now: datetime | None = None) -> int:
    """Close every quiet one-report issue whose 72-hour close is due, one issue per
    transaction under its asset lock, re-read and re-evaluated before writing.
    Idempotent. Closes nothing while the flag is off (read once per run). Returns
    how many it closed; the moderators get one summary of the lifts among them."""
    now = _now(now)
    if not assets_enabled():
        return 0
    due = Issue.objects.filter(
        severity=IssueSeverity.BLOCKS_USE,
        state=IssueState.FIX_REPORTED,
        confirmed_at__isnull=True,
        first_working_at__lte=now - timedelta(hours=lifecycle.QUIET_CLOSE_HOURS),
    ).values_list("asset_id", flat=True)
    closed: list[uuid.UUID] = []
    for asset_id in list(due):
        with transaction.atomic():
            _lock(LOCK_ASSET, asset_id)
            if issue_id := _apply_due_close(asset_id, True, now):
                closed.append(issue_id)
    if closed:
        transaction.on_commit(
            lambda: alerts.queue_quiet_close_summary(closed), robust=True
        )
    return len(closed)
