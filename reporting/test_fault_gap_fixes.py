"""Station equipment faults: three gaps from the 1a gap audit.

1. Django admin's "Hide unit" and "Show again" on unverified rider or imported
   units (build notes 12: a rollback hides them; product spec 8.3: a marked unit is
   never hidden), and a hidden unit stays out of every public read and every later
   write's re-derivation.
2. A hidden rider unit that a rider adds again tells the moderators, like a new
   unit (product spec 7.10), even after an earlier alert for the same unit.
3. The admin "to review" filters read their day counts from the rules.

Nothing reaches Telegram: alerts are mocked or sent to a recording coroutine.
"""

import uuid
from datetime import timedelta
from unittest import mock

from django.contrib.admin.models import LogEntry
from django.urls import reverse
from django.utils import timezone

from common.enums import FeatureFlagType
from common.models import FeatureFlag
from operation.enums import AssetSource, AssetStatus, AssetType, StationLevel
from operation.models import Asset
from reporting.models import Issue
from reporting.services import alerts, faults, lifecycle
from reporting.services.alerts import AlertTrigger
from reporting.services.faults import NewUnit, Writer
from reporting.test_fault_admin import AdminActionTestCase, action_names, messages
from reporting.test_fault_alerts import AlertTestCase, ago
from reporting.test_fault_graphql import gql

STREET = StationLevel.STREET
BOARD = (
    "query ($s: ID, $a: ID) { unitBoard(stationId: $s, assetId: $a) { asset { id } } }"
)
ISSUES = "query ($a: ID!) { assetIssues(assetId: $a) { edges { node { id } } } }"
SIMILAR = "query ($u: NewUnitInput!) { similarAssets(input: $u) { asset { id } } }"
STATION_ASSETS = "query ($id: ID!) { stations(filters: { id: $id }) { assets { id } } }"


class HideUnitTests(AdminActionTestCase):
    def unit(self, source: str = AssetSource.RIDER, **fields) -> Asset:
        fields.setdefault("is_verified", False)
        fields.setdefault("status", AssetStatus.IN_OPERATION)
        return Asset.objects.create(
            station=self.station,
            asset_type=AssetType.LIFT,
            source=source,
            levels=[STREET],
            **fields,
        )

    def closed_unit(self, **fields) -> Asset:
        """A rider unit whose one issue its reporter closed: listed for good."""
        unit = self.unit(**fields)
        self.broken(self.a, 0, asset=unit)
        self.works(self.a, 1, asset=unit)
        self.assertFalse(Asset.objects.get(pk=unit.pk).is_hidden)
        return unit

    def hide(self, *units: Asset):
        return self.act("operation_asset", "hide_units", [u.pk for u in units])

    def show(self, *units: Asset):
        return self.act("operation_asset", "show_units", [u.pk for u in units])

    def hidden(self, unit: Asset) -> bool:
        return Asset.objects.get(pk=unit.pk).is_hidden

    def test_hide_then_show_again(self):
        unit = self.closed_unit()
        done = self.hide(unit)
        self.assertTrue(self.hidden(unit))
        self.assertIn("Hid 1 unit.", messages(done))
        done = self.show(unit)
        self.assertFalse(self.hidden(unit))
        self.assertIn("Showed 1 unit again.", messages(done))
        logged = LogEntry.objects.filter(user=self.moderator, object_id=str(unit.pk))
        self.assertEqual(
            sorted(e.change_message for e in logged),
            ["Hidden from riders.", "Shown to riders again."],
        )
        # saved with history, like verify
        self.assertEqual(
            [h.is_hidden for h in unit.history.order_by("history_id")][-2:],
            [True, False],
        )

    def test_only_unverified_rider_or_imported_units_without_a_mark_or_open_issue(
        self,
    ):
        rider = self.closed_unit()
        imported = self.unit(AssetSource.OSM)
        verified = self.unit(is_verified=True)
        marked = self.unit(status=AssetStatus.UNDER_MAINTENANCE)
        open_issue = self.unit()
        self.broken(self.a, 0, asset=open_issue)
        already = self.unit(is_hidden=True)
        done = self.hide(
            rider, imported, verified, self.lift, marked, open_issue, already
        )
        self.assertEqual(
            set(Asset.objects.filter(is_hidden=True).values_list("pk", flat=True)),
            {rider.pk, imported.pk, already.pk},
        )
        first, second = sorted((self.lift.pk, verified.pk))
        self.assertEqual(
            messages(done),
            [
                "Hid 2 units.",
                f"Not hidden: units {first}, {second}. Only an unverified rider or "
                "imported unit can be hidden.",
                f"Not hidden: unit {marked.pk}. A unit with a team mark is never "
                "hidden.",
                f"Not hidden: unit {open_issue.pk}. It has an open issue: dismiss the "
                "issue first, or merge the unit.",
                f"Not hidden: unit {already.pk}. It is already hidden.",
            ],
        )
        done = self.show(rider, verified)
        self.assertEqual(
            messages(done),
            [
                "Showed 1 unit again.",
                f"Not shown again: unit {verified.pk}. It is not hidden.",
            ],
        )

    def test_an_issue_opened_while_waiting_for_the_lock_stops_the_hide(self):
        unit = self.closed_unit()
        take, pending = faults._lock, [True]

        def lock(kind: int, key: int) -> None:
            if pending and (kind, key) == (faults.LOCK_ASSET, unit.pk):
                pending.clear()
                self.broken(self.b, 2, asset=unit)  # committed just before
            take(kind, key)

        with mock.patch.object(faults, "_lock", lock):
            done = self.hide(unit)
        self.assertFalse(pending)  # the hide took the unit's lock
        self.assertFalse(self.hidden(unit))
        self.assertIn("It has an open issue", messages(done)[-1])

    def test_a_rollback_hides_a_unit_with_an_open_issue(self):
        """Build notes 12: a rollback switches the flag off and hides unverified
        units, or the old pages show a reported one as "In service"."""
        unit = self.unit()
        self.broken(self.a, 0, asset=unit)
        FeatureFlag.objects.filter(name=FeatureFlagType.ASSET_FAULTS).update(
            enabled=False
        )
        done = self.hide(unit)
        self.assertEqual(messages(done), ["Hid 1 unit."])
        self.assertTrue(self.hidden(unit))

    def test_needs_the_permission(self):
        unit = self.closed_unit()
        self.client.force_login(self.viewer)
        listing = self.client.get(reverse("admin:operation_asset_changelist"))
        self.assertNotIn("hide_units", action_names(listing))
        self.assertNotIn("show_units", action_names(listing))
        self.hide(unit)
        self.assertFalse(self.hidden(unit))
        Asset.objects.filter(pk=unit.pk).update(is_hidden=True)
        self.show(unit)
        self.assertTrue(self.hidden(unit))

    def seen_by_the_public(self, unit: Asset) -> dict[str, bool]:
        """Whether each public read (and the moderator alerts) still shows the
        unit or its issue."""
        pk, now, station = str(unit.pk), timezone.now(), str(self.station.pk)
        issue = Issue.objects.get(asset=unit)

        def ids(rows: list[dict]) -> set[str]:
            return {row["asset"]["id"] if "asset" in row else row["id"] for row in rows}

        new_unit = {"stationId": station, "kind": "LIFT", "levels": ["STREET"]}
        stations = gql(STATION_ASSETS, {"id": station}, None, now)["stations"]
        return {
            "assets": pk
            in ids(gql("query { assets { id } }", None, None, now)["assets"]),
            "Station.assets": pk in ids(stations[0]["assets"]),
            "unitBoard": pk in ids(gql(BOARD, {"s": station}, None, now)["unitBoard"]),
            "unitBoard(assetId)": bool(gql(BOARD, {"a": pk}, None, now)["unitBoard"]),
            "assetIssues": bool(
                gql(ISSUES, {"a": pk}, self.a, now)["assetIssues"]["edges"]
            ),
            "similarAssets": pk
            in ids(gql(SIMILAR, {"u": new_unit}, None, now)["similarAssets"]),
            "unit alert": alerts.alert_text(
                AlertTrigger.RIDER_ADDED_UNIT,
                asset_id=unit.pk,
                issue_id=None,
                entry_id=None,
            )
            is not None,
            "close alert": alerts.alert_text(
                AlertTrigger.LIFT_CLOSED_BY_RIDERS,
                asset_id=unit.pk,
                issue_id=issue.pk,
                entry_id=None,
            )
            is not None,
        }

    def test_a_hidden_unit_leaves_every_public_read(self):
        unit = self.closed_unit(short_description="Wrong lift")
        before = self.seen_by_the_public(unit)
        self.assertEqual(before, dict.fromkeys(before, True))
        self.hide(unit)
        after = self.seen_by_the_public(unit)
        self.assertEqual(after, dict.fromkeys(after, False))
        # and riders cannot report it
        result = self.broken(self.b, 2, asset=unit)
        self.assertEqual(result.error, faults.ERR.UNIT_GONE)

    def test_a_later_write_does_not_show_it_again(self):
        """Retract all re-derives `is_hidden` for every unit the account wrote on."""
        imported = self.unit(AssetSource.OSM)
        self.broken(self.c, 0, asset=imported)
        self.works(self.c, 1, asset=imported)  # closed by its reporter
        rider = self.unit()
        self.broken(self.a, 0, asset=rider)
        self.broken(self.c, 0.1, asset=rider)
        self.works(self.a, 1, asset=rider)
        self.works(self.b, 2, asset=rider)  # closed by two riders
        self.hide(imported, rider)
        faults.retract_all_by_user(self.c.pk)
        self.assertEqual(Issue.objects.get(asset=rider).state, "RESOLVED")
        self.assertEqual((self.hidden(imported), self.hidden(rider)), (True, True))

    def test_a_rider_adding_the_same_unit_shows_it_again(self):
        unit = self.closed_unit()
        self.hide(unit)
        result = faults.report_problem(
            Writer.user(self.b.pk),
            new_unit=NewUnit(
                station_id=self.station.pk,
                kind=AssetType.LIFT,
                levels=[STREET],
                is_different_unit=True,
            ),
            client_key=uuid.uuid4(),
            now=self.at(2),
        )
        self.assertEqual(result.asset_id, unit.pk)
        self.assertFalse(self.hidden(unit))


class ShownAgainAlertTests(AlertTestCase):
    def add(self, user, hours: float):
        with self.captureOnCommitCallbacks(execute=True):
            return faults.report_problem(
                Writer.user(user.pk),
                new_unit=NewUnit(
                    station_id=self.station.pk,
                    kind=AssetType.LIFT,
                    levels=[STREET],
                    is_different_unit=True,
                ),
                client_key=uuid.uuid4(),
                now=ago(hours),
            )

    def test_a_hidden_rider_unit_added_again_tells_the_moderators_again(self):
        first = self.add(self.a, 1)
        faults.retract(Writer.user(self.a.pk), first.entry_id, now=ago(0.9))
        self.assertTrue(Asset.objects.get(pk=first.asset_id).is_hidden)
        again = self.add(self.b, 0)
        self.assertEqual(again.asset_id, first.asset_id)  # shown again
        self.assertEqual(
            self.headlines(),
            [
                "<b>New lift issue</b>",
                "<b>Unit added by a rider</b>",
                "<b>New lift issue</b>",
                "<b>Unit added by a rider</b>",
            ],
        )
        self.assertEqual(
            self.enqueued[-1]["kwargs"],
            {
                "trigger": "RIDER_ADDED_UNIT",
                "asset_id": first.asset_id,
                "issue_id": str(again.issue_id),
                "entry_id": None,
            },
        )


class ThresholdTests(AdminActionTestCase):
    """The filters keep their behaviour and follow the rules when a number moves."""

    def test_team_marks_to_review_read_the_rules(self):
        marked = Asset.objects.create(
            station=self.station,
            asset_type=AssetType.ESCALATOR,
            status=AssetStatus.UNDER_MAINTENANCE,
        )
        Asset.objects.filter(pk=marked.pk).update(
            status_changed_at=timezone.now() - timedelta(days=20)
        )
        url = reverse("admin:operation_asset_changelist") + "?to_review=team_mark"
        self.assertEqual(
            [u.pk for u in self.client.get(url).context["cl"].result_list], [marked.pk]
        )
        with mock.patch.object(lifecycle, "TEAM_MARK_REVIEW_DAYS", 30):
            page = self.client.get(url)
        self.assertEqual(list(page.context["cl"].result_list), [])
        self.assertContains(page, "Team marks older than 30 days")

    def test_open_issues_with_no_news_read_the_rules(self):
        faults.report_problem(
            Writer.user(self.a.pk),
            asset_id=self.lift.pk,
            client_key=uuid.uuid4(),
            now=self.at(-20 * 24),
        )
        url = reverse("admin:reporting_issue_changelist") + "?to_review=quiet"
        self.assertEqual(len(self.client.get(url).context["cl"].result_list), 1)
        with mock.patch.object(lifecycle, "UNKNOWN_DAYS_REPORTED", 30):
            page = self.client.get(url)
        self.assertEqual(list(page.context["cl"].result_list), [])
        self.assertContains(page, "Open, no news for 30 days")
