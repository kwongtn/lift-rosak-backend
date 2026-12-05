"""Station equipment fault tracking, package 1a-2: the write services.

`reporting/services/faults.py` (report a problem or "works", undo, retract all and
block, merge, moderation, verify, add a unit, the sweep), the reads the board needs
(`reporting/services/board.py`) and the hourly task. Build notes 5 and 13, product
spec 8 and 12. Times are naive Kuala Lumpur, as the database stores them.
"""

import uuid
from datetime import datetime, timedelta, timezone
from unittest import mock

from django.contrib.gis.geos import Point
from django.db.models import F
from django.test import TestCase

from common.enums import ClearanceType, FeatureFlagType
from common.models import Clearance, FeatureFlag, Media, User, UserClearance
from operation.enums import AssetSource, AssetStatus, AssetType, StationLevel
from operation.models import Asset, AssetMedia, Line, Station, StationLine
from reporting.enums import (
    AssetReportError,
    AssetReportOutcome,
    DismissReason,
    IssueState,
    ReportSource,
    ReportType,
    ResolutionKind,
)
from reporting.models import Issue, Report, ReportResolution, Resolution, Vote
from reporting.services import board, faults, lifecycle
from reporting.services.alerts import AlertTrigger
from reporting.services.faults import FaultInputError, NewUnit, Writer

T0 = datetime(2026, 12, 5, 8, 0)
ESTABLISHED = T0 - timedelta(days=30)
OPEN = (IssueState.REPORTED, IssueState.CONFIRMED, IssueState.FIX_REPORTED)
ERR = AssetReportError
OUT = AssetReportOutcome


def at(hours: float) -> datetime:
    return T0 + timedelta(hours=hours)


def make_user(name: str, created: datetime = ESTABLISHED) -> User:
    user = User.objects.create(firebase_id=name)
    User.objects.filter(pk=user.pk).update(created=created)
    user.refresh_from_db()
    return user


def make_moderator(name: str = "mod") -> User:
    user = make_user(name)
    clearance = Clearance.objects.get(name=ClearanceType.ASSET_MODERATOR)
    UserClearance.objects.create(user=user, clearance=clearance)
    return user


def make_unit(station: Station, kind: str = AssetType.LIFT, **fields: object) -> Asset:
    fields.setdefault("status", AssetStatus.IN_OPERATION)
    return Asset.objects.create(station=station, asset_type=kind, **fields)


def set_flag(enabled: bool) -> None:
    FeatureFlag.objects.filter(name=FeatureFlagType.ASSET_FAULTS).update(
        enabled=enabled
    )


def live_states(asset: Asset) -> list[tuple[str, str | None]]:
    """Each issue of the unit, oldest first, with its live resolution kind."""
    out = []
    for issue in Issue.objects.filter(asset=asset).order_by("created"):
        live = Resolution.available_objects.filter(issue=issue).first()
        out.append((issue.state, live.kind if live else None))
    return out


class FaultTestCase(TestCase):
    """A station with a lift and an escalator, four established riders, two new
    accounts and a moderator; the feature flag is on."""

    @classmethod
    def setUpTestData(cls):
        set_flag(True)
        cls.station = Station.objects.create(
            display_name="Kelana Jaya", location=Point(101.6, 3.1)
        )
        cls.lift = make_unit(cls.station, short_description="Lift A")
        cls.escalator = make_unit(
            cls.station, AssetType.ESCALATOR, short_description="Escalator A"
        )
        cls.a, cls.b, cls.c, cls.e = (make_user(n) for n in "abce")
        cls.n1 = make_user("n1", T0 - timedelta(hours=1))
        cls.n2 = make_user("n2", T0 - timedelta(hours=1))
        cls.mod = make_moderator()

    def setUp(self):
        patcher = mock.patch("reporting.services.alerts.queue_alert")
        self.alert = patcher.start()
        self.addCleanup(patcher.stop)

    # -- helpers -----------------------------------------------------------------
    def broken(
        self,
        user: User | None,
        hours: float = 0,
        asset: Asset | None = None,
        key: uuid.UUID | None = None,
        **kw: object,
    ) -> faults.FaultResult:
        writer = Writer.admin() if user is None else Writer.user(user.pk)
        return faults.report_problem(
            writer,
            asset_id=(asset or self.lift).pk,
            client_key=key or uuid.uuid4(),
            now=at(hours),
            **kw,
        )

    def works(
        self,
        user: User,
        hours: float = 0,
        asset: Asset | None = None,
        key: uuid.UUID | None = None,
        **kw: object,
    ) -> faults.FaultResult:
        return faults.report_working(
            Writer.user(user.pk),
            asset_id=(asset or self.lift).pk,
            client_key=key or uuid.uuid4(),
            now=at(hours),
            **kw,
        )

    def issue(self, asset: Asset | None = None) -> Issue:
        return Issue.objects.filter(asset=asset or self.lift).latest("created")

    def counts(self) -> tuple[int, int, int]:
        return (
            Issue.objects.count(),
            Report.all_objects.count(),
            Vote.all_objects.count(),
        )

    def triggers(self) -> list[str]:
        return [c.args[0] for c in self.alert.call_args_list]

    def assert_asset_invariant(self) -> None:
        mismatched = Report.all_objects.filter(issue__isnull=False).exclude(
            asset=F("issue__asset")
        )
        self.assertFalse(mismatched.exists())


class ReportProblemTests(FaultTestCase):
    def test_first_report_opens_an_issue(self):
        result = self.broken(self.a)
        self.assertEqual((result.outcome, result.error), (OUT.RECORDED, None))
        self.assertFalse(result.joined_existing)
        issue = self.issue()
        self.assertEqual(result.issue_id, issue.pk)
        self.assertEqual(result.asset_id, self.lift.pk)
        self.assertEqual(
            (issue.state, issue.problem, issue.rider_count),
            (IssueState.REPORTED, "NOT_WORKING", 1),
        )
        self.assertEqual((issue.opened_at, issue.last_broken_at), (at(0), at(0)))
        report = Report.all_objects.get()
        self.assertEqual(result.entry_id, f"r:{report.pk}")
        self.assertEqual(report.type, ReportType.FUNCTIONAL_BREAKDOWN)
        self.assertEqual(report.problem, "NOT_WORKING")  # a lift's opening report
        self.assertTrue(report.opened_issue)
        self.assertEqual((report.issue, report.asset), (issue, self.lift))
        self.assertEqual((report.reporter, report.source), (self.a, ReportSource.WEB))
        self.assertFalse(report.from_moderator)

    def test_a_second_rider_joins_with_a_vote_that_counts_the_same(self):
        first = self.broken(self.a)
        second = self.broken(self.b, 1)
        self.assertTrue(second.joined_existing)
        self.assertEqual(second.issue_id, first.issue_id)
        vote = Vote.all_objects.get()
        self.assertEqual(second.entry_id, f"v:{vote.pk}")
        self.assertTrue(vote.is_upvote)
        self.assertEqual(vote.report, Report.all_objects.get())  # the oldest "broken"
        self.assertEqual((vote.user, vote.problem), (self.b, ""))  # blank for lifts
        issue = self.issue()
        self.assertEqual((issue.state, issue.rider_count), (IssueState.CONFIRMED, 2))
        self.assertEqual(issue.confirmed_at, at(1))
        self.assertEqual(Issue.objects.count(), 1)

    def test_a_typed_number_on_a_joining_claim_is_a_report_and_kept(self):
        self.broken(self.a)
        result = self.broken(self.b, 1, label_seen="  L2-07 ")
        report = Report.all_objects.get(reporter=self.b)
        self.assertEqual(result.entry_id, f"r:{report.pk}")
        self.assertEqual(report.label_seen, "L2-07")
        self.assertFalse(report.opened_issue)
        self.assertFalse(Vote.all_objects.exists())
        self.assertEqual(self.issue().state, IssueState.CONFIRMED)

    def test_a_label_too_long_is_refused(self):
        with self.assertRaises(FaultInputError):
            self.broken(self.a, label_seen="x" * 121)
        self.assertEqual(self.counts(), (0, 0, 0))

    def test_an_escalator_needs_a_problem_to_open(self):
        result = self.broken(self.a, asset=self.escalator)
        self.assertEqual(result.error, ERR.PROBLEM_REQUIRED)
        self.assertIsNone(result.outcome)
        self.assertEqual(self.counts(), (0, 0, 0))
        self.broken(self.a, asset=self.escalator, problem="STOPPED")
        self.assertEqual(self.issue(self.escalator).problem, "STOPPED")
        # a vote naming no problem joins and keeps it
        result = self.broken(self.b, 1, asset=self.escalator)
        self.assertEqual(result.outcome, OUT.RECORDED)
        self.broken(self.c, 2, asset=self.escalator, problem="CLOSED_OFF")
        self.assertEqual(self.issue(self.escalator).problem, "CLOSED_OFF")
        self.assertEqual(Vote.all_objects.get(user=self.c).problem, "CLOSED_OFF")

    def test_an_unknown_problem_code_is_malformed(self):
        for code in ("BROKEN", "STOPPED"):  # STOPPED is an escalator code
            with self.subTest(code), self.assertRaises(FaultInputError):
                self.broken(self.a, problem=code)
        self.assertEqual(self.counts(), (0, 0, 0))

    def test_exactly_one_of_asset_and_new_unit(self):
        with self.assertRaises(FaultInputError):
            faults.report_problem(Writer.user(self.a.pk), client_key=uuid.uuid4())

    def test_a_moderator_confirms_alone(self):
        result = self.broken(self.mod)
        self.assertEqual(result.outcome, OUT.RECORDED)
        issue = self.issue()
        self.assertEqual((issue.state, issue.rider_count), (IssueState.CONFIRMED, 0))
        self.assertTrue(Report.all_objects.get().from_moderator)

    def test_a_repeat_within_twelve_hours_adds_nothing(self):
        self.broken(self.a)
        before = self.counts()
        result = self.broken(self.a, 11.9)
        self.assertEqual(result.outcome, OUT.ALREADY_SENT)
        self.assertIsNone(result.entry_id)
        self.assertTrue(result.joined_existing)
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.broken(self.a, 12).outcome, OUT.RECORDED)

    def test_a_repeat_counts_again_after_a_works(self):
        self.broken(self.a)
        self.works(self.b, 1)
        self.assertEqual(self.broken(self.a, 2).outcome, OUT.RECORDED)

    def test_a_broken_after_a_close_opens_a_new_issue(self):
        self.broken(self.a)
        self.works(self.a, 1)  # the reporter closes it
        result = self.broken(self.b, 2)
        self.assertFalse(result.joined_existing)
        self.assertEqual(
            live_states(self.lift),
            [
                (IssueState.RESOLVED, ResolutionKind.REPORTER),
                (IssueState.REPORTED, None),
            ],
        )

    def test_a_dispute_is_recorded(self):
        self.broken(self.a)
        self.broken(self.b, 1)
        self.works(self.c, 2)
        self.assertEqual(self.issue().state, IssueState.FIX_REPORTED)
        self.broken(self.e, 3)
        self.assertTrue(Vote.all_objects.get(user=self.e).is_dispute)
        self.assertFalse(Vote.all_objects.get(user=self.b).is_dispute)

    def test_a_missing_or_hidden_unit_is_gone(self):
        hidden = make_unit(self.station, is_hidden=True, source=AssetSource.RIDER)
        self.assertEqual(self.broken(self.a, asset=hidden).error, ERR.UNIT_GONE)
        hidden.pk = 10**9  # never existed
        self.assertEqual(self.broken(self.a, asset=hidden).error, ERR.UNIT_GONE)
        self.assertEqual(self.works(self.a, asset=hidden).error, ERR.UNIT_GONE)
        self.assertEqual(self.counts(), (0, 0, 0))

    def test_an_issue_of_another_unit_is_refused(self):
        other = self.broken(self.a, asset=self.escalator, problem="STOPPED")
        result = self.broken(self.b, issue_id=other.issue_id)
        self.assertEqual(result.error, ERR.CHANGED)
        self.assertFalse(Issue.objects.filter(asset=self.lift).exists())

    def test_a_note_is_rejected_until_notes_arrive(self):
        result = self.broken(self.a, note="Door stuck")
        self.assertEqual(result.error, ERR.NOTE_REJECTED)
        self.assertEqual(self.counts(), (0, 0, 0))

    def test_a_user_writes_only_from_the_web_or_telegram(self):
        with self.assertRaises(FaultInputError):
            Writer.user(self.a.pk, ReportSource.ADMIN)
        with self.assertRaises(FaultInputError):  # a user-less writer is the admin only
            faults.report_problem(
                Writer(None, ReportSource.WEB),
                asset_id=self.lift.pk,
                client_key=uuid.uuid4(),
            )

    def test_telegram_entries_carry_their_source(self):
        faults.report_problem(
            Writer.user(self.a.pk, ReportSource.TELEGRAM),
            asset_id=self.lift.pk,
            client_key=uuid.uuid4(),
            now=at(0),
        )
        faults.report_problem(
            Writer.user(self.b.pk, ReportSource.TELEGRAM),
            asset_id=self.lift.pk,
            client_key=uuid.uuid4(),
            now=at(1),
        )
        self.assertEqual(Report.all_objects.get().source, ReportSource.TELEGRAM)
        self.assertEqual(Vote.all_objects.get().source, ReportSource.TELEGRAM)


class ReportWorkingTests(FaultTestCase):
    def test_the_reporter_closes_their_own_report(self):
        self.broken(self.a)
        result = self.works(self.a, 1)
        self.assertEqual(result.outcome, OUT.RECORDED)
        self.assertTrue(result.joined_existing)
        issue = self.issue()
        self.assertEqual(issue.state, IssueState.RESOLVED)
        self.assertEqual((issue.closed_at, issue.first_working_at), (at(1), at(1)))
        resolution = Resolution.available_objects.get(issue=issue)
        self.assertEqual(resolution.kind, ResolutionKind.REPORTER)
        self.assertEqual(
            list(resolution.reports.values_list("pk", flat=True)),
            [Report.all_objects.get(type=ReportType.FUNCTIONAL_BREAKDOWN).pk],
        )
        self.assertFalse(Vote.all_objects.get().is_upvote)

    def test_two_established_riders_close_a_confirmed_lift(self):
        self.broken(self.a)
        self.broken(self.b, 1)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.works(self.c, 2).outcome, OUT.RECORDED)
            self.assertEqual(self.issue().state, IssueState.FIX_REPORTED)
            self.works(self.e, 3)
        issue = self.issue()
        self.assertEqual(issue.state, IssueState.RESOLVED)
        self.assertEqual(
            Resolution.available_objects.get(issue=issue).kind, ResolutionKind.RIDERS
        )
        self.assertEqual(
            self.alert.call_args_list[-1],
            mock.call(
                AlertTrigger.LIFT_CLOSED_BY_RIDERS,
                asset_id=self.lift.pk,
                issue_id=issue.pk,
                entry_id=None,
            ),
        )

    def test_a_new_account_cannot_clear_another_riders_report(self):
        self.broken(self.a)
        self.broken(self.b, 1)
        result = self.works(self.n1, 2)
        self.assertEqual(result.outcome, OUT.RECORDED_NOT_COUNTED)
        self.assertTrue(Vote.all_objects.get(user=self.n1).from_new_account)
        self.assertEqual(self.issue().state, IssueState.CONFIRMED)
        self.works(self.n2, 3)
        self.assertEqual(self.issue().state, IssueState.CONFIRMED)
        # one report, one new account, 74 hours: never closes
        lone = make_unit(self.station)
        self.broken(self.c, 0, asset=lone)
        self.works(self.n1, 1, asset=lone)
        faults.sweep(at(74))
        self.assertEqual(self.issue(lone).state, IssueState.REPORTED)

    def test_a_new_reporter_clears_their_own_lone_report(self):
        self.broken(self.n1)
        result = self.works(self.n1, 0.5)
        self.assertEqual(result.outcome, OUT.RECORDED)
        self.assertFalse(Vote.all_objects.get().from_new_account)
        self.assertEqual(self.issue().state, IssueState.RESOLVED)

    def test_a_repeat_works_adds_nothing(self):
        self.broken(self.a)
        self.broken(self.b, 1)
        self.works(self.c, 2)
        before = self.counts()
        result = self.works(self.c, 3)
        self.assertEqual((result.outcome, result.entry_id), (OUT.ALREADY_SENT, None))
        self.assertEqual(self.counts(), before)

    def test_nothing_open_writes_nothing(self):
        result = self.works(self.a)
        self.assertEqual(result.error, ERR.CHANGED)
        self.assertEqual(self.counts(), (0, 0, 0))

    def test_a_works_naming_a_closed_issue_is_changed(self):
        first = self.broken(self.a)
        self.works(self.a, 1)
        self.broken(self.b, 2)
        result = self.works(self.c, 3, issue_id=first.issue_id)
        self.assertEqual(result.error, ERR.CHANGED)
        self.assertEqual(self.issue().state, IssueState.REPORTED)

    def test_a_team_claim_goes_to_the_moderators(self):
        Asset.objects.filter(pk=self.lift.pk).update(
            status=AssetStatus.UNDER_MAINTENANCE
        )
        with self.captureOnCommitCallbacks(execute=True):
            result = self.works(self.a)
        self.assertEqual(result.outcome, OUT.SENT_TO_MODERATORS)
        self.assertIsNone(result.issue_id)
        claim = Report.all_objects.get()
        self.assertEqual(result.entry_id, f"r:{claim.pk}")
        self.assertEqual(
            (claim.type, claim.issue, claim.asset),
            (ReportType.RESOLUTION, None, self.lift),
        )
        self.alert.assert_called_once_with(
            AlertTrigger.TEAM_MARK_CLAIM,
            asset_id=self.lift.pk,
            issue_id=None,
            entry_id=result.entry_id,
        )
        # once per rider per unit per 12 hours; the mark stays
        self.assertEqual(self.works(self.a, 11).outcome, OUT.ALREADY_SENT)
        self.assertEqual(self.works(self.b, 11).outcome, OUT.SENT_TO_MODERATORS)
        self.assertEqual(self.works(self.a, 12).outcome, OUT.SENT_TO_MODERATORS)
        self.lift.refresh_from_db()
        self.assertEqual(self.lift.status, AssetStatus.UNDER_MAINTENANCE)
        self.assertFalse(Issue.objects.exists())

    def test_a_moderator_close_needs_what_the_screen_showed(self):
        self.broken(self.a)
        seen = self.issue().last_broken_at
        self.broken(self.b, 1)
        before = self.counts()
        for stale in (None, seen):
            with self.subTest(seen=stale):
                result = self.works(self.mod, 2, seen_last_broken_at=stale)
                self.assertEqual(result.error, ERR.CHANGED)
        self.assertEqual(self.counts(), before)
        # browsers send milliseconds, with Z or an offset
        last = self.issue().last_broken_at.replace(microsecond=123456)
        Issue.objects.update(last_broken_at=last)
        Vote.all_objects.update(occurred_at=last)
        shown = last.replace(microsecond=122000) - timedelta(hours=8)
        aware = shown.replace(tzinfo=timezone.utc)
        result = self.works(self.mod, 2, seen_last_broken_at=aware)
        self.assertEqual(result.error, ERR.CHANGED)
        aware = aware.replace(microsecond=123000)
        result = self.works(self.mod, 2, seen_last_broken_at=aware)
        self.assertEqual(result.outcome, OUT.RECORDED)
        issue = self.issue()
        self.assertEqual(issue.state, IssueState.RESOLVED)
        self.assertEqual(
            Resolution.available_objects.get(issue=issue).kind, ResolutionKind.STAFF
        )
        self.assertEqual(
            board.unit_codes([self.lift], at(3))[self.lift.pk],
            lifecycle.UnitStatusCode.CHECKED_WORKING,
        )

    def test_a_moderator_close_with_an_offset(self):
        self.broken(self.a)
        plus8 = timezone(timedelta(hours=8))
        seen = self.issue().last_broken_at.replace(tzinfo=plus8)
        result = self.works(self.mod, 1, seen_last_broken_at=seen)
        self.assertEqual(result.outcome, OUT.RECORDED)
        self.assertEqual(self.issue().state, IssueState.RESOLVED)


class ReplayTests(FaultTestCase):
    def test_a_retried_report_returns_the_earlier_result(self):
        key = uuid.uuid4()
        first = self.broken(self.a, key=key)
        before = self.counts()
        self.assertEqual(self.broken(self.a, 0.1, key=key), first)
        self.assertEqual(self.counts(), before)

    def test_a_retried_vote_is_found_in_the_vote_table(self):
        self.broken(self.a)
        key = uuid.uuid4()
        first = self.works(self.b, 1, key=key)
        before = self.counts()
        # retried as a "broken" with the same key: still the earlier result
        self.assertEqual(self.broken(self.b, 1.1, key=key), first)
        self.assertEqual(self.counts(), before)

    def test_a_retry_after_an_undo_writes_nothing(self):
        self.broken(self.a)
        key = uuid.uuid4()
        first = self.broken(self.b, 1, key=key)
        faults.retract(Writer.user(self.b.pk), first.entry_id, now=at(1.1))
        self.assertEqual(self.broken(self.b, 1.2, key=key), first)
        self.assertEqual(Vote.available_objects.count(), 0)
        self.assertEqual(self.issue().state, IssueState.REPORTED)

    def test_another_riders_key_is_not_theirs(self):
        key = uuid.uuid4()
        self.broken(self.a, key=key)
        result = self.broken(self.b, 1, key=key)
        self.assertEqual(result.outcome, OUT.RECORDED)
        self.assertEqual(self.issue().state, IssueState.CONFIRMED)


class KillSwitchAndBlockTests(FaultTestCase):
    def test_the_flag_stops_riders_but_not_moderators(self):
        set_flag(False)
        self.assertEqual(self.broken(self.a).error, ERR.DISABLED)
        self.assertEqual(self.counts(), (0, 0, 0))
        self.assertEqual(self.broken(self.mod).outcome, OUT.RECORDED)
        self.assertEqual(self.works(self.a, 1).error, ERR.DISABLED)

    def test_a_missing_flag_row_is_off(self):
        FeatureFlag.objects.filter(name=FeatureFlagType.ASSET_FAULTS).delete()
        self.assertEqual(self.broken(self.a).error, ERR.DISABLED)

    def test_a_blocked_account_cannot_report_vote_or_undo(self):
        first = self.broken(self.a)
        User.objects.filter(pk=self.a.pk).update(is_blocked=True)
        self.assertEqual(
            self.broken(self.a, 0.1, asset=self.escalator).error, ERR.BLOCKED
        )
        self.assertEqual(self.works(self.a, 0.1).error, ERR.BLOCKED)
        result = faults.retract(Writer.user(self.a.pk), first.entry_id, now=at(0.1))
        self.assertEqual(result.error, ERR.BLOCKED)
        self.assertEqual(Report.available_objects.count(), 1)


class LimitTests(FaultTestCase):
    def test_five_new_issues_a_day_undone_ones_included(self):
        units = [make_unit(self.station) for _ in range(6)]
        for n, unit in enumerate(units[:5]):
            result = self.broken(self.a, n * 0.1, asset=unit)
            self.assertEqual(result.outcome, OUT.RECORDED)
        faults.retract(Writer.user(self.a.pk), result.entry_id, now=at(0.45))
        result = self.broken(self.a, 0.5, asset=units[5])
        self.assertEqual(result.error, ERR.LIMIT_REACHED)
        self.assertFalse(Issue.objects.filter(asset=units[5]).exists())
        # joining an open issue is not a new issue; a day later it counts again
        self.assertEqual(self.broken(self.b, 1, asset=units[5]).outcome, OUT.RECORDED)
        self.assertEqual(self.broken(self.a, 1.1, asset=units[5]).outcome, OUT.RECORDED)
        self.assertEqual(
            self.broken(self.a, 24.1, asset=units[4]).outcome, OUT.RECORDED
        )

    def test_sixty_entries_a_day_from_both_tables(self):
        units = [make_unit(self.station) for _ in range(31)]
        for n, unit in enumerate(units):
            self.broken(self.mod, n * 0.001, asset=unit)
        self.broken(self.c, 0.5, asset=units[0], label_seen="L1")  # a report
        for n, unit in enumerate(units[1:30]):
            self.broken(self.c, 0.6 + n * 0.001, asset=unit)  # 29 votes
        for n, unit in enumerate(units[:30]):
            result = self.works(self.c, 1 + n * 0.001, asset=unit)  # 30 votes
            self.assertIsNone(result.error, n)
        reports = Report.all_objects.filter(reporter=self.c).count()
        votes = Vote.all_objects.filter(user=self.c).count()
        self.assertEqual((reports, votes), (1, 59))
        # undone ones still count
        Vote.all_objects.filter(user=self.c).update(is_removed=True)
        result = self.broken(self.c, 2, asset=units[30])
        self.assertEqual(result.error, ERR.LIMIT_REACHED)
        self.assertEqual(
            self.works(self.c, 2, asset=units[30]).error, ERR.LIMIT_REACHED
        )
        # the report at 0.5 h leaves the 24-hour window
        self.assertEqual(
            self.broken(self.c, 24.5, asset=units[30]).outcome, OUT.RECORDED
        )

    def test_moderators_are_not_limited(self):
        units = [make_unit(self.station) for _ in range(7)]
        for n, unit in enumerate(units):
            self.assertEqual(
                self.broken(self.mod, n * 0.01, asset=unit).outcome, OUT.RECORDED
            )
        self.assertEqual(
            self.broken(self.mod, 0.1, asset=units[0]).outcome, OUT.RECORDED
        )


class UndoTests(FaultTestCase):
    def test_undo_a_vote_within_the_window(self):
        self.broken(self.a)
        vote = self.broken(self.b, 0.05)
        result = faults.retract(Writer.user(self.b.pk), vote.entry_id, now=at(0.25))
        self.assertEqual(result.outcome, OUT.RECORDED)
        self.assertTrue(Vote.all_objects.get().is_removed)
        issue = self.issue()
        self.assertEqual((issue.state, issue.confirmed_at), (IssueState.REPORTED, None))
        # undoing again answers the same and writes nothing
        self.assertEqual(
            faults.retract(Writer.user(self.b.pk), vote.entry_id, now=at(0.26)), result
        )

    def test_undo_too_late(self):
        first = self.broken(self.a)
        late = at(0) + timedelta(minutes=15, seconds=1)
        result = faults.retract(Writer.user(self.a.pk), first.entry_id, now=late)
        self.assertEqual(result.error, ERR.UNDO_EXPIRED)
        self.assertFalse(Report.all_objects.get().is_removed)

    def test_not_found_and_not_yours_answer_the_same(self):
        first = self.broken(self.a)
        vote = self.broken(self.b, 0.01)
        other = faults.retract(Writer.user(self.c.pk), first.entry_id, now=at(0.02))
        other_vote = faults.retract(Writer.user(self.c.pk), vote.entry_id, now=at(0.02))
        missing = faults.retract(
            Writer.user(self.c.pk), f"r:{uuid.uuid4()}", now=at(0.02)
        )
        self.assertEqual(other, missing)
        self.assertEqual(other_vote, missing)
        self.assertEqual(missing.error, ERR.CHANGED)
        self.assertEqual(Report.available_objects.count(), 1)
        for bad in ("x:1", "r:nope", "v:x", "v:1:2", ""):
            with self.subTest(bad), self.assertRaises(FaultInputError):
                faults.retract(Writer.user(self.c.pk), bad, now=at(0.02))

    def test_undo_that_would_make_two_open_issues_is_refused(self):
        self.broken(self.a)
        fixed = self.works(self.a, 0.05)
        self.broken(self.b, 0.1)
        result = faults.retract(Writer.user(self.a.pk), fixed.entry_id, now=at(0.15))
        self.assertEqual(result.error, ERR.UNDO_REFUSED)
        self.assertEqual(
            live_states(self.lift),
            [
                (IssueState.RESOLVED, ResolutionKind.REPORTER),
                (IssueState.REPORTED, None),
            ],
        )
        self.assertFalse(Vote.all_objects.get(user=self.a).is_removed)

    def test_the_opener_undoing_keeps_the_votes_on_their_report(self):
        opener = self.broken(self.a)
        self.broken(self.b, 0.1)
        faults.retract(Writer.user(self.a.pk), opener.entry_id, now=at(0.2))
        report = Report.all_objects.get()
        self.assertTrue(report.is_removed)
        vote = Vote.available_objects.get()  # still points at the retracted report
        self.assertEqual(vote.report, report)
        issue = self.issue()
        self.assertEqual((issue.state, issue.rider_count), (IssueState.REPORTED, 1))
        self.assertEqual(issue.opened_at, at(0.1))
        entries = board.load_entries([issue.pk])[issue.pk]
        ev = lifecycle.evaluate(entries)
        self.assertEqual(lifecycle.tally(ev), (1, 0))
        self.assertEqual(lifecycle.side(ev, self.b.pk), lifecycle.EntryKind.BROKEN)

    def test_undoing_the_only_broken_withdraws_and_hides_a_rider_unit(self):
        unit = make_unit(self.station, source=AssetSource.RIDER, is_verified=False)
        first = self.broken(self.a, 0, asset=unit)
        result = faults.retract(Writer.user(self.a.pk), first.entry_id, now=at(0.2))
        self.assertEqual(result.outcome, OUT.RECORDED)
        issue = self.issue(unit)
        self.assertEqual(issue.state, IssueState.DISMISSED)
        self.assertEqual((issue.opened_at, issue.closed_at), (at(0), at(0.2)))
        resolution = Resolution.available_objects.get(issue=issue)
        self.assertEqual(resolution.kind, ResolutionKind.WITHDRAWN)
        self.assertFalse(resolution.reports.exists())
        unit.refresh_from_db()
        self.assertTrue(unit.is_hidden)
        self.lift.refresh_from_db()
        self.assertFalse(self.lift.is_hidden)  # a team unit is never hidden

    def test_undo_retracts_the_issues_automatic_close(self):
        self.broken(self.a)
        self.works(self.b, 1)
        n3 = make_user("n3", at(72))
        late = self.works(n3, 72.9)  # a new account: recorded, not counted
        self.assertEqual(late.outcome, OUT.RECORDED_NOT_COUNTED)
        faults.sweep(at(73.1))
        self.assertEqual(self.issue().state, IssueState.RESOLVED)
        faults.retract(Writer.user(n3.pk), late.entry_id, now=at(73.1))
        autos = Report.all_objects.filter(type=ReportType.AUTO_RESOLVE)
        self.assertEqual(autos.count(), 2)  # retracted, then due again: closed again
        self.assertEqual(autos.filter(is_removed=False).count(), 1)
        issue = self.issue()
        self.assertEqual((issue.state, issue.closed_at), (IssueState.RESOLVED, at(73)))

    def test_undo_reopens_and_a_removal_is_held_open(self):
        self.broken(self.a)
        self.works(self.c, 1)
        late_works = self.works(self.e, 1.2)  # c and e: RIDERS
        self.assertEqual(self.issue().state, IssueState.RESOLVED)
        faults.retract(Writer.user(self.e.pk), late_works.entry_id, now=at(1.3))
        self.assertEqual(self.issue().state, IssueState.FIX_REPORTED)
        # a "broken" undone that would leave two "works" counting: held open
        self.broken(self.b, 2)
        self.works(self.e, 2.1)
        bvote = Vote.all_objects.get(user=self.b)
        self.assertEqual(self.issue().state, IssueState.FIX_REPORTED)
        with self.captureOnCommitCallbacks(execute=True):
            faults.retract(Writer.user(self.b.pk), f"v:{bvote.pk}", now=at(2.2))
        issue = self.issue()
        self.assertEqual(issue.state, IssueState.REPORTED)
        self.assertTrue(issue.needs_review)
        self.assertEqual(
            Report.all_objects.filter(type=ReportType.HOLD, issue=issue).count(), 1
        )
        hold = Report.all_objects.get(type=ReportType.HOLD)
        self.assertEqual(
            (hold.reporter, hold.source, hold.occurred_at),
            (None, ReportSource.SYSTEM, at(2.2)),
        )
        self.assertIn(AlertTrigger.NEEDS_REVIEW, self.triggers())

    def test_undo_a_team_claim(self):
        Asset.objects.filter(pk=self.lift.pk).update(
            status=AssetStatus.UNDER_MAINTENANCE
        )
        claim = self.works(self.a)
        result = faults.retract(Writer.user(self.a.pk), claim.entry_id, now=at(0.1))
        self.assertEqual(result.outcome, OUT.RECORDED)
        self.assertTrue(Report.all_objects.get().is_removed)


class RetractAllTests(FaultTestCase):
    def test_blocks_and_retracts_reports_and_votes(self):
        self.broken(self.a)
        self.broken(self.b, 1)
        self.broken(self.b, 1, asset=self.escalator, problem="STOPPED")
        result = faults.retract_all_by_user(self.b.pk, now=at(2))
        self.assertTrue(User.objects.get(pk=self.b.pk).is_blocked)
        self.assertFalse(Report.available_objects.filter(reporter=self.b).exists())
        self.assertFalse(Vote.available_objects.filter(user=self.b).exists())
        self.assertEqual(Report.available_objects.filter(reporter=self.a).count(), 1)
        self.assertEqual((result.reports, result.votes), (1, 1))
        self.assertEqual(self.issue().state, IssueState.REPORTED)
        self.assertEqual(self.issue(self.escalator).state, IssueState.DISMISSED)
        self.assertEqual(result.withdrawn, [self.issue(self.escalator).pk])

    def test_a_later_issue_review_flag_follows_a_withdrawn_earlier_one(self):
        # Found by test_fault_random: a closed later issue kept a stale flag.
        self.broken(self.a)
        self.works(self.a, 1)  # resolved by its reporter
        later = self.broken(self.b, 2)  # opened within 24 hours of that close
        self.works(self.b, 3)
        self.assertTrue(Issue.objects.get(pk=later.issue_id).needs_review)
        faults.retract_all_by_user(self.a.pk, now=at(4))
        self.assertEqual(live_states(self.lift)[0][0], IssueState.DISMISSED)
        later_issue = Issue.objects.get(pk=later.issue_id)
        self.assertEqual(later_issue.state, IssueState.RESOLVED)
        self.assertFalse(later_issue.needs_review)

    def test_combines_two_open_issues_and_keeps_every_report(self):
        x, y = make_user("x"), make_user("y")
        first = self.broken(self.a)
        self.works(x, 1)
        self.works(y, 2)  # two riders close the unconfirmed issue
        second = self.broken(self.b, 3)  # a new issue
        self.broken(self.c, 3.5, label_seen="L2")  # a report on the new issue
        undone = self.broken(self.e, 3.6)
        faults.retract(Writer.user(self.e.pk), undone.entry_id, now=at(3.7))
        before = Vote.all_objects.count()
        preview = faults.retract_all_by_user(y.pk, now=at(4), dry_run=True)
        self.assertEqual(preview.reopened, [first.issue_id])
        self.assertEqual(preview.combined, [(second.issue_id, first.issue_id)])
        self.assertFalse(User.objects.get(pk=y.pk).is_blocked)  # nothing changed
        self.assertEqual(
            Issue.objects.get(pk=second.issue_id).state, IssueState.CONFIRMED
        )
        result = faults.retract_all_by_user(y.pk, now=at(4))
        self.assertEqual(result.reopened, preview.reopened)
        kept = Issue.objects.get(pk=first.issue_id)
        emptied = Issue.objects.get(pk=second.issue_id)
        self.assertEqual((kept.state, kept.rider_count), (IssueState.CONFIRMED, 3))
        self.assertEqual(kept.opened_at, at(0))
        self.assertEqual(emptied.state, IssueState.DISMISSED)
        self.assertEqual(emptied.closed_at, at(4))
        self.assertEqual(
            Resolution.available_objects.get(issue=emptied).kind,
            ResolutionKind.DUPLICATE,
        )
        # every report moved, retracted ones included; votes followed them
        self.assertFalse(Report.all_objects.filter(issue=emptied).exists())
        self.assertEqual(Report.all_objects.filter(issue=kept).count(), 3)
        self.assertEqual(Vote.all_objects.count(), before)
        self.assertTrue(Vote.all_objects.get(user=self.e).is_removed)
        self.assertEqual(Vote.all_objects.get(user=self.e).report.issue_id, kept.pk)
        self.assertEqual(Issue.objects.filter(state__in=OPEN).count(), 1)
        self.assert_asset_invariant()

    def test_never_closes_an_issue_that_still_has_a_broken(self):
        d = make_user("d")
        self.broken(self.a)
        self.works(self.c, 1)
        self.broken(self.b, 1.5)
        self.works(d, 2)
        self.assertEqual(self.issue().state, IssueState.FIX_REPORTED)
        faults.retract_all_by_user(self.b.pk, now=at(3))
        issue = self.issue()
        self.assertEqual(issue.state, IssueState.REPORTED)
        self.assertTrue(issue.needs_review)
        self.assertIsNone(issue.first_working_at)
        self.assertEqual(Report.all_objects.filter(type=ReportType.HOLD).count(), 1)

    def test_a_retracted_report_and_its_votes_survive(self):
        opener = self.broken(self.a)
        self.broken(self.b, 0.1)
        faults.retract(Writer.user(self.a.pk), opener.entry_id, now=at(0.2))
        faults.retract_all_by_user(self.c.pk, now=at(1))  # c wrote nothing
        self.assertTrue(Report.all_objects.get().is_removed)
        self.assertFalse(Vote.all_objects.get().is_removed)
        self.assertTrue(User.objects.get(pk=self.c.pk).is_blocked)

    def test_bulk_paths_send_no_per_issue_alerts(self):
        self.broken(self.a)
        self.works(self.c, 1)
        self.broken(self.b, 1.5)
        self.works(self.e, 2)
        self.alert.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            faults.retract_all_by_user(self.b.pk, now=at(3))
        self.assertTrue(self.issue().needs_review)
        self.alert.assert_not_called()


class MergeTests(FaultTestCase):
    def rider_unit(self, **fields: object) -> Asset:
        fields.setdefault("source", AssetSource.RIDER)
        fields.setdefault("is_verified", False)
        return make_unit(self.station, **fields)

    def test_moves_everything_and_combines_open_issues(self):
        source = self.rider_unit()
        target_issue = self.broken(self.a)
        self.works(self.c, 1)
        self.broken(self.b, 0.5, asset=source)
        self.works(self.e, 2, asset=source)  # c and e together would close it
        old = self.rider_unit()
        uploader = make_user("uploader")
        media = Media.objects.create(uploader=uploader)
        shared = Media.objects.create(uploader=uploader)
        AssetMedia.objects.create(asset=source, media=media)
        AssetMedia.objects.create(asset=source, media=shared)
        AssetMedia.objects.create(asset=self.lift, media=shared)
        result = faults.merge_units(source.pk, self.lift.pk, now=at(3))
        self.assertEqual(result.outcome, OUT.RECORDED)
        self.assertFalse(Asset.objects.filter(pk=source.pk).exists())
        self.assertEqual(Issue.objects.filter(asset=self.lift).count(), 2)
        kept = Issue.objects.get(pk=target_issue.issue_id)
        self.assertEqual(kept.state, IssueState.CONFIRMED)  # held open
        self.assertTrue(kept.needs_review)
        self.assertEqual(kept.rider_count, 2)
        self.assertEqual(
            set(AssetMedia.objects.values_list("asset_id", "media_id")),
            {(self.lift.pk, media.pk), (self.lift.pk, shared.pk)},
        )
        self.assertEqual(Vote.all_objects.count(), 2)
        self.assertEqual(Issue.objects.filter(state__in=OPEN).count(), 1)
        self.assert_asset_invariant()
        self.assertTrue(Asset.objects.filter(pk=old.pk).exists())

    def test_moves_team_claims_and_retracted_rows(self):
        source = self.rider_unit()
        first = self.broken(self.a, asset=source)
        faults.retract(Writer.user(self.a.pk), first.entry_id, now=at(0.1))
        Asset.objects.filter(pk=source.pk).update(is_hidden=False)
        claim = Report.all_objects.create(
            asset=source, reporter=self.b, type=ReportType.RESOLUTION
        )
        faults.merge_units(source.pk, self.lift.pk, now=at(1))
        self.assertEqual(
            set(Report.all_objects.values_list("asset_id", flat=True)), {self.lift.pk}
        )
        self.assertTrue(Report.all_objects.get(pk=first.entry_id[2:]).is_removed)
        self.assertEqual(Report.all_objects.get(pk=claim.pk).asset, self.lift)
        self.assert_asset_invariant()

    def test_only_an_unverified_unmarked_unit_of_the_same_kind_and_station(self):
        other_station = Station.objects.create(display_name="Pasar Seni")
        cases = {
            "verified": self.rider_unit(is_verified=True),
            "team marked": self.rider_unit(status=AssetStatus.UNDER_MAINTENANCE),
            "other class": make_unit(
                self.station,
                AssetType.ESCALATOR,
                source=AssetSource.RIDER,
                is_verified=False,
            ),
            "other station": make_unit(
                other_station, source=AssetSource.RIDER, is_verified=False
            ),
        }
        for name, source in cases.items():
            with self.subTest(name), self.assertRaises(FaultInputError):
                faults.merge_units(source.pk, self.lift.pk, now=at(1))
        with self.assertRaises(FaultInputError):
            faults.merge_units(self.lift.pk, self.lift.pk, now=at(1))
        self.assertEqual(
            faults.merge_units(10**9, self.lift.pk, now=at(1)).error, ERR.UNIT_GONE
        )


class ModerationTests(FaultTestCase):
    def test_dismiss_with_what_the_page_showed(self):
        self.broken(self.a)
        seen = self.issue().last_broken_at
        self.broken(self.b, 1)
        issue = self.issue()
        stale = faults.moderate_issue(
            Writer.admin(),
            issue.pk,
            dismiss=DismissReason.INVALID,
            seen_last_broken_at=seen,
            now=at(2),
        )
        self.assertEqual(stale.error, ERR.CHANGED)
        self.assertEqual(self.issue().state, IssueState.CONFIRMED)
        result = faults.moderate_issue(
            Writer.admin(),
            issue.pk,
            dismiss=DismissReason.DUPLICATE,
            seen_last_broken_at=issue.last_broken_at,
            now=at(2),
        )
        self.assertEqual(result.outcome, OUT.RECORDED)
        issue.refresh_from_db()
        self.assertEqual((issue.state, issue.closed_at), (IssueState.DISMISSED, at(2)))
        self.assertEqual(
            Resolution.available_objects.get(issue=issue).kind,
            ResolutionKind.DUPLICATE,
        )
        row = Report.all_objects.get(type=ReportType.DISMISS)
        self.assertEqual(
            (row.reporter, row.from_moderator, row.source, row.dismiss_reason),
            (None, True, ReportSource.ADMIN, DismissReason.DUPLICATE),
        )
        again = faults.moderate_issue(
            Writer.admin(),
            issue.pk,
            dismiss=DismissReason.DUPLICATE,
            seen_last_broken_at=issue.last_broken_at,
            now=at(3),
        )
        self.assertEqual(again.error, ERR.CHANGED)  # no longer open

    def test_dismiss_needs_what_the_page_showed(self):
        self.broken(self.a)
        with self.assertRaises(FaultInputError):
            faults.moderate_issue(
                Writer.admin(), self.issue().pk, dismiss=DismissReason.INVALID
            )

    def test_a_rider_cannot_moderate(self):
        self.broken(self.a)
        with self.assertRaises(PermissionError):
            faults.moderate_issue(
                Writer.user(self.b.pk), self.issue().pk, mark_reviewed=True
            )

    def test_mark_reviewed(self):
        self.broken(self.a)
        self.broken(self.b, 0.1)
        for n, rider in enumerate((self.c, self.e)):
            self.works(rider, 1 + 2 * n)
            self.broken(self.a, 2 + 2 * n)  # a dispute each time
        issue = self.issue()
        self.assertTrue(issue.needs_review)
        result = faults.moderate_issue(
            Writer.admin(), issue.pk, mark_reviewed=True, now=at(5)
        )
        self.assertEqual(result.outcome, OUT.RECORDED)
        issue.refresh_from_db()
        self.assertEqual((issue.reviewed_at, issue.needs_review), (at(5), False))

    def test_settle_a_team_claim(self):
        Asset.objects.filter(pk=self.lift.pk).update(
            status=AssetStatus.UNDER_MAINTENANCE
        )
        claim = self.works(self.a)
        result = faults.settle_team_claim(claim.entry_id, now=at(1))
        self.assertEqual(result.outcome, OUT.RECORDED)
        self.assertEqual(Report.all_objects.get().reviewed_at, at(1))
        self.broken(self.b, 2)
        report_id = Report.all_objects.get(reporter=self.b).pk
        self.assertEqual(
            faults.settle_team_claim(f"r:{report_id}", now=at(3)).error, ERR.CHANGED
        )

    def test_verify_a_unit(self):
        unit = make_unit(
            self.station, source=AssetSource.RIDER, is_verified=False, is_hidden=True
        )
        result = faults.verify_unit(unit.pk, now=at(1))
        self.assertEqual(result.outcome, OUT.RECORDED)
        unit.refresh_from_db()
        self.assertEqual(
            (unit.is_verified, unit.verified_at, unit.is_hidden), (True, at(1), False)
        )
        self.assertEqual(faults.verify_unit(10**9, now=at(1)).error, ERR.UNIT_GONE)


class NeedsReviewTests(FaultTestCase):
    def test_a_broken_within_a_day_of_the_previous_close(self):
        self.broken(self.a)
        self.works(self.a, 1)
        with self.captureOnCommitCallbacks(execute=True):
            result = self.broken(self.b, 24.5)
        issue = Issue.objects.get(pk=result.issue_id)
        self.assertTrue(issue.needs_review)
        self.assertIn(
            mock.call(
                AlertTrigger.NEEDS_REVIEW,
                asset_id=self.lift.pk,
                issue_id=issue.pk,
                entry_id=None,
            ),
            self.alert.call_args_list,
        )
        later = self.broken(self.c, 30, asset=self.escalator, problem="STOPPED")
        self.assertFalse(Issue.objects.get(pk=later.issue_id).needs_review)

    def test_a_new_lift_issue_alerts_once(self):
        with self.captureOnCommitCallbacks(execute=True):
            first = self.broken(self.a)
            self.broken(self.b, 1)
            self.broken(self.c, 1, asset=self.escalator, problem="STOPPED")
        self.alert.assert_called_once_with(
            AlertTrigger.NEW_LIFT_ISSUE,
            asset_id=self.lift.pk,
            issue_id=first.issue_id,
            entry_id=None,
        )

    def test_an_alert_failure_never_fails_the_write(self):
        self.alert.side_effect = RuntimeError("broker down")
        with self.captureOnCommitCallbacks(execute=True):
            result = self.broken(self.a)
        self.assertEqual(result.outcome, OUT.RECORDED)
        self.assertTrue(Issue.objects.filter(pk=result.issue_id).exists())


class SweepTests(FaultTestCase):
    def test_closes_a_quiet_one_report_issue_dated_when_due(self):
        self.broken(self.a)
        self.works(self.b, 1)
        self.assertEqual(faults.sweep(at(72.9)), 0)
        self.assertEqual(faults.sweep(at(74)), 1)
        issue = self.issue()
        self.assertEqual((issue.state, issue.closed_at), (IssueState.RESOLVED, at(73)))
        self.assertEqual(
            Resolution.available_objects.get(issue=issue).kind,
            ResolutionKind.NO_OBJECTION,
        )
        auto = Report.all_objects.get(type=ReportType.AUTO_RESOLVE)
        self.assertEqual(
            (auto.occurred_at, auto.reporter, auto.source),
            (at(73), None, ReportSource.SYSTEM),
        )
        before = self.counts()
        self.assertEqual(faults.sweep(at(75)), 0)  # idempotent
        self.assertEqual(self.counts(), before)
        self.assertEqual(
            board.unit_codes([self.lift], at(6 * 24))[self.lift.pk],
            lifecycle.UnitStatusCode.ONE_RIDER_SAYS_WORKS,
        )

    def test_silence_never_closes_a_confirmed_issue(self):
        self.broken(self.a)
        self.broken(self.b, 1)
        self.works(self.c, 2)
        self.assertEqual(faults.sweep(at(24 * 400)), 0)
        self.assertEqual(self.issue().state, IssueState.FIX_REPORTED)
        self.assertEqual(
            board.unit_codes([self.lift], at(32 * 24))[self.lift.pk],
            lifecycle.UnitStatusCode.STATUS_UNKNOWN,
        )

    def test_closes_nothing_while_the_flag_is_off(self):
        self.broken(self.a)
        self.works(self.b, 1)
        set_flag(False)
        self.assertEqual(faults.sweep(at(80)), 0)
        self.assertEqual(self.issue().state, IssueState.FIX_REPORTED)

    def test_a_write_applies_a_due_close_first(self):
        first = self.broken(self.a)
        self.works(self.b, 1)
        later = self.broken(self.c, 80)  # opens a new issue, not a dispute
        self.assertNotEqual(later.issue_id, first.issue_id)
        self.assertEqual(
            Issue.objects.get(pk=first.issue_id).state, IssueState.RESOLVED
        )
        self.assertFalse(Report.all_objects.get(reporter=self.c).is_dispute)

    def test_the_hourly_task(self):
        from reporting import tasks
        from rosak.celery import app

        self.broken(self.a)
        self.works(self.b, 1)
        with mock.patch.object(faults, "sweep", return_value=1) as sweep:
            self.assertEqual(tasks.sweep_asset_issues.apply().get(), 1)
        sweep.assert_called_once_with()
        entry = app.conf.beat_schedule["sweep_asset_issues"]
        self.assertEqual(entry["task"], "reporting.tasks.sweep_asset_issues")
        self.assertEqual(str(entry["schedule"]._orig_minute), "7")
        self.assertEqual(tasks.sweep_asset_issues.max_retries, 3)


class AddUnitTests(FaultTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.kjl = Line.objects.create(
            code="LRT KJL", display_name="KJ", display_color="#f00"
        )
        cls.kgl = Line.objects.create(
            code="MRT KGL", display_name="KG", display_color="#0f0"
        )
        cls.far = Line.objects.create(
            code="LRT AGL", display_name="AG", display_color="#00f"
        )
        StationLine.objects.create(
            station=cls.station,
            line=cls.kjl,
            display_name="KJ",
            internal_representation="KJ15",
        )
        StationLine.objects.create(
            station=cls.station,
            line=cls.kgl,
            display_name="KG",
            internal_representation="KG15",
        )

    def add(
        self,
        user: User | None = None,
        hours: float = 0,
        key: uuid.UUID | None = None,
        **unit: object,
    ) -> faults.FaultResult:
        unit.setdefault("station_id", self.station.pk)
        unit.setdefault("kind", AssetType.LIFT)
        return faults.report_problem(
            Writer.user((user or self.a).pk),
            new_unit=NewUnit(**unit),  # type: ignore[arg-type]
            client_key=key or uuid.uuid4(),
            now=at(hours),
        )

    def test_adds_an_unverified_rider_unit_and_reports_it(self):
        Asset.objects.all().delete()
        with self.captureOnCommitCallbacks(execute=True):
            result = self.add(
                line_id=self.kjl.pk,
                levels=[StationLevel.PLATFORM, StationLevel.CONCOURSE],
                platforms=["1a"],
                entrance="",
                location_hint="  by the ticket machines ",
            )
        self.assertEqual(result.outcome, OUT.RECORDED)
        unit = Asset.objects.get(pk=result.asset_id)
        self.assertEqual(
            (unit.source, unit.is_verified, unit.status, unit.is_hidden),
            (AssetSource.RIDER, False, AssetStatus.IN_OPERATION, False),
        )
        self.assertEqual(unit.short_description, "KJ: Ticket level to platform 1A")
        self.assertEqual(unit.platforms, ["1A"])
        report = Report.all_objects.get()
        self.assertEqual(report.location_hint, "by the ticket machines")
        self.assertEqual(report.problem, "NOT_WORKING")
        self.assertEqual(
            self.triggers(),
            [AlertTrigger.NEW_LIFT_ISSUE, AlertTrigger.RIDER_ADDED_UNIT],
        )

    def test_similar_units_are_offered_first(self):
        listed = make_unit(
            self.station,
            line=self.kjl,
            levels=[StationLevel.CONCOURSE],
            platforms=["1"],
        )
        ruled_out = [
            make_unit(self.station, line=self.kgl),
            make_unit(self.station, platforms=["3"]),
            make_unit(self.station, entrance="B"),
            make_unit(self.station, inside_gates=False),
            make_unit(self.station, levels=[StationLevel.STREET]),
            make_unit(self.station, floor_labels=["G", "3"]),
            make_unit(self.station, line=self.kjl, is_hidden=True),
            make_unit(self.station, AssetType.ESCALATOR),
        ]
        details = dict(
            line_id=self.kjl.pk,
            levels=[StationLevel.CONCOURSE, StationLevel.PLATFORM],
            platforms=["1", "2"],
            entrance="A",
            inside_gates=True,
            floor_labels=["G", "1"],
        )
        expected = {listed.pk, self.lift.pk}  # missing details never rule out
        result = self.add(**details)
        self.assertEqual(result.error, ERR.SIMILAR_UNIT)
        self.assertEqual(set(result.similar_asset_ids), expected)
        self.assertEqual(Report.all_objects.count(), 0)
        found = faults.similar_units(
            NewUnit(station_id=self.station.pk, kind="LIFT", **details)
        )
        self.assertEqual({u.pk for u in found}, expected)
        self.assertFalse({u.pk for u in ruled_out} & {u.pk for u in found})
        # "a different one": created, with a name of its own
        created = self.add(is_different_unit=True, **details)
        self.assertEqual(created.outcome, OUT.RECORDED)
        self.assertNotIn(created.asset_id, expected)

    def test_a_retry_finds_the_unit_it_created(self):
        Asset.objects.all().delete()
        key = uuid.uuid4()
        first = self.add(key=key, line_id=self.kjl.pk)
        again = self.add(hours=0.1, key=key, line_id=self.kjl.pk)
        self.assertEqual(again, first)
        self.assertEqual(Asset.objects.count(), 1)

    def test_an_exact_hidden_unit_is_reused_and_shown_again(self):
        Asset.objects.all().delete()
        first = self.add(line_id=self.kjl.pk, entrance="a")
        faults.retract(Writer.user(self.a.pk), first.entry_id, now=at(0.1))
        hidden = Asset.objects.get()
        self.assertTrue(hidden.is_hidden)
        result = self.add(self.b, 1, line_id=self.kjl.pk, entrance="A")
        self.assertEqual(result.asset_id, hidden.pk)
        hidden.refresh_from_db()
        self.assertFalse(hidden.is_hidden)
        self.assertEqual(Asset.objects.count(), 1)

    def test_rider_input_is_checked(self):
        bad = [
            dict(kind="TOILET"),
            dict(line_id=self.far.pk),  # does not serve the station
            dict(station_id=10**9),
            dict(platforms=["0"]),
            dict(platforms=[str(n) for n in range(1, 10)]),
            dict(floor_labels=["G-1"]),
            dict(entrance="AB"),
            dict(levels=["ROOF"]),
            dict(going_up=True),  # escalators only
            dict(location_hint="x" * 121),
        ]
        for unit in bad:
            with self.subTest(unit), self.assertRaises(FaultInputError):
                self.add(**unit)
        self.assertEqual(Report.all_objects.count(), 0)

    def test_an_escalator_needs_its_problem_and_writes_nothing_without(self):
        Asset.objects.all().delete()
        result = faults.report_problem(
            Writer.user(self.a.pk),
            new_unit=NewUnit(
                station_id=self.station.pk, kind="ESCALATOR", going_up=True
            ),
            client_key=uuid.uuid4(),
            now=at(0),
        )
        self.assertEqual(result.error, ERR.PROBLEM_REQUIRED)
        self.assertFalse(Asset.objects.exists())

    def test_the_new_issue_limit_writes_no_unit(self):
        units = [make_unit(self.station) for _ in range(5)]
        for n, unit in enumerate(units):
            self.broken(self.c, n * 0.01, asset=unit)
        count = Asset.objects.count()
        result = self.add(self.c, 0.5, line_id=self.kjl.pk, is_different_unit=True)
        self.assertEqual(result.error, ERR.LIMIT_REACHED)
        self.assertEqual(Asset.objects.count(), count)


class BoardTests(FaultTestCase):
    def test_codes_and_banner_for_a_whole_board_in_fixed_queries(self):
        lifts = [make_unit(self.station) for _ in range(6)]
        self.broken(self.a, 0, asset=lifts[0])  # reported
        self.broken(self.a, 0, asset=lifts[1])
        self.broken(self.b, 1, asset=lifts[1])  # confirmed
        self.broken(self.a, 0, asset=lifts[2])
        self.works(self.mod, 1, asset=lifts[2], seen_last_broken_at=at(0))
        Asset.objects.filter(pk=lifts[3].pk).update(
            status=AssetStatus.UNDER_MAINTENANCE
        )
        self.broken(self.a, 0, asset=self.escalator, problem="CLOSED_OFF")
        self.broken(self.b, 0.5, asset=self.escalator)
        units = list(Asset.objects.filter(station=self.station))
        with self.assertNumQueries(1):
            codes = board.unit_codes(units, at(2))
        C = lifecycle.UnitStatusCode
        self.assertEqual(
            [codes[u.pk] for u in lifts],
            [
                C.REPORTED_BROKEN,
                C.BROKEN_CONFIRMED,
                C.CHECKED_WORKING,
                C.TEAM_MAINTENANCE,
                C.NO_CURRENT_REPORTS,
                C.NO_CURRENT_REPORTS,
            ],
        )
        self.assertEqual(codes[self.escalator.pk], C.BROKEN_CONFIRMED)
        with self.assertNumQueries(0):
            self.assertEqual(board.station_banner(units, codes), (2, 1))

    def test_entries_for_many_issues_in_two_queries(self):
        first = self.broken(self.a)
        self.broken(self.b, 1)
        self.works(self.c, 2)
        second = self.broken(self.a, 0, asset=self.escalator, problem="STOPPED")
        with self.assertNumQueries(2):
            entries = board.load_entries([first.issue_id, second.issue_id])
        kinds = [e.kind for e in sorted(entries[first.issue_id], key=lambda e: e.at)]
        self.assertEqual(
            kinds,
            [
                lifecycle.EntryKind.BROKEN,
                lifecycle.EntryKind.BROKEN,
                lifecycle.EntryKind.WORKING,
            ],
        )
        self.assertEqual(len(entries[second.issue_id]), 1)

    def test_the_tally_and_my_side_with_an_overtaken_works(self):
        result = self.broken(self.a)
        self.works(self.b, 1)
        self.broken(self.c, 2)
        ev = lifecycle.evaluate(board.load_entries([result.issue_id])[result.issue_id])
        self.assertEqual(lifecycle.tally(ev), (2, 0))
        self.assertIsNone(lifecycle.side(ev, self.b.pk))  # overtaken: not selected
        self.assertEqual(lifecycle.side(ev, self.c.pk), lifecycle.EntryKind.BROKEN)

    def test_is_moderator(self):
        self.assertTrue(faults.is_moderator(self.mod.pk))
        self.assertFalse(faults.is_moderator(self.a.pk))


class StoredProjectionTests(FaultTestCase):
    def test_the_stored_issue_equals_the_rules_over_its_live_entries(self):
        self.broken(self.a)
        self.works(self.c, 1)
        self.broken(self.b, 2)
        self.works(self.e, 3)
        self.works(self.c, 4)
        issue = self.issue()
        ev = lifecycle.evaluate(board.load_entries([issue.pk])[issue.pk])
        stored = (
            issue.state,
            issue.rider_count,
            issue.opened_at,
            issue.last_broken_at,
            issue.last_entry_at,
            issue.confirmed_at,
            issue.first_working_at,
            issue.closed_at,
        )
        derived = (
            ev.state,
            ev.rider_count,
            ev.opened_at,
            ev.last_broken_at,
            ev.last_entry_at,
            ev.confirmed_at,
            ev.first_working_at,
            ev.closed_at,
        )
        self.assertEqual(stored, derived)
        resolution = Resolution.available_objects.get(issue=issue)
        linked = set(
            ReportResolution.objects.filter(resolution=resolution).values_list(
                "report_id", flat=True
            )
        )
        reports = {e for e in ev.resolves if e.startswith("r:")}
        self.assertEqual({f"r:{pk}" for pk in linked}, reports)
        self.assertEqual(len(ev.resolves), 2)  # a's report and b's vote
