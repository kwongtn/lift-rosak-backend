"""Station equipment faults, phase 1b: notes and flags in Django admin, and the
account deletion pages' choice about notes (`common/templates/admin/common/user/`).

Everything is driven through the real admin views.
"""

import uuid

from django.contrib.admin.models import LogEntry
from django.contrib.auth import get_user_model
from django.urls import reverse

from common.enums import FeatureFlagType
from common.models import FeatureFlag, User
from reporting.enums import FlagReason, ReportType
from reporting.models import Report, ReportFlag, Vote
from reporting.services import faults
from reporting.services.board import vote_entry_id
from reporting.services.faults import Writer
from reporting.test_fault_admin import (
    MODERATOR_PERMISSIONS,
    VIEW_ONLY,
    AdminActionTestCase,
    action_names,
    messages,
    rider,
    staff,
)

NOTE_PERMISSIONS = (*MODERATOR_PERMISSIONS, "reporting.view_reportflag")
KEEP = "keep_equipment_notes"
KEEP_LABEL = "equipment notes showing, linked to no account"


class NoteAdminTestCase(AdminActionTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        FeatureFlag.objects.update_or_create(
            name=FeatureFlagType.ASSET_NOTES, defaults={"enabled": True}
        )
        cls.moderator = staff("note-moderator", NOTE_PERMISSIONS)
        cls.superuser = get_user_model().objects.create_superuser("root", password="pw")

    def note(self, user: User, text: str, hours: float = 0) -> Report:
        """A "broken" claim with a note, and the row holding it."""
        result = faults.report_problem(
            Writer.user(user.pk),
            asset_id=self.lift.pk,
            client_key=uuid.uuid4(),
            note=text,
            now=self.at(hours),
        )
        self.assertIsNone(result.error)
        return Report.objects.get(description=text)

    def flag(self, user: User, row: Report, reason: FlagReason = FlagReason.SPAM):
        result = faults.flag_note(
            Writer.user(user.pk), f"r:{row.pk}", reason, now=self.at(1)
        )
        self.assertIsNone(result.error)

    def row(self, row: Report) -> Report:
        return Report.all_objects.get(pk=row.pk)


class ReportAdminNoteTests(NoteAdminTestCase):
    def test_the_list_shows_each_note_and_its_state(self):
        self.note(self.a, "Door stuck open.")
        hidden = self.note(self.b, "Call the guard.", 1)
        faults.moderate_entry(Writer.admin(), f"r:{hidden.pk}", hide_note=True)
        page = self.client.get(reverse("admin:reporting_report_changelist"))
        self.assertContains(page, "Door stuck open.")
        self.assertContains(page, "Hidden: Call the guard.")

    def test_hide_then_keep_restores_it(self):
        row = self.note(self.a, "Door stuck open.")
        done = self.act("reporting_report", "hide_note", [row.pk])
        self.assertEqual(messages(done), ["Hid 1 note."])
        self.assertIsNotNone(self.row(row).note_hidden_at)
        done = self.act("reporting_report", "keep_note", [row.pk])
        self.assertEqual(messages(done), ["Kept 1 note showing."])
        row = self.row(row)
        self.assertIsNone(row.note_hidden_at)
        self.assertIsNotNone(row.reviewed_at)
        self.assertEqual(LogEntry.objects.count(), 2)

    def test_a_note_added_after_a_vote_is_hidden_from_its_own_row(self):
        self.note(self.a, "Door stuck open.")
        self.broken(self.b, 1)  # a confirmation: a vote
        vote = Vote.objects.get()
        faults.add_note(
            Writer.user(self.b.pk),
            vote_entry_id(vote.pk),
            "Still stuck.",
            client_key=uuid.uuid4(),
            now=self.at(1.1),
        )
        added = Report.objects.get(type=ReportType.NOTE)
        done = self.act("reporting_report", "hide_note", [added.pk])
        self.assertEqual(messages(done), ["Hid 1 note."])
        self.assertIsNotNone(self.row(added).note_hidden_at)

    def test_rows_without_a_note_are_left_with_a_warning(self):
        self.broken(self.a)
        done = self.act("reporting_report", "hide_note", [Report.objects.get().pk])
        self.assertEqual(
            messages(done),
            ["Hid 0 notes.", "1 selected report has no note to act on."],
        )
        self.assertEqual(LogEntry.objects.count(), 0)

    def test_view_only_staff_get_no_note_actions(self):
        row = self.note(self.a, "Door stuck open.")
        self.client.force_login(staff("note-viewer", VIEW_ONLY))
        url = reverse("admin:reporting_report_changelist")
        self.assertFalse(
            {"hide_note", "keep_note"} & action_names(self.client.get(url))
        )
        self.act("reporting_report", "hide_note", [row.pk])
        self.assertIsNone(self.row(row).note_hidden_at)

    def test_flags_are_listed_read_only_on_the_report(self):
        row = self.note(self.a, "Door stuck open.")
        self.flag(self.b, row, FlagReason.ABUSE)
        self.flag(self.c, row, FlagReason.SPAM)
        self.c.delete()  # its flag stays, linked to no account
        page = self.client.get(reverse("admin:reporting_report_change", args=[row.pk]))
        self.assertContains(page, FlagReason.ABUSE.label)
        self.assertContains(page, FlagReason.SPAM.label)
        self.assertContains(page, reverse("admin:common_user_change", args=[self.b.pk]))
        self.assertContains(page, "Deleted account")
        self.assertNotContains(page, 'name="flags-0-reason"')
        self.assertNotContains(page, 'name="flags-0-DELETE"')

    def test_the_filter_lists_notes_with_flags_not_yet_reviewed(self):
        flagged = self.note(self.a, "Door stuck open.")
        self.note(self.b, "Nothing wrong with this.", 1)
        self.flag(self.c, flagged)
        url = reverse("admin:reporting_report_changelist")
        page = self.client.get(url, {"to_review": "flagged_notes"})
        self.assertEqual([r.pk for r in page.context["cl"].result_list], [flagged.pk])
        self.act("reporting_report", "keep_note", [flagged.pk])
        page = self.client.get(url, {"to_review": "flagged_notes"})
        self.assertEqual(list(page.context["cl"].result_list), [])

    def test_retract_all_and_block_leaves_flags_and_hidden_notes(self):
        row = self.note(self.a, "Door stuck open.")
        self.flag(self.b, row, FlagReason.PERSONAL_INFO)  # hides at once
        for account in (self.a, self.b):
            preview = faults.retract_all_by_user(account.pk, dry_run=True)
            faults.retract_all_by_user(account.pk, expected=preview.digest())
        self.assertEqual(ReportFlag.objects.count(), 1)
        self.assertIsNotNone(self.row(row).note_hidden_at)


class AccountDeletionNoteTests(NoteAdminTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.superuser)
        self.writer, self.other = rider("writer"), rider("other")
        self.first = self.note(self.writer, "Door stuck open.")
        self.second = self.note(self.other, "Button dead.", 1)

    def assert_note(self, row: Report, *, hidden: bool):
        row = self.row(row)
        self.assertIsNone(row.reporter_id)
        self.assertIsNotNone(row.unlinked_key)
        self.assertEqual(row.note_hidden_at is not None, hidden)

    def test_the_delete_page_offers_to_keep_notes_off_by_default(self):
        url = reverse("admin:common_user_delete", args=[self.writer.pk])
        page = self.client.get(url)
        self.assertContains(page, f'name="{KEEP}" value="1"')
        self.assertContains(page, KEEP_LABEL)
        self.assertNotContains(page, f'name="{KEEP}" value="1" checked')

    def test_deleting_one_account_hides_its_notes_by_default(self):
        url = reverse("admin:common_user_delete", args=[self.writer.pk])
        self.client.post(url, {"post": "yes"})
        self.assertFalse(User.objects.filter(pk=self.writer.pk).exists())
        self.assert_note(self.first, hidden=True)
        self.assertIsNone(self.row(self.second).note_hidden_at)  # another account's

    def test_deleting_one_account_can_keep_its_notes_showing(self):
        url = reverse("admin:common_user_delete", args=[self.writer.pk])
        self.client.post(url, {"post": "yes", KEEP: "1"})
        self.assertFalse(User.objects.filter(pk=self.writer.pk).exists())
        self.assert_note(self.first, hidden=False)

    def test_delete_selected_offers_and_obeys_the_choice(self):
        both = [self.writer.pk, self.other.pk]
        page = self.act("common_user", "delete_selected", both)
        self.assertContains(page, f'name="{KEEP}" value="1"')
        self.assertContains(page, KEEP_LABEL)
        self.assertNotContains(page, f'name="{KEEP}" value="1" checked')
        self.act("common_user", "delete_selected", both, post="yes", **{KEEP: "1"})
        self.assertFalse(User.objects.filter(pk__in=both).exists())
        self.assert_note(self.first, hidden=False)
        self.assert_note(self.second, hidden=False)

    def test_delete_selected_hides_by_default(self):
        self.act("common_user", "delete_selected", [self.writer.pk], post="yes")
        self.assert_note(self.first, hidden=True)

    def test_a_kept_choice_does_not_outlive_its_delete(self):
        url = reverse("admin:common_user_delete", args=[self.writer.pk])
        self.client.post(url, {"post": "yes", KEEP: "1"})
        self.other.delete()
        self.assert_note(self.second, hidden=True)

    def test_other_deletes_hide_the_notes(self):
        self.writer.delete()
        User.objects.filter(pk=self.other.pk).delete()
        self.assert_note(self.first, hidden=True)
        self.assert_note(self.second, hidden=True)

    def test_an_admin_can_restore_a_hidden_note_of_a_deleted_account(self):
        self.writer.delete()
        self.act("reporting_report", "keep_note", [self.first.pk])
        self.assert_note(self.first, hidden=False)

    def test_a_removed_note_stays_removed_when_its_account_is_kept(self):
        faults.remove_note(
            Writer.user(self.writer.pk), f"r:{self.first.pk}", now=self.at(1)
        )
        url = reverse("admin:common_user_delete", args=[self.writer.pk])
        self.client.post(url, {"post": "yes", KEEP: "1"})
        self.assertIsNotNone(self.row(self.first).note_removed_at)
