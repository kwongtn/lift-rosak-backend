"""Station equipment faults, phase 1b: fixes from the review of notes and flags.

A hidden note holds its writer; a flagged note stays under To review after its writer
takes it back; the vote that closes an issue takes a note; a client key answers only
its own write; a note of invisible characters is no note. Times are naive Kuala Lumpur.
"""

import uuid
from datetime import timedelta

from django.test import SimpleTestCase

from operation.enums import AssetStatus
from operation.models import Asset
from reporting.enums import FlagReason, IssueState, ReportType
from reporting.models import Issue, Report, ReportFlag
from reporting.services import faults, lifecycle, notes
from reporting.services.faults import Writer
from reporting.test_fault_admin import messages
from reporting.test_fault_graphql import REPORT, T0, at, gql, make_unit, run
from reporting.test_fault_graphql_notes import (
    ADD,
    NOTE,
    SNAPSHOT,
    GraphQLNoteTestCase,
    set_notes,
)
from reporting.test_fault_note_admin import NoteAdminTestCase

HOLD = timedelta(hours=24)


class FixTestCase(GraphQLNoteTestCase):
    def lift_named(self, name: str) -> Asset:
        return make_unit(self.station, short_description=name)

    def mark(self, asset: Asset) -> None:
        Asset.objects.filter(pk=asset.pk).update(
            status=AssetStatus.UNDER_MAINTENANCE, status_changed_at=at(-1)
        )

    def add_errors(self, user, entry_id: str, *, note=NOTE, key=None, when=T0):
        """addMyAssetNote's GraphQL errors, if any."""
        variables = {
            "entryId": entry_id,
            "note": note,
            "clientKey": str(key or uuid.uuid4()),
        }
        return run(ADD, variables, user, when).errors

    def report_errors(self, user, asset, *, key, when=T0):
        payload = {"assetId": str(asset.pk), "clientKey": str(key)}
        return run(REPORT, {"input": payload}, user, when).errors

    def voted(self) -> str:
        """a reports, b confirms an hour later; b's vote."""
        self.report(self.a)
        return self.report(self.b, when=at(1))["entryId"]


class HoldTests(FixTestCase):
    def assert_held(self, result: dict) -> None:
        self.assertEqual((result["error"], result["outcome"]), ("NOTE_HELD", None))

    def test_a_hidden_claim_note_cannot_be_sent_again_after_an_undo(self):
        entry = self.report(self.a, note=NOTE)["entryId"]
        self.flag(self.b, entry, "PERSONAL_INFO", when=at(0, 1))
        self.assertIsNone(self.retract(self.a, entry, when=at(0, 2))["error"])
        rows = Report.all_objects.count(), Issue.objects.count()
        self.assert_held(self.report(self.a, note=NOTE, when=at(0, 3)))
        self.assertEqual((Report.all_objects.count(), Issue.objects.count()), rows)
        # without a note the send goes through
        again = self.report(self.a, when=at(0, 3))
        self.assertEqual((again["error"], again["outcome"]), (None, "RECORDED"))

    def test_a_hidden_added_note_cannot_be_added_again(self):
        vote = self.voted()
        note = self.add_note(self.b, vote, when=at(1, 1))["entryId"]
        self.flag(self.c, vote, "PERSONAL_INFO", when=at(1, 2))
        self.assertIsNone(self.retract(self.b, note, when=at(1, 3))["error"])
        self.assertFalse(
            self.entries(self.lift, self.b, when=at(1, 4))[vote]["viewerCanAddNote"]
        )
        self.assert_held(self.add_note(self.b, vote, when=at(1, 4)))
        self.assertEqual(Report.all_objects.filter(type=ReportType.NOTE).count(), 1)

    def test_a_moderators_hide_holds_the_writer_on_every_unit(self):
        entry = self.report(self.a, note=NOTE)["entryId"]
        self.moderate_entry(self.mod, entryId=entry, hideNote=True, when=at(0, 1))
        other = self.lift_named("other")
        self.assert_held(self.report(self.a, other, note=NOTE, when=at(0, 2)))
        issue = self.report(self.b, other, when=at(0, 3))["issue"]["id"]
        self.assert_held(self.works(self.a, other, note=NOTE, when=at(0, 4)))
        # someone else is not held
        sent = self.works(self.c, other, issueId=issue, note=NOTE, when=at(0, 5))
        self.assertIsNone(sent["error"])

    def test_a_removed_note_still_holds(self):
        entry = self.report(self.a, note=NOTE)["entryId"]
        self.flag(self.b, entry, "PERSONAL_INFO", when=at(0, 1))
        self.assertIsNone(self.remove_note(self.a, entry, when=at(0, 2))["error"])
        other = self.lift_named("other")
        self.assert_held(self.report(self.a, other, note=NOTE, when=at(0, 3)))

    def test_the_hold_ends_after_a_day(self):
        entry = self.report(self.a, note=NOTE)["entryId"]
        self.flag(self.b, entry, "PERSONAL_INFO")
        before = self.lift_named("before")
        self.assert_held(
            self.report(
                self.a, before, note=NOTE, when=T0 + HOLD - timedelta(minutes=1)
            )
        )
        after = self.lift_named("after")
        result = self.report(self.a, after, note=NOTE, when=T0 + HOLD)
        self.assertIsNone(result["error"])

    def test_a_keep_ends_the_hold_even_after_an_undo(self):
        entry = self.report(self.a, note=NOTE)["entryId"]
        self.flag(self.b, entry, "PERSONAL_INFO", when=at(0, 1))
        self.retract(self.a, entry, when=at(0, 2))
        [item] = self.queue(when=at(0, 3))
        kept = self.moderate_entry(
            self.mod, entryId=item["entry"]["id"], hideNote=False, when=at(0, 4)
        )
        self.assertIsNone(kept["error"])
        again = self.report(self.a, note=NOTE, when=at(0, 5))
        self.assertIsNone(again["error"])

    def test_notes_switched_off_is_said_first(self):
        entry = self.report(self.a, note=NOTE)["entryId"]
        self.flag(self.b, entry, "PERSONAL_INFO")
        set_notes(False)
        other = self.lift_named("other")
        result = self.report(self.a, other, note=NOTE, when=at(0, 1))
        self.assertEqual(result["error"], "NOTE_REJECTED")

    def test_the_rules_serve_the_hold(self):
        data = gql("query { assetRules { noteHoldHours } }")
        self.assertEqual(
            data["assetRules"], {"noteHoldHours": lifecycle.NOTE_HOLD_HOURS}
        )
        self.assertEqual(timedelta(hours=lifecycle.NOTE_HOLD_HOURS), HOLD)


class TakenBackNoteTests(FixTestCase):
    def listed(self, when) -> dict[str, dict]:
        """The flagged notes under To review, by unit ID."""
        return {
            item["asset"]["id"]: item
            for item in self.queue(when=when)
            if item["reason"] == "FLAGGED_NOTE"
        }

    def assert_taken_back(self, item: dict) -> None:
        entry = item["entry"]
        self.assertEqual((entry["noteState"], entry["note"]), ("REMOVED", None))
        self.assertEqual(entry["flags"], [{"reason": "ABUSE", "count": 1}])

    def test_an_undone_claim_note_stays_listed(self):
        entry = self.report(self.a, note=NOTE)["entryId"]
        self.flag(self.b, entry, when=at(0, 1))
        self.retract(self.a, entry, when=at(0, 2))
        self.assertEqual(Issue.objects.get().state, IssueState.DISMISSED)  # withdrawn
        item = self.listed(at(0, 3))[str(self.lift.pk)]
        self.assert_taken_back(item)
        self.assertEqual(
            (item["entry"]["id"], item["entry"]["kind"]), (entry, "BROKEN")
        )
        self.assertIsNone(item["issue"])
        done = self.moderate_entry(
            self.mod, entryId=entry, hideNote=True, when=at(0, 4)
        )
        self.assertIsNone(done["error"])
        self.assertEqual(self.queue(when=at(0, 5)), [])

    def test_a_removed_note_stays_listed(self):
        entry = self.report(self.a, note=NOTE)["entryId"]
        self.flag(self.b, entry, when=at(0, 1))
        self.remove_note(self.a, entry, when=at(0, 2))
        item = self.listed(at(0, 3))[str(self.lift.pk)]
        self.assert_taken_back(item)
        self.assertEqual(item["entry"]["id"], entry)
        done = self.moderate_entry(
            self.mod, entryId=entry, hideNote=False, when=at(0, 4)
        )
        self.assertIsNone(done["error"])
        self.assertEqual(self.queue(when=at(0, 5)), [])
        self.assertEqual(self.note(self.lift, entry, when=at(0, 6)), ("REMOVED", None))

    def test_an_undone_added_note_is_listed_by_its_own_id(self):
        vote = self.voted()
        first = self.add_note(self.b, vote, when=at(1, 1))["entryId"]
        self.flag(self.c, vote, when=at(1, 2))
        self.retract(self.b, first, when=at(1, 3))
        second = self.add_note(self.b, vote, note="Door two.", when=at(1, 4))
        self.assertIsNone(second["error"])
        item = self.listed(at(1, 5))[str(self.lift.pk)]
        self.assert_taken_back(item)
        self.assertEqual(
            (item["entry"]["id"], item["entry"]["kind"]), (first, "BROKEN")
        )
        done = self.moderate_entry(
            self.mod, entryId=first, hideNote=True, when=at(1, 6)
        )
        self.assertIsNone(done["error"])
        self.assertEqual(self.queue(when=at(1, 7)), [])
        # the note that took its place is untouched
        self.assertEqual(
            self.note(self.lift, vote, when=at(1, 7)), ("SHOWN", "Door two.")
        )

    def test_a_note_undone_with_its_vote_stays_listed(self):
        vote = self.voted()
        note = self.add_note(self.b, vote, when=at(1, 1))["entryId"]
        self.flag(self.c, vote, when=at(1, 2))
        self.retract(self.b, vote, when=at(1, 3))
        item = self.listed(at(1, 4))[str(self.lift.pk)]
        self.assert_taken_back(item)
        self.assertEqual((item["entry"]["id"], item["entry"]["kind"]), (note, "BROKEN"))
        done = self.moderate_entry(
            self.mod, entryId=note, hideNote=False, when=at(1, 5)
        )
        self.assertIsNone(done["error"])
        self.assertEqual(self.queue(when=at(1, 6)), [])

    def test_a_hidden_unit_and_a_dismissed_issue_keep_their_flagged_notes(self):
        added = self.report(
            self.a,
            note=NOTE,
            newUnit={
                "stationId": str(self.quiet.pk),
                "kind": "LIFT",
                "levels": [],
                "isDifferentUnit": True,
            },
        )
        self.flag(self.b, added["entryId"], when=at(0, 1))
        self.retract(self.a, added["entryId"], when=at(0, 2))
        self.assertTrue(Asset.objects.get(pk=added["assetId"]).is_hidden)
        dismissed = self.lift_named("dismissed")
        report = self.report(self.c, dismissed, note=NOTE, when=at(0, 3))
        self.flag(self.b, report["entryId"], when=at(0, 4))
        self.dismiss(report["issue"]["id"], when=at(1))
        listed = self.listed(at(1, 1))
        self.assertEqual(set(listed), {added["assetId"], str(dismissed.pk)})
        self.assertEqual([i["issue"] for i in listed.values()], [None, None])
        self.assertEqual(listed[str(dismissed.pk)]["entry"]["note"], NOTE)
        for item in listed.values():
            done = self.moderate_entry(
                self.mod, entryId=item["entry"]["id"], hideNote=True, when=at(1, 2)
            )
            self.assertIsNone(done["error"])
        self.assertEqual(self.listed(at(1, 3)), {})

    def test_a_taken_back_note_with_nothing_to_decide_still_answers_changed(self):
        entry = self.report(self.a, note=NOTE)["entryId"]
        self.retract(self.a, entry, when=at(0, 1))
        result = self.moderate_entry(
            self.mod, entryId=entry, hideNote=True, when=at(0, 2)
        )
        self.assertEqual(result["error"], "CHANGED")
        self.assertFalse(Report.all_objects.filter(note_hidden_at__isnull=False))


class AdminTakenBackNoteTests(NoteAdminTestCase):
    def test_the_actions_reach_an_undone_note(self):
        row = self.note(self.a, "Door stuck open.", 47)
        faults.flag_note(
            Writer.user(self.b.pk), f"r:{row.pk}", FlagReason.ABUSE, now=self.at(47.1)
        )
        faults.retract(Writer.user(self.a.pk), f"r:{row.pk}", now=self.at(47.2))
        url = "/admin/reporting/report/?to_review=flagged_notes"
        page = self.client.get(url)
        self.assertEqual([r.pk for r in page.context["cl"].result_list], [row.pk])
        done = self.act("reporting_report", "hide_note", [row.pk])
        self.assertEqual(messages(done), ["Hid 1 note."])
        self.assertIsNotNone(self.row(row).note_hidden_at)
        done = self.act("reporting_report", "keep_note", [row.pk])
        self.assertEqual(messages(done), ["Kept 1 note showing."])
        self.assertIsNone(self.row(row).note_hidden_at)
        self.assertEqual(ReportFlag.objects.count(), 1)


class ClosingVoteNoteTests(FixTestCase):
    def closed(self) -> tuple[str, str]:
        """a and b report, c says it works, e's "works" closes it. e's and c's
        votes."""
        self.report(self.a)
        self.report(self.b, when=at(1))
        waiting = self.works(self.c, when=at(2))["entryId"]
        closing = self.works(self.e, when=at(2, 1))
        self.assertEqual(closing["issue"]["state"], "RESOLVED")
        return closing["entryId"], waiting

    def can_add(self, user, entry_id: str, when) -> bool:
        return self.entries(self.lift, user, when=when)[entry_id]["viewerCanAddNote"]

    def snapshot(self, when) -> dict:
        return gql(SNAPSHOT, {"assetId": str(self.lift.pk)}, self.e, when)

    def test_the_closing_vote_takes_a_note(self):
        closing, _ = self.closed()
        self.assertTrue(self.can_add(self.e, closing, at(2, 2)))
        mine = self.row(self.lift, self.e, when=at(2, 2))["myLastEntry"]
        self.assertEqual(mine["id"], closing)
        before = self.snapshot(at(2, 3))
        added = self.add_note(self.e, closing, when=at(2, 3))
        self.assertEqual((added["error"], added["outcome"]), (None, "RECORDED"))
        self.assertEqual(self.snapshot(at(2, 3)), before)
        self.assertEqual(Issue.objects.get().state, IssueState.RESOLVED)
        self.assertEqual(self.note(self.lift, closing, when=at(2, 4)), ("SHOWN", NOTE))
        self.assertFalse(self.can_add(self.e, closing, at(2, 4)))
        # undoing the closing claim takes the note with it
        self.assertIsNone(self.retract(self.e, closing, when=at(2, 5))["error"])
        self.assertTrue(Report.all_objects.get(type=ReportType.NOTE).is_removed)
        self.assertEqual(Issue.objects.get().state, IssueState.FIX_REPORTED)

    def test_only_for_fifteen_minutes(self):
        closing, _ = self.closed()
        self.assertTrue(self.can_add(self.e, closing, at(2, 16)))
        self.assertFalse(self.can_add(self.e, closing, at(2, 17)))
        late = self.add_note(self.e, closing, when=at(2, 17))
        self.assertEqual(late["error"], "CHANGED")

    def test_only_the_claim_that_closed_it(self):
        _, waiting = self.closed()
        self.assertEqual(
            self.add_note(self.c, waiting, when=at(2, 2))["error"], "CHANGED"
        )

    def test_not_once_a_new_issue_is_open(self):
        closing, _ = self.closed()
        self.report(self.a, when=at(2, 2))
        self.assertEqual(
            self.add_note(self.e, closing, when=at(2, 3))["error"], "CHANGED"
        )

    def test_not_after_a_quiet_close(self):
        self.report(self.a)
        works = self.works(self.b, when=at(1))["entryId"]
        faults.sweep(now=at(74))
        self.assertEqual(Issue.objects.get().state, IssueState.RESOLVED)
        self.assertEqual(
            self.add_note(self.b, works, when=at(74, 1))["error"], "CHANGED"
        )

    def test_the_later_of_a_team_claim_and_a_closing_claim(self):
        self.mark(self.lift)
        claim = self.works(self.a, when=at(0))["entryId"]
        self.report(self.a, when=at(1))
        closing = self.works(self.a, when=at(1, 1))["entryId"]
        targets = faults.note_targets(self.a.pk, [self.lift.pk], at(1, 2))
        self.assertEqual(targets, {self.lift.pk: closing})
        self.assertNotEqual(closing, claim)


class ReplayedKeyTests(FixTestCase):
    def test_the_claims_own_key_saves_no_note_and_says_so(self):
        key = uuid.uuid4()
        entry = self.report(self.a, key=key)["entryId"]
        self.assertTrue(self.add_errors(self.a, entry, key=key, when=at(0, 1)))
        self.assertFalse(Report.all_objects.exclude(description="").exists())

    def test_a_votes_key_is_refused_too(self):
        self.report(self.a)
        key = uuid.uuid4()
        vote = self.report(self.b, key=key, when=at(1))["entryId"]
        self.assertTrue(self.add_errors(self.b, vote, key=key, when=at(1, 1)))
        self.assertFalse(Report.all_objects.filter(type=ReportType.NOTE).exists())

    def test_a_notes_key_answers_only_that_note(self):
        vote = self.voted()
        key = uuid.uuid4()
        first = self.add_note(self.b, vote, key=key, when=at(1, 1))
        again = self.add_note(self.b, vote, key=key, when=at(1, 2))
        self.assertEqual(again["entryId"], first["entryId"])
        other = self.lift_named("other")
        self.report(self.a, other, when=at(1, 3))
        second = self.report(self.b, other, when=at(1, 4))["entryId"]
        self.assertTrue(self.add_errors(self.b, second, key=key, when=at(1, 5)))
        third = self.lift_named("third")
        self.assertTrue(self.report_errors(self.b, third, key=key, when=at(1, 6)))
        self.assertFalse(Issue.objects.filter(asset=third).exists())


class BlankNoteTests(SimpleTestCase):
    def test_a_note_of_invisible_characters_is_no_note(self):
        for blank in (
            "\u200b",
            " \u200b\u2060\ufeff ",
            "\u200e\u200f",
            "\n\u00ad\n",
            "\u202e",
        ):
            with self.subTest(ascii(blank)):
                self.assertEqual(notes.tidy(blank), "")
        self.assertEqual(notes.tidy(" ok\u200b "), "ok\u200b")


class BlankNoteWriteTests(FixTestCase):
    def test_nothing_is_stored(self):
        vote = self.voted()
        entry = self.report(self.c, note="\u200b", when=at(1, 1))["entryId"]
        self.assertEqual(self.note(self.lift, entry, when=at(1, 2)), ("NONE", None))
        self.assertTrue(self.add_errors(self.b, vote, note="\u2060", when=at(1, 2)))
        self.assertFalse(Report.all_objects.exclude(description="").exists())
