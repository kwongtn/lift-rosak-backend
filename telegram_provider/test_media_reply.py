"""Line-chat media attaches only as a reply to the sender's own `/spot` (package 0e).

Also: `/spot` and `/link` bind their provenance to the message in THIS chat.

Handlers run with ``async_to_sync`` from the test thread, so their ORM calls see the
TestCase transaction: real rows, mocked PTB objects. S3, Celery and Telegram are
mocked; nothing leaves the process.
"""

from datetime import date, datetime
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

from asgiref.sync import async_to_sync
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from common.enums import TemporaryMediaStatus, TemporaryMediaType
from common.models import TemporaryMedia, User
from incident.models import SocialMediaLink
from operation.enums import VehicleStatus
from operation.models import Line, Vehicle, VehicleLine, VehicleType
from spotting.enums import SpottingDataSource, SpottingEventType, SpottingVehicleStatus
from spotting.models import Event, EventSource
from telegram_provider import handlers
from telegram_provider.enums import MessageDirection
from telegram_provider.models import (
    TelegramLogs,
    TelegramSocialMediaLinkLog,
    TelegramSpottingEventLog,
)

CHAT = -100
OTHER_CHAT = -200
SPOT_MESSAGE = 10
RIDER = 4242
OTHER_RIDER = 5151

KINDS = ("photo", "video", "animation", "image document", "video document")


def _inbound(message_id: int, chat_id: int) -> TelegramLogs:
    return TelegramLogs.objects.create(
        direction=MessageDirection.INBOUND,
        payload={"message": {"message_id": message_id, "chat": {"id": chat_id}}},
    )


class LineChatTestCase(TestCase):
    def setUp(self):
        super().setUp()
        for target in (
            "common.tasks.convert_temporary_media_to_media_task.apply_async",
            "common.tasks.check_temporary_media_nsfw.apply_async",
        ):
            self._start(patch(target))
        self._start(
            patch(
                "storages.backends.s3boto3.S3Boto3Storage._save",
                autospec=True,
                side_effect=lambda storage, name, content: name,
            )
        )
        self.flag = self._start(
            patch("telegram_provider.handlers.should_upload_media", return_value=True)
        )
        self.retry = self._start(
            patch(
                "telegram_provider.handlers.retry_on_error",
                new_callable=AsyncMock,
                return_value=None,
            )
        )
        self.rider = User.objects.create(
            firebase_id="reply-rider", nickname="Rider", telegram_id=str(RIDER)
        )
        self.other_rider = User.objects.create(
            firebase_id="reply-other", telegram_id=str(OTHER_RIDER)
        )
        self.vehicle = Vehicle.objects.create(
            identification_no="Set 950",
            vehicle_type=VehicleType.objects.create(
                internal_name="REPLY_VT", display_name="Reply VT"
            ),
            status=VehicleStatus.IN_SERVICE,
        )
        for code, chat in (("RPA", CHAT), ("RPB", OTHER_CHAT)):
            line = Line.objects.create(
                code=code,
                display_name=f"Reply line {code}",
                display_color="#000000",
                telegram_channel_id=str(chat),
            )
            VehicleLine.objects.create(vehicle=self.vehicle, line=line)

    def _start(self, patcher):
        mock = patcher.start()
        self.addCleanup(patcher.stop)
        return mock

    def _event(self, reporter=None) -> Event:
        return Event.objects.create(
            reporter=reporter or self.rider,
            vehicle=self.vehicle,
            type=SpottingEventType.JUST_SPOTTING,
            status=SpottingVehicleStatus.IN_SERVICE,
            spotting_date=date(2026, 12, 5),
        )

    def _spot_log(self, event, message_id=SPOT_MESSAGE, chat_id=CHAT):
        return TelegramSpottingEventLog.objects.create(
            spotting_event=event, telegram_log=_inbound(message_id, chat_id)
        )


@patch("telegram_provider.handlers.account_enabled", AsyncMock(return_value=True))
class MediaReplyTests(LineChatTestCase):
    def setUp(self):
        super().setUp()
        self.spotted = self._event()
        self._spot_log(self.spotted)
        # A newer spotting on the same line: the old rule attached to this one.
        self.latest = self._event()
        self.tg_file = MagicMock(name="tg_file")
        self.tg_file.download_as_bytearray = AsyncMock(return_value=bytearray(b"data"))

    def _message(
        self,
        kind="photo",
        *,
        sender=RIDER,
        reply_to=SPOT_MESSAGE,
        chat=CHAT,
    ) -> MagicMock:
        message = MagicMock(name="message")
        message.photo = message.video = message.animation = message.document = None
        message.caption = "caption"
        message.message_id = 99
        message.chat.id = chat
        message.from_user = None if sender is None else MagicMock(id=sender)
        if reply_to is None:
            message.reply_to_message = None
        else:
            message.reply_to_message = MagicMock(name="reply_to_message")
            message.reply_to_message.message_id = reply_to
            message.reply_to_message.chat.id = chat
        message.reply_html = AsyncMock()
        message.set_reaction = AsyncMock()
        attachment = MagicMock(
            file_id=f"{kind}-id", width=1, height=1, duration=3, file_size=10
        )
        if kind == "photo":
            message.photo = [attachment]
        elif kind in ("video", "animation"):
            attachment.file_name = "clip.mp4"
            attachment.mime_type = "video/mp4"
            setattr(message, kind, attachment)
        else:
            attachment.file_name = {
                "image document": "IMG.jpg",
                "video document": "clip.mp4",
                "pdf": "report.pdf",
            }[kind]
            attachment.mime_type = {
                "image document": "image/jpeg",
                "video document": "video/mp4",
                "pdf": "application/pdf",
            }[kind]
            message.document = attachment
        return message

    def _send(self, message: MagicMock) -> MagicMock:
        update = MagicMock(name="update", message=message)
        update.effective_chat.id = message.chat.id
        context = MagicMock(name="context")
        context.bot.get_file = AsyncMock(return_value=self.tg_file)
        async_to_sync(handlers.media)(update, context)
        return context

    def _assert_ignored(self, message: MagicMock, context: MagicMock) -> None:
        """Nothing staged, downloaded, replied or reacted."""
        self.assertFalse(TemporaryMedia.objects.exists())
        context.bot.get_file.assert_not_awaited()
        message.reply_html.assert_not_awaited()
        message.set_reaction.assert_not_awaited()
        self.retry.assert_not_awaited()

    def test_a_message_that_is_no_reply_is_ignored_before_any_query(self):
        for kind in (*KINDS, "pdf"):
            for label, message in (
                ("no reply", self._message(kind, reply_to=None)),
                ("no sender", self._message(kind, sender=None)),
            ):
                with self.subTest(kind=kind, case=label):
                    with CaptureQueriesContext(connection) as queries:
                        context = self._send(message)

                    self.assertEqual(len(queries), 0)
                    self._assert_ignored(message, context)

    def test_a_reply_that_is_not_to_the_senders_own_spot_is_ignored(self):
        gone = self._event()
        self._spot_log(gone, message_id=12)
        gone.delete()  # its log row stays, with no spotting
        for label, case in (
            ("someone else's /spot", {"sender": OTHER_RIDER}),
            # Message 10 of the other chat is not the /spot (ids are per chat).
            ("own /spot id, other chat", {"chat": OTHER_CHAT}),
            ("own message that is no /spot", {"reply_to": 11}),
            ("a deleted spotting's /spot", {"reply_to": 12}),
            ("a sender with no linked account", {"sender": 6161}),
        ):
            for kind in (*KINDS, "pdf"):
                with self.subTest(label, kind=kind):
                    message = self._message(kind, **case)

                    context = self._send(message)

                    self._assert_ignored(message, context)

    def test_each_kind_attaches_to_the_spotting_it_replies_to(self):
        for kind in KINDS:
            with self.subTest(kind):
                message = self._message(kind)

                context = self._send(message)

                upload = TemporaryMedia.objects.get()
                self.assertEqual(upload.metadata["spotting_event_id"], self.spotted.id)
                self.assertEqual(upload.uploader, self.rider)
                self.assertEqual(upload.upload_type, TemporaryMediaType.SPOTTING_EVENT)
                self.assertEqual(upload.metadata["telegram_chat_id"], CHAT)
                context.bot.get_file.assert_awaited_once_with(f"{kind}-id")
                video = kind in ("video", "animation", "video document")
                self.assertEqual(
                    upload.status,
                    TemporaryMediaStatus.AWAITING_REVIEW
                    if video
                    else TemporaryMediaStatus.PENDING,
                )
                TemporaryMedia.objects.all().delete()
                self.retry.reset_mock()

    def test_an_unsupported_file_in_reply_to_own_spot_is_refused(self):
        message = self._message("pdf")

        context = self._send(message)

        message.reply_html.assert_awaited_once_with(text="Unsupported attachment type.")
        context.bot.get_file.assert_not_awaited()
        self.assertFalse(TemporaryMedia.objects.exists())

    def test_with_uploads_off_the_reply_promises_no_publication(self):
        self.flag.return_value = False
        message = self._message()

        self._send(message)

        (text,) = [c.kwargs["text"] for c in self.retry.await_args_list]
        self.assertNotIn("publish", text)
        self.assertTrue(TemporaryMedia.objects.get().metadata["uploads_disabled"])


class HelpSpottingTests(TestCase):
    def test_it_says_photos_attach_as_a_reply_to_your_own_spot(self):
        update = MagicMock(name="update")
        update.message.reply_html = AsyncMock()

        async_to_sync(handlers.help_spotting)(update, MagicMock(name="context"))

        text = update.message.reply_html.await_args.kwargs["text"]
        self.assertIn("<b>reply</b>", text)
        self.assertIn("/spot", text)


@patch("telegram_provider.handlers.account_enabled", AsyncMock(return_value=True))
class ProvenanceIsChatScopedTests(LineChatTestCase):
    """The newest log row with the same message id belongs to another chat."""

    def _update(self, text: str, message_id: int) -> MagicMock:
        update = MagicMock(name="update")
        update.message.text = text
        update.message.message_id = message_id
        update.message.from_user.id = RIDER
        update.message.date = datetime(2026, 12, 5, 9, 0, tzinfo=ZoneInfo("UTC"))
        update.message.reply_html = AsyncMock()
        update.message.reply_text = AsyncMock()
        update.effective_chat.id = CHAT
        return update

    def test_spot_links_the_message_in_its_own_chat(self):
        EventSource.objects.get_or_create(name=SpottingDataSource.TELEGRAM)
        own = _inbound(50, CHAT)
        _inbound(50, OTHER_CHAT)  # newer, same message id

        async_to_sync(handlers.spot)(self._update("/spot Set950", 50), MagicMock())

        self.assertEqual(TelegramSpottingEventLog.objects.get().telegram_log, own)

    def test_link_links_the_message_in_its_own_chat(self):
        own = _inbound(60, CHAT)
        _inbound(60, OTHER_CHAT)  # newer, same message id
        link = SocialMediaLink.objects.create(
            url="https://example.com/post", user=self.rider
        )

        with (
            patch(
                "telegram_provider.handlers.services.submit_social_media_link",
                new_callable=AsyncMock,
                return_value=link,
            ),
            patch("rosak.permissions.has_admin_claim", AsyncMock(return_value=False)),
        ):
            async_to_sync(handlers.submit_link)(
                self._update("/link https://example.com/post", 60), MagicMock()
            )

        self.assertEqual(TelegramSocialMediaLinkLog.objects.get().telegram_log, own)
