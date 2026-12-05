"""The Telegram webhook secret, `/verify` account linking and `/unlink`.

Handlers are driven with ``async_to_sync`` from the test thread, so their
``sync_to_async`` ORM calls run back on this thread and see the TestCase
transaction: these tests use real rows, not stubbed model classes.
"""

import logging
import time
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from asgiref.sync import async_to_sync
from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError
from django.test import SimpleTestCase, TestCase, modify_settings, override_settings
from django.utils.timezone import now
from telegram import Update
from telegram.constants import ChatType
from telegram.error import BadRequest, NetworkError

from common.models import User, UserVerificationCode
from rosak import sentry as rosak_sentry
from telegram_provider import apps as tg_apps
from telegram_provider import handlers as tg_handlers
from telegram_provider.models import TelegramLogs

# A dummy value: tests never see a real secret.
SECRET = "dummy-webhook-secret_0123"
HEADER = "X-Telegram-Bot-Api-Secret-Token"
WEBHOOK_PATH = "/telegram_provider/"
TLD = "https://bot.example.test"

UPDATE_BODY = {
    "update_id": 1,
    "message": {
        "message_id": 5,
        "date": 1_700_000_000,
        "chat": {"id": 42, "type": "private"},
        "from": {"id": 42, "is_bot": False, "first_name": "Rider"},
        "text": "/ping",
    },
}

#: The attempt limits need a real cache; local DEBUG runs use DummyCache.
LOCMEM_CACHES = {
    **settings.CACHES,
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "telegram-verify-tests",
    },
}
DUMMY_CACHES = {
    **settings.CACHES,
    "default": {"BACKEND": "django.core.cache.backends.dummy.DummyCache"},
}


# The dev-only debug toolbar would render its panel into the responses.
@modify_settings(
    MIDDLEWARE={
        "remove": "strawberry_django.middlewares.debug_toolbar.DebugToolbarMiddleware"
    }
)
class WebhookSecretTests(TestCase):
    """`views.TelegramInbound` refuses requests without the matching header."""

    def setUp(self):
        self.ptb = MagicMock(name="ptb_application")
        self.ptb.bot = None  # Update.de_json needs no bot
        self.ptb.process_update = AsyncMock()
        # views.py binds ptb_application at import time (a known trap), so the
        # view's own name is the one to patch.
        patcher = patch("telegram_provider.views.ptb_application", self.ptb)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _post(self, data=None, headers=None):
        return self.client.post(
            WEBHOOK_PATH,
            data=UPDATE_BODY if data is None else data,
            content_type="application/json",
            headers=headers or {},
        )

    def _assert_refused(self, response):
        self.assertEqual(response.status_code, 403)
        self.assertFalse(TelegramLogs.objects.exists())
        self.ptb.process_update.assert_not_awaited()

    @override_settings(TELEGRAM_WEBHOOK_SECRET=SECRET)
    def test_matching_header_is_logged_and_processed(self):
        response = self._post(headers={HEADER: SECRET})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(TelegramLogs.objects.count(), 1)
        self.ptb.process_update.assert_awaited_once()
        update = self.ptb.process_update.await_args.args[0]
        self.assertIsInstance(update, Update)
        self.assertEqual(update.update_id, 1)

    @override_settings(TELEGRAM_WEBHOOK_SECRET=SECRET)
    def test_missing_header_is_refused(self):
        self._assert_refused(self._post())

    @override_settings(TELEGRAM_WEBHOOK_SECRET=SECRET)
    def test_wrong_header_is_refused(self):
        for value in ("", "wrong", SECRET[:-1], SECRET + "x", SECRET.upper()):
            with self.subTest(value=value):
                self._assert_refused(self._post(headers={HEADER: value}))

    @override_settings(TELEGRAM_WEBHOOK_SECRET=SECRET)
    def test_non_ascii_header_is_refused_not_an_error(self):
        for value in (SECRET[:-1] + "é", "日本語", SECRET + "\udcff"):
            with self.subTest(value=value):
                self._assert_refused(self._post(headers={HEADER: value}))

    @override_settings(TELEGRAM_WEBHOOK_SECRET=SECRET)
    def test_refused_before_the_body_is_read(self):
        # An unparseable body would raise in json.loads; the refusal comes first.
        self._assert_refused(self._post(data="not json"))

    @override_settings(TELEGRAM_WEBHOOK_SECRET="")
    def test_unset_secret_accepts_requests_as_before(self):
        response = self._post()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(TelegramLogs.objects.count(), 1)
        self.ptb.process_update.assert_awaited_once()

    @override_settings(TELEGRAM_WEBHOOK_SECRET=SECRET)
    def test_the_secret_is_the_only_authentication(self):
        # DRF's default Basic authenticator would otherwise run first, hashing a
        # password for anyone who sends one, before the secret is ever compared.
        response = self._post(
            headers={HEADER: SECRET, "Authorization": "Basic Zm9vOmJhcg=="}
        )

        self.assertEqual(response.status_code, 200)
        self.ptb.process_update.assert_awaited_once()


@override_settings(TELEGRAM_TLD=TLD)
class RegisterWebhookTests(SimpleTestCase):
    """Startup passes the secret to set_webhook on every start, tolerating errors."""

    URL = f"{TLD}/telegram_provider/"

    def setUp(self):
        patcher = patch("telegram_provider.apps.WEBHOOK_RETRY_DELAYS", (0, 0))
        patcher.start()
        self.addCleanup(patcher.stop)

    def _bot(self, current_url: str = "") -> MagicMock:
        bot = MagicMock(name="bot")
        bot.get_webhook_info = AsyncMock(return_value=SimpleNamespace(url=current_url))
        bot.set_webhook = AsyncMock(return_value=True)
        return bot

    def _register(self, bot: MagicMock) -> None:
        async_to_sync(tg_apps.register_webhook)(bot)

    @override_settings(TELEGRAM_WEBHOOK_SECRET=SECRET)
    def test_secret_is_set_on_every_start_even_when_url_is_unchanged(self):
        bot = self._bot(current_url=self.URL)

        self._register(bot)

        bot.set_webhook.assert_awaited_once_with(
            url=self.URL,
            allowed_updates=Update.ALL_TYPES,
            secret_token=SECRET,
        )

    @override_settings(TELEGRAM_WEBHOOK_SECRET=SECRET)
    def test_telegram_errors_are_retried_then_logged_and_startup_continues(self):
        for error in (NetworkError("down"), BadRequest("bad webhook")):
            with self.subTest(error=type(error).__name__):
                bot = self._bot()
                bot.set_webhook.side_effect = error

                with self.assertLogs("telegram_provider.apps", "WARNING") as logs:
                    self._register(bot)  # must not raise

                self.assertEqual(bot.set_webhook.await_count, 3)
                errors = [r for r in logs.records if r.levelno >= logging.ERROR]
                self.assertEqual(len(errors), 1)
                self.assertIn("webhook", errors[0].getMessage())
                self.assertNotIn(SECRET, "\n".join(logs.output))

    @override_settings(TELEGRAM_WEBHOOK_SECRET=SECRET)
    def test_a_retry_that_succeeds_logs_no_error(self):
        bot = self._bot()
        bot.set_webhook.side_effect = [NetworkError("blip"), True]

        with self.assertNoLogs("telegram_provider.apps", "ERROR"):
            self._register(bot)

        self.assertEqual(bot.set_webhook.await_count, 2)

    def test_secret_telegram_would_refuse_logs_a_clear_error(self):
        for value in ("has space", "semi;colon", "é" * 8, "a" * 257, "Qz9\n"):
            with self.subTest(value=value):
                bot = self._bot()
                with (
                    override_settings(TELEGRAM_WEBHOOK_SECRET=value),
                    self.assertLogs("telegram_provider.apps", "ERROR") as logs,
                ):
                    self._register(bot)

                output = "\n".join(logs.output)
                self.assertIn("TELEGRAM_WEBHOOK_SECRET", output)
                self.assertNotIn(value.strip(), output)

    def test_secret_telegram_accepts_logs_no_error(self):
        for value in ("a", "A-z_0-9", "a" * 256):
            with self.subTest(value=len(value)):
                bot = self._bot()
                with (
                    override_settings(TELEGRAM_WEBHOOK_SECRET=value),
                    self.assertNoLogs("telegram_provider.apps", "ERROR"),
                ):
                    self._register(bot)
                bot.set_webhook.assert_awaited_once()

    @override_settings(TELEGRAM_WEBHOOK_SECRET="")
    def test_unset_secret_warns_and_keeps_the_url_check(self):
        bot = self._bot(current_url=self.URL)

        with self.assertLogs("telegram_provider.apps", "WARNING") as logs:
            self._register(bot)

        self.assertIn("TELEGRAM_WEBHOOK_SECRET", "\n".join(logs.output))
        bot.set_webhook.assert_not_awaited()

    @override_settings(TELEGRAM_WEBHOOK_SECRET="")
    def test_unset_secret_sets_a_changed_url_without_a_secret(self):
        bot = self._bot(current_url="https://old.example.test/telegram_provider/")

        with self.assertLogs("telegram_provider.apps", "WARNING"):
            self._register(bot)

        bot.set_webhook.assert_awaited_once_with(
            url=self.URL, allowed_updates=Update.ALL_TYPES
        )


class StartupTests(SimpleTestCase):
    """The whole lifespan startup: /unlink is registered and webhook errors pass."""

    @override_settings(
        TELEGRAM_BOT_TOKEN="123:fake",
        TELEGRAM_TLD=TLD,
        TELEGRAM_WEBHOOK_SECRET=SECRET,
    )
    def test_startup_registers_unlink_and_survives_a_webhook_error(self):
        app = MagicMock(name="ptb_application")
        app.initialize = AsyncMock()
        app.start = AsyncMock()
        app.bot.set_webhook = AsyncMock(side_effect=NetworkError("down"))
        app.bot.get_my_commands = AsyncMock(return_value=[])
        app.bot.set_my_commands = AsyncMock()

        with (
            patch("telegram_provider.apps.Application") as application_cls,
            patch("telegram_provider.apps.ptb_application", None),
            patch("telegram_provider.apps.httpx.AsyncClient"),
            patch("telegram_provider.apps.WEBHOOK_RETRY_DELAYS", (0, 0)),
            self.assertLogs("telegram_provider.apps", "ERROR"),
        ):
            builder = application_cls.builder.return_value
            builder.token.return_value.updater.return_value.build.return_value = app
            handler = tg_apps.ASGILifespanSignalHandler(app_config=SimpleNamespace())
            async_to_sync(handler.startup)()

        self.assertIs(tg_apps.handlers_dict["unlink"]["handler"], tg_handlers.unlink)
        registered = set()
        for command_handler in app.add_handlers.call_args.args[0]:
            registered |= command_handler.commands
        self.assertIn("unlink", registered)
        self.assertIn("verify", registered)
        menu = dict(app.bot.set_my_commands.await_args.args[0])
        self.assertIn("unlink", menu)
        app.add_error_handler.assert_called_once()


class SentryScrubberTests(SimpleTestCase):
    """The webhook secret header never reaches Sentry (send_default_pii is on)."""

    def test_secret_header_is_scrubbed_and_defaults_still_apply(self):
        event = {
            "request": {
                "headers": {
                    HEADER: SECRET,
                    "Authorization": "Bearer abc",
                    "User-Agent": "kept",
                }
            }
        }

        rosak_sentry.event_scrubber.scrub_event(event)

        headers = event["request"]["headers"]
        self.assertNotEqual(headers[HEADER], SECRET)
        self.assertNotEqual(headers["Authorization"], "Bearer abc")
        self.assertEqual(headers["User-Agent"], "kept")

    def test_frame_locals_are_scrubbed_at_any_depth(self):
        # A classifier network error is logged with logger.exception: the frames of
        # the task and of requests carry the RapidAPI key inside a headers dict.
        frame_vars = {
            "headers": {"X-RapidAPI-Key": "rapid-key", "X-RapidAPI-Host": "kept"},
            "kwargs": {"headers": {"X-RapidAPI-Key": "rapid-key"}, "timeout": 30},
            "secret_token": SECRET,
            "temporary_media_id": 7,
        }
        event = {
            "exception": {
                "values": [{"stacktrace": {"frames": [{"vars": frame_vars}]}}]
            }
        }

        rosak_sentry.event_scrubber.scrub_event(event)

        self.assertNotEqual(frame_vars["headers"]["X-RapidAPI-Key"], "rapid-key")
        self.assertNotEqual(
            frame_vars["kwargs"]["headers"]["X-RapidAPI-Key"], "rapid-key"
        )
        self.assertNotEqual(frame_vars["secret_token"], SECRET)
        self.assertEqual(frame_vars["headers"]["X-RapidAPI-Host"], "kept")
        self.assertEqual(frame_vars["kwargs"]["timeout"], 30)
        self.assertEqual(frame_vars["temporary_media_id"], 7)


def _update(
    text: str | None,
    *,
    telegram_id: int = 1001,
    chat_type: str = ChatType.PRIVATE,
) -> MagicMock:
    update = MagicMock(name="update")
    update.message.text = text
    update.message.chat.type = chat_type
    update.message.from_user.id = telegram_id
    update.message.reply_html = AsyncMock()
    return update


def _reply(update: MagicMock) -> str:
    update.message.reply_html.assert_awaited_once()
    return update.message.reply_html.await_args.kwargs["text"]


@override_settings(CACHES=LOCMEM_CACHES)
@patch("telegram_provider.handlers.account_enabled", AsyncMock(return_value=True))
class VerifyHandlerTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create(
            firebase_id="verify-handler-uid", nickname="Kim <b>&</b>"
        )
        self.code = UserVerificationCode.objects.create(user=self.user, code=123456)

    def _verify(self, text: str, **kwargs) -> MagicMock:
        update = _update(text, **kwargs)
        async_to_sync(tg_handlers.verify)(update, MagicMock(name="context"))
        return update

    def _telegram_id(self, user: User | None = None) -> str | None:
        return User.objects.get(id=(user or self.user).id).telegram_id

    def _code_exists(self) -> bool:
        return UserVerificationCode.objects.filter(id=self.code.id).exists()

    def _age_code(self, minutes: float) -> None:
        UserVerificationCode.objects.filter(id=self.code.id).update(
            created=now() - timedelta(minutes=minutes)
        )

    def test_expiry_setting_is_five_minutes(self):
        # The sweep and the handler read the same setting.
        self.assertEqual(settings.VERIFICATION_CODE_EXPIRE_MINUTES, 5)

    def test_valid_code_links_then_replies(self):
        seen_at_reply = {}

        async def record_state(**_):
            user = await User.objects.aget(id=self.user.id)
            seen_at_reply["telegram_id"] = user.telegram_id
            seen_at_reply["code"] = await UserVerificationCode.objects.filter(
                id=self.code.id
            ).aexists()

        update = _update("/verify 123456")
        update.message.reply_html.side_effect = record_state
        async_to_sync(tg_handlers.verify)(update, MagicMock(name="context"))

        self.assertEqual(self._telegram_id(), "1001")
        self.assertFalse(self._code_exists())
        # The reply is sent only once the link is saved and the code deleted.
        self.assertEqual(seen_at_reply, {"telegram_id": "1001", "code": False})
        text = _reply(update)
        self.assertIn("Success", text)
        self.assertIn("Kim &lt;b&gt;&amp;&lt;/b&gt;", text)  # nickname is escaped

    def test_command_with_bot_username_and_extra_spaces_works(self):
        self._verify("/verify@rosak_bot   123456")

        self.assertEqual(self._telegram_id(), "1001")

    def test_expired_code_is_refused(self):
        self._age_code(5.5)

        update = self._verify("/verify 123456")

        self.assertIsNone(self._telegram_id())
        self.assertIn("invalid or has expired", _reply(update))

    def test_code_inside_five_minutes_is_accepted(self):
        self._age_code(4.5)

        self._verify("/verify 123456")

        self.assertEqual(self._telegram_id(), "1001")

    def test_edited_message_is_ignored(self):
        update = MagicMock(name="update")
        update.message = None  # an edited message arrives as edited_message

        async_to_sync(tg_handlers.verify)(update, MagicMock(name="context"))

        self.assertIsNone(self._telegram_id())
        self.assertTrue(self._code_exists())

    def test_code_must_be_six_ascii_digits(self):
        # "١٢٣٤٥٦" is 123456 in Arabic-Indic digits: int() accepts it.
        for text in (
            "/verify",
            "/verify 12345",
            "/verify 1234567",
            "/verify 12a456",
            "/verify ١٢٣٤٥٦",
            "/verify 123456 extra",
            "/verify +12345",
        ):
            with self.subTest(text=text):
                update = self._verify(text)
                self.assertIn("6 digit code", _reply(update))
        self.assertIsNone(self._telegram_id())
        self.assertTrue(self._code_exists())

    def test_group_chat_burns_the_code_and_links_nothing(self):
        for chat_type in (ChatType.GROUP, ChatType.SUPERGROUP):
            with self.subTest(chat_type=chat_type):
                code = UserVerificationCode.objects.create(user=self.user, code=654321)

                update = self._verify("/verify 654321", chat_type=chat_type)

                self.assertFalse(
                    UserVerificationCode.objects.filter(id=code.id).exists()
                )
                self.assertIsNone(self._telegram_id())
                self.assertIn("private chat", _reply(update))

    def test_group_reply_does_not_say_whether_the_code_existed(self):
        live = self._verify("/verify 123456", chat_type=ChatType.GROUP)
        unknown = self._verify("/verify 999999", chat_type=ChatType.GROUP)
        malformed = self._verify("/verify abc", chat_type=ChatType.GROUP)

        self.assertEqual(_reply(live), _reply(unknown))
        self.assertEqual(_reply(live), _reply(malformed))
        self.assertFalse(self._code_exists())

    def test_group_attempts_count_against_the_limits(self):
        for _ in range(5):
            self._verify("/verify 999999", chat_type=ChatType.GROUP)

        update = self._verify("/verify 123456")

        self.assertIn("Too many", _reply(update))
        self.assertIsNone(self._telegram_id())

    def test_group_burns_the_code_even_over_the_limit(self):
        for _ in range(6):
            self._verify("/verify 999999", chat_type=ChatType.GROUP)

        update = self._verify("/verify 123456", chat_type=ChatType.GROUP)

        self.assertFalse(self._code_exists())
        self.assertIn("private chat", _reply(update))

    def test_a_code_claimed_by_someone_else_first_is_refused(self):
        # Another Telegram ID consumes the code between this lookup and the claim.
        lock_user = User.objects.select_for_update

        def consume_then_lock(*args, **kwargs):
            UserVerificationCode.objects.filter(id=self.code.id).delete()
            return lock_user(*args, **kwargs)

        with patch.object(User.objects, "select_for_update", consume_then_lock):
            update = self._verify("/verify 123456")

        self.assertIsNone(self._telegram_id())
        self.assertIn("invalid or has expired", _reply(update))

    def test_link_saves_only_the_telegram_id(self):
        # A stale in-memory nickname must not overwrite a concurrent change.
        with patch.object(User, "save", autospec=True, side_effect=User.save) as save:
            self._verify("/verify 123456")

        self.assertEqual(
            set(save.call_args.kwargs["update_fields"]) - {"modified"}, {"telegram_id"}
        )

    def test_telegram_id_linked_to_another_account_is_refused(self):
        other = User.objects.create(firebase_id="verify-other-uid", telegram_id="1001")

        update = self._verify("/verify 123456")

        self.assertIsNone(self._telegram_id())
        self.assertEqual(self._telegram_id(other), "1001")
        self.assertIn("/unlink", _reply(update))
        self.assertFalse(self._code_exists())  # a matched code is used up

    def test_account_linked_to_another_telegram_id_is_refused(self):
        User.objects.filter(id=self.user.id).update(telegram_id="2002")

        update = self._verify("/verify 123456")

        self.assertEqual(self._telegram_id(), "2002")
        text = _reply(update)
        self.assertIn("/unlink", text)
        self.assertIn("other Telegram account", text)

    def test_relinking_the_same_pair_succeeds(self):
        User.objects.filter(id=self.user.id).update(telegram_id="1001")

        update = self._verify("/verify 123456")

        self.assertEqual(self._telegram_id(), "1001")
        self.assertIn("Success", _reply(update))
        self.assertFalse(self._code_exists())

    def test_integrity_error_on_save_gives_the_same_refusal(self):
        # Another account took this Telegram ID between the check and the save.
        with patch.object(User, "save", side_effect=IntegrityError("duplicate")):
            update = self._verify("/verify 123456")

        self.assertIsNone(self._telegram_id())
        self.assertIn("/unlink", _reply(update))

    def test_five_attempts_per_telegram_id(self):
        for _ in range(5):
            self.assertIn("invalid", _reply(self._verify("/verify 999999")))

        # The sixth is refused before the code is checked, even a right one.
        update = self._verify("/verify 123456")

        self.assertIn("Too many", _reply(update))
        self.assertIsNone(self._telegram_id())
        # Another Telegram ID still has its own attempts.
        self.assertIn("Success", _reply(self._verify("/verify 123456", telegram_id=7)))

    def test_sixty_attempts_overall(self):
        for telegram_id in range(1, 61):
            self._verify("/verify 999999", telegram_id=telegram_id)

        # The owner hears about the overall cap once, not once per refusal.
        with self.assertLogs("telegram_provider.handlers", "ERROR") as logs:
            update = self._verify("/verify 123456", telegram_id=500)
            self._verify("/verify 123456", telegram_id=501)

        self.assertIn("Too many", _reply(update))
        self.assertIsNone(self._telegram_id())
        self.assertEqual(len(logs.records), 1)
        self.assertIn("overall", logs.records[0].getMessage())

    def test_cache_errors_refuse_the_attempt(self):
        # Valkey down: fail closed. Only DummyCache may skip the count.
        with (
            patch(
                "django.core.cache.backends.locmem.LocMemCache.incr",
                side_effect=ConnectionError("cache down"),
            ),
            self.assertLogs("telegram_provider.handlers", "ERROR"),
        ):
            update = self._verify("/verify 123456")

        self.assertIn("Too many", _reply(update))
        self.assertIsNone(self._telegram_id())
        self.assertTrue(self._code_exists())

    def test_attempt_window_is_fifteen_minutes(self):
        for _ in range(5):
            self._verify("/verify 999999")
        started = time.time()

        # Counting must keep the window's expiry (an aset would reset it).
        clock = MagicMock(name="time")
        with (
            patch("django.core.cache.backends.base.time", clock),
            patch("django.core.cache.backends.locmem.time", clock),
        ):
            clock.time.return_value = started + 14 * 60
            self.assertIn("Too many", _reply(self._verify("/verify 999999")))

            clock.time.return_value = started + 15 * 60 + 5
            self.assertIn("invalid", _reply(self._verify("/verify 999999")))

    def test_a_counter_recreated_without_an_expiry_gets_one(self):
        # Django's Redis incr checks the key exists, then runs INCR: a counter that
        # expires in between comes back with no expiry, and the overall one would
        # then refuse every link until somebody deleted it.
        def recreated_by_incr(backend, key, delta=1, version=None):
            backend.set(key, delta, timeout=None, version=version)
            return delta

        with patch(
            "django.core.cache.backends.locmem.LocMemCache.incr", recreated_by_incr
        ):
            tg_handlers._count_verify_attempt("telegram-verify-attempts:all")

        clock = MagicMock(name="time")
        clock.time.return_value = time.time() + 15 * 60 + 5
        with (
            patch("django.core.cache.backends.base.time", clock),
            patch("django.core.cache.backends.locmem.time", clock),
        ):
            self.assertIsNone(cache.get("telegram-verify-attempts:all"))

    def test_refused_attempts_do_not_use_the_overall_budget(self):
        for _ in range(10):  # 5 counted, 5 refused by the per-ID limit
            self._verify("/verify 999999", telegram_id=1)
        for telegram_id in range(2, 56):  # 54 more: 59 counted overall
            self._verify("/verify 999999", telegram_id=telegram_id)

        update = self._verify("/verify 123456", telegram_id=500)  # the 60th

        self.assertIn("Success", _reply(update))

    def test_malformed_codes_are_not_counted(self):
        for _ in range(10):
            self._verify("/verify abc")

        self._verify("/verify 123456")

        self.assertEqual(self._telegram_id(), "1001")

    @override_settings(CACHES=DUMMY_CACHES)
    def test_dummy_cache_does_not_break_verify(self):
        # Local DEBUG runs use DummyCache, whose incr raises ValueError.
        self._verify("/verify 123456")

        self.assertEqual(self._telegram_id(), "1001")


@patch("telegram_provider.handlers.account_enabled", AsyncMock(return_value=True))
class UnlinkHandlerTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(
            firebase_id="unlink-handler-uid", telegram_id="1001"
        )
        self.other = User.objects.create(
            firebase_id="unlink-other-uid", telegram_id="2002"
        )

    def _unlink(self, **kwargs) -> MagicMock:
        update = _update("/unlink", **kwargs)
        async_to_sync(tg_handlers.unlink)(update, MagicMock(name="context"))
        return update

    def _telegram_id(self, user: User) -> str | None:
        return User.objects.get(id=user.id).telegram_id

    def test_private_chat_clears_the_senders_link_only(self):
        update = self._unlink()

        self.assertIsNone(self._telegram_id(self.user))
        self.assertEqual(self._telegram_id(self.other), "2002")
        self.assertIn("no longer linked", _reply(update))

    def test_unlinked_sender_is_told_so(self):
        update = self._unlink(telegram_id=3003)

        self.assertIn("not linked", _reply(update))
        self.assertEqual(self._telegram_id(self.user), "1001")
        self.assertEqual(self._telegram_id(self.other), "2002")

    def test_group_chat_is_refused(self):
        update = self._unlink(chat_type=ChatType.GROUP)

        self.assertEqual(self._telegram_id(self.user), "1001")
        self.assertIn("private chat", _reply(update))

    def test_edited_message_is_ignored(self):
        update = MagicMock(name="update")
        update.message = None

        async_to_sync(tg_handlers.unlink)(update, MagicMock(name="context"))

        self.assertEqual(self._telegram_id(self.user), "1001")


class HelpListsUnlinkTests(SimpleTestCase):
    def test_help_lists_unlink(self):
        update = _update("/help")

        async_to_sync(tg_handlers.help)(update, MagicMock(name="context"))

        self.assertIn("/unlink", _reply(update))
