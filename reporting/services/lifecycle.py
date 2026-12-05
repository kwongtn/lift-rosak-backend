"""Rules for station equipment issues: pure functions, no ORM, no Django.

One issue's log is its live entries, reports and votes together: the rules never ask
which table a row came from. `evaluate()` projects them into every derived `Issue`
field, the `Resolution` and the timeline phases. The other functions answer what the
write service (`faults.py`) and the readers ask: repeats, holds, stale moderator
closes, review, the tally, the automatic close and each unit's status code.

Ported from the rule prototype in the build notes (Appendix A). Phase 1a scope:
"cannot use" (`BLOCKS_USE`) issues only. The prototype's "usable" paths (`strict=False`:
the `ONE_RIDER` close, `EXPIRED` expiry and the `PROBLEM_REPORTED` status) are left out,
because nothing in phase 1a creates a usable issue; phase 2 adds them. Notes, limits,
ownership, team claims and combining issues belong to the service.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Protocol
from uuid import UUID

# Thresholds, equal to product spec 8.7 and served through `assetRules`. Starting
# values, not from a standard.
RIDERS_TO_CONFIRM = 2
# riders saying it works since the latest "broken"
RIDERS_TO_CLOSE = 2
# one other rider's "works" closes a one-report issue after this many quiet hours
QUIET_CLOSE_HOURS = 72
# the web's "Still broken?" prompt
NUDGE_DAYS_REPORTED = 3
NUDGE_DAYS_CONFIRMED = 7
# "Status unknown" after this long without an entry
UNKNOWN_DAYS_REPORTED = 14
UNKNOWN_DAYS_CONFIRMED = 30
# also: one "works" on a team-marked unit per rider per unit
REPEAT_HOURS = 12
UNDO_MINUTES = 15
# per rider per 24 hours; undone ones still count; moderators exempt
NEW_ISSUES_PER_DAY = 5
ENTRIES_PER_DAY = 60
# to clear another rider's report, or to flag
MIN_ACCOUNT_AGE_DAYS = 1
CLOSED_SHOWN_HOURS = 24
QUIET_CLOSE_SHOWN_DAYS = 7
REVIEW_AFTER_CLOSE_HOURS = 24
TEAM_MARK_REVIEW_DAYS = 14
# 1b
NOTE_MAX_LENGTH = 280
FLAGS_PER_DAY = 10
FLAG_ACCOUNTS_TO_HIDE = 2
# after a note of theirs is hidden, an account's notes are refused this long
NOTE_HOLD_HOURS = 24

# the escalator problem code in `operation.asset_classes`
STOPPED = "STOPPED"

# Whoever wrote a claim, only ever compared: an account's ID, or the random key that
# stands in for a deleted account.
RiderId = int | UUID


class EntryKind(StrEnum):
    # a "broken" report, or a "Still broken" vote
    BROKEN = "BROKEN"
    # an "It works now" report or vote
    WORKING = "WORKING"
    # the sweep's 72-hour close, dated when it fell due
    AUTO_RESOLVE = "AUTO_RESOLVE"
    DISMISS = "DISMISS"
    # "a removal would have closed this": never retracted, never returned by the API
    HOLD = "HOLD"


class IssueState(StrEnum):
    REPORTED = "REPORTED"
    CONFIRMED = "CONFIRMED"
    FIX_REPORTED = "FIX_REPORTED"
    RESOLVED = "RESOLVED"
    DISMISSED = "DISMISSED"


OPEN_STATES = frozenset(
    {IssueState.REPORTED, IssueState.CONFIRMED, IssueState.FIX_REPORTED}
)


class ResolutionKind(StrEnum):
    REPORTER = "REPORTER"
    RIDERS = "RIDERS"
    ONE_RIDER = "ONE_RIDER"  # phase 2
    STAFF = "STAFF"
    NO_OBJECTION = "NO_OBJECTION"
    EXPIRED = "EXPIRED"  # phase 2
    INVALID = "INVALID"
    DUPLICATE = "DUPLICATE"
    # no "broken" left after an undo or a removal
    WITHDRAWN = "WITHDRAWN"


DISMISS_REASONS = frozenset({ResolutionKind.INVALID, ResolutionKind.DUPLICATE})
# closes that a later "broken" or hold in the same log overrides; only a retraction
# or a merge puts one there
_PROVISIONAL = frozenset(
    {ResolutionKind.REPORTER, ResolutionKind.RIDERS, ResolutionKind.NO_OBJECTION}
)


class UnitStatusCode(StrEnum):
    TEAM_MAINTENANCE = "TEAM_MAINTENANCE"
    STATUS_UNKNOWN = "STATUS_UNKNOWN"
    MAYBE_BROKEN = "MAYBE_BROKEN"
    STOPPED_WALKABLE = "STOPPED_WALKABLE"
    BROKEN_CONFIRMED = "BROKEN_CONFIRMED"
    REPORTED_BROKEN = "REPORTED_BROKEN"
    CHECKED_WORKING = "CHECKED_WORKING"
    RIDERS_SAY_WORKS = "RIDERS_SAY_WORKS"
    REPORTER_SAYS_WORKS = "REPORTER_SAYS_WORKS"
    ONE_RIDER_SAYS_WORKS = "ONE_RIDER_SAYS_WORKS"
    # phase 2, usable issues only: never returned in phase 1a
    PROBLEM_REPORTED = "PROBLEM_REPORTED"
    NO_CURRENT_REPORTS = "NO_CURRENT_REPORTS"


@dataclass(frozen=True, kw_only=True)
class Entry:
    """One live row of an issue's log: a `Report` or a `Vote`.

    `id` is opaque and unique across both tables. `at` is `occurred_at`; `created`
    (when the row was written), then `id`, order entries that share it. `user_id` is
    None only for system and Django-admin rows (a deleted account's rows carry its
    key). The `from_*` and `is_dispute` facts are snapshots taken at write time;
    `is_dispute` marks a "broken" sent while the issue was FIX_REPORTED. `problem` is
    blank when the claim names none (lift votes). A DISMISS row carries its
    `dismiss_reason`, INVALID or DUPLICATE.
    """

    id: str
    at: datetime
    created: datetime
    kind: EntryKind
    user_id: RiderId | None = None
    from_moderator: bool = False
    from_new_account: bool = False
    is_dispute: bool = False
    problem: str = ""
    dismiss_reason: ResolutionKind | None = None

    def __post_init__(self) -> None:
        # a stored value arrives as a plain string: make it the member, or refuse it
        object.__setattr__(self, "kind", EntryKind(self.kind))
        if self.dismiss_reason is not None:
            reason = ResolutionKind(self.dismiss_reason)
            object.__setattr__(self, "dismiss_reason", reason)
        claim = self.kind in (EntryKind.BROKEN, EntryKind.WORKING)
        if claim and self.user_id is None and not self.from_moderator:
            raise ValueError(f"entry {self.id}: a rider's claim needs user_id")
        dismiss = self.kind is EntryKind.DISMISS
        if dismiss != (self.dismiss_reason in DISMISS_REASONS):
            raise ValueError(f"entry {self.id}: only a DISMISS has a dismiss reason")


@dataclass
class Phase:
    """One stretch of an open state on the timeline. `broken_count` includes
    moderators; `works_count` includes claims that changed nothing (a new account's);
    `riders` said "broken" in it."""

    state: IssueState
    started_at: datetime
    ended_at: datetime | None = None
    broken_count: int = 0
    works_count: int = 0
    riders: set[RiderId] = field(default_factory=set)

    @property
    def rider_count(self) -> int:
        return len(self.riders)


@dataclass
class Evaluation:
    """Everything one issue's live entries decide. An empty log means withdrawn.

    `resolves` holds the live "broken" entries a resolution closes. `problem` comes
    from the latest "broken" that names one. `last_entry_at` is the latest claim that
    took effect. `first_working_at` is the first counted "works" since the latest
    "broken" or hold. `riders` are the non-moderators with a "broken";
    `broken_report_count` counts their "broken" reports and votes. `said` maps a rider
    to their latest claim that took effect; `counted` holds the riders whose "works"
    count towards closing.
    """

    state: IssueState = IssueState.DISMISSED
    resolution: ResolutionKind | None = ResolutionKind.WITHDRAWN
    resolves: tuple[str, ...] = ()
    problem: str = ""
    opened_at: datetime | None = None
    last_broken_at: datetime | None = None
    last_entry_at: datetime | None = None
    confirmed_at: datetime | None = None
    first_working_at: datetime | None = None
    closed_at: datetime | None = None
    held_at: datetime | None = None
    riders: set[RiderId] = field(default_factory=set)
    broken_report_count: int = 0
    phases: list[Phase] = field(default_factory=list)
    said: dict[RiderId, EntryKind] = field(default_factory=dict)
    counted: set[RiderId] = field(default_factory=set)

    @property
    def rider_count(self) -> int:
        return len(self.riders)

    @property
    def is_open(self) -> bool:
        return self.state in OPEN_STATES


def _order(entry: Entry) -> tuple[datetime, datetime, str]:
    return entry.at, entry.created, entry.id


def _rider(entry: Entry) -> RiderId | None:
    """The rider a claim counts for; None for moderators and system rows."""
    return None if entry.from_moderator else entry.user_id


def _close(ev: Evaluation, kind: ResolutionKind, at: datetime) -> None:
    ev.state, ev.resolution, ev.closed_at = IssueState.RESOLVED, kind, at


def _reopen(ev: Evaluation, closed_at: datetime) -> None:
    """An earlier close did not hold: a later "broken" or hold overrides it."""
    ev.state = IssueState.FIX_REPORTED
    if ev.phases[-1].state is IssueState.FIX_REPORTED:
        ev.phases[-1].ended_at = None
    else:
        ev.phases.append(Phase(IssueState.FIX_REPORTED, closed_at))
    ev.resolution = ev.closed_at = None


def _apply_broken(ev: Evaluation, brokers: set[RiderId | None], entry: Entry) -> None:
    ev.problem = entry.problem or ev.problem
    brokers.add(entry.user_id)
    rider = _rider(entry)
    if rider is not None:
        ev.riders.add(rider)
        ev.said[rider] = EntryKind.BROKEN
        ev.broken_report_count += 1
    confirms = entry.from_moderator or len(brokers) >= RIDERS_TO_CONFIRM
    if ev.confirmed_at is None and confirms:
        ev.confirmed_at = entry.at
    if ev.opened_at is None:
        ev.opened_at = entry.at
    ev.last_broken_at = ev.last_entry_at = entry.at
    ev.counted.clear()
    ev.first_working_at = None
    ev.resolution = None
    ev.state = IssueState.CONFIRMED if ev.confirmed_at else IssueState.REPORTED


def _apply_hold(ev: Evaluation, entry: Entry) -> None:
    """Held open after a removal or merge: earlier "works" stop counting."""
    ev.counted.clear()
    ev.first_working_at = None
    ev.held_at = entry.at
    ev.state = IssueState.CONFIRMED if ev.confirmed_at else IssueState.REPORTED


def _apply_working(ev: Evaluation, brokers: set[RiderId | None], entry: Entry) -> None:
    rider = _rider(entry)
    if rider is not None and entry.from_new_account and brokers != {rider}:
        return  # too new to clear another rider's report: shown, changes nothing
    ev.last_entry_at = entry.at
    if ev.first_working_at is None:
        ev.first_working_at = entry.at
    if rider is None:
        _close(ev, ResolutionKind.STAFF, entry.at)
        return
    ev.said[rider] = EntryKind.WORKING
    if ev.confirmed_at is None and brokers == {rider}:
        _close(ev, ResolutionKind.REPORTER, entry.at)
        return
    ev.counted.add(rider)
    if len(ev.counted) >= RIDERS_TO_CLOSE:
        _close(ev, ResolutionKind.RIDERS, entry.at)
    else:
        ev.state = IssueState.FIX_REPORTED


def _record(ev: Evaluation, entry: Entry, before: IssueState) -> None:
    """Timeline: a new phase on each change of open state; the claim counted in it."""
    if ev.state is not before and ev.state in OPEN_STATES:
        if ev.phases:
            ev.phases[-1].ended_at = entry.at
        ev.phases.append(Phase(ev.state, entry.at))
    if entry.kind is EntryKind.BROKEN:
        phase = ev.phases[-1]
        phase.broken_count += 1
        rider = _rider(entry)
        if rider is not None:
            phase.riders.add(rider)
    elif entry.kind is EntryKind.WORKING:
        ev.phases[-1].works_count += 1
    if ev.state not in OPEN_STATES and before in OPEN_STATES:
        ev.phases[-1].ended_at = entry.at


def evaluate(entries: Iterable[Entry]) -> Evaluation:
    """Project one issue's live entries (retracted rows left out) into its fields.

    Entries are ordered by time, then creation order, then id, so the result never
    depends on the order they were loaded in.
    """
    ev = Evaluation()
    # everyone who said "broken", moderators included
    brokers: set[RiderId | None] = set()
    broken_ids: list[str] = []
    for entry in sorted(entries, key=_order):
        if ev.opened_at is None:
            if entry.kind is not EntryKind.BROKEN:
                continue  # nothing is open before the first "broken"
        elif ev.state is IssueState.DISMISSED:
            continue
        elif ev.state is IssueState.RESOLVED:
            reopens = entry.kind in (EntryKind.BROKEN, EntryKind.HOLD)
            closed_at = ev.closed_at
            if not reopens or ev.resolution not in _PROVISIONAL or closed_at is None:
                continue
            _reopen(ev, closed_at)
        before = ev.state
        if entry.kind is EntryKind.BROKEN:
            _apply_broken(ev, brokers, entry)
            broken_ids.append(entry.id)
        elif entry.kind is EntryKind.HOLD:
            _apply_hold(ev, entry)
        elif entry.kind is EntryKind.WORKING:
            _apply_working(ev, brokers, entry)
        elif entry.kind is EntryKind.AUTO_RESOLVE:
            # closes only what is due: never on a row dated before it fell due
            due = auto_close_due(ev)
            if due is not None and due <= entry.at:
                _close(ev, ResolutionKind.NO_OBJECTION, entry.at)
        elif entry.kind is EntryKind.DISMISS:
            ev.state, ev.closed_at = IssueState.DISMISSED, entry.at
            ev.resolution = entry.dismiss_reason
        _record(ev, entry, before)
    if ev.resolution not in (None, ResolutionKind.WITHDRAWN):
        ev.resolves = tuple(broken_ids)
    return ev


def side(ev: Evaluation, user_id: RiderId) -> EntryKind | None:
    """The vote button a rider is counted on (`mySide`); None if they never voted or
    their claim no longer counts."""
    if ev.said.get(user_id) is EntryKind.BROKEN:
        return EntryKind.BROKEN
    return EntryKind.WORKING if user_id in ev.counted else None


def tally(ev: Evaluation) -> tuple[int, int]:
    """(`stillBrokenCount`, `worksCount`): riders whose latest counted claim is
    "broken", and the "works" counting towards closing since the latest "broken".
    Moderators are in neither."""
    sides = [side(ev, rider) for rider in ev.said]
    return sides.count(EntryKind.BROKEN), sides.count(EntryKind.WORKING)


def auto_close_due(ev: Evaluation) -> datetime | None:
    """When the sweep closes this issue (`NO_OBJECTION`): 72 quiet hours after the
    first counted "works", only if never confirmed. Silence closes nothing else."""
    fixing = ev.state is IssueState.FIX_REPORTED
    if not fixing or ev.confirmed_at is not None or ev.first_working_at is None:
        return None
    return ev.first_working_at + timedelta(hours=QUIET_CLOSE_HOURS)


def is_new_account(first_seen: datetime, at: datetime) -> bool:
    """`from_new_account`: first seen here less than a day before `at`."""
    return at - first_seen < timedelta(days=MIN_ACCOUNT_AGE_DAYS)


def can_undo(entry_at: datetime, now: datetime) -> bool:
    """Undo works for 15 minutes. The service also checks the entry is the caller's."""
    return now - entry_at <= timedelta(minutes=UNDO_MINUTES)


def is_repeat(entries: Sequence[Entry], new: Entry) -> bool:
    """Product spec 8.1 rule 9: True when `new`, a claim about to join the open issue
    whose live entries are `entries`, adds nothing (`ALREADY_SENT`, nothing written).

    A "broken" counts once per 12 hours, and again at once after anyone's "works" or
    with a different problem. A "works" counts once since the latest "broken" or
    hold; a new account's ignored "works" may be said again once the account is a day
    old. Moderators are never limited.
    """
    if new.from_moderator or new.user_id is None:
        return False
    if new.kind is EntryKind.BROKEN:
        mine = [
            e.at
            for e in entries
            if e.kind is EntryKind.BROKEN and e.user_id == new.user_id
        ]
        if not mine:
            return False
        last = max(mine)
        works_since = any(e.kind is EntryKind.WORKING and e.at >= last for e in entries)
        # shortcut: compares with the issue's problem, as the prototype does; phase 2
        # (HANDRAIL beside STOPPED) must compare with the rider's own last entry
        return (
            new.at - last < timedelta(hours=REPEAT_HOURS)
            and (not new.problem or new.problem == evaluate(entries).problem)
            and not works_since
        )
    if new.kind is EntryKind.WORKING:
        ev = evaluate(entries)
        if ev.last_broken_at is None:
            return False
        since = max(ev.last_broken_at, ev.held_at or ev.last_broken_at)
        return any(
            e.kind is EntryKind.WORKING
            and e.user_id == new.user_id
            and e.at >= since
            and (new.from_new_account or not e.from_new_account)
            for e in entries
        )
    return False


def is_stale_close(ev: Evaluation, seen_last_broken_at: datetime) -> bool:
    """Rule 12: refuse a moderator's close or dismiss (`CHANGED`) when a newer
    "broken" arrived after their screen showed the issue. The service also refuses
    when the open issue is a different one."""
    return ev.last_broken_at is not None and ev.last_broken_at > seen_last_broken_at


def needs_hold(ev: Evaluation, at: datetime) -> bool:
    """Rule 8: an issue open before an undo, removal or merge, evaluated after it,
    gets a `HOLD` row at `at` if it would now be closed or overdue. With no "broken"
    left it is withdrawn instead, without a hold."""
    due = auto_close_due(ev)
    return ev.state is IssueState.RESOLVED or (due is not None and due <= at)


def needs_review(
    entries: Sequence[Entry],
    reviewed_at: datetime | None,
    previous_closed_at: datetime | None,
) -> bool:
    """Rule 14: two disputes or a hold row since the last review; or, never
    reviewed, it opened within 24 hours of the unit's previous resolved issue
    closing (`previous_closed_at`)."""
    recent = [e for e in entries if reviewed_at is None or e.at > reviewed_at]
    disputes = sum(e.kind is EntryKind.BROKEN and e.is_dispute for e in recent)
    if disputes >= 2 or any(e.kind is EntryKind.HOLD for e in recent):
        return True
    if reviewed_at is not None or previous_closed_at is None:
        return False
    opened_at = evaluate(entries).opened_at
    window = timedelta(hours=REVIEW_AFTER_CLOSE_HOURS)
    return opened_at is not None and opened_at - previous_closed_at < window


class IssueFacts(Protocol):
    """What the status code reads from one issue: an `Evaluation`, or a stored
    `Issue` together with its resolution kind."""

    @property
    def state(self) -> str: ...
    @property
    def resolution(self) -> str | None: ...
    @property
    def problem(self) -> str: ...
    @property
    def confirmed_at(self) -> datetime | None: ...
    @property
    def last_entry_at(self) -> datetime | None: ...
    @property
    def closed_at(self) -> datetime | None: ...


_SHOWN = timedelta(hours=CLOSED_SHOWN_HOURS)
_CLOSE_CODES: dict[str, tuple[UnitStatusCode, timedelta]] = {
    ResolutionKind.STAFF: (UnitStatusCode.CHECKED_WORKING, _SHOWN),
    ResolutionKind.RIDERS: (UnitStatusCode.RIDERS_SAY_WORKS, _SHOWN),
    ResolutionKind.REPORTER: (UnitStatusCode.REPORTER_SAYS_WORKS, _SHOWN),
    ResolutionKind.NO_OBJECTION: (
        UnitStatusCode.ONE_RIDER_SAYS_WORKS,
        timedelta(days=QUIET_CLOSE_SHOWN_DAYS),
    ),
}


def _open_status(issue: IssueFacts, now: datetime) -> UnitStatusCode:
    days = UNKNOWN_DAYS_CONFIRMED if issue.confirmed_at else UNKNOWN_DAYS_REPORTED
    last = issue.last_entry_at
    if last is not None and now - last >= timedelta(days=days):
        return UnitStatusCode.STATUS_UNKNOWN
    if issue.state == IssueState.FIX_REPORTED:
        return UnitStatusCode.MAYBE_BROKEN
    if issue.problem == STOPPED:
        return UnitStatusCode.STOPPED_WALKABLE
    if issue.state == IssueState.CONFIRMED:
        return UnitStatusCode.BROKEN_CONFIRMED
    return UnitStatusCode.REPORTED_BROKEN


def unit_status(
    now: datetime, issues: Iterable[IssueFacts], team_marked: bool = False
) -> UnitStatusCode:
    """One unit's status code (product spec 9.1), checked top to bottom: the team
    mark, then the open issue, then a close recent enough to show.

    `issues` are the unit's `BLOCKS_USE` issues; the open one and those resolved in
    the last 7 days are enough. A read may lag the hourly sweep by up to an hour.
    """
    if team_marked:
        return UnitStatusCode.TEAM_MAINTENANCE
    latest: tuple[datetime, UnitStatusCode, timedelta] | None = None
    for issue in issues:
        if issue.state in OPEN_STATES:
            return _open_status(issue, now)
        shown = _CLOSE_CODES.get(issue.resolution or "")
        closed_at = issue.closed_at
        if issue.state != IssueState.RESOLVED or not shown or closed_at is None:
            continue
        if latest is None or closed_at > latest[0]:
            latest = (closed_at, *shown)
    if latest is not None and now - latest[0] < latest[2]:
        return latest[1]
    return UnitStatusCode.NO_CURRENT_REPORTS


_OUT = frozenset({UnitStatusCode.TEAM_MAINTENANCE, UnitStatusCode.BROKEN_CONFIRMED})
_MAYBE = frozenset(
    {
        UnitStatusCode.STATUS_UNKNOWN,
        UnitStatusCode.REPORTED_BROKEN,
        UnitStatusCode.MAYBE_BROKEN,
    }
)


def banner_counts(step_free_codes: Iterable[str]) -> tuple[int, int] | None:
    """The station banner: (lifts out of service, lifts that may not work), or None
    when there is no banner. Pass only step-free units' codes (`AssetClass.step_free`;
    lifts in phase 1a), so an escalator never raises it."""
    codes = list(step_free_codes)
    out = sum(code in _OUT for code in codes)
    maybe = sum(code in _MAYBE for code in codes)
    return (out, maybe) if out or maybe else None
