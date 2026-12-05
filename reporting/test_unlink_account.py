"""Deleting an account (`common.User`) unlinks its equipment rows.

Reports, votes and resolutions no longer refuse the delete: they stay, with no user and a
random `unlinked_key` (one per account and station). Nothing counted may change, neither
at the delete nor when a later write, sweep, merge, undo or retract all recomputes an
issue. So each case runs the same later action with and without the delete and both
must read alike. Alerts are mocked; times are naive Kuala Lumpur.
"""

import importlib
import json
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest import mock

from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.gis.geos import Point
from django.db import connection, transaction
from django.test import TransactionTestCase, override_settings
from django.urls import reverse

from common.enums import FeatureFlagType
from common.models import FeatureFlag, User
from operation.enums import AssetSource, AssetStatus, AssetType
from operation.models import Asset, Station
from reporting import test_fault_random
from reporting.enums import (
    DismissReason,
    IssueState,
    ReportSource,
    ReportType,
    ResolutionKind,
)
from reporting.models import Issue, Report, ReportResolution, Resolution, Vote
from reporting.services import faults
from reporting.services.faults import Writer
from reporting.test_asset_faults import refused
from reporting.test_fault_concurrency import race
from reporting.test_fault_graphql import (
    ISSUES,
    GraphQLFaultTestCase,
    at,
    gql,
    make_unit,
    make_user,
)

READ_AT = at(30)
DELETED = "Deleted account"
NO_TOOLBAR = override_settings(
    DEBUG_TOOLBAR_CONFIG={"SHOW_TOOLBAR_CALLBACK": lambda r: False}
)


@contextmanager
def rolled_back() -> Iterator[None]:
    with transaction.atomic():
        yield
        transaction.set_rollback(True)


def delete_accounts(users: tuple[User, ...]) -> None:
    for user in users:
        # a fresh instance: `delete()` empties the pk of the one it is called on
        User.objects.get(pk=user.pk).delete()


def without_ids(value: Any) -> Any:
    """Rows a later action writes get new ids in each run."""
    if isinstance(value, dict):
        skip = ("id", "pk", "cursor", "endCursor", "created", "modified")
        return {k: without_ids(v) for k, v in value.items() if k not in skip}
    if isinstance(value, list):
        return [without_ids(v) for v in value]
    return value


def brief(result: dict) -> tuple:
    return result["outcome"], result["error"], result["joinedExisting"]


def rows_of(user: User) -> list[tuple[type, Any]]:
    return [
        *((Report, r.pk) for r in Report.all_objects.filter(reporter_id=user.pk)),
        *((Vote, v.pk) for v in Vote.all_objects.filter(user_id=user.pk)),
        *((Resolution, r.pk) for r in Resolution.all_objects.filter(user_id=user.pk)),
    ]


def keys_of(rows: list[tuple[type, Any]]) -> list[uuid.UUID | None]:
    return [model.all_objects.get(pk=pk).unlinked_key for model, pk in rows]


class UnlinkTestCase(GraphQLFaultTestCase):
    """The GraphQL tests' two stations, riders a, b, c, e and a moderator."""

    def stored(self) -> dict:
        return {
            "issues": list(Issue.objects.order_by("asset_id", "opened_at").values()),
            "resolutions": list(
                Resolution.all_objects.order_by(
                    "issue__asset_id", "issue__opened_at", "is_removed", "kind"
                ).values("pk", "issue__asset_id", "kind", "is_removed", "modified")
            ),
            "links": ReportResolution.objects.count(),
            "units": list(Asset.objects.order_by("pk").values("status", "is_hidden")),
        }

    def reads(
        self, assets: tuple[Asset, ...] = (), viewers: tuple[User | None, ...] = ()
    ) -> list:
        """The board and the issue list of each unit, as people who stay see them."""
        out = []
        for viewer in viewers or (None, self.c, self.e, self.mod):
            for asset in assets or (self.lift,):
                pk = str(asset.pk)
                out.append(self.board(viewer, when=READ_AT, assetId=pk))
                query = {"assetId": pk, "first": 50}
                out.append(gql(ISSUES, query, viewer, READ_AT))
        return out

    def outcome(
        self,
        later: Callable[[], Any],
        delete: tuple[User, ...],
        assets: tuple[Asset, ...] = (),
    ) -> tuple:
        with rolled_back():
            delete_accounts(delete)
            result = later()
            reads = self.reads(assets, (None, self.c))  # two viewers: it is slow
            return result, without_ids(self.stored()), without_ids(reads)

    def assert_same_after(
        self,
        delete: tuple[User, ...],
        later: Callable[[], Any],
        assets: tuple[Asset, ...] = (),
    ) -> tuple:
        """`later` gives the same answer and leaves the same state and reads whether
        or not the accounts were deleted first. Returns that outcome."""
        deleted = self.outcome(later, delete, assets)
        self.assertEqual(deleted, self.outcome(later, (), assets))
        return deleted


# -- the situations ------------------------------------------------------------------


class NothingCountedChangesTests(UnlinkTestCase):
    def confirmed_by_two(self) -> None:
        self.report(self.a, when=at(0))
        self.report(self.b, when=at(1))

    def fix_claimed_by_one(self) -> None:
        self.confirmed_by_two()
        self.works(self.a, when=at(2))

    def closed_by_riders(self) -> None:
        self.fix_claimed_by_one()
        self.works(self.b, when=at(3))

    def closed_by_its_reporter(self) -> None:
        self.report(self.a, when=at(0))
        self.works(self.a, when=at(1))

    def one_rider_several_entries(self) -> None:
        self.report(self.a, when=at(0))
        self.report(self.a, when=at(13))  # past the 12 hours: a vote
        self.works(self.c, when=at(14))
        self.report(self.a, when=at(15))  # disputes c's fix: another vote

    def undone_rows(self) -> None:
        first = self.report(self.a, when=at(0))
        self.report(self.b, when=at(0, 5))
        third = self.report(self.c, when=at(0, 6))
        self.retract(self.c, third["entryId"], when=at(0, 8))
        # the opening report goes; b's vote still points at it
        self.retract(self.a, first["entryId"], when=at(0, 10))

    def team_claim(self) -> None:
        Asset.objects.filter(pk=self.lift.pk).update(
            status=AssetStatus.UNDER_MAINTENANCE, status_changed_at=at(0)
        )
        self.works(self.a, when=at(1))

    def resolution_rows(self) -> None:
        """Rows shaped like those from before: a resolution naming a rider."""
        self.closed_by_riders()
        Resolution.available_objects.update(user=self.a)
        Resolution.all_objects.create(user=self.b)

    SITUATIONS = (
        confirmed_by_two,
        fix_claimed_by_one,
        closed_by_riders,
        closed_by_its_reporter,
        one_rider_several_entries,
        undone_rows,
        team_claim,
        resolution_rows,
    )

    # -- the later actions that recompute ----------------------------------------
    def recompute(self) -> None:
        """Every issue read again from its log, closed ones too."""
        for issue in Issue.objects.order_by("opened_at"):
            faults.moderate_issue(
                Writer.admin(), issue.pk, mark_reviewed=True, now=at(20)
            )

    def dismiss(self) -> list:
        return [
            faults.moderate_issue(
                Writer.admin(),
                issue.pk,
                dismiss=DismissReason.INVALID,
                seen_last_broken_at=issue.last_broken_at,
                now=at(20),
            ).error
            for issue in Issue.objects.exclude(state=IssueState.DISMISSED)
        ]

    def retract_all(self, user: User) -> tuple:
        done = faults.retract_all_by_user(user.pk, now=at(20))
        return (
            done.reports,
            done.votes,
            len(done.reopened),
            len(done.withdrawn),
            len(done.combined),
        )

    def later_actions(self, delete: tuple[User, ...]) -> dict[str, Callable[[], Any]]:
        c, e = self.c, self.e
        actions: dict[str, Callable[[], Any]] = {
            "recompute": self.recompute,
            "sweep": lambda: faults.sweep(at(200)),
            "c says broken": lambda: brief(self.report(c, when=at(20))),
            "c and e say broken": lambda: [
                brief(self.report(u, when=at(h))) for u, h in ((c, 20), (e, 21))
            ],
            "c says works, then the sweep": lambda: (
                brief(self.works(c, when=at(20))),
                faults.sweep(at(200)),
            ),
            "c and e say works": lambda: [
                brief(self.works(u, when=at(h))) for u, h in ((c, 20), (e, 21))
            ],
            "c retracts all": lambda: self.retract_all(c),
            "dismissed": self.dismiss,
        }
        if self.b not in delete:
            actions["b retracts all"] = lambda: self.retract_all(self.b)
        return actions

    def test_the_delete_and_every_later_recompute_change_nothing(self):
        for situation in self.SITUATIONS:
            for delete in ((self.a,), (self.a, self.b)):
                names = ", ".join(u.firebase_id for u in delete)
                with self.subTest(situation.__name__, deleted=names), rolled_back():
                    situation(self)
                    stored, reads = self.stored(), self.reads()
                    with rolled_back():
                        delete_accounts(delete)
                        self.assertEqual(self.stored(), stored)
                        self.assertEqual(self.reads(), reads)
                    for label, later in self.later_actions(delete).items():
                        with self.subTest(later=label):
                            self.assert_same_after(delete, later)

    def moderator_confirmed(self) -> None:
        self.report(self.mod, when=at(0))
        self.report(self.a, when=at(1))

    def moderator_closed(self) -> None:
        self.report(self.a, when=at(0))
        seen = Issue.objects.get().last_broken_at.isoformat()
        closed = self.works(self.mod, when=at(1), seenLastBrokenAt=seen)
        self.assertIsNone(closed["error"])

    def test_deleting_a_moderator_changes_nothing(self):
        viewers = (None, self.c, self.e)
        for situation in (self.moderator_confirmed, self.moderator_closed):
            with self.subTest(situation.__name__), rolled_back():
                situation()
                stored, reads = self.stored(), self.reads(viewers=viewers)
                with rolled_back():
                    delete_accounts((self.mod,))
                    self.assertEqual(self.stored(), stored)
                    self.assertEqual(self.reads(viewers=viewers), reads)
                for later in (self.recompute, lambda: faults.sweep(at(200))):
                    self.assert_same_after((self.mod,), later)

    def test_two_deleted_accounts_stay_two_riders(self):
        self.confirmed_by_two()
        delete_accounts((self.a, self.b))
        self.recompute()
        issue = Issue.objects.get()
        self.assertEqual((issue.state, issue.rider_count), (IssueState.CONFIRMED, 2))

    def test_one_deleted_account_stays_one_rider(self):
        self.report(self.a, when=at(0))
        self.report(self.a, when=at(13))
        delete_accounts((self.a,))
        self.recompute()
        issue = Issue.objects.get()
        self.assertEqual((issue.state, issue.rider_count), (IssueState.REPORTED, 1))
        row = self.board(self.c, when=READ_AT, assetId=str(self.lift.pk))[0]
        counts = row["openIssues"][0]
        self.assertEqual(
            (counts["riderCount"], counts["stillBrokenCount"]),
            (1, 1),
        )
        self.assertEqual(counts["brokenReportCount"], 2)

    def test_the_reporters_own_close_still_holds(self):
        # one identity across a report and a vote, or the close turns into a claim
        self.closed_by_its_reporter()
        delete_accounts((self.a,))
        self.recompute()
        issue = Issue.objects.get()
        self.assertEqual(issue.state, IssueState.RESOLVED)
        self.assertEqual(
            Resolution.available_objects.get().kind, ResolutionKind.REPORTER
        )

    def test_another_rider_cannot_undo_an_unlinked_entry(self):
        first = self.report(self.a, when=at(0))
        vote = self.report(self.b, when=at(0, 1))
        delete_accounts((self.a, self.b))
        stored = self.stored()
        for entry in (first, vote):
            result = self.retract(self.c, entry["entryId"], when=at(0, 2))
            self.assertEqual(result["error"], "CHANGED")
        self.assertEqual(self.stored(), stored)

    def test_another_riders_undo_reads_alike(self):
        self.report(self.a, when=at(0))
        self.report(self.b, when=at(0, 1))
        works = self.works(self.c, when=at(0, 2))
        mine = self.report(self.e, when=at(0, 3))
        for entry, user in ((works, self.c), (mine, self.e)):
            with self.subTest(user.firebase_id):
                self.assert_same_after(
                    (self.a, self.b),
                    lambda claim=entry, who=user: self.retract(
                        who, claim["entryId"], when=at(0, 10)
                    )["error"],
                )

    def test_a_merge_after_the_delete_reads_alike(self):
        rider_unit = make_unit(
            self.station,
            source=AssetSource.RIDER,
            is_verified=False,
            short_description="Lift B",
        )
        self.report(self.a, when=at(0))
        self.report(self.a, rider_unit, when=at(0, 30))  # the same lift, named twice
        units = (self.lift, rider_unit)

        def merge() -> Any:
            faults.merge_units(rider_unit.pk, self.lift.pk, now=at(1))
            open_issue = Issue.objects.exclude(state=IssueState.DISMISSED).get()
            return open_issue.state, open_issue.rider_count

        # one deleted account, rows on both units: still one rider
        result, _, _ = self.assert_same_after((self.a,), merge, units)
        self.assertEqual(result, (IssueState.REPORTED, 1))
        # a second deleted account is a second rider
        self.report(self.b, rider_unit, when=at(0, 40))
        result, _, _ = self.assert_same_after((self.a, self.b), merge, units)
        self.assertEqual(result, (IssueState.CONFIRMED, 2))


# -- the rows ------------------------------------------------------------------------


@NO_TOOLBAR
class UnlinkedRowTests(UnlinkTestCase):
    def setUp(self):
        super().setUp()
        self.quiet_lift = make_unit(self.quiet, short_description="Lift Q")
        # a and b at both stations, a closed issue with a's resolution row, an undone
        # vote, a team claim and rows from before (no unit)
        self.report(self.a, when=at(0))
        self.report(self.b, when=at(1))
        self.works(self.a, when=at(2))
        self.works(self.b, when=at(3))
        Resolution.available_objects.update(user=self.a)
        self.report(self.a, self.escalator, when=at(4), problem="STOPPED")
        self.report(self.a, self.quiet_lift, when=at(5))
        undone = self.report(self.b, self.quiet_lift, when=at(6))
        self.retract(self.b, undone["entryId"], when=at(6, 1))
        marked = make_unit(
            self.station,
            status=AssetStatus.UNDER_MAINTENANCE,
            short_description="Lift M",
        )
        self.claim = self.works(self.a, marked, when=at(7))
        self.old = [
            Report.all_objects.create(
                reporter=self.a, type=ReportType.COSMETIC_BREAKDOWN
            )
            for _ in range(2)
        ]
        self.old_vote = Vote.all_objects.create(
            report=self.old[0], user=self.b, is_upvote=True
        )
        self.old_resolution = Resolution.all_objects.create(user=self.a)
        self.rows_a, self.rows_b = rows_of(self.a), rows_of(self.b)
        self.totals = self.count_rows()

    def count_rows(self) -> tuple[int, int, int]:
        return (
            Report.all_objects.count(),
            Vote.all_objects.count(),
            Resolution.all_objects.count(),
        )

    def assert_unlinked(self) -> None:
        self.assertFalse(User.objects.filter(pk__in=[self.a.pk, self.b.pk]).exists())
        self.assertEqual(self.count_rows(), self.totals)
        for model, pk in self.rows_a + self.rows_b:
            row = model.all_objects.get(pk=pk)
            user_id = row.reporter_id if model is Report else row.user_id
            self.assertIsNone(user_id, (model.__name__, pk))
            self.assertEqual(row.unlinked_key.version, 4, (model.__name__, pk))

    def test_single_delete(self):
        stored = self.stored()
        delete_accounts((self.a, self.b))
        self.assert_unlinked()
        self.assertEqual(self.stored(), stored)

    def test_queryset_delete(self):
        stored = self.stored()
        User.objects.filter(pk__in=[self.a.pk, self.b.pk, self.e.pk]).delete()
        self.assert_unlinked()
        self.assertEqual(self.stored(), stored)

    def admin(self) -> None:
        self.client.force_login(
            get_user_model().objects.create_superuser("root", "r@example.com", "pw")
        )

    def test_admin_delete_view(self):
        self.admin()
        stored = self.stored()
        for user in (self.a, self.b):
            url = reverse("admin:common_user_delete", args=[user.pk])
            self.assertContains(self.client.get(url), "Are you sure")
            self.assertEqual(self.client.post(url, {"post": "yes"}).status_code, 302)
        self.assert_unlinked()
        self.assertEqual(self.stored(), stored)

    def test_admin_delete_selected(self):
        self.admin()
        stored = self.stored()
        data = {
            "action": "delete_selected",
            "_selected_action": [str(self.a.pk), str(self.b.pk)],
            "post": "yes",
        }
        response = self.client.post(
            reverse("admin:common_user_changelist"), data, follow=True
        )
        self.assertEqual(response.status_code, 200)
        self.assert_unlinked()
        self.assertEqual(self.stored(), stored)

    def test_one_key_per_account_and_station(self):
        delete_accounts((self.a, self.b))

        def keys(user_rows: list, station: Station | None) -> set:
            out = set()
            for model, pk in user_rows:
                row = model.all_objects.get(pk=pk)
                if model is Report:
                    unit = row.asset
                elif model is Vote:
                    unit = row.report.asset
                else:
                    unit = row.issue.asset if row.issue else None
                if (unit.station if unit else None) == station:
                    out.add(row.unlinked_key)
            return out

        a_here = keys(self.rows_a, self.station)  # lift, escalator, team claim,
        a_there = keys(self.rows_a, self.quiet)  # resolution; the other station
        b_here = keys(self.rows_b, self.station)
        b_there = keys(self.rows_b, self.quiet)
        for found in (a_here, a_there, b_here, b_there):
            self.assertEqual(len(found), 1, found)
        self.assertEqual(len(a_here | a_there | b_here | b_there), 4)
        # no unit, no station: nothing joins them, so a key each
        loose = keys_of(
            [(Report, r.pk) for r in self.old]
            + [(Resolution, self.old_resolution.pk), (Vote, self.old_vote.pk)]
        )
        self.assertEqual(len(set(loose)), len(loose))
        self.assertFalse(set(loose) & (a_here | a_there | b_here | b_there))

    def test_system_admin_and_other_riders_rows_get_no_key(self):
        faults.report_problem(
            Writer.admin(), asset_id=self.lift.pk, client_key=None, now=at(8)
        )
        self.report(self.c, when=at(9))
        delete_accounts((self.a, self.b))
        kept = Report.all_objects.filter(source=ReportSource.ADMIN)
        self.assertTrue(kept.exists())
        self.assertFalse(kept.exclude(unlinked_key=None).exists())
        self.assertFalse(
            Vote.all_objects.filter(user=self.c).exclude(unlinked_key=None).exists()
        )

    def test_a_rider_row_is_never_emptied_without_a_key(self):
        # the database refuses it, whatever path tries: such a row would read as
        # automatic, and the rules would refuse it
        report = Report.all_objects.filter(reporter=self.a).first()
        vote = Vote.all_objects.filter(user=self.b).first()
        with refused():
            Report.all_objects.filter(pk=report.pk).update(reporter=None)
        with refused():
            Vote.all_objects.filter(pk=vote.pk).update(user=None)

    def test_a_blocked_account_with_retracted_rows_is_deleted(self):
        faults.retract_all_by_user(self.a.pk, now=at(10))
        delete_accounts((self.a,))
        self.assertEqual(keys_of(self.rows_a).count(None), 0)

    def test_the_delete_locks_the_account_then_its_units(self):
        with mock.patch.object(faults, "_lock", wraps=faults._lock) as lock:
            delete_accounts((self.a,))
        taken = [c.args for c in lock.call_args_list]
        self.assertEqual(taken[0], (faults.LOCK_USER, self.a.pk))
        units = Asset.objects.filter(station__in=[self.station, self.quiet])
        self.assertEqual(
            taken[1:],
            [(faults.LOCK_ASSET, pk) for pk in sorted(u.pk for u in units)],
        )


class ViewerFieldTests(UnlinkTestCase):
    def test_an_unlinked_row_is_nobodys(self):
        first = self.report(self.a, when=at(0))
        vote = self.report(self.b, when=at(1))
        delete_accounts((self.a, self.b))
        # the same sign-in again is a new account: nothing is its own
        again = make_user("a")
        responses = []
        for viewer in (None, again, self.c, self.mod):
            with self.subTest(viewer=viewer and viewer.firebase_id):
                rows = self.board(viewer, when=READ_AT, assetId=str(self.lift.pk))
                pages = gql(
                    ISSUES, {"assetId": str(self.lift.pk)}, viewer, when=READ_AT
                )
                responses += [rows, pages]
                self.assertIsNone(rows[0]["myLastEntry"])
                issue = rows[0]["openIssues"][0]
                self.assertIsNone(issue["mySide"])
                self.assertIsNone(issue["myLastEntry"])
                self.assertEqual(
                    [(e["id"], e["isMine"]) for e in issue["entries"]],
                    [(first["entryId"], False), (vote["entryId"], False)],
                )
                self.assertTrue(rows[0]["viewerCanSayBroken"])
                self.assertTrue(rows[0]["viewerCanSayWorks"])
        # and the key itself never leaves the server
        text = json.dumps(responses)
        written = [(Report, first["entryId"][2:]), (Vote, vote["entryId"][2:])]
        for key in keys_of(written):
            self.assertNotIn(str(key), text)


@NO_TOOLBAR
class UnlinkedRowAdminTests(UnlinkTestCase):
    def setUp(self):
        super().setUp()
        self.report(self.a, when=at(0))
        self.report(self.b, when=at(1))
        self.works(self.a, when=at(2))
        self.works(self.b, when=at(3))
        Resolution.available_objects.update(user=self.a)
        self.opening = Report.all_objects.get()
        self.vote = Vote.all_objects.filter(user=self.b).first()
        self.resolution = Resolution.available_objects.get()
        self.client.force_login(
            get_user_model().objects.create_superuser("root", "r@example.com", "pw")
        )

    def pages(self) -> dict[str, str]:
        rows = {
            "report": self.opening.pk,
            "vote": self.vote.pk,
            "resolution": self.resolution.pk,
        }
        pages = {}
        for model, pk in rows.items():
            for name, args in (("changelist", []), ("change", [pk])):
                url = reverse(f"admin:reporting_{model}_{name}", args=args)
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200, url)
                pages[f"{model} {name}"] = response.content.decode()
        return pages

    def test_an_unlinked_row_reads_deleted_account(self):
        for name, page in self.pages().items():
            with self.subTest(before=name):
                self.assertNotIn(DELETED, page)
        delete_accounts((self.a, self.b))
        keys = keys_of([(Report, self.opening.pk), (Vote, self.vote.pk)])
        for name, page in self.pages().items():
            with self.subTest(after=name):
                self.assertIn(DELETED, page)
                for key in keys:
                    self.assertNotIn(str(key), page)

    def test_a_system_row_is_not_a_deleted_account(self):
        hold = Report.all_objects.create(
            type=ReportType.HOLD,
            source=ReportSource.SYSTEM,
            issue=self.opening.issue,
            asset=self.lift,
        )
        url = reverse("admin:reporting_report_change", args=[hold.pk])
        self.assertNotContains(self.client.get(url), DELETED)

    def test_retract_all_says_deleted_accounts_cannot_be_blocked(self):
        delete_accounts((self.a,))
        response = self.client.post(
            reverse("admin:reporting_report_changelist"),
            {
                "action": "retract_all_and_block",
                "_selected_action": [str(self.opening.pk)],
            },
            follow=True,
        )
        [message] = [str(m) for m in response.context["messages"]]
        self.assertIn("deleted account", message)
        self.assertFalse(Report.all_objects.get(pk=self.opening.pk).is_removed)

    def test_a_deleted_riders_team_claim_still_waits_to_be_seen(self):
        marked = make_unit(
            self.station,
            status=AssetStatus.UNDER_MAINTENANCE,
            short_description="Lift M",
        )
        claim = self.works(self.c, marked, when=at(4))
        delete_accounts((self.c,))
        url = reverse("admin:reporting_report_changelist")
        page = self.client.get(url, {"to_review": "team_claims"})
        self.assertContains(page, claim["entryId"][2:])
        self.assertContains(page, DELETED)
        self.assertIsNone(faults.settle_team_claim(claim["entryId"]).error)


# -- a write in flight ---------------------------------------------------------------


class ReverseMigrationTests(UnlinkTestCase):
    def guard(self) -> None:
        migration = importlib.import_module(
            "reporting.migrations.0006_unlink_deleted_accounts"
        )
        migration.refuse_to_forget_deleted_accounts(
            apps, SimpleNamespace(connection=connection)
        )

    def test_reversing_is_refused_once_a_deleted_account_has_rows(self):
        self.report(self.a, when=at(0))
        self.guard()  # nothing unlinked yet: reversing loses nothing
        delete_accounts((self.a,))
        with self.assertRaisesMessage(ValueError, "deleted account"):
            self.guard()


class DeleteDuringAWriteTests(TransactionTestCase):
    # keep the migrations' rows (flags, clearances) for the tests that follow
    serialized_rollback = True

    def test_the_delete_waits_for_a_write_in_flight_and_unlinks_it(self):
        FeatureFlag.objects.update_or_create(
            name=FeatureFlagType.ASSET_FAULTS, defaults={"enabled": True}
        )
        station = Station.objects.create(
            display_name="Kelana Jaya", location=Point(101.6, 3.1)
        )
        lift = Asset.objects.create(
            station=station,
            asset_type=AssetType.LIFT,
            status=AssetStatus.IN_OPERATION,
        )
        rider = User.objects.create(firebase_id="racer")
        inside = threading.Event()
        real = faults._open_issue

        def slow_open_issue(asset_id: int) -> Issue | None:
            inside.set()  # the write holds the account's lock, nothing written yet
            time.sleep(0.5)
            return real(asset_id)

        def write() -> Any:
            return faults.report_problem(
                Writer.user(rider.pk),
                asset_id=lift.pk,
                client_key=uuid.uuid4(),
                now=datetime(2026, 12, 5, 8, 0),
            )

        def delete() -> Any:
            self.assertTrue(inside.wait(timeout=5))
            return User.objects.get(pk=rider.pk).delete()

        with (
            mock.patch.object(faults, "_open_issue", slow_open_issue),
            mock.patch("reporting.services.alerts.queue_alert"),
        ):
            race(write, delete)
        report = Report.all_objects.get()
        self.assertIsNone(report.reporter_id)
        self.assertIsNotNone(report.unlinked_key)


# -- random sequences ----------------------------------------------------------------


class RandomDeletionTests(test_fault_random.RandomSequenceTests):
    """The random sequences of `test_fault_random.py`, with riders deleting their
    accounts on the way: the stand-in keeps every identity, the database only keys,
    and the two must still agree after every step."""

    def setUp(self):
        super().setUp()
        seeds = mock.patch.object(test_fault_random, "SEEDS", 8)  # it is slow
        seeds.start()
        self.addCleanup(seeds.stop)

    def new_rider(self, name: str) -> test_fault_random.User:
        user = make_user(name, test_fault_random.ESTABLISHED)
        return test_fault_random.User(user.pk, test_fault_random.ESTABLISHED)

    def run_seed(self, seed: int) -> None:
        for name in "abce":  # the last seed deleted some
            self.users[name] = self.new_rider(f"deleting-{seed}-{name}")
        super().run_seed(seed)

    def step(self, run: test_fault_random.Run) -> str:
        if run.rng.random() >= 0.1:
            return super().step(run)
        # the busiest rider: one with several claims is what identity decides
        written = Counter(w.user.id for w in run.written)
        gone = max(run.riders, key=lambda rider: written[rider.id])
        index = run.riders.index(gone)
        User.objects.get(pk=gone.id).delete()
        run.written = [w for w in run.written if w.user != gone]
        run.riders[index] = self.new_rider(f"deleting-{uuid.uuid4()}")
        return f"delete account {gone.id}"
