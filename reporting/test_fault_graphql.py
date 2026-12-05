"""Station equipment fault tracking, package 1a-3: the GraphQL contract.

Through the real schema (`rosak.schema`), the way the incident and operation tests call
it: the reads and what they must never show (a dismissed issue, a hidden unit, a hold
row, a retracted entry, a reporter or a voter, the moderators' text, another viewer's
fields), the writes and their outcomes, the limits, the kill switch, the time boundary,
and the fixed query count of a board. Build notes 6 and 13, the "GraphQL privacy"
points of the 1a brief. Times are naive Kuala Lumpur, as the database stores them;
`clock()` fixes the server's "now".
"""

import json
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any, Iterator
from unittest import mock

from cachalot.api import cachalot_disabled
from django.contrib.gis.geos import Point
from django.db import connection
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from graphql import GraphQLError, GraphQLList, GraphQLNonNull, GraphQLObjectType

from common.enums import ClearanceType, FeatureFlagType
from common.models import Clearance, FeatureFlag, User, UserClearance
from operation.enums import AssetSource, AssetStatus, AssetType, StationLevel
from operation.models import Asset, Line, Station, StationLine
from reporting.enums import DismissReason, ReportSource, ReportType
from reporting.models import Issue, Report, Vote
from reporting.schema.mutations import _write
from reporting.services import faults, lifecycle
from reporting.services.faults import Writer
from rosak.schema import schema
from rosak.tests.test_schema import execute_graphql

T0 = datetime(2026, 12, 5, 8, 0)
ESTABLISHED = T0 - timedelta(days=30)


def at(hours: float = 0, minutes: float = 0) -> datetime:
    return T0 + timedelta(hours=hours, minutes=minutes)


@contextmanager
def clock(when: datetime) -> Iterator[None]:
    """The server's "now" (naive Kuala Lumpur, as `timezone.now()` gives it)."""
    with mock.patch("django.utils.timezone.now", return_value=when):
        yield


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


def make_unit(station: Station, kind: str = AssetType.LIFT, **fields: Any) -> Asset:
    fields.setdefault("status", AssetStatus.IN_OPERATION)
    return Asset.objects.create(station=station, asset_type=kind, **fields)


def set_flag(enabled: bool) -> None:
    FeatureFlag.objects.filter(name=FeatureFlagType.ASSET_FAULTS).update(
        enabled=enabled
    )


def run(
    query: str,
    variables: dict | None = None,
    user: User | None = None,
    when: datetime = T0,
) -> Any:
    with clock(when):
        return execute_graphql(query, variables, user)


def gql(
    query: str,
    variables: dict | None = None,
    user: User | None = None,
    when: datetime = T0,
) -> dict:
    result = run(query, variables, user, when)
    if result.errors:
        raise AssertionError(result.errors)
    return result.data


ENTRY = "id kind at byModerator problem isMine labelSeen locationHint"
ISSUE = f"""
    id state severity problem position resolution riderCount brokenReportCount
    stillBrokenCount worksCount mySide openedAt lastBrokenAt lastEntryAt confirmedAt
    firstWorkingAt closedAt needsReview
    asset {{ id }}
    phases {{ state startedAt endedAt brokenCount worksCount riderCount }}
    entries {{ {ENTRY} }}
    myLastEntry {{ {ENTRY} }}
"""
RESULT = f"""
    entryId assetId joinedExisting outcome error similarAssetIds
    issue {{ {ISSUE} }}
"""
REPORT = f"""
mutation Report($input: ReportAssetProblemInput!) {{
  reportAssetProblem(input: $input) {{ {RESULT} }}
}}"""
WORKS = f"""
mutation Works($input: ReportAssetWorkingInput!) {{
  reportAssetWorking(input: $input) {{ {RESULT} }}
}}"""
RETRACT = f"""
mutation Undo($entryId: ID!) {{
  retractAssetEntry(entryId: $entryId) {{ {RESULT} }}
}}"""
BOARD = f"""
query Board($stationId: ID, $lineId: ID, $assetId: ID, $problemsOnly: Boolean) {{
  unitBoard(
    stationId: $stationId, lineId: $lineId, assetId: $assetId,
    problemsOnly: $problemsOnly
  ) {{
    asset {{ id shortDescription station {{ id displayName }} }}
    code teamMarkedAt expectedBackOn viewerCanSayBroken viewerCanSayWorks
    myLastEntry {{ {ENTRY} }}
    openIssues {{ {ISSUE} }}
    lastClosed {{ {ISSUE} }}
  }}
}}"""
ISSUES = f"""
query Issues($assetId: ID!, $first: Int, $after: String) {{
  assetIssues(assetId: $assetId, first: $first, after: $after) {{
    edges {{ cursor node {{ {ISSUE} }} }}
    pageInfo {{ hasNextPage endCursor }}
  }}
}}"""


class GraphQLFaultTestCase(TestCase):
    """Two stations: Masjid Jamek (lines KJ and AG) with a lift and an escalator,
    Kelana Jaya (KJ only). Four established riders, a new account and a moderator;
    the feature flag is on. Alerts are mocked."""

    @classmethod
    def setUpTestData(cls):
        set_flag(True)
        cls.kj = Line.objects.create(
            code="KJ", display_name="Kelana Jaya Line", display_color="#d32f2f"
        )
        cls.ag = Line.objects.create(
            code="AG", display_name="Ampang Line", display_color="#ff9800"
        )
        cls.station = Station.objects.create(
            display_name="Masjid Jamek", location=Point(101.69, 3.15)
        )
        cls.quiet = Station.objects.create(
            display_name="Kelana Jaya", location=Point(101.6, 3.1)
        )
        for station, line, code in (
            (cls.station, cls.kj, "KJ13"),
            (cls.station, cls.ag, "AG7"),
            (cls.quiet, cls.kj, "KJ1"),
        ):
            StationLine.objects.create(
                station=station,
                line=line,
                display_name=station.display_name,
                internal_representation=code,
            )
        cls.lift = make_unit(cls.station, short_description="Lift A")
        cls.escalator = make_unit(
            cls.station, AssetType.ESCALATOR, short_description="Escalator A"
        )
        cls.a, cls.b, cls.c, cls.e = (make_user(n) for n in "abce")
        cls.n1 = make_user("n1", T0 - timedelta(hours=1))
        cls.mod = make_moderator()

    def setUp(self):
        patcher = mock.patch("reporting.services.alerts.queue_alert")
        patcher.start()
        self.addCleanup(patcher.stop)

    # -- helpers -----------------------------------------------------------------
    def report(
        self,
        user: User | None,
        asset: Asset | None = None,
        *,
        when: datetime = T0,
        key: uuid.UUID | None = None,
        **fields: Any,
    ) -> dict:
        if "newUnit" not in fields:
            fields.setdefault("assetId", str((asset or self.lift).pk))
        payload = {"clientKey": str(key or uuid.uuid4()), **fields}
        data = gql(REPORT, {"input": payload}, user, when)
        return data["reportAssetProblem"]

    def works(
        self,
        user: User,
        asset: Asset | None = None,
        *,
        when: datetime = T0,
        key: uuid.UUID | None = None,
        **fields: Any,
    ) -> dict:
        payload = {
            "assetId": str((asset or self.lift).pk),
            "clientKey": str(key or uuid.uuid4()),
            **fields,
        }
        return gql(WORKS, {"input": payload}, user, when)["reportAssetWorking"]

    def retract(self, user: User, entry_id: str, *, when: datetime = T0) -> dict:
        return gql(RETRACT, {"entryId": entry_id}, user, when)["retractAssetEntry"]

    def board(
        self, user: User | None = None, *, when: datetime = T0, **args: Any
    ) -> list[dict]:
        if not args:
            args = {"stationId": str(self.station.pk)}
        return gql(BOARD, args, user, when)["unitBoard"]

    def row(
        self, asset: Asset, user: User | None = None, *, when: datetime = T0
    ) -> dict:
        rows = self.board(user, when=when, assetId=str(asset.pk))
        self.assertEqual(len(rows), 1)
        return rows[0]

    def issues(
        self, asset: Asset, user: User | None = None, *, when: datetime = T0, **args
    ) -> dict:
        variables = {"assetId": str(asset.pk), **args}
        return gql(ISSUES, variables, user, when)["assetIssues"]

    def dismiss(self, issue_id: str, *, when: datetime) -> None:
        issue = Issue.objects.get(pk=issue_id)
        result = faults.moderate_issue(
            Writer.user(self.mod.pk),
            issue.pk,
            dismiss=DismissReason.INVALID,
            seen_last_broken_at=issue.last_broken_at,
            now=when,
        )
        self.assertIsNone(result.error)


class FullFlowTests(GraphQLFaultTestCase):
    def test_report_second_rider_works_undo_stale_moderator_close_and_replay(self):
        key = uuid.uuid4()
        # a reports the lift: an issue opens with one rider
        first = self.report(self.a, when=T0, key=key)
        self.assertEqual((first["outcome"], first["error"]), ("RECORDED", None))
        self.assertFalse(first["joinedExisting"])
        self.assertTrue(first["entryId"].startswith("r:"))
        self.assertEqual(first["assetId"], str(self.lift.pk))
        issue = first["issue"]
        self.assertEqual(
            (issue["state"], issue["stillBrokenCount"], issue["mySide"]),
            ("REPORTED", 1, "BROKEN"),
        )
        self.assertEqual(issue["problem"], "NOT_WORKING")
        self.assertEqual(issue["asset"], {"id": str(self.lift.pk)})

        # b says it is still broken: a vote, and the issue is confirmed
        second = self.report(self.b, when=at(1), issueId=issue["id"])
        self.assertEqual(second["outcome"], "RECORDED")
        self.assertTrue(second["joinedExisting"])
        self.assertTrue(second["entryId"].startswith("v:"))
        self.assertEqual(second["issue"]["id"], issue["id"])
        self.assertEqual(
            (second["issue"]["state"], second["issue"]["riderCount"]),
            ("CONFIRMED", 2),
        )
        self.assertEqual(second["issue"]["stillBrokenCount"], 2)

        # c says it works: a fix is claimed
        works_key = uuid.uuid4()
        works = self.works(self.c, when=at(2), key=works_key, issueId=issue["id"])
        self.assertEqual(works["outcome"], "RECORDED")
        self.assertEqual(
            (works["issue"]["state"], works["issue"]["worksCount"]),
            ("FIX_REPORTED", 1),
        )
        self.assertEqual(works["issue"]["mySide"], "WORKS")
        self.assertEqual(self.row(self.lift, when=at(2))["code"], "MAYBE_BROKEN")

        # c takes it back within 15 minutes: confirmed again
        undo = self.retract(self.c, works["entryId"], when=at(2, 10))
        self.assertEqual((undo["outcome"], undo["error"]), ("RECORDED", None))
        self.assertEqual(undo["issue"]["state"], "CONFIRMED")
        self.assertEqual(undo["issue"]["worksCount"], 0)
        self.assertIsNone(undo["issue"]["mySide"])

        # c's retried send finds its key, retracted as it is: nothing new
        before = (Report.all_objects.count(), Vote.all_objects.count())
        again = self.works(self.c, when=at(2, 11), key=works_key, issueId=issue["id"])
        self.assertEqual(again["entryId"], works["entryId"])
        self.assertEqual((Report.all_objects.count(), Vote.all_objects.count()), before)

        # a moderator whose page showed the issue before b's vote: nothing closes
        stale = self.works(
            self.mod,
            when=at(3),
            issueId=issue["id"],
            seenLastBrokenAt=issue["lastBrokenAt"],
        )
        self.assertEqual((stale["outcome"], stale["error"]), (None, "CHANGED"))
        self.assertEqual(stale["issue"]["state"], "CONFIRMED")

        # with the time the page shows now: closed, checked working
        fresh = self.works(
            self.mod,
            when=at(3),
            issueId=issue["id"],
            seenLastBrokenAt=second["issue"]["lastBrokenAt"],
        )
        self.assertEqual((fresh["outcome"], fresh["error"]), ("RECORDED", None))
        self.assertEqual(
            (fresh["issue"]["state"], fresh["issue"]["resolution"]),
            ("RESOLVED", "STAFF"),
        )
        row = self.row(self.lift, when=at(3))
        self.assertEqual(row["code"], "CHECKED_WORKING")
        self.assertEqual(row["openIssues"], [])
        self.assertEqual(row["lastClosed"]["id"], issue["id"])

        # a's first send again, with the same key: the first answer, nothing written
        before = (Report.all_objects.count(), Vote.all_objects.count())
        replay = self.report(self.a, when=at(4), key=key)
        self.assertEqual(replay["entryId"], first["entryId"])
        self.assertEqual((replay["outcome"], replay["error"]), ("RECORDED", None))
        self.assertFalse(replay["joinedExisting"])
        self.assertEqual((Report.all_objects.count(), Vote.all_objects.count()), before)

    def test_a_repeat_is_already_sent_and_writes_nothing(self):
        self.report(self.a, when=T0)
        before = Report.all_objects.count() + Vote.all_objects.count()
        repeat = self.report(self.a, when=at(1))
        self.assertEqual((repeat["outcome"], repeat["entryId"]), ("ALREADY_SENT", None))
        self.assertTrue(repeat["joinedExisting"])
        self.assertEqual(Report.all_objects.count() + Vote.all_objects.count(), before)

    def test_a_new_account_is_recorded_but_not_counted(self):
        self.report(self.a, when=T0)
        result = self.works(self.n1, when=at(0, 30))
        self.assertEqual(result["outcome"], "RECORDED_NOT_COUNTED")
        self.assertEqual(result["issue"]["state"], "REPORTED")
        self.assertIsNone(result["issue"]["mySide"])
        self.assertFalse(
            self.row(self.lift, self.n1, when=at(0, 31))["viewerCanSayWorks"]
        )

    def test_an_escalator_report_names_its_problem(self):
        missing = self.report(self.a, self.escalator)
        self.assertEqual(
            (missing["outcome"], missing["error"]), (None, "PROBLEM_REQUIRED")
        )
        result = self.report(self.a, self.escalator, problem="STOPPED")
        self.assertEqual(result["issue"]["problem"], "STOPPED")
        self.assertEqual(self.row(self.escalator)["code"], "STOPPED_WALKABLE")

    def test_a_team_claim_goes_to_the_moderators(self):
        Asset.objects.filter(pk=self.lift.pk).update(
            status=AssetStatus.UNDER_MAINTENANCE, status_changed_at=at(-24)
        )
        before = self.row(self.lift, self.a)
        self.assertEqual(before["code"], "TEAM_MAINTENANCE")
        self.assertEqual(before["teamMarkedAt"], at(-24).isoformat())
        self.assertTrue(before["viewerCanSayWorks"])
        claim = self.works(self.a, when=T0)
        self.assertEqual(claim["outcome"], "SENT_TO_MODERATORS")
        self.assertIsNone(claim["issue"])
        after = self.row(self.lift, self.a, when=at(1))
        self.assertFalse(after["viewerCanSayWorks"])  # once per 12 hours
        self.assertEqual(after["myLastEntry"]["id"], claim["entryId"])
        self.assertEqual(after["myLastEntry"]["kind"], "WORKS")
        self.assertTrue(self.row(self.lift, self.b, when=at(1))["viewerCanSayWorks"])
        self.assertTrue(self.row(self.lift, self.a, when=at(12))["viewerCanSayWorks"])

    def test_it_works_with_nothing_open_answers_changed(self):
        result = self.works(self.a)
        self.assertEqual((result["outcome"], result["error"]), (None, "CHANGED"))
        self.assertFalse(self.row(self.lift, self.a)["viewerCanSayWorks"])

    def test_a_report_naming_a_just_closed_issue_opens_a_new_one(self):
        # b's page still shows a's issue, which a closed meanwhile
        opened = self.report(self.a, when=T0)["issue"]["id"]
        closed = self.works(self.a, when=at(1), issueId=opened)
        self.assertEqual(closed["issue"]["state"], "RESOLVED")
        again = self.report(self.b, when=at(2), issueId=opened)
        self.assertEqual((again["outcome"], again["error"]), ("RECORDED", None))
        self.assertFalse(again["joinedExisting"])  # the client must say "new report"
        self.assertNotEqual(again["issue"]["id"], opened)
        self.assertEqual(again["issue"]["state"], "REPORTED")


class WriteRulesTests(GraphQLFaultTestCase):
    def test_writes_need_a_signed_in_user(self):
        for query, payload in (
            (REPORT, {"assetId": str(self.lift.pk), "clientKey": str(uuid.uuid4())}),
            (WORKS, {"assetId": str(self.lift.pk), "clientKey": str(uuid.uuid4())}),
        ):
            result = run(query, {"input": payload})
            self.assertIsNone(result.data)
            self.assertEqual(result.errors[0].message, "You are not logged in.")
        result = run(RETRACT, {"entryId": f"r:{uuid.uuid4()}"})
        self.assertEqual(result.errors[0].message, "You are not logged in.")
        self.assertFalse(Issue.objects.exists())

    def test_the_daily_limit_of_new_issues(self):
        lifts = [make_unit(self.station, short_description=f"L{i}") for i in range(6)]
        for i, lift in enumerate(lifts[:5]):
            result = self.report(self.a, lift, when=at(0, i))
            self.assertEqual(result["outcome"], "RECORDED")
        limited = self.report(self.a, lifts[5], when=at(0, 5))
        self.assertEqual(
            (limited["outcome"], limited["error"]), (None, "LIMIT_REACHED")
        )
        self.assertFalse(Issue.objects.filter(asset=lifts[5]).exists())
        # a day later it opens
        self.assertEqual(
            self.report(self.a, lifts[5], when=at(24, 6))["outcome"], "RECORDED"
        )

    def test_the_kill_switch_stops_riders_not_moderators(self):
        set_flag(False)
        rules = gql("query { assetRules { enabled } }")["assetRules"]
        self.assertEqual(rules, {"enabled": False})
        stopped = self.report(self.a)
        self.assertEqual((stopped["outcome"], stopped["error"]), (None, "DISABLED"))
        self.assertFalse(Issue.objects.exists())
        moderator = self.report(self.mod)
        self.assertEqual(moderator["outcome"], "RECORDED")
        self.assertEqual(moderator["issue"]["state"], "CONFIRMED")
        self.assertEqual(self.works(self.b)["error"], "DISABLED")

    def test_a_blocked_account_writes_nothing(self):
        User.objects.filter(pk=self.a.pk).update(is_blocked=True)
        self.a.refresh_from_db()
        result = self.report(self.a)
        self.assertEqual((result["outcome"], result["error"]), (None, "BLOCKED"))
        self.assertFalse(Issue.objects.exists())

    def test_a_hidden_or_deleted_unit_is_gone(self):
        hidden = make_unit(
            self.station,
            source=AssetSource.RIDER,
            is_verified=False,
            is_hidden=True,
            levels=[StationLevel.STREET],
        )
        for asset_id in (str(hidden.pk), "987654"):
            with self.subTest(asset_id):
                broken = self.report(self.a, assetId=asset_id)
                self.assertEqual(
                    (broken["error"], broken["issue"]), ("UNIT_GONE", None)
                )
                works = gql(
                    WORKS,
                    {"input": {"assetId": asset_id, "clientKey": str(uuid.uuid4())}},
                    self.a,
                )["reportAssetWorking"]
                self.assertEqual(works["error"], "UNIT_GONE")
        self.assertFalse(Issue.objects.exists())

    def test_the_issue_named_must_belong_to_the_unit(self):
        lift_issue = self.report(self.a)["issue"]["id"]
        broken = self.report(
            self.b, self.escalator, problem="STOPPED", issueId=lift_issue
        )
        self.assertEqual((broken["outcome"], broken["error"]), (None, "CHANGED"))
        self.assertIsNone(broken["issue"])
        works = self.works(self.b, self.escalator, issueId=lift_issue)
        self.assertEqual((works["error"], works["issue"]), ("CHANGED", None))
        self.assertFalse(Issue.objects.filter(asset=self.escalator).exists())

    def test_an_explicit_null_is_omitted(self):
        result = self.report(self.a, issueId=None, problem=None, labelSeen=None)
        self.assertEqual(result["outcome"], "RECORDED")
        works = self.works(self.a, when=at(1), issueId=None, seenLastBrokenAt=None)
        self.assertEqual(works["issue"]["resolution"], "REPORTER")

    def test_malformed_input_is_a_graphql_error(self):
        lift = str(self.lift.pk)
        key = str(uuid.uuid4())
        new_unit = {"stationId": str(self.station.pk), "kind": "LIFT", "levels": []}
        cases = {
            "both": (REPORT, {"assetId": lift, "newUnit": new_unit, "clientKey": key}),
            "neither": (REPORT, {"clientKey": key}),
            "asset id": (REPORT, {"assetId": "lift", "clientKey": key}),
            "issue id": (REPORT, {"assetId": lift, "issueId": "x", "clientKey": key}),
            "problem": (
                REPORT,
                {"assetId": lift, "problem": "SMOKE", "clientKey": key},
            ),
            "label": (
                REPORT,
                {"assetId": lift, "labelSeen": "x" * 121, "clientKey": key},
            ),
            "direction": (
                REPORT,
                {"newUnit": {**new_unit, "goingUp": True}, "clientKey": key},
            ),
            "station": (
                REPORT,
                {"newUnit": {**new_unit, "stationId": "987654"}, "clientKey": key},
            ),
            "working": (WORKS, {"assetId": "x", "clientKey": key}),
        }
        for name, (query, payload) in cases.items():
            with self.subTest(name):
                result = run(query, {"input": payload}, self.a)
                self.assertIsNotNone(result.errors)
                self.assertIsNone(result.data)
        result = run(RETRACT, {"entryId": "nope"}, self.a)
        self.assertIsNotNone(result.errors)
        self.assertFalse(Issue.objects.exists())
        self.assertEqual(Asset.objects.count(), 2)

    def test_note_and_position_inputs_do_not_exist_yet(self):
        payload = {"assetId": str(self.lift.pk), "clientKey": str(uuid.uuid4())}
        for extra in ({"note": "hi"}, {"position": 2}):
            with self.subTest(extra):
                result = run(REPORT, {"input": {**payload, **extra}}, self.a)
                self.assertIsNotNone(result.errors)
        self.assertFalse(Issue.objects.exists())


class TimeBoundaryTests(GraphQLFaultTestCase):
    """`seenLastBrokenAt` arrives as the browser sends it: milliseconds, with `Z`,
    with `+08:00`, or naive Kuala Lumpur. All three name the same instant."""

    def test_the_time_the_page_showed_in_any_form_closes(self):
        broken_at = T0 + timedelta(microseconds=123456)
        utc = (broken_at - timedelta(hours=8)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]
        local = broken_at.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]
        forms = {"Z": f"{utc}Z", "+08:00": f"{local}+08:00", "naive": local}
        for name, seen in forms.items():
            with self.subTest(name):
                lift = make_unit(self.station, short_description=f"Lift {name}")
                self.report(self.a, lift, when=broken_at)
                result = self.works(self.mod, lift, when=at(1), seenLastBrokenAt=seen)
                self.assertEqual(
                    (result["outcome"], result["error"]), ("RECORDED", None)
                )
                self.assertEqual(result["issue"]["resolution"], "STAFF")

    def test_a_millisecond_earlier_is_stale(self):
        broken_at = T0 + timedelta(microseconds=123456)
        self.report(self.a, when=broken_at)
        stale = (broken_at - timedelta(milliseconds=1)).isoformat(
            timespec="milliseconds"
        )
        result = self.works(self.mod, when=at(1), seenLastBrokenAt=stale)
        self.assertEqual((result["outcome"], result["error"]), (None, "CHANGED"))
        self.assertEqual(result["issue"]["state"], "REPORTED")

    def test_a_moderator_must_send_the_time_the_page_showed(self):
        self.report(self.a)
        result = self.works(self.mod, when=at(1))
        self.assertEqual(result["error"], "CHANGED")


class PrivacyTests(GraphQLFaultTestCase):
    """A test per path of the 1a brief's "GraphQL privacy": no dismissed issue, no
    hidden unit, no hold row, no retracted entry; the moderators' fields null for
    everyone else; viewer fields only for the viewer."""

    def hidden_unit(self, **fields: Any) -> Asset:
        fields.setdefault("levels", [StationLevel.STREET, StationLevel.CONCOURSE])
        return make_unit(
            self.station,
            source=AssetSource.RIDER,
            is_verified=False,
            is_hidden=True,
            short_description="Hidden lift",
            **fields,
        )

    def test_unit_board(self):
        hidden = self.hidden_unit()
        # the lift: a's report, b's vote retracted, and a hold row
        first = self.report(self.a, when=T0)
        vote = self.report(self.b, when=at(1))
        self.retract(self.b, vote["entryId"], when=at(1, 5))
        hold = Report.objects.create(
            type=ReportType.HOLD,
            issue_id=first["issue"]["id"],
            asset=self.lift,
            reporter=None,
            source=ReportSource.SYSTEM,
            occurred_at=at(2),
        )
        # the escalator: an issue a moderator dismissed
        dismissed = self.report(self.a, self.escalator, when=T0, problem="STOPPED")
        self.dismiss(dismissed["issue"]["id"], when=at(1))

        for viewer in (None, self.a, self.mod):
            with self.subTest(viewer=viewer and viewer.firebase_id):
                rows = self.board(viewer, when=at(3))
                text = json.dumps(rows)
                self.assertEqual(
                    {r["asset"]["id"] for r in rows},
                    {str(self.lift.pk), str(self.escalator.pk)},
                )
                self.assertNotIn(f'"{hidden.pk}"', text)
                self.assertNotIn(dismissed["issue"]["id"], text)
                self.assertNotIn(vote["entryId"], text)
                self.assertNotIn(str(hold.pk), text)
                lift = next(r for r in rows if r["asset"]["id"] == str(self.lift.pk))
                entries = lift["openIssues"][0]["entries"]
                self.assertEqual([e["id"] for e in entries], [first["entryId"]])
                escalator = next(r for r in rows if r is not lift)
                self.assertEqual(escalator["openIssues"], [])
                self.assertIsNone(escalator["lastClosed"])
                self.assertEqual(escalator["code"], "NO_CURRENT_REPORTS")

    def test_last_closed_is_never_a_dismissed_issue(self):
        resolved = self.report(self.a, when=T0)["issue"]["id"]
        self.works(self.a, when=at(1))  # the reporter closes it
        later = self.report(self.b, when=at(2))["issue"]["id"]
        self.dismiss(later, when=at(3))
        row = self.row(self.lift, self.mod, when=at(4))
        self.assertEqual(row["openIssues"], [])
        self.assertEqual(row["lastClosed"]["id"], resolved)
        self.assertNotIn(later, json.dumps(row))

    def test_a_result_that_leaves_the_issue_dismissed_has_no_issue(self):
        first = self.report(self.a, when=T0)
        undo = self.retract(self.a, first["entryId"], when=at(0, 5))
        self.assertEqual((undo["outcome"], undo["error"]), ("RECORDED", None))
        self.assertIsNone(undo["issue"])
        self.assertEqual(Issue.objects.get().state, "DISMISSED")  # withdrawn
        self.assertEqual(self.issues(self.lift)["edges"], [])

    def test_asset_issues_lists_no_dismissed_issue(self):
        resolved = self.report(self.a, when=T0)["issue"]["id"]
        self.works(self.a, when=at(1))
        later = self.report(self.b, when=at(2))["issue"]["id"]
        self.dismiss(later, when=at(3))
        page = self.issues(self.lift, self.mod, when=at(4))
        self.assertEqual([e["node"]["id"] for e in page["edges"]], [resolved])

    def test_an_issue_of_a_hidden_unit_is_shown_nowhere(self):
        # The services never hide a unit with a live issue; the reads hold anyway.
        issue = self.report(self.a)["issue"]["id"]
        Asset.objects.filter(pk=self.lift.pk).update(is_hidden=True)
        self.assertEqual(self.board(self.a, assetId=str(self.lift.pk)), [])
        self.assertNotIn(issue, json.dumps(self.board(self.a)))
        self.assertEqual(self.issues(self.lift, self.a)["edges"], [])
        works = self.works(self.b, issueId=issue)
        self.assertEqual((works["error"], works["issue"]), ("UNIT_GONE", None))

    def test_similar_assets_lists_no_hidden_unit(self):
        self.hidden_unit()
        listed = make_unit(
            self.station,
            levels=[StationLevel.STREET, StationLevel.CONCOURSE],
            short_description="Street to ticket level",
        )
        unit = {
            "stationId": str(self.station.pk),
            "kind": "LIFT",
            "levels": ["STREET", "CONCOURSE"],
        }
        data = gql(
            "query ($u: NewUnitInput!) { similarAssets(input: $u) { asset { id } code } }",
            {"u": unit},
        )
        ids = [row["asset"]["id"] for row in data["similarAssets"]]
        self.assertEqual(ids, [str(self.lift.pk), str(listed.pk)])

    def test_assets_station_assets_and_the_line_page_leave_hidden_units_out(self):
        hidden = self.hidden_unit()
        shown = {str(self.lift.pk), str(self.escalator.pk)}
        data = gql("query { assets { id } }")
        self.assertEqual({a["id"] for a in data["assets"]}, shown)
        data = gql(
            "query ($id: ID!) { assets(filters: { id: $id }) { id } }",
            {"id": str(hidden.pk)},
        )
        self.assertEqual(data["assets"], [])
        data = gql(
            "query ($id: ID!) { stations(filters: { id: $id }) { assets { id } } }",
            {"id": str(self.station.pk)},
        )
        self.assertEqual({a["id"] for a in data["stations"][0]["assets"]}, shown)
        data = gql(
            """query ($id: ID!) {
              lines(filters: { id: $id }) { stations { id assets { id } } }
            }""",
            {"id": str(self.kj.pk)},
        )
        station = next(
            s for s in data["lines"][0]["stations"] if s["id"] == str(self.station.pk)
        )
        self.assertEqual({a["id"] for a in station["assets"]}, shown)

    def test_moderator_fields_are_null_for_everyone_else(self):
        new_unit = {
            "stationId": str(self.station.pk),
            "kind": "LIFT",
            "levels": ["PLATFORM"],
            "platforms": ["2"],
            "locationHint": "behind the stairs",
            "isDifferentUnit": True,
        }
        added = self.report(self.a, newUnit=new_unit, labelSeen="L2-07", when=T0)
        self.assertEqual(added["outcome"], "RECORDED")
        unit = Asset.objects.get(pk=added["assetId"])
        for viewer in (None, self.a, self.b):
            with self.subTest(viewer=viewer and viewer.firebase_id):
                issue = self.row(unit, viewer)["openIssues"][0]
                self.assertIsNone(issue["needsReview"])
                entry = issue["entries"][0]
                self.assertEqual(
                    (entry["labelSeen"], entry["locationHint"]), (None, None)
                )
        issue = self.row(unit, self.mod)["openIssues"][0]
        self.assertIs(issue["needsReview"], False)
        entry = issue["entries"][0]
        self.assertEqual(
            (entry["labelSeen"], entry["locationHint"]), ("L2-07", "behind the stairs")
        )
        self.assertNotIn("L2-07", json.dumps(added))  # the writer's own answer too

    def test_viewer_fields_belong_to_the_viewer(self):
        first = self.report(self.a, when=T0)
        vote = self.report(self.b, when=at(1))
        for viewer, side, mine in (
            (self.a, "BROKEN", first["entryId"]),
            (self.b, "BROKEN", vote["entryId"]),
            (self.c, None, None),
            (None, None, None),
        ):
            with self.subTest(viewer=viewer and viewer.firebase_id):
                row = self.row(self.lift, viewer, when=at(2))
                issue = row["openIssues"][0]
                self.assertEqual(issue["mySide"], side)
                self.assertEqual(
                    [e["id"] for e in issue["entries"] if e["isMine"]],
                    [mine] if mine else [],
                )
                self.assertEqual(
                    issue["myLastEntry"] and issue["myLastEntry"]["id"], mine
                )
                self.assertEqual(row["myLastEntry"] and row["myLastEntry"]["id"], mine)
                # a repeat would be ignored only for those who said it
                self.assertEqual(row["viewerCanSayBroken"], mine is None)
                self.assertTrue(row["viewerCanSayWorks"])

    def test_an_escalator_can_always_be_said_broken_again(self):
        self.report(self.a, self.escalator, problem="STOPPED")
        row = self.row(self.escalator, self.a, when=at(1))
        self.assertTrue(row["viewerCanSayBroken"])
        self.works(self.c, self.escalator, when=at(1))
        self.assertFalse(
            self.row(self.escalator, self.c, when=at(2))["viewerCanSayWorks"]
        )

    def test_undo_answers_alike_for_not_found_and_not_yours(self):
        first = self.report(self.a)
        vote = self.report(self.b, when=at(0, 1))
        answers = [
            self.retract(self.c, entry_id, when=at(0, 2))
            for entry_id in (
                first["entryId"],
                vote["entryId"],
                f"r:{uuid.uuid4()}",
                "v:987654",
            )
        ]
        self.assertEqual(
            answers[0],
            {
                "entryId": None,
                "assetId": None,
                "joinedExisting": False,
                "outcome": None,
                "error": "CHANGED",
                "similarAssetIds": [],
                "issue": None,
            },
        )
        for answer in answers[1:]:
            self.assertEqual(answer, answers[0])
        self.assertEqual(Report.available_objects.count(), 1)
        self.assertEqual(Vote.available_objects.count(), 1)

    def test_list_arguments_are_capped(self):
        self.report(self.a)
        lift = str(self.lift.pk)
        for first in (0, 201, -1):
            with self.subTest(entries=first):
                result = run(
                    "query ($id: ID, $n: Int) { unitBoard(assetId: $id) "
                    "{ openIssues { entries(first: $n) { id } } } }",
                    {"id": lift, "n": first},
                )
                self.assertIsNotNone(result.errors)
        for first in (0, 51, -1):
            with self.subTest(issues=first):
                result = run(ISSUES, {"assetId": lift, "first": first})
                self.assertIsNotNone(result.errors)
        data = gql(
            "query ($id: ID) { unitBoard(assetId: $id) "
            "{ openIssues { entries(first: 1) { id } } } }",
            {"id": lift},
        )
        self.assertEqual(len(data["unitBoard"][0]["openIssues"][0]["entries"]), 1)


class WriteErrorTests(SimpleTestCase):
    def test_a_moderator_only_refusal_is_a_graphql_error(self):
        def refuse() -> faults.FaultResult:
            raise PermissionError("moderators only")

        with self.assertRaisesMessage(GraphQLError, "Moderators only."):
            _write(refuse)


class SchemaPrivacyTests(SimpleTestCase):
    """No type reaches `Report.reporter` or `Vote.user`: the fault types reach no
    user type, the units and users reach no fault type, and none of the models'
    own rows (`Report`, `Vote`, `Resolution`) is a type at all."""

    FAULT_TYPES = {
        "AssetIssue",
        "IssueEntry",
        "IssuePhase",
        "UnitStatus",
        "AssetReportResult",
        "AssetIssueConnection",
        "AssetIssueEdge",
        "AssetIssuePageInfo",
        "AssetClass",
        "AssetProblem",
        "AssetRules",
    }

    @staticmethod
    def named(graphql_type: Any) -> Any:
        while isinstance(graphql_type, (GraphQLList, GraphQLNonNull)):
            graphql_type = graphql_type.of_type
        return graphql_type

    def test_fault_types_reach_only_each_other_and_the_unit(self):
        types = schema._schema.type_map
        for name in sorted(self.FAULT_TYPES):
            with self.subTest(name):
                fields = types[name].fields
                for field in fields.values():
                    target = self.named(field.type)
                    if isinstance(target, GraphQLObjectType):
                        self.assertIn(target.name, self.FAULT_TYPES | {"Asset"})

    def test_nothing_outside_reaches_a_fault_type(self):
        for name, graphql_type in schema._schema.type_map.items():
            if name in self.FAULT_TYPES or name in ("Query", "Mutation"):
                continue
            if not isinstance(graphql_type, GraphQLObjectType):
                continue
            for field_name, field in graphql_type.fields.items():
                with self.subTest(f"{name}.{field_name}"):
                    self.assertNotIn(self.named(field.type).name, self.FAULT_TYPES)

    def test_the_entry_and_unit_types_carry_exactly_the_contract(self):
        types = schema._schema.type_map
        self.assertEqual(
            set(types["IssueEntry"].fields),
            {
                "id",
                "kind",
                "at",
                "byModerator",
                "problem",
                "isMine",
                "labelSeen",
                "locationHint",
            },
        )
        self.assertEqual(
            set(types["Asset"].fields),
            {
                "id",
                "assetType",
                "status",
                "officialid",
                "shortDescription",
                "longDescription",
                "station",
                "lineId",
                "levels",
                "floorLabels",
                "platforms",
                "entrance",
                "goingUp",
                "insideGates",
                "isVerified",
                "source",
            },
        )
        # counts only: the rules' rider sets never leave the server
        self.assertEqual(
            set(types["IssuePhase"].fields),
            {
                "state",
                "startedAt",
                "endedAt",
                "brokenCount",
                "worksCount",
                "riderCount",
            },
        )
        for name in ("Report", "Vote", "Resolution", "Issue", "Entry", "Evaluation"):
            self.assertNotIn(name, types)

    def test_phase_1b_and_2_surface_is_left_out(self):
        types = schema._schema.type_map
        for name in ("NoteState", "NoteFlagReason", "NoteFlag", "ModerationItem"):
            self.assertNotIn(name, types)
        errors = set(types["AssetReportError"].values)
        self.assertEqual(
            errors,
            {
                "SIMILAR_UNIT",
                "PROBLEM_REQUIRED",
                "LIMIT_REACHED",
                "UNDO_EXPIRED",
                "UNDO_REFUSED",
                "UNIT_GONE",
                "DISABLED",
                "BLOCKED",
                "CHANGED",
            },
        )
        mutations = set(schema._schema.mutation_type.fields)
        for name in (
            "removeMyAssetNote",
            "flagAssetNote",
            "moderateAssetIssue",
            "moderateAssetEntry",
            "moderateAssetUnit",
        ):
            self.assertNotIn(name, mutations)
        self.assertNotIn("assetModerationQueue", schema._schema.query_type.fields)
        for name, field in (
            ("ReportAssetProblemInput", "note"),
            ("ReportAssetProblemInput", "position"),
            ("ReportAssetWorkingInput", "note"),
        ):
            self.assertNotIn(field, types[name].fields)
        rules = set(types["AssetRules"].fields)
        for field in ("noteMaxLength", "flagsPerDay", "notesEnabled"):
            self.assertNotIn(field, rules)


class BoardTests(GraphQLFaultTestCase):
    def test_assets_carry_the_details_that_tell_units_apart(self):
        unit = make_unit(
            self.station,
            line=self.kj,
            levels=[StationLevel.CONCOURSE, StationLevel.PLATFORM],
            floor_labels=["G", "2"],
            platforms=["1A"],
            entrance="B",
            inside_gates=True,
            short_description="KJ: Ticket level to platform 1A",
        )
        fields = (
            "id lineId levels floorLabels platforms entrance goingUp insideGates "
            "isVerified source officialid"
        )
        query = f"query ($id: ID!) {{ assets(filters: {{ id: $id }}) {{ {fields} }} }}"
        data = gql(query, {"id": str(unit.pk)})
        self.assertEqual(
            data["assets"],
            [
                {
                    "id": str(unit.pk),
                    "lineId": str(self.kj.pk),
                    "levels": ["CONCOURSE", "PLATFORM"],
                    "floorLabels": ["G", "2"],
                    "platforms": ["1A"],
                    "entrance": "B",
                    "goingUp": None,
                    "insideGates": True,
                    "isVerified": True,
                    "source": "TEAM",
                    "officialid": None,
                }
            ],
        )
        row = self.row(self.lift)
        self.assertEqual(row["asset"]["station"]["displayName"], "Masjid Jamek")

    def test_codes_and_the_team_mark(self):
        Asset.objects.filter(pk=self.escalator.pk).update(
            status=AssetStatus.UNDER_MAINTENANCE,
            status_changed_at=at(-48),
            status_expected_back_on=T0.date() + timedelta(days=7),
        )
        self.report(self.a, when=T0)
        rows = {r["asset"]["id"]: r for r in self.board(when=at(1))}
        lift, escalator = rows[str(self.lift.pk)], rows[str(self.escalator.pk)]
        self.assertEqual(lift["code"], "REPORTED_BROKEN")
        self.assertEqual((lift["teamMarkedAt"], lift["expectedBackOn"]), (None, None))
        self.assertEqual(escalator["code"], "TEAM_MAINTENANCE")
        self.assertEqual(escalator["teamMarkedAt"], at(-48).isoformat())
        self.assertEqual(
            escalator["expectedBackOn"], (T0.date() + timedelta(days=7)).isoformat()
        )
        issue = lift["openIssues"][0]
        self.assertEqual(
            issue["phases"],
            [
                {
                    "state": "REPORTED",
                    "startedAt": T0.isoformat(),
                    "endedAt": None,
                    "brokenCount": 1,
                    "worksCount": 0,
                    "riderCount": 1,
                }
            ],
        )
        self.assertEqual(issue["entries"][0]["kind"], "BROKEN")
        self.assertEqual((issue["severity"], issue["position"]), ("BLOCKS_USE", 0))

    def test_without_a_filter_the_board_stops_at_200(self):
        Asset.objects.bulk_create(
            Asset(
                station=self.quiet,
                asset_type=AssetType.ESCALATOR,
                status=AssetStatus.IN_OPERATION,
                short_description=f"E{i}",
            )
            for i in range(199)
        )
        data = gql("query { unitBoard { asset { id } } }")
        self.assertEqual(len(data["unitBoard"]), 200)  # of 201
        data = gql("query ($id: ID) { unitBoard(stationId: $id) { code } }",
                   {"id": str(self.quiet.pk)})  # fmt: skip
        self.assertEqual(len(data["unitBoard"]), 199)

    def test_problems_only_is_never_cut_off(self):
        Asset.objects.bulk_create(
            Asset(
                station=self.quiet,
                asset_type=AssetType.ESCALATOR,
                status=AssetStatus.UNDER_MAINTENANCE,
                short_description=f"E{i}",
            )
            for i in range(201)
        )
        self.report(self.a, when=T0)
        data = gql(
            "query { unitBoard(problemsOnly: true) { asset { id } code } }",
            when=at(1),
        )
        rows = data["unitBoard"]
        self.assertEqual(len(rows), 202)
        self.assertNotIn("NO_CURRENT_REPORTS", {r["code"] for r in rows})
        self.assertNotIn(str(self.escalator.pk), {r["asset"]["id"] for r in rows})

    def test_line_id_matches_units_with_no_line_at_stations_served_only_by_it(self):
        quiet = make_unit(self.quiet, short_description="Quiet lift")  # KJ only
        on_kj = make_unit(self.station, line=self.kj, short_description="KJ lift")
        on_ag = make_unit(self.station, line=self.ag, short_description="AG lift")
        kj = {r["asset"]["id"] for r in self.board(lineId=str(self.kj.pk))}
        self.assertEqual(kj, {str(quiet.pk), str(on_kj.pk)})
        ag = {r["asset"]["id"] for r in self.board(lineId=str(self.ag.pk))}
        self.assertEqual(ag, {str(on_ag.pk)})
        both = self.board(lineId=str(self.kj.pk), stationId=str(self.station.pk))
        self.assertEqual([r["asset"]["id"] for r in both], [str(on_kj.pk)])

    def test_unknown_or_malformed_filters(self):
        self.assertEqual(self.board(stationId="987654"), [])
        result = run(BOARD, {"stationId": "abc"})
        self.assertIsNotNone(result.errors)

    def test_a_board_runs_a_fixed_number_of_queries(self):
        def measure(user: User | None, **args: Any) -> int:
            with cachalot_disabled(), CaptureQueriesContext(connection) as captured:
                result = run(BOARD, args, user, at(3))
            self.assertIsNone(result.errors)
            return len(captured)

        def busy(station: Station, n: int, start: float) -> None:
            for i in range(n):
                lift = make_unit(
                    station, line=self.kj, short_description=f"{start}-{i}"
                )
                self.report(self.a, lift, when=at(start, i), labelSeen="L1")
                self.report(self.b, lift, when=at(start, i + 1))
                closed = make_unit(
                    station, line=self.kj, short_description=f"c{start}-{i}"
                )
                self.report(self.c, closed, when=at(start, i))
                self.works(self.c, closed, when=at(start, i + 1))

        busy(self.station, 1, 0)
        boards = {
            "station": {"stationId": str(self.station.pk)},
            "line": {"lineId": str(self.kj.pk)},
        }
        viewers = (None, self.a, self.mod)
        small = {
            (name, v and v.pk): measure(v, **args)
            for name, args in boards.items()
            for v in viewers
        }
        busy(self.station, 2, 1)
        busy(self.quiet, 2, 1.5)
        for (name, viewer_pk), count in small.items():
            viewer = viewer_pk and User.objects.get(pk=viewer_pk)
            with self.subTest(board=name, viewer=viewer_pk):
                self.assertEqual(measure(viewer, **boards[name]), count)
                self.assertLessEqual(count, 12)


class AssetIssuesTests(GraphQLFaultTestCase):
    def test_pages_newest_first_with_a_cursor(self):
        ids = []
        for day in range(3):
            ids.append(self.report(self.a, when=at(24 * day))["issue"]["id"])
            self.works(self.a, when=at(24 * day + 1))  # the reporter closes it
        first = self.issues(self.lift, first=2, when=at(80))
        self.assertEqual([e["node"]["id"] for e in first["edges"]], ids[:0:-1])
        self.assertTrue(first["pageInfo"]["hasNextPage"])
        self.assertEqual(first["pageInfo"]["endCursor"], first["edges"][-1]["cursor"])
        rest = self.issues(
            self.lift, first=2, after=first["pageInfo"]["endCursor"], when=at(80)
        )
        self.assertEqual([e["node"]["id"] for e in rest["edges"]], ids[:1])
        self.assertFalse(rest["pageInfo"]["hasNextPage"])
        self.assertEqual(self.issues(self.lift)["pageInfo"]["hasNextPage"], False)

    def test_a_malformed_cursor_is_refused(self):
        for cursor in ("nope", "bm9wZQ==", "MjAyNi0xMi0wNXx4"):
            with self.subTest(cursor):
                result = run(ISSUES, {"assetId": str(self.lift.pk), "after": cursor})
                self.assertIsNotNone(result.errors)


class AddUnitTests(GraphQLFaultTestCase):
    def test_candidates_first_then_a_different_unit(self):
        listed = make_unit(
            self.station,
            line=self.kj,
            levels=[StationLevel.STREET, StationLevel.CONCOURSE],
            short_description="KJ: Street to ticket level",
        )
        unit = {
            "stationId": str(self.station.pk),
            "kind": "LIFT",
            "levels": ["STREET", "CONCOURSE"],
            "lineId": str(self.kj.pk),
            "entrance": "A",
        }
        query = (
            "query ($u: NewUnitInput!) "
            "{ similarAssets(input: $u) { asset { id } code viewerCanSayBroken } }"
        )
        similar = gql(query, {"u": unit}, self.a)["similarAssets"]
        self.assertEqual(
            [r["asset"]["id"] for r in similar], [str(self.lift.pk), str(listed.pk)]
        )
        self.assertEqual(similar[1]["code"], "NO_CURRENT_REPORTS")

        asked = self.report(self.a, newUnit=unit)
        self.assertEqual((asked["outcome"], asked["error"]), (None, "SIMILAR_UNIT"))
        self.assertEqual(asked["similarAssetIds"], [str(self.lift.pk), str(listed.pk)])
        self.assertIsNone(asked["issue"])

        added = self.report(self.a, newUnit={**unit, "isDifferentUnit": True})
        self.assertEqual(added["outcome"], "RECORDED")
        self.assertNotIn(added["assetId"], (str(self.lift.pk), str(listed.pk)))
        self.assertEqual(added["issue"]["asset"], {"id": added["assetId"]})
        data = gql(
            "query ($id: ID!) { assets(filters: { id: $id }) "
            "{ source isVerified levels lineId entrance shortDescription } }",
            {"id": added["assetId"]},
        )
        self.assertEqual(
            data["assets"][0],
            {
                "source": "RIDER",
                "isVerified": False,
                "levels": ["STREET", "CONCOURSE"],
                "lineId": str(self.kj.pk),
                "entrance": "A",
                "shortDescription": "KJ: Street to ticket level, entrance A",
            },
        )

    def test_malformed_details_are_a_graphql_error(self):
        unit = {"stationId": str(self.station.pk), "kind": "LIFT", "levels": []}
        query = "query ($u: NewUnitInput!) { similarAssets(input: $u) { code } }"
        for name, bad in {
            "platform": {"platforms": ["0"]},
            "entrance": {"entrance": "AB"},
            "direction": {"goingUp": True},
            "station": {"stationId": "987654"},
            "line": {"lineId": "987654"},
        }.items():
            with self.subTest(name):
                self.assertIsNotNone(run(query, {"u": {**unit, **bad}}).errors)


class ReferenceTests(GraphQLFaultTestCase):
    def test_asset_classes(self):
        data = gql(
            "query { assetClasses { code label stepFree hasRatings "
            "problems { code label blocksUse countable tellStaff } } }"
        )
        self.assertEqual(
            data["assetClasses"],
            [
                {
                    "code": "LIFT",
                    "label": "Lift",
                    "stepFree": True,
                    "hasRatings": False,
                    "problems": [
                        {
                            "code": "NOT_WORKING",
                            "label": "Not working",
                            "blocksUse": True,
                            "countable": False,
                            "tellStaff": False,
                        }
                    ],
                },
                {
                    "code": "ESCALATOR",
                    "label": "Escalator",
                    "stepFree": False,
                    "hasRatings": False,
                    "problems": [
                        {
                            "code": "STOPPED",
                            "label": "Stopped, can be walked",
                            "blocksUse": True,
                            "countable": False,
                            "tellStaff": False,
                        },
                        {
                            "code": "CLOSED_OFF",
                            "label": "Closed off",
                            "blocksUse": True,
                            "countable": False,
                            "tellStaff": False,
                        },
                    ],
                },
            ],
        )

    def test_asset_rules_serve_the_thresholds(self):
        names = {
            "ridersToConfirm": lifecycle.RIDERS_TO_CONFIRM,
            "ridersToClose": lifecycle.RIDERS_TO_CLOSE,
            "quietCloseHours": lifecycle.QUIET_CLOSE_HOURS,
            "nudgeDaysReported": lifecycle.NUDGE_DAYS_REPORTED,
            "nudgeDaysConfirmed": lifecycle.NUDGE_DAYS_CONFIRMED,
            "unknownDaysReported": lifecycle.UNKNOWN_DAYS_REPORTED,
            "unknownDaysConfirmed": lifecycle.UNKNOWN_DAYS_CONFIRMED,
            "repeatHours": lifecycle.REPEAT_HOURS,
            "undoMinutes": lifecycle.UNDO_MINUTES,
            "newIssuesPerDay": lifecycle.NEW_ISSUES_PER_DAY,
            "entriesPerDay": lifecycle.ENTRIES_PER_DAY,
            "minAccountAgeDays": lifecycle.MIN_ACCOUNT_AGE_DAYS,
            "closedShownHours": lifecycle.CLOSED_SHOWN_HOURS,
            "quietCloseShownDays": lifecycle.QUIET_CLOSE_SHOWN_DAYS,
            "reviewAfterCloseHours": lifecycle.REVIEW_AFTER_CLOSE_HOURS,
            "teamMarkReviewDays": lifecycle.TEAM_MARK_REVIEW_DAYS,
        }
        data = gql(f"query {{ assetRules {{ enabled {' '.join(names)} }} }}")
        self.assertEqual(data["assetRules"], {"enabled": True, **names})
        self.assertEqual(
            (names["quietCloseHours"], names["undoMinutes"], names["entriesPerDay"]),
            (72, 15, 60),
        )

    def test_can_moderate_assets(self):
        query = "query { canModerateAssets }"
        for viewer, expected in ((None, False), (self.a, False), (self.mod, True)):
            with self.subTest(viewer=viewer and viewer.firebase_id):
                self.assertIs(gql(query, user=viewer)["canModerateAssets"], expected)
