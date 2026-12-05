"""Station equipment fault tracking, package 1a-4: Telegram alerts to moderators.

`reporting/services/alerts.py` (`queue_alert`, `alert_text`) and the task
`reporting.tasks.send_moderator_alert` (build notes 8, product spec 7.10 and 9.1).
Nothing reaches the broker or Telegram: `apply_async` runs the task in this process
and `telegram_provider.utils.send_message` is replaced by a recording coroutine.
"""

import uuid
from datetime import datetime, timedelta
from functools import partial
from unittest import mock

from django.contrib.gis.geos import Point
from django.core.cache.backends.locmem import LocMemCache
from django.test import TestCase, override_settings
from django.utils import timezone
from kombu.exceptions import OperationalError
from telegram.error import InvalidToken

from operation.enums import AssetSource, AssetStatus, AssetType, StationLevel
from operation.models import Asset, Station
from reporting.enums import AssetReportError, IssueState
from reporting.models import Issue
from reporting.services import alerts, faults
from reporting.services.alerts import AlertTrigger
from reporting.services.faults import NewUnit, Writer
from reporting.tasks import send_moderator_alert, send_quiet_close_summary
from reporting.test_fault_services import make_unit, make_user, set_flag
from telegram_provider.models import TelegramLogs

CHAT = "-1001234567"
WEB = "https://web.test"
API = "https://api.test"
TOKEN = "123456:SECRET-bot-token"
ENQUEUE = "reporting.tasks.send_moderator_alert.apply_async"
ENQUEUE_SUMMARY = "reporting.tasks.send_quiet_close_summary.apply_async"
SEND = "telegram_provider.utils.send_message"
QUIET = "closed, not confirmed: nobody objected for 72 hours"
QUIET_STATE = "A rider says it works again, not confirmed"


def ago(hours: float) -> datetime:
    """Naive Kuala Lumpur time, like the database (`USE_TZ = False`)."""
    return timezone.now() - timedelta(hours=hours)


def links(unit: Asset) -> str:
    return (
        f'<a href="{WEB}/station/{unit.station_id}/unit/{unit.pk}">Unit page</a>'
        f" | "
        f'<a href="{API}/admin/operation/asset/{unit.pk}/change/">Django admin</a>'
    )


def message(headline: str, station: str, unit: str, state: str, tail: str) -> str:
    return (
        f"<b>{headline}</b>\nStation: {station}\nUnit: {unit}\nState: {state}\n{tail}"
    )


@override_settings(
    TELEGRAM_MODERATOR_CHAT_ID=CHAT,
    FRONTEND_BASE_URL=WEB,
    TELEGRAM_TLD=API,
    TELEGRAM_BOT_TOKEN=TOKEN,
)
class AlertTestCase(TestCase):
    """A station with a lift and an escalator and three established riders; the
    feature flag is on, the moderator chat set. Queued alerts run at once."""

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

    def setUp(self):
        self.sent: list[dict] = []
        self.send_result: object = object()  # a sent Message
        self.send_error: BaseException | None = None

        async def sender(chat_id, text, **kwargs):
            self.sent.append({"chat_id": chat_id, "text": text, **kwargs})
            if self.send_error is not None:
                raise self.send_error
            return self.send_result

        self.enqueued: list[dict] = []
        for patcher in (
            mock.patch(SEND, sender),
            mock.patch(
                ENQUEUE, side_effect=partial(self.run_task, send_moderator_alert)
            ),
            mock.patch(
                ENQUEUE_SUMMARY,
                side_effect=partial(self.run_task, send_quiet_close_summary),
            ),
            # a fresh dedupe store per test (local DEBUG uses DummyCache)
            mock.patch("reporting.tasks.cache", LocMemCache(str(uuid.uuid4()), {})),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_task(self, task, *, kwargs: dict, **options: object) -> None:
        self.enqueued.append({"task": task.name, "kwargs": kwargs, **options})
        task.apply(kwargs=kwargs).get()

    # -- helpers -------------------------------------------------------------------
    def broken(self, user, hours: float = 0, asset: Asset | None = None, **kw):
        with self.captureOnCommitCallbacks(execute=True):
            return faults.report_problem(
                Writer.user(user.pk),
                asset_id=(asset or self.lift).pk,
                client_key=uuid.uuid4(),
                now=ago(hours),
                **kw,
            )

    def works(self, user, hours: float = 0, asset: Asset | None = None):
        with self.captureOnCommitCallbacks(execute=True):
            return faults.report_working(
                Writer.user(user.pk),
                asset_id=(asset or self.lift).pk,
                client_key=uuid.uuid4(),
                now=ago(hours),
            )

    def texts(self) -> list[str]:
        return [s["text"] for s in self.sent]

    def headlines(self) -> list[str]:
        return [t.split("\n", 1)[0] for t in self.texts()]


class TriggerTests(AlertTestCase):
    def test_a_new_lift_issue_sends_one_message(self):
        result = self.broken(self.a, label_seen="L2-07")
        self.assertEqual(len(self.sent), 1)
        sent = self.sent[0]
        self.assertEqual(sent["chat_id"], CHAT)
        self.assertEqual(sent["parse_mode"], "HTML")
        self.assertTrue(sent["link_preview_options"].is_disabled)
        self.assertEqual(
            sent["text"],
            message(
                "New lift issue",
                "Kelana Jaya",
                "Lift A (Lift)",
                "Reported broken",
                links(self.lift),
            ),
        )
        # IDs only on the queue; nothing a rider typed in the message
        self.assertEqual(
            self.enqueued[0]["kwargs"],
            {
                "trigger": "NEW_LIFT_ISSUE",
                "asset_id": self.lift.pk,
                "issue_id": str(result.issue_id),
                "entry_id": None,
            },
        )
        self.assertNotIn("L2-07", sent["text"])

    def test_confirmations_and_escalators_send_nothing_more(self):
        self.broken(self.a, 1)
        self.broken(self.b, 0.5)  # a confirmation
        self.broken(self.a, 0.2)  # a repeat
        self.broken(self.c, asset=self.escalator, problem="STOPPED")
        self.assertEqual(self.headlines(), ["<b>New lift issue</b>"])

    def test_riders_closing_a_lift_breakdown(self):
        self.broken(self.a, 1)
        self.works(self.a, 0.5)
        self.assertEqual(
            self.texts()[1],
            message(
                "Riders closed a lift breakdown",
                "Kelana Jaya",
                "Lift A (Lift)",
                "The reporter says it works again",
                links(self.lift),
            ),
        )
        self.assertEqual(len(self.sent), 2)

    def test_a_rider_added_unit(self):
        Asset.objects.all().delete()
        with self.captureOnCommitCallbacks(execute=True):
            result = faults.report_problem(
                Writer.user(self.a.pk),
                new_unit=NewUnit(
                    station_id=self.station.pk,
                    kind=AssetType.LIFT,
                    levels=[StationLevel.CONCOURSE, StationLevel.PLATFORM],
                    location_hint="by the ticket machines",
                ),
                client_key=uuid.uuid4(),
                now=ago(0),
            )
        unit = Asset.objects.get(pk=result.asset_id)
        self.assertEqual(unit.short_description, "Ticket level to platform")
        self.assertEqual(
            self.texts(),
            [
                message(
                    "New lift issue",
                    "Kelana Jaya",
                    "Ticket level to platform (Lift)",
                    "Reported broken",
                    links(unit),
                ),
                message(
                    "Unit added by a rider",
                    "Kelana Jaya",
                    "Ticket level to platform (Lift)",
                    "Reported broken",
                    links(unit),
                ),
            ],
        )
        self.assertNotIn("ticket machines", "".join(self.texts()))

    def test_an_issue_marked_for_review(self):
        self.broken(self.a, 3)
        self.works(self.a, 2.5)
        result = self.broken(self.b, 1)  # within a day of the close
        self.assertTrue(Issue.objects.get(pk=result.issue_id).needs_review)
        self.assertEqual(
            self.headlines(),
            [
                "<b>New lift issue</b>",
                "<b>Riders closed a lift breakdown</b>",
                "<b>New lift issue</b>",
                "<b>Issue marked for review</b>",
            ],
        )
        self.assertEqual(
            self.texts()[3],
            message(
                "Issue marked for review",
                "Kelana Jaya",
                "Lift A (Lift)",
                "Reported broken",
                links(self.lift),
            ),
        )

    def test_works_on_a_team_marked_unit(self):
        Asset.objects.filter(pk=self.lift.pk).update(
            status=AssetStatus.UNDER_MAINTENANCE,
            status_changed_at=datetime(2026, 12, 1, 9, 0),
        )
        result = self.works(self.a)
        self.assertEqual(self.enqueued[0]["kwargs"]["entry_id"], result.entry_id)
        self.assertEqual(
            self.texts(),
            [
                message(
                    '"It works now" on a team-marked unit',
                    "Kelana Jaya",
                    "Lift A (Lift)",
                    "Under maintenance, marked by the MLPTF team, 1 Dec",
                    links(self.lift),
                )
            ],
        )

    def test_team_claims_alert_once_a_day_per_unit(self):
        Asset.objects.filter(pk__in=[self.lift.pk, self.escalator.pk]).update(
            status=AssetStatus.UNDER_MAINTENANCE
        )
        self.works(self.a)
        self.works(self.b)  # another rider, same unit, same day
        self.works(self.c, asset=self.escalator)
        self.assertEqual(len(self.enqueued), 3)
        self.assertEqual(
            [t.split("\n")[2] for t in self.texts()],
            ["Unit: Lift A (Lift)", "Unit: Escalator A (Escalator)"],
        )

    def test_the_state_is_the_units_current_label(self):
        self.broken(self.a, 1)
        self.broken(self.b, 0.5)
        issue = Issue.objects.get()
        text = alerts.alert_text(
            AlertTrigger.NEW_LIFT_ISSUE,
            asset_id=self.lift.pk,
            issue_id=issue.pk,
            entry_id=None,
        )
        self.assertIn("State: Broken, confirmed\n", text)
        Asset.objects.filter(pk=self.lift.pk).update(
            status=AssetStatus.UNDER_MAINTENANCE, status_changed_at=None
        )
        text = alerts.alert_text(
            AlertTrigger.NEW_LIFT_ISSUE,
            asset_id=self.lift.pk,
            issue_id=issue.pk,
            entry_id=None,
        )
        self.assertIn("State: Under maintenance, marked by the MLPTF team\n", text)


class ContentTests(AlertTestCase):
    def test_station_and_unit_text_are_escaped(self):
        Station.objects.filter(pk=self.station.pk).update(
            display_name="Bukit <b>Bintang</b> & Co"
        )
        Asset.objects.filter(pk=self.lift.pk).update(short_description="<i>L1</i> & 2")
        self.broken(self.a)
        text = self.texts()[0]
        self.assertIn("Station: Bukit &lt;b&gt;Bintang&lt;/b&gt; &amp; Co\n", text)
        self.assertIn("Unit: &lt;i&gt;L1&lt;/i&gt; &amp; 2 (Lift)\n", text)

    def test_no_admin_link_without_the_backend_address(self):
        Asset.objects.filter(pk=self.escalator.pk).update(
            source=AssetSource.RIDER, is_verified=False
        )
        page = (
            f'<a href="{WEB}/station/{self.station.pk}/unit/{self.escalator.pk}">'
            "Unit page</a>"
        )
        for tld in (None, ""):
            with self.subTest(tld=tld), self.settings(TELEGRAM_TLD=tld):
                self.assertEqual(
                    alerts.alert_text(
                        AlertTrigger.RIDER_ADDED_UNIT,
                        asset_id=self.escalator.pk,
                        issue_id=None,
                        entry_id=None,
                    ),
                    message(
                        "Unit added by a rider",
                        "Kelana Jaya",
                        "Escalator A (Escalator)",
                        "No current reports",
                        page,
                    ),
                )

    def test_a_unit_named_after_its_class_is_not_named_twice(self):
        Asset.objects.filter(pk=self.lift.pk).update(short_description="Lift")
        self.broken(self.a)
        self.assertIn("\nUnit: Lift\n", self.texts()[0])


class RereadTests(AlertTestCase):
    """The task reads the state when it runs: nothing left to say, nothing sent."""

    def test_an_undone_issue_sends_nothing(self):
        with self.captureOnCommitCallbacks() as queued:
            opened = faults.report_problem(
                Writer.user(self.a.pk),
                asset_id=self.lift.pk,
                client_key=uuid.uuid4(),
                now=ago(0.1),
            )
        faults.retract(Writer.user(self.a.pk), opened.entry_id, now=ago(0))
        self.assertEqual(Issue.objects.get().state, IssueState.DISMISSED)
        for callback in queued:
            callback()
        self.assertEqual(len(self.enqueued), 1)
        self.assertEqual(self.sent, [])

    def test_a_close_undone_sends_nothing(self):
        self.broken(self.a, 1)
        with self.captureOnCommitCallbacks() as queued:
            closed = faults.report_working(
                Writer.user(self.a.pk),
                asset_id=self.lift.pk,
                client_key=uuid.uuid4(),
                now=ago(0.1),
            )
        faults.retract(Writer.user(self.a.pk), closed.entry_id, now=ago(0))
        for callback in queued:
            callback()
        self.assertEqual(self.headlines(), ["<b>New lift issue</b>"])

    def test_a_team_claim_undone_or_a_mark_cleared_sends_nothing(self):
        Asset.objects.filter(pk=self.lift.pk).update(
            status=AssetStatus.UNDER_MAINTENANCE
        )
        with self.captureOnCommitCallbacks() as queued:
            claim = faults.report_working(
                Writer.user(self.a.pk),
                asset_id=self.lift.pk,
                client_key=uuid.uuid4(),
                now=ago(0.1),
            )
            other = faults.report_working(
                Writer.user(self.b.pk),
                asset_id=self.lift.pk,
                client_key=uuid.uuid4(),
                now=ago(0.1),
            )
        faults.retract(Writer.user(self.a.pk), claim.entry_id, now=ago(0))
        queued[0]()
        self.assertEqual(self.sent, [])
        Asset.objects.filter(pk=self.lift.pk).update(status=AssetStatus.IN_OPERATION)
        queued[1]()
        self.assertEqual(self.sent, [])
        self.assertIsNotNone(other.entry_id)

    def test_a_unit_gone_or_hidden_sends_nothing(self):
        Asset.objects.all().delete()
        with self.captureOnCommitCallbacks() as queued:
            added = faults.report_problem(
                Writer.user(self.a.pk),
                new_unit=NewUnit(station_id=self.station.pk, kind=AssetType.LIFT),
                client_key=uuid.uuid4(),
                now=ago(0.1),
            )
        faults.retract(Writer.user(self.a.pk), added.entry_id, now=ago(0))
        self.assertTrue(Asset.objects.get(pk=added.asset_id).is_hidden)
        for callback in queued:
            callback()
        for asset_id in (10**9, make_unit(self.station).pk):
            # gone; a team unit (or one verified since) has nothing to check
            send_moderator_alert.apply(
                kwargs={
                    "trigger": "RIDER_ADDED_UNIT",
                    "asset_id": asset_id,
                    "issue_id": None,
                    "entry_id": None,
                }
            ).get()
        self.assertEqual(len(self.enqueued), 2)
        self.assertEqual(self.sent, [])

    def test_each_alert_is_sent_once(self):
        result = self.broken(self.a, 1)
        again = {
            "trigger": "NEW_LIFT_ISSUE",
            "asset_id": self.lift.pk,
            "issue_id": str(result.issue_id),
            "entry_id": None,
        }
        self.assertFalse(send_moderator_alert.apply(kwargs=again).get())
        # a close undone and made again: one message for the issue
        closed = self.works(self.a, 0.2)
        faults.retract(Writer.user(self.a.pk), closed.entry_id, now=ago(0.1))
        self.works(self.a, 0)
        self.assertEqual(
            self.headlines(),
            ["<b>New lift issue</b>", "<b>Riders closed a lift breakdown</b>"],
        )


class SettingTests(AlertTestCase):
    def test_an_unset_chat_queues_nothing_sends_nothing_and_logs_nothing(self):
        kwargs = {
            "trigger": "NEW_LIFT_ISSUE",
            "asset_id": self.lift.pk,
            "issue_id": None,
            "entry_id": None,
        }
        with self.settings(TELEGRAM_MODERATOR_CHAT_ID=""):
            self.broken(self.a)
            self.assertEqual(self.enqueued, [])
            issue = Issue.objects.get()
            kwargs["issue_id"] = str(issue.pk)
            # set when queued, unset when the task runs
            self.assertFalse(send_moderator_alert.apply(kwargs=kwargs).get())
        self.assertEqual(self.sent, [])
        self.assertFalse(TelegramLogs.objects.exists())

    def test_the_tasks_are_bounded_and_paced(self):
        for task in (send_moderator_alert, send_quiet_close_summary):
            self.assertEqual(task.max_retries, 3)
            self.assertEqual(task.rate_limit, "15/m")


class FailureTests(AlertTestCase):
    def test_a_broker_error_is_swallowed_and_logged(self):
        with (
            mock.patch(
                ENQUEUE,
                side_effect=OperationalError(
                    "Error 111 connecting to valkey:6379. Connection refused."
                ),
            ),
            self.assertLogs("reporting.services.alerts", "ERROR") as logs,
        ):
            result = self.broken(self.a)
            alerts.queue_alert(
                AlertTrigger.NEW_LIFT_ISSUE,
                asset_id=self.lift.pk,
                issue_id=result.issue_id,
                entry_id=None,
            )
        self.assertEqual(Issue.objects.get().pk, result.issue_id)  # the write stands
        self.assertEqual(len(logs.output), 2)
        self.assertIn("OperationalError", logs.output[0])
        self.assertIn(str(self.lift.pk), logs.output[0])
        self.assertNotIn("valkey", "".join(logs.output))
        self.assertEqual(self.sent, [])

    def test_publishing_is_one_short_attempt(self):
        self.broken(self.a)
        options = self.enqueued[0]
        self.assertIs(options["retry"], False)
        transport = options["connection"].transport_options
        self.assertEqual(transport["max_retries"], 0)
        self.assertLessEqual(transport["socket_connect_timeout"], 1)
        self.assertLessEqual(transport["socket_timeout"], 1)

    def test_a_send_error_is_logged_without_its_text(self):
        self.send_error = InvalidToken(f"The token `{TOKEN}` was rejected.")
        with self.assertLogs("reporting.tasks", "ERROR") as logs:
            result = self.broken(self.a)
        self.assertEqual(result.error, None)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("InvalidToken", logs.output[0])
        self.assertNotIn("SECRET", "".join(logs.output))

    def test_a_dead_lettered_send_is_logged(self):
        self.send_result = None
        with self.assertLogs("reporting.tasks", "WARNING") as logs:
            self.broken(self.a)
        self.assertIn("dead-lettered", logs.output[0])


class BulkTests(AlertTestCase):
    def test_sweep_retract_all_and_merge_send_no_per_issue_alerts(self):
        # due a 72-hour close (an escalator: the sweep's summary lists lifts only)
        self.broken(self.a, 80, asset=self.escalator, problem="STOPPED")
        self.works(self.c, 79, asset=self.escalator)
        # retract all turns a review flag on (as in the 1a-2 bulk test)
        self.broken(self.a, 3)
        self.works(self.c, 2)
        self.broken(self.b, 1.5)
        self.works(make_user("e"), 1)
        rider_unit = make_unit(
            self.station, source=AssetSource.RIDER, is_verified=False
        )
        self.broken(self.c, 0.5, asset=rider_unit)
        self.enqueued.clear()
        self.sent.clear()
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(faults.sweep(), 1)
            faults.retract_all_by_user(self.b.pk)
            faults.merge_units(rider_unit.pk, self.lift.pk)
        self.assertTrue(Issue.objects.filter(needs_review=True).exists())
        self.assertFalse(Asset.objects.filter(pk=rider_unit.pk).exists())
        self.assertEqual(
            [e["task"] for e in self.enqueued],
            ["reporting.tasks.send_quiet_close_summary"],
        )
        self.assertEqual(self.sent, [])


class QuietCloseTests(AlertTestCase):
    """A lift issue closed by the 72-hour rule (a "works", then nobody objected) is
    the weakest close: moderators hear of it, once per issue."""

    def due(self, unit: Asset) -> None:
        problem = "STOPPED" if unit.asset_type == AssetType.ESCALATOR else ""
        self.broken(self.a, 80, asset=unit, problem=problem)
        self.works(self.c, 79, asset=unit)

    def sweep(self) -> int:
        self.sent.clear()
        self.enqueued.clear()
        with self.captureOnCommitCallbacks(execute=True):
            return faults.sweep()

    def test_a_quiet_close_inside_a_riders_write(self):
        self.due(self.lift)
        self.sent.clear()
        result = self.works(self.b)  # closes it first, then finds nothing open
        self.assertEqual(result.error, AssetReportError.CHANGED)
        self.assertEqual(
            self.texts(),
            [
                message(
                    f"Lift issue {QUIET}",
                    "Kelana Jaya",
                    "Lift A (Lift)",
                    QUIET_STATE,
                    links(self.lift),
                )
            ],
        )

    def test_a_broken_after_a_quiet_close_tells_both(self):
        self.due(self.lift)
        self.sent.clear()
        self.broken(self.b)
        self.assertEqual(
            self.headlines()[:2],
            [f"<b>Lift issue {QUIET}</b>", "<b>New lift issue</b>"],
        )
        self.assertIn("\nState: Reported broken\n", self.texts()[0])  # as it is now

    def test_one_summary_per_sweep_for_lifts_only(self):
        second = make_unit(self.station, short_description="Lift B")
        for unit in (second, self.escalator, self.lift):
            self.due(unit)
        self.assertEqual(self.sweep(), 3)
        self.assertEqual(len(self.enqueued), 1)
        self.assertEqual(
            self.texts(),
            [
                f"<b>2 lift issues {QUIET}</b>\n"
                f"Kelana Jaya, Lift A (Lift): {QUIET_STATE}\n"
                f"{links(self.lift)}\n"
                f"Kelana Jaya, Lift B (Lift): {QUIET_STATE}\n"
                f"{links(second)}"
            ],
        )
        # nothing more for the same closes
        self.assertFalse(
            send_quiet_close_summary.apply(kwargs=self.enqueued[0]["kwargs"]).get()
        )
        self.assertEqual(len(self.sent), 1)

    def test_the_summary_list_is_capped(self):
        second = make_unit(self.station, short_description="Lift B")
        for unit in (self.lift, second):
            self.due(unit)
        with mock.patch.object(alerts, "SUMMARY_LIMIT", 1):
            self.sweep()
        text = self.texts()[0]
        self.assertTrue(text.startswith(f"<b>2 lift issues {QUIET}</b>\n"), text)
        self.assertIn("Lift A (Lift)", text)
        self.assertNotIn("Lift B", text)
        self.assertTrue(text.endswith("\nand 1 more"), text)

    def test_a_sweep_closing_no_lift_sends_nothing(self):
        self.due(self.escalator)
        self.assertEqual(self.sweep(), 1)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.sweep(), 0)
        self.assertEqual(self.enqueued, [])  # nothing closed: nothing queued
