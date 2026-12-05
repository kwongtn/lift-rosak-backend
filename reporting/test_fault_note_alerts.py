"""Station equipment faults, phase 1b: Telegram alerts about flagged notes.

A note's first flag and a note hidden by flags tell the moderator group the station,
the unit and what happened, with the unit page and the note's admin links (product
spec 7.10). Nothing reaches the broker or Telegram (`AlertTestCase`).
"""

from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.test import override_settings
from django.urls import reverse

from common.enums import FeatureFlagType
from common.models import FeatureFlag, User
from reporting.enums import FlagReason
from reporting.models import Report
from reporting.services import faults
from reporting.services.faults import Writer
from reporting.tasks import send_moderator_alert
from reporting.test_fault_alerts import API, CHAT, WEB, AlertTestCase
from reporting.test_fault_services import make_moderator, make_user
from telegram_provider.models import AssetAlert

NOTE = "The man in the red shirt broke it."
FLAGGED = "A note was flagged"
HIDDEN = "A note was hidden by flags"


class NoteAlertTests(AlertTestCase):
    def setUp(self):
        super().setUp()
        FeatureFlag.objects.update_or_create(
            name=FeatureFlagType.ASSET_NOTES, defaults={"enabled": True}
        )
        self.d = make_user("d")
        self.noted = self.broken(self.a, note=NOTE).entry_id
        self.note = Report.objects.get(description=NOTE)
        self.sent.clear()

    def flag(self, user, reason=FlagReason.ABUSE):
        with self.captureOnCommitCallbacks(execute=True):
            result = faults.flag_note(Writer.user(user.pk), self.noted, reason)
        self.assertIsNone(result.error)
        return result

    def expected(self, headline: str) -> str:
        unit = f"{WEB}/station/{self.lift.station_id}/unit/{self.lift.pk}"
        admin = f"{API}/admin/reporting/report/?id__exact={self.note.pk}"
        return (
            f"<b>{headline}</b>\nStation: Kelana Jaya\nUnit: Lift A (Lift)\n"
            f'<a href="{unit}">Unit page</a> | <a href="{admin}">Django admin</a>'
        )

    def test_a_first_flag_tells_the_moderators_once(self):
        User.objects.filter(pk=self.a.pk).update(nickname="Zorro")
        self.flag(self.b)
        self.flag(self.b)  # a retry
        self.assertEqual(self.texts(), [self.expected(FLAGGED)])
        sent = self.sent[0]
        self.assertEqual(sent["chat_id"], CHAT)
        self.assertNotIn("reply_markup", sent)
        for private in (NOTE, "red shirt", "ABUSE", "Zorro"):
            self.assertNotIn(private, sent["text"])

    def test_a_second_account_hides_it_and_says_so(self):
        self.flag(self.b)
        self.flag(self.c)
        self.assertEqual(self.texts(), [self.expected(FLAGGED), self.expected(HIDDEN)])
        # hidden now: nobody else can flag it, and nothing more goes out
        with self.captureOnCommitCallbacks(execute=True):
            faults.flag_note(Writer.user(self.d.pk), self.noted, FlagReason.SPAM)
        self.assertEqual(len(self.sent), 2)

    def test_a_flag_that_hides_at_once_sends_only_the_hidden_message(self):
        self.flag(self.b, FlagReason.PERSONAL_INFO)
        self.assertEqual(self.texts(), [self.expected(HIDDEN)])
        self.assertNotIn("PERSONAL", self.sent[0]["text"])

    def test_a_kept_note_flagged_again_sends_nothing(self):
        self.flag(self.b)
        with self.captureOnCommitCallbacks(execute=True):
            faults.moderate_entry(
                Writer.user(make_moderator().pk), self.noted, hide_note=False
            )
        self.sent.clear()
        self.flag(self.c)
        self.flag(self.d, FlagReason.PERSONAL_INFO)
        self.assertEqual(self.sent, [])

    def test_nothing_is_sent_when_it_no_longer_holds(self):
        with self.captureOnCommitCallbacks():
            faults.flag_note(Writer.user(self.b.pk), self.noted, FlagReason.ABUSE)
        faults.moderate_entry(
            Writer.user(make_moderator().pk), self.noted, hide_note=True
        )
        entry = f"r:{self.note.pk}"
        for trigger in ("NOTE_FLAGGED", "NOTE_HIDDEN"):
            with self.subTest(trigger):
                self.assertFalse(
                    send_moderator_alert.apply(
                        kwargs={
                            "trigger": trigger,
                            "asset_id": self.lift.pk,
                            "issue_id": str(self.note.issue_id),
                            "entry_id": entry,
                        }
                    ).get()
                )
        self.assertEqual(self.sent, [])

    @override_settings(DEBUG_TOOLBAR_CONFIG={"SHOW_TOOLBAR_CALLBACK": lambda r: False})
    def test_the_admin_link_lists_the_note_with_its_actions(self):
        self.flag(self.b)
        path = reverse("admin:reporting_report_changelist")
        self.client.force_login(
            get_user_model().objects.create_superuser("root", password="pw")
        )
        page = self.client.get(path, {"id__exact": str(self.note.pk)})
        self.assertContains(page, "Hide note")
        self.assertContains(page, "Keep note showing")
        self.assertEqual(list(page.context["cl"].result_list), [self.note])

    @override_settings(TELEGRAM_WEBHOOK_SECRET="hook-secret")
    def test_a_flag_alert_gets_links_only_even_with_the_secret_set(self):
        self.send_result = SimpleNamespace(message_id=7)
        self.flag(self.b)
        self.assertNotIn("reply_markup", self.sent[0])
        alert = AssetAlert.objects.get()
        self.assertEqual(
            (alert.trigger, alert.report_id), ("NOTE_FLAGGED", self.note.pk)
        )
