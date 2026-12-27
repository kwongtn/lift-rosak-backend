import argparse
import asyncio
import io
import os
import subprocess
import sys
from argparse import ArgumentError
from contextlib import ExitStack, contextmanager
from datetime import date, datetime, time, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch
from zoneinfo import ZoneInfo

from asgiref.sync import async_to_sync
from django.conf import settings
from django.test import SimpleTestCase, TestCase, override_settings
from PIL import ExifTags, Image
from telegram.constants import ReactionEmoji
from telegram.error import BadRequest

from common.enums import TemporaryMediaStatus, TemporaryMediaType
from common.models import User
from common.tests import HEIC_STUB, jpeg_with_gps
from incident.enums import SocialMediaLinkStatus
from incident.models import SocialMediaLink
from incident.services import IncidentServiceError, SocialMediaLinkWrite
from operation.enums import VehicleStatus
from operation.models import Line, Vehicle, VehicleLine, VehicleType
from spotting.enums import SpottingEventType, SpottingVehicleStatus
from spotting.models import Event
from telegram_provider.enums import MessageDirection
from telegram_provider.handlers import (
    approve,
    delete_link,
    error_handler,
    media,
    normalize_vehicle_number,
    spot,
    spotting_today,
    submit_link,
    vehicle_number_match_key,
)
from telegram_provider.models import TelegramLogs
from telegram_provider.parsers import link_parser, spotting_today_parser
from telegram_provider.tasks import cleanup_telegram_logs
from telegram_provider.test_media_reply import CHAT, RIDER, LineChatTestCase, _inbound
from telegram_provider.utils import (
    DEFAULT_SPOTTING_CUTOFF,
    PerChatRateLimiter,
    TelegramBotNotReady,
    effective_spotting_date,
    get_daily_updates,
    get_ptb_application,
    retry_on_error,
    send_message,
)


class TelegramProviderModelTests(TestCase):
    def test_telegram_logs_creation(self):
        log = TelegramLogs.objects.create(
            direction=MessageDirection.INBOUND,
            payload={
                "message": {"text": "/spot Set 40 KJ15", "from": {"id": 12345678}}
            },
        )
        self.assertIsNotNone(log.id)
        self.assertEqual(log.payload["message"]["from"]["id"], 12345678)

    def test_telegram_logs_audit_defaults(self):
        log = TelegramLogs.objects.create(
            direction=MessageDirection.OUTBOUND,
            payload={},
        )

        self.assertEqual(log.retry_count, 0)
        self.assertEqual(log.last_error, "")
        self.assertIsNone(log.sent_at)


class CleanupTelegramLogsTaskTests(TestCase):
    def test_cleanup_telegram_logs_deletes_old_records_and_keeps_recent(self):
        now = datetime.now()

        old_log = TelegramLogs.objects.create(
            direction=MessageDirection.INBOUND,
            payload={"message": {"text": "old message"}},
        )
        recent_log = TelegramLogs.objects.create(
            direction=MessageDirection.INBOUND,
            payload={"message": {"text": "recent message"}},
        )
        boundary_survivor_log = TelegramLogs.objects.create(
            direction=MessageDirection.INBOUND,
            payload={"message": {"text": "29 days old message"}},
        )

        TelegramLogs.objects.filter(id=old_log.id).update(
            created=now - timedelta(days=40)
        )
        TelegramLogs.objects.filter(id=boundary_survivor_log.id).update(
            created=now - timedelta(days=29)
        )

        cleanup_telegram_logs.apply()

        self.assertFalse(TelegramLogs.objects.filter(id=old_log.id).exists())
        self.assertTrue(TelegramLogs.objects.filter(id=recent_log.id).exists())
        self.assertTrue(
            TelegramLogs.objects.filter(id=boundary_survivor_log.id).exists()
        )

    def test_cleanup_telegram_logs_string_cleanup_days_typeerror(self):
        with override_settings(TELEGRAM_CLEANUP_DAYS="30"):
            with self.assertRaises(TypeError):
                cleanup_telegram_logs.apply(throw=True)


class TelegramSettingsEnvTests(SimpleTestCase):
    """settings.py is the single coercion point for the numeric Telegram env vars."""

    def _read(self, **env_overrides: str) -> str:
        env = {
            **{
                k: v
                for k, v in os.environ.items()
                if k not in ("TELEGRAM_CLEANUP_DAYS", "TELEGRAM_HTTPX_TIMEOUT")
            },
            "DJANGO_SETTINGS_MODULE": "rosak.settings",
            "SENTRY_DSN": "",
            **env_overrides,
        }
        code = (
            "from django.conf import settings as s; "
            "print(repr((s.TELEGRAM_CLEANUP_DAYS, s.TELEGRAM_HTTPX_TIMEOUT)))"
        )
        # A fresh interpreter: settings.py reads the environment at import time.
        return subprocess.run(
            [sys.executable, "-c", code],
            env=env,
            cwd=settings.BASE_DIR,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    def test_env_strings_are_coerced_to_numbers(self):
        out = self._read(TELEGRAM_CLEANUP_DAYS="7", TELEGRAM_HTTPX_TIMEOUT="2.5")
        self.assertEqual(out, "(7, 2.5)")

    def test_defaults_are_numbers(self):
        self.assertEqual(self._read(), "(30, 30.0)")


class EffectiveSpottingDateTests(TestCase):
    """Pure cutoff math for utils.effective_spotting_date."""

    def test_default_cutoff_before_3am_is_previous_day(self):
        self.assertEqual(
            effective_spotting_date(datetime(2026, 9, 24, 2, 59, 59)),
            date(2026, 9, 23),
        )

    def test_default_cutoff_at_3am_is_same_day(self):
        self.assertEqual(
            effective_spotting_date(datetime(2026, 9, 24, 3, 0)),
            date(2026, 9, 24),
        )

    def test_default_cutoff_after_3am_is_same_day(self):
        self.assertEqual(
            effective_spotting_date(datetime(2026, 9, 24, 12, 0)),
            date(2026, 9, 24),
        )

    def test_aware_datetime_uses_wall_clock_time(self):
        tz = ZoneInfo(settings.TIME_ZONE)
        self.assertEqual(
            effective_spotting_date(datetime(2026, 9, 24, 2, 59, tzinfo=tz)),
            date(2026, 9, 23),
        )
        self.assertEqual(
            effective_spotting_date(datetime(2026, 9, 24, 3, 0, tzinfo=tz)),
            date(2026, 9, 24),
        )

    def test_midnight_cutoff_uses_actual_date(self):
        for moment in (datetime(2026, 9, 24, 0, 0), datetime(2026, 9, 24, 23, 59)):
            with self.subTest(moment=moment):
                self.assertEqual(
                    effective_spotting_date(moment, time(0, 0)), date(2026, 9, 24)
                )

    def test_custom_cutoff_boundary(self):
        self.assertEqual(
            effective_spotting_date(datetime(2026, 9, 24, 4, 29), time(4, 30)),
            date(2026, 9, 23),
        )
        self.assertEqual(
            effective_spotting_date(datetime(2026, 9, 24, 4, 30), time(4, 30)),
            date(2026, 9, 24),
        )

    def test_crosses_month_and_year_boundaries(self):
        self.assertEqual(
            effective_spotting_date(datetime(2026, 10, 1, 1, 0)),
            date(2026, 9, 30),
        )
        self.assertEqual(
            effective_spotting_date(datetime(2026, 1, 1, 2, 0)),
            date(2025, 12, 31),
        )

    def test_default_constant_is_3am(self):
        self.assertEqual(DEFAULT_SPOTTING_CUTOFF, time(3, 0))


class SpottingTodayHandlerTests(TestCase):
    def setUp(self):
        self.line = Line.objects.create(
            code="KJL",
            display_name="Kelana Jaya Line",
            display_color="#FF0000",
            telegram_channel_id="123456",
        )
        self.effective_date = date(2026, 9, 23)

    def _make_update(self, text):
        update = MagicMock()
        update.message = MagicMock()
        update.message.text = text
        update.message.reply_html = AsyncMock()
        update.effective_chat.id = 123456
        return update

    def _make_context(self, args):
        context = MagicMock()
        context.args = args
        return context

    @patch("telegram_provider.handlers.effective_spotting_date")
    @patch("telegram_provider.handlers.get_daily_updates")
    @patch("telegram_provider.handlers.Line")
    def test_spotting_today_no_date_arg(
        self, mock_line_model, mock_get_daily_updates, mock_effective_date
    ):
        # spotting_today opens with a real async-ORM Line lookup, which cannot
        # see TestCase's transaction from its worker thread — stub it so the
        # handler proceeds past the channel resolution deterministically.
        mock_line_model.objects.filter.return_value.afirst = AsyncMock(
            return_value=self.line
        )
        mock_get_daily_updates.return_value = "Stats for today"
        mock_effective_date.return_value = self.effective_date

        asyncio.run(
            spotting_today(self._make_update("/spotting_today"), self._make_context([]))
        )

        mock_effective_date.assert_called_once()
        called_now, called_cutoff = mock_effective_date.call_args.args
        self.assertEqual(called_cutoff, time(3, 0))
        self.assertEqual(called_now.tzinfo, ZoneInfo(settings.TIME_ZONE))
        mock_get_daily_updates.assert_called_once_with(
            line_id=self.line.id,
            spotting_date=self.effective_date,
            include_not_in_service=False,
        )

    @patch("telegram_provider.handlers.effective_spotting_date")
    @patch("telegram_provider.handlers.get_daily_updates")
    @patch("telegram_provider.handlers.Line")
    def test_spotting_today_valid_date_arg(
        self, mock_line_model, mock_get_daily_updates, mock_effective_date
    ):
        # Same async-ORM Line-lookup stub as above (TestCase transaction is
        # invisible to the handler's worker thread).
        mock_line_model.objects.filter.return_value.afirst = AsyncMock(
            return_value=self.line
        )
        mock_get_daily_updates.return_value = "Stats for 2026-08-17"

        asyncio.run(
            spotting_today(
                self._make_update("/spotting_today 2026-08-17"),
                self._make_context(["2026-08-17"]),
            )
        )

        mock_effective_date.assert_not_called()
        mock_get_daily_updates.assert_called_once_with(
            line_id=self.line.id,
            spotting_date=date(2026, 8, 17),
            include_not_in_service=False,
        )

    @patch("telegram_provider.handlers.effective_spotting_date")
    @patch("telegram_provider.handlers.get_daily_updates")
    @patch("telegram_provider.handlers.Line")
    def test_spotting_today_include_not_in_service_flag(
        self, mock_line_model, mock_get_daily_updates, mock_effective_date
    ):
        mock_line_model.objects.filter.return_value.afirst = AsyncMock(
            return_value=self.line
        )
        mock_get_daily_updates.return_value = "Stats incl. out-of-service"

        asyncio.run(
            spotting_today(
                self._make_update(
                    "/spotting_today --include-not-in-service 2026-08-17"
                ),
                self._make_context(["--include-not-in-service", "2026-08-17"]),
            )
        )

        mock_get_daily_updates.assert_called_once_with(
            line_id=self.line.id,
            spotting_date=date(2026, 8, 17),
            include_not_in_service=True,
        )

    @patch("telegram_provider.handlers.effective_spotting_date")
    @patch("telegram_provider.handlers.get_daily_updates")
    @patch("telegram_provider.handlers.Line")
    def test_spotting_today_use_actual_date_flag(
        self, mock_line_model, mock_get_daily_updates, mock_effective_date
    ):
        mock_line_model.objects.filter.return_value.afirst = AsyncMock(
            return_value=self.line
        )
        mock_effective_date.return_value = date(2026, 9, 24)

        asyncio.run(
            spotting_today(
                self._make_update("/spotting_today --use-actual-date"),
                self._make_context(["--use-actual-date"]),
            )
        )

        mock_effective_date.assert_called_once()
        self.assertEqual(mock_effective_date.call_args.args[1], time(0, 0))
        mock_get_daily_updates.assert_called_once_with(
            line_id=self.line.id,
            spotting_date=date(2026, 9, 24),
            include_not_in_service=False,
        )

    @patch("telegram_provider.handlers.effective_spotting_date")
    @patch("telegram_provider.handlers.get_daily_updates")
    @patch("telegram_provider.handlers.Line")
    def test_spotting_today_custom_cutoff_flag(
        self, mock_line_model, mock_get_daily_updates, mock_effective_date
    ):
        mock_line_model.objects.filter.return_value.afirst = AsyncMock(
            return_value=self.line
        )
        mock_effective_date.return_value = date(2026, 9, 23)

        asyncio.run(
            spotting_today(
                self._make_update("/spotting_today --cutoff=0430"),
                self._make_context(["--cutoff=0430"]),
            )
        )

        mock_effective_date.assert_called_once()
        self.assertEqual(mock_effective_date.call_args.args[1], time(4, 30))
        mock_get_daily_updates.assert_called_once_with(
            line_id=self.line.id,
            spotting_date=date(2026, 9, 23),
            include_not_in_service=False,
        )

    @patch("telegram_provider.handlers.effective_spotting_date")
    @patch("telegram_provider.handlers.get_daily_updates")
    @patch("telegram_provider.handlers.Line")
    def test_spotting_today_explicit_date_ignores_cutoff_flag(
        self, mock_line_model, mock_get_daily_updates, mock_effective_date
    ):
        mock_line_model.objects.filter.return_value.afirst = AsyncMock(
            return_value=self.line
        )

        asyncio.run(
            spotting_today(
                self._make_update("/spotting_today --cutoff=0430 2026-08-17"),
                self._make_context(["--cutoff=0430", "2026-08-17"]),
            )
        )

        mock_effective_date.assert_not_called()
        mock_get_daily_updates.assert_called_once_with(
            line_id=self.line.id,
            spotting_date=date(2026, 8, 17),
            include_not_in_service=False,
        )

    @patch("telegram_provider.handlers.effective_spotting_date")
    @patch("telegram_provider.handlers.get_daily_updates")
    @patch("telegram_provider.handlers.Line")
    def test_spotting_today_cutoff_and_use_actual_date_mutually_exclusive(
        self, mock_line_model, mock_get_daily_updates, mock_effective_date
    ):
        mock_line_model.objects.filter.return_value.afirst = AsyncMock(
            return_value=self.line
        )
        update = self._make_update("/spotting_today --use-actual-date --cutoff=0430")

        asyncio.run(
            spotting_today(
                update, self._make_context(["--use-actual-date", "--cutoff=0430"])
            )
        )

        mock_effective_date.assert_not_called()
        mock_get_daily_updates.assert_not_called()
        update.message.reply_html.assert_awaited_once()
        self.assertIn(
            "not allowed with", update.message.reply_html.await_args.kwargs["text"]
        )

    @patch("telegram_provider.handlers.effective_spotting_date")
    @patch("telegram_provider.handlers.get_daily_updates")
    @patch("telegram_provider.handlers.Line")
    def test_spotting_today_invalid_cutoff_replies_error(
        self, mock_line_model, mock_get_daily_updates, mock_effective_date
    ):
        mock_line_model.objects.filter.return_value.afirst = AsyncMock(
            return_value=self.line
        )
        update = self._make_update("/spotting_today --cutoff=9999")

        asyncio.run(spotting_today(update, self._make_context(["--cutoff=9999"])))

        mock_effective_date.assert_not_called()
        mock_get_daily_updates.assert_not_called()
        update.message.reply_html.assert_awaited_once()
        self.assertIn(
            "Invalid cutoff time", update.message.reply_html.await_args.kwargs["text"]
        )

    @patch("telegram_provider.handlers.effective_spotting_date")
    @patch("telegram_provider.handlers.get_daily_updates")
    @patch("telegram_provider.handlers.Line")
    def test_spotting_today_invalid_date_arg(
        self, mock_line_model, mock_get_daily_updates, mock_effective_date
    ):
        # Same async-ORM Line-lookup stub as above (TestCase transaction is
        # invisible to the handler's worker thread).
        mock_line_model.objects.filter.return_value.afirst = AsyncMock(
            return_value=self.line
        )
        update = self._make_update("/spotting_today invalid-date")

        asyncio.run(spotting_today(update, self._make_context(["invalid-date"])))

        mock_effective_date.assert_not_called()
        mock_get_daily_updates.assert_not_called()
        update.message.reply_html.assert_awaited_once_with(
            text="Invalid date format. Please use yyyy-mm-dd format (e.g., 2026-08-17)"
        )


class GetDailyUpdatesTests(TestCase):
    """Real-DB coverage for utils.get_daily_updates' out-of-service exclusion.

    Regression for the stale ``VehicleStatus.NOT_IN_SERVICE`` reference: the
    operation enum names the status ``OUT_OF_SERVICE``, so the default digest
    path used to raise AttributeError instead of rendering.
    """

    def setUp(self):
        self.line = Line.objects.create(
            code="KJL",
            display_name="Kelana Jaya Line",
            display_color="#FF0000",
            telegram_channel_id="123456",
        )
        vehicle_type = VehicleType.objects.create(display_name="Innovia Metro 300")
        self.vehicle = Vehicle.objects.create(
            identification_no="Set 40",
            vehicle_type=vehicle_type,
            status=VehicleStatus.OUT_OF_SERVICE,
        )
        VehicleLine.objects.create(vehicle=self.vehicle, line=self.line)

    def test_default_excludes_out_of_service_vehicle(self):
        output = get_daily_updates(line_id=self.line.id)

        self.assertNotIn("Set 40", output)
        self.assertIn("Not Spotted", output)

    def test_include_not_in_service_lists_out_of_service_vehicle(self):
        output = get_daily_updates(line_id=self.line.id, include_not_in_service=True)

        self.assertIn("Set 40", output)

    def test_heading_is_the_requested_spotting_date(self):
        # The heading used to print date.today() whatever date was asked for.
        output = get_daily_updates(
            line_id=self.line.id, spotting_date=date(2026, 8, 17)
        )

        self.assertTrue(output.startswith("<b><u>2026-08-17</u></b>"))

    def test_without_a_window_events_are_picked_by_spotting_date(self):
        # /spotting_today relies on this: when it was submitted must not matter.
        event = Event.objects.create(
            reporter=User.objects.create(firebase_id="digest-spotter"),
            vehicle=self.vehicle,
            type=SpottingEventType.JUST_SPOTTING,
            status=SpottingVehicleStatus.IN_SERVICE,
            spotting_date=date(2026, 8, 17),
        )
        Event.objects.filter(pk=event.pk).update(created=datetime(2026, 8, 20, 12, 0))

        on_spotting_date = get_daily_updates(
            line_id=self.line.id,
            spotting_date=date(2026, 8, 17),
            include_not_in_service=True,
        )
        on_created_date = get_daily_updates(
            line_id=self.line.id,
            spotting_date=date(2026, 8, 20),
            include_not_in_service=True,
        )

        self.assertIn("<u>Spotted Today, to review</u>\nSet 40\n", on_spotting_date)
        self.assertIn("<u>Not Spotted</u>\nSet 40\n", on_created_date)


class PerChatRateLimiterTests(TestCase):
    """Sliding-window limiter: default budget, per-chat isolation, rollover."""

    def test_allows_exactly_max_per_window_then_throttles(self):
        limiter = PerChatRateLimiter()

        for _ in range(30):
            self.assertEqual(limiter.acquire("chat-a"), 0.0)

        self.assertGreater(limiter.acquire("chat-a"), 0.0)

    def test_per_chat_isolation(self):
        limiter = PerChatRateLimiter()

        for _ in range(30):
            limiter.acquire("chat-a")

        self.assertEqual(limiter.acquire("chat-b"), 0.0)

    def test_window_rollover_reopens_slots(self):
        limiter = PerChatRateLimiter()
        clock = {"now": 1000.0}

        def fake_monotonic():
            return clock["now"]

        with patch(
            "telegram_provider.utils.time.monotonic", side_effect=fake_monotonic
        ):
            for _ in range(30):
                self.assertEqual(limiter.acquire("chat-c"), 0.0)
            self.assertGreater(limiter.acquire("chat-c"), 0.0)

            clock["now"] = 1002.0

            self.assertEqual(limiter.acquire("chat-c"), 0.0)


class RetryOnErrorTests(TestCase):
    """Pure-async retry helper, each coroutine driven via asyncio.run().

    Deliberately NOT unittest.IsolatedAsyncioTestCase: its instances hold a
    _contextvars.Context, which Django's --parallel runner cannot pickle
    when distributing subsuites to workers. asyncio.run() still awaits each
    coroutine to completion, so every assertion genuinely executes (unlike
    bare ``async def`` methods under TestCase, which the runner never
    awaits).
    """

    def test_success_on_first_attempt_returns_value_without_sleep(self):
        source = MagicMock()
        source.method = AsyncMock(return_value="ok")

        with patch(
            "telegram_provider.utils.asyncio.sleep", new_callable=AsyncMock
        ) as mock_sleep:
            result = asyncio.run(retry_on_error(source, "method", "arg1", kwarg1="v1"))

        self.assertEqual(result, "ok")
        source.method.assert_awaited_once_with("arg1", kwarg1="v1")
        mock_sleep.assert_not_awaited()

    def test_transient_failures_retry_with_backoff_then_succeed(self):
        source = MagicMock()
        source.method = AsyncMock(
            side_effect=[
                RuntimeError("transient-1"),
                RuntimeError("transient-2"),
                "recovered",
            ]
        )

        with patch(
            "telegram_provider.utils.asyncio.sleep", new_callable=AsyncMock
        ) as mock_sleep:
            result = asyncio.run(
                retry_on_error(source, "method", max_retries=3, backoff_base=2.0)
            )

        self.assertEqual(result, "recovered")
        self.assertEqual(mock_sleep.await_args_list, [call(2.0), call(4.0)])

    def test_exhaustion_reraises_last_exception(self):
        source = MagicMock()
        source.method = AsyncMock(side_effect=ValueError("boom"))

        with patch("telegram_provider.utils.asyncio.sleep", new_callable=AsyncMock):
            with self.assertRaises(ValueError):
                asyncio.run(retry_on_error(source, "method", max_retries=3))

        self.assertEqual(source.method.await_count, 3)

    def test_react_not_found_bad_request_returns_none_immediately(self):
        source = MagicMock()
        source.set_reaction = AsyncMock(
            side_effect=BadRequest("Message to react not found")
        )

        with patch(
            "telegram_provider.utils.asyncio.sleep", new_callable=AsyncMock
        ) as mock_sleep:
            result = asyncio.run(retry_on_error(source, "set_reaction"))

        self.assertIsNone(result)
        source.set_reaction.assert_awaited_once()
        mock_sleep.assert_not_awaited()

    def test_none_source_returns_none_without_calling(self):
        result = asyncio.run(retry_on_error(None, "method"))

        self.assertIsNone(result)


class GetPtbApplicationTests(SimpleTestCase):
    """The lazily built PTB app is cached per event loop, not per process."""

    @contextmanager
    def _lazy_build(self):
        # A fresh MagicMock per build() so separate builds are distinguishable.
        def build_app():
            app = MagicMock(name="ptb_application")
            app.initialize = AsyncMock()
            app.start = AsyncMock()
            return app

        builder = MagicMock(name="builder")
        builder.token.return_value.updater.return_value.build.side_effect = build_app
        with (
            override_settings(TELEGRAM_BOT_TOKEN="123:fake"),
            patch("telegram_provider.apps.ptb_application", None),
            patch("telegram_provider.utils._lazy_application", None),
            patch("telegram.ext.Application.builder", return_value=builder),
        ):
            yield builder.token.return_value.updater.return_value.build

    def test_reuses_the_lazy_app_within_one_event_loop(self):
        async def fetch_twice():
            return await get_ptb_application(), await get_ptb_application()

        with self._lazy_build() as build:
            first, second = asyncio.run(fetch_twice())

        self.assertIs(first, second)
        self.assertEqual(build.call_count, 1)

    def test_rebuilds_the_lazy_app_on_a_new_event_loop(self):
        # Regression: async_to_sync gives every Celery send a fresh loop, and a
        # process-wide cache handed later sends an app bound to a closed loop.
        with self._lazy_build() as build:
            first = async_to_sync(get_ptb_application)()
            second = async_to_sync(get_ptb_application)()

        self.assertIsNot(first, second)
        self.assertEqual(build.call_count, 2)
        second.start.assert_awaited_once()

    def test_prefers_the_asgi_lifespan_app(self):
        lifespan_app = MagicMock(name="lifespan_app")

        with (
            self._lazy_build() as build,
            patch("telegram_provider.apps.ptb_application", lifespan_app),
        ):
            self.assertIs(asyncio.run(get_ptb_application()), lifespan_app)

        build.assert_not_called()


class SendMessageTests(TestCase):
    """Governed egress end-to-end with the DB layer mocked out.

    TestCase (not IsolatedAsyncioTestCase): the latter's instances hold a
    _contextvars.Context, which Django's --parallel runner cannot pickle
    when distributing subsuites to workers. asyncio.run() still awaits
    each coroutine to completion, so every assertion genuinely executes.
    The async-ORM writes are mocked (``acreate``/``asave``), so no real
    rows are written and no table truncation is needed.
    """

    def _fake_app(self, send_side_effect=None, send_return_value=None):
        fake_app = MagicMock(name="ptb_application")
        fake_app.bot.send_message = AsyncMock(
            side_effect=send_side_effect, return_value=send_return_value
        )
        return fake_app

    @staticmethod
    def _log():
        # Model-default seed: an unset MagicMock attr auto-creates a child
        # mock on read, which would break assertIsNone(sent_at).
        log = MagicMock(name="audit_log")
        log.asave = AsyncMock()
        log.sent_at = None
        log.retry_count = 0
        log.last_error = ""
        # A real dict so the return_log stamping is observable; a bare
        # MagicMock would swallow the __setitem__ and assert nothing.
        log.payload = {}
        return log

    def test_success_writes_single_outbound_audit_row_and_returns_message(self):
        sentinel_message = MagicMock(name="sent_message")
        fake_app = self._fake_app(send_return_value=sentinel_message)
        log = self._log()

        with (
            patch(
                "telegram_provider.utils.get_ptb_application",
                new_callable=AsyncMock,
                return_value=fake_app,
            ),
            patch(
                "telegram_provider.utils.TelegramLogs.objects.acreate",
                new_callable=AsyncMock,
                return_value=log,
            ) as mock_acreate,
            patch("telegram_provider.utils.asyncio.sleep", new_callable=AsyncMock),
        ):
            result = asyncio.run(send_message("111001", "hello world"))

        self.assertIs(result, sentinel_message)
        self.assertIsNotNone(log.sent_at)
        self.assertEqual(log.retry_count, 0)
        log.asave.assert_awaited_once()
        mock_acreate.assert_awaited_once()
        acreate_kwargs = mock_acreate.await_args.kwargs
        self.assertEqual(acreate_kwargs["direction"], MessageDirection.OUTBOUND)
        self.assertEqual(acreate_kwargs["payload"]["chat_id"], "111001")
        self.assertEqual(acreate_kwargs["payload"]["text"], "hello world")
        fake_app.bot.send_message.assert_awaited_once_with(
            chat_id="111001", text="hello world"
        )

    def test_transient_failures_stamp_retry_count_and_sent_at(self):
        sentinel_message = MagicMock(name="sent_message")
        fake_app = self._fake_app(
            send_side_effect=[
                RuntimeError("flap-1"),
                RuntimeError("flap-2"),
                sentinel_message,
            ]
        )
        log = self._log()

        with (
            patch(
                "telegram_provider.utils.get_ptb_application",
                new_callable=AsyncMock,
                return_value=fake_app,
            ),
            patch(
                "telegram_provider.utils.TelegramLogs.objects.acreate",
                new_callable=AsyncMock,
                return_value=log,
            ),
            patch("telegram_provider.utils.asyncio.sleep", new_callable=AsyncMock),
        ):
            result = asyncio.run(send_message("111002", "retry me"))

        self.assertIs(result, sentinel_message)
        self.assertEqual(log.retry_count, 2)
        self.assertIsNotNone(log.sent_at)
        # One asave per attempt-state change: two failures + final success.
        self.assertEqual(log.asave.await_count, 3)
        self.assertEqual(fake_app.bot.send_message.await_count, 3)

    def test_permanent_failure_dead_letters_row_and_notifies_admin(self):
        fake_app = self._fake_app(send_side_effect=RuntimeError("down"))
        log = self._log()

        with override_settings(TELEGRAM_ADMIN_CHAT_ID="999"):
            with (
                patch(
                    "telegram_provider.utils.get_ptb_application",
                    new_callable=AsyncMock,
                    return_value=fake_app,
                ),
                patch(
                    "telegram_provider.utils.TelegramLogs.objects.acreate",
                    new_callable=AsyncMock,
                    return_value=log,
                ),
                patch("telegram_provider.utils.asyncio.sleep", new_callable=AsyncMock),
            ):
                result = asyncio.run(send_message("111003", "doomed"))

        self.assertIsNone(result)
        self.assertIsNone(log.sent_at)
        self.assertEqual(log.retry_count, 3)
        self.assertNotEqual(log.last_error, "")
        # One asave per failed attempt — the dead-letter state.
        self.assertEqual(log.asave.await_count, 3)
        # 3 delivery attempts + 1 best-effort admin ping.
        self.assertEqual(fake_app.bot.send_message.await_count, 4)
        admin_call = fake_app.bot.send_message.await_args_list[-1]
        self.assertEqual(admin_call.kwargs["chat_id"], "999")
        self.assertIn("[rosak]", admin_call.kwargs["text"])

    def test_permanent_failure_skips_admin_notify_when_chat_id_empty(self):
        fake_app = self._fake_app(send_side_effect=RuntimeError("down"))
        log = self._log()

        with override_settings(TELEGRAM_ADMIN_CHAT_ID=""):
            with (
                patch(
                    "telegram_provider.utils.get_ptb_application",
                    new_callable=AsyncMock,
                    return_value=fake_app,
                ),
                patch(
                    "telegram_provider.utils.TelegramLogs.objects.acreate",
                    new_callable=AsyncMock,
                    return_value=log,
                ),
                patch("telegram_provider.utils.asyncio.sleep", new_callable=AsyncMock),
            ):
                result = asyncio.run(send_message("111004", "doomed quietly"))

        self.assertIsNone(result)
        # Only the 3 delivery attempts — no admin ping.
        self.assertEqual(fake_app.bot.send_message.await_count, 3)
        for delivery_call in fake_app.bot.send_message.await_args_list:
            self.assertNotEqual(delivery_call.kwargs["chat_id"], "999")

    def test_bot_not_ready_raises_without_creating_audit_row(self):
        log = self._log()

        with (
            patch(
                "telegram_provider.utils.get_ptb_application",
                new_callable=AsyncMock,
                side_effect=TelegramBotNotReady("no token"),
            ),
            patch(
                "telegram_provider.utils.TelegramLogs.objects.acreate",
                new_callable=AsyncMock,
                return_value=log,
            ) as mock_acreate,
        ):
            with self.assertRaises(TelegramBotNotReady):
                asyncio.run(send_message("111005", "never sent"))

        mock_acreate.assert_not_awaited()

    def test_return_log_stamps_the_sent_message_and_returns_the_pair(self):
        sentinel_message = MagicMock(name="sent_message")
        sentinel_message.message_id = 4242
        sentinel_message.chat.id = -100999
        fake_app = self._fake_app(send_return_value=sentinel_message)
        log = self._log()

        with (
            patch(
                "telegram_provider.utils.get_ptb_application",
                new_callable=AsyncMock,
                return_value=fake_app,
            ),
            patch(
                "telegram_provider.utils.TelegramLogs.objects.acreate",
                new_callable=AsyncMock,
                return_value=log,
            ) as mock_acreate,
            patch("telegram_provider.utils.asyncio.sleep", new_callable=AsyncMock),
        ):
            result = asyncio.run(
                send_message("111006", "approve me", parse_mode="HTML", return_log=True)
            )

        message, returned_log = result
        self.assertIs(message, sentinel_message)
        self.assertIs(returned_log, log)
        # The stamp is what handlers.approve's reply lookup matches on: the
        # same payload["message"] shape an inbound /submit_link log carries.
        self.assertEqual(
            log.payload["message"], {"message_id": 4242, "chat": {"id": -100999}}
        )
        self.assertIsNotNone(log.sent_at)
        # return_log is consumed by send_message itself: never forwarded to
        # PTB, never written into the audited payload.
        fake_app.bot.send_message.assert_awaited_once_with(
            chat_id="111006", text="approve me", parse_mode="HTML"
        )
        self.assertNotIn("return_log", mock_acreate.await_args.kwargs["payload"])

    def test_default_path_returns_the_bare_message_and_stamps_nothing(self):
        sentinel_message = MagicMock(name="sent_message")
        fake_app = self._fake_app(send_return_value=sentinel_message)
        log = self._log()

        with (
            patch(
                "telegram_provider.utils.get_ptb_application",
                new_callable=AsyncMock,
                return_value=fake_app,
            ),
            patch(
                "telegram_provider.utils.TelegramLogs.objects.acreate",
                new_callable=AsyncMock,
                return_value=log,
            ),
            patch("telegram_provider.utils.asyncio.sleep", new_callable=AsyncMock),
        ):
            result = asyncio.run(send_message("111007", "plain send"))

        # Unchanged for every existing caller: a Message, not a tuple.
        self.assertIs(result, sentinel_message)
        self.assertNotIn("message", log.payload)

    def test_return_log_on_a_dead_lettered_send_still_returns_none(self):
        fake_app = self._fake_app(send_side_effect=RuntimeError("down"))
        log = self._log()

        with override_settings(TELEGRAM_ADMIN_CHAT_ID=""):
            with (
                patch(
                    "telegram_provider.utils.get_ptb_application",
                    new_callable=AsyncMock,
                    return_value=fake_app,
                ),
                patch(
                    "telegram_provider.utils.TelegramLogs.objects.acreate",
                    new_callable=AsyncMock,
                    return_value=log,
                ),
                patch("telegram_provider.utils.asyncio.sleep", new_callable=AsyncMock),
            ):
                result = asyncio.run(
                    send_message("111008", "undeliverable", return_log=True)
                )

        # A partial message must never look like a delivered one to a caller
        # that is about to build a join row out of it.
        self.assertIsNone(result)
        self.assertNotIn("message", log.payload)


class ErrorHandlerTests(TestCase):
    """Admin notification branch of the PTB error handler.

    Touches no DB — ``send_message`` is mocked — so no table truncation
    is needed. Coroutines are driven via asyncio.run() under plain
    TestCase so instances stay picklable under --parallel.
    """

    def _error_with_traceback(self):
        try:
            raise ValueError("kaboom")
        except ValueError as exc:
            return exc

    def _make_update_and_context(self):
        # Plain object exercises the non-Update branch (handler uses str(update)).
        update = object()
        context = SimpleNamespace(
            error=self._error_with_traceback(), chat_data={}, user_data={}
        )
        return update, context

    def test_notifies_admin_chat_with_html_parse_mode(self):
        update, context = self._make_update_and_context()

        with override_settings(TELEGRAM_ADMIN_CHAT_ID="999"):
            with patch(
                "telegram_provider.handlers.send_message", new_callable=AsyncMock
            ) as mock_send:
                asyncio.run(error_handler(update, context))

        mock_send.assert_awaited_once()
        sent_kwargs = mock_send.await_args.kwargs
        self.assertEqual(sent_kwargs["chat_id"], "999")
        self.assertEqual(sent_kwargs["parse_mode"], "HTML")
        self.assertIn("kaboom", sent_kwargs["text"])

    def test_sends_nothing_when_admin_chat_id_unset(self):
        update, context = self._make_update_and_context()

        with override_settings(TELEGRAM_ADMIN_CHAT_ID=""):
            with patch(
                "telegram_provider.handlers.send_message", new_callable=AsyncMock
            ) as mock_send:
                asyncio.run(error_handler(update, context))

        mock_send.assert_not_awaited()


@patch("telegram_provider.handlers.account_enabled", AsyncMock(return_value=True))
class LinkHandlerTests(TestCase):
    """Coverage for /link (submit_link) and /deletelink (delete_link) handlers.

    Plain TestCase (not IsolatedAsyncioTestCase): its instances hold a
    _contextvars.Context which Django's --parallel runner cannot pickle.
    Coroutines are driven via asyncio.run() so every assertion executes.

    The handlers perform several async-ORM lookups (User, Line, Vehicle,
    StationLine, TelegramLogs, TelegramSocialMediaLinkLog) that would hit a
    separate connection invisible to the TestCase transaction, so each model
    class is patched and its queryset methods stubbed with AsyncMock —
    mirroring the SpottingTodayHandlerTests pattern. The incident services are
    stubbed with AsyncMock so no real rows are written.
    """

    def setUp(self):
        self.line = MagicMock(name="line")
        self.line.id = 42
        self.vehicle = MagicMock(name="vehicle")
        self.vehicle.id = 7
        self.station_line = MagicMock(name="station_line")
        self.station_line.station_id = 13
        self.user = MagicMock(name="user")
        self.user.id = 99
        self.link = MagicMock(name="social_media_link")
        self.link.id = 555
        self.telegram_log = MagicMock(name="telegram_log")
        self.telegram_log.id = 888
        self.link_log = MagicMock(name="telegram_social_media_link_log")
        self.link_log.social_media_link = self.link

    @contextmanager
    def _mock_handlers(self):
        with ExitStack() as stack:
            mocks = {}
            mocks["user"] = stack.enter_context(
                patch("telegram_provider.handlers.User")
            )
            mocks["line"] = stack.enter_context(
                patch("telegram_provider.handlers.Line")
            )
            mocks["vehicle"] = stack.enter_context(
                patch("telegram_provider.handlers.Vehicle")
            )
            mocks["station_line"] = stack.enter_context(
                patch("telegram_provider.handlers.StationLine")
            )
            mocks["telegram_log"] = stack.enter_context(
                patch("telegram_provider.handlers.TelegramLogs")
            )
            mocks["link_log"] = stack.enter_context(
                patch("telegram_provider.handlers.TelegramSocialMediaLinkLog")
            )
            mocks["submit"] = stack.enter_context(
                patch(
                    "telegram_provider.handlers.services.submit_social_media_link",
                    new_callable=AsyncMock,
                )
            )
            mocks["delete"] = stack.enter_context(
                patch(
                    "telegram_provider.handlers.services.delete_social_media_link",
                    new_callable=AsyncMock,
                )
            )
            mocks["retry"] = stack.enter_context(
                patch(
                    "telegram_provider.handlers.retry_on_error",
                    new_callable=AsyncMock,
                )
            )
            # submit_link imports has_admin_claim function-locally, so it is
            # patched on rosak.permissions rather than telegram_provider.handlers.
            mocks["admin"] = stack.enter_context(
                patch("rosak.permissions.has_admin_claim", new_callable=AsyncMock)
            )
            mocks["admin"].return_value = False
            yield mocks

    def _make_update(self, text, reply_to_message=object()):
        update = MagicMock(name="update")
        update.message = MagicMock(name="message")
        update.message.text = text
        update.message.from_user = MagicMock()
        update.message.from_user.id = 12345
        update.message.message_id = 777
        update.message.reply_to_message = reply_to_message
        update.message.reply_html = AsyncMock()
        update.message.reply_text = AsyncMock()
        update.message.set_reaction = AsyncMock()
        update.effective_chat = MagicMock()
        update.effective_chat.id = 123456
        return update

    def _context(self, args=None):
        context = MagicMock(name="context")
        context.args = args
        return context

    def _stub_user(self, mocks, user):
        mocks["user"].objects.filter.return_value.afirst = AsyncMock(return_value=user)

    def _stub_line(self, mocks, exists=True, line=None):
        line = line or self.line
        qs = mocks["line"].objects.filter.return_value
        qs.aexists = AsyncMock(return_value=exists)
        qs.afirst = AsyncMock(return_value=line if exists else None)

    def _stub_telegram_log(self, mocks):
        qs = mocks["telegram_log"].objects.filter.return_value
        qs.order_by.return_value.afirst = AsyncMock(return_value=self.telegram_log)

    def _stub_link_log_acreate(self, mocks):
        mocks["link_log"].objects.acreate = AsyncMock()

    def test_submit_link_not_verified_prompts_verify_and_skips_service(self):
        update = self._make_update("/link https://example.com")
        context = self._context()

        with self._mock_handlers() as mocks:
            self._stub_user(mocks, None)
            asyncio.run(submit_link(update, context))

        mocks["submit"].assert_not_awaited()
        update.message.reply_html.assert_awaited_once()
        self.assertIn("/verify", update.message.reply_html.await_args.kwargs["text"])
        mocks["retry"].assert_not_awaited()

    def test_submit_link_no_line_replies_and_reacts_down(self):
        update = self._make_update("/link https://example.com")
        context = self._context()

        with self._mock_handlers() as mocks:
            self._stub_user(mocks, self.user)
            self._stub_line(mocks, exists=False)
            with self.assertRaises(Exception):
                asyncio.run(submit_link(update, context))

        mocks["submit"].assert_not_awaited()
        update.message.reply_html.assert_awaited_once_with(
            text="No line assigned for this channel."
        )
        mocks["retry"].assert_awaited_once_with(
            update.message, "set_reaction", ReactionEmoji.THUMBS_DOWN
        )

    def test_submit_link_with_incident_id_calls_service_once(self):
        update = self._make_update("/link https://example.com -id 5")
        context = self._context()

        with self._mock_handlers() as mocks:
            self._stub_user(mocks, self.user)
            self._stub_line(mocks, exists=True)
            self._stub_telegram_log(mocks)
            self._stub_link_log_acreate(mocks)
            mocks["submit"].return_value = self.link
            asyncio.run(submit_link(update, context))

        mocks["submit"].assert_awaited_once()
        call_kwargs = mocks["submit"].await_args.kwargs
        self.assertIs(call_kwargs["user"], self.user)
        self.assertFalse(call_kwargs["is_admin"])
        self.assertEqual(
            call_kwargs["write"],
            SocialMediaLinkWrite(
                url="https://example.com",
                title="",
                incident_id=5,
                line_ids=(self.line.id,),
                vehicle_ids=(),
                station_ids=(),
            ),
        )
        mocks["retry"].assert_awaited_once_with(
            update.message, "set_reaction", ReactionEmoji.THUMBS_UP
        )

    def test_submit_link_line_only_sets_incident_id_none(self):
        update = self._make_update("/link https://example.com")
        context = self._context()

        with self._mock_handlers() as mocks:
            self._stub_user(mocks, self.user)
            self._stub_line(mocks, exists=True)
            self._stub_telegram_log(mocks)
            self._stub_link_log_acreate(mocks)
            mocks["submit"].return_value = self.link
            asyncio.run(submit_link(update, context))

        mocks["submit"].assert_awaited_once()
        write = mocks["submit"].await_args.kwargs["write"]
        self.assertIsNone(write.incident_id)
        self.assertEqual(write.line_ids, (self.line.id,))
        self.assertEqual(write.vehicle_ids, ())
        self.assertEqual(write.station_ids, ())
        mocks["retry"].assert_awaited_once_with(
            update.message, "set_reaction", ReactionEmoji.THUMBS_UP
        )

    def test_submit_link_with_vehicle_resolves_vehicle_id(self):
        update = self._make_update("/link https://example.com -v KJL01")
        context = self._context()

        with self._mock_handlers() as mocks:
            self._stub_user(mocks, self.user)
            self._stub_line(mocks, exists=True)
            self.vehicle.identification_no = "KJL01"
            vehicles = mocks["vehicle"].objects.filter.return_value
            vehicles.exclude.return_value = _AsyncIterable([self.vehicle])
            self._stub_telegram_log(mocks)
            self._stub_link_log_acreate(mocks)
            mocks["submit"].return_value = self.link
            asyncio.run(submit_link(update, context))

        write = mocks["submit"].await_args.kwargs["write"]
        self.assertEqual(write.vehicle_ids, (self.vehicle.id,))
        self.assertEqual(write.station_ids, ())
        mocks["retry"].assert_awaited_once_with(
            update.message, "set_reaction", ReactionEmoji.THUMBS_UP
        )

    def test_submit_link_with_station_resolves_station_id(self):
        update = self._make_update("/link https://example.com -st KG05")
        context = self._context()

        with self._mock_handlers() as mocks:
            self._stub_user(mocks, self.user)
            self._stub_line(mocks, exists=True)
            st_qs = MagicMock(name="stationline_qs")
            st_qs.filter.return_value = st_qs
            st_qs.select_related.return_value = st_qs
            st_qs.afirst = AsyncMock(return_value=self.station_line)
            mocks["station_line"].objects.filter.return_value = st_qs
            self._stub_telegram_log(mocks)
            self._stub_link_log_acreate(mocks)
            mocks["submit"].return_value = self.link
            asyncio.run(submit_link(update, context))

        write = mocks["submit"].await_args.kwargs["write"]
        self.assertEqual(write.station_ids, (self.station_line.station_id,))
        self.assertEqual(write.vehicle_ids, ())
        mocks["retry"].assert_awaited_once_with(
            update.message, "set_reaction", ReactionEmoji.THUMBS_UP
        )

    def test_submit_link_invalid_incident_id_replies_error_and_reacts_down(self):
        update = self._make_update("/link https://example.com -id 999")
        context = self._context()

        with self._mock_handlers() as mocks:
            self._stub_user(mocks, self.user)
            self._stub_line(mocks, exists=True)
            self._stub_telegram_log(mocks)
            self._stub_link_log_acreate(mocks)
            mocks["submit"].side_effect = IncidentServiceError("Incident 999 not found")
            asyncio.run(submit_link(update, context))

        mocks["submit"].assert_awaited_once()
        update.message.reply_html.assert_awaited_once_with(
            text="Failed to submit link: Incident 999 not found"
        )
        mocks["retry"].assert_awaited_once_with(
            update.message, "set_reaction", ReactionEmoji.THUMBS_DOWN
        )

    def test_delete_link_owner_success_calls_service_and_reacts_up(self):
        reply = MagicMock(name="reply_to_message")
        reply.message_id = 777
        reply.chat = MagicMock()
        reply.chat.id = 123456
        update = self._make_update("/deletelink", reply_to_message=reply)
        context = self._context()

        with self._mock_handlers() as mocks:
            self._stub_user(mocks, self.user)
            ll_qs = MagicMock(name="linklog_qs")
            ll_qs.select_related.return_value = ll_qs
            ll_qs.afirst = AsyncMock(return_value=self.link_log)
            mocks["link_log"].objects.filter.return_value = ll_qs
            asyncio.run(delete_link(update, context))

        mocks["delete"].assert_awaited_once_with(user=self.user, link_id=self.link.id)
        mocks["retry"].assert_awaited_once_with(
            update.message, "set_reaction", ReactionEmoji.THUMBS_UP
        )

    def test_delete_link_not_owner_replies_error_and_reacts_down(self):
        reply = MagicMock(name="reply_to_message")
        reply.message_id = 777
        reply.chat = MagicMock()
        reply.chat.id = 123456
        update = self._make_update("/deletelink", reply_to_message=reply)
        context = self._context()

        with self._mock_handlers() as mocks:
            self._stub_user(mocks, self.user)
            ll_qs = MagicMock(name="linklog_qs")
            ll_qs.select_related.return_value = ll_qs
            ll_qs.afirst = AsyncMock(return_value=self.link_log)
            mocks["link_log"].objects.filter.return_value = ll_qs
            mocks["delete"].side_effect = IncidentServiceError(
                "SocialMediaLink 555 is not owned by this user."
            )
            asyncio.run(delete_link(update, context))

        mocks["delete"].assert_awaited_once()
        update.message.reply_html.assert_awaited_once_with(
            text="Failed to delete link: SocialMediaLink 555 is not owned by this user."
        )
        mocks["retry"].assert_awaited_once_with(
            update.message, "set_reaction", ReactionEmoji.THUMBS_DOWN
        )

    def test_delete_link_no_reply_target_prompts_and_skips_service(self):
        update = self._make_update("/deletelink", reply_to_message=None)
        context = self._context()

        with self._mock_handlers() as mocks:
            self._stub_user(mocks, self.user)
            asyncio.run(delete_link(update, context))

        mocks["delete"].assert_not_awaited()
        update.message.reply_html.assert_awaited_once_with(
            text="Please reply to the link entry you want to delete."
        )
        mocks["retry"].assert_not_awaited()

    def test_link_parser_valid_argv_parses(self):
        args = link_parser().parse_args(
            ["https://example.com", "-id", "5", "-t", "My Title"]
        )
        self.assertEqual(args.url, "https://example.com")
        self.assertEqual(args.incident_id, 5)
        self.assertEqual(args.title, "My Title")

    def test_link_parser_missing_url_raises_argument_error(self):
        with self.assertRaises(ArgumentError):
            link_parser().parse_args([])

    def test_parser_error_is_argparse_argument_error_with_plain_message(self):
        # Regression: parsers raised ctypes.ArgumentError, a foreign-function
        # exception that merely shared the name. The handlers show str(e) to users.
        with self.assertRaises(argparse.ArgumentError) as ctx:
            link_parser().parse_args([])

        self.assertEqual(
            str(ctx.exception), "the following arguments are required: url"
        )

    def test_submit_link_bad_syntax_replies_reacts_down_and_reraises(self):
        update = self._make_update("/link")

        with self._mock_handlers() as mocks:
            self._stub_user(mocks, self.user)
            with self.assertRaises(ArgumentError):
                asyncio.run(submit_link(update, self._context()))

        update.message.reply_text.assert_awaited_once_with(
            text="the following arguments are required: url"
        )
        mocks["retry"].assert_awaited_once_with(
            update.message, "set_reaction", ReactionEmoji.THUMBS_DOWN
        )
        mocks["submit"].assert_not_awaited()

    def test_link_parser_invalid_incident_id_raises_argument_error(self):
        with self.assertRaises(ArgumentError):
            link_parser().parse_args(["https://example.com", "-id", "notanint"])

    def test_spotting_today_parser_inis_shorthand(self):
        args = spotting_today_parser().parse_args(["--inis", "2026-08-17"])
        self.assertTrue(args.include_not_in_service)
        self.assertEqual(args.date, "2026-08-17")

    def test_spotting_today_parser_default_excludes_not_in_service(self):
        args = spotting_today_parser().parse_args([])
        self.assertFalse(args.include_not_in_service)
        self.assertIsNone(args.date)

    def test_spotting_today_parser_default_cutoff_flags(self):
        args = spotting_today_parser().parse_args([])
        self.assertFalse(args.use_actual_date)
        self.assertIsNone(args.cutoff)

    def test_spotting_today_parser_use_actual_date_flag(self):
        args = spotting_today_parser().parse_args(["--use-actual-date"])
        self.assertTrue(args.use_actual_date)
        self.assertIsNone(args.cutoff)

    def test_spotting_today_parser_custom_cutoff_hhmm(self):
        args = spotting_today_parser().parse_args(["--cutoff=0430"])
        self.assertEqual(args.cutoff, time(4, 30))
        self.assertFalse(args.use_actual_date)

    def test_spotting_today_parser_custom_cutoff_space_separated(self):
        args = spotting_today_parser().parse_args(["--cutoff", "0300"])
        self.assertEqual(args.cutoff, time(3, 0))

    def test_spotting_today_parser_rejects_malformed_cutoff(self):
        for value in ("430", "9999", "2460", "abcd", "04:30", ""):
            with self.subTest(value=value):
                with self.assertRaises(ArgumentError):
                    spotting_today_parser().parse_args([f"--cutoff={value}"])

    def test_spotting_today_parser_cutoff_flags_mutually_exclusive(self):
        with self.assertRaises(ArgumentError):
            spotting_today_parser().parse_args(["--use-actual-date", "--cutoff=0300"])


@patch("telegram_provider.handlers.account_enabled", AsyncMock(return_value=True))
class MediaHandlerTests(TestCase):
    """Coverage for the photo/video handler (handlers.media) once a message passes
    its reply rule; test_media_reply.py covers the rule itself on real rows.

    Plain TestCase + asyncio.run(), mirroring LinkHandlerTests: the handler's
    async-ORM lookups would use a connection invisible to the TestCase
    transaction, so every model class it touches is patched with stubs. No
    migration-seeded Clearance/FeatureFlag rows are read, so the suite stays
    green on a --keepdb database whose seeds were truncated.
    """

    def setUp(self):
        self.line = MagicMock(name="line")
        self.line.id = 42
        self.vehicle = MagicMock(name="vehicle")
        self.vehicle.id = 7
        self.user = MagicMock(name="user")
        self.user.id = 99
        self.event = MagicMock(name="event")
        self.event.id = 555
        self.temp_media = MagicMock(name="temporary_media")
        self.temp_media.metadata = {}
        self.temp_media.asave = AsyncMock()
        self.tg_file = MagicMock(name="tg_file")
        self.tg_file.download_as_bytearray = AsyncMock(return_value=bytearray(b"data"))
        self.user.clearances.filter.return_value.exists.return_value = False

    @contextmanager
    def _mock_handlers(self):
        with ExitStack() as stack:
            mocks = {}
            mocks["spot_log"] = stack.enter_context(
                patch("telegram_provider.handlers.TelegramSpottingEventLog")
            )
            mocks["line"] = stack.enter_context(
                patch("telegram_provider.handlers.Line")
            )
            mocks["temp_media"] = stack.enter_context(
                patch("telegram_provider.handlers.TemporaryMedia")
            )
            mocks["flag"] = stack.enter_context(
                patch(
                    "telegram_provider.handlers.should_upload_media",
                    return_value=True,
                )
            )
            mocks["retry"] = stack.enter_context(
                patch(
                    "telegram_provider.handlers.retry_on_error",
                    new_callable=AsyncMock,
                )
            )
            mocks["temp_media"].objects.acreate = AsyncMock(
                return_value=self.temp_media
            )
            yield mocks

    def _make_update(self, *, photo=False, video=False, document=None, caption=None):
        message = MagicMock(name="message")
        # Explicit None so `elif message.video:` cannot be fooled by auto-mocks.
        message.photo = None
        message.video = None
        message.animation = None
        message.document = None
        message.caption = caption
        message.from_user = MagicMock()
        message.from_user.id = 12345
        message.message_id = 777
        message.chat = MagicMock()
        message.chat.id = 123456
        # Media attaches only as a reply to the sender's own /spot.
        message.reply_to_message = MagicMock(name="spot_message")
        message.reply_to_message.message_id = 776
        message.reply_html = AsyncMock()
        message.set_reaction = AsyncMock()

        if photo:
            largest = MagicMock(name="photo_size")
            largest.file_id = "photo-file-id"
            largest.width = 1280
            largest.height = 720
            largest.file_size = 1234
            message.photo = [MagicMock(name="thumbnail"), largest]
        elif video:
            video_obj = MagicMock(name="video")
            video_obj.file_id = "video-file-id"
            video_obj.width = 1920
            video_obj.height = 1080
            video_obj.duration = 12
            video_obj.file_name = "clip.mp4"
            video_obj.mime_type = "video/mp4"
            video_obj.file_size = 5678
            message.video = video_obj
        elif document is not None:
            message.document = document

        update = MagicMock(name="update")
        update.message = message
        update.effective_chat = MagicMock()
        update.effective_chat.id = 123456
        return update

    def _context(self):
        context = MagicMock(name="context")
        context.bot.get_file = AsyncMock(return_value=self.tg_file)
        return context

    def _stub_spot_log(self, mocks, event):
        log = None if event is None else MagicMock(spotting_event=event)
        mocks[
            "spot_log"
        ].objects.filter.return_value.select_related.return_value.afirst = AsyncMock(
            return_value=log
        )

    def _stub_line(self, mocks, line):
        mocks["line"].objects.filter.return_value.aexists = AsyncMock(
            return_value=line is not None
        )

    def _stub_ready(self, mocks):
        self.event.reporter = self.user
        self._stub_spot_log(mocks, self.event)
        self._stub_line(mocks, self.line)

    def test_no_own_spot_replied_to_is_ignored_silently(self):
        update = self._make_update(photo=True, caption="hi")
        context = self._context()

        with self._mock_handlers() as mocks:
            self._stub_spot_log(mocks, None)
            asyncio.run(media(update, context))

        mocks["spot_log"].objects.filter.assert_called_once_with(
            telegram_log__payload__message__message_id=776,
            telegram_log__payload__message__chat__id=123456,
            spotting_event__isnull=False,
            spotting_event__reporter__telegram_id="12345",
        )
        update.message.reply_html.assert_not_awaited()
        context.bot.get_file.assert_not_awaited()
        mocks["temp_media"].objects.acreate.assert_not_awaited()
        mocks["retry"].assert_not_awaited()

    def test_no_line_replies_and_creates_nothing(self):
        update = self._make_update(photo=True)
        context = self._context()

        with self._mock_handlers() as mocks:
            self._stub_ready(mocks)
            self._stub_line(mocks, None)
            asyncio.run(media(update, context))

        update.message.reply_html.assert_awaited_once_with(
            text="No line assigned for this channel."
        )
        mocks["temp_media"].objects.acreate.assert_not_awaited()
        mocks["retry"].assert_not_awaited()

    def test_feature_flag_off_queues_temp_media_and_replies(self):
        update = self._make_update(photo=True, caption="A sighting")
        context = self._context()

        with self._mock_handlers() as mocks:
            self._stub_ready(mocks)
            mocks["flag"].return_value = False
            asyncio.run(media(update, context))

        kwargs = mocks["temp_media"].objects.acreate.await_args.kwargs
        self.assertEqual(kwargs["status"], TemporaryMediaStatus.PENDING)
        self.assertTrue(kwargs["metadata"]["uploads_disabled"])
        mocks["retry"].assert_awaited_once_with(
            update.message,
            "reply_html",
            text=(
                "Media received, but uploads are paused. It is kept, and is "
                "reviewed when uploads resume before it can appear on the site."
            ),
        )

    def test_untrusted_photo_creates_pending_temp_media_and_reacts_up(self):
        update = self._make_update(photo=True, caption="A sighting")
        context = self._context()

        with self._mock_handlers() as mocks:
            self._stub_ready(mocks)
            asyncio.run(media(update, context))

        acreate = mocks["temp_media"].objects.acreate
        acreate.assert_awaited_once()
        kwargs = acreate.await_args.kwargs
        self.assertEqual(kwargs["status"], TemporaryMediaStatus.PENDING)
        self.assertEqual(kwargs["upload_type"], TemporaryMediaType.SPOTTING_EVENT)
        self.assertEqual(kwargs["uploader_id"], self.user.id)
        self.assertEqual(kwargs["metadata"]["spotting_event_id"], self.event.id)
        self.assertEqual(kwargs["metadata"]["caption"], "A sighting")
        self.assertEqual(kwargs["metadata"]["mime_type"], "image/jpeg")
        self.assertEqual(kwargs["metadata"]["telegram_message_id"], 777)
        self.assertEqual(kwargs["metadata"]["telegram_chat_id"], 123456)
        self.assertEqual(kwargs["metadata"]["source"], "telegram")
        context.bot.get_file.assert_awaited_once_with("photo-file-id")
        mocks["retry"].assert_awaited_once_with(
            update.message, "set_reaction", ReactionEmoji.THUMBS_UP
        )

    def test_image_sent_as_a_file_is_staged_without_exif_gps(self):
        # Telegram strips EXIF from photos, but not from images sent as a file.
        self.tg_file.download_as_bytearray = AsyncMock(
            return_value=bytearray(jpeg_with_gps())
        )
        document = MagicMock(name="document")
        document.mime_type = "image/jpeg"
        document.file_id = "doc-file-id"
        document.file_name = "IMG_0001.jpg"
        document.file_size = 1234
        update = self._make_update(document=document)

        with self._mock_handlers() as mocks:
            self._stub_ready(mocks)
            asyncio.run(media(update, self._context()))

        staged = mocks["temp_media"].objects.acreate.await_args.kwargs["file"]
        staged.seek(0)
        exif = Image.open(io.BytesIO(staged.read())).getexif()
        self.assertNotIn(ExifTags.Base.GPSInfo, exif)
        self.assertEqual(exif[ExifTags.Base.Make], "TestMake")
        self.assertEqual(exif[ExifTags.Base.DateTime], "2026:10:21 08:30:00")

    def test_heic_sent_as_a_file_is_staged_as_sent(self):
        # strip_gps cannot edit HEIC; the owner chose to accept it as is, GPS included.
        self.tg_file.download_as_bytearray = AsyncMock(
            return_value=bytearray(HEIC_STUB)
        )
        document = MagicMock(name="document")
        document.mime_type = "image/heic"
        document.file_id = "doc-file-id"
        document.file_name = "IMG_0001.HEIC"
        document.file_size = 1234
        update = self._make_update(document=document)

        with self._mock_handlers() as mocks:
            self._stub_ready(mocks)
            asyncio.run(media(update, self._context()))

        staged = mocks["temp_media"].objects.acreate.await_args.kwargs["file"]
        staged.seek(0)
        self.assertEqual(staged.read(), HEIC_STUB)
        update.message.reply_html.assert_not_awaited()
        mocks["retry"].assert_awaited_once_with(
            update.message, "set_reaction", ReactionEmoji.THUMBS_UP
        )

    def test_image_document_with_a_generic_mime_type_is_staged_by_its_extension(self):
        # Older Android clients send application/octet-stream for HEIC.
        self.tg_file.download_as_bytearray = AsyncMock(
            return_value=bytearray(HEIC_STUB)
        )
        document = MagicMock(name="document")
        document.mime_type = "application/octet-stream"
        document.file_id = "doc-file-id"
        document.file_name = "IMG_0001.HEIC"
        document.file_size = 1234
        update = self._make_update(document=document)

        with self._mock_handlers() as mocks:
            self._stub_ready(mocks)
            asyncio.run(media(update, self._context()))

        kwargs = mocks["temp_media"].objects.acreate.await_args.kwargs
        self.assertEqual(kwargs["status"], TemporaryMediaStatus.PENDING)
        kwargs["file"].seek(0)
        self.assertEqual(kwargs["file"].read(), HEIC_STUB)
        update.message.reply_html.assert_not_awaited()

    def test_untrusted_video_awaits_review_and_persists_review_message_id(self):
        update = self._make_update(video=True)
        context = self._context()
        sent = MagicMock(name="sent_review_message")
        sent.message_id = 4242

        with self._mock_handlers() as mocks:
            self._stub_ready(mocks)
            mocks["retry"].return_value = sent
            asyncio.run(media(update, context))

        kwargs = mocks["temp_media"].objects.acreate.await_args.kwargs
        self.assertEqual(kwargs["status"], TemporaryMediaStatus.AWAITING_REVIEW)
        self.assertEqual(kwargs["metadata"]["duration"], 12)
        self.assertEqual(kwargs["metadata"]["mime_type"], "video/mp4")
        mocks["retry"].assert_awaited_once_with(
            update.message,
            "reply_html",
            text="Video received. Awaiting admin review before displaying in site.",
        )
        self.assertEqual(self.temp_media.metadata["review_message_id"], 4242)
        self.temp_media.asave.assert_awaited_once_with(update_fields=["metadata"])

    def test_trusted_video_is_published_immediately_and_reacts_up(self):
        update = self._make_update(video=True)
        context = self._context()
        self.user.clearances.filter.return_value.exists.return_value = True

        with self._mock_handlers() as mocks:
            self._stub_ready(mocks)
            asyncio.run(media(update, context))

        kwargs = mocks["temp_media"].objects.acreate.await_args.kwargs
        self.assertEqual(kwargs["status"], TemporaryMediaStatus.TRUSTED_CLEARED)
        self.temp_media.asave.assert_not_awaited()
        mocks["retry"].assert_awaited_once_with(
            update.message, "set_reaction", ReactionEmoji.THUMBS_UP
        )

    def test_unsupported_document_is_rejected_before_any_download(self):
        document = MagicMock(name="document")
        document.mime_type = "application/pdf"
        document.file_id = "doc-file-id"
        document.file_name = "report.pdf"
        document.file_size = 10
        update = self._make_update(document=document)
        context = self._context()

        with self._mock_handlers() as mocks:
            self._stub_ready(mocks)
            asyncio.run(media(update, context))

        update.message.reply_html.assert_awaited_once_with(
            text="Unsupported attachment type."
        )
        mocks["temp_media"].objects.acreate.assert_not_awaited()
        mocks["line"].objects.filter.assert_not_called()
        context.bot.get_file.assert_not_awaited()
        mocks["retry"].assert_not_awaited()


@patch("telegram_provider.handlers.account_enabled", AsyncMock(return_value=True))
class ApproveHandlerTests(TestCase):
    """Coverage for /approve (handlers.approve).

    Same plain-TestCase + asyncio.run() shape as LinkHandlerTests. approve()
    imports has_admin_claim function-locally, so it is patched on
    rosak.permissions rather than on telegram_provider.handlers.
    """

    def setUp(self):
        self.user = MagicMock(name="user")
        self.user.id = 99
        self.temp_media = MagicMock(name="temporary_media")
        self.temp_media.id = 321
        self.temp_media.metadata = {}
        self.temp_media.asave = AsyncMock()
        self.link = MagicMock(name="social_media_link")
        self.link.id = 555
        self.link.status = SocialMediaLinkStatus.PENDING_APPROVAL
        self.link.asave = AsyncMock()
        self.link_log = MagicMock(name="telegram_social_media_link_log")
        self.link_log.social_media_link = self.link
        self.source = MagicMock(name="reply_to_message")
        self.source.message_id = 777
        self.source.chat = MagicMock()
        self.source.chat.id = 123456

    @contextmanager
    def _mock_handlers(self):
        with ExitStack() as stack:
            mocks = {}
            mocks["user"] = stack.enter_context(
                patch("telegram_provider.handlers.User")
            )
            mocks["temp_media"] = stack.enter_context(
                patch("telegram_provider.handlers.TemporaryMedia")
            )
            mocks["admin"] = stack.enter_context(
                patch("rosak.permissions.has_admin_claim", new_callable=AsyncMock)
            )
            mocks["convert"] = stack.enter_context(
                patch(
                    "telegram_provider.handlers.convert_temporary_media_to_media_task"
                )
            )
            mocks["link_log"] = stack.enter_context(
                patch("telegram_provider.handlers.TelegramSocialMediaLinkLog")
            )
            link_qs = mocks["link_log"].objects.filter.return_value
            link_qs.select_related.return_value = link_qs
            link_qs.afirst = AsyncMock(return_value=None)
            mocks["user"].objects.filter.return_value.afirst = AsyncMock(
                return_value=self.user
            )
            mocks["temp_media"].objects.filter.return_value.afirst = AsyncMock(
                return_value=self.temp_media
            )
            mocks["admin"].return_value = True
            yield mocks

    def _make_update(self, reply_to_message):
        update = MagicMock(name="update")
        update.message = MagicMock(name="message")
        update.message.from_user = MagicMock()
        update.message.from_user.id = 12345
        update.message.reply_to_message = reply_to_message
        update.message.reply_html = AsyncMock()
        return update

    def _assert_released(self, mocks, update, expected_message_id):
        self.assertEqual(self.temp_media.status, TemporaryMediaStatus.OVERRIDE_CLEARED)
        self.temp_media.asave.assert_awaited_once_with(update_fields=["status"])
        mocks["admin"].assert_awaited_once_with(self.user)
        filter_args = mocks["temp_media"].objects.filter.call_args
        branches = dict(filter_args.args[0].children)
        self.assertEqual(branches["metadata__telegram_message_id"], expected_message_id)
        self.assertEqual(branches["metadata__review_message_id"], expected_message_id)
        self.assertEqual(
            filter_args.kwargs["metadata__telegram_chat_id"], self.source.chat.id
        )
        self.assertEqual(
            filter_args.kwargs["status"], TemporaryMediaStatus.AWAITING_REVIEW
        )
        mocks["convert"].apply_async.assert_called_once_with(
            kwargs={"temporary_media_id": self.temp_media.id}
        )
        update.message.reply_html.assert_awaited_once_with(
            text="Approved. Media will be published."
        )

    def test_non_admin_is_rejected_without_status_change(self):
        update = self._make_update(self.source)

        with self._mock_handlers() as mocks:
            mocks["admin"].return_value = False
            asyncio.run(approve(update, MagicMock()))

        update.message.reply_html.assert_awaited_once_with(
            text="You are not authorised to approve media."
        )
        self.temp_media.asave.assert_not_awaited()
        mocks["convert"].apply_async.assert_not_called()
        mocks["temp_media"].objects.filter.assert_not_called()

    def test_admin_reply_to_video_message_releases_media(self):
        update = self._make_update(self.source)

        with self._mock_handlers() as mocks:
            asyncio.run(approve(update, MagicMock()))

        self._assert_released(mocks, update, expected_message_id=777)

    def test_admin_reply_to_review_message_releases_media(self):
        review_source = MagicMock(name="review_message")
        review_source.message_id = 4242
        review_source.chat = self.source.chat
        update = self._make_update(review_source)

        with self._mock_handlers() as mocks:
            asyncio.run(approve(update, MagicMock()))

        self._assert_released(mocks, update, expected_message_id=4242)

    def test_admin_without_reply_target_prompts(self):
        update = self._make_update(None)

        with self._mock_handlers() as mocks:
            asyncio.run(approve(update, MagicMock()))

        update.message.reply_html.assert_awaited_once_with(
            text="Please reply to a media message awaiting review."
        )
        mocks["temp_media"].objects.filter.assert_not_called()
        self.temp_media.asave.assert_not_awaited()
        mocks["convert"].apply_async.assert_not_called()

    def test_admin_reply_with_no_awaiting_review_media_prompts(self):
        update = self._make_update(self.source)

        with self._mock_handlers() as mocks:
            mocks["temp_media"].objects.filter.return_value.afirst = AsyncMock(
                return_value=None
            )
            asyncio.run(approve(update, MagicMock()))

        update.message.reply_html.assert_awaited_once_with(
            text="No media awaiting review found for this message."
        )
        self.temp_media.asave.assert_not_awaited()
        mocks["convert"].apply_async.assert_not_called()

    def test_admin_reply_to_link_message_approves_link(self):
        update = self._make_update(self.source)

        with self._mock_handlers() as mocks:
            mocks["temp_media"].objects.filter.return_value.afirst = AsyncMock(
                return_value=None
            )
            link_qs = mocks["link_log"].objects.filter.return_value
            link_qs.select_related.return_value = link_qs
            link_qs.afirst = AsyncMock(return_value=self.link_log)
            asyncio.run(approve(update, MagicMock()))

        self.assertEqual(self.link.status, SocialMediaLinkStatus.LIVE)
        self.link.asave.assert_awaited_once_with(update_fields=["status"])
        update.message.reply_html.assert_awaited_once_with(
            text="Approved. Link is now live."
        )
        self.temp_media.asave.assert_not_awaited()
        mocks["convert"].apply_async.assert_not_called()

    def test_admin_reply_to_live_link_prompts_not_awaiting_approval(self):
        self.link.status = SocialMediaLinkStatus.LIVE
        update = self._make_update(self.source)

        with self._mock_handlers() as mocks:
            mocks["temp_media"].objects.filter.return_value.afirst = AsyncMock(
                return_value=None
            )
            link_qs = mocks["link_log"].objects.filter.return_value
            link_qs.select_related.return_value = link_qs
            link_qs.afirst = AsyncMock(return_value=self.link_log)
            asyncio.run(approve(update, MagicMock()))

        update.message.reply_html.assert_awaited_once_with(
            text="Link is not awaiting approval."
        )
        self.link.asave.assert_not_awaited()

    def test_admin_reply_to_an_outbound_notification_resolves_by_payload_stamp(self):
        """The Phase 2 case: the replied-to message is an *outbound* one.

        ``incident.tasks`` sends the notification through
        ``send_message(..., return_log=True)``, which stamps
        ``payload["message"] = {"message_id", "chat": {"id"}}`` — the same block
        ``submit_link`` writes for inbound messages. This pins the exact filter
        ``approve`` applies so the two stay in step: dropping the chat key, or
        stamping only ``message_id``, breaks reply-approval silently.
        """
        update = self._make_update(self.source)

        with self._mock_handlers() as mocks:
            mocks["temp_media"].objects.filter.return_value.afirst = AsyncMock(
                return_value=None
            )
            link_qs = mocks["link_log"].objects.filter.return_value
            link_qs.select_related.return_value = link_qs
            link_qs.afirst = AsyncMock(return_value=self.link_log)
            asyncio.run(approve(update, MagicMock()))

        self.assertEqual(
            mocks["link_log"].objects.filter.call_args.kwargs,
            {
                "telegram_log__payload__message__message_id": self.source.message_id,
                "telegram_log__payload__message__chat__id": self.source.chat.id,
            },
        )
        self.assertEqual(self.link.status, SocialMediaLinkStatus.LIVE)
        self.link.asave.assert_awaited_once_with(update_fields=["status"])
        update.message.reply_html.assert_awaited_once_with(
            text="Approved. Link is now live."
        )

    def test_outbound_notification_from_another_chat_is_not_approved(self):
        """message_id is only unique per chat, so the chat key is the guard
        that stops one channel's notification approving another chat's link."""
        other_chat_source = MagicMock(name="reply_to_message")
        other_chat_source.message_id = self.source.message_id
        other_chat_source.chat = MagicMock()
        other_chat_source.chat.id = 999999
        update = self._make_update(other_chat_source)

        with self._mock_handlers() as mocks:
            mocks["temp_media"].objects.filter.return_value.afirst = AsyncMock(
                return_value=None
            )
            link_qs = mocks["link_log"].objects.filter.return_value
            link_qs.select_related.return_value = link_qs
            link_qs.afirst = AsyncMock(return_value=None)
            asyncio.run(approve(update, MagicMock()))

        self.assertEqual(
            mocks["link_log"].objects.filter.call_args.kwargs[
                "telegram_log__payload__message__chat__id"
            ],
            999999,
        )
        update.message.reply_html.assert_awaited_once_with(
            text="No media awaiting review found for this message."
        )
        self.link.asave.assert_not_awaited()

    def test_non_admin_cannot_approve_an_outbound_notification(self):
        update = self._make_update(self.source)

        with self._mock_handlers() as mocks:
            mocks["admin"].return_value = False
            asyncio.run(approve(update, MagicMock()))

        update.message.reply_html.assert_awaited_once_with(
            text="You are not authorised to approve media."
        )
        # Refused before any lookup: an unauthorised reply resolves nothing.
        mocks["link_log"].objects.filter.assert_not_called()
        self.link.asave.assert_not_awaited()
        self.assertEqual(self.link.status, SocialMediaLinkStatus.PENDING_APPROVAL)


class VehicleNumberMatchKeyTests(TestCase):
    """Pure tests for the /spot vehicle-number normalisation and match key."""

    def test_normalize_vehicle_number_removes_spaces_when_only_special_characters(
        self,
    ):
        self.assertEqual(normalize_vehicle_number("EMU 03"), "EMU03")
        self.assertEqual(normalize_vehicle_number("  EMU 03 "), "EMU03")
        self.assertEqual(normalize_vehicle_number("EMU03"), "EMU03")

    def test_normalize_vehicle_number_keeps_bracketed_numbers(self):
        self.assertEqual(normalize_vehicle_number("03 (40 renum)"), "03 (40 renum)")

    def test_match_key_uses_characters_before_the_first_space(self):
        self.assertEqual(vehicle_number_match_key("EMU 03"), "emu03")
        self.assertEqual(vehicle_number_match_key("EMU03"), "emu03")
        self.assertEqual(vehicle_number_match_key("03 (40 renum)"), "03")
        self.assertEqual(vehicle_number_match_key("03"), "03")

    def test_match_key_is_exact_and_case_insensitive(self):
        self.assertEqual(
            vehicle_number_match_key("emu03"),
            vehicle_number_match_key("EMU 03"),
        )
        # Exact: "03" must not match "03x", nor "EMU" the longer "EMU 03".
        self.assertNotEqual(
            vehicle_number_match_key("03"),
            vehicle_number_match_key("03x"),
        )
        self.assertNotEqual(
            vehicle_number_match_key("EMU"),
            vehicle_number_match_key("EMU 03"),
        )


class _AsyncIterable:
    """Minimal async-iterable stand-in for a filtered Django queryset."""

    def __init__(self, items):
        self._items = items

    def __aiter__(self):
        async def _generator():
            for item in self._items:
                yield item

        return _generator()


@patch("telegram_provider.handlers.account_enabled", AsyncMock(return_value=True))
class SpotHandlerTests(TestCase):
    """Coverage for the /spot handler's vehicle lookup.

    Plain TestCase (not IsolatedAsyncioTestCase) driven via asyncio.run(),
    matching the LinkHandlerTests pattern: the handler's async-ORM lookups
    would use a connection invisible to the TestCase transaction, so every
    model class is patched and its queryset methods stubbed. The Vehicle
    queryset is stubbed with an async-iterable so the handler's Python-side
    match-key filtering runs for real.
    """

    def setUp(self):
        self.line = MagicMock(name="line")
        self.line.id = 42
        self.user = MagicMock(name="user")
        self.user.id = 99
        self.telegram_log = MagicMock(name="telegram_log")
        self.telegram_log.id = 888
        self.event_source = MagicMock(name="event_source")
        self.event_source.id = 5
        self.event = MagicMock(name="event")
        self.event.id = 1234
        self.event.asave = AsyncMock()

    @contextmanager
    def _mock_handlers(self):
        with ExitStack() as stack:
            mocks = {}
            mocks["user"] = stack.enter_context(
                patch("telegram_provider.handlers.User")
            )
            mocks["line"] = stack.enter_context(
                patch("telegram_provider.handlers.Line")
            )
            mocks["vehicle"] = stack.enter_context(
                patch("telegram_provider.handlers.Vehicle")
            )
            mocks["event_source"] = stack.enter_context(
                patch("telegram_provider.handlers.EventSource")
            )
            mocks["event"] = stack.enter_context(
                patch("telegram_provider.handlers.Event")
            )
            mocks["telegram_log"] = stack.enter_context(
                patch("telegram_provider.handlers.TelegramLogs")
            )
            mocks["event_log"] = stack.enter_context(
                patch("telegram_provider.handlers.TelegramSpottingEventLog")
            )
            mocks["retry"] = stack.enter_context(
                patch(
                    "telegram_provider.handlers.retry_on_error",
                    new_callable=AsyncMock,
                )
            )
            yield mocks

    def _make_update(self, text):
        update = MagicMock(name="update")
        update.message = MagicMock(name="message")
        update.message.text = text
        update.message.from_user = MagicMock()
        update.message.from_user.id = 12345
        update.message.message_id = 777
        update.message.date = datetime(
            2026, 10, 1, 4, 30, tzinfo=ZoneInfo("Asia/Kuala_Lumpur")
        )
        update.message.reply_html = AsyncMock()
        update.message.reply_text = AsyncMock()
        update.message.set_reaction = AsyncMock()
        update.effective_chat = MagicMock()
        update.effective_chat.id = 123456
        return update

    def _make_vehicle(self, identification_no, vehicle_id):
        vehicle = MagicMock(name=f"vehicle_{identification_no}")
        vehicle.id = vehicle_id
        vehicle.identification_no = identification_no
        vehicle.status = VehicleStatus.IN_SERVICE
        return vehicle

    def _stub_user(self, mocks, user):
        mocks["user"].objects.filter.return_value.afirst = AsyncMock(return_value=user)

    def _stub_line(self, mocks, exists=True):
        mocks["line"].objects.filter.return_value.aexists = AsyncMock(
            return_value=exists
        )

    def _stub_vehicles(self, mocks, vehicles):
        qs = mocks["vehicle"].objects.filter.return_value
        qs.exclude.return_value = _AsyncIterable(vehicles)
        return qs

    def _stub_success(self, mocks):
        mocks["event_source"].objects.filter.return_value.afirst = AsyncMock(
            return_value=self.event_source
        )
        telegram_log_qs = mocks["telegram_log"].objects.filter.return_value
        telegram_log_qs.order_by.return_value.afirst = AsyncMock(
            return_value=self.telegram_log
        )
        mocks["event_log"].objects.acreate = AsyncMock()
        mocks["event"].return_value = self.event

    def test_spot_bad_syntax_replies_reacts_down_and_reraises(self):
        update = self._make_update("/spot")

        with self._mock_handlers() as mocks:
            self._stub_user(mocks, self.user)
            with self.assertRaises(ArgumentError):
                asyncio.run(spot(update, MagicMock()))

        update.message.reply_text.assert_awaited_once_with(
            text="the following arguments are required: vehicle_number"
        )
        mocks["retry"].assert_awaited_once_with(
            update.message, "set_reaction", ReactionEmoji.THUMBS_DOWN
        )
        mocks["event"].assert_not_called()

    def test_spot_matches_spaced_number_after_normalisation(self):
        update = self._make_update("/spot EMU03")
        vehicle = self._make_vehicle("EMU 03", vehicle_id=7)

        with self._mock_handlers() as mocks:
            self._stub_user(mocks, self.user)
            self._stub_line(mocks)
            self._stub_vehicles(mocks, [vehicle])
            self._stub_success(mocks)
            asyncio.run(spot(update, MagicMock()))

        # All lines of the channel were fetched, then all their vehicles.
        mocks["line"].objects.filter.assert_called_once_with(telegram_channel_id=123456)
        mocks["vehicle"].objects.filter.assert_called_once()
        self.assertEqual(mocks["event"].call_args.kwargs["vehicle_id"], 7)
        mocks["retry"].assert_awaited_once_with(
            update.message, "set_reaction", ReactionEmoji.THUMBS_UP
        )

    def test_spot_matches_renumbered_number_on_characters_before_first_space(self):
        update = self._make_update("/spot 03")
        vehicle = self._make_vehicle("03 (40 renum)", vehicle_id=40)

        with self._mock_handlers() as mocks:
            self._stub_user(mocks, self.user)
            self._stub_line(mocks)
            self._stub_vehicles(mocks, [vehicle])
            self._stub_success(mocks)
            asyncio.run(spot(update, MagicMock()))

        self.assertEqual(mocks["event"].call_args.kwargs["vehicle_id"], 40)
        mocks["retry"].assert_awaited_once_with(
            update.message, "set_reaction", ReactionEmoji.THUMBS_UP
        )

    def test_spot_skips_non_matching_candidates_and_excludes_retired_statuses(self):
        update = self._make_update("/spot 03")
        vehicles = [
            self._make_vehicle("EMU 03", vehicle_id=7),
            self._make_vehicle("03 (40 renum)", vehicle_id=40),
        ]

        with self._mock_handlers() as mocks:
            self._stub_user(mocks, self.user)
            self._stub_line(mocks)
            qs = self._stub_vehicles(mocks, vehicles)
            self._stub_success(mocks)
            asyncio.run(spot(update, MagicMock()))

        qs.exclude.assert_called_once_with(
            status__in=[VehicleStatus.MARRIED, VehicleStatus.DECOMMISSIONED]
        )
        self.assertEqual(mocks["event"].call_args.kwargs["vehicle_id"], 40)

    def test_spot_matching_is_case_insensitive(self):
        update = self._make_update("/spot emu03")
        vehicle = self._make_vehicle("EMU 03", vehicle_id=7)

        with self._mock_handlers() as mocks:
            self._stub_user(mocks, self.user)
            self._stub_line(mocks)
            self._stub_vehicles(mocks, [vehicle])
            self._stub_success(mocks)
            asyncio.run(spot(update, MagicMock()))

        self.assertEqual(mocks["event"].call_args.kwargs["vehicle_id"], 7)

    def test_spot_prefix_of_a_vehicle_number_does_not_match(self):
        update = self._make_update("/spot EMU")
        vehicles = [
            self._make_vehicle("EMU 03", vehicle_id=7),
            self._make_vehicle("EMU 04", vehicle_id=8),
        ]

        with self._mock_handlers() as mocks:
            self._stub_user(mocks, self.user)
            self._stub_line(mocks)
            self._stub_vehicles(mocks, vehicles)
            self._stub_success(mocks)
            with self.assertRaises(Exception):
                asyncio.run(spot(update, MagicMock()))

        mocks["event"].assert_not_called()
        update.message.reply_html.assert_awaited_once_with(
            text="No vehicle found with the number <code>EMU</code>"
        )
        mocks["retry"].assert_awaited_once_with(
            update.message, "set_reaction", ReactionEmoji.THUMBS_DOWN
        )


@patch("telegram_provider.handlers.account_enabled", AsyncMock(return_value=True))
@patch("rosak.permissions.has_admin_claim", AsyncMock(return_value=False))
class LinkVehicleNumberTests(LineChatTestCase):
    """`/link -v` matches a vehicle number as `/spot` does, on real rows."""

    def _update(self, vehicle_number: str) -> MagicMock:
        update = MagicMock(name="update")
        update.message.text = f"/link https://example.com -v {vehicle_number}"
        update.message.message_id = 60
        update.message.from_user.id = RIDER
        update.message.reply_html = AsyncMock()
        update.effective_chat.id = CHAT
        _inbound(60, CHAT)
        return update

    def test_the_start_of_a_vehicle_number_does_not_match(self):
        Vehicle.objects.update(identification_no="41")
        update = self._update("4")

        with self.assertRaises(Exception):
            async_to_sync(submit_link)(update, MagicMock())

        update.message.reply_html.assert_awaited_once_with(
            text="No vehicle found with the number <code>4</code>"
        )
        self.assertFalse(SocialMediaLink.objects.exists())

    def test_a_spaced_vehicle_number_matches_without_its_space(self):
        async_to_sync(submit_link)(self._update("set950"), MagicMock())

        self.assertEqual(SocialMediaLink.objects.get().vehicles.get(), self.vehicle)
