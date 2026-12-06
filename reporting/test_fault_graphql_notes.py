"""Station equipment faults, phase 1b: notes, flags and moderation through GraphQL.

The note sent with a claim or added after a vote and who reads it (product spec 8.4),
flags, "Remove my note", the moderators' operations and their To review list, the
newest-entries page, the finder's board query and what no type may reveal. Times are
naive Kuala Lumpur.
"""

import uuid
from datetime import datetime, timedelta
from typing import Any

from cachalot.api import cachalot_disabled
from django.db import connection
from django.test.utils import CaptureQueriesContext
from graphql import GraphQLObjectType

from common.enums import FeatureFlagType
from common.models import FeatureFlag, User
from operation.enums import AssetSource, AssetStatus, AssetType
from operation.models import Asset, Station, StationLine
from reporting.enums import ReportType
from reporting.models import Issue, Report, ReportFlag
from reporting.services import faults, lifecycle
from reporting.test_fault_graphql import (
    ESTABLISHED,
    T0,
    GraphQLFaultTestCase,
    at,
    gql,
    make_moderator,
    make_unit,
    run,
    set_flag,
)
from rosak.schema import schema

NOTE = "The doors will not close."
ENTRY = """
    id kind at byModerator isMine note noteState noteAt flaggedByMe viewerCanAddNote
    flags { reason count }
"""
ISSUES = f"""
query Notes($assetId: ID!) {{
  assetIssues(assetId: $assetId) {{
    edges {{ node {{ id state riderCount entries {{ {ENTRY} }}
      myLastEntry {{ {ENTRY} }} }} }}
  }}
}}"""
MINE = f"""
query Mine($assetId: ID!) {{
  unitBoard(assetId: $assetId) {{ myLastEntry {{ {ENTRY} }} }}
}}"""
ADD = """
mutation Add($entryId: ID!, $note: String!, $clientKey: UUID!) {
  addMyAssetNote(entryId: $entryId, note: $note, clientKey: $clientKey) {
    entryId assetId joinedExisting outcome error issue { id }
  }
}"""
REMOVE = """
mutation Remove($entryId: ID!) {
  removeMyAssetNote(entryId: $entryId) { entryId outcome error }
}"""
FLAG = """
mutation Flag($entryId: ID!, $reason: NoteFlagReason!) {
  flagAssetNote(entryId: $entryId, reason: $reason) { entryId outcome error }
}"""
MOD_ISSUE = """
mutation ModIssue($input: ModerateAssetIssueInput!) {
  moderateAssetIssue(input: $input) {
    entryId outcome error issue { id state needsReview }
  }
}"""
MOD_ENTRY = """
mutation ModEntry($input: ModerateAssetEntryInput!) {
  moderateAssetEntry(input: $input) { entryId outcome error }
}"""
MOD_UNIT = """
mutation ModUnit($input: ModerateAssetUnitInput!) {
  moderateAssetUnit(input: $input) { assetId outcome error issue { id state } }
}"""
QUEUE = """
query Queue {
  assetModerationQueue {
    reason since
    asset { id shortDescription station { id displayName } }
    issue { id state needsReview }
    entry { id kind note noteState flags { reason count } }
  }
}"""
# everything the API says about a unit and its issues, but IDs and note fields
PLAIN = """
    state severity problem position resolution riderCount brokenReportCount
    stillBrokenCount worksCount mySide openedAt lastBrokenAt lastEntryAt confirmedAt
    firstWorkingAt closedAt needsReview
    phases { state startedAt endedAt brokenCount worksCount riderCount }
    entries { kind at byModerator problem isMine }
    myLastEntry { kind at }
"""
SNAPSHOT = f"""
query Snapshot($assetId: ID!) {{
  unitBoard(assetId: $assetId) {{
    code teamMarkedAt viewerCanSayBroken viewerCanSayWorks
    myLastEntry {{ kind at }}
    openIssues {{ {PLAIN} }}
    lastClosed {{ {PLAIN} }}
  }}
  problems: unitBoard(assetId: $assetId, problemsOnly: true) {{ code }}
  assetIssues(assetId: $assetId) {{ edges {{ node {{ {PLAIN} }} }} }}
}}"""


def set_notes(enabled: bool) -> None:
    FeatureFlag.objects.update_or_create(
        name=FeatureFlagType.ASSET_NOTES, defaults={"enabled": enabled}
    )


class GraphQLNoteTestCase(GraphQLFaultTestCase):
    def setUp(self):
        super().setUp()
        set_notes(True)

    def add_note(
        self,
        user: User | None,
        entry_id: str,
        *,
        note: str = NOTE,
        when: datetime = T0,
        key: uuid.UUID | None = None,
    ) -> dict:
        variables = {
            "entryId": entry_id,
            "note": note,
            "clientKey": str(key or uuid.uuid4()),
        }
        return gql(ADD, variables, user, when)["addMyAssetNote"]

    def remove_note(self, user: User, entry_id: str, *, when: datetime = T0) -> dict:
        return gql(REMOVE, {"entryId": entry_id}, user, when)["removeMyAssetNote"]

    def flag(
        self,
        user: User,
        entry_id: str,
        reason: str = "ABUSE",
        *,
        when: datetime = T0,
    ) -> dict:
        variables = {"entryId": entry_id, "reason": reason}
        return gql(FLAG, variables, user, when)["flagAssetNote"]

    def moderate_issue(self, user: User, *, when: datetime = T0, **fields) -> dict:
        data = gql(MOD_ISSUE, {"input": fields}, user, when)
        return data["moderateAssetIssue"]

    def moderate_entry(self, user: User, *, when: datetime = T0, **fields) -> dict:
        data = gql(MOD_ENTRY, {"input": fields}, user, when)
        return data["moderateAssetEntry"]

    def moderate_unit(self, user: User, *, when: datetime = T0, **fields) -> dict:
        data = gql(MOD_UNIT, {"input": fields}, user, when)
        return data["moderateAssetUnit"]

    def queue(self, user: User | None = None, *, when: datetime = T0) -> list[dict]:
        return gql(QUEUE, None, user or self.mod, when)["assetModerationQueue"]

    def entries(
        self, asset: Asset, user: User | None = None, *, when: datetime = T0
    ) -> dict[str, dict]:
        """The unit's entries by ID, over all its issues."""
        data = gql(ISSUES, {"assetId": str(asset.pk)}, user, when)
        return {
            entry["id"]: entry
            for edge in data["assetIssues"]["edges"]
            for entry in edge["node"]["entries"]
        }

    def note(
        self,
        asset: Asset,
        entry_id: str,
        user: User | None = None,
        *,
        when: datetime = T0,
    ) -> tuple[str, str | None]:
        entry = self.entries(asset, user, when=when)[entry_id]
        return entry["noteState"], entry["note"]

    def mine(self, asset: Asset, user: User, *, when: datetime = T0) -> dict:
        data = gql(MINE, {"assetId": str(asset.pk)}, user, when)
        return data["unitBoard"][0]["myLastEntry"]

    def lift_named(self, name: str, **fields: Any) -> Asset:
        return make_unit(self.station, short_description=name, **fields)

    def mark(self, asset: Asset, since: datetime = at(-1)) -> None:
        Asset.objects.filter(pk=asset.pk).update(
            status=AssetStatus.UNDER_MAINTENANCE, status_changed_at=since
        )


class NoteReadTests(GraphQLNoteTestCase):
    def test_a_note_travels_with_its_claim(self):
        result = self.report(self.a, when=at(1), note=f"  {NOTE}  ")
        entry = self.entries(self.lift, when=at(2))[result["entryId"]]
        self.assertEqual(
            (entry["noteState"], entry["note"], entry["noteAt"]),
            ("SHOWN", NOTE, entry["at"]),
        )
        self.assertEqual((entry["flaggedByMe"], entry["flags"]), (False, None))
        plain = self.report(self.b, when=at(3))
        entry = self.entries(self.lift, self.mod, when=at(3))[plain["entryId"]]
        self.assertEqual(
            (entry["noteState"], entry["note"], entry["noteAt"], entry["flags"]),
            ("NONE", None, None, []),
        )

    def test_refused_while_off_and_by_the_filter_with_nothing_written(self):
        set_notes(False)
        result = self.report(self.a, note=NOTE)
        self.assertEqual((result["error"], result["issue"]), ("NOTE_REJECTED", None))
        set_notes(True)
        refused = self.report(self.a, note="mail me: a@example.com")
        self.assertEqual(refused["error"], "NOTE_REJECTED")
        self.assertFalse(Report.all_objects.exists())
        self.report(self.a)
        works = self.works(self.b, note="call 012-345 6789")
        self.assertEqual(works["error"], "NOTE_REJECTED")
        self.assertEqual(Report.all_objects.count(), 1)

    def test_an_empty_or_null_note_is_no_note(self):
        self.report(self.a)
        for who, note in ((self.b, ""), (self.c, "  "), (self.e, None)):
            with self.subTest(note=note):
                result = self.report(who, note=note)
                self.assertIsNone(result["error"])
                # a plain confirmation: a note would have made it a report
                self.assertTrue(result["entryId"].startswith("v:"))

    def test_a_step_free_works_note_waits_while_the_issue_is_open(self):
        self.report(self.a)
        issue = self.report(self.b)["issue"]["id"]
        works = self.works(self.c, when=at(1), issueId=issue, note="Fine now.")[
            "entryId"
        ]
        for viewer, expected in (
            (None, ("HIDDEN", None)),
            (self.e, ("HIDDEN", None)),
            (self.c, ("SHOWN", "Fine now.")),
            (self.mod, ("SHOWN", "Fine now.")),
        ):
            with self.subTest(viewer=viewer and viewer.firebase_id):
                self.assertEqual(
                    self.note(self.lift, works, viewer, when=at(1)), expected
                )
        self.works(self.e, when=at(2))  # two riders: closed
        self.assertEqual(
            self.note(self.lift, works, when=at(2)), ("SHOWN", "Fine now.")
        )

    def test_an_escalator_works_note_shows_at_once(self):
        self.report(self.a, self.escalator, problem="STOPPED")
        issue = self.report(self.b, self.escalator)["issue"]["id"]
        works = self.works(self.c, self.escalator, issueId=issue, note="Running.")[
            "entryId"
        ]
        self.assertEqual(self.note(self.escalator, works), ("SHOWN", "Running."))

    def test_hidden_removed_and_switched_off(self):
        entry = self.report(self.a, note=NOTE)["entryId"]
        self.flag(self.b, entry, "PERSONAL_INFO")
        for viewer, expected in (
            (None, ("HIDDEN", None)),
            (self.a, ("HIDDEN", None)),
            (self.mod, ("HIDDEN", NOTE)),
        ):
            with self.subTest(viewer=viewer and viewer.firebase_id):
                self.assertEqual(self.note(self.lift, entry, viewer), expected)
        self.moderate_entry(self.mod, entryId=entry, hideNote=False)
        self.assertEqual(self.note(self.lift, entry), ("SHOWN", NOTE))
        set_notes(False)
        for viewer in (None, self.a):
            self.assertEqual(self.note(self.lift, entry, viewer), ("HIDDEN", None))
        self.assertEqual(self.note(self.lift, entry, self.mod), ("SHOWN", NOTE))
        set_notes(True)
        self.remove_note(self.a, entry)
        for viewer in (None, self.a, self.mod):
            self.assertEqual(self.note(self.lift, entry, viewer), ("REMOVED", None))

    def test_a_team_claim_note_is_for_moderators(self):
        marked = self.lift_named("Lift B")
        self.mark(marked)
        result = self.works(self.a, marked, note="Staff are using it.")
        self.assertEqual(result["outcome"], "SENT_TO_MODERATORS")
        mine = self.mine(marked, self.a)
        self.assertEqual((mine["noteState"], mine["note"]), ("HIDDEN", None))
        item = next(i for i in self.queue() if i["reason"] == "TEAM_MARK_CLAIM")
        self.assertEqual(item["entry"]["id"], result["entryId"])
        self.assertEqual(
            (item["entry"]["noteState"], item["entry"]["note"]),
            ("SHOWN", "Staff are using it."),
        )


class AddNoteTests(GraphQLNoteTestCase):
    def test_the_viewer_is_told_when_a_note_may_be_added(self):
        first = self.report(self.a)["entryId"]
        vote = self.report(self.b, when=at(1))["entryId"]
        shown = self.entries(self.lift, self.b, when=at(1))
        self.assertTrue(shown[vote]["viewerCanAddNote"])
        self.assertFalse(shown[first]["viewerCanAddNote"])
        self.assertTrue(self.mine(self.lift, self.b, when=at(1))["viewerCanAddNote"])
        for viewer in (None, self.c, self.mod):
            for entry in self.entries(self.lift, viewer, when=at(1)).values():
                self.assertFalse(entry["viewerCanAddNote"])
        set_notes(False)
        self.assertFalse(self.mine(self.lift, self.b, when=at(1))["viewerCanAddNote"])
        set_notes(True)
        set_flag(False)
        self.assertFalse(self.mine(self.lift, self.b, when=at(1))["viewerCanAddNote"])
        set_flag(True)
        # twelve hours later a new "broken" would count again
        self.assertFalse(self.mine(self.lift, self.b, when=at(14))["viewerCanAddNote"])

    def test_add_my_asset_note(self):
        self.report(self.a)
        vote = self.report(self.b, when=at(1))["entryId"]
        before = len(self.entries(self.lift, when=at(1)))
        result = self.add_note(self.b, vote, when=at(2))
        self.assertEqual((result["outcome"], result["error"]), ("RECORDED", None))
        self.assertTrue(result["entryId"].startswith("r:"))
        self.assertEqual(result["assetId"], str(self.lift.pk))
        self.assertIsNotNone(result["issue"])
        shown = self.entries(self.lift, self.b, when=at(2))
        self.assertEqual(len(shown), before)  # on the claim, not an entry of its own
        entry = shown[vote]
        self.assertEqual((entry["noteState"], entry["note"]), ("SHOWN", NOTE))
        self.assertEqual(
            datetime.fromisoformat(entry["noteAt"])
            - datetime.fromisoformat(entry["at"]),
            timedelta(hours=1),
        )
        self.assertFalse(entry["viewerCanAddNote"])
        again = self.add_note(self.b, vote, note="More.", when=at(2))
        self.assertEqual(again["outcome"], "ALREADY_SENT")
        self.assertEqual(
            self.remove_note(self.b, vote, when=at(2))["outcome"], "RECORDED"
        )
        self.assertEqual(self.note(self.lift, vote, when=at(2)), ("REMOVED", None))

    def test_one_request_reads_what_it_wrote(self):
        entry = self.report(self.a)["entryId"]
        query = """
        mutation Two($entryId: ID!, $clientKey: UUID!) {
          add: addMyAssetNote(entryId: $entryId, note: "x", clientKey: $clientKey) {
            issue { entries { note viewerCanAddNote } }
          }
          remove: removeMyAssetNote(entryId: $entryId) {
            issue { entries { note noteState } }
          }
        }"""
        data = gql(query, {"entryId": entry, "clientKey": str(uuid.uuid4())}, self.a)
        self.assertEqual(
            data["add"]["issue"]["entries"],
            [{"note": "x", "viewerCanAddNote": False}],
        )
        self.assertEqual(
            data["remove"]["issue"]["entries"],
            [{"note": None, "noteState": "REMOVED"}],
        )

    def test_the_note_row_is_never_an_entry(self):
        self.report(self.a)
        vote = self.report(self.b)["entryId"]
        added = self.add_note(self.b, vote)["entryId"]
        self.assertEqual(Report.all_objects.get(pk=added[2:]).type, ReportType.NOTE)
        self.assertNotIn(added, self.entries(self.lift, self.mod))

    def test_refusals(self):
        entry = self.report(self.a)["entryId"]
        self.assertEqual(self.add_note(self.b, entry)["error"], "CHANGED")
        self.assertEqual(
            self.add_note(self.a, entry, note="@someone")["error"], "NOTE_REJECTED"
        )
        set_notes(False)
        self.assertEqual(self.add_note(self.a, entry)["error"], "NOTE_REJECTED")
        for query, variables in (
            (ADD, {"entryId": entry, "note": NOTE, "clientKey": str(uuid.uuid4())}),
            (REMOVE, {"entryId": entry}),
            (FLAG, {"entryId": entry, "reason": "SPAM"}),
        ):
            result = run(query, variables, None)
            self.assertTrue(result.errors)
        self.assertEqual(Report.all_objects.count(), 1)
        self.assertFalse(ReportFlag.objects.exists())

    def test_a_note_changes_nothing_else(self):
        """The same claims on two units, notes added on one: every field and count
        the API serves stays the same, also after later claims, a close, the sweep
        and the 14 days to "Status unknown"."""
        viewers = (None, self.a, self.b, self.c, self.mod)

        def same(noted: Asset, bare: Asset, when: datetime) -> None:
            for viewer in viewers:
                with self.subTest(viewer=viewer and viewer.firebase_id, when=when):
                    self.assertEqual(
                        gql(SNAPSHOT, {"assetId": str(noted.pk)}, viewer, when),
                        gql(SNAPSHOT, {"assetId": str(bare.pk)}, viewer, when),
                    )

        def both(act, user: User, pair, when: datetime, **fields) -> list[str]:
            return [act(user, unit, when=when, **fields)["entryId"] for unit in pair]

        def note(user: User, entry_id: str, when: datetime) -> None:
            self.assertIsNone(self.add_note(user, entry_id, when=when)["error"])

        pair = (self.lift_named("Lift N"), self.lift_named("Lift P"))
        opened = both(self.report, self.a, pair, at(0))
        voted = both(self.report, self.b, pair, at(1))
        note(self.b, voted[0], at(1, 5))
        note(self.a, opened[0], at(1, 6))
        same(*pair, at(1, 10))
        works = both(self.works, self.c, pair, at(2))
        note(self.c, works[0], at(2, 5))
        same(*pair, at(2, 10))
        both(self.report, self.e, pair, at(3))
        same(*pair, at(3))
        both(self.works, self.a, pair, at(4))
        both(self.works, self.b, pair, at(5))
        same(*pair, at(5))

        quiet = (self.lift_named("Lift Q"), self.lift_named("Lift R"))
        both(self.report, self.c, quiet, at(0))
        claimed = both(self.works, self.e, quiet, at(1))
        note(self.e, claimed[0], at(11))
        same(*quiet, at(11))
        self.assertEqual(faults.sweep(now=at(80)), 2)
        same(*quiet, at(80))

        stale = (self.lift_named("Lift S"), self.lift_named("Lift T"))
        both(self.report, self.e, stale, at(0))
        reported = both(self.report, self.b, stale, at(6))
        note(self.b, reported[0], at(17))
        same(*stale, at(17))
        same(*stale, at(6) + timedelta(days=lifecycle.UNKNOWN_DAYS_CONFIRMED))


class FlagTests(GraphQLNoteTestCase):
    def test_flagging(self):
        entry = self.report(self.a, note=NOTE)["entryId"]
        result = self.flag(self.b, entry, "SPAM")
        self.assertEqual(
            (result["outcome"], result["error"], result["entryId"]),
            ("RECORDED", None, entry),
        )
        mine = self.entries(self.lift, self.b)[entry]
        self.assertEqual(
            (mine["flaggedByMe"], mine["flags"], mine["noteState"]),
            (True, None, "SHOWN"),
        )
        self.assertFalse(self.entries(self.lift, self.c)[entry]["flaggedByMe"])
        self.assertEqual(
            self.entries(self.lift, self.mod)[entry]["flags"],
            [{"reason": "SPAM", "count": 1}],
        )
        self.flag(self.c, entry, "ABUSE")
        seen = self.entries(self.lift, self.mod)[entry]
        self.assertEqual(
            (seen["noteState"], seen["flags"]),
            (
                "HIDDEN",
                [{"reason": "ABUSE", "count": 1}, {"reason": "SPAM", "count": 1}],
            ),
        )
        self.assertEqual(self.note(self.lift, entry), ("HIDDEN", None))
        self.assertEqual(self.flag(self.b, entry)["outcome"], "ALREADY_SENT")

    def test_flag_refusals(self):
        entry = self.report(self.a, note=NOTE)["entryId"]
        self.assertEqual(self.flag(self.n1, entry)["error"], "ACCOUNT_TOO_NEW")
        self.assertEqual(self.flag(self.a, entry)["error"], "CHANGED")
        User.objects.filter(pk=self.b.pk).update(is_blocked=True)
        self.assertEqual(
            self.flag(User.objects.get(pk=self.b.pk), entry)["error"], "BLOCKED"
        )
        result = run(FLAG, {"entryId": "r:nope", "reason": "SPAM"}, self.c)
        self.assertTrue(result.errors)


class ModeratorTests(GraphQLNoteTestCase):
    def test_only_a_moderator(self):
        issue = self.report(self.a, note=NOTE)["issue"]["id"]
        entry = Report.all_objects.get()
        calls = (
            (MOD_ISSUE, {"input": {"issueId": issue, "markReviewed": True}}),
            (MOD_ENTRY, {"input": {"entryId": f"r:{entry.pk}", "hideNote": True}}),
            (MOD_UNIT, {"input": {"assetId": str(self.lift.pk), "verify": True}}),
            (QUEUE, {}),
        )
        for query, variables in calls:
            for viewer in (None, self.b):
                with self.subTest(query=query[:30], viewer=viewer):
                    result = run(query, variables, viewer)
                    self.assertTrue(result.errors)
                    if viewer is not None:
                        self.assertEqual(result.errors[0].message, "Moderators only.")
        User.objects.filter(pk=self.mod.pk).update(is_blocked=True)
        blocked = User.objects.get(pk=self.mod.pk)
        for query, variables in calls[:3]:
            data = gql(query, variables, blocked)
            self.assertEqual(next(iter(data.values()))["error"], "BLOCKED")
        self.assertEqual(run(QUEUE, {}, blocked).errors[0].message, "Moderators only.")
        self.assertFalse(
            gql("query { canModerateAssets }", None, blocked)["canModerateAssets"]
        )
        seen = self.entries(self.lift, blocked)[f"r:{entry.pk}"]
        self.assertIsNone(seen["flags"])
        entry.refresh_from_db()
        self.assertIsNone(entry.note_hidden_at)
        self.assertIsNone(Issue.objects.get().reviewed_at)

    def test_dismiss_and_undo(self):
        issue = self.report(self.a, when=at(0))["issue"]
        stale = self.moderate_issue(
            self.mod,
            when=at(1),
            issueId=issue["id"],
            dismiss="INVALID",
            seenLastBrokenAt=at(-1).isoformat(),
        )
        self.assertEqual((stale["error"], stale["entryId"]), ("CHANGED", None))
        done = self.moderate_issue(
            self.mod,
            when=at(1),
            issueId=issue["id"],
            dismiss="DUPLICATE",
            seenLastBrokenAt=issue["lastBrokenAt"],
        )
        self.assertEqual(
            (done["outcome"], done["error"], done["issue"]), ("RECORDED", None, None)
        )
        other = make_moderator("mod2")
        self.assertEqual(
            self.retract(other, done["entryId"], when=at(1, 5))["error"], "CHANGED"
        )
        undone = self.retract(self.mod, done["entryId"], when=at(1, 10))
        self.assertEqual(undone["error"], None)
        self.assertEqual(
            (undone["issue"]["id"], undone["issue"]["state"]),
            (issue["id"], "REPORTED"),
        )

    def test_mark_reviewed(self):
        self.report(self.a, when=at(0))
        self.works(self.a, when=at(1))
        issue = self.report(self.a, when=at(2))["issue"]["id"]
        self.assertTrue(Issue.objects.get(pk=issue).needs_review)
        done = self.moderate_issue(
            self.mod, when=at(3), issueId=issue, markReviewed=True
        )
        self.assertFalse(done["issue"]["needsReview"])
        for fields in ({"issueId": issue}, {"issueId": issue, "dismiss": "INVALID"}):
            self.assertTrue(run(MOD_ISSUE, {"input": fields}, self.mod).errors)

    def test_hide_keep_and_settle(self):
        entry = self.report(self.a, note=NOTE)["entryId"]
        done = self.moderate_entry(self.mod, entryId=entry, hideNote=True)
        self.assertEqual((done["outcome"], done["entryId"]), ("RECORDED", entry))
        self.assertEqual(self.note(self.lift, entry), ("HIDDEN", None))
        self.assertEqual(Report.all_objects.get().note_hidden_by_id, self.mod.pk)
        self.moderate_entry(self.mod, entryId=entry, hideNote=False)
        self.assertEqual(self.note(self.lift, entry), ("SHOWN", NOTE))
        # nothing to settle on an issue's entry
        self.assertTrue(run(MOD_ENTRY, {"input": {"entryId": entry}}, self.mod).errors)

        marked = self.lift_named("Lift B")
        self.mark(marked)
        claim = self.works(self.b, marked)["entryId"]
        done = self.moderate_entry(self.mod, entryId=claim)
        self.assertEqual(done["outcome"], "RECORDED")
        self.assertNotIn("TEAM_MARK_CLAIM", [item["reason"] for item in self.queue()])
        missing = self.moderate_entry(self.mod, entryId=claim, hideNote=True)
        self.assertEqual(missing["error"], "CHANGED")

    def test_units(self):
        added = self.report(
            self.a,
            newUnit={
                "stationId": str(self.station.pk),
                "kind": "LIFT",
                "levels": [],
                "entrance": "C",
                "isDifferentUnit": True,
            },
        )
        unit = added["assetId"]

        def state() -> tuple[bool, bool]:
            row = Asset.objects.get(pk=unit)
            return row.is_verified, row.is_hidden

        self.assertEqual(state(), (False, False))
        self.moderate_unit(self.mod, assetId=unit, verify=True)
        self.assertEqual(state(), (True, False))
        self.moderate_unit(self.mod, assetId=unit, verify=False)
        self.assertEqual(state(), (False, False))
        for fields in (
            {"assetId": unit},
            {"assetId": unit, "verify": True, "hide": True},
            {"assetId": unit, "mergeIntoAssetId": unit},
            {"assetId": unit, "hide": True},  # it has an open issue
        ):
            with self.subTest(fields):
                self.assertTrue(run(MOD_UNIT, {"input": fields}, self.mod).errors)
        done = self.moderate_unit(
            self.mod, assetId=unit, mergeIntoAssetId=str(self.lift.pk)
        )
        self.assertEqual(
            (done["outcome"], done["assetId"]), ("RECORDED", str(self.lift.pk))
        )
        self.assertEqual(done["issue"]["state"], "REPORTED")
        self.assertFalse(Asset.objects.filter(pk=unit).exists())
        gone = self.moderate_unit(self.mod, assetId=unit, verify=True)
        self.assertEqual(gone["error"], "UNIT_GONE")

    def test_hide_and_show_a_unit(self):
        unit = self.lift_named("Imported", source=AssetSource.OSM, is_verified=False)
        self.moderate_unit(self.mod, assetId=str(unit.pk), hide=True)
        self.assertTrue(Asset.objects.get(pk=unit.pk).is_hidden)
        self.moderate_unit(self.mod, assetId=str(unit.pk), hide=False)
        self.assertFalse(Asset.objects.get(pk=unit.pk).is_hidden)
        # the team's own units stay verified
        self.assertTrue(
            run(
                MOD_UNIT,
                {"input": {"assetId": str(self.lift.pk), "verify": False}},
                self.mod,
            ).errors
        )


class QueueTests(GraphQLNoteTestCase):
    def build(self, tag: str) -> dict[str, str]:
        """One of each reason; returns the unit of each."""
        units = {}
        flagged = self.lift_named(f"{tag} flagged")
        entry = self.report(self.a, flagged, when=at(-2), note=NOTE)["entryId"]
        self.flag(self.b, entry, when=at(-1))
        units["FLAGGED_NOTE"] = flagged

        marked = self.lift_named(f"{tag} marked")
        self.mark(marked)
        self.works(self.c, marked, when=at(-3))
        units["TEAM_MARK_CLAIM"] = marked

        again = self.lift_named(f"{tag} again")
        self.report(self.b, again, when=at(-6))
        self.works(self.b, again, when=at(-5))
        self.report(self.b, again, when=at(-4))
        units["NEEDS_REVIEW"] = again

        silent = self.lift_named(f"{tag} silent")
        days = lifecycle.UNKNOWN_DAYS_REPORTED + 1
        self.report(self.c, silent, when=at(-24 * days))
        units["STATUS_UNKNOWN"] = silent

        added = self.report(
            self.e,
            when=at(-1),
            newUnit={
                "stationId": str(self.quiet.pk),
                "kind": "ESCALATOR",
                "levels": [],
                "isDifferentUnit": True,
            },
            problem="STOPPED",
        )["assetId"]
        units["NEW_UNIT"] = Asset.objects.get(pk=added)

        old = self.lift_named(f"{tag} old mark")
        self.mark(old, at(-24 * (lifecycle.TEAM_MARK_REVIEW_DAYS + 1)))
        units["OLD_TEAM_MARK"] = old
        return {reason: str(unit.pk) for reason, unit in units.items()}

    def test_every_reason_with_its_unit(self):
        units = self.build("a")
        items = self.queue()
        self.assertEqual(
            [(item["reason"], item["asset"]["id"]) for item in items],
            [
                (reason, units[reason])
                for reason in (
                    "FLAGGED_NOTE",
                    "TEAM_MARK_CLAIM",
                    "NEEDS_REVIEW",
                    "STATUS_UNKNOWN",
                    "NEW_UNIT",
                    "OLD_TEAM_MARK",
                )
            ],
        )
        by_reason = {item["reason"]: item for item in items}
        flagged = by_reason["FLAGGED_NOTE"]
        self.assertEqual(flagged["since"], at(-1).isoformat())
        self.assertEqual(flagged["entry"]["note"], NOTE)
        self.assertEqual(flagged["entry"]["flags"], [{"reason": "ABUSE", "count": 1}])
        self.assertIsNotNone(flagged["issue"])
        claim = by_reason["TEAM_MARK_CLAIM"]
        self.assertEqual((claim["issue"], claim["since"]), (None, at(-3).isoformat()))
        self.assertTrue(by_reason["NEEDS_REVIEW"]["issue"]["needsReview"])
        self.assertIsNone(by_reason["NEEDS_REVIEW"]["entry"])
        self.assertEqual(by_reason["STATUS_UNKNOWN"]["issue"]["state"], "REPORTED")
        self.assertIsNone(by_reason["NEW_UNIT"]["issue"])
        self.assertEqual(
            by_reason["NEW_UNIT"]["asset"]["station"]["displayName"], "Kelana Jaya"
        )

    def test_what_leaves_the_list(self):
        units = self.build("a")
        items = {item["reason"]: item for item in self.queue()}
        self.moderate_entry(
            self.mod, entryId=items["FLAGGED_NOTE"]["entry"]["id"], hideNote=False
        )
        self.moderate_entry(self.mod, entryId=items["TEAM_MARK_CLAIM"]["entry"]["id"])
        self.moderate_issue(
            self.mod, issueId=items["NEEDS_REVIEW"]["issue"]["id"], markReviewed=True
        )
        self.mark(Asset.objects.get(pk=units["STATUS_UNKNOWN"]))
        self.moderate_unit(self.mod, assetId=units["NEW_UNIT"], verify=True)
        self.mark(Asset.objects.get(pk=units["OLD_TEAM_MARK"]))
        self.assertEqual(self.queue(), [])
        # a later flag lists a kept note again
        self.flag(self.c, items["FLAGGED_NOTE"]["entry"]["id"], when=at(1))
        self.assertEqual(
            [item["reason"] for item in self.queue(when=at(1))], ["FLAGGED_NOTE"]
        )

    def test_removed_undone_and_dismissed_notes_stay_listed(self):
        removed = self.report(self.a, note=NOTE)["entryId"]
        undone = self.report(self.a, self.lift_named("U"), note=NOTE)["entryId"]
        dismissed = self.report(self.a, self.lift_named("D"), note=NOTE)
        for entry in (removed, undone, dismissed["entryId"]):
            self.flag(self.b, entry, "PERSONAL_INFO")
        self.assertEqual(len(self.queue()), 3)
        self.remove_note(self.a, removed)
        self.retract(self.a, undone, when=at(0, 5))
        self.dismiss(dismissed["issue"]["id"], when=at(1))
        # only a moderator's decision takes a flagged note off the list
        self.assertEqual(
            sorted(item["entry"]["id"] for item in self.queue()),
            sorted((removed, undone, dismissed["entryId"])),
        )

    def test_a_past_expected_date_lists_a_mark_and_oldest_comes_first(self):
        late = self.lift_named("late")
        self.mark(late, at(-24))
        Asset.objects.filter(pk=late.pk).update(
            status_expected_back_on=(T0 - timedelta(days=1)).date()
        )
        older = self.lift_named("older")
        self.mark(older, ESTABLISHED)
        items = self.queue()
        self.assertEqual(
            [item["asset"]["shortDescription"] for item in items], ["older", "late"]
        )

    def test_a_fixed_number_of_queries(self):
        def measure() -> int:
            with cachalot_disabled(), CaptureQueriesContext(connection) as captured:
                result = run(QUEUE, None, self.mod, T0)
            self.assertIsNone(result.errors)
            return len(captured)

        self.build("a")
        small = measure()
        self.build("b")
        self.assertEqual(measure(), small)
        self.assertLessEqual(small, 20)

    def test_each_reason_is_capped(self):
        for i in range(52):
            self.mark(self.lift_named(f"m{i:02}"), at(-24 * 20, i))
        items = self.queue()
        self.assertEqual(len(items), 50)
        self.assertEqual(items[0]["asset"]["shortDescription"], "m00")


class EntriesPageTests(GraphQLNoteTestCase):
    def test_last_gives_the_newest_oldest_first(self):
        self.report(self.a, when=at(0))
        ids = [
            self.report(user, when=at(i + 1))["entryId"]
            for i, user in enumerate((self.b, self.c, self.e, self.n1))
        ]
        query = """
        query ($assetId: ID!, $first: Int, $last: Int) {
          unitBoard(assetId: $assetId) {
            openIssues { entries(first: $first, last: $last) { id } }
          }
        }"""

        def page(**args: int) -> list[str]:
            variables = {"assetId": str(self.lift.pk), **args}
            data = gql(query, variables, None, at(6))
            return [e["id"] for e in data["unitBoard"][0]["openIssues"][0]["entries"]]

        self.assertEqual(page(last=2), ids[-2:])
        self.assertEqual(page(last=2, first=1), ids[-2:])
        self.assertEqual(len(page(last=200)), 5)
        self.assertEqual(len(page(first=2)), 2)
        for last in (0, 201, -1):
            variables = {"assetId": str(self.lift.pk), "last": last}
            self.assertTrue(run(query, variables, None, at(6)).errors)


class RuleTests(GraphQLNoteTestCase):
    def test_note_thresholds(self):
        query = (
            "query { assetRules { noteMaxLength flagsPerDay flagAccountsToHide "
            "notesEnabled } }"
        )
        expected = {
            "noteMaxLength": lifecycle.NOTE_MAX_LENGTH,
            "flagsPerDay": lifecycle.FLAGS_PER_DAY,
            "flagAccountsToHide": lifecycle.FLAG_ACCOUNTS_TO_HIDE,
            "notesEnabled": True,
        }
        self.assertEqual(gql(query)["assetRules"], expected)
        set_notes(False)
        self.assertFalse(gql(query)["assetRules"]["notesEnabled"])


class SchemaTests(GraphQLNoteTestCase):
    def test_new_types_name_nobody(self):
        types = schema._schema.type_map
        self.assertEqual(set(types["NoteFlag"].fields), {"reason", "count"})
        self.assertEqual(
            set(types["ModerationItem"].fields),
            {"reason", "asset", "issue", "entry", "since"},
        )
        self.assertEqual(
            set(types["NoteState"].values), {"NONE", "SHOWN", "HIDDEN", "REMOVED"}
        )
        self.assertNotIn("PHOTO_WAITING", types["ModerationReason"].values)
        for name, graphql_type in types.items():
            if not isinstance(graphql_type, GraphQLObjectType):
                continue
            self.assertNotIn(name, ("Report", "ReportFlag", "Vote"))


class FinderTests(GraphQLNoteTestCase):
    """`/station`: one query of every unit with a problem, across the network."""

    QUERY = """
    query Finder {
      unitBoard(problemsOnly: true) {
        code teamMarkedAt expectedBackOn
        asset {
          id assetType shortDescription lineId
          station { id displayName lines { id code displayColor } }
        }
        openIssues {
          state riderCount openedAt lastEntryAt lastBrokenAt confirmedAt problem
        }
        lastClosed { closedAt resolution }
      }
    }"""

    def measure(self, user: User | None) -> tuple[int, int]:
        with cachalot_disabled(), CaptureQueriesContext(connection) as captured:
            result = run(self.QUERY, None, user, at(3))
        self.assertIsNone(result.errors)
        return len(captured), len(result.data["unitBoard"])

    def busy(self, station: Station, user: User, name: str) -> None:
        down = make_unit(station, line=self.kj, short_description=f"{name} down")
        self.report(user, down, when=at(1))
        fixed = make_unit(station, AssetType.ESCALATOR, short_description=f"{name} up")
        self.report(user, fixed, when=at(1), problem="STOPPED")
        self.works(user, fixed, when=at(2))
        self.mark(make_unit(station, short_description=f"{name} marked"))

    def test_no_query_per_unit_or_station(self):
        self.busy(self.station, self.a, "one")
        small = {viewer: self.measure(viewer) for viewer in (None, self.mod)}
        for index, user in enumerate((self.b, self.c, self.e)):
            station = Station.objects.create(
                display_name=f"Station {index}", location=self.station.location
            )
            StationLine.objects.create(
                station=station,
                line=self.kj,
                display_name=station.display_name,
                internal_representation=f"KJ9{index}",
            )
            self.busy(station, user, f"s{index}")
        for viewer, (count, units) in small.items():
            with self.subTest(viewer=viewer and viewer.firebase_id):
                more_count, more_units = self.measure(viewer)
                self.assertEqual(more_units, units * 4)
                self.assertEqual(more_count, count)
                self.assertLessEqual(count, 6)
