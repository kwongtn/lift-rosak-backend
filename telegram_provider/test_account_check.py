"""Every Telegram path that acts as a linked account asks Firebase first.

Owner decision: a disabled or deleted Firebase account, and a lookup that fails,
are refused before anything is written. ``firebase_admin.auth.get_user`` is
mocked in every test, so nothing reaches Firebase. Handlers run with
``async_to_sync`` on real rows with mocked PTB objects.
"""

import re
import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

from asgiref.sync import async_to_sync
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.db import transaction
from django.test import SimpleTestCase, override_settings
from firebase_admin import auth
from telegram.constants import ChatType

from common.enums import TemporaryMediaStatus, TemporaryMediaType
from common.models import TemporaryMedia, User, UserVerificationCode
from incident.models import SocialMediaLink
from spotting.enums import SpottingDataSource
from spotting.models import Event, EventSource
from telegram_provider import handlers
from telegram_provider.apps import handlers_dict
from telegram_provider.models import TelegramSocialMediaLinkLog
from telegram_provider.test_media_reply import (
    CHAT,
    RIDER,
    SPOT_MESSAGE,
    LineChatTestCase,
    _inbound,
)

REFUSED_TEXT = "Sorry, I cannot do that right now. Please try again later."
ENABLED = SimpleNamespace(disabled=False)
REFUSALS = {
    "disabled": {"return_value": SimpleNamespace(disabled=True)},
    "deleted": {"side_effect": auth.UserNotFoundError("no such account")},
    "lookup fails": {"side_effect": ConnectionError("firebase is unreachable")},
}
NEWCOMER = 9999
LOCMEM = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "telegram-account-check",
    }
}
# command (or "media") -> the scenario that exercises it
SCENARIOS = {
    "delete": "_delete",
    "spot": "_spot",
    "s": "_spot",
    "link": "_link",
    "deletelink": "_deletelink",
    "fav": "_fav",
    "approve": "_approve",
    "verify": "_verify",
    "unlink": "_unlink",
    "media": "_media",
}
# These answer from the chat alone and never act as an account.
READ_ONLY = {"ping", "help", "dadjoke", "help_spotting", "spotting_today"}


class AccountEnabledTests(SimpleTestCase):
    def _ask(self, **lookup) -> tuple[bool, MagicMock]:
        from telegram_provider.accounts import account_enabled

        with patch("firebase_admin.auth.get_user", **lookup) as get_user:
            allowed = async_to_sync(account_enabled)(
                SimpleNamespace(firebase_id="uid-1")
            )
        return allowed, get_user

    def test_an_enabled_account_is_allowed(self):
        allowed, get_user = self._ask(return_value=ENABLED)

        self.assertIs(allowed, True)
        get_user.assert_called_once_with("uid-1")

    def test_disabled_deleted_and_failing_lookups_are_refused(self):
        for label, lookup in REFUSALS.items():
            with self.subTest(label):
                self.assertIs(self._ask(**lookup)[0], False)

    def test_an_answer_that_does_not_say_enabled_is_refused(self):
        self.assertIs(self._ask(return_value=SimpleNamespace())[0], False)

    def test_a_failed_lookup_logs_the_error_type_only(self):
        with self.assertLogs("telegram_provider.accounts", "WARNING") as logs:
            self._ask(side_effect=auth.UserNotFoundError("no user uid-1"))

        output = "\n".join(logs.output)
        self.assertIn("UserNotFoundError", output)
        self.assertNotIn("uid-1", output)

    def test_a_slow_lookup_is_refused_in_bounded_time(self):
        def slow(_uid):
            time.sleep(1)
            return ENABLED

        with patch("telegram_provider.accounts.LOOKUP_TIMEOUT_SECONDS", 0.05):
            started = time.monotonic()
            allowed, _ = self._ask(side_effect=slow)

        self.assertIs(allowed, False)
        self.assertLess(time.monotonic() - started, 0.8)

    def test_nothing_is_cached(self):
        from telegram_provider.accounts import account_enabled

        user = SimpleNamespace(firebase_id="uid-1")
        records = [ENABLED, SimpleNamespace(disabled=True)]
        with patch("firebase_admin.auth.get_user", side_effect=records) as get_user:
            first = async_to_sync(account_enabled)(user)
            second = async_to_sync(account_enabled)(user)

        self.assertEqual((first, second), (True, False))
        self.assertEqual(get_user.call_count, 2)


@override_settings(CACHES=LOCMEM)
class AccountCheckedPathsTests(LineChatTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.lookup = self._start(patch("firebase_admin.auth.get_user"))
        self._start(
            patch("rosak.permissions.has_admin_claim", AsyncMock(return_value=True))
        )
        self.submit = self._start(
            patch(
                "telegram_provider.handlers.services.submit_social_media_link",
                new_callable=AsyncMock,
            )
        )
        self.remove_link = self._start(
            patch(
                "telegram_provider.handlers.services.delete_social_media_link",
                new_callable=AsyncMock,
            )
        )
        EventSource.objects.get_or_create(name=SpottingDataSource.TELEGRAM)

    def _command(
        self, text: str, *, sender: int = RIDER, reply_to: int | None = None
    ) -> MagicMock:
        update = MagicMock(name="update")
        message = update.message
        message.text = text
        message.message_id = 99
        message.chat.id = CHAT
        message.chat.type = ChatType.PRIVATE
        message.from_user.id = sender
        message.date = datetime(2026, 12, 5, 9, 0, tzinfo=ZoneInfo("UTC"))
        message.reply_html = AsyncMock()
        message.reply_text = AsyncMock()
        if reply_to is None:
            message.reply_to_message = None
        else:
            message.reply_to_message.message_id = reply_to
            message.reply_to_message.chat.id = CHAT
        update.effective_chat.id = CHAT
        _inbound(message.message_id, CHAT)
        return update

    # Each scenario returns (handler, update, context, acted, firebase_id):
    # acted() is True once the command did what it is for.

    def _delete(self):
        event = self._event()
        self._spot_log(event)
        update = self._command("/delete", reply_to=SPOT_MESSAGE)

        def acted():
            return not Event.objects.filter(pk=event.pk).exists()

        return handlers.delete, update, MagicMock(), acted, "reply-rider"

    def _spot(self):
        update = self._command("/spot Set950")

        def acted():
            return Event.objects.exists()

        return handlers.spot, update, MagicMock(), acted, "reply-rider"

    def _link(self):
        self.submit.return_value = SocialMediaLink.objects.create(
            url="https://example.com/post", user=self.rider
        )
        update = self._command("/link https://example.com/post")

        def acted():
            return self.submit.await_count > 0

        return handlers.submit_link, update, MagicMock(), acted, "reply-rider"

    def _deletelink(self):
        link = SocialMediaLink.objects.create(
            url="https://example.com/mine", user=self.rider
        )
        TelegramSocialMediaLinkLog.objects.create(
            social_media_link=link, telegram_log=_inbound(61, CHAT)
        )
        update = self._command("/deletelink", reply_to=61)

        def acted():
            return self.remove_link.await_count > 0

        return handlers.delete_link, update, MagicMock(), acted, "reply-rider"

    def _fav(self):
        self._event()
        update = self._command("/fav")

        def acted():
            texts = [
                c.kwargs["text"] for c in update.message.reply_html.await_args_list
            ]
            return any("favourite vehicle for this line is" in t for t in texts)

        return handlers.favourite_vehicle, update, MagicMock(), acted, "reply-rider"

    def _approve(self):
        held = TemporaryMedia.objects.create(
            uploader=self.rider,
            upload_type=TemporaryMediaType.SPOTTING_EVENT,
            status=TemporaryMediaStatus.AWAITING_REVIEW,
            file=ContentFile(b"data", name="held.mp4"),
            metadata={"telegram_message_id": 62, "telegram_chat_id": CHAT},
        )
        update = self._command("/approve", reply_to=62)

        def acted():
            held.refresh_from_db()
            return held.status != TemporaryMediaStatus.AWAITING_REVIEW

        return handlers.approve, update, MagicMock(), acted, "reply-rider"

    def _verify(self):
        newcomer = User.objects.create(firebase_id="verify-newcomer")
        UserVerificationCode.objects.create(user=newcomer, code=654321)
        update = self._command("/verify 654321", sender=NEWCOMER)

        def acted():
            return User.objects.get(pk=newcomer.pk).telegram_id is not None

        return handlers.verify, update, MagicMock(), acted, "verify-newcomer"

    def _unlink(self):
        update = self._command("/unlink")

        def acted():
            return User.objects.get(pk=self.rider.pk).telegram_id is None

        return handlers.unlink, update, MagicMock(), acted, "reply-rider"

    def _media(self):
        self._spot_log(self._event())
        update = self._command("", reply_to=SPOT_MESSAGE)
        message = update.message
        message.photo = [MagicMock(file_id="photo-id", width=1, height=1, file_size=9)]
        message.video = message.animation = message.document = None
        message.caption = None
        tg_file = MagicMock(name="tg_file")
        tg_file.download_as_bytearray = AsyncMock(return_value=bytearray(b"data"))
        context = MagicMock(name="context")
        context.bot.get_file = AsyncMock(return_value=tg_file)

        def acted():
            return TemporaryMedia.objects.exists()

        return handlers.media, update, context, acted, "reply-rider"

    def test_every_command_is_account_checked_or_read_only(self):
        self.assertEqual(set(handlers_dict), (set(SCENARIOS) - {"media"}) | READ_ONLY)

    def test_an_enabled_account_acts(self):
        for command, scenario in SCENARIOS.items():
            with self.subTest(command), transaction.atomic():
                self.lookup.reset_mock(return_value=True, side_effect=True)
                self.lookup.return_value = ENABLED
                self.retry.reset_mock()
                handler, update, context, acted, uid = getattr(self, scenario)()

                async_to_sync(handler)(update, context)

                self.assertTrue(acted())
                self.lookup.assert_called_once_with(uid)
                transaction.set_rollback(True)

    def test_a_refused_account_changes_nothing(self):
        for command, scenario in SCENARIOS.items():
            for label, lookup in REFUSALS.items():
                with self.subTest(command, lookup=label), transaction.atomic():
                    self.lookup.reset_mock(return_value=True, side_effect=True)
                    self.lookup.configure_mock(**lookup)
                    self.retry.reset_mock()
                    handler, update, context, acted, uid = getattr(self, scenario)()

                    async_to_sync(handler)(update, context)

                    self.assertFalse(acted())
                    self.lookup.assert_called_once_with(uid)
                    self._assert_refusal_reply(command, update, context)
                    transaction.set_rollback(True)

    def _assert_refusal_reply(self, command, update, context):
        reply = update.message.reply_html
        if command == "media":
            # Silent, as for every other message the handler does not act on.
            reply.assert_not_awaited()
            self.retry.assert_not_awaited()
            context.bot.get_file.assert_not_awaited()
        elif command == "verify":
            # The same reply as a wrong code, and the code is used up.
            self.assertIn("invalid or has expired", reply.await_args.kwargs["text"])
            self.assertFalse(UserVerificationCode.objects.filter(code=654321).exists())
        elif command == "unlink":
            # A deleted account is refused for ever, so name the way out, not why.
            reply.assert_awaited_once()
            said = reply.await_args.kwargs["text"]
            self.assertTrue(said.startswith(REFUSED_TEXT), said)
            self.assertIn("site admin", said)
            words = re.sub("<[^>]*>", "", said)  # the link's address aside
            self.assertNotRegex(words, "(?i)disabled|deleted|firebase|google")
        else:
            reply.assert_awaited_once_with(text=REFUSED_TEXT)
            self.retry.assert_not_awaited()

    def test_a_code_reissued_to_another_account_during_the_check_links_nobody(self):
        newcomer = User.objects.create(firebase_id="verify-newcomer")
        other = User.objects.create(firebase_id="verify-other")
        UserVerificationCode.objects.create(user=newcomer, code=654321)

        # The check is faked here: the real one runs its lookup on another thread,
        # which cannot see this test's transaction.
        async def reissued_meanwhile(_user):
            await UserVerificationCode.objects.all().adelete()
            await UserVerificationCode.objects.acreate(user=other, code=654321)
            return True

        update = self._command("/verify 654321", sender=NEWCOMER)

        with patch(
            "telegram_provider.handlers.account_enabled",
            AsyncMock(side_effect=reissued_meanwhile),
        ):
            async_to_sync(handlers.verify)(update, MagicMock())

        self.assertFalse(User.objects.filter(telegram_id=str(NEWCOMER)).exists())

    def test_an_unlinked_sender_is_told_to_verify_without_a_lookup(self):
        for command in ("_delete", "_spot", "_link", "_deletelink", "_fav", "_approve"):
            with self.subTest(command), transaction.atomic():
                handler, update, context, acted, _ = getattr(self, command)()
                update.message.from_user.id = NEWCOMER

                async_to_sync(handler)(update, context)

                self.assertFalse(acted())
                text = update.message.reply_html.await_args.kwargs["text"]
                self.assertIn("/verify", text)
                transaction.set_rollback(True)
        self.lookup.assert_not_called()

    def test_an_edited_command_is_ignored(self):
        update = MagicMock(name="update")
        update.message = None

        for handler in (
            handlers.delete,
            handlers.spot,
            handlers.submit_link,
            handlers.delete_link,
            handlers.favourite_vehicle,
            handlers.approve,
        ):
            with self.subTest(handler.__name__):
                async_to_sync(handler)(update, MagicMock())

        self.lookup.assert_not_called()
