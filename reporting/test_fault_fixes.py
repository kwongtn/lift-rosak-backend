"""Station equipment faults: fixes from the reviews of packages 1a-2, 1a-3 and 1a-4.

The services read the clock after their locks; an undo or a dismissal whose entry or
issue a merge moved while it waited answers `CHANGED`; the retract-all confirmation
runs once; undone team claims count; a team mark shows a hidden unit; only an
unverified rider unit is shown again; the admin pages; the sweep's flag read; one
rules evaluation per issue per request; the alert dedupe keys; and the loaders that
several mutations of one document share. Times are naive Kuala Lumpur.
"""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from unittest import mock

from django.forms import modelform_factory
from django.urls import reverse

from common.models import User
from operation.admin import AssetAdminForm
from operation.enums import AssetSource, AssetStatus, AssetType, StationLevel
from operation.models import Asset
from reporting.enums import (
    AssetReportError,
    AssetReportOutcome,
    DismissReason,
    IssueState,
    ReportType,
)
from reporting.models import Issue, Report, Vote
from reporting.schema import loaders
from reporting.services import faults, lifecycle
from reporting.services.faults import NewUnit, Writer
from reporting.tasks import send_moderator_alert, send_quiet_close_summary
from reporting.test_fault_admin import AdminActionTestCase, messages
from reporting.test_fault_alerts import AlertTestCase, ago
from reporting.test_fault_graphql import GraphQLFaultTestCase, at, gql
from reporting.test_fault_services import FaultTestCase, make_unit

ERR = AssetReportError
OUT = AssetReportOutcome
STREET = StationLevel.STREET


@contextmanager
def ticking_clock(start: datetime) -> Iterator[list[datetime]]:
    """`timezone.now()` reads a clock that moves on one minute each time a write
    takes an advisory lock; yields the times the locks were taken, in order."""
    clock = [start]
    taken: list[datetime] = []
    take = faults._lock

    def lock(kind: int, key: int) -> None:
        take(kind, key)
        clock[0] += timedelta(minutes=1)
        taken.append(clock[0])

    with (
        mock.patch.object(faults, "_lock", lock),
        mock.patch("django.utils.timezone.now", lambda: clock[0]),
    ):
        yield taken


@contextmanager
def merged_while_waiting(
    source: Asset, target: Asset, when: datetime
) -> Iterator[None]:
    """`merge_units(source, target)` commits just before a write gets `source`'s
    asset lock, as if the merge had held it while the write waited."""
    take = faults._lock
    pending = [True]

    def lock(kind: int, key: int) -> None:
        if pending and (kind, key) == (faults.LOCK_ASSET, source.pk):
            pending.clear()
            faults.merge_units(source.pk, target.pk, now=when)
        take(kind, key)

    with mock.patch.object(faults, "_lock", lock):
        yield


def written_at(entry_id: str) -> datetime:
    kind, pk = faults.parse_entry_id(entry_id)
    return (Report if kind == "r" else Vote).all_objects.get(pk=pk).occurred_at


def rider_unit(station, **fields) -> Asset:
    return make_unit(station, source=AssetSource.RIDER, is_verified=False, **fields)


class ClockAfterLocksTests(FaultTestCase):
    """Without a `now`, a write reads the clock once its last lock is held, so entry
    times follow the order the locks were granted: a "works" committed while retract
    all waited is older than retract all's hold row (product spec 8.1 rule 8)."""

    def test_a_broken_on_a_listed_unit(self):
        self.broken(self.a)
        with ticking_clock(at(1)) as taken:
            result = faults.report_problem(
                Writer.user(self.b.pk), asset_id=self.lift.pk, client_key=uuid.uuid4()
            )
        self.assertEqual(len(taken), 2)  # the user, the unit
        self.assertEqual(written_at(result.entry_id), taken[-1])

    def test_a_broken_on_a_hidden_unit_shown_again(self):
        hidden = rider_unit(self.station, is_hidden=True, levels=[STREET])
        unit = NewUnit(
            station_id=self.station.pk,
            kind=AssetType.LIFT,
            levels=[STREET],
            is_different_unit=True,
        )
        with ticking_clock(at(1)) as taken:
            result = faults.report_problem(
                Writer.user(self.a.pk), new_unit=unit, client_key=uuid.uuid4()
            )
        self.assertEqual(result.asset_id, hidden.pk)
        self.assertEqual(len(taken), 3)  # the user, station and class, the unit
        self.assertEqual(written_at(result.entry_id), taken[-1])

    def test_a_works(self):
        self.broken(self.a)
        with ticking_clock(at(1)) as taken:
            result = faults.report_working(
                Writer.user(self.b.pk), asset_id=self.lift.pk, client_key=uuid.uuid4()
            )
        self.assertEqual(written_at(result.entry_id), taken[-1])

    def test_an_undo(self):
        mine = self.broken(self.a)  # alone: the undo withdraws the issue
        with ticking_clock(at(0, 5)) as taken:
            result = faults.retract(Writer.user(self.a.pk), mine.entry_id)
        self.assertEqual(result.outcome, OUT.RECORDED)
        issue = self.issue()
        self.assertEqual(
            (issue.state, issue.closed_at), (IssueState.DISMISSED, taken[-1])
        )

    def test_retract_all_holds_after_its_locks(self):
        self.broken(self.a)
        self.broken(self.b, 0.5)
        self.works(self.a, 1)  # the reporter: without b's "broken" it would close
        with ticking_clock(at(2)) as taken:
            faults.retract_all_by_user(self.b.pk)
        hold = Report.all_objects.get(type=ReportType.HOLD)
        self.assertEqual(hold.occurred_at, taken[-1])
        self.assertNotIn(
            self.issue().state, (IssueState.RESOLVED, IssueState.DISMISSED)
        )

    def test_a_merge(self):
        self.broken(self.a, -1)
        source = rider_unit(self.station)
        emptied = Issue.objects.get(pk=self.broken(self.b, 0, asset=source).issue_id)
        with ticking_clock(at(1)) as taken:
            faults.merge_units(source.pk, self.lift.pk)
        emptied.refresh_from_db()
        self.assertEqual(
            (emptied.state, emptied.closed_at), (IssueState.DISMISSED, taken[-1])
        )

    def test_a_dismissal(self):
        issue = Issue.objects.get(pk=self.broken(self.a).issue_id)
        with ticking_clock(at(1)) as taken:
            faults.moderate_issue(
                Writer.user(self.mod.pk),
                issue.pk,
                dismiss=DismissReason.INVALID,
                seen_last_broken_at=issue.last_broken_at,
            )
        dismissal = Report.all_objects.get(type=ReportType.DISMISS)
        self.assertEqual(dismissal.occurred_at, taken[-1])


class MovedWhileWaitingTests(FaultTestCase):
    """A merge that commits while an undo or a dismissal waits for the unit's lock
    moves the entry or issue to another unit: the write answers `CHANGED` and
    changes nothing (it would otherwise leave the issue unprojected, or write a row
    for the deleted unit)."""

    def setUp(self):
        super().setUp()
        self.source = rider_unit(self.station)

    def test_an_undo(self):
        mine = self.broken(self.a, 0, asset=self.source)
        with merged_while_waiting(self.source, self.lift, at(0.05)):
            result = faults.retract(Writer.user(self.a.pk), mine.entry_id, now=at(0.1))
        self.assertEqual(result.error, ERR.CHANGED)
        report = Report.all_objects.get(pk=mine.entry_id[2:])
        self.assertEqual((report.is_removed, report.asset_id), (False, self.lift.pk))
        self.assertEqual(self.issue().state, IssueState.REPORTED)

    def test_a_dismissal(self):
        issue = Issue.objects.get(pk=self.broken(self.a, 0, asset=self.source).issue_id)
        with merged_while_waiting(self.source, self.lift, at(0.05)):
            result = faults.moderate_issue(
                Writer.admin(),
                issue.pk,
                dismiss=DismissReason.INVALID,
                seen_last_broken_at=issue.last_broken_at,
                now=at(0.1),
            )
        self.assertEqual(result.error, ERR.CHANGED)
        self.assertFalse(Report.all_objects.filter(type=ReportType.DISMISS).exists())
        issue.refresh_from_db()
        self.assertEqual(
            (issue.asset_id, issue.state), (self.lift.pk, IssueState.REPORTED)
        )


class RetractAllOnceTests(AdminActionTestCase):
    """The confirmation's POST runs retract all once, under its locks, and keeps it
    only if it did what the page showed. (A dry run's advisory locks are released
    when its savepoint rolls back, so a check-then-run lets writes in between.)"""

    def test_a_write_after_the_check_cannot_slip_in(self):
        self.broken(self.c)
        report = Report.all_objects.get()
        page = self.act("reporting_report", "retract_all_and_block", [report.pk])
        preview = page.context["accounts"][0]["preview"]
        run = faults.retract_all_by_user
        late: list[faults.FaultResult] = []

        def then_c_writes(user_id: int, **kwargs):
            result = run(user_id, **kwargs)
            if not late:  # as soon as the service's locks are released
                late.append(self.works(self.c, 1))
            return result

        with mock.patch.object(faults, "retract_all_by_user", then_c_writes):
            done = self.act(
                "reporting_report",
                "retract_all_and_block",
                [report.pk],
                post="yes",
                **{f"preview_{self.c.pk}": preview},
            )
        self.assertTrue(User.objects.get(pk=self.c.pk).is_blocked)
        self.assertEqual(late[0].error, ERR.BLOCKED)  # it came after the block
        self.assertIn(
            "Retracted 1 report and 0 votes and blocked 1 account.", messages(done)
        )

    def test_the_service_keeps_nothing_that_differs_from_the_page(self):
        self.broken(self.c)
        shown = faults.retract_all_by_user(self.c.pk, dry_run=True).digest()
        self.works(self.c, 1)
        result = faults.retract_all_by_user(self.c.pk, expected=shown)
        self.assertTrue(result.changed)
        self.assertFalse(User.objects.get(pk=self.c.pk).is_blocked)
        self.assertFalse(Report.all_objects.filter(is_removed=True).exists())
        same = faults.retract_all_by_user(self.c.pk, dry_run=True).digest()
        done = faults.retract_all_by_user(self.c.pk, expected=same)
        self.assertFalse(done.changed)
        self.assertEqual((done.reports, done.votes), (1, 1))
        self.assertTrue(User.objects.get(pk=self.c.pk).is_blocked)


class TeamClaimRepeatTests(FaultTestCase):
    """An undone team claim still counts towards once per rider per unit per 12
    hours (product spec 8.7), in the write and in what the board offers."""

    def test_claim_undo_claim_again(self):
        Asset.objects.filter(pk=self.lift.pk).update(
            status=AssetStatus.UNDER_MAINTENANCE
        )
        first = self.works(self.a)
        self.assertEqual(first.outcome, OUT.SENT_TO_MODERATORS)
        undo = faults.retract(Writer.user(self.a.pk), first.entry_id, now=at(0.1))
        self.assertEqual(undo.outcome, OUT.RECORDED)
        again = self.works(self.a, 0.2)
        self.assertEqual(again.outcome, OUT.ALREADY_SENT)
        self.assertEqual(Report.all_objects.filter(issue=None).count(), 1)
        claims = loaders._viewer_claims(self.a.pk, [self.lift.pk])[self.lift.pk]
        self.assertEqual(claims.team_claim_at, at(0))  # viewerCanSayWorks: false
        self.assertIsNone(claims.latest)  # the undone claim is not shown as theirs
        self.assertEqual(self.works(self.a, 12.1).outcome, OUT.SENT_TO_MODERATORS)


class TeamMarkOnHiddenUnitTests(FaultTestCase):
    """A team mark set in Django admin shows a hidden rider unit: a marked unit is
    never hidden (product spec 8.3)."""

    def test_marking_a_hidden_rider_unit_shows_it(self):
        unit = rider_unit(self.station, is_hidden=True)
        # the form as the unit page and the station page's inline use it
        form_class = modelform_factory(Asset, form=AssetAdminForm, fields=["status"])
        form = form_class({"status": AssetStatus.UNDER_MAINTENANCE}, instance=unit)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        unit.refresh_from_db()
        self.assertEqual(
            (unit.status, unit.is_hidden), (AssetStatus.UNDER_MAINTENANCE, False)
        )
        self.assertIsNotNone(unit.status_changed_at)


class HiddenUnitReuseTests(FaultTestCase):
    """Adding a unit shows a hidden one again only if it is an unverified rider unit
    that still exists once its lock is held."""

    def add(self) -> faults.FaultResult:
        unit = NewUnit(
            station_id=self.station.pk,
            kind=AssetType.LIFT,
            levels=[STREET],
            is_different_unit=True,
        )
        return faults.report_problem(
            Writer.user(self.a.pk), new_unit=unit, client_key=uuid.uuid4(), now=at(1)
        )

    def test_only_an_unverified_rider_unit_is_shown_again(self):
        team = make_unit(self.station, is_hidden=True, levels=[STREET])
        checked = make_unit(
            self.station, source=AssetSource.RIDER, is_hidden=True, levels=[STREET]
        )
        result = self.add()
        self.assertEqual(result.outcome, OUT.RECORDED)
        self.assertNotIn(result.asset_id, {team.pk, checked.pk})
        hidden = Asset.objects.filter(pk__in=[team.pk, checked.pk], is_hidden=True)
        self.assertEqual(hidden.count(), 2)

    def test_one_merged_away_meanwhile_is_replaced_by_a_new_unit(self):
        hidden = rider_unit(self.station, is_hidden=True, levels=[STREET])
        with merged_while_waiting(hidden, self.lift, at(0.5)):
            result = self.add()
        self.assertEqual(result.outcome, OUT.RECORDED)
        self.assertFalse(Asset.objects.filter(pk=hidden.pk).exists())
        added = Asset.objects.get(pk=result.asset_id)
        self.assertEqual(
            (added.source, added.levels, added.is_hidden),
            (AssetSource.RIDER, [STREET], False),
        )


class SweepFlagTests(FaultTestCase):
    def test_the_sweep_reads_the_flag_once_per_run(self):
        for unit, problem in ((self.lift, ""), (self.escalator, "STOPPED")):
            self.broken(self.a, asset=unit, problem=problem)
            self.works(self.b, 1, asset=unit)
        with mock.patch.object(
            faults, "assets_enabled", wraps=faults.assets_enabled
        ) as flag:
            self.assertEqual(faults.sweep(at(74)), 2)
        flag.assert_called_once_with()


class AdminPageTests(AdminActionTestCase):
    def test_the_dismiss_page_says_riders_stop_seeing_the_issues(self):
        self.broken(self.a)
        page = self.act("reporting_issue", "dismiss_issues", [Issue.objects.get().pk])
        self.assertNotContains(page, "Riders will see them as dismissed")
        self.assertContains(page, "Riders will no longer see them")

    def test_hidden_units_are_not_listed_as_unverified(self):
        listed = rider_unit(self.station)
        rider_unit(self.station, is_hidden=True)  # withdrawn: nothing to review
        url = reverse("admin:operation_asset_changelist") + "?to_review=unverified"
        page = self.client.get(url)
        self.assertEqual({u.pk for u in page.context["cl"].result_list}, {listed.pk})


ALIASED = """
query Aliased($assetId: ID) {
  one: unitBoard(assetId: $assetId) {
    openIssues {
      a: stillBrokenCount b: stillBrokenCount worksCount brokenReportCount mySide
      phases { state } entries { id } again: entries { id } myLastEntry { id }
    }
  }
  two: unitBoard(assetId: $assetId) { openIssues { stillBrokenCount worksCount } }
}"""


class OneEvaluationPerRequestTests(GraphQLFaultTestCase):
    def test_aliased_fields_evaluate_each_issue_once(self):
        self.report(self.a, when=at(-2))
        self.works(self.b, when=at(-1))
        with mock.patch.object(
            lifecycle, "evaluate", wraps=lifecycle.evaluate
        ) as evaluate:
            data = gql(ALIASED, {"assetId": str(self.lift.pk)}, self.c)
        self.assertEqual(evaluate.call_count, 1)
        issue = data["one"][0]["openIssues"][0]
        self.assertEqual((issue["a"], issue["b"], issue["worksCount"]), (1, 1, 1))
        self.assertEqual(len(issue["entries"]), 2)
        self.assertEqual(issue["entries"], issue["again"])
        self.assertEqual(
            data["two"][0]["openIssues"][0], {"stillBrokenCount": 1, "worksCount": 1}
        )

    def test_aliased_can_say_fields_are_worked_out_once_per_kind(self):
        self.report(self.a, when=at(-2))
        self.works(
            self.c, when=at(-1)
        )  # c's "works" stands: saying it again is a repeat
        with (
            mock.patch.object(
                faults, "would_be_repeat", wraps=faults.would_be_repeat
            ) as repeat,
            mock.patch.object(
                lifecycle, "evaluate", wraps=lifecycle.evaluate
            ) as evaluate,
        ):
            data = gql(CAN_SAY, {"assetId": str(self.lift.pk)}, self.c)
        self.assertEqual(repeat.call_count, 2)  # one per kind, whatever the aliases
        self.assertEqual(evaluate.call_count, 1)  # the "works" check evaluates
        answers = {"w1": False, "w2": False, "b1": True, "b2": True}
        self.assertEqual(data["one"], [answers])
        self.assertEqual(data["two"], [{"w1": False, "b1": True}])


CAN_SAY = """
query CanSay($assetId: ID) {
  one: unitBoard(assetId: $assetId) {
    w1: viewerCanSayWorks w2: viewerCanSayWorks
    b1: viewerCanSayBroken b2: viewerCanSayBroken
  }
  two: unitBoard(assetId: $assetId) { w1: viewerCanSayWorks b1: viewerCanSayBroken }
}"""


TWO_WRITES = """
mutation Two($input: ReportAssetProblemInput!, $entryId: ID!) {
  first: reportAssetProblem(input: $input) { outcome issue { entries { id } } }
  second: retractAssetEntry(entryId: $entryId) { outcome issue { entries { id } } }
}"""


class SharedLoaderTests(GraphQLFaultTestCase):
    def test_a_later_mutation_reads_the_log_the_earlier_one_left(self):
        opened = self.report(self.a, when=at(minutes=-10))
        issue_id = opened["issue"]["id"]
        mine = self.report(self.c, when=at(minutes=-5), issueId=issue_id)
        payload = {
            "assetId": str(self.lift.pk),
            "issueId": issue_id,
            "clientKey": str(uuid.uuid4()),
        }
        data = gql(TWO_WRITES, {"input": payload, "entryId": mine["entryId"]}, self.c)
        self.assertEqual(data["first"]["outcome"], "ALREADY_SENT")
        self.assertIn({"id": mine["entryId"]}, data["first"]["issue"]["entries"])
        self.assertEqual(data["second"]["outcome"], "RECORDED")
        self.assertEqual(
            data["second"]["issue"]["entries"], [{"id": opened["entryId"]}]
        )


class ReviewAlertAgainTests(AlertTestCase):
    def test_a_flag_after_a_review_is_sent_again(self):
        self.broken(self.a, 3)
        self.works(self.a, 2.5)
        flagged = self.broken(self.b, 1)  # within a day of the close
        faults.moderate_issue(
            Writer.admin(), flagged.issue_id, mark_reviewed=True, now=ago(0.9)
        )
        self.works(self.c, 0.8)
        self.broken(self.a, 0.7)  # a dispute
        self.works(self.c, 0.6)
        self.broken(self.b, 0.5)  # the second dispute since the review
        self.assertTrue(Issue.objects.get(pk=flagged.issue_id).needs_review)
        self.assertEqual(self.headlines().count("<b>Issue marked for review</b>"), 2)


class FailedSendTests(AlertTestCase):
    """A send that failed gives its dedupe key back: the next alert for the same
    thing tries again instead of being silent for 30 days."""

    def test_a_dead_lettered_alert(self):
        self.send_result = None
        with self.assertLogs("reporting.tasks", "WARNING"):
            result = self.broken(self.a)
        self.send_result = object()
        kwargs = {
            "trigger": "NEW_LIFT_ISSUE",
            "asset_id": self.lift.pk,
            "issue_id": str(result.issue_id),
            "entry_id": None,
        }
        self.assertTrue(send_moderator_alert.apply(kwargs=kwargs).get())
        self.assertFalse(send_moderator_alert.apply(kwargs=kwargs).get())  # sent now
        self.assertEqual(len(self.sent), 2)

    def test_a_failed_summary(self):
        self.broken(self.a, 80)
        self.works(self.c, 79)
        self.send_error = RuntimeError("down")
        # the summary is queued and sent when the sweep's transaction commits
        with (
            self.assertLogs("reporting.tasks", "ERROR"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.assertEqual(faults.sweep(), 1)
        self.send_error = None
        summary = self.enqueued[-1]["kwargs"]
        self.assertTrue(send_quiet_close_summary.apply(kwargs=summary).get())
        self.assertFalse(send_quiet_close_summary.apply(kwargs=summary).get())
