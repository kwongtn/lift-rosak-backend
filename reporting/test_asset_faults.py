"""Station equipment fault tracking, package 1a-1: the `reporting` half.

The `Issue` model and the `Report`, `Vote` and `Resolution` changes (constraints,
defaults, database defaults for a rollout), the migrations over rows written before
them in both directions, and the locked-down Django admin.
"""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime

from django.contrib.auth import get_user_model
from django.contrib.gis.geos import Point
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, override_settings
from django.urls import reverse

from common.models import User
from operation.enums import AssetStatus, AssetType
from operation.models import Asset, Station
from reporting.enums import (
    DismissReason,
    IssueSeverity,
    IssueState,
    ReportSource,
    ReportType,
    ResolutionKind,
    VoteSource,
)
from reporting.models import Issue, Report, ReportResolution, Resolution, Vote

T0 = datetime(2026, 12, 5, 8, 0)
OPEN_STATES = (IssueState.REPORTED, IssueState.CONFIRMED, IssueState.FIX_REPORTED)
CLOSED_STATES = (IssueState.RESOLVED, IssueState.DISMISSED)


def make_asset(name: str = "Kelana Jaya") -> Asset:
    station = Station.objects.create(display_name=name, location=Point(101.6, 3.1))
    return Asset.objects.create(
        station=station, asset_type=AssetType.LIFT, status=AssetStatus.IN_OPERATION
    )


def make_issue(asset: Asset, **fields: object) -> Issue:
    fields.setdefault("severity", IssueSeverity.BLOCKS_USE)
    fields.setdefault("state", IssueState.REPORTED)
    fields.setdefault("problem", "NOT_WORKING")
    for name in ("opened_at", "last_broken_at", "last_entry_at"):
        fields.setdefault(name, T0)
    return Issue.objects.create(asset=asset, **fields)


@contextmanager
def refused() -> Iterator[None]:
    """The database refuses the write; the test transaction survives it."""
    try:
        with transaction.atomic():
            yield
    except IntegrityError:
        return
    raise AssertionError("the database accepted the write")


class IssueModelTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.asset = make_asset()
        cls.other_asset = make_asset("Taman Jaya")

    def test_defaults(self):
        issue = make_issue(self.asset)
        issue.refresh_from_db()
        self.assertEqual((issue.position, issue.rider_count), (0, 0))
        self.assertFalse(issue.needs_review)
        for name in ("confirmed_at", "first_working_at", "closed_at", "reviewed_at"):
            self.assertIsNone(getattr(issue, name), name)
        self.assertIsInstance(issue.pk, uuid.UUID)
        self.assertEqual(list(self.asset.issues.all()), [issue])

    def test_one_open_blocking_issue_per_asset(self):
        for first in OPEN_STATES:
            for second in OPEN_STATES:
                with self.subTest(first=first, second=second):
                    issue = make_issue(self.asset, state=first)
                    with refused():
                        make_issue(self.asset, state=second)
                    issue.delete()

    def test_closed_issues_do_not_count(self):
        for state in CLOSED_STATES:
            make_issue(self.asset, state=state)
            make_issue(self.asset, state=state)
        make_issue(self.asset, state=IssueState.REPORTED)
        make_issue(self.other_asset, state=IssueState.CONFIRMED)

    def test_usable_issues_are_not_limited_yet(self):
        # The phase 2 constraint per (asset, problem, position) is not built.
        make_issue(self.asset)
        make_issue(self.asset, severity=IssueSeverity.USABLE, problem="NOISY")
        make_issue(self.asset, severity=IssueSeverity.USABLE, problem="NOISY")

    def test_the_asset_cannot_be_deleted_under_an_issue(self):
        make_issue(self.asset)
        with refused():
            Asset.objects.filter(pk=self.asset.pk).delete()

    def test_index_on_asset_and_newest_first(self):
        with connection.cursor() as cursor:
            constraints = connection.introspection.get_constraints(
                cursor, Issue._meta.db_table
            )
        orders = [
            (c["columns"], c["orders"])
            for c in constraints.values()
            if c["index"] and not c["unique"]
        ]
        self.assertIn((["asset_id", "opened_at"], ["ASC", "DESC"]), orders)


class ReportModelTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create(firebase_id="report-user-1")
        cls.other_user = User.objects.create(firebase_id="report-user-2")
        cls.asset = make_asset()

    def report(self, **fields: object) -> Report:
        fields.setdefault("reporter", self.user)
        fields.setdefault("asset", self.asset)
        fields.setdefault("type", ReportType.FUNCTIONAL_BREAKDOWN)
        return Report.objects.create(**fields)

    def test_defaults(self):
        before = datetime.now()
        report = self.report()
        report.refresh_from_db()
        self.assertGreaterEqual(report.occurred_at, before)
        self.assertEqual(report.source, ReportSource.WEB)
        self.assertEqual(
            (report.problem, report.label_seen, report.location_hint), ("", "", "")
        )
        for name in (
            "from_moderator",
            "from_new_account",
            "is_dispute",
            "opened_issue",
        ):
            self.assertFalse(getattr(report, name), name)
        for name in ("issue", "dismiss_reason", "client_key", "reviewed_at"):
            self.assertIsNone(getattr(report, name), name)

    def test_system_rows_have_no_reporter(self):
        issue = make_issue(self.asset)
        hold = self.report(
            reporter=None, type=ReportType.HOLD, source=ReportSource.SYSTEM, issue=issue
        )
        dismiss = self.report(
            reporter=None,
            type=ReportType.DISMISS,
            source=ReportSource.ADMIN,
            from_moderator=True,
            dismiss_reason=DismissReason.DUPLICATE,
            issue=issue,
        )
        dismiss.refresh_from_db()
        self.assertEqual(dismiss.dismiss_reason, DismissReason.DUPLICATE)
        self.assertEqual(set(issue.reports.all()), {hold, dismiss})

    def test_a_report_on_an_issue_names_the_asset(self):
        issue = make_issue(self.asset)
        with refused():
            self.report(asset=None, issue=issue)
        # No issue, no asset: an old row, still allowed.
        self.report(asset=None)

    def test_client_key_is_unique_per_reporter(self):
        key = uuid.uuid4()
        self.report(client_key=key)
        with refused():
            self.report(client_key=key)
        self.report(client_key=key, reporter=self.other_user)
        self.report(client_key=None)
        self.report(client_key=None)

    def test_new_report_types(self):
        for report_type in ("AUTO_RESOLVE", "DISMISS", "HOLD"):
            self.assertIn(report_type, ReportType.values)

    def test_a_retracted_report_stays_readable(self):
        report = self.report()
        report.delete()
        self.assertFalse(Report.available_objects.filter(pk=report.pk).exists())
        self.assertTrue(Report.all_objects.get(pk=report.pk).is_removed)


class VoteModelTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create(firebase_id="vote-user-1")
        cls.other_user = User.objects.create(firebase_id="vote-user-2")
        cls.report = Report.objects.create(
            reporter=cls.user, asset=make_asset(), type=ReportType.FUNCTIONAL_BREAKDOWN
        )

    def vote(self, **fields: object) -> Vote:
        fields.setdefault("user", self.user)
        fields.setdefault("report", self.report)
        fields.setdefault("is_upvote", True)
        return Vote.all_objects.create(**fields)

    def test_defaults(self):
        before = datetime.now()
        vote = self.vote()
        vote.refresh_from_db()
        self.assertGreaterEqual(vote.occurred_at, before)
        self.assertEqual(vote.source, VoteSource.WEB)
        self.assertEqual(vote.problem, "")
        self.assertFalse(vote.is_removed)
        for name in ("from_moderator", "from_new_account", "is_dispute"):
            self.assertFalse(getattr(vote, name), name)
        self.assertIsNone(vote.client_key)

    def test_one_rider_may_vote_many_times_on_one_report(self):
        for _ in range(3):
            self.vote()
        self.vote(is_upvote=False)
        self.assertEqual(Vote.available_objects.filter(user=self.user).count(), 4)

    def test_a_vote_is_undone_not_deleted(self):
        vote = self.vote()
        vote.delete()
        self.assertFalse(Vote.available_objects.filter(pk=vote.pk).exists())
        self.assertTrue(Vote.all_objects.get(pk=vote.pk).is_removed)

    def test_client_key_is_unique_per_user(self):
        key = uuid.uuid4()
        self.vote(client_key=key)
        with refused():
            self.vote(client_key=key)
        self.vote(client_key=key, user=self.other_user)
        self.vote(client_key=None)
        self.vote(client_key=None)

    def test_indexes_for_the_timeline_and_the_daily_limit(self):
        with connection.cursor() as cursor:
            constraints = connection.introspection.get_constraints(
                cursor, Vote._meta.db_table
            )
        indexed = [c["columns"] for c in constraints.values() if c["index"]]
        self.assertIn(["report_id", "occurred_at"], indexed)
        self.assertIn(["user_id", "occurred_at"], indexed)


class ResolutionModelTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.asset = make_asset()

    def test_one_live_resolution_per_issue(self):
        issue = make_issue(self.asset, state=IssueState.RESOLVED)
        first = Resolution.objects.create(issue=issue, kind=ResolutionKind.RIDERS)
        with refused():
            Resolution.objects.create(issue=issue, kind=ResolutionKind.STAFF)
        # Reopening soft-deletes the old row; then a new one may follow.
        first.delete()
        Resolution.objects.create(issue=issue, kind=ResolutionKind.STAFF)
        self.assertEqual(Resolution.all_objects.filter(issue=issue).count(), 2)

    def test_old_resolutions_have_no_issue_kind_or_user(self):
        for _ in range(2):
            Resolution.objects.create()
        resolution = Resolution.all_objects.first()
        self.assertEqual((resolution.issue, resolution.kind), (None, None))
        self.assertIsNone(resolution.user)


class RolloutDatabaseDefaultsTests(TestCase):
    """A pod still on the old code writes rows without the new columns."""

    def test_old_shaped_inserts_still_work(self):
        user = User.objects.create(firebase_id="old-pod-user")
        asset = make_asset()
        report_id, resolution_id = uuid.uuid4(), uuid.uuid4()
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO reporting_report (id, created, modified, is_removed,"
                " description, type, asset_id, reporter_id) VALUES"
                " (%s, now(), now(), false, '', 'FUNCTIONAL_BREAKDOWN', %s, %s)",
                [report_id, asset.pk, user.pk],
            )
            cursor.execute(
                "INSERT INTO reporting_vote (created, modified, is_upvote, report_id,"
                " user_id) VALUES (now(), now(), true, %s, %s)",
                [report_id, user.pk],
            )
            cursor.execute(
                "INSERT INTO reporting_resolution (id, created, modified, is_removed,"
                " notes, user_id) VALUES (%s, now(), now(), false, '', %s)",
                [resolution_id, user.pk],
            )
        report = Report.all_objects.get(pk=report_id)
        self.assertIsNotNone(report.occurred_at)
        self.assertEqual(report.source, ReportSource.WEB)
        vote = Vote.all_objects.get(report=report)
        self.assertIsNotNone(vote.occurred_at)
        self.assertEqual((vote.source, vote.is_removed), (VoteSource.WEB, False))
        self.assertIsNone(Resolution.all_objects.get(pk=resolution_id).kind)


class MigrationOverOldRowsTests(TestCase):
    """reporting 0002 onwards over rows written before it, forward and back.

    A `TestCase`, as in `tests/incident/test_social_link_tree_migration.py`: the
    whole executor round trip rolls back with the test, so the shared test database
    keeps its schema and migration-seeded rows.
    """

    BEFORE = ("reporting", "0001_initial")

    def migrate(self, target: tuple[str, str]) -> None:
        # Django declares foreign keys DEFERRABLE INITIALLY DEFERRED; inside the test
        # transaction the inserts leave trigger events that block any ALTER TABLE.
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        MigrationExecutor(connection).migrate([target])

    def latest(self) -> tuple[str, str]:
        return MigrationExecutor(connection).loader.graph.leaf_nodes("reporting")[0]

    def columns(self, table: str) -> dict[str, bool]:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT column_name, is_nullable = 'YES' FROM information_schema.columns"
                " WHERE table_name = %s",
                [table],
            )
            return dict(cursor.fetchall())

    def count(self, table: str) -> int:
        with connection.cursor() as cursor:
            cursor.execute(f"SELECT count(*) FROM {table}")
            return cursor.fetchone()[0]

    def test_old_rows_forward_and_back(self):
        rider = User.objects.create(firebase_id="migration-rider")
        voter = User.objects.create(firebase_id="migration-voter")
        asset = make_asset()

        self.migrate(self.BEFORE)
        old = MigrationExecutor(connection).loader.project_state(self.BEFORE).apps
        OldReport = old.get_model("reporting", "Report")
        OldVote = old.get_model("reporting", "Vote")
        OldResolution = old.get_model("reporting", "Resolution")
        OldLink = old.get_model("reporting", "ReportResolution")

        times = [datetime(2024, 1, day, 9, 30, 15, 123456) for day in range(1, 8)]
        with_asset = OldReport.objects.create(
            asset_id=asset.pk,
            reporter_id=rider.pk,
            type="FUNCTIONAL_BREAKDOWN",
            description="Lift door stuck",
            created=times[0],
        )
        without_asset = OldReport.objects.create(
            reporter_id=rider.pk, type="COSMETIC_BREAKDOWN", created=times[1]
        )
        removed = OldReport.objects.create(
            asset_id=asset.pk,
            reporter_id=voter.pk,
            type="RESOLUTION",
            is_removed=True,
            created=times[2],
        )
        votes = [
            # Several votes by one user on one report, both ways.
            OldVote.objects.create(
                report=with_asset, user_id=voter.pk, is_upvote=True, created=times[3]
            ),
            OldVote.objects.create(
                report=with_asset, user_id=voter.pk, is_upvote=True, created=times[4]
            ),
            OldVote.objects.create(
                report=with_asset, user_id=voter.pk, is_upvote=False, created=times[5]
            ),
            OldVote.objects.create(
                report=removed, user_id=rider.pk, is_upvote=True, created=times[6]
            ),
        ]
        resolution = OldResolution.objects.create(user_id=voter.pk, notes="Fixed")
        for report in (with_asset, removed):
            OldLink.objects.create(resolution=resolution, report=report)

        self.migrate(self.latest())

        reports = {r.pk: r for r in Report.all_objects.all()}
        self.assertEqual(set(reports), {with_asset.pk, without_asset.pk, removed.pk})
        for old_report in (with_asset, without_asset, removed):
            report = reports[old_report.pk]
            self.assertEqual(report.occurred_at, report.created)
            self.assertEqual(report.created, old_report.created)
            self.assertIsNone(report.issue_id)
            self.assertEqual(report.reporter_id, old_report.reporter_id)
            self.assertEqual(report.source, ReportSource.WEB)
        self.assertTrue(reports[removed.pk].is_removed)
        self.assertIsNone(reports[without_asset.pk].asset_id)

        new_votes = {v.pk: v for v in Vote.all_objects.all()}
        self.assertEqual(set(new_votes), {v.pk for v in votes})
        for old_vote in votes:
            vote = new_votes[old_vote.pk]
            self.assertEqual(vote.occurred_at, old_vote.created)
            self.assertFalse(vote.is_removed)
            self.assertEqual(vote.is_upvote, old_vote.is_upvote)
        self.assertEqual(Vote.available_objects.count(), 4)

        new_resolution = Resolution.all_objects.get(pk=resolution.pk)
        self.assertEqual(
            (new_resolution.issue_id, new_resolution.kind, new_resolution.user_id),
            (None, None, voter.pk),
        )
        # Through the link table: `reports` would use Report's default manager,
        # which hides the retracted one.
        self.assertEqual(
            set(
                ReportResolution.objects.filter(resolution=new_resolution).values_list(
                    "report_id", flat=True
                )
            ),
            {with_asset.pk, removed.pk},
        )
        for table in ("reporting_report", "reporting_vote"):
            self.assertIs(self.columns(table)["occurred_at"], False, table)

        self.migrate(self.BEFORE)
        self.assertNotIn("occurred_at", self.columns("reporting_report"))
        self.assertNotIn("is_removed", self.columns("reporting_vote"))
        self.assertIs(self.columns("reporting_report")["reporter_id"], False)
        for table, count in (
            ("reporting_report", 3),
            ("reporting_vote", 4),
            ("reporting_resolution", 1),
            ("reporting_reportresolution", 2),
        ):
            self.assertEqual(self.count(table), count, table)

        # Forward again, leaving the schema at its head for the next test.
        self.migrate(self.latest())
        self.assertEqual(Report.all_objects.get(pk=removed.pk).occurred_at, times[2])


NO_TOOLBAR = override_settings(
    DEBUG_TOOLBAR_CONFIG={"SHOW_TOOLBAR_CALLBACK": lambda request: False}
)


@NO_TOOLBAR
class ReportingAdminTests(TestCase):
    """Every row is shown, removed ones included; nothing is added, deleted or
    edited by hand: later packages change these rows only through the services."""

    @classmethod
    def setUpTestData(cls):
        cls.admin_user = get_user_model().objects.create_superuser(
            "reporting-admin", "reporting-admin@example.com", "pw"
        )
        rider = User.objects.create(firebase_id="admin-rider")
        asset = make_asset()
        cls.issue = make_issue(asset, state=IssueState.RESOLVED)
        cls.report = Report.objects.create(
            reporter=rider,
            asset=asset,
            issue=cls.issue,
            type=ReportType.FUNCTIONAL_BREAKDOWN,
        )
        cls.removed_report = Report.objects.create(
            reporter=rider, asset=asset, type=ReportType.FUNCTIONAL_BREAKDOWN
        )
        cls.removed_report.delete()
        cls.vote = Vote.all_objects.create(
            report=cls.report, user=rider, is_upvote=True
        )
        cls.removed_vote = Vote.all_objects.create(
            report=cls.report, user=rider, is_upvote=False
        )
        cls.removed_vote.delete()
        cls.resolution = Resolution.objects.create(
            issue=cls.issue, kind=ResolutionKind.RIDERS
        )
        cls.removed_resolution = Resolution.objects.create(kind=ResolutionKind.STAFF)
        cls.removed_resolution.delete()

    def setUp(self):
        self.client.force_login(self.admin_user)

    def rows(self) -> list[tuple[str, object]]:
        return [
            ("report", self.report),
            ("report", self.removed_report),
            ("vote", self.vote),
            ("vote", self.removed_vote),
            ("resolution", self.resolution),
            ("resolution", self.removed_resolution),
            ("issue", self.issue),
        ]

    def test_the_lists_show_removed_rows(self):
        for model in ("report", "vote", "resolution", "issue"):
            with self.subTest(model=model):
                response = self.client.get(
                    reverse(f"admin:reporting_{model}_changelist")
                )
                self.assertEqual(response.status_code, 200)
                shown = {obj.pk for obj in response.context["cl"].result_list}
                expected = {obj.pk for name, obj in self.rows() if name == model}
                self.assertEqual(shown, expected)

    def test_every_row_opens_read_only(self):
        for model, obj in self.rows():
            with self.subTest(model=model, pk=obj.pk):
                response = self.client.get(
                    reverse(f"admin:reporting_{model}_change", args=[obj.pk])
                )
                self.assertEqual(response.status_code, 200)
                self.assertNotContains(response, 'name="_save"')

    def test_nothing_is_added_edited_or_deleted(self):
        for model, obj in self.rows():
            with self.subTest(model=model, pk=obj.pk):
                change = reverse(f"admin:reporting_{model}_change", args=[obj.pk])
                self.assertEqual(self.client.post(change, {}).status_code, 403)
                delete = reverse(f"admin:reporting_{model}_delete", args=[obj.pk])
                self.assertEqual(self.client.get(delete).status_code, 403)
                self.assertEqual(
                    self.client.post(delete, {"post": "yes"}).status_code, 403
                )
        for model in ("report", "vote", "resolution", "issue"):
            with self.subTest(model=model):
                add = reverse(f"admin:reporting_{model}_add")
                self.assertEqual(self.client.get(add).status_code, 403)
        self.assertTrue(Vote.all_objects.get(pk=self.removed_vote.pk).is_removed)

    def test_the_vote_inline_lists_every_vote_read_only(self):
        response = self.client.get(
            reverse("admin:reporting_report_change", args=[self.report.pk])
        )
        formsets = {
            f.formset.model: f.formset
            for f in response.context["inline_admin_formsets"]
        }
        votes = formsets[Vote]
        self.assertEqual(
            {form.instance.pk for form in votes.forms},
            {self.vote.pk, self.removed_vote.pk},
        )
        for formset in formsets.values():
            self.assertFalse(formset.can_delete, formset.model)
