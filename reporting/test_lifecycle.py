"""Tests for the station equipment rules (`reporting/services/lifecycle.py`) and the
class registry (`operation/asset_classes.py`).

`SimpleTestCase`s: the rules touch no database. `Unit` below is a small in-memory stand-in for the write service (`reporting/services/faults.py`): it keeps
each issue's rows, retracted or not, and decides only through the pure rules, in the order
build notes 5.1, 5.2 and 5.4 give. Phase 1a: "cannot use" issues only.
"""

import itertools
import random
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, TypeVar

from django.test import SimpleTestCase

from operation.asset_classes import REGISTRY
from operation.enums import AssetType
from reporting.services.lifecycle import (
    CLOSED_SHOWN_HOURS,
    ENTRIES_PER_DAY,
    FLAG_ACCOUNTS_TO_HIDE,
    FLAGS_PER_DAY,
    MIN_ACCOUNT_AGE_DAYS,
    NEW_ISSUES_PER_DAY,
    NOTE_MAX_LENGTH,
    NUDGE_DAYS_CONFIRMED,
    NUDGE_DAYS_REPORTED,
    OPEN_STATES,
    QUIET_CLOSE_HOURS,
    QUIET_CLOSE_SHOWN_DAYS,
    REPEAT_HOURS,
    REVIEW_AFTER_CLOSE_HOURS,
    RIDERS_TO_CLOSE,
    RIDERS_TO_CONFIRM,
    STOPPED,
    TEAM_MARK_REVIEW_DAYS,
    UNDO_MINUTES,
    UNKNOWN_DAYS_CONFIRMED,
    UNKNOWN_DAYS_REPORTED,
    Entry,
    EntryKind,
    Evaluation,
    IssueState,
    ResolutionKind,
    UnitStatusCode,
    auto_close_due,
    banner_counts,
    can_undo,
    evaluate,
    is_new_account,
    is_repeat,
    is_stale_close,
    needs_hold,
    needs_review,
    side,
    tally,
    unit_status,
)

BROKEN = EntryKind.BROKEN
WORKING = EntryKind.WORKING
HOLD = EntryKind.HOLD
T0 = datetime(2026, 12, 1, 8, 0)
DAY = 24  # hours
ESTABLISHED = T0 - timedelta(days=30)

_ids = itertools.count(1)
V = TypeVar("V")


def at(hours: float) -> datetime:
    return T0 + timedelta(hours=hours)


def must(value: V | None) -> V:
    if value is None:
        raise AssertionError("expected a value, got None")
    return value


# -- the stand-in service ----------------------------------------------------------------


@dataclass(frozen=True)
class User:
    id: int
    created: datetime
    moderator: bool = False


class Refused(Exception):
    pass


def make_entry(
    when: datetime,
    kind: EntryKind,
    user: User | None = None,
    *,
    problem: str = "",
    dispute: bool = False,
    reason: ResolutionKind | None = None,
) -> Entry:
    """A row as the service would write it, with the facts snapshotted at write time."""
    n = next(_ids)
    return Entry(
        id=f"e{n}",
        at=when,
        created=T0 + timedelta(microseconds=n),
        kind=kind,
        user_id=user.id if user else None,
        from_moderator=bool(user and user.moderator),
        from_new_account=bool(user and is_new_account(user.created, when)),
        is_dispute=dispute,
        problem=problem,
        dismiss_reason=reason,
    )


@dataclass(eq=False)
class Fault:
    """One issue's log: rows are only appended or retracted, never rewritten."""

    rows: list[Entry] = field(default_factory=list)
    retracted: set[str] = field(default_factory=set)
    _cache: tuple[object, Evaluation] | None = None

    def live(self) -> list[Entry]:
        return [e for e in self.rows if e.id not in self.retracted]

    def ev(self) -> Evaluation:
        key = (len(self.rows), frozenset(self.retracted))
        if self._cache is None or self._cache[0] != key:
            self._cache = (key, evaluate(self.live()))
        return self._cache[1]

    def drop_auto(self) -> None:
        """Automatic closes are derived from the entries; hold rows stay for good."""
        auto = (e.id for e in self.rows if e.kind is EntryKind.AUTO_RESOLVE)
        self.retracted.update(auto)


class Unit:
    """The write service for one unit: one open "cannot use" issue at most."""

    def __init__(self, kind: str = "LIFT") -> None:
        self.kind = kind
        self.team_marked = False
        self.faults: list[Fault] = []

    # reads
    def open_faults(self) -> list[Fault]:
        return [f for f in self.faults if f.ev().state in OPEN_STATES]

    def open_fault(self) -> Fault | None:
        found = self.open_faults()
        return found[0] if found else None

    def holder(self, entry: Entry) -> Fault | None:
        return next((f for f in self.faults if entry in f.rows), None)

    def sweep(self, now: datetime) -> None:
        for f in self.faults:
            due = auto_close_due(f.ev())
            if due is not None and now >= due:
                f.rows.append(make_entry(due, EntryKind.AUTO_RESOLVE))

    def status(self, now: datetime) -> UnitStatusCode:
        self.sweep(now)
        evs = [f.ev() for f in self.faults]
        return unit_status(now, evs, team_marked=self.team_marked)

    # writes
    def broken(self, when: datetime, user: User, problem: str = "") -> Entry | None:
        self.sweep(when)
        fault = self.open_fault()
        if fault is None:
            fault = Fault()
            self.faults.append(fault)
        live = fault.live()
        dispute = bool(live) and fault.ev().state is IssueState.FIX_REPORTED
        new = make_entry(when, BROKEN, user, problem=problem, dispute=dispute)
        if is_repeat(live, new):
            return None
        fault.rows.append(new)
        return new

    def working(
        self, when: datetime, user: User, seen: datetime | None = None
    ) -> Entry | None:
        self.sweep(when)
        fault = self.open_fault()
        if fault is None:
            return None  # nothing open: CHANGED, nothing written
        if seen is not None and is_stale_close(fault.ev(), seen):
            raise Refused("changed")
        new = make_entry(when, WORKING, user)
        if is_repeat(fault.live(), new):
            return None
        fault.rows.append(new)
        return new

    def dismiss(
        self,
        when: datetime,
        moderator: User,
        seen: datetime | None = None,
        reason: ResolutionKind = ResolutionKind.INVALID,
    ) -> Entry | None:
        self.sweep(when)
        fault = self.open_fault()
        if fault is None:
            return None
        if seen is not None and is_stale_close(fault.ev(), seen):
            raise Refused("changed")
        new = make_entry(when, EntryKind.DISMISS, moderator, reason=reason)
        fault.rows.append(new)
        return new

    def _hold(self, when: datetime, were_open: list[Fault]) -> None:
        """A removal or merge never closes an open issue that still has a "broken"."""
        for f in self.faults:
            if f in were_open and needs_hold(f.ev(), when):
                f.rows.append(make_entry(when, HOLD))

    def _join(self, were_open: list[Fault]) -> None:
        """Two open issues about one unit become one log, so no report is lost."""
        found = self.open_faults()
        if len(found) > 1:
            keep = found[0]
            for f in found[1:]:
                keep.rows.extend(f.rows)
                keep.retracted |= f.retracted
                self.faults.remove(f)
            keep.drop_auto()
            were_open.append(keep)

    def undo(self, when: datetime, entry: Entry) -> None:
        self.sweep(when)
        if not can_undo(entry.at, when):
            raise Refused("too late")
        fault = must(self.holder(entry))
        were_open = self.open_faults()
        before = set(fault.retracted)
        fault.retracted.add(entry.id)
        fault.drop_auto()
        if len(self.open_faults()) > 1:
            fault.retracted = before
            raise Refused("this unit already has a newer report")
        self._hold(when, were_open)
        self.sweep(when)

    def retract_all(self, when: datetime, user: User) -> None:
        self.sweep(when)
        were_open = self.open_faults()
        for f in self.faults:
            mine = [e.id for e in f.live() if e.user_id == user.id]
            if mine:
                f.retracted.update(mine)
                f.drop_auto()
        self._hold(when, were_open)
        self._join(were_open)
        self._hold(when, were_open)
        self.sweep(when)

    def merge_in(self, when: datetime, other: "Unit") -> None:
        self.sweep(when)
        other.sweep(when)
        self.faults.extend(other.faults)
        other.faults = []
        self.faults.sort(key=lambda f: min(e.at for e in f.rows))
        were_open = self.open_faults()
        self._join(were_open)
        self._hold(when, were_open)
        self.sweep(when)


def station_banner(units: list[Unit], now: datetime) -> tuple[int, int] | None:
    steps_free = (u for u in units if REGISTRY[u.kind].step_free)
    return banner_counts(u.status(now) for u in steps_free)


def people() -> dict[str, User]:
    new = T0 - timedelta(hours=1)
    return {
        "a": User(1, ESTABLISHED),
        "b": User(2, ESTABLISHED),
        "c": User(3, ESTABLISHED),
        "d": User(7, ESTABLISHED),
        "e": User(4, ESTABLISHED),
        "n1": User(5, new),
        "n2": User(6, new),
        "mod": User(9, ESTABLISHED, moderator=True),
    }


def hours(text: str) -> float:
    """'0.5' is hours, '6d' is days."""
    return float(text[:-1]) * DAY if text.endswith("d") else float(text)


def run_steps(unit: Unit, steps: str) -> list[Entry | None]:
    """Run claims written like the build notes table: 'a broken 0; b works 1'."""
    users = people()
    out = []
    for step in steps.split(";"):
        who, what, when = step.split()
        claim = unit.broken if what == "broken" else unit.working
        out.append(claim(at(hours(when)), users[who]))
    return out


# -- rule cases (build notes section 13) -------------------------------------------------

# name | entries (who, what, when in hours or days) | looked at | issues | status code
CASES = """
1 rider | a broken 0 | 1 | REPORTED | REPORTED_BROKEN
same rider next day | a broken 0; a broken 25 | 26 | REPORTED | REPORTED_BROKEN
2 riders | a broken 0; b broken 1 | 2 | CONFIRMED | BROKEN_CONFIRMED
moderator alone | mod broken 0 | 1 | CONFIRMED | BROKEN_CONFIRMED
reporter says working | a broken 0; a works 1 | 2 | RESOLVED (REPORTER) | REPORTER_SAYS_WORKS
single + other working, 72h | a broken 0; b works 1 | 74 | RESOLVED (NO_OBJECTION) | ONE_RIDER_SAYS_WORKS
...six days later | a broken 0; b works 1 | 6d | RESOLVED (NO_OBJECTION) | ONE_RIDER_SAYS_WORKS
...eleven days later | a broken 0; b works 1 | 11d | RESOLVED (NO_OBJECTION) | NO_CURRENT_REPORTS
confirmed + 1 working, 8d | a broken 0; b broken 1; c works 2 | 8d | FIX_REPORTED | MAYBE_BROKEN
confirmed + 1 working, 31d | a broken 0; b broken 1; c works 2 | 32d | FIX_REPORTED | STATUS_UNKNOWN
confirmed + same rider twice | a broken 0; b broken 1; c works 2; c works 3 | 4 | FIX_REPORTED | MAYBE_BROKEN
confirmed + 2 established | a broken 0; b broken 1; c works 2; e works 3 | 4 | RESOLVED (RIDERS) | RIDERS_SAY_WORKS
confirmed + 2 new accounts | a broken 0; b broken 1; n1 works 2; n2 works 3 | 4 | CONFIRMED | BROKEN_CONFIRMED
one report + 2 new accounts | a broken 0; n1 works 1; n2 works 2 | 3 | REPORTED | REPORTED_BROKEN
one report + 1 new account, 74h | a broken 0; n1 works 1 | 74 | REPORTED | REPORTED_BROKEN
new reporter clears own report | n1 broken 0; n1 works 0.5 | 1 | RESOLVED (REPORTER) | REPORTER_SAYS_WORKS
confirmed + new + 1 established | a broken 0; b broken 1; n1 works 2; c works 3 | 4 | FIX_REPORTED | MAYBE_BROKEN
moderator clears | a broken 0; b broken 1; mod works 2 | 3 | RESOLVED (STAFF) | CHECKED_WORKING
broken after resolve | a broken 0; b broken 1; c works 2; e works 3; a broken 5 | 6 | RESOLVED (RIDERS); REPORTED | REPORTED_BROKEN
second rider disputes a single report | a broken 0; b works 1; c broken 2 | 3 | CONFIRMED | BROKEN_CONFIRMED
reporter disputes | a broken 0; b works 1; a broken 2 | 3 | REPORTED | REPORTED_BROKEN
dispute | a broken 0; b broken 1; c works 2; a broken 3 | 4 | CONFIRMED | BROKEN_CONFIRMED
broken again after another works | a broken 0; b works 1; a broken 2; b works 3; a broken 4 | 80 | REPORTED | REPORTED_BROKEN
confirmed, a year silent | a broken 0; b broken 1 | 365d | CONFIRMED | STATUS_UNKNOWN
working with nothing open | a works 0 | 1 | none | NO_CURRENT_REPORTS
"""


def parse_issue(text: str) -> tuple[str, str | None]:
    state, _, how = text.partition(" (")
    return state, how.rstrip(")") or None


class RuleCaseTests(SimpleTestCase):
    def test_rule_cases(self) -> None:
        rows = [line.split(" | ") for line in CASES.strip().splitlines()]
        self.assertEqual(len(rows), 25)
        for name, steps, look, issues, code in rows:
            with self.subTest(name):
                unit = Unit()
                run_steps(unit, steps)
                self.assertEqual(unit.status(at(hours(look))), code)
                got = [(f.ev().state, f.ev().resolution) for f in unit.faults]
                want = [] if issues == "none" else issues.split("; ")
                self.assertEqual(got, [parse_issue(i) for i in want])

    def test_ignored_and_counted_claims_in_the_table(self) -> None:
        written = run_steps(Unit(), "a broken 0; b broken 1; c works 2; c works 3")
        self.assertEqual([e is None for e in written], [False, False, False, True])
        self.assertEqual(run_steps(Unit(), "a works 0"), [None])  # writes nothing
        written = run_steps(Unit(), "a broken 0; b works 1; a broken 2; b works 3")
        self.assertNotIn(None, written)


# -- further cases -----------------------------------------------------------------------


class FurtherCaseTests(SimpleTestCase):
    def setUp(self) -> None:
        self.u = people()

    def test_team_mark_shows_first_and_leaves_the_issue_alone(self) -> None:
        unit = Unit()
        run_steps(unit, "a broken 0; b broken 1")
        unit.team_marked = True
        self.assertEqual(unit.status(at(2)), UnitStatusCode.TEAM_MAINTENANCE)
        self.assertEqual(unit.faults[0].ev().state, IssueState.CONFIRMED)
        unit.team_marked = False
        self.assertEqual(unit.status(at(2)), UnitStatusCode.BROKEN_CONFIRMED)
        clean = Unit()
        clean.team_marked = True
        self.assertEqual(clean.status(at(0)), UnitStatusCode.TEAM_MAINTENANCE)
        green = Unit()
        run_steps(green, "a broken 0; mod works 1")
        green.team_marked = True
        self.assertEqual(green.status(at(2)), UnitStatusCode.TEAM_MAINTENANCE)

    def test_escalator_latest_problem_wins(self) -> None:
        unit = Unit("ESCALATOR")
        unit.broken(at(0), self.u["a"], "STOPPED")
        self.assertEqual(unit.status(at(0.5)), UnitStatusCode.STOPPED_WALKABLE)
        unit.broken(at(1), self.u["b"], "CLOSED_OFF")
        self.assertEqual(unit.faults[0].ev().problem, "CLOSED_OFF")
        self.assertEqual(unit.status(at(1.5)), UnitStatusCode.BROKEN_CONFIRMED)
        unit.broken(at(2), self.u["c"], "")  # a vote naming no problem keeps it
        self.assertEqual(unit.faults[0].ev().problem, "CLOSED_OFF")
        unit.broken(at(3), self.u["e"], "STOPPED")
        self.assertEqual(unit.status(at(3.5)), UnitStatusCode.STOPPED_WALKABLE)
        unit.working(at(4), self.u["a"])
        self.assertEqual(unit.status(at(4.5)), UnitStatusCode.MAYBE_BROKEN)

    def test_an_old_stopped_escalator_is_status_unknown(self) -> None:
        unit = Unit("ESCALATOR")
        unit.broken(at(0), self.u["a"], "STOPPED")
        look = at(UNKNOWN_DAYS_REPORTED * DAY)
        self.assertEqual(unit.status(look), UnitStatusCode.STATUS_UNKNOWN)

    def test_undo_within_the_window(self) -> None:
        unit = Unit()
        unit.broken(at(0), self.u["a"])
        vote = must(unit.broken(at(0.05), self.u["b"]))
        self.assertEqual(unit.faults[0].ev().state, IssueState.CONFIRMED)
        unit.undo(at(0.1), vote)
        ev = unit.faults[0].ev()
        self.assertEqual(ev.state, IssueState.REPORTED)  # its confirmation goes with it
        self.assertIsNone(ev.confirmed_at)

    def test_undo_too_late_is_refused(self) -> None:
        unit = Unit()
        first = must(unit.broken(at(0), self.u["a"]))
        with self.assertRaises(Refused):
            unit.undo(at(0) + timedelta(minutes=UNDO_MINUTES, seconds=1), first)
        unit.undo(at(0) + timedelta(minutes=UNDO_MINUTES), first)  # still in time
        self.assertEqual(unit.faults[0].ev().resolution, ResolutionKind.WITHDRAWN)

    def test_undo_that_would_make_two_open_issues_is_refused(self) -> None:
        unit = Unit()
        unit.broken(at(0), self.u["a"])
        fixed = must(unit.working(at(0.05), self.u["a"]))
        unit.broken(at(0.1), self.u["b"])
        self.assertEqual([f.ev().state for f in unit.faults], ["RESOLVED", "REPORTED"])
        with self.assertRaises(Refused):
            unit.undo(at(0.15), fixed)
        self.assertEqual([f.ev().state for f in unit.faults], ["RESOLVED", "REPORTED"])
        self.assertIn(fixed, unit.faults[0].live())

    def test_opener_undoing_after_a_second_rider_voted(self) -> None:
        unit = Unit()
        opener = must(unit.broken(at(0), self.u["a"]))
        unit.broken(at(0.1), self.u["b"])
        unit.undo(at(0.2), opener)
        ev = unit.faults[0].ev()
        self.assertEqual(ev.state, IssueState.REPORTED)
        self.assertEqual(ev.riders, {2})
        self.assertEqual(ev.opened_at, at(0.1))
        self.assertEqual(tally(ev), (1, 0))
        self.assertEqual(side(ev, 2), BROKEN)
        self.assertIsNone(side(ev, 1))

    def test_retract_all_combines_two_open_issues(self) -> None:
        unit = Unit()
        x, y = User(11, ESTABLISHED), User(12, ESTABLISHED)
        unit.broken(at(0), self.u["a"])
        unit.working(at(1), x)
        unit.working(at(2), y)  # two riders close an unconfirmed issue
        unit.broken(at(3), self.u["b"])  # a new issue
        self.assertEqual([f.ev().state for f in unit.faults], ["RESOLVED", "REPORTED"])
        unit.retract_all(at(4), y)  # the first reopens: the two become one
        self.assertEqual(len(unit.faults), 1)
        ev = unit.faults[0].ev()
        self.assertEqual(ev.state, IssueState.CONFIRMED)
        self.assertEqual(ev.riders, {1, 2})
        self.assertEqual(ev.opened_at, at(0))

    def test_merge_combines_two_open_issues(self) -> None:
        target, source = Unit(), Unit()
        target.broken(at(0), self.u["a"])
        source.broken(at(1), self.u["b"])
        target.merge_in(at(2), source)
        self.assertEqual(source.faults, [])
        self.assertEqual(len(target.faults), 1)
        self.assertEqual(target.faults[0].ev().state, IssueState.CONFIRMED)

    def test_merge_holds_an_issue_open(self) -> None:
        target, source = Unit(), Unit()
        run_steps(target, "a broken 0; c works 1")
        run_steps(source, "b broken 0.5; e works 2")
        target.merge_in(at(3), source)  # c and e together would close it
        self.assertEqual(len(target.faults), 1)
        ev = target.faults[0].ev()
        self.assertEqual(ev.state, IssueState.CONFIRMED)
        self.assertEqual((ev.held_at, ev.riders), (at(3), {1, 2}))

    def test_removal_never_closes_an_issue_that_still_has_a_broken(self) -> None:
        unit = Unit()
        run_steps(unit, "a broken 0; c works 1; b broken 1.5; d works 2")
        self.assertEqual(unit.faults[0].ev().state, IssueState.FIX_REPORTED)
        # without b, c and d would close it: it is held open instead
        unit.retract_all(at(3), self.u["b"])
        ev = unit.faults[0].ev()
        self.assertEqual(ev.state, IssueState.REPORTED)
        self.assertEqual(ev.held_at, at(3))
        self.assertEqual(tally(ev), (1, 0))  # the earlier "works" stop counting
        self.assertIsNone(ev.first_working_at)
        # ...also after a later undo: d may say it again, then takes it back
        again = must(unit.working(at(3.1), self.u["d"]))
        self.assertEqual(unit.faults[0].ev().state, IssueState.FIX_REPORTED)
        unit.undo(at(3.2), again)
        self.assertEqual(unit.faults[0].ev().state, IssueState.REPORTED)
        self.assertEqual(unit.status(at(3.3)), UnitStatusCode.REPORTED_BROKEN)

    def test_removal_never_leaves_an_issue_overdue(self) -> None:
        unit = Unit()
        run_steps(unit, "a broken 0; c works 1; b broken 2")  # silence never closes it
        unit.retract_all(at(100), self.u["b"])  # unconfirmed again, 27 hours overdue
        ev = unit.faults[0].ev()
        self.assertEqual(ev.state, IssueState.REPORTED)
        self.assertIsNone(auto_close_due(ev))
        self.assertEqual(unit.status(at(200)), UnitStatusCode.REPORTED_BROKEN)

    def test_removal_of_every_broken_withdraws(self) -> None:
        unit = Unit()
        run_steps(unit, "a broken 0; c works 1")
        unit.retract_all(at(2), self.u["a"])
        ev = unit.faults[0].ev()
        self.assertEqual(ev.state, IssueState.DISMISSED)
        self.assertEqual(ev.resolution, ResolutionKind.WITHDRAWN)
        self.assertEqual(ev.resolves, ())
        self.assertEqual(unit.status(at(3)), UnitStatusCode.NO_CURRENT_REPORTS)

    def test_repeat_broken_counts_after_a_works(self) -> None:
        unit, a = Unit(), self.u["a"]
        self.assertIsNotNone(unit.broken(at(0), a))
        self.assertIsNone(unit.broken(at(1), a))  # within 12 hours
        unit.working(at(2), self.u["b"])
        self.assertIsNotNone(unit.broken(at(3), a))  # someone said it works since
        self.assertEqual(unit.faults[0].ev().state, IssueState.REPORTED)
        self.assertIsNone(unit.broken(at(4), a))
        self.assertIsNotNone(unit.broken(at(3 + REPEAT_HOURS), a))

    def test_repeat_broken_counts_with_a_new_problem(self) -> None:
        unit, a = Unit("ESCALATOR"), self.u["a"]
        self.assertIsNotNone(unit.broken(at(0), a, "STOPPED"))
        self.assertIsNone(unit.broken(at(1), a, "STOPPED"))
        self.assertIsNone(unit.broken(at(1), a, ""))
        self.assertIsNotNone(unit.broken(at(2), a, "CLOSED_OFF"))
        self.assertEqual(unit.faults[0].ev().problem, "CLOSED_OFF")

    def test_moderators_are_not_limited(self) -> None:
        unit = Unit()
        self.assertIsNotNone(unit.broken(at(0), self.u["mod"]))
        self.assertIsNotNone(unit.broken(at(0.1), self.u["mod"]))

    def test_repeat_works(self) -> None:
        unit, b = Unit(), self.u["b"]
        unit.broken(at(0), self.u["a"])
        self.assertIsNotNone(unit.working(at(1), b))
        self.assertIsNone(unit.working(at(2), b))
        self.assertIsNone(unit.working(at(30), b))  # once since the latest "broken"
        unit.broken(at(31), self.u["c"])
        self.assertIsNotNone(unit.working(at(32), b))

    def test_new_account_may_say_works_again_once_established(self) -> None:
        unit, n1 = Unit(), self.u["n1"]
        unit.broken(at(0), self.u["a"])
        self.assertIsNotNone(unit.working(at(1), n1))  # stored, not counted
        self.assertEqual(unit.faults[0].ev().state, IssueState.REPORTED)
        self.assertIsNone(unit.working(at(2), n1))  # still new: a repeat
        self.assertIsNotNone(unit.working(at(DAY), n1))  # a day old now: counts
        ev = unit.faults[0].ev()
        self.assertEqual(ev.state, IssueState.FIX_REPORTED)
        self.assertEqual(ev.first_working_at, at(DAY))

    def test_new_account_clears_only_its_own_lone_report(self) -> None:
        unit = Unit()
        run_steps(unit, "n1 broken 0; b broken 0.2; n1 works 0.5")
        self.assertEqual(unit.faults[0].ev().state, IssueState.CONFIRMED)

    def test_stale_moderator_close_is_refused(self) -> None:
        unit, mod = Unit(), self.u["mod"]
        unit.broken(at(0), self.u["a"])
        seen = must(unit.faults[0].ev().last_broken_at)
        unit.broken(at(1), self.u["b"])
        with self.assertRaises(Refused):
            unit.working(at(2), mod, seen=seen)
        with self.assertRaises(Refused):
            unit.dismiss(at(2), mod, seen=seen)
        self.assertEqual(unit.faults[0].ev().state, IssueState.CONFIRMED)
        unit.working(at(2), mod, seen=at(1))
        self.assertEqual(unit.faults[0].ev().resolution, ResolutionKind.STAFF)

    def test_dismiss(self) -> None:
        unit = Unit()
        unit.broken(at(0), self.u["a"])
        unit.dismiss(at(1), self.u["mod"], at(0), ResolutionKind.DUPLICATE)
        ev = unit.faults[0].ev()
        self.assertEqual((ev.state, ev.resolution), ("DISMISSED", "DUPLICATE"))
        self.assertEqual(ev.closed_at, at(1))
        self.assertEqual(len(ev.resolves), 1)
        self.assertEqual(unit.status(at(2)), UnitStatusCode.NO_CURRENT_REPORTS)

    def test_phases_for_a_dispute_then_close(self) -> None:
        unit = Unit()
        run_steps(unit, "a broken 0; b works 1; c broken 2; e works 3; d works 4")
        ev = unit.faults[0].ev()
        self.assertEqual((ev.state, ev.resolution), ("RESOLVED", "RIDERS"))
        got = [
            (p.state, p.started_at, p.ended_at, p.broken_count, p.works_count)
            for p in ev.phases
        ]
        self.assertEqual(
            got,
            [
                ("REPORTED", at(0), at(1), 1, 0),
                ("FIX_REPORTED", at(1), at(2), 0, 1),
                ("CONFIRMED", at(2), at(3), 1, 0),
                ("FIX_REPORTED", at(3), at(4), 0, 2),
            ],
        )
        self.assertEqual([p.rider_count for p in ev.phases], [1, 0, 1, 0])
        self.assertEqual(ev.first_working_at, at(3))
        self.assertEqual(ev.closed_at, at(4))
        self.assertEqual((ev.broken_report_count, ev.rider_count), (2, 2))

    def test_ignored_new_account_works_shows_on_the_timeline(self) -> None:
        unit = Unit()
        run_steps(unit, "a broken 0; n1 works 1")
        ev = unit.faults[0].ev()
        self.assertEqual(ev.phases[0].works_count, 1)
        self.assertEqual(ev.last_entry_at, at(0))  # it changes nothing else

    def test_open_phase_has_no_end(self) -> None:
        unit = Unit()
        run_steps(unit, "a broken 0; b works 1")
        ev = unit.faults[0].ev()
        self.assertEqual([p.ended_at for p in ev.phases], [at(1), None])

    def test_first_working_at_resets_on_a_newer_broken(self) -> None:
        unit = Unit()
        run_steps(unit, "a broken 0; b broken 1; c works 2")
        self.assertEqual(unit.faults[0].ev().first_working_at, at(2))
        run_steps(unit, "a broken 3")
        self.assertIsNone(unit.faults[0].ev().first_working_at)
        run_steps(unit, "mod works 4")
        ev = unit.faults[0].ev()
        self.assertEqual((ev.first_working_at, ev.closed_at), (at(4), at(4)))

    def test_resolution_resolves_every_live_broken(self) -> None:
        unit = Unit()
        written = run_steps(unit, "a broken 0; b broken 1; c works 2; e works 3")
        self.assertEqual(
            unit.faults[0].ev().resolves, tuple(must(e).id for e in written[:2])
        )
        open_unit = Unit()
        run_steps(open_unit, "a broken 0")
        self.assertEqual(open_unit.faults[0].ev().resolves, ())


class TallyTests(SimpleTestCase):
    def ev(self, steps: str) -> Evaluation:
        unit = Unit()
        run_steps(unit, steps)
        return unit.faults[-1].ev()

    def test_one_report(self) -> None:
        ev = self.ev("a broken 0")
        self.assertEqual(tally(ev), (1, 0))
        self.assertEqual((side(ev, 1), side(ev, 2)), (BROKEN, None))

    def test_a_rider_who_switches_changes_sides(self) -> None:
        ev = self.ev("a broken 0; b broken 1; b works 2")
        self.assertEqual(tally(ev), (1, 1))
        self.assertEqual(side(ev, 2), WORKING)

    def test_switching_back(self) -> None:
        ev = self.ev("a broken 0; b broken 1; b works 2; b broken 3")
        self.assertEqual(tally(ev), (2, 0))
        self.assertEqual(side(ev, 2), BROKEN)

    def test_a_newer_broken_drops_older_works(self) -> None:
        ev = self.ev("a broken 0; b works 1; c broken 2")
        self.assertEqual(tally(ev), (2, 0))
        self.assertIsNone(side(ev, 2))  # overtaken

    def test_the_reporter_overtakes_a_works(self) -> None:
        ev = self.ev("a broken 0; b works 1; a broken 2")
        self.assertEqual(tally(ev), (1, 0))
        self.assertIsNone(side(ev, 2))

    def test_a_new_accounts_ignored_works_moves_nothing(self) -> None:
        ev = self.ev("a broken 0; b broken 1; n1 works 2")
        self.assertEqual(tally(ev), (2, 0))
        self.assertIsNone(side(ev, 5))

    def test_a_moderator_is_not_counted(self) -> None:
        ev = self.ev("a broken 0; mod broken 1")
        self.assertEqual(ev.state, IssueState.CONFIRMED)
        self.assertEqual((tally(ev), ev.rider_count), ((1, 0), 1))
        self.assertIsNone(side(ev, 9))

    def test_works_side_counts_towards_closing(self) -> None:
        ev = self.ev("a broken 0; b broken 1; c works 2")
        self.assertEqual(tally(ev), (2, 1))
        self.assertEqual(side(ev, 3), WORKING)


# -- the pure functions directly ---------------------------------------------------------


def entry(
    n: int, hrs: float, kind: EntryKind, user_id: int | None = None, **facts: Any
) -> Entry:
    when = at(hrs)
    created = when + timedelta(microseconds=n)
    return Entry(
        id=f"x{n}", at=when, created=created, kind=kind, user_id=user_id, **facts
    )


def staff(n: int, hrs: float) -> Entry:
    return entry(n, hrs, WORKING, 9, from_moderator=True)


class PureFunctionTests(SimpleTestCase):
    def test_thresholds_match_product_spec_8_7(self) -> None:
        got = (
            (RIDERS_TO_CONFIRM, RIDERS_TO_CLOSE, QUIET_CLOSE_HOURS),
            (NUDGE_DAYS_REPORTED, NUDGE_DAYS_CONFIRMED),
            (UNKNOWN_DAYS_REPORTED, UNKNOWN_DAYS_CONFIRMED),
            (REPEAT_HOURS, UNDO_MINUTES, NEW_ISSUES_PER_DAY, ENTRIES_PER_DAY),
            (MIN_ACCOUNT_AGE_DAYS, CLOSED_SHOWN_HOURS, QUIET_CLOSE_SHOWN_DAYS),
            (REVIEW_AFTER_CLOSE_HOURS, TEAM_MARK_REVIEW_DAYS),
            (NOTE_MAX_LENGTH, FLAGS_PER_DAY, FLAG_ACCOUNTS_TO_HIDE),
        )
        want = ((2, 2, 72), (3, 7), (14, 30), (12, 15, 5, 60), (1, 24, 7), (24, 14))
        self.assertEqual(got, (*want, (280, 10, 2)))

    def test_empty_log_is_withdrawn(self) -> None:
        ev = evaluate([])
        self.assertEqual((ev.state, ev.resolution), ("DISMISSED", "WITHDRAWN"))
        self.assertIsNone(ev.opened_at)
        self.assertEqual(ev.phases, [])

    def test_a_confirmed_issue_never_closes_on_its_reporters_word(self) -> None:
        # reported while a moderator (confirmed at once), then "works" as a rider
        reported = entry(1, 0, BROKEN, 1, from_moderator=True)
        ev = evaluate([reported, entry(2, 1, WORKING, 1)])
        self.assertEqual((ev.state, ev.resolution), ("FIX_REPORTED", None))

    def test_entries_before_the_first_broken_are_skipped(self) -> None:
        ev = evaluate([entry(1, 0, WORKING, 2), entry(2, 1, BROKEN, 1)])
        self.assertEqual(ev.state, IssueState.REPORTED)
        self.assertEqual(ev.last_entry_at, at(1))

    def test_ties_order_by_creation_then_id(self) -> None:
        first = entry(1, 0, BROKEN, 1)
        same, later = at(1), at(1) + timedelta(seconds=1)
        works = Entry(id="w", at=same, created=same, kind=WORKING, user_id=2)
        again = Entry(id="b", at=same, created=later, kind=BROKEN, user_id=1)
        for order in ([first, works, again], [again, works, first]):
            self.assertEqual(evaluate(order).state, IssueState.REPORTED)
        again = Entry(id="b", at=same, created=same, kind=BROKEN, user_id=1)
        for order in ([first, again, works], [works, again, first]):
            self.assertEqual(evaluate(order).state, IssueState.FIX_REPORTED)  # b < w

    def test_entry_validation(self) -> None:
        dismiss = EntryKind.DISMISS
        with self.assertRaises(ValueError):
            Entry(id="1", at=T0, created=T0, kind=BROKEN)  # a rider row needs its user
        with self.assertRaises(ValueError):
            Entry(id="2", at=T0, created=T0, kind=dismiss, from_moderator=True)
        # stored values arrive as plain strings
        riders: Any = "RIDERS"
        report_type: Any = "FUNCTIONAL_BREAKDOWN"
        broken: Any = "BROKEN"
        with self.assertRaises(ValueError):
            Entry(id="3", at=T0, created=T0, kind=dismiss, dismiss_reason=riders)
        with self.assertRaises(ValueError):
            Entry(id="4", at=T0, created=T0, kind=report_type, user_id=1)
        stored = Entry(id="5", at=T0, created=T0, kind=broken, user_id=1)
        self.assertIs(stored.kind, BROKEN)  # it becomes the member
        Entry(id="6", at=T0, created=T0, kind=BROKEN, from_moderator=True)  # admin row

    def test_admin_rows_without_a_user(self) -> None:
        ev = evaluate(
            [
                entry(1, 0, BROKEN, None, from_moderator=True),
                entry(2, 1, WORKING, None, from_moderator=True),
            ]
        )
        self.assertEqual((ev.state, ev.resolution), ("RESOLVED", "STAFF"))
        self.assertEqual(ev.rider_count, 0)  # "Marked by a moderator"
        self.assertEqual(tally(ev), (0, 0))

    def test_auto_close_due(self) -> None:
        ev = evaluate([entry(1, 0, BROKEN, 1), entry(2, 1, WORKING, 2)])
        self.assertEqual(auto_close_due(ev), at(1 + QUIET_CLOSE_HOURS))
        confirmed = [entry(1, 0, BROKEN, 1), entry(2, 0.5, BROKEN, 3)]
        self.assertIsNone(
            auto_close_due(evaluate([*confirmed, entry(3, 1, WORKING, 2)]))
        )
        self.assertIsNone(auto_close_due(evaluate([entry(1, 0, BROKEN, 1)])))

    def test_auto_resolve_row_closes_only_what_is_due(self) -> None:
        log = [entry(1, 0, BROKEN, 1), entry(2, 1, WORKING, 2)]
        early = evaluate([*log, entry(3, 72, EntryKind.AUTO_RESOLVE)])
        self.assertEqual(early.state, IssueState.FIX_REPORTED)
        due = evaluate([*log, entry(3, 73, EntryKind.AUTO_RESOLVE)])
        self.assertEqual((due.resolution, due.closed_at), ("NO_OBJECTION", at(73)))
        confirmed = [*log, entry(3, 0.5, BROKEN, 3)]  # then one "works"
        late = evaluate([*confirmed, entry(5, 80, EntryKind.AUTO_RESOLVE)])
        self.assertEqual(late.state, IssueState.FIX_REPORTED)

    def test_hold_reopens_a_provisional_close(self) -> None:
        log = [entry(1, 0, BROKEN, 1), entry(2, 1, WORKING, 2), entry(3, 2, WORKING, 3)]
        self.assertEqual(evaluate(log).resolution, ResolutionKind.RIDERS)
        self.assertTrue(needs_hold(evaluate(log), at(3)))
        ev = evaluate([*log, entry(4, 3, HOLD)])
        self.assertEqual(ev.state, IssueState.REPORTED)
        self.assertIsNone(ev.closed_at)
        self.assertEqual(
            [(p.state, p.started_at, p.ended_at) for p in ev.phases],
            [
                ("REPORTED", at(0), at(1)),
                ("FIX_REPORTED", at(1), at(3)),
                ("REPORTED", at(3), None),
            ],
        )

    def test_hold_does_not_reopen_a_staff_close(self) -> None:
        ev = evaluate([entry(1, 0, BROKEN, 1), staff(2, 1), entry(3, 2, HOLD)])
        self.assertEqual((ev.state, ev.resolution), ("RESOLVED", "STAFF"))

    def test_needs_hold(self) -> None:
        open_ev = evaluate([entry(1, 0, BROKEN, 1), entry(2, 1, WORKING, 2)])
        self.assertFalse(needs_hold(open_ev, at(2)))
        self.assertTrue(needs_hold(open_ev, at(1 + QUIET_CLOSE_HOURS)))  # overdue
        self.assertFalse(needs_hold(evaluate([]), at(2)))  # withdrawn instead

    def test_is_stale_close(self) -> None:
        ev = evaluate([entry(1, 0, BROKEN, 1), entry(2, 1, BROKEN, 2)])
        self.assertTrue(is_stale_close(ev, at(0)))
        self.assertFalse(is_stale_close(ev, at(1)))
        self.assertFalse(is_stale_close(ev, at(2)))

    def test_is_new_account(self) -> None:
        self.assertTrue(is_new_account(T0, T0 + timedelta(hours=23, minutes=59)))
        self.assertFalse(is_new_account(T0, T0 + timedelta(days=MIN_ACCOUNT_AGE_DAYS)))

    def test_can_undo(self) -> None:
        window = timedelta(minutes=UNDO_MINUTES)
        self.assertTrue(can_undo(T0, T0 + window))
        self.assertFalse(can_undo(T0, T0 + window + timedelta(microseconds=1)))

    def test_is_repeat_ignores_moderators_and_other_kinds(self) -> None:
        log = [entry(1, 0, BROKEN, 1)]
        self.assertFalse(is_repeat(log, entry(2, 1, BROKEN, 1, from_moderator=True)))
        self.assertTrue(is_repeat(log, entry(3, 1, BROKEN, 1)))
        self.assertFalse(is_repeat(log, entry(4, 1, BROKEN, 2)))
        self.assertFalse(is_repeat([], entry(5, 1, WORKING, 2)))  # nothing open
        self.assertFalse(is_repeat(log, entry(6, 1, HOLD)))

    def test_repeat_works_after_a_hold(self) -> None:
        log = [entry(1, 0, BROKEN, 1), entry(2, 1, WORKING, 2), entry(3, 2, HOLD)]
        self.assertFalse(is_repeat(log, entry(4, 3, WORKING, 2)))
        self.assertTrue(is_repeat(log[:2], entry(4, 3, WORKING, 2)))

    def test_repeat_window_boundary(self) -> None:
        log = [entry(1, 0, BROKEN, 1)]
        self.assertTrue(is_repeat(log, entry(2, REPEAT_HOURS - 0.001, BROKEN, 1)))
        self.assertFalse(is_repeat(log, entry(3, REPEAT_HOURS, BROKEN, 1)))

    def test_needs_review(self) -> None:
        base = [entry(1, 0, BROKEN, 1), entry(2, 1, WORKING, 2)]
        one = [*base, entry(3, 2, BROKEN, 1, is_dispute=True)]
        two = [*one, entry(4, 3, WORKING, 3), entry(5, 4, BROKEN, 4, is_dispute=True)]
        held = [*base, entry(6, 5, HOLD)]
        self.assertFalse(needs_review(one, None, None))
        self.assertTrue(needs_review(two, None, None))
        self.assertFalse(needs_review(two, at(2.5), None))  # one since the review
        self.assertTrue(needs_review(held, at(2), None))
        self.assertFalse(needs_review(held, at(6), None))
        # opened within 24 hours of the unit's previous resolved issue, never reviewed
        gap = REVIEW_AFTER_CLOSE_HOURS
        self.assertTrue(needs_review(base, None, at(-gap + 0.1)))
        self.assertFalse(needs_review(base, None, at(-gap)))
        self.assertFalse(needs_review(base, at(0.5), at(-1)))

    def test_status_boundaries(self) -> None:
        reported = evaluate([entry(1, 0, BROKEN, 1)])
        unknown_at = at(UNKNOWN_DAYS_REPORTED * DAY)
        second = timedelta(seconds=1)
        self.assertEqual(
            unit_status(unknown_at - second, [reported]), UnitStatusCode.REPORTED_BROKEN
        )
        self.assertEqual(
            unit_status(unknown_at, [reported]), UnitStatusCode.STATUS_UNKNOWN
        )
        confirmed = evaluate([entry(1, 0, BROKEN, 1), entry(2, 0, BROKEN, 2)])
        unknown_at = at(UNKNOWN_DAYS_CONFIRMED * DAY)
        self.assertEqual(
            unit_status(unknown_at - second, [confirmed]),
            UnitStatusCode.BROKEN_CONFIRMED,
        )
        self.assertEqual(
            unit_status(unknown_at, [confirmed]), UnitStatusCode.STATUS_UNKNOWN
        )
        closed = evaluate([entry(1, 0, BROKEN, 1), staff(2, 1)])
        until = at(1 + CLOSED_SHOWN_HOURS)
        self.assertEqual(
            unit_status(until - second, [closed]), UnitStatusCode.CHECKED_WORKING
        )
        self.assertEqual(
            unit_status(until, [closed]), UnitStatusCode.NO_CURRENT_REPORTS
        )

    def test_status_uses_the_latest_close(self) -> None:
        closed = evaluate([entry(1, 0, BROKEN, 1), staff(2, 1)])
        reporter = evaluate([entry(3, 2, BROKEN, 1), entry(4, 3, WORKING, 1)])
        dismiss = entry(
            6, 5, EntryKind.DISMISS, 9, from_moderator=True, dismiss_reason="INVALID"
        )
        dismissed = evaluate([entry(5, 4, BROKEN, 2), dismiss])
        code = unit_status(at(6), [closed, reporter, dismissed])
        self.assertEqual(code, UnitStatusCode.REPORTER_SAYS_WORKS)

    def test_status_accepts_stored_rows(self) -> None:
        stored = SimpleNamespace(
            state="CONFIRMED",
            resolution=None,
            problem="",
            confirmed_at=at(1),
            last_entry_at=at(1),
            closed_at=None,
        )
        self.assertEqual(unit_status(at(2), [stored]), UnitStatusCode.BROKEN_CONFIRMED)
        stored.state, stored.resolution, stored.closed_at = "RESOLVED", "STAFF", at(2)
        self.assertEqual(unit_status(at(3), [stored]), UnitStatusCode.CHECKED_WORKING)

    def test_banner_counts(self) -> None:
        C = UnitStatusCode
        codes = [
            *(C.TEAM_MAINTENANCE, C.BROKEN_CONFIRMED),
            *(C.STATUS_UNKNOWN, C.REPORTED_BROKEN, C.MAYBE_BROKEN),
            *(C.CHECKED_WORKING, C.RIDERS_SAY_WORKS, C.NO_CURRENT_REPORTS),
        ]
        self.assertEqual(banner_counts(codes), (2, 3))
        self.assertIsNone(banner_counts([C.CHECKED_WORKING, C.NO_CURRENT_REPORTS]))
        self.assertIsNone(banner_counts([]))

    def test_escalator_never_raises_the_banner(self) -> None:
        users = people()
        stopped = Unit("ESCALATOR")
        stopped.broken(at(0), users["a"], "CLOSED_OFF")
        stopped.broken(at(1), users["b"], "CLOSED_OFF")
        self.assertEqual(stopped.status(at(2)), UnitStatusCode.BROKEN_CONFIRMED)
        self.assertIsNone(station_banner([stopped], at(2)))
        lift = Unit()
        lift.broken(at(0), users["a"])
        self.assertEqual(station_banner([stopped, lift], at(2)), (0, 1))


class RegistryTests(SimpleTestCase):
    def test_classes_match_asset_types(self) -> None:
        self.assertEqual(set(REGISTRY), set(AssetType.values))

    def test_phase_1a_lists(self) -> None:
        codes = {k: [p.code for p in c.problems] for k, c in REGISTRY.items()}
        want = {"LIFT": ["NOT_WORKING"], "ESCALATOR": ["STOPPED", "CLOSED_OFF"]}
        self.assertEqual(codes, want)
        self.assertTrue(all(p.blocks for c in REGISTRY.values() for p in c.problems))
        self.assertTrue(REGISTRY["LIFT"].step_free)
        self.assertFalse(REGISTRY["ESCALATOR"].step_free)
        self.assertIn(STOPPED, codes["ESCALATOR"])  # the status code depends on it


# -- randomised invariants ---------------------------------------------------------------

QUICK = [
    timedelta(0),
    timedelta(seconds=30),
    timedelta(minutes=5),
    timedelta(minutes=14),
]
STEPS = QUICK + [timedelta(minutes=16), timedelta(hours=2), timedelta(hours=11)]
STEPS += [timedelta(hours=13), timedelta(days=1), timedelta(days=3, hours=1)]
STEPS += [timedelta(days=8), timedelta(days=20)]
OPS = ["broken", "works", "mod_broken", "mod_works", "dismiss", "undo"]
OPS += ["retract_all", "merge", "team", "look"]
WEIGHTS = [30, 30, 3, 5, 2, 12, 3, 2, 3, 5]


class RandomInvariantTests(SimpleTestCase):
    """Build notes section 13 invariants over random sequences (fixed seeds)."""

    SEEDS = range(4)
    SEQUENCES_PER_SEED = 1500

    def test_invariants(self) -> None:
        for seed in self.SEEDS:
            rng = random.Random(seed)
            for n in range(self.SEQUENCES_PER_SEED):
                with self.subTest(seed=seed, sequence=n):
                    self.run_sequence(rng)

    def run_sequence(self, rng: random.Random) -> None:
        kind = rng.choice(("LIFT", "ESCALATOR"))
        problems = [p.code for p in REGISTRY[kind].problems] + [""]
        units = [Unit(kind), Unit(kind)]
        riders = [User(i, ESTABLISHED) for i in range(1, 5)]
        riders += [User(i, T0 - timedelta(hours=rng.uniform(0, 20))) for i in (5, 6)]
        mod = User(9, ESTABLISHED, moderator=True)
        written: list[Entry] = []
        now = T0
        self.checked: set[tuple[int, object]] = set()
        for _ in range(rng.randint(3, 30)):
            op = rng.choices(OPS, WEIGHTS)[0]
            step = rng.choice(QUICK if op == "undo" else STEPS)
            now += step + timedelta(seconds=rng.randint(0, 3))
            unit = rng.choice(units)
            if op in ("broken", "mod_broken"):
                user = mod if op == "mod_broken" else rng.choice(riders)
                new = unit.broken(now, user, rng.choice(problems))
                if new is None:
                    # an ignored repeat never leaves a fix claim standing
                    state = must(unit.open_fault()).ev().state
                    self.assertIsNot(state, IssueState.FIX_REPORTED)
                else:
                    written.append(new)
            elif op == "works":
                new = unit.working(now, rng.choice(riders))
                if new is not None:
                    written.append(new)
            elif op in ("mod_works", "dismiss"):
                self.moderator_close(rng, unit, now, mod, op, written)
            elif op in ("undo", "retract_all", "merge"):
                self.removal(rng, units, now, op, written, riders + [mod])
            elif op == "team":
                unit.team_marked = not unit.team_marked
            for u in units:
                self.check_unit(u, now, rng)

    def moderator_close(
        self,
        rng: random.Random,
        unit: Unit,
        now: datetime,
        mod: User,
        op: str,
        written: list[Entry],
    ) -> None:
        unit.sweep(now)
        fault = unit.open_fault()
        if fault is None:
            return
        last = must(fault.ev().last_broken_at)
        hour = timedelta(hours=1)
        seen = rng.choice((last, last - hour, last + hour))
        rows = len(fault.rows)
        try:
            if op == "dismiss":
                reason = rng.choice((ResolutionKind.INVALID, ResolutionKind.DUPLICATE))
                new = unit.dismiss(now, mod, seen, reason)
            else:
                new = unit.working(now, mod, seen)
        except Refused:
            self.assertLess(seen, last)  # refused only when a newer "broken" arrived
            self.assertEqual(len(fault.rows), rows)
            return
        self.assertGreaterEqual(seen, last)
        written.append(must(new))  # moderators are never ignored
        self.assertNotIn(fault.ev().state, OPEN_STATES)

    def removal(
        self,
        rng: random.Random,
        units: list[Unit],
        now: datetime,
        op: str,
        written: list[Entry],
        everyone: list[User],
    ) -> None:
        for u in units:
            u.sweep(now)
        were_open = [(u, f) for u in units for f in u.open_faults()]
        if op == "undo":
            live = [
                (u, e)
                for e in written[-4:]
                for u in units
                if (f := u.holder(e)) is not None and e.id not in f.retracted
            ]
            if not live:
                return
            u, e = rng.choice(live)
            try:
                u.undo(now, e)
            except Refused:
                self.assertNotIn(e.id, must(u.holder(e)).retracted)
                if can_undo(e.at, now):  # refused only for making two open issues
                    self.assertEqual(len(u.open_faults()), 1)
                return
        elif op == "retract_all":
            user = rng.choice(everyone)
            for u in units:
                u.retract_all(now, user)
        else:
            units[0].merge_in(now, units[1])
        # an undo, removal or merge never closes an open issue that still has a "broken"
        for u, f in were_open:
            if not any(f in x.faults for x in units):
                # combined into the unit's other open issue
                target = units[0] if op == "merge" else u
                self.assertEqual(len(target.open_faults()), 1)
                continue
            ev = f.ev()
            if ev.state not in OPEN_STATES:
                self.assertEqual(ev.resolution, ResolutionKind.WITHDRAWN)
                self.assertFalse(any(e.kind is BROKEN for e in f.live()))

    def check_unit(self, unit: Unit, now: datetime, rng: random.Random) -> None:
        code = unit.status(now)
        # never two open issues
        self.assertLessEqual(len(unit.open_faults()), 1)
        # team mark first
        if unit.team_marked:
            self.assertEqual(code, UnitStatusCode.TEAM_MAINTENANCE)
        # never CHECKED_WORKING without a moderator
        if code is UnitStatusCode.CHECKED_WORKING:
            claims = (e for f in unit.faults for e in f.live() if e.kind is WORKING)
            self.assertTrue(any(e.from_moderator for e in claims))
        # an open lift issue or a team mark always raises the banner; an escalator never
        banner = station_banner([unit], now)
        if not REGISTRY[unit.kind].step_free:
            self.assertIsNone(banner)
        elif unit.team_marked or unit.open_faults():
            self.assertIsNotNone(banner)
        for f in unit.faults:
            key = (id(f), (len(f.rows), frozenset(f.retracted)))
            if key not in self.checked:
                self.checked.add(key)
                self.check_fault(f, rng)

    def check_fault(self, fault: Fault, rng: random.Random) -> None:
        live = fault.live()
        ev = fault.ev()
        # the same entries in any order give the same result
        shuffled = list(live)
        rng.shuffle(shuffled)
        self.assertEqual(evaluate(shuffled), ev)
        ordered = sorted(live, key=lambda e: (e.at, e.created, e.id))
        # a log ending in "broken" is open
        if ordered and ordered[-1].kind is BROKEN:
            self.assertIn(ev.state, OPEN_STATES)
        # phases are contiguous and cover open states only
        for one, two in zip(ev.phases, ev.phases[1:]):
            self.assertEqual(one.ended_at, two.started_at)
            self.assertNotEqual(one.state, two.state)
        for p in ev.phases:
            self.assertIn(p.state, OPEN_STATES)
            self.assertLessEqual(p.started_at, p.ended_at or p.started_at)
        if ev.phases:
            self.assertEqual(ev.phases[0].started_at, ev.opened_at)
            self.assertEqual(ev.phases[-1].ended_at, ev.closed_at)
        if ev.state in OPEN_STATES:
            self.assertIsNone(ev.closed_at)
            self.assertLess(tally(ev)[1], RIDERS_TO_CLOSE)
            fixing = ev.state is IssueState.FIX_REPORTED
            self.assertEqual(fixing, ev.first_working_at is not None)
        if ev.state is IssueState.RESOLVED:
            self.check_close(ordered, ev)

    def check_close(self, ordered: list[Entry], ev: Evaluation) -> None:
        """Re-derive from the log, independently, that the close was allowed."""
        no_objection = ev.resolution is ResolutionKind.NO_OBJECTION
        closer_kind = EntryKind.AUTO_RESOLVE if no_objection else WORKING
        claims = [e for e in ordered if e.kind in (BROKEN, WORKING)]
        if sum(e.at == ev.closed_at for e in claims) > 1:
            return  # several claims at the closing instant: the closer is ambiguous
        i = next(
            i
            for i, e in enumerate(ordered)
            if e.at == ev.closed_at and e.kind is closer_kind
        )
        prefix = ordered[: i + 1]
        closer = prefix[-1]
        resets = [j for j, e in enumerate(prefix) if e.kind in (BROKEN, HOLD)]
        brokens = [e for e in prefix if e.kind is BROKEN]
        brokers = {e.user_id for e in brokens}
        confirmed = len(brokers) >= RIDERS_TO_CONFIRM or any(
            e.from_moderator for e in brokens
        )
        established = [
            e
            for e in prefix[resets[-1] + 1 :]
            if e.kind is WORKING and not e.from_moderator and not e.from_new_account
        ]
        if ev.resolution is ResolutionKind.STAFF:
            self.assertTrue(closer.from_moderator)
        elif ev.resolution is ResolutionKind.REPORTER:
            # the reporter's own lone report: the one exception to the account age
            self.assertFalse(confirmed)
            self.assertEqual(brokers, {closer.user_id})
        elif ev.resolution is ResolutionKind.RIDERS:
            riders = {e.user_id for e in established}
            self.assertGreaterEqual(len(riders), RIDERS_TO_CLOSE)
        elif no_objection:
            # silence never closes a confirmed issue, or one without a "works"
            self.assertFalse(confirmed)
            quiet_from = must(established[0] if established else None).at
            self.assertGreaterEqual(
                closer.at, quiet_from + timedelta(hours=QUIET_CLOSE_HOURS)
            )
        else:
            self.fail(f"unexpected resolution {ev.resolution}")
