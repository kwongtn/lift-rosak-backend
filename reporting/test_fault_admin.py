"""Station equipment faults, package 1a-2: the Django admin actions (build notes 4.5).

Each action is driven through the admin views: the action request (which shows the
confirmation page where there is one), then the POST that carries out. Moderators are
staff users holding only the permissions listed in `MODERATOR_PERMISSIONS`; a staff
user without the action's permission sees no action and changes nothing.
Admin-made entries have no reporter, `from_moderator` and `source=ADMIN`.
"""

import uuid
from datetime import date, timedelta
from unittest import mock

from django.contrib.admin.models import LogEntry
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.gis.geos import Point
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from common.enums import FeatureFlagType
from common.models import FeatureFlag, User
from operation.enums import AssetSource, AssetStatus, AssetType
from operation.models import Asset, Station
from reporting.enums import (
    DismissReason,
    IssueState,
    ReportSource,
    ReportType,
    ResolutionKind,
)
from reporting.models import Issue, Report, Resolution, Vote
from reporting.services import faults
from reporting.services.faults import Writer

# What a moderator's staff account needs (docs/components/reporting.md).
MODERATOR_PERMISSIONS = (
    "reporting.view_issue",
    "reporting.view_report",
    "reporting.view_vote",
    "reporting.view_resolution",
    "operation.view_asset",
    "reporting.moderate_issue",
    "reporting.moderate_unit",
    "reporting.block_account",
)
VIEW_ONLY = MODERATOR_PERMISSIONS[:5]


def staff(name: str, permissions: tuple[str, ...]):
    user = get_user_model().objects.create_user(name, password="pw", is_staff=True)
    for name_ in permissions:
        app_label, codename = name_.split(".")
        user.user_permissions.add(
            Permission.objects.get(content_type__app_label=app_label, codename=codename)
        )
    return user


def rider(name: str) -> User:
    user = User.objects.create(firebase_id=f"admin-{name}")
    User.objects.filter(pk=user.pk).update(created=timezone.now() - timedelta(days=30))
    return user


def messages(response) -> list[str]:
    return [str(m) for m in response.context["messages"]]


def action_names(response) -> set[str]:
    form = response.context["action_form"]  # None when no action is allowed
    return set() if form is None else {n for n, _ in form.fields["action"].choices}


@override_settings(DEBUG_TOOLBAR_CONFIG={"SHOW_TOOLBAR_CALLBACK": lambda r: False})
class AdminActionTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        FeatureFlag.objects.update_or_create(
            name=FeatureFlagType.ASSET_FAULTS, defaults={"enabled": True}
        )
        cls.station = Station.objects.create(
            display_name="Kelana Jaya", location=Point(101.6, 3.1)
        )
        cls.lift = Asset.objects.create(
            station=cls.station,
            asset_type=AssetType.LIFT,
            status=AssetStatus.IN_OPERATION,
            short_description="Lift A",
        )
        cls.a, cls.b, cls.c, cls.e = (rider(n) for n in "abce")
        cls.moderator = staff("moderator", MODERATOR_PERMISSIONS)
        cls.viewer = staff("viewer", VIEW_ONLY)
        cls.base = timezone.now() - timedelta(days=2)

    def setUp(self):
        patcher = mock.patch("reporting.services.alerts.queue_alert")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client.force_login(self.moderator)

    def at(self, hours: float):
        return self.base + timedelta(hours=hours)

    def broken(self, user: User, hours: float = 0, asset: Asset | None = None):
        return faults.report_problem(
            Writer.user(user.pk),
            asset_id=(asset or self.lift).pk,
            client_key=uuid.uuid4(),
            now=self.at(hours),
        )

    def works(self, user: User, hours: float = 0, asset: Asset | None = None):
        return faults.report_working(
            Writer.user(user.pk),
            asset_id=(asset or self.lift).pk,
            client_key=uuid.uuid4(),
            now=self.at(hours),
        )

    def act(self, model: str, action: str, pks: list, **fields):
        url = reverse(f"admin:{model}_changelist")
        data = {"action": action, "_selected_action": [str(pk) for pk in pks]}
        return self.client.post(url, {**data, **fields}, follow=True)


class DismissTests(AdminActionTestCase):
    def test_the_page_asks_which_reason_then_dismisses(self):
        self.broken(self.a)
        issue = Issue.objects.get()
        seen = issue.last_broken_at.isoformat()
        page = self.act("reporting_issue", "dismiss_issues", [issue.pk])
        self.assertTemplateUsed(page, "admin/reporting/issue/dismiss_confirmation.html")
        self.assertContains(page, f'name="seen_{issue.pk}" value="{seen}"')
        self.assertContains(page, f'value="{DismissReason.INVALID}"')
        self.assertContains(page, f'value="{DismissReason.DUPLICATE}"')
        self.assertEqual(Issue.objects.get().state, IssueState.REPORTED)  # not yet

        done = self.act(
            "reporting_issue",
            "dismiss_issues",
            [issue.pk],
            post="yes",
            reason=DismissReason.DUPLICATE,
            **{f"seen_{issue.pk}": seen},
        )
        issue.refresh_from_db()
        self.assertEqual(issue.state, IssueState.DISMISSED)
        live = Resolution.available_objects.get(issue=issue)
        self.assertEqual(live.kind, ResolutionKind.DUPLICATE)
        row = Report.all_objects.get(type=ReportType.DISMISS)
        self.assertEqual(
            (row.reporter, row.from_moderator, row.source, row.dismiss_reason),
            (None, True, ReportSource.ADMIN, DismissReason.DUPLICATE),
        )
        self.assertIn("Dismissed 1 issue.", messages(done))
        self.assertTrue(
            LogEntry.objects.filter(
                user=self.moderator, object_id=str(issue.pk)
            ).exists()
        )

    def test_a_stale_page_changes_nothing_and_says_so(self):
        self.broken(self.a)
        issue = Issue.objects.get()
        seen = issue.last_broken_at.isoformat()
        self.act("reporting_issue", "dismiss_issues", [issue.pk])
        self.broken(self.b, 1)  # a newer "broken" after the page showed
        done = self.act(
            "reporting_issue",
            "dismiss_issues",
            [issue.pk],
            post="yes",
            reason=DismissReason.INVALID,
            **{f"seen_{issue.pk}": seen},
        )
        self.assertEqual(Issue.objects.get().state, IssueState.CONFIRMED)
        self.assertFalse(Report.all_objects.filter(type=ReportType.DISMISS).exists())
        self.assertTrue(any("changed" in m for m in messages(done)), messages(done))

    def test_a_reason_is_required(self):
        self.broken(self.a)
        issue = Issue.objects.get()
        page = self.act(
            "reporting_issue",
            "dismiss_issues",
            [issue.pk],
            post="yes",
            **{f"seen_{issue.pk}": issue.last_broken_at.isoformat()},
        )
        self.assertTemplateUsed(page, "admin/reporting/issue/dismiss_confirmation.html")
        self.assertEqual(Issue.objects.get().state, IssueState.REPORTED)

    def test_a_closed_issue_is_not_offered(self):
        self.broken(self.a)
        self.works(self.a, 1)  # closed by its reporter
        issue = Issue.objects.get()
        done = self.act("reporting_issue", "dismiss_issues", [issue.pk])
        self.assertTemplateNotUsed(
            done, "admin/reporting/issue/dismiss_confirmation.html"
        )
        self.assertTrue(any("open" in m for m in messages(done)), messages(done))
        self.assertEqual(Issue.objects.get().state, IssueState.RESOLVED)

    def test_without_the_permission_nothing_happens(self):
        self.broken(self.a)
        issue = Issue.objects.get()
        self.client.force_login(self.viewer)
        listing = self.client.get(reverse("admin:reporting_issue_changelist"))
        self.assertEqual(listing.status_code, 200)
        self.assertNotIn("dismiss_issues", action_names(listing))
        self.assertNotIn("mark_reviewed", action_names(listing))
        page = self.act("reporting_issue", "dismiss_issues", [issue.pk])
        self.assertTemplateNotUsed(
            page, "admin/reporting/issue/dismiss_confirmation.html"
        )
        self.act(
            "reporting_issue",
            "dismiss_issues",
            [issue.pk],
            post="yes",
            reason=DismissReason.INVALID,
            **{f"seen_{issue.pk}": issue.last_broken_at.isoformat()},
        )
        self.act("reporting_issue", "mark_reviewed", [issue.pk])
        issue.refresh_from_db()
        self.assertEqual((issue.state, issue.reviewed_at), (IssueState.REPORTED, None))


class ReviewTests(AdminActionTestCase):
    def flagged_issue(self) -> Issue:
        self.broken(self.a)
        self.broken(self.b, 0.1)
        for n, someone in enumerate((self.c, self.e)):
            self.works(someone, 1 + 2 * n)
            self.broken(self.a, 2 + 2 * n)  # a dispute each time
        issue = Issue.objects.get()
        self.assertTrue(issue.needs_review)
        return issue

    def test_mark_reviewed(self):
        issue = self.flagged_issue()
        listed = self.client.get(
            reverse("admin:reporting_issue_changelist") + "?to_review=needs_review"
        )
        self.assertEqual([i.pk for i in listed.context["cl"].result_list], [issue.pk])
        done = self.act("reporting_issue", "mark_reviewed", [issue.pk])
        issue.refresh_from_db()
        self.assertIsNotNone(issue.reviewed_at)
        self.assertFalse(issue.needs_review)
        self.assertIn("Marked 1 issue reviewed.", messages(done))
        listed = self.client.get(
            reverse("admin:reporting_issue_changelist") + "?to_review=needs_review"
        )
        self.assertEqual(list(listed.context["cl"].result_list), [])

    def test_open_issues_with_no_news_for_14_days(self):
        escalator = Asset.objects.create(
            station=self.station,
            asset_type=AssetType.ESCALATOR,
            status=AssetStatus.IN_OPERATION,
        )
        faults.report_problem(
            Writer.user(self.a.pk),
            asset_id=escalator.pk,
            client_key=uuid.uuid4(),
            problem="STOPPED",
            now=self.at(-20 * 24),
        )
        self.broken(self.b)  # recent
        listed = self.client.get(
            reverse("admin:reporting_issue_changelist") + "?to_review=quiet"
        )
        self.assertEqual(
            [i.asset_id for i in listed.context["cl"].result_list], [escalator.pk]
        )

    def test_team_claims_seen(self):
        Asset.objects.filter(pk=self.lift.pk).update(
            status=AssetStatus.UNDER_MAINTENANCE
        )
        claim = self.works(self.a)
        report_id = uuid.UUID(claim.entry_id[2:])
        self.broken(self.b, 0, asset=self.make_other_unit())  # not a claim
        url = reverse("admin:reporting_report_changelist") + "?to_review=team_claims"
        listed = self.client.get(url)
        self.assertEqual([r.pk for r in listed.context["cl"].result_list], [report_id])
        done = self.act(
            "reporting_report",
            "mark_team_claims_seen",
            list(Report.all_objects.values_list("pk", flat=True)),
        )
        self.assertIsNotNone(Report.all_objects.get(pk=report_id).reviewed_at)
        self.assertIn("Marked 1 team claim seen.", messages(done))
        self.assertEqual(list(self.client.get(url).context["cl"].result_list), [])

    def make_other_unit(self) -> Asset:
        return Asset.objects.create(
            station=self.station,
            asset_type=AssetType.LIFT,
            status=AssetStatus.IN_OPERATION,
            short_description="Lift B",
        )

    def test_team_claims_need_the_permission(self):
        Asset.objects.filter(pk=self.lift.pk).update(
            status=AssetStatus.UNDER_MAINTENANCE
        )
        claim = self.works(self.a)
        self.client.force_login(self.viewer)
        self.act("reporting_report", "mark_team_claims_seen", [claim.entry_id[2:]])
        self.assertIsNone(Report.all_objects.get().reviewed_at)


class RetractAllTests(AdminActionTestCase):
    def closed_by_two(self):
        """a's issue closed by b's and c's "works" (votes)."""
        self.broken(self.a)
        self.works(self.b, 1)
        self.works(self.c, 2)
        issue = Issue.objects.get()
        self.assertEqual(issue.state, IssueState.RESOLVED)
        return issue

    def test_from_a_vote_the_page_lists_what_reopens_then_blocks(self):
        issue = self.closed_by_two()
        vote = Vote.all_objects.get(user=self.c)
        page = self.act("reporting_vote", "retract_all_and_block", [vote.pk])
        self.assertTemplateUsed(page, "admin/reporting/retract_all_confirmation.html")
        self.assertEqual(page.context["accounts"][0]["reopened"], [issue])
        self.assertContains(page, "Lift A")
        self.assertFalse(User.objects.get(pk=self.c.pk).is_blocked)  # not yet

        preview = page.context["accounts"][0]["preview"]
        done = self.act(
            "reporting_vote",
            "retract_all_and_block",
            [vote.pk],
            post="yes",
            **{f"preview_{self.c.pk}": preview},
        )
        self.assertTrue(User.objects.get(pk=self.c.pk).is_blocked)
        self.assertTrue(Vote.all_objects.get(pk=vote.pk).is_removed)
        issue.refresh_from_db()
        self.assertEqual(issue.state, IssueState.FIX_REPORTED)
        self.assertTrue(any("blocked 1 account" in m for m in messages(done)))

    def test_from_a_report(self):
        self.broken(self.a)
        report = Report.all_objects.get()
        page = self.act("reporting_report", "retract_all_and_block", [report.pk])
        preview = page.context["accounts"][0]["preview"]
        self.act(
            "reporting_report",
            "retract_all_and_block",
            [report.pk],
            post="yes",
            **{f"preview_{self.a.pk}": preview},
        )
        self.assertTrue(User.objects.get(pk=self.a.pk).is_blocked)
        self.assertEqual(Issue.objects.get().state, IssueState.DISMISSED)

    def test_a_stale_page_changes_nothing_and_says_so(self):
        self.closed_by_two()
        vote = Vote.all_objects.get(user=self.c)
        page = self.act("reporting_vote", "retract_all_and_block", [vote.pk])
        preview = page.context["accounts"][0]["preview"]
        self.broken(self.c, 3)  # the account wrote again after the page showed
        done = self.act(
            "reporting_vote",
            "retract_all_and_block",
            [vote.pk],
            post="yes",
            **{f"preview_{self.c.pk}": preview},
        )
        self.assertFalse(User.objects.get(pk=self.c.pk).is_blocked)
        self.assertFalse(Vote.all_objects.get(pk=vote.pk).is_removed)
        self.assertTrue(any("changed" in m for m in messages(done)), messages(done))

    def test_without_the_permission_nothing_happens(self):
        self.closed_by_two()
        vote = Vote.all_objects.get(user=self.c)
        self.client.force_login(self.viewer)
        page = self.act("reporting_vote", "retract_all_and_block", [vote.pk])
        self.assertTemplateNotUsed(
            page, "admin/reporting/retract_all_confirmation.html"
        )
        self.assertFalse(User.objects.get(pk=self.c.pk).is_blocked)
        self.assertFalse(Vote.all_objects.get(pk=vote.pk).is_removed)

    def test_unblock_from_the_user_list(self):
        User.objects.filter(pk=self.a.pk).update(is_blocked=True)
        admin_user = get_user_model().objects.create_superuser("root", "r@x.test", "pw")
        self.client.force_login(admin_user)
        self.act("common_user", "unblock", [self.a.pk])
        self.assertFalse(User.objects.get(pk=self.a.pk).is_blocked)
        # a moderator has no access to the user list at all
        self.client.force_login(self.moderator)
        url = reverse("admin:common_user_changelist")
        self.assertEqual(self.client.get(url).status_code, 403)


class UnitActionTests(AdminActionTestCase):
    def rider_unit(self, **fields) -> Asset:
        fields.setdefault("asset_type", AssetType.LIFT)
        fields.setdefault("is_verified", False)
        return Asset.objects.create(
            station=self.station,
            status=AssetStatus.IN_OPERATION,
            source=AssetSource.RIDER,
            **fields,
        )

    def test_verify(self):
        unit = self.rider_unit()
        done = self.act("operation_asset", "verify_units", [unit.pk])
        unit.refresh_from_db()
        self.assertTrue(unit.is_verified)
        self.assertIsNotNone(unit.verified_at)
        self.assertIn("Verified 1 unit.", messages(done))

    def test_verify_needs_the_permission(self):
        unit = self.rider_unit()
        self.client.force_login(self.viewer)
        listing = self.client.get(reverse("admin:operation_asset_changelist"))
        self.assertNotIn("verify_units", action_names(listing))
        self.assertNotIn("merge_units", action_names(listing))
        self.act("operation_asset", "verify_units", [unit.pk])
        self.assertFalse(Asset.objects.get(pk=unit.pk).is_verified)

    def test_merge_asks_for_the_target_then_merges(self):
        duplicate = self.rider_unit()
        self.broken(self.a, 0, asset=duplicate)
        page = self.act("operation_asset", "merge_units", [duplicate.pk])
        self.assertTemplateUsed(page, "admin/operation/asset/merge_confirmation.html")
        self.assertEqual(list(page.context["targets"]), [self.lift])
        self.assertTrue(Asset.objects.filter(pk=duplicate.pk).exists())  # not yet
        done = self.act(
            "operation_asset",
            "merge_units",
            [duplicate.pk],
            post="yes",
            target=str(self.lift.pk),
        )
        self.assertFalse(Asset.objects.filter(pk=duplicate.pk).exists())
        self.assertEqual(Issue.objects.get().asset_id, self.lift.pk)
        self.assertIn("Merged 1 unit into Lift A.", messages(done))

    def test_merge_refuses_a_verified_unit_and_changes_nothing(self):
        verified = self.rider_unit(is_verified=True)
        done = self.act(
            "operation_asset",
            "merge_units",
            [verified.pk],
            post="yes",
            target=str(self.lift.pk),
        )
        self.assertTrue(Asset.objects.filter(pk=verified.pk).exists())
        self.assertTrue(any("unverified" in m for m in messages(done)), messages(done))

    def test_merge_needs_the_permission(self):
        duplicate = self.rider_unit()
        self.client.force_login(self.viewer)
        self.act(
            "operation_asset",
            "merge_units",
            [duplicate.pk],
            post="yes",
            target=str(self.lift.pk),
        )
        self.assertTrue(Asset.objects.filter(pk=duplicate.pk).exists())

    def test_units_to_review(self):
        today = timezone.now().date()
        long_ago = timezone.now() - timedelta(days=20)

        def marked(name: str, changed, back: date | None) -> Asset:
            unit = Asset.objects.create(
                station=self.station,
                asset_type=AssetType.ESCALATOR,
                status=AssetStatus.UNDER_MAINTENANCE,
                short_description=name,
                status_expected_back_on=back,
            )
            Asset.objects.filter(pk=unit.pk).update(status_changed_at=changed)
            return unit

        old = marked("old", long_ago, None)
        undated = marked("undated", None, None)
        overdue = marked("overdue", timezone.now(), today - timedelta(days=1))
        marked("fresh", timezone.now(), today + timedelta(days=3))
        unverified = self.rider_unit()
        url = reverse("admin:operation_asset_changelist")
        listed = self.client.get(url + "?to_review=team_mark")
        self.assertEqual(
            {u.pk for u in listed.context["cl"].result_list},
            {old.pk, undated.pk, overdue.pk},
        )
        listed = self.client.get(url + "?to_review=unverified")
        self.assertEqual(
            {u.pk for u in listed.context["cl"].result_list}, {unverified.pk}
        )
