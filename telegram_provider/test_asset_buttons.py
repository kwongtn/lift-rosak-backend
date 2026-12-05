"""Station equipment faults, phase 1b: the moderator buttons on Telegram alerts.

`telegram_provider/asset_alerts.py` (the `AssetAlert` rows, the message and its
redraws), `telegram_provider/asset_handlers.py` (the callback queries) and
`utils.edit_message`. Nothing reaches Telegram, Firebase or the broker: the bot and
Firebase's `get_user` are fakes, and queued tasks run in this process.
"""

import time
import uuid
from datetime import datetime, timedelta
from functools import partial
from types import SimpleNamespace
from unittest import mock

from asgiref.sync import async_to_sync, sync_to_async
from django.contrib.gis.geos import Point
from django.core.cache.backends.locmem import LocMemCache
from django.db.models import F
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from firebase_admin import auth
from kombu.exceptions import OperationalError as BrokerError
from telegram import Update
from telegram.error import BadRequest, NetworkError, TelegramError
from telegram.ext import CallbackQueryHandler

import telegram_provider.apps as tg_apps
from common.enums import ClearanceType, FeatureFlagType
from common.models import FeatureFlag, User, UserClearance
from operation.enums import AssetStatus, AssetType, StationLevel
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
from reporting.services.alerts import AlertTrigger
from reporting.services.faults import NewUnit, Writer
from reporting.tasks import send_moderator_alert, send_quiet_close_summary
from reporting.test_fault_alerts import links, message
from reporting.test_fault_concurrency import race
from reporting.test_fault_services import (
    make_moderator,
    make_unit,
    make_user,
    set_flag,
)
from telegram_provider import asset_alerts, asset_handlers
from telegram_provider.models import AssetAlert, TelegramLogs
from telegram_provider.tasks import redraw_asset_alert

CHAT = "-1005550000"
CHAT_ID = int(CHAT)
ADMIN = "-1005550001"
WEB = "https://web.test"
API = "https://api.test"
# Telegram user IDs
MOD, MOD2, RIDER, NOBODY = 900, 901, 902, 999
REDRAW = "telegram_provider.tasks.redraw_asset_alert.apply_async"

BUTTON_SETTINGS = override_settings(
    TELEGRAM_WEBHOOK_SECRET="hook-secret",
    TELEGRAM_MODERATOR_CHAT_ID=CHAT,
    TELEGRAM_ADMIN_CHAT_ID="",
    TELEGRAM_BOT_TOKEN="1:fake",
    TELEGRAM_TLD=API,
    FRONTEND_BASE_URL=WEB,
)


def ago(hours: float) -> datetime:
    """Naive Kuala Lumpur time, like the database (`USE_TZ = False`)."""
    return timezone.now() - timedelta(hours=hours)


def stamp(at: datetime) -> str:
    return f"{at.day} {at:%b %H:%M}"


def buttons(shown: dict) -> dict[str, str]:
    """{label: callback data} of a sent or edited message."""
    markup = shown.get("reply_markup")
    rows = markup.inline_keyboard if markup else []
    return {b.text: b.callback_data for row in rows for b in row}


def labels(shown: dict) -> list[str]:
    return list(buttons(shown))


class FakeBot:
    """What the egress calls, recording every call; `*_error` makes calls fail."""

    def __init__(self):
        self.sent: list[dict] = []
        self.edits: list[dict] = []
        self.edit_calls = 0
        self.send_error: Exception | None = None
        self.edit_error: Exception | None = None

    async def send_message(self, *, chat_id, text, **kwargs):
        if self.send_error is not None:
            raise self.send_error
        message_id = 1000 + len(self.sent)
        self.sent.append(
            {"chat_id": chat_id, "text": text, "message_id": message_id, **kwargs}
        )
        return SimpleNamespace(message_id=message_id, chat=SimpleNamespace(id=chat_id))

    async def edit_message_text(self, *, text, chat_id, message_id, **kwargs):
        self.edit_calls += 1
        if self.edit_error is not None:
            raise self.edit_error
        self.edits.append(
            {"chat_id": chat_id, "message_id": message_id, "text": text, **kwargs}
        )


class Fakes:
    """The fake bot, Firebase and broker, and the people: two moderators and a rider
    linked to Telegram."""

    def start_fakes(self) -> None:
        self.bot = FakeBot()
        self.get_user = mock.Mock(return_value=SimpleNamespace(disabled=False))
        self.publishes: list[int] = []
        for patcher in (
            mock.patch(
                "telegram_provider.utils.get_ptb_application",
                mock.AsyncMock(return_value=SimpleNamespace(bot=self.bot)),
            ),
            mock.patch("telegram_provider.utils.asyncio.sleep", mock.AsyncMock()),
            mock.patch("firebase_admin.auth.get_user", self.get_user),
            mock.patch(
                "reporting.tasks.send_moderator_alert.apply_async",
                partial(self.run_task, send_moderator_alert),
            ),
            mock.patch(
                "reporting.tasks.send_quiet_close_summary.apply_async",
                partial(self.run_task, send_quiet_close_summary),
            ),
            mock.patch(REDRAW, partial(self.run_task, redraw_asset_alert)),
            mock.patch("reporting.tasks.cache", LocMemCache(str(uuid.uuid4()), {})),
            mock.patch(
                "telegram_provider.asset_alerts.cache",
                LocMemCache(str(uuid.uuid4()), {}),
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_task(self, task, *, kwargs: dict, **options: object) -> None:
        if task is redraw_asset_alert:
            self.publishes.append(kwargs["alert_id"])
        task.apply(kwargs=kwargs).get()

    def admin_messages(self) -> list[dict]:
        return [m for m in self.bot.sent if m["chat_id"] == ADMIN]

    def link(self, user: User, telegram_id: int) -> None:
        User.objects.filter(pk=user.pk).update(telegram_id=str(telegram_id))

    def query(self, data, message_id, *, user=MOD, chat=CHAT_ID, name="Mod One"):
        return SimpleNamespace(
            data=data,
            message=SimpleNamespace(
                message_id=message_id,
                chat=SimpleNamespace(id=chat, username=None),
            ),
            from_user=SimpleNamespace(id=user, full_name=name),
            answer=mock.AsyncMock(),
        )

    def shown(self, message_id: int) -> dict:
        """The message as it reads now: its last edit, else as it was sent."""
        every = self.bot.sent + self.bot.edits
        return next(m for m in reversed(every) if m["message_id"] == message_id)


@BUTTON_SETTINGS
class ButtonTestCase(Fakes, TestCase):
    @classmethod
    def setUpTestData(cls):
        set_flag(True)
        cls.station = Station.objects.create(
            display_name="Kelana Jaya", location=Point(101.6, 3.1)
        )
        cls.lift = make_unit(cls.station, short_description="Lift A")
        cls.escalator = make_unit(
            cls.station, AssetType.ESCALATOR, short_description="Escalator A"
        )
        cls.a, cls.b, cls.c = (make_user(n) for n in "abc")
        cls.mod = make_moderator("mod")
        cls.mod2 = make_moderator("mod2")

    def setUp(self):
        self.start_fakes()
        self.link(self.mod, MOD)
        self.link(self.mod2, MOD2)
        self.link(self.a, RIDER)

    # -- helpers ---------------------------------------------------------------
    def write(self, call, *args, **kwargs):
        with self.captureOnCommitCallbacks(execute=True):
            return call(*args, **kwargs)

    def broken(self, user, hours: float = 0, asset: Asset | None = None, **kw):
        result = self.write(
            faults.report_problem,
            Writer.user(user.pk),
            asset_id=(asset or self.lift).pk,
            client_key=uuid.uuid4(),
            now=ago(hours),
            **kw,
        )
        self.assertIsNone(result.error)
        return result

    def works(self, user, hours: float = 0, asset: Asset | None = None, **kw):
        result = self.write(
            faults.report_working,
            Writer.user(user.pk),
            asset_id=(asset or self.lift).pk,
            client_key=uuid.uuid4(),
            now=ago(hours),
            **kw,
        )
        self.assertIsNone(result.error)
        return result

    def alert_for(self, trigger: str = "NEW_LIFT_ISSUE") -> AssetAlert:
        return AssetAlert.objects.get(trigger=trigger)

    def new_lift_issue(self, hours: float = 0) -> int:
        """A rider reports Lift A broken; the alert's message ID."""
        self.broken(self.a, hours)
        return self.alert_for().message_id

    def new_unit(self) -> tuple[AssetAlert, Asset]:
        """A rider adds a lift; its "Unit added" alert."""
        result = self.write(
            faults.report_problem,
            Writer.user(self.a.pk),
            new_unit=NewUnit(
                station_id=self.station.pk,
                kind=AssetType.LIFT,
                levels=[StationLevel.CONCOURSE, StationLevel.PLATFORM],
                entrance="B",
                is_different_unit=True,
            ),
            client_key=uuid.uuid4(),
        )
        self.assertIsNone(result.error)
        return self.alert_for("RIDER_ADDED_UNIT"), Asset.objects.get(pk=result.asset_id)

    def tap(self, data: str, message_id: int, **kw) -> str | None:
        """Deliver one callback query; what it was answered with."""
        query = self.query(data, message_id, **kw)
        with self.captureOnCommitCallbacks(execute=True):
            async_to_sync(asset_handlers.moderator_button)(
                SimpleNamespace(callback_query=query), None
            )
        query.answer.assert_awaited_once()
        return query.answer.await_args.kwargs.get("text")

    def press(self, message_id: int, label: str, **kw) -> str | None:
        """Tap the button `label` the message shows now."""
        return self.tap(buttons(self.shown(message_id))[label], message_id, **kw)

    def state(self) -> tuple:
        """Everything a tap could change."""
        return (
            list(Issue.objects.order_by("pk").values_list("pk", "state")),
            list(Report.all_objects.order_by("pk").values_list("pk", "is_removed")),
            list(Vote.all_objects.order_by("pk").values_list("pk", "is_removed")),
            list(
                Asset.objects.order_by("pk").values_list(
                    "pk", "is_verified", "is_hidden"
                )
            ),
            list(
                AssetAlert.objects.order_by("pk").values_list(
                    "pk", "version", "done_verb"
                )
            ),
        )

    def assert_refused(
        self, data: str, message_id: int, answer: str = "", **kw
    ) -> None:
        """The tap changes nothing, in the database or in the chat."""
        before, edits = self.state(), self.bot.edit_calls
        self.assertEqual(
            self.tap(data, message_id, **kw), answer or asset_handlers.REFUSED
        )
        self.assertEqual(self.state(), before)
        self.assertEqual(self.bot.edit_calls, edits)


class AlertMessageTests(ButtonTestCase):
    def test_a_lift_alert_carries_confirm_fixed_and_dismiss(self):
        message_id = self.new_lift_issue()
        alert = self.alert_for()
        sent = self.bot.sent[0]
        self.assertEqual(
            buttons(sent),
            {
                "Confirm": f"fm:c:{alert.pk}:0",
                "Fixed, checked": f"fm:f:{alert.pk}:0",
                "Dismiss": f"fm:d:{alert.pk}:0",
            },
        )
        self.assertTrue(all(len(d.encode()) <= 64 for d in buttons(sent).values()))
        issue = Issue.objects.get()
        self.assertEqual(
            (alert.asset_id, alert.issue_id, alert.chat_id, alert.message_id),
            (self.lift.pk, issue.pk, CHAT, message_id),
        )
        self.assertEqual((alert.version, alert.drawn_version), (0, 0))
        self.assertEqual(alert.seen_last_broken_at, issue.last_broken_at)
        # the audit row of the send stays JSON
        self.assertTrue(TelegramLogs.objects.filter(payload__chat_id=CHAT).exists())

    def test_no_secret_no_buttons_and_no_row(self):
        with override_settings(TELEGRAM_WEBHOOK_SECRET=""):
            self.broken(self.a)
        self.assertEqual(len(self.bot.sent), 1)
        self.assertNotIn("reply_markup", self.bot.sent[0])
        self.assertFalse(AssetAlert.objects.exists())

    def test_a_redraw_with_the_secret_unset_carries_no_buttons(self):
        message_id = self.new_lift_issue()
        with override_settings(TELEGRAM_WEBHOOK_SECRET=""):
            self.broken(self.b)
        shown = self.shown(message_id)
        self.assertIn("State: Broken, confirmed", shown["text"])
        self.assertIsNone(shown["reply_markup"])

    def test_a_hidden_lift_has_no_buttons_and_takes_no_tap(self):
        message_id = self.new_lift_issue()
        self.lift.is_hidden = True
        self.write(self.lift.save)
        shown = self.shown(message_id)
        self.assertIn("The unit is hidden from riders.", shown["text"])
        self.assertEqual(labels(shown), [])
        alert = self.alert_for()
        before = self.state()
        self.assertEqual(
            self.tap(f"fm:c:{alert.pk}:{alert.version}", message_id),
            asset_handlers.STALE,
        )
        self.assertEqual(self.state(), before)

    def test_a_message_that_never_went_out_keeps_no_row(self):
        self.bot.send_error = NetworkError("down")
        self.broken(self.a)
        self.assertTrue(Issue.objects.exists())
        self.assertFalse(AssetAlert.objects.exists())

    def test_a_team_claim_gets_links_only(self):
        Asset.objects.filter(pk=self.lift.pk).update(
            status=AssetStatus.UNDER_MAINTENANCE
        )
        self.works(self.b)
        self.assertEqual(len(self.bot.sent), 1)
        self.assertNotIn("reply_markup", self.bot.sent[0])
        alert = self.alert_for("TEAM_MARK_CLAIM")
        claim = Report.objects.get(type=ReportType.RESOLUTION)
        self.assertEqual((alert.report_id, alert.issue_id), (claim.pk, None))
        # nothing there to tap, whatever the callback data says
        self.assert_refused(f"fm:b:{alert.pk}:0", alert.message_id)

    def test_a_failure_before_the_send_frees_the_alert_for_the_next_try(self):
        with mock.patch.object(asset_alerts, "prepare", side_effect=RuntimeError):
            self.broken(self.a)
        self.assertEqual(self.bot.sent, [])
        about = {
            "trigger": "NEW_LIFT_ISSUE",
            "asset_id": self.lift.pk,
            "issue_id": str(Issue.objects.get().pk),
            "entry_id": None,
        }
        self.assertTrue(send_moderator_alert.apply(kwargs=about).get())
        self.assertEqual(len(self.bot.sent), 1)

    def test_only_lift_issues_get_the_lift_buttons(self):
        result = self.broken(self.a, asset=self.escalator, problem="STOPPED")
        Issue.objects.filter(pk=result.issue_id).update(needs_review=True)
        send_moderator_alert.apply(
            kwargs={
                "trigger": "NEEDS_REVIEW",
                "asset_id": self.escalator.pk,
                "issue_id": str(result.issue_id),
                "entry_id": None,
            }
        ).get()
        self.assertEqual(len(self.bot.sent), 1)
        self.assertEqual(labels(self.bot.sent[0]), [])

    def test_a_new_unit_alert_offers_verify_and_dismiss(self):
        alert, unit = self.new_unit()
        self.assertEqual(labels(self.shown(alert.message_id)), ["Verify", "Dismiss"])
        self.assertEqual(alert.asset_id, unit.pk)

    def test_the_trigger_names_are_the_alerts_own(self):
        self.assertLessEqual(
            {*asset_alerts.LIFT_TRIGGERS, asset_alerts.NEW_UNIT_TRIGGER},
            {str(t) for t in AlertTrigger},
        )


class RefusalTests(ButtonTestCase):
    """Each check, in order: refused, and nothing changes."""

    def setUp(self):
        super().setUp()
        self.message_id = self.new_lift_issue()
        self.alert = self.alert_for()
        self.confirm = buttons(self.shown(self.message_id))["Confirm"]

    def test_the_webhook_secret_unset(self):
        with override_settings(TELEGRAM_WEBHOOK_SECRET=""):
            self.assert_refused(self.confirm, self.message_id)
        self.get_user.assert_not_called()

    def test_another_chat(self):
        self.assert_refused(self.confirm, self.message_id, chat=-100123)
        self.get_user.assert_not_called()

    def test_a_message_that_is_not_the_alerts(self):
        self.assert_refused(self.confirm, self.message_id + 1)
        self.get_user.assert_not_called()

    def test_a_message_sent_to_a_chat_no_longer_configured(self):
        with override_settings(TELEGRAM_MODERATOR_CHAT_ID="-100777"):
            self.assert_refused(self.confirm, self.message_id, chat=-100777)

    def test_an_unlinked_telegram_user(self):
        self.assert_refused(self.confirm, self.message_id, user=NOBODY)
        self.get_user.assert_not_called()

    def test_a_blocked_moderator(self):
        User.objects.filter(pk=self.mod.pk).update(is_blocked=True)
        self.assert_refused(self.confirm, self.message_id)
        self.get_user.assert_not_called()

    def test_a_disabled_account(self):
        self.get_user.return_value = SimpleNamespace(disabled=True)
        self.assert_refused(self.confirm, self.message_id)
        self.get_user.assert_called_once_with(self.mod.firebase_id)

    def test_a_deleted_account_or_a_failing_lookup(self):
        errors = (auth.UserNotFoundError("gone"), TimeoutError(), ValueError("no app"))
        for error in errors:
            with self.subTest(type(error).__name__):
                self.get_user.side_effect = error
                self.assert_refused(self.confirm, self.message_id)

    def test_a_group_member_without_the_clearance(self):
        self.assert_refused(self.confirm, self.message_id, user=RIDER)

    def test_a_clearance_taken_away_after_the_message(self):
        UserClearance.objects.filter(
            user=self.mod, clearance__name=ClearanceType.ASSET_MODERATOR
        ).delete()
        self.assert_refused(self.confirm, self.message_id)

    def test_blocked_or_unlinked_while_firebase_is_asked(self):
        # Both are checked again under the locks. "Fixed, checked" writes nothing, so
        # no service check stands behind this one.
        fixed = buttons(self.shown(self.message_id))["Fixed, checked"]
        for change in ({"is_blocked": True}, {"telegram_id": None}):

            async def meanwhile(user, change=change):
                await User.objects.filter(pk=user.pk).aupdate(**change)
                return True

            with (
                self.subTest(change),
                mock.patch.object(asset_handlers, "account_enabled", meanwhile),
            ):
                self.assert_refused(fixed, self.message_id)
            User.objects.filter(pk=self.mod.pk).update(is_blocked=False)
            self.link(self.mod, MOD)

    def test_data_the_bot_never_wrote(self):
        pk = self.alert.pk
        for data in (
            "",
            "fm:c",
            f"fm:x:{pk}:0",
            f"fm:c:{pk}:zero",
            f"fm:c:{pk}:0:1",
            f"fm:c:{pk + 1}:0",
            "fm:c:99999999999999999999:0",
        ):
            with self.subTest(data):
                self.assert_refused(data, self.message_id)

    def test_a_verb_the_message_does_not_offer(self):
        for verb in ("v", "u"):
            with self.subTest(verb):
                before = self.state()
                data = f"fm:{verb}:{self.alert.pk}:0"
                self.assertEqual(self.tap(data, self.message_id), asset_handlers.STALE)
                self.assertEqual(self.state(), before)

    def test_a_tap_that_fails_is_answered_and_logged_without_its_text(self):
        with (
            mock.patch(
                "reporting.services.faults.report_problem",
                side_effect=RuntimeError("secret detail"),
            ),
            self.assertLogs("telegram_provider.asset_handlers", "ERROR") as logs,
        ):
            self.assertEqual(
                self.tap(self.confirm, self.message_id), asset_handlers.FAILED
            )
        self.assertIn("RuntimeError", "\n".join(logs.output))
        self.assertNotIn("secret detail", "\n".join(logs.output))
        self.assertIsNone(logs.records[0].exc_info)

    def test_an_answer_telegram_refuses_is_not_raised(self):
        query = self.query(self.confirm, self.message_id)
        query.answer.side_effect = TelegramError("Query is too old")
        with (
            self.captureOnCommitCallbacks(execute=True),
            self.assertLogs("telegram_provider.asset_handlers", "WARNING"),
        ):
            async_to_sync(asset_handlers.moderator_button)(
                SimpleNamespace(callback_query=query), None
            )
        self.assertEqual(Issue.objects.get().state, IssueState.CONFIRMED)


class VersionTests(ButtonTestCase):
    def test_a_tap_on_an_older_message_changes_nothing_and_redraws(self):
        message_id = self.new_lift_issue()
        old = buttons(self.shown(message_id))["Confirm"]
        self.broken(self.b)
        votes = Vote.all_objects.count()
        self.bot.edits.clear()
        self.assertEqual(self.tap(old, message_id), asset_handlers.STALE)
        self.assertEqual(Vote.all_objects.count(), votes)
        alert = self.alert_for()
        self.assertGreater(alert.version, 0)
        self.assertEqual(
            buttons(self.bot.edits[-1])["Confirm"], f"fm:c:{alert.pk}:{alert.version}"
        )
        self.assertIn("State: Broken, confirmed", self.bot.edits[-1]["text"])

    def test_every_change_to_the_unit_or_its_issues_moves_the_version(self):
        FeatureFlag.objects.update_or_create(
            name=FeatureFlagType.ASSET_NOTES, defaults={"enabled": True}
        )
        self.new_lift_issue(hours=1)
        entry = {}

        def confirm():
            entry["b"] = self.broken(self.b).entry_id

        def add_note():
            return self.write(
                faults.add_note,
                Writer.user(self.b.pk),
                entry["b"],
                "The doors stay shut.",
                client_key=uuid.uuid4(),
            )

        def hide_note():
            return self.write(
                faults.moderate_entry,
                Writer.user(self.mod.pk),
                entry["b"],
                hide_note=True,
            )

        def remove_note():
            return self.write(faults.remove_note, Writer.user(self.b.pk), entry["b"])

        def undo():
            return self.write(faults.retract, Writer.user(self.b.pk), entry["b"])

        def reviewed():
            return self.write(
                faults.moderate_issue,
                Writer.user(self.mod.pk),
                Issue.objects.get().pk,
                mark_reviewed=True,
            )

        def team_mark():
            self.lift.status = AssetStatus.UNDER_MAINTENANCE
            self.write(self.lift.save)

        def another_rider_works():
            self.works(self.c)

        def retract_all():
            self.write(faults.retract_all_by_user, self.c.pk)

        def close():
            self.works(self.a)
            self.assertEqual(Issue.objects.get().state, IssueState.RESOLVED)

        for change in (
            confirm,
            add_note,
            hide_note,
            remove_note,
            undo,
            reviewed,
            team_mark,
            another_rider_works,
            retract_all,
            close,
        ):
            with self.subTest(change.__name__):
                before = self.alert_for().version
                result = change()
                self.assertIsNone(getattr(result, "error", None))
                alert = self.alert_for()
                self.assertGreater(alert.version, before)
                self.assertEqual(alert.drawn_version, alert.version)
        # a closed issue's message offers nothing: later changes leave it alone
        before = self.alert_for().version
        self.write(self.lift.save)
        self.assertEqual(self.alert_for().version, before)

    def test_a_report_combined_away_by_retract_all_is_redrawn(self):
        self.new_lift_issue()
        self.works(self.b)
        self.works(self.c)  # closed by two riders
        second = self.broken(make_user("d"))  # a new report, with its own messages
        messages = AssetAlert.objects.filter(issue_id=second.issue_id)
        self.assertTrue(messages)
        # taking c's "works" back reopens the first, which takes the second in
        self.write(faults.retract_all_by_user, self.c.pk)
        for message_id in messages.values_list("message_id", flat=True):
            shown = self.shown(message_id)
            self.assertIn("This report was closed as a duplicate.", shown["text"])
            self.assertEqual(labels(shown), [])

    def test_a_web_dismissal_redraws_without_buttons(self):
        message_id = self.new_lift_issue()
        issue = Issue.objects.get()
        self.write(
            faults.moderate_issue,
            Writer.user(self.mod2.pk),
            issue.pk,
            dismiss=DismissReason.INVALID,
            seen_last_broken_at=issue.last_broken_at,
        )
        self.assertIn("This report was dismissed.", self.shown(message_id)["text"])
        self.assertEqual(labels(self.shown(message_id)), [])

    def test_the_sweep_redraws(self):
        message_id = self.new_lift_issue(hours=80)
        self.works(self.b, hours=79)
        self.assertEqual(self.write(faults.sweep), 1)
        self.assertIn("This report is closed.", self.shown(message_id)["text"])
        self.assertEqual(labels(self.shown(message_id)), [])

    def test_a_due_close_comes_first_and_the_tap_is_stale(self):
        message_id = self.new_lift_issue(hours=80)
        self.works(self.b, hours=79)
        self.assertEqual(self.press(message_id, "Confirm"), asset_handlers.STALE)
        # closed by the 72-hour rule, and no new issue opened by the tap
        self.assertEqual(Issue.objects.get().state, IssueState.RESOLVED)
        self.assertFalse(Vote.objects.filter(user=self.mod).exists())

    def test_a_web_verification_redraws_the_new_unit_alert(self):
        alert, unit = self.new_unit()
        self.write(
            faults.moderate_unit, Writer.user(self.mod2.pk), unit.pk, verify=True
        )
        shown = self.shown(alert.message_id)
        self.assertIn("The unit is verified.", shown["text"])
        self.assertEqual(labels(shown), ["Dismiss"])

    def test_a_former_moderator_chat_is_not_edited(self):
        self.new_lift_issue()
        with override_settings(TELEGRAM_MODERATOR_CHAT_ID="-100777"):
            self.broken(self.b)
        self.assertGreater(self.alert_for().version, 0)
        self.assertEqual(self.bot.edit_calls, 0)

    def test_a_question_is_not_asked_about_a_state_newer_than_the_tap(self):
        message_id = self.new_lift_issue()
        real_draw = asset_alerts.draw

        async def after_a_new_report(alert_id, **kwargs):
            if kwargs.get("prompt"):  # the tap's own redraw, not the queued one
                await sync_to_async(self.broken)(self.b)
            return await real_draw(alert_id, **kwargs)

        with mock.patch.object(asset_alerts, "draw", after_a_new_report):
            self.assertIsNone(self.press(message_id, "Fixed, checked"))
        shown = self.shown(message_id)
        self.assertIn("State: Broken, confirmed", shown["text"])
        self.assertNotIn("Did you", shown["text"])
        self.assertEqual(labels(shown), ["Confirm", "Fixed, checked", "Dismiss"])


class ActionTests(ButtonTestCase):
    def test_confirm_writes_the_moderators_confirmation_from_telegram(self):
        message_id = self.new_lift_issue()
        alert = self.alert_for()
        self.assertEqual(self.press(message_id, "Confirm"), asset_handlers.DONE)
        self.assertEqual(Issue.objects.get().state, IssueState.CONFIRMED)
        vote = Vote.objects.get()
        self.assertEqual(
            (vote.user, vote.source, vote.from_moderator, vote.client_key),
            (
                self.mod,
                ReportSource.TELEGRAM,
                True,
                uuid.uuid5(asset_handlers.NAMESPACE, f"{alert.pk}:c:0"),
            ),
        )
        alert.refresh_from_db()
        self.assertEqual(
            (alert.done_verb, alert.done_by, alert.done_name, alert.done_vote),
            ("c", self.mod, "Mod One", vote),
        )
        shown = self.shown(message_id)
        self.assertEqual(
            shown["text"],
            message(
                "New lift issue",
                "Kelana Jaya",
                "Lift A (Lift)",
                "Broken, confirmed",
                links(self.lift),
            )
            + f"\n\nConfirmed broken by Mod One, {stamp(alert.done_at)}",
        )
        self.assertEqual(labels(shown), ["Fixed, checked", "Dismiss", "Undo"])
        self.assertEqual(shown["parse_mode"], "HTML")
        self.assertTrue(shown["link_preview_options"].is_disabled)
        self.assertEqual(shown["chat_id"], CHAT)

    def test_a_moderators_name_is_escaped(self):
        message_id = self.new_lift_issue()
        self.press(message_id, "Confirm", name="<b>Mod</b> & Co")
        self.assertIn(
            "by &lt;b&gt;Mod&lt;/b&gt; &amp; Co, ", self.shown(message_id)["text"]
        )

    def test_a_second_delivery_writes_once(self):
        message_id = self.new_lift_issue()
        data = buttons(self.shown(message_id))["Confirm"]
        self.assertEqual(self.tap(data, message_id), asset_handlers.DONE)
        self.assertEqual(self.tap(data, message_id), asset_handlers.STALE)
        self.assertEqual(Vote.all_objects.count(), 1)

    def test_fixed_asks_first(self):
        message_id = self.new_lift_issue()
        before = self.state()
        self.assertIsNone(self.press(message_id, "Fixed, checked"))
        shown = self.shown(message_id)
        self.assertTrue(
            shown["text"].endswith(
                "\n\nDid you or the operator check it? Riders will see it as working."
            )
        )
        self.assertEqual(labels(shown), ["Yes", "Back"])
        self.assertIsNone(self.press(message_id, "Back"))
        shown = self.shown(message_id)
        self.assertNotIn("Did you", shown["text"])
        self.assertEqual(labels(shown), ["Confirm", "Fixed, checked", "Dismiss"])
        self.assertEqual(self.state(), before)

    def test_fixed_yes_closes_the_issue(self):
        message_id = self.new_lift_issue()
        self.press(message_id, "Fixed, checked")
        self.assertEqual(self.press(message_id, "Yes"), asset_handlers.DONE)
        self.assertEqual(Issue.objects.get().state, IssueState.RESOLVED)
        vote = Vote.objects.get()
        self.assertEqual(
            (vote.is_upvote, vote.source, vote.from_moderator),
            (False, ReportSource.TELEGRAM, True),
        )
        alert = self.alert_for()
        shown = self.shown(message_id)
        self.assertIn("This report is closed.", shown["text"])
        self.assertIn(
            f"Fixed, checked by Mod One, {stamp(alert.done_at)}", shown["text"]
        )
        self.assertEqual(labels(shown), ["Undo"])

    def test_fixed_on_a_team_marked_unit_says_the_mark_stays(self):
        message_id = self.new_lift_issue()
        self.lift.status = AssetStatus.UNDER_MAINTENANCE
        self.write(self.lift.save)
        self.press(message_id, "Fixed, checked")
        self.assertIn(
            "Did you or the operator check it? The team mark stays, so riders still "
            "see 'Under maintenance'. Only the MLPTF team can clear it.",
            self.shown(message_id)["text"],
        )
        self.assertEqual(self.press(message_id, "Yes"), asset_handlers.DONE)
        self.lift.refresh_from_db()
        self.assertEqual(self.lift.status, AssetStatus.UNDER_MAINTENANCE)

    def test_fixed_refuses_a_newer_broken(self):
        message_id = self.new_lift_issue(hours=1)
        self.press(message_id, "Fixed, checked")
        yes = buttons(self.shown(message_id))["Yes"]
        # newer than the message showed, with no version change to catch it
        Issue.objects.update(last_broken_at=timezone.now())
        self.assertEqual(self.tap(yes, message_id), asset_handlers.STALE)
        self.assertEqual(Issue.objects.get().state, IssueState.REPORTED)
        self.assertFalse(Vote.all_objects.exists())

    def test_dismiss_asks_why_and_dismisses(self):
        for label, reason, line in (
            ("Wrong report", DismissReason.INVALID, "as a wrong report"),
            ("Duplicate", DismissReason.DUPLICATE, "as a duplicate"),
        ):
            with self.subTest(label):
                Vote.all_objects.all().delete()
                Report.all_objects.filter(type=ReportType.DISMISS).delete()
                AssetAlert.objects.all().delete()
                lift = make_unit(self.station, short_description=f"Lift {label}")
                self.broken(self.b, asset=lift)
                message_id = AssetAlert.objects.get().message_id
                self.assertIsNone(self.press(message_id, "Dismiss"))
                self.assertEqual(
                    labels(self.shown(message_id)),
                    ["Wrong report", "Duplicate", "Back"],
                )
                self.assertIn(
                    "Dismiss it as a wrong report or a duplicate?",
                    self.shown(message_id)["text"],
                )
                self.assertEqual(self.press(message_id, label), asset_handlers.DONE)
                issue = Issue.objects.get(asset=lift)
                self.assertEqual(issue.state, IssueState.DISMISSED)
                self.assertEqual(
                    Resolution.available_objects.get(issue=issue).kind,
                    ResolutionKind(reason.value),
                )
                dismissal = Report.objects.get(type=ReportType.DISMISS, issue=issue)
                self.assertEqual(
                    (dismissal.source, dismissal.reporter),
                    (ReportSource.TELEGRAM, self.mod),
                )
                alert = AssetAlert.objects.get()
                self.assertEqual(alert.done_report, dismissal)
                shown = self.shown(message_id)
                self.assertIn(f"Dismissed {line} by Mod One, ", shown["text"])
                self.assertEqual(labels(shown), ["Undo"])

    def test_dismiss_refuses_a_newer_broken(self):
        message_id = self.new_lift_issue(hours=1)
        self.press(message_id, "Dismiss")
        data = buttons(self.shown(message_id))["Wrong report"]
        Issue.objects.update(last_broken_at=timezone.now())
        self.assertEqual(self.tap(data, message_id), asset_handlers.STALE)
        self.assertEqual(Issue.objects.get().state, IssueState.REPORTED)

    def test_verify_verifies_the_new_unit(self):
        alert, unit = self.new_unit()
        self.assertEqual(self.press(alert.message_id, "Verify"), asset_handlers.DONE)
        unit.refresh_from_db()
        alert.refresh_from_db()
        self.assertTrue(unit.is_verified)
        self.assertEqual(unit.verified_at, alert.done_at)
        shown = self.shown(alert.message_id)
        self.assertIn("The unit is verified.", shown["text"])
        self.assertIn(f"Verified by Mod One, {stamp(alert.done_at)}", shown["text"])
        self.assertEqual(labels(shown), ["Dismiss", "Undo"])

    def test_dismissing_a_new_unit_hides_it(self):
        alert, unit = self.new_unit()
        self.press(alert.message_id, "Dismiss")
        self.assertEqual(
            self.press(alert.message_id, "Wrong report"), asset_handlers.DONE
        )
        unit.refresh_from_db()
        self.assertTrue(unit.is_hidden)
        shown = self.shown(alert.message_id)
        self.assertIn("The unit is hidden from riders.", shown["text"])
        self.assertEqual(labels(shown), ["Undo"])

    def test_a_failed_redraw_after_a_tap_is_queued(self):
        message_id = self.new_lift_issue()
        data = buttons(self.shown(message_id))["Confirm"]
        self.bot.edit_error = NetworkError("down")
        self.publishes.clear()
        self.assertEqual(self.tap(data, message_id), asset_handlers.DONE)
        self.assertEqual(Issue.objects.get().state, IssueState.CONFIRMED)
        self.assertTrue(self.publishes)

    def fail_next_edit(self):
        """The next edit fails as a passing network fault would; later ones work."""
        real_edit, faults_left = self.bot.edit_message_text, [NetworkError("down")]

        async def edit(**kwargs):
            if faults_left:
                raise faults_left.pop()
            await real_edit(**kwargs)

        return mock.patch.object(self.bot, "edit_message_text", edit)

    @override_settings(TELEGRAM_ADMIN_CHAT_ID=ADMIN)
    def test_a_passing_redraw_failure_after_a_tap_tells_nobody(self):
        message_id = self.new_lift_issue()
        data = buttons(self.shown(message_id))["Confirm"]
        with self.fail_next_edit():
            self.assertEqual(self.tap(data, message_id), asset_handlers.DONE)
        self.assertIn("State: Broken, confirmed", self.shown(message_id)["text"])
        self.assertEqual(self.admin_messages(), [])

    @override_settings(TELEGRAM_ADMIN_CHAT_ID=ADMIN)
    def test_a_question_that_cannot_be_shown_still_tells_the_admin_chat(self):
        # nothing queues a question again
        message_id = self.new_lift_issue()
        data = buttons(self.shown(message_id))["Fixed, checked"]
        with self.fail_next_edit():
            self.tap(data, message_id)
        self.assertEqual(len(self.admin_messages()), 1)


class UndoTests(ButtonTestCase):
    def confirmed(self) -> int:
        message_id = self.new_lift_issue()
        self.assertEqual(self.press(message_id, "Confirm"), asset_handlers.DONE)
        return message_id

    def test_undo_takes_the_confirmation_back(self):
        message_id = self.confirmed()
        self.assertEqual(self.press(message_id, "Undo"), asset_handlers.DONE)
        self.assertTrue(Vote.all_objects.get().is_removed)
        self.assertEqual(Issue.objects.get().state, IssueState.REPORTED)
        alert = self.alert_for()
        shown = self.shown(message_id)
        self.assertTrue(
            shown["text"].endswith(f"\n\nUndone by Mod One, {stamp(alert.done_at)}")
        )
        self.assertEqual(labels(shown), ["Confirm", "Fixed, checked", "Dismiss"])

    def verified(self) -> tuple[AssetAlert, Asset, str]:
        alert, unit = self.new_unit()
        self.assertEqual(self.press(alert.message_id, "Verify"), asset_handlers.DONE)
        return alert, unit, buttons(self.shown(alert.message_id))["Undo"]

    def test_only_the_moderator_who_verified_takes_it_back(self):
        # taking a verification back checks no ownership of its own
        alert, _, undo = self.verified()
        self.assert_refused(
            undo,
            alert.message_id,
            asset_handlers.NOT_YOURS,
            user=MOD2,
            name="Mod Two",
        )

    def test_a_verification_is_not_undone_after_15_minutes(self):
        alert, unit, undo = self.verified()
        past = timezone.now() - timedelta(minutes=16)
        AssetAlert.objects.filter(pk=alert.pk).update(done_at=past)
        Asset.objects.filter(pk=unit.pk).update(verified_at=past)
        before = self.state()
        self.assertEqual(self.tap(undo, alert.message_id), asset_handlers.TOO_LATE)
        self.assertEqual(self.state(), before)

    def test_only_the_moderator_who_pressed_it_undoes_it(self):
        message_id = self.confirmed()
        undo = buttons(self.shown(message_id))["Undo"]
        self.assert_refused(
            undo, message_id, asset_handlers.NOT_YOURS, user=MOD2, name="Mod Two"
        )

    def test_undo_works_for_15_minutes(self):
        message_id = self.confirmed()
        AssetAlert.objects.update(done_at=timezone.now() - timedelta(minutes=16))
        undo = buttons(self.shown(message_id))["Undo"]
        before = self.state()
        self.assertEqual(self.tap(undo, message_id), asset_handlers.TOO_LATE)
        self.assertEqual(self.state(), before)
        self.assertNotIn("Undo", labels(self.shown(message_id)))

    def test_a_second_undo_changes_nothing(self):
        message_id = self.confirmed()
        undo = buttons(self.shown(message_id))["Undo"]
        self.assertEqual(self.tap(undo, message_id), asset_handlers.DONE)
        before = self.state()
        self.assertEqual(self.tap(undo, message_id), asset_handlers.STALE)
        self.assertEqual(self.state(), before)

    def test_undo_of_fixed_reopens_the_issue(self):
        message_id = self.new_lift_issue()
        self.press(message_id, "Fixed, checked")
        self.press(message_id, "Yes")
        self.assertEqual(self.press(message_id, "Undo"), asset_handlers.DONE)
        self.assertEqual(Issue.objects.get().state, IssueState.REPORTED)
        self.assertEqual(
            labels(self.shown(message_id)), ["Confirm", "Fixed, checked", "Dismiss"]
        )

    def test_undo_of_a_dismissal_reopens_the_issue(self):
        message_id = self.new_lift_issue()
        self.press(message_id, "Dismiss")
        self.press(message_id, "Duplicate")
        self.assertEqual(self.press(message_id, "Undo"), asset_handlers.DONE)
        self.assertEqual(Issue.objects.get().state, IssueState.REPORTED)

    def test_undo_of_verify_takes_the_verification_back(self):
        alert, unit = self.new_unit()
        self.press(alert.message_id, "Verify")
        self.assertEqual(self.press(alert.message_id, "Undo"), asset_handlers.DONE)
        unit.refresh_from_db()
        self.assertFalse(unit.is_verified)
        self.assertEqual(labels(self.shown(alert.message_id)), ["Verify", "Dismiss"])

    def test_undo_is_refused_when_the_unit_has_another_open_report(self):
        message_id = self.new_lift_issue()
        self.press(message_id, "Fixed, checked")
        self.press(message_id, "Yes")
        self.broken(self.b)  # a new issue
        before = (
            list(Issue.objects.order_by("pk").values_list("state", flat=True)),
            list(Vote.all_objects.values_list("is_removed", flat=True)),
        )
        self.assertEqual(self.press(message_id, "Undo"), asset_handlers.UNDO_BLOCKED)
        self.assertEqual(
            (
                list(Issue.objects.order_by("pk").values_list("state", flat=True)),
                list(Vote.all_objects.values_list("is_removed", flat=True)),
            ),
            before,
        )

    def test_an_action_undone_on_the_web_offers_no_undo(self):
        message_id = self.confirmed()
        vote = Vote.objects.get()
        self.write(faults.retract, Writer.user(self.mod.pk), f"v:{vote.pk}")
        shown = self.shown(message_id)
        self.assertIn("(since undone)", shown["text"])
        self.assertNotIn("Undo", labels(shown))

    def test_an_old_button_does_not_take_a_later_verification_back(self):
        alert, unit = self.new_unit()
        self.press(alert.message_id, "Verify")
        undo = buttons(self.shown(alert.message_id))["Undo"]
        for verify in (False, True):
            self.write(
                faults.moderate_unit,
                Writer.user(self.mod2.pk),
                unit.pk,
                verify=verify,
            )
        self.assertNotIn("Undo", labels(self.shown(alert.message_id)))
        self.assertEqual(self.tap(undo, alert.message_id), asset_handlers.STALE)
        unit.refresh_from_db()
        self.assertTrue(unit.is_verified)


class EditFailureTests(ButtonTestCase):
    def test_a_message_not_modified_is_not_an_error(self):
        message_id = self.new_lift_issue()
        self.bot.edit_error = BadRequest(
            "Message is not modified: specified new message content and reply markup "
            "are exactly the same"
        )
        self.broken(self.b)
        self.assertEqual(self.bot.edit_calls, 1)
        log = TelegramLogs.objects.get(payload__message_id=message_id)
        self.assertIsNotNone(log.sent_at)
        alert = self.alert_for()
        self.assertEqual(alert.drawn_version, alert.version)

    @override_settings(TELEGRAM_ADMIN_CHAT_ID=ADMIN)
    def test_a_deleted_message_is_forgotten_and_never_fails_a_write(self):
        message_id = self.new_lift_issue()
        self.bot.edit_error = BadRequest("Message to edit not found")
        self.broken(self.b)
        self.assertEqual(Issue.objects.get().state, IssueState.CONFIRMED)
        self.assertEqual(self.bot.edit_calls, 1)
        log = TelegramLogs.objects.get(payload__message_id=message_id)
        self.assertIsNone(log.sent_at)
        self.assertIn("Message to edit not found", log.last_error)
        self.assertFalse(AssetAlert.objects.exists())
        self.assertEqual(self.admin_messages(), [])
        self.broken(self.c)  # nothing left to edit
        self.assertEqual(self.bot.edit_calls, 1)

    @override_settings(TELEGRAM_ADMIN_CHAT_ID=ADMIN)
    def test_another_refused_edit_keeps_the_row_and_tells_the_admin_chat(self):
        self.new_lift_issue()
        self.bot.edit_error = BadRequest("Message can't be edited")
        self.broken(self.b)
        self.assertEqual(self.bot.edit_calls, 1)
        self.assertTrue(AssetAlert.objects.exists())
        self.assertEqual(len(self.admin_messages()), 1)

    def test_an_unreachable_telegram_is_retried_three_times_only(self):
        self.new_lift_issue()
        self.bot.edit_error = NetworkError("down")
        self.broken(self.b)
        self.assertEqual(self.bot.edit_calls, 3)
        self.assertEqual(Issue.objects.get().state, IssueState.CONFIRMED)

    def test_a_dead_broker_never_fails_a_write_and_the_next_change_queues_again(self):
        self.new_lift_issue()
        with (
            mock.patch(REDRAW, side_effect=BrokerError("redis://secret")) as publish,
            self.assertLogs("reporting.services.alerts", "ERROR") as logs,
        ):
            self.broken(self.b)
            self.broken(self.c)
        self.assertEqual(publish.call_count, 2)
        self.assertNotIn("redis://", "\n".join(logs.output))
        self.assertEqual(Vote.objects.count(), 2)

    def test_a_redraw_overtaken_by_a_newer_one_is_repeated(self):
        message_id = self.new_lift_issue()
        real_edit = self.bot.edit_message_text

        async def overtaken(**kwargs):
            if not self.bot.edits:
                # during the first edit, another redraw draws a newer state
                await AssetAlert.objects.aupdate(
                    version=F("version") + 1, drawn_version=F("version") + 1
                )
            await real_edit(**kwargs)

        self.publishes.clear()
        with mock.patch.object(self.bot, "edit_message_text", overtaken):
            self.broken(self.b)
        # the change's redraw, then one more because the older edit landed last
        self.assertEqual(self.publishes, [self.alert_for().pk] * 2)
        self.assertEqual([e["message_id"] for e in self.bot.edits], [message_id] * 2)
        alert = self.alert_for()
        self.assertEqual(alert.drawn_version, alert.version)
        self.assertEqual(
            buttons(self.shown(message_id))["Confirm"],
            f"fm:c:{alert.pk}:{alert.version}",
        )

    def test_changes_before_a_redraw_runs_queue_one(self):
        message_id = self.new_lift_issue()
        with mock.patch(REDRAW) as publish:
            self.broken(self.b)
            self.broken(self.c)
        self.assertEqual(publish.call_count, 1)
        self.assertEqual(self.bot.edits, [])
        redraw_asset_alert.apply(kwargs=publish.call_args.kwargs["kwargs"]).get()
        self.assertEqual(len(self.bot.edits), 1)
        self.assertIn("State: Broken, confirmed", self.shown(message_id)["text"])
        with mock.patch(REDRAW) as publish:
            self.works(self.b)
        self.assertEqual(publish.call_count, 1)


class MergeAndDeletionTests(ButtonTestCase):
    def test_a_merged_unit_moves_its_alerts_and_the_new_unit_one_offers_nothing(self):
        alert, unit = self.new_unit()
        lift_alert = AssetAlert.objects.get(trigger="NEW_LIFT_ISSUE")
        verify = buttons(self.shown(alert.message_id))["Verify"]
        self.write(faults.merge_units, unit.pk, self.lift.pk)
        alert.refresh_from_db()
        self.assertEqual((alert.asset_id, alert.unit_merged), (self.lift.pk, True))
        shown = self.shown(alert.message_id)
        self.assertIn("The added unit was merged into this one.", shown["text"])
        self.assertEqual(labels(shown), [])
        self.assertEqual(self.tap(verify, alert.message_id), asset_handlers.STALE)
        # the lift alert follows its issue to the unit that was kept
        lift_alert.refresh_from_db()
        self.assertEqual(lift_alert.asset_id, self.lift.pk)
        self.assertEqual(
            labels(self.shown(lift_alert.message_id)),
            ["Confirm", "Fixed, checked", "Dismiss"],
        )

    def test_a_merged_new_unit_alert_undoes_nothing(self):
        alert, unit = self.new_unit()
        self.press(alert.message_id, "Dismiss")
        self.press(alert.message_id, "Wrong report")
        self.write(faults.merge_units, unit.pk, self.lift.pk)
        alert.refresh_from_db()
        before = self.state()
        data = f"fm:u:{alert.pk}:{alert.version}"
        self.assertEqual(self.tap(data, alert.message_id), asset_handlers.STALE)
        self.assertEqual(self.state(), before)

    def test_a_unit_delete_takes_its_alerts(self):
        unit = make_unit(self.station, short_description="Lift Z")
        AssetAlert.objects.create(
            trigger="TEAM_MARK_CLAIM", asset=unit, chat_id=CHAT, message_id=1
        )
        unit.delete()
        self.assertFalse(AssetAlert.objects.exists())

    def test_a_moderators_account_delete_unlinks_the_alert_and_forgets_the_name(self):
        message_id = self.new_lift_issue()
        self.press(message_id, "Confirm")
        undo = buttons(self.shown(message_id))["Undo"]
        self.write(self.mod.delete)
        alert = self.alert_for()
        self.assertEqual((alert.done_by, alert.done_name), (None, ""))
        self.assert_refused(undo, message_id, user=MOD)

    def test_a_riders_account_delete_is_not_blocked(self):
        self.new_lift_issue()
        self.write(self.a.delete)
        self.assertFalse(User.objects.filter(pk=self.a.pk).exists())


class StartupTests(ButtonTestCase):
    def test_the_bot_takes_callback_queries(self):
        app = mock.MagicMock(name="ptb_application")
        app.initialize = mock.AsyncMock()
        app.start = mock.AsyncMock()
        app.bot.set_webhook = mock.AsyncMock()
        app.bot.get_my_commands = mock.AsyncMock(return_value=[])
        app.bot.set_my_commands = mock.AsyncMock()
        with (
            mock.patch("telegram_provider.apps.Application") as application_cls,
            mock.patch("telegram_provider.apps.ptb_application", None),
            mock.patch("telegram_provider.apps.httpx.AsyncClient"),
        ):
            builder = application_cls.builder.return_value
            builder.token.return_value.updater.return_value.build.return_value = app
            handler = tg_apps.ASGILifespanSignalHandler(app_config=SimpleNamespace())
            async_to_sync(handler.startup)()
        self.assertIn(
            "callback_query",
            app.bot.set_webhook.await_args.kwargs["allowed_updates"],
        )
        [registered] = [
            call.args[0]
            for call in app.add_handler.call_args_list
            if isinstance(call.args[0], CallbackQueryHandler)
        ]
        self.assertIs(registered.callback, asset_handlers.moderator_button)
        update = Update.de_json(real_update("fm:c:1:0", 5), None)
        self.assertTrue(registered.check_update(update))
        other = Update.de_json(real_update("something:else", 5), None)
        self.assertFalse(registered.check_update(other))

    def test_a_real_callback_query_acts(self):
        message_id = self.new_lift_issue()
        bot = mock.MagicMock(name="bot")
        bot.defaults = None
        bot.answer_callback_query = mock.AsyncMock(return_value=True)
        data = buttons(self.shown(message_id))["Confirm"]
        update = Update.de_json(real_update(data, message_id), bot)
        with self.captureOnCommitCallbacks(execute=True):
            async_to_sync(asset_handlers.moderator_button)(update, None)
        self.assertEqual(Vote.objects.get().user, self.mod)
        self.assertEqual(
            bot.answer_callback_query.await_args.kwargs["text"], asset_handlers.DONE
        )


def real_update(data: str, message_id: int) -> dict:
    """The webhook body of a tap, as Telegram sends it."""
    return {
        "update_id": 1,
        "callback_query": {
            "id": "42",
            "chat_instance": "1",
            "data": data,
            "from": {"id": MOD, "is_bot": False, "first_name": "Mod"},
            "message": {
                "message_id": message_id,
                "date": 1_765_000_000,
                "chat": {"id": CHAT_ID, "type": "supergroup", "title": "Mods"},
                "text": "New lift issue",
            },
        },
    }


@BUTTON_SETTINGS
class ConcurrentTapTests(Fakes, TransactionTestCase):
    """Two taps at once, each with its own database connection."""

    # keep the migrations' rows (flags, clearances) for the tests that follow
    serialized_rollback = True

    def setUp(self):
        FeatureFlag.objects.update_or_create(
            name=FeatureFlagType.ASSET_FAULTS, defaults={"enabled": True}
        )
        self.start_fakes()
        station = Station.objects.create(
            display_name="Kelana Jaya", location=Point(101.6, 3.1)
        )
        lift = make_unit(station, short_description="Lift A")
        rider = make_user("rider", datetime(2026, 11, 1))
        self.mods = [make_moderator("mod"), make_moderator("mod2")]
        self.link(self.mods[0], MOD)
        self.link(self.mods[1], MOD2)
        faults.report_problem(
            Writer.user(rider.pk), asset_id=lift.pk, client_key=uuid.uuid4()
        )
        self.alert = AssetAlert.objects.get()

    def deliver(self, user: int) -> str:
        query = self.query(f"fm:c:{self.alert.pk}:0", self.alert.message_id, user=user)
        async_to_sync(asset_handlers.moderator_button)(
            SimpleNamespace(callback_query=query), None
        )
        return query.answer.await_args.kwargs.get("text")

    def slow_clearance(self):
        real = faults.is_moderator

        def slowly(user_id):
            found = real(user_id)
            time.sleep(0.3)
            return found

        return mock.patch("reporting.services.faults.is_moderator", slowly)

    def test_the_same_tap_delivered_twice_writes_once(self):
        with self.slow_clearance():
            answers = race(partial(self.deliver, MOD), partial(self.deliver, MOD))
        self.assertEqual(
            sorted(answers), sorted([asset_handlers.DONE, asset_handlers.STALE])
        )
        self.assertEqual(Vote.all_objects.count(), 1)

    def test_two_moderators_at_once_write_once(self):
        with self.slow_clearance():
            answers = race(partial(self.deliver, MOD), partial(self.deliver, MOD2))
        self.assertEqual(
            sorted(answers), sorted([asset_handlers.DONE, asset_handlers.STALE])
        )
        self.assertEqual(Vote.all_objects.count(), 1)
