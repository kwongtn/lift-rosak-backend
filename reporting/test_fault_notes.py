"""Station equipment faults, phase 1b: notes and flags in the write services.

Notes sent with a claim, the note added after a vote (product spec 1.1a), "Remove my
note", undo, retract all and merge, and flags with their automatic hiding (spec 7.7
and 8.4, build notes 5.6). Times are naive Kuala Lumpur.
"""

import threading
import uuid
from typing import Any
from unittest import mock

from django.contrib.gis.geos import Point
from django.test import TransactionTestCase

from common.enums import FeatureFlagType
from common.models import FeatureFlag, User
from operation.enums import AssetStatus, AssetType
from operation.models import Asset, Station
from reporting.enums import FlagReason, IssueState, ReportType
from reporting.models import Issue, Report, ReportFlag, Vote
from reporting.services import board, faults
from reporting.services.faults import FaultInputError, FaultResult, NewUnit, Writer
from reporting.test_asset_faults import refused
from reporting.test_fault_concurrency import ESTABLISHED, T0, race
from reporting.test_fault_services import (
    ERR,
    OPEN,
    OUT,
    FaultTestCase,
    at,
    make_unit,
    make_user,
    set_flag,
)

NOTE = "The doors will not close."


def set_notes(enabled: bool) -> None:
    FeatureFlag.objects.update_or_create(
        name=FeatureFlagType.ASSET_NOTES, defaults={"enabled": enabled}
    )


def report_of(result: FaultResult) -> Report:
    return Report.all_objects.get(pk=result.entry_id.removeprefix("r:"))


def note_row(entry_id: str) -> Report:
    """The row holding the note of the claim `entry_id`."""
    kind, pk = faults.parse_entry_id(entry_id)
    if kind == "r":
        claim = Report.all_objects.get(pk=pk)
        if claim.description:
            return claim
        return Report.all_objects.get(note_for_report=claim, is_removed=False)
    return Report.all_objects.get(note_for_vote_id=int(pk), is_removed=False)


class NoteTestCase(FaultTestCase):
    def setUp(self):
        super().setUp()
        set_notes(True)

    def add_note(
        self,
        user: User,
        entry_id: str,
        hours: float,
        note: str = NOTE,
        key: uuid.UUID | None = None,
    ) -> FaultResult:
        return faults.add_note(
            Writer.user(user.pk),
            entry_id,
            note,
            client_key=key or uuid.uuid4(),
            now=at(hours),
        )

    def remove_note(self, user: User, entry_id: str, hours: float) -> FaultResult:
        return faults.remove_note(Writer.user(user.pk), entry_id, now=at(hours))

    def flag(
        self,
        user: User,
        entry_id: str,
        hours: float,
        reason: FlagReason = FlagReason.ABUSE,
    ) -> FaultResult:
        return faults.flag_note(Writer.user(user.pk), entry_id, reason, now=at(hours))

    def retract(self, user: User, entry_id: str, hours: float) -> FaultResult:
        return faults.retract(Writer.user(user.pk), entry_id, now=at(hours))

    def noted(self, user: User, hours: float = 0, **kw: Any) -> str:
        """A "broken" with a note; its entry ID."""
        result = self.broken(user, hours, note=NOTE, **kw)
        self.assertIsNone(result.error)
        return result.entry_id

    def block(self, user: User) -> None:
        User.objects.filter(pk=user.pk).update(is_blocked=True)

    def hidden(self, entry_id: str) -> bool:
        return note_row(entry_id).note_hidden_at is not None

    def mark(self, asset: Asset) -> None:
        asset.status = AssetStatus.UNDER_MAINTENANCE
        asset.status_changed_at = at(-1)
        asset.save(update_fields=["status", "status_changed_at"])


class NotesSwitchTests(NoteTestCase):
    def test_off_without_the_flag_row(self):
        FeatureFlag.objects.filter(name=FeatureFlagType.ASSET_NOTES).delete()
        self.assertFalse(faults.notes_enabled())
        self.assert_refused_everywhere()

    def test_off_when_switched_off(self):
        set_notes(False)
        self.assertFalse(faults.notes_enabled())
        self.assert_refused_everywhere()

    def assert_refused_everywhere(self) -> None:
        marked = make_unit(self.station, short_description="Lift B")
        self.mark(marked)
        new = NewUnit(station_id=self.station.pk, kind=AssetType.LIFT, entrance="A")
        for result in (
            self.broken(self.a, note=NOTE),
            self.broken(self.mod, note=NOTE),
            self.works(self.a, asset=marked, note=NOTE),
            faults.report_problem(
                Writer.user(self.a.pk),
                new_unit=new,
                note=NOTE,
                client_key=uuid.uuid4(),
                now=at(0),
            ),
        ):
            self.assertEqual(result.error, ERR.NOTE_REJECTED)
        self.assertFalse(Report.all_objects.exists())
        self.assertFalse(Issue.objects.exists())
        self.assertEqual(Asset.objects.count(), 3)  # no unit was added

    def test_a_replay_answers_after_notes_are_switched_off(self):
        key = uuid.uuid4()
        first = self.broken(self.a, note=NOTE, key=key)
        set_notes(False)
        again = self.broken(self.a, hours=0.1, note=NOTE, key=key)
        self.assertEqual((again.error, again.entry_id), (None, first.entry_id))


class NoteWithAClaimTests(NoteTestCase):
    def test_a_note_makes_the_claim_a_report_that_counts_the_same(self):
        self.broken(self.a)
        result = self.broken(self.b, 1, note=f"  {NOTE}\r\n")
        row = report_of(result)
        self.assertEqual(
            (row.type, row.description),
            (ReportType.FUNCTIONAL_BREAKDOWN, NOTE),
        )
        self.assertFalse(Vote.all_objects.exists())
        issue = self.issue()
        self.assertEqual((issue.state, issue.rider_count), (IssueState.CONFIRMED, 2))

    def test_opening_works_new_unit_and_team_claims_keep_their_notes(self):
        marked = make_unit(self.station, short_description="Lift B")
        self.mark(marked)
        opened = self.broken(self.a, note=NOTE)
        works = self.works(
            self.b, 1, issue_id=opened.issue_id, note="Used it just now."
        )
        claim = self.works(self.c, 1, asset=marked, note="Staff are using it.")
        added = faults.report_problem(
            Writer.user(self.e.pk),
            new_unit=NewUnit(
                station_id=self.station.pk,
                kind=AssetType.LIFT,
                entrance="B",
                is_different_unit=True,
            ),
            note="Near the ticket machines.",
            client_key=uuid.uuid4(),
            now=at(1),
        )
        self.assertEqual(claim.outcome, OUT.SENT_TO_MODERATORS)
        self.assertEqual(
            [report_of(r).description for r in (opened, works, claim, added)],
            [
                NOTE,
                "Used it just now.",
                "Staff are using it.",
                "Near the ticket machines.",
            ],
        )

    def test_a_works_note_without_the_issue_never_lands_on_an_open_one(self):
        # The rider's screen showed a team mark with nothing open, where only
        # moderators read the note; someone reported the unit broken since.
        self.mark(self.lift)
        issue_id = self.broken(self.a).issue_id
        result = self.works(self.b, 1, note="Staff are using it.")
        self.assertEqual((result.error, result.issue_id), (ERR.CHANGED, issue_id))
        self.assertEqual(Report.all_objects.count(), 1)
        self.assertFalse(Vote.all_objects.exists())
        # A screen that shows the issue names it, and its note box says public.
        sent = self.works(self.b, 1, issue_id=issue_id, note="Staff are using it.")
        self.assertIsNone(sent.error)

    def test_a_refused_note_writes_nothing(self):
        for note in ("see example.com", "call 012-345 6789", "x" * 281):
            result = self.broken(self.a, note=note)
            self.assertEqual(result.error, ERR.NOTE_REJECTED, note)
        self.assertFalse(Report.all_objects.exists())

    def test_a_blank_note_is_no_note(self):
        self.broken(self.a)
        result = self.broken(self.b, 1, note="  \n ")
        self.assertTrue(result.entry_id.startswith("v:"))

    def test_a_repeat_with_a_note_writes_nothing(self):
        self.broken(self.a)
        result = self.broken(self.a, 1, note=NOTE)
        self.assertEqual(result.outcome, OUT.ALREADY_SENT)
        self.assertEqual(Report.all_objects.count(), 1)


class NoteAfterAVoteTests(NoteTestCase):
    def test_a_voter_adds_one_note_to_their_claim(self):
        self.broken(self.a)
        vote = self.broken(self.b, 1)
        result = self.add_note(self.b, vote.entry_id, 1.1)
        self.assertEqual((result.error, result.outcome), (None, OUT.RECORDED))
        self.assertEqual(result.issue_id, self.issue().pk)
        row = report_of(result)
        self.assertEqual(
            (row.type, row.description, row.reporter_id, row.issue_id),
            (ReportType.NOTE, NOTE, self.b.pk, self.issue().pk),
        )
        self.assertEqual(f"v:{row.note_for_vote_id}", vote.entry_id)
        self.assertIsNone(row.note_for_report_id)
        self.assertEqual(row.occurred_at, at(1.1))

    def test_the_issue_reads_it_nowhere(self):
        self.broken(self.a)
        vote = self.broken(self.b, 1)
        before = list(Issue.objects.values())
        log = board.load_entries([self.issue().pk])
        self.add_note(self.b, vote.entry_id, 1.1)
        self.assertEqual(list(Issue.objects.values()), before)
        self.assertEqual(board.load_entries([self.issue().pk]), log)

    def test_once_per_claim_also_after_removal(self):
        self.broken(self.a)
        vote = self.broken(self.b, 1)
        first = self.add_note(self.b, vote.entry_id, 1.1)
        again = self.add_note(self.b, vote.entry_id, 1.2, note="More.")
        self.assertEqual((again.error, again.outcome), (None, OUT.ALREADY_SENT))
        self.assertIsNone(again.entry_id)
        self.remove_note(self.b, vote.entry_id, 1.3)
        removed = self.add_note(self.b, vote.entry_id, 1.4, note="More.")
        self.assertEqual(removed.outcome, OUT.ALREADY_SENT)
        self.assertEqual(Report.all_objects.filter(type=ReportType.NOTE).count(), 1)
        self.assertTrue(first.entry_id)

    def test_an_undone_note_can_be_sent_again(self):
        self.broken(self.a)
        vote = self.broken(self.b, 1)
        first = self.add_note(self.b, vote.entry_id, 1.1)
        self.assertIsNone(self.retract(self.b, first.entry_id, 1.15).error)
        second = self.add_note(self.b, vote.entry_id, 1.2, note="Fixed the typo.")
        self.assertEqual(second.outcome, OUT.RECORDED)

    def test_a_claim_with_its_own_note_takes_no_other(self):
        entry = self.noted(self.a)
        result = self.add_note(self.a, entry, 0.1)
        self.assertEqual(result.outcome, OUT.ALREADY_SENT)
        self.assertEqual(Report.all_objects.count(), 1)

    def test_a_report_claim_can_take_one(self):
        opened = self.broken(self.a)
        result = self.add_note(self.a, opened.entry_id, 0.1)
        self.assertEqual(result.outcome, OUT.RECORDED)
        self.assertEqual(f"r:{report_of(result).note_for_report_id}", opened.entry_id)

    def test_only_while_a_new_claim_would_be_ignored(self):
        opened = self.broken(self.a)
        # after someone says it works, a new "broken" from a counts again
        works = self.works(self.b, 1)
        self.assertEqual(self.add_note(self.a, opened.entry_id, 1.1).error, ERR.CHANGED)
        # b's "works" counts once: they may note it, even days later
        self.assertIsNone(self.add_note(self.b, works.entry_id, 40).error)

    def test_not_after_twelve_hours(self):
        opened = self.broken(self.a)
        self.assertEqual(self.add_note(self.a, opened.entry_id, 13).error, ERR.CHANGED)

    def test_only_the_viewers_latest_claim(self):
        opened = self.broken(self.a)
        self.works(self.b, 1)
        newer = self.broken(self.a, 2)
        self.assertEqual(self.add_note(self.a, opened.entry_id, 2.1).error, ERR.CHANGED)
        self.assertEqual(self.add_note(self.b, newer.entry_id, 2.1).error, ERR.CHANGED)
        self.assertIsNone(self.add_note(self.a, newer.entry_id, 2.1).error)
        self.assertEqual(
            self.add_note(self.a, f"r:{uuid.uuid4()}", 2.2).error, ERR.CHANGED
        )

    def test_a_new_accounts_uncounted_works_can_be_noted(self):
        self.broken(self.a)
        result = self.works(self.n1, 1)
        self.assertEqual(result.outcome, OUT.RECORDED_NOT_COUNTED)
        self.assertIsNone(self.add_note(self.n1, result.entry_id, 1.1).error)

    def test_on_a_closed_issue_only_the_closing_claim_takes_one(self):
        opening = self.broken(self.a)
        closing = self.works(self.a, 1)
        self.assertEqual(self.issue().state, IssueState.RESOLVED)
        self.assertEqual(
            self.add_note(self.a, opening.entry_id, 1.1).error, ERR.CHANGED
        )
        self.assertIsNone(self.add_note(self.a, closing.entry_id, 1.1).error)
        self.assertEqual(self.issue().state, IssueState.RESOLVED)

    def test_a_due_close_is_applied_first(self):
        self.broken(self.a)
        works = self.works(self.b, 1)
        result = self.add_note(self.b, works.entry_id, 80)
        self.assertEqual(result.error, ERR.CHANGED)
        self.assertEqual(self.issue().state, IssueState.RESOLVED)

    def test_moderators_have_nothing_to_add_to(self):
        entry = self.broken(self.mod).entry_id
        self.assertEqual(self.add_note(self.mod, entry, 0.1).error, ERR.CHANGED)

    def test_needs_both_switches_and_an_account_that_is_not_blocked(self):
        entry = self.broken(self.a).entry_id
        set_flag(False)
        self.assertEqual(self.add_note(self.a, entry, 0.1).error, ERR.DISABLED)
        set_flag(True)
        set_notes(False)
        self.assertEqual(self.add_note(self.a, entry, 0.1).error, ERR.NOTE_REJECTED)
        set_notes(True)
        bad = self.add_note(self.a, entry, 0.1, note="ask @ali")
        self.assertEqual(bad.error, ERR.NOTE_REJECTED)
        self.block(self.a)
        self.assertEqual(self.add_note(self.a, entry, 0.1).error, ERR.BLOCKED)
        self.assertEqual(Report.all_objects.count(), 1)

    def test_an_empty_note_is_malformed(self):
        entry = self.broken(self.a).entry_id
        with self.assertRaises(FaultInputError):
            self.add_note(self.a, entry, 0.1, note="   ")

    def test_the_daily_limit_counts_notes(self):
        entry = self.broken(self.a).entry_id
        with mock.patch("reporting.services.lifecycle.ENTRIES_PER_DAY", 1):
            result = self.add_note(self.a, entry, 0.1)
        self.assertEqual(result.error, ERR.LIMIT_REACHED)

    def test_a_retried_send_is_written_once(self):
        entry = self.broken(self.a).entry_id
        key = uuid.uuid4()
        first = self.add_note(self.a, entry, 0.1, key=key)
        again = self.add_note(self.a, entry, 0.2, key=key)
        self.assertEqual(
            (again.outcome, again.entry_id, again.issue_id, again.error),
            (first.outcome, first.entry_id, first.issue_id, None),
        )
        self.assertEqual(Report.all_objects.filter(type=ReportType.NOTE).count(), 1)

    def test_a_team_claim_takes_a_note_for_the_moderators(self):
        self.mark(self.lift)
        claim = self.works(self.a)
        result = self.add_note(self.a, claim.entry_id, 0.1)
        self.assertEqual(
            (result.error, result.outcome, result.issue_id),
            (None, OUT.SENT_TO_MODERATORS, None),
        )
        row = report_of(result)
        self.assertEqual((row.type, row.issue_id), (ReportType.NOTE, None))
        again = self.add_note(self.a, claim.entry_id, 0.2)
        self.assertEqual(again.outcome, OUT.ALREADY_SENT)

    def test_a_settled_or_stale_team_claim_takes_none(self):
        self.mark(self.lift)
        first = self.works(self.a)
        faults.settle_team_claim(first.entry_id, now=at(0.1))
        self.assertEqual(self.add_note(self.a, first.entry_id, 0.2).error, ERR.CHANGED)
        second = self.works(self.b)
        Asset.objects.filter(pk=self.lift.pk).update(status=AssetStatus.IN_OPERATION)
        self.assertEqual(self.add_note(self.b, second.entry_id, 0.2).error, ERR.CHANGED)

    def test_a_note_on_a_hidden_unit_is_unit_gone(self):
        entry = self.broken(self.a).entry_id
        Asset.objects.filter(pk=self.lift.pk).update(is_hidden=True)
        self.assertEqual(self.add_note(self.a, entry, 0.1).error, ERR.UNIT_GONE)


class NoteRetractionTests(NoteTestCase):
    def live_notes(self) -> int:
        return Report.available_objects.filter(type=ReportType.NOTE).count()

    def test_undoing_a_vote_undoes_its_note(self):
        self.broken(self.a)
        vote = self.broken(self.b, 1)
        self.add_note(self.b, vote.entry_id, 1.05)
        self.assertIsNone(self.retract(self.b, vote.entry_id, 1.1).error)
        self.assertEqual(self.live_notes(), 0)
        self.assertEqual(self.issue().rider_count, 1)

    def test_undoing_a_report_claim_undoes_its_note(self):
        opened = self.broken(self.a)
        self.add_note(self.a, opened.entry_id, 0.05)
        self.assertIsNone(self.retract(self.a, opened.entry_id, 0.1).error)
        self.assertEqual(self.live_notes(), 0)

    def test_a_refused_undo_keeps_the_note(self):
        self.broken(self.a)
        works = self.works(self.b, 1)
        self.assertIsNone(self.add_note(self.b, works.entry_id, 1.02).error)
        self.works(self.c, 1.05)  # two riders: closed
        self.broken(self.e, 1.1)
        result = self.retract(self.b, works.entry_id, 1.15)
        self.assertEqual(result.error, ERR.UNDO_REFUSED)
        self.assertEqual(self.live_notes(), 1)

    def test_undoing_only_the_note_changes_nothing_else(self):
        self.broken(self.a)
        works = self.works(self.b, 1)
        note = self.add_note(self.b, works.entry_id, 1.05)
        before = list(Issue.objects.values())
        result = self.retract(self.b, note.entry_id, 1.1)
        self.assertEqual((result.error, result.outcome), (None, OUT.RECORDED))
        self.assertEqual(list(Issue.objects.values()), before)
        self.assertEqual(self.live_notes(), 0)
        self.assertFalse(Vote.all_objects.get().is_removed)

    def test_a_note_is_undone_for_fifteen_minutes(self):
        entry = self.broken(self.a).entry_id
        note = self.add_note(self.a, entry, 0.5)
        late = self.retract(self.a, note.entry_id, 0.8)
        self.assertEqual(late.error, ERR.UNDO_EXPIRED)
        self.assertEqual(self.retract(self.b, note.entry_id, 0.6).error, ERR.CHANGED)

    def test_retract_all_takes_the_accounts_notes(self):
        self.broken(self.a)
        vote = self.broken(self.b, 1)
        self.add_note(self.b, vote.entry_id, 1.05)
        faults.retract_all_by_user(self.b.pk, now=at(2))
        self.assertEqual(self.live_notes(), 0)

    def test_a_merge_moves_a_note_with_its_claim(self):
        source = make_unit(
            self.station, source="RIDER", is_verified=False, short_description="Lift X"
        )
        self.broken(self.a, asset=source)
        vote = self.broken(self.b, 1, asset=source)
        note = self.add_note(self.b, vote.entry_id, 1.05)
        self.broken(self.c, 1)
        faults.merge_units(source.pk, self.lift.pk, now=at(2))
        row = report_of(note)
        kept = Issue.objects.get(asset=self.lift, state__in=OPEN)
        self.assertEqual((row.asset_id, row.issue_id), (self.lift.pk, kept.pk))
        self.assertEqual(f"v:{row.note_for_vote_id}", vote.entry_id)
        self.assertEqual(
            Vote.all_objects.get(user=self.b).report.issue_id, row.issue_id
        )

    def test_the_database_holds_one_live_note_per_claim(self):
        entry = self.broken(self.a).entry_id
        note = report_of(self.add_note(self.a, entry, 0.1))
        with refused():
            Report.objects.create(
                type=ReportType.NOTE,
                asset_id=note.asset_id,
                issue_id=note.issue_id,
                reporter_id=self.a.pk,
                description="Again.",
                note_for_report_id=note.note_for_report_id,
            )
        with refused():
            Report.objects.create(
                type=ReportType.NOTE, reporter_id=self.a.pk, description="No claim."
            )


class RemoveMyNoteTests(NoteTestCase):
    def test_the_claim_still_counts(self):
        entry = self.noted(self.a)
        before = list(Issue.objects.values())
        result = self.remove_note(self.a, entry, 100)
        self.assertEqual((result.error, result.outcome), (None, OUT.RECORDED))
        row = note_row(entry)
        self.assertEqual((row.note_removed_at, row.is_removed), (at(100), False))
        self.assertEqual(list(Issue.objects.values()), before)
        again = self.remove_note(self.a, entry, 101)
        self.assertEqual(
            (again.error, note_row(entry).note_removed_at), (None, at(100))
        )

    def test_an_added_note_is_removed_by_the_claim_or_its_own_id(self):
        self.broken(self.a)
        first = self.broken(self.b, 1)
        added = self.add_note(self.b, first.entry_id, 1.1)
        self.assertIsNone(self.remove_note(self.b, added.entry_id, 1.2).error)
        self.assertEqual(report_of(added).note_removed_at, at(1.2))
        second = self.broken(self.c, 2)
        noted = self.add_note(self.c, second.entry_id, 2.1)
        self.assertIsNone(self.remove_note(self.c, second.entry_id, 2.2).error)
        self.assertEqual(report_of(noted).note_removed_at, at(2.2))

    def test_allowed_while_paused_blocked_and_with_notes_off(self):
        entry = self.noted(self.a)
        set_flag(False)
        set_notes(False)
        self.block(self.a)
        self.assertIsNone(self.remove_note(self.a, entry, 1).error)
        self.assertIsNotNone(note_row(entry).note_removed_at)

    def test_only_the_writer_and_only_a_note(self):
        entry = self.noted(self.a)
        vote = self.broken(self.b, 1)
        for user, target in (
            (self.b, entry),
            (self.mod, entry),
            (self.b, vote.entry_id),  # no note on it
            (self.a, f"r:{uuid.uuid4()}"),
        ):
            self.assertEqual(self.remove_note(user, target, 2).error, ERR.CHANGED)
        self.assertIsNone(note_row(entry).note_removed_at)
        with self.assertRaises(FaultInputError):
            self.remove_note(self.a, "nonsense", 2)

    def test_allowed_on_a_dismissed_issue_and_a_hidden_unit(self):
        entry = self.noted(self.a)
        faults.moderate_issue(
            Writer.user(self.mod.pk),
            self.issue().pk,
            dismiss="INVALID",
            seen_last_broken_at=self.issue().last_broken_at,
            now=at(0.5),
        )
        Asset.objects.filter(pk=self.lift.pk).update(is_hidden=True)
        self.assertIsNone(self.remove_note(self.a, entry, 1).error)


class FlagTests(NoteTestCase):
    def test_one_personal_info_flag_hides_at_once(self):
        entry = self.noted(self.a)
        result = self.flag(self.b, entry, 1, FlagReason.PERSONAL_INFO)
        self.assertEqual((result.error, result.outcome), (None, OUT.RECORDED))
        self.assertEqual(result.entry_id, entry)
        row = note_row(entry)
        self.assertEqual((row.note_hidden_at, row.note_hidden_by_id), (at(1), None))
        flag = ReportFlag.objects.get()
        self.assertEqual(
            (flag.report_id, flag.user_id, flag.reason, flag.created),
            (row.pk, self.b.pk, FlagReason.PERSONAL_INFO, at(1)),
        )

    def test_two_accounts_hide(self):
        entry = self.noted(self.a)
        self.flag(self.b, entry, 1, FlagReason.SPAM)
        self.assertFalse(self.hidden(entry))
        self.flag(self.c, entry, 2, FlagReason.WRONG)
        self.assertTrue(self.hidden(entry))

    def test_a_flag_is_never_a_vote(self):
        entry = self.noted(self.a)
        before = (list(Issue.objects.values()), board.load_entries([self.issue().pk]))
        self.flag(self.b, entry, 1)
        self.flag(self.c, entry, 1)
        self.assertEqual(
            (list(Issue.objects.values()), board.load_entries([self.issue().pk])),
            before,
        )
        self.assertFalse(Vote.all_objects.exists())

    def test_after_a_keep_later_flags_never_hide(self):
        entry = self.noted(self.a)
        faults.moderate_entry(
            Writer.user(self.mod.pk), entry, hide_note=False, now=at(1)
        )
        self.flag(self.b, entry, 2, FlagReason.PERSONAL_INFO)
        self.flag(self.c, entry, 3)
        self.assertFalse(self.hidden(entry))
        self.assertEqual(ReportFlag.objects.count(), 2)

    def test_once_per_account(self):
        entry = self.noted(self.a)
        self.flag(self.b, entry, 1)
        again = self.flag(self.b, entry, 2, FlagReason.SPAM)
        self.assertEqual((again.error, again.outcome), (None, OUT.ALREADY_SENT))
        self.assertEqual(ReportFlag.objects.count(), 1)
        self.assertFalse(self.hidden(entry))

    def test_a_retry_of_the_flag_that_hid_it_is_not_a_change(self):
        entry = self.noted(self.a)
        self.flag(self.b, entry, 1, FlagReason.PERSONAL_INFO)
        again = self.flag(self.b, entry, 1.1, FlagReason.PERSONAL_INFO)
        self.assertEqual((again.error, again.outcome), (None, OUT.ALREADY_SENT))

    def test_who_may_not_flag(self):
        entry = self.noted(self.a)
        self.assertEqual(self.flag(self.n1, entry, 1).error, ERR.ACCOUNT_TOO_NEW)
        self.assertEqual(self.flag(self.a, entry, 1).error, ERR.CHANGED)
        self.block(self.b)
        self.assertEqual(self.flag(self.b, entry, 1).error, ERR.BLOCKED)
        self.assertFalse(ReportFlag.objects.exists())

    def test_flagging_works_while_reporting_is_paused(self):
        entry = self.noted(self.a)
        set_flag(False)
        self.assertIsNone(self.flag(self.b, entry, 1).error)

    def test_only_a_note_the_flagger_can_see(self):
        entry = self.noted(self.a)
        vote = self.broken(self.b, 1)
        self.assertEqual(self.flag(self.c, vote.entry_id, 2).error, ERR.CHANGED)
        set_notes(False)
        self.assertEqual(self.flag(self.c, entry, 2).error, ERR.CHANGED)
        set_notes(True)
        self.flag(self.b, entry, 2, FlagReason.PERSONAL_INFO)  # hides it
        self.assertEqual(self.flag(self.c, entry, 3).error, ERR.CHANGED)
        faults.moderate_entry(
            Writer.user(self.mod.pk), entry, hide_note=False, now=at(3)
        )
        self.remove_note(self.a, entry, 4)
        self.assertEqual(self.flag(self.c, entry, 5).error, ERR.CHANGED)

    def test_a_works_note_on_an_open_step_free_issue_cannot_be_flagged(self):
        self.broken(self.a)
        self.broken(self.b)
        works = self.works(self.c, 1, issue_id=self.issue().pk, note="Fine now.")
        self.assertEqual(self.flag(self.e, works.entry_id, 2).error, ERR.CHANGED)
        self.works(self.e, 3)  # two riders: closed
        self.assertIsNone(self.flag(self.e, works.entry_id, 4).error)

    def test_an_escalator_works_note_can_be_flagged_while_open(self):
        self.broken(self.a, asset=self.escalator, problem="STOPPED")
        self.broken(self.b, asset=self.escalator)
        works = self.works(
            self.c,
            1,
            asset=self.escalator,
            issue_id=self.issue(self.escalator).pk,
            note="Running now.",
        )
        self.assertIsNone(self.flag(self.e, works.entry_id, 2).error)

    def test_not_on_a_team_claim_note_a_retracted_claim_or_a_dismissed_issue(self):
        marked = make_unit(self.station, short_description="Lift B")
        self.mark(marked)
        claim = self.works(self.a, asset=marked, note=NOTE)
        self.assertEqual(self.flag(self.b, claim.entry_id, 1).error, ERR.CHANGED)
        entry = self.noted(self.c)
        self.retract(self.c, entry, 0.1)
        self.assertEqual(self.flag(self.b, entry, 1).error, ERR.CHANGED)
        other = self.noted(self.e, 2)
        issue = self.issue()
        faults.moderate_issue(
            Writer.user(self.mod.pk),
            issue.pk,
            dismiss="INVALID",
            seen_last_broken_at=issue.last_broken_at,
            now=at(2.5),
        )
        self.assertEqual(self.flag(self.b, other, 3).error, ERR.CHANGED)

    def test_a_note_added_after_a_vote_is_flagged_by_either_id(self):
        self.broken(self.a)
        vote = self.broken(self.b, 1)
        added = self.add_note(self.b, vote.entry_id, 1.1)
        self.assertIsNone(self.flag(self.c, vote.entry_id, 2).error)
        self.assertIsNone(self.flag(self.e, added.entry_id, 2).error)
        self.assertTrue(self.hidden(vote.entry_id))
        self.assertEqual(ReportFlag.objects.filter(report=report_of(added)).count(), 2)

    def test_ten_flags_a_day_for_riders(self):
        entries = [
            self.noted(
                make_user(f"w{i}"),
                asset=make_unit(self.station, short_description=f"Lift {i}"),
            )
            for i in range(11)
        ]
        for entry in entries[:10]:
            self.assertIsNone(self.flag(self.b, entry, 1).error)
        self.assertEqual(self.flag(self.b, entries[10], 1).error, ERR.LIMIT_REACHED)
        self.assertIsNone(self.flag(self.mod, entries[10], 1).error)
        # the day rolls on
        self.assertIsNone(self.flag(self.b, entries[10], 25.5).error)

    def test_one_flag_per_account_in_the_database(self):
        entry = self.noted(self.a)
        self.flag(self.b, entry, 1)
        with refused():
            ReportFlag.objects.create(
                report=note_row(entry), user_id=self.b.pk, reason=FlagReason.SPAM
            )
        with refused():
            ReportFlag.objects.create(report=note_row(entry), reason=FlagReason.SPAM)

    def test_two_accounts_after_one_was_deleted(self):
        entry = self.noted(self.a)
        self.flag(self.b, entry, 1)
        User.objects.get(pk=self.b.pk).delete()
        flag = ReportFlag.objects.get()
        self.assertIsNone(flag.user_id)
        self.assertIsNotNone(flag.unlinked_key)
        self.assertFalse(self.hidden(entry))
        self.flag(self.c, entry, 2)
        self.assertTrue(self.hidden(entry))

    def test_a_blocked_accounts_flags_stay(self):
        entry = self.noted(self.a)
        self.flag(self.b, entry, 1, FlagReason.PERSONAL_INFO)
        faults.retract_all_by_user(self.b.pk, now=at(2))
        self.assertEqual(ReportFlag.objects.count(), 1)
        self.assertTrue(self.hidden(entry))


class ConcurrentFlagTests(TransactionTestCase):
    # keep the migrations' rows (flags, clearances) for the tests that follow
    serialized_rollback = True

    def test_two_flags_at_once_still_hide_the_note(self):
        FeatureFlag.objects.update_or_create(
            name=FeatureFlagType.ASSET_FAULTS, defaults={"enabled": True}
        )
        set_notes(True)
        station = Station.objects.create(
            display_name="Kelana Jaya", location=Point(101.6, 3.1)
        )
        lift = Asset.objects.create(
            station=station,
            asset_type=AssetType.LIFT,
            status=AssetStatus.IN_OPERATION,
        )
        users = [User.objects.create(firebase_id=f"flag-race-{n}") for n in "abc"]
        User.objects.filter(pk__in=[u.pk for u in users]).update(created=ESTABLISHED)
        writer, b, c = users
        # the first flag waits here, uncommitted, for the second to be made too; the
        # unit's lock keeps the second out, so the wait gives up and both then count
        both = threading.Barrier(2)
        create = ReportFlag.objects.create

        def create_then_wait(**kw: Any) -> ReportFlag:
            flag = create(**kw)
            try:
                both.wait(timeout=1)
            except threading.BrokenBarrierError:
                pass
            return flag

        with mock.patch("reporting.services.alerts.queue_alert"):
            entry = faults.report_problem(
                Writer.user(writer.pk),
                asset_id=lift.pk,
                client_key=uuid.uuid4(),
                note=NOTE,
                now=T0,
            ).entry_id
            with mock.patch.object(ReportFlag.objects, "create", create_then_wait):
                race(
                    *(
                        lambda user=user: faults.flag_note(
                            Writer.user(user.pk), entry, FlagReason.SPAM, now=T0
                        )
                        for user in (b, c)
                    )
                )
        self.assertEqual(ReportFlag.objects.count(), 2)
        self.assertIsNotNone(note_row(entry).note_hidden_at)
