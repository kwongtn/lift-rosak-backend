"""Upload screening (nothing is published unscreened) and incident upload rules.

Every Celery dispatch is mocked: an unpatched `apply_async` would reach the dev broker,
and the dev worker would run the task against the dev database. The classifier,
Discord, Imgur and S3 are mocked too; nothing leaves the process.
"""

import io
import json
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import requests
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils.timezone import now
from firebase_admin.exceptions import UnavailableError
from PIL import Image
from rest_framework.test import APIRequestFactory

from common.enums import (
    ClearanceType,
    FeatureFlagType,
    TemporaryMediaStatus,
    TemporaryMediaType,
)
from common.models import (
    Clearance,
    FeatureFlag,
    Media,
    TemporaryMedia,
    User,
    UserClearance,
)
from common.tasks import (
    add_width_height_to_media_task,
    check_temporary_media_nsfw,
    cleanup_temporary_media_task,
    convert_temporary_media_to_media_task,
)
from common.utils import parse_int_id
from common.views import GenericUpload
from incident.models import CalendarIncident, CalendarIncidentMedia
from operation.models import Vehicle, VehicleType
from spotting.enums import SpottingEventType, SpottingVehicleStatus
from spotting.models import Event

CONVERT_DISPATCH = "common.tasks.convert_temporary_media_to_media_task.apply_async"
NSFW_DISPATCH = "common.tasks.check_temporary_media_nsfw.apply_async"
STORAGE_URL = "storages.backends.s3boto3.S3Boto3Storage.url"
STAGED_URL = "https://storage.example.com/temporary_media/x.jpg"

S = TemporaryMediaStatus
QUEUED = "screening_queued"  # metadata marker: the signal queued screening
PUBLISHABLE = (S.CLEARED, S.TRUSTED_CLEARED, S.OVERRIDE_CLEARED)
NOT_PUBLISHABLE = tuple(s for s in S if s not in PUBLISHABLE)


def _jpeg() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (3, 2), color="blue").save(buffer, format="JPEG")
    return buffer.getvalue()


def _two_frames(image_format: str) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (3, 2), color="blue").save(
        buffer,
        format=image_format,
        save_all=True,
        append_images=[Image.new("RGB", (3, 2), color="red")],
    )
    return buffer.getvalue()


class NoBrokerTestCase(TestCase):
    """Mocks both task dispatches for every test; the mocks record what was sent."""

    def setUp(self):
        super().setUp()
        self.convert_dispatch = self._start(patch(CONVERT_DISPATCH))
        self.nsfw_dispatch = self._start(patch(NSFW_DISPATCH))
        self._start(patch(STORAGE_URL, return_value=STAGED_URL))
        self.author = User.objects.create(firebase_id="screening-author", nickname="Au")
        self.other = User.objects.create(firebase_id="screening-other", nickname="Ot")
        self.incident = CalendarIncident.objects.create(
            title="Screened incident",
            brief="brief",
            severity="MINOR",
            start_datetime=now(),
            created_by=self.author,
        )

    def _start(self, patcher):
        mock = patcher.start()
        self.addCleanup(patcher.stop)
        return mock

    def _trust(self, user: User) -> None:
        UserClearance.objects.create(
            user=user,
            clearance=Clearance.objects.get(name=ClearanceType.TRUSTED_MEDIA_UPLOADER),
        )

    def _staged(self, status=S.PENDING, uploader=None, **metadata) -> TemporaryMedia:
        """An incident upload row, created like the view does (the signal runs)."""
        return TemporaryMedia.objects.create(
            uploader=uploader or self.author,
            file="temporary_media/photo.jpg",
            upload_type=TemporaryMediaType.INCIDENT_CALENDAR_INCIDENT,
            status=status,
            metadata={"calendar_incident_id": self.incident.id, **metadata},
        )

    def _set(self, temp_media: TemporaryMedia, **fields) -> TemporaryMedia:
        TemporaryMedia.objects.filter(id=temp_media.id).update(**fields)
        temp_media.refresh_from_db()
        return temp_media


class ParseIntIdTests(TestCase):
    def test_only_a_plain_decimal_string_or_int_is_an_id(self):
        for value, expected in (
            ("12", 12),
            (12, 12),
            ("0", 0),
            ("abc", None),
            ("1.5", None),
            ("-3", None),
            (" 12", None),
            ("1_000", None),
            ("", None),
            (None, None),
            (True, None),
            ("１２", None),  # full-width digits: int() would take them
        ):
            with self.subTest(value=value):
                self.assertEqual(parse_int_id(value), expected)


class SignalSendsOnlyToScreeningTests(NoBrokerTestCase):
    def test_untrusted_pending_goes_to_the_classifier_only(self):
        with self.captureOnCommitCallbacks(execute=True):
            temp_media = self._staged()

        self.convert_dispatch.assert_not_called()
        self.nsfw_dispatch.assert_called_once_with(
            kwargs={"temporary_media_id": temp_media.id}
        )
        temp_media.refresh_from_db()
        self.assertEqual(temp_media.status, S.PENDING)

    def test_tasks_are_queued_only_once_the_row_is_committed(self):
        with self.captureOnCommitCallbacks() as callbacks:
            self._staged()

        self.nsfw_dispatch.assert_not_called()
        self.assertEqual(len(callbacks), 1)
        callbacks[0]()
        self.nsfw_dispatch.assert_called_once()

    def test_trusted_uploader_is_still_cleared_and_converted(self):
        self._trust(self.author)

        with self.captureOnCommitCallbacks(execute=True):
            temp_media = self._staged()

        temp_media.refresh_from_db()
        self.assertEqual(temp_media.status, S.TRUSTED_CLEARED)
        self.convert_dispatch.assert_called_once_with(
            kwargs={"temporary_media_id": temp_media.id}
        )
        self.nsfw_dispatch.assert_not_called()

    def test_a_held_upload_is_sent_nowhere_even_from_a_trusted_uploader(self):
        self._trust(self.other)

        with self.captureOnCommitCallbacks(execute=True):
            temp_media = self._staged(status=S.AWAITING_REVIEW, uploader=self.other)

        self.convert_dispatch.assert_not_called()
        self.nsfw_dispatch.assert_not_called()
        temp_media.refresh_from_db()
        self.assertEqual(temp_media.status, S.AWAITING_REVIEW)


class MissingRowTests(NoBrokerTestCase):
    """Tasks are queued on commit, so a missing row is gone: no endless re-queue."""

    def test_screening_and_convert_of_a_missing_row_return(self):
        FeatureFlag.objects.update_or_create(
            name=FeatureFlagType.IMAGE_UPLOAD, defaults={"enabled": True}
        )
        for task in (check_temporary_media_nsfw, convert_temporary_media_to_media_task):
            with self.subTest(task.name), patch("time.sleep") as sleep:
                result = task.apply(kwargs={"temporary_media_id": uuid4()})

                self.assertTrue(result.successful(), result.traceback)
                sleep.assert_not_called()
        self.nsfw_dispatch.assert_not_called()
        self.convert_dispatch.assert_not_called()

    def test_the_dimension_backfill_gives_up(self):
        with (
            patch("time.sleep") as sleep,
            patch.object(add_width_height_to_media_task, "apply_async") as requeue,
        ):
            result = add_width_height_to_media_task.apply(
                kwargs={
                    "filename": "missing.jpg",
                    "width": 1,
                    "height": 1,
                    "content_type": "image/jpeg",
                }
            )

        self.assertTrue(result.failed())
        sleep.assert_not_called()
        requeue.assert_not_called()


@override_settings(
    RAPID_API_KEY="test-key",
    RAPID_API_NSFW_TEST_URL="https://classifier.example.com/nsfw",
)
class NsfwCheckTests(NoBrokerTestCase):
    def _classify(
        self, temp_media, *, body=None, status_code=200, side_effect=None, staged=None
    ):
        """Run the check with storage and the classifier mocked; the `requests.post`
        mock. `staged` is the stored file's bytes, or the error reading it raises."""
        response = MagicMock(status_code=status_code)
        if isinstance(body, Exception):
            response.json.side_effect = body
        else:
            response.json.return_value = body
        staged = _jpeg() if staged is None else staged
        opened = (
            {"side_effect": staged}
            if isinstance(staged, Exception)
            else {"return_value": io.BytesIO(staged)}
        )
        with (
            patch("storages.backends.s3boto3.S3Boto3Storage.open", **opened),
            patch(
                "common.tasks.requests.post",
                return_value=response,
                side_effect=side_effect,
            ) as post,
        ):
            result = check_temporary_media_nsfw.apply(
                kwargs={"temporary_media_id": temp_media.id}
            )
        self.assertTrue(result.successful(), result.traceback)
        temp_media.refresh_from_db()
        return post

    def _pending(self, **metadata) -> TemporaryMedia:
        temp_media = self._staged(**metadata)
        self.nsfw_dispatch.reset_mock()
        self.convert_dispatch.reset_mock()
        return temp_media

    def test_a_low_score_clears_and_converts(self):
        # The row is read back from the database, so its status is a plain string:
        # the old `is not` comparison skipped every upload.
        temp_media = self._pending()

        post = self._classify(temp_media, body={"NSFW_Prob": 0.1})

        post.assert_called_once()
        self.assertEqual(post.call_args.kwargs["json"], {"url": STAGED_URL})
        self.assertGreater(post.call_args.kwargs["timeout"], 0)
        self.assertEqual(temp_media.status, S.CLEARED)
        self.assertEqual(temp_media.metadata["nsfw_probability"], 0.1)
        self.convert_dispatch.assert_called_once_with(
            kwargs={"temporary_media_id": temp_media.id}
        )

    def test_a_score_above_the_threshold_blocks(self):
        temp_media = self._pending()

        self._classify(temp_media, body={"NSFW_Prob": 0.9})

        self.assertEqual(temp_media.status, S.BLOCKED)
        self.assertEqual(temp_media.metadata["nsfw_probability"], 0.9)
        self.convert_dispatch.assert_not_called()

    def test_any_unusable_answer_holds_for_review(self):
        cases = {
            "connection error": {"side_effect": requests.ConnectionError("down")},
            "timeout": {"side_effect": requests.Timeout("slow")},
            "server error": {"status_code": 500, "body": {"NSFW_Prob": 0.1}},
            "redirect": {"status_code": 302, "body": {"NSFW_Prob": 0.1}},
            "not json": {"body": json.JSONDecodeError("bad", "<html>", 0)},
            "a list": {"body": [0.1]},
            "no score": {"body": {"message": "quota exceeded"}},
            "null score": {"body": {"NSFW_Prob": None}},
            "string score": {"body": {"NSFW_Prob": "0.1"}},
            "bool score": {"body": {"NSFW_Prob": False}},
            "nan": {"body": {"NSFW_Prob": float("nan")}},
            "infinity": {"body": {"NSFW_Prob": float("-inf")}},
            "below zero": {"body": {"NSFW_Prob": -0.5}},
            "above one": {"body": {"NSFW_Prob": 1.5}},
        }
        for label, kwargs in cases.items():
            with self.subTest(label):
                temp_media = self._pending()

                self._classify(temp_media, **kwargs)

                self.assertEqual(temp_media.status, S.AWAITING_REVIEW)
                self.assertIn("review_reason", temp_media.metadata)
                self.assertNotIn("nsfw_probability", temp_media.metadata)
                self.convert_dispatch.assert_not_called()

    def test_a_failed_check_is_logged_without_its_frames(self):
        # A send that fails half way holds the request bytes, the RapidAPI key
        # included, in frame locals that Sentry would capture with a traceback.
        temp_media = self._pending()

        with self.assertLogs("common.tasks", "ERROR") as logs:
            self._classify(temp_media, side_effect=requests.ConnectionError("reset"))

        self.assertIsNone(logs.records[0].exc_info)
        self.assertEqual(temp_media.status, S.AWAITING_REVIEW)

    def test_an_unconfigured_classifier_holds_without_calling(self):
        for setting in ("RAPID_API_KEY", "RAPID_API_NSFW_TEST_URL"):
            with self.subTest(setting), override_settings(**{setting: ""}):
                temp_media = self._pending()

                post = self._classify(temp_media, body={"NSFW_Prob": 0.1})

                post.assert_not_called()
                self.assertEqual(temp_media.status, S.AWAITING_REVIEW)
                self.convert_dispatch.assert_not_called()

    def test_a_video_is_held_for_review_without_calling(self):
        temp_media = self._pending(mime_type="video/mp4")

        post = self._classify(temp_media, body={"NSFW_Prob": 0.1})

        post.assert_not_called()
        self.assertEqual(temp_media.status, S.AWAITING_REVIEW)
        self.convert_dispatch.assert_not_called()

    def test_an_animated_image_is_held_without_calling(self):
        for image_format in ("GIF", "PNG", "WEBP"):
            with self.subTest(image_format):
                temp_media = self._pending()

                post = self._classify(
                    temp_media,
                    body={"NSFW_Prob": 0.1},
                    staged=_two_frames(image_format),
                )

                post.assert_not_called()
                self.assertEqual(temp_media.status, S.AWAITING_REVIEW)
                self.assertIn("animated", temp_media.metadata["review_reason"])
                self.convert_dispatch.assert_not_called()

    def test_a_file_that_cannot_be_read_as_an_image_is_held_without_calling(self):
        # A web upload carries no MIME type, so a video arrives like this.
        for staged in (b"\x00\x00\x00\x18ftypmp42 not an image", OSError("storage")):
            with self.subTest(staged=staged):
                temp_media = self._pending()

                post = self._classify(
                    temp_media, body={"NSFW_Prob": 0.1}, staged=staged
                )

                post.assert_not_called()
                self.assertEqual(temp_media.status, S.AWAITING_REVIEW)
                self.assertIn("unreadable", temp_media.metadata["review_reason"])
                self.convert_dispatch.assert_not_called()

    def test_a_phone_jpeg_with_extra_frames_is_still_classified(self):
        # MPO: a thumbnail or HDR gain map beside the shot, which viewers do not play.
        temp_media = self._pending()

        post = self._classify(
            temp_media, body={"NSFW_Prob": 0.1}, staged=_two_frames("MPO")
        )

        post.assert_called_once()
        self.assertEqual(temp_media.status, S.CLEARED)

    def test_a_row_no_longer_pending_is_left_alone(self):
        for status in (S.AWAITING_REVIEW, S.BLOCKED, S.OVERRIDE_CLEARED):
            with self.subTest(status):
                temp_media = self._set(self._pending(), status=status)

                post = self._classify(temp_media, body={"NSFW_Prob": 0.1})

                post.assert_not_called()
                self.assertEqual(temp_media.status, status)
                self.convert_dispatch.assert_not_called()

    def test_an_admin_decision_made_during_the_call_wins(self):
        temp_media = self._pending()

        def admin_blocks_meanwhile(*args, **kwargs):
            TemporaryMedia.objects.filter(id=temp_media.id).update(status=S.BLOCKED)
            response = MagicMock(status_code=200)
            response.json.return_value = {"NSFW_Prob": 0.1}
            return response

        self._classify(temp_media, side_effect=admin_blocks_meanwhile)

        self.assertEqual(temp_media.status, S.BLOCKED)
        self.convert_dispatch.assert_not_called()


class ConvertTaskTests(NoBrokerTestCase):
    def setUp(self):
        super().setUp()
        FeatureFlag.objects.update_or_create(
            name=FeatureFlagType.IMAGE_UPLOAD, defaults={"enabled": True}
        )

    def _convert(self, temp_media, on_discord_post=None):
        """Run the convert task with Discord, Imgur and S3 mocked; the webhook mock."""
        with (
            patch(
                "storages.backends.s3boto3.S3Boto3Storage.open",
                return_value=io.BytesIO(_jpeg()),
            ),
            patch("common.tasks.requests.get") as get,
            patch("common.tasks.DiscordWebhook") as webhook,
            patch("common.imgur_storage.ImgurStorage._save", return_value="stored"),
        ):
            get.return_value.content = _jpeg()

            def execute():
                if on_discord_post:
                    on_discord_post()
                response = MagicMock()
                response.json.return_value = {
                    "id": "discord-message-id",
                    "attachments": [{"id": "attachment-id", "filename": "photo.jpg"}],
                }
                return response

            webhook.return_value.execute.side_effect = execute
            result = convert_temporary_media_to_media_task.apply(
                kwargs={"temporary_media_id": temp_media.id}
            )
        self.assertTrue(result.successful(), result.traceback)
        temp_media.refresh_from_db()
        return webhook

    def test_only_a_cleared_status_is_converted(self):
        for status in NOT_PUBLISHABLE:
            with self.subTest(status):
                temp_media = self._set(self._staged(), status=status)

                webhook = self._convert(temp_media)

                webhook.assert_not_called()
                self.assertFalse(Media.objects.exists())
                self.assertEqual(temp_media.status, status)
                self.assertEqual(temp_media.fail_count, 0)

    def test_each_cleared_status_publishes_on_the_incident(self):
        for published, status in enumerate(PUBLISHABLE, start=1):
            with self.subTest(status):
                temp_media = self._set(self._staged(), status=status)

                self._convert(temp_media)

                self.assertEqual(temp_media.status, S.TO_DELETE)
                self.assertEqual(Media.objects.count(), published)
                # The Discord copy stays traceable after the purge: see the purge test.
                self.assertTrue(
                    Media.objects.filter(id=temp_media.metadata["media_id"]).exists()
                )
                self.assertEqual(
                    CalendarIncidentMedia.objects.filter(
                        calendar_incident=self.incident
                    ).count(),
                    published,
                )

    def test_a_gone_incident_is_an_invalid_upload_and_publishes_nothing(self):
        deleted = CalendarIncident.objects.create(
            title="Deleted", brief="b", severity="MINOR", start_datetime=now()
        )
        deleted.delete()  # soft delete
        self.assertTrue(CalendarIncident.all_objects.filter(id=deleted.id).exists())

        for label, incident_id in (
            ("soft-deleted", deleted.id),
            ("never existed", 987654321),
            ("not an id", "abc"),
            ("missing", None),
        ):
            with self.subTest(label):
                temp_media = self._staged(status=S.CLEARED)
                temp_media.metadata["calendar_incident_id"] = incident_id
                temp_media = self._set(temp_media, metadata=temp_media.metadata)

                self._convert(temp_media)

                self.assertFalse(Media.objects.exists())
                self.assertEqual(temp_media.status, S.INVALID_UPLOAD)

    def test_a_failed_link_leaves_no_published_photo(self):
        temp_media = self._set(self._staged(), status=S.CLEARED)

        with patch("common.tasks.CalendarIncidentMedia") as link_model:
            link_model.objects.create.side_effect = RuntimeError("link failed")
            self._convert(temp_media)

        self.assertFalse(Media.objects.exists())
        self.assertEqual(temp_media.status, S.CLEARED)
        self.assertEqual(temp_media.fail_count, 1)

    def test_a_spotting_photo_of_someone_elses_event_leaves_no_published_photo(self):
        vehicle = Vehicle.objects.create(
            identification_no="Set 902",
            vehicle_type=VehicleType.objects.create(
                internal_name="SCREENING_VT", display_name="Screening VT"
            ),
            status=SpottingVehicleStatus.IN_SERVICE,
        )
        event = Event.objects.create(
            reporter=self.other,
            vehicle=vehicle,
            type=SpottingEventType.JUST_SPOTTING,
            status=SpottingVehicleStatus.IN_SERVICE,
            spotting_date=now().date(),
        )
        temp_media = TemporaryMedia.objects.create(
            uploader=self.author,
            file="temporary_media/photo.jpg",
            upload_type=TemporaryMediaType.SPOTTING_EVENT,
            status=S.CLEARED,
            metadata={"spotting_event_id": event.id},
        )

        self._convert(temp_media)

        self.assertFalse(Media.objects.exists())
        self.assertEqual(temp_media.fail_count, 1)

    def test_a_decision_made_while_converting_is_kept(self):
        temp_media = self._set(self._staged(), status=S.CLEARED)

        self._convert(
            temp_media,
            on_discord_post=lambda: TemporaryMedia.objects.filter(
                id=temp_media.id
            ).update(status=S.BLOCKED),
        )

        self.assertFalse(Media.objects.exists())
        self.assertEqual(temp_media.status, S.BLOCKED)


class CleanupRetriesOnlyClearedTests(NoBrokerTestCase):
    def setUp(self):
        super().setUp()
        FeatureFlag.objects.update_or_create(
            name=FeatureFlagType.IMAGE_UPLOAD, defaults={"enabled": True}
        )

    def _row(self, status, *, age=timedelta(minutes=10), fail_count=0):
        old = now() - age
        return self._set(
            self._staged(),
            status=status,
            created=old,
            modified=old,
            fail_count=fail_count,
        )

    def _dispatched(self) -> set:
        self.convert_dispatch.reset_mock()
        cleanup_temporary_media_task.apply()
        return {
            c.kwargs["kwargs"]["temporary_media_id"]
            for c in self.convert_dispatch.call_args_list
        }

    def test_cleared_rows_are_retried_and_nothing_else(self):
        retried = {self._row(status).id for status in PUBLISHABLE}
        for status in NOT_PUBLISHABLE:
            self._row(status)

        self.assertEqual(self._dispatched(), retried)

    def test_a_recently_changed_cleared_row_waits_an_admin_release_included(self):
        # A conversion may still be running: two runs would both post to Discord.
        for status in PUBLISHABLE:
            self._row(status, age=timedelta(seconds=5))

        self.assertEqual(self._dispatched(), set())

    def test_a_row_the_cleanup_queued_waits_for_the_next_five_minutes(self):
        # A backlogged worker must not get another conversion of it every minute.
        rows = {self._row(status).id for status in PUBLISHABLE}

        self.assertEqual(self._dispatched(), rows)
        self.assertEqual(self._dispatched(), set())

    def test_retries_stop_at_five_failures(self):
        for status in PUBLISHABLE:
            self._row(status, fail_count=5)

        self.assertEqual(self._dispatched(), set())

    def test_the_purge_keeps_only_rows_marked_for_takedown(self):
        def done(uploaded_discord, **metadata):
            row = self._row(S.TO_DELETE, age=timedelta(days=31))
            return self._set(
                row, uploaded_discord=uploaded_discord, metadata=metadata
            ).id

        done(True, media_id=str(uuid4()))  # published: Media holds the reference
        done(False)  # never reached Discord
        done(True)  # converted before rows recorded their Media id: purged as before
        # The only reference to a Discord copy that never became a Media.
        marked = done(True, keep_for_takedown=True)
        recent = self._row(S.TO_DELETE, age=timedelta(days=29)).id

        cleanup_temporary_media_task.apply()

        self.assertEqual(
            set(TemporaryMedia.objects.values_list("id", flat=True)),
            {marked, recent},
        )


class ReleaseIsConvertedOnceTests(NoBrokerTestCase):
    """`/approve` queues the conversion itself, and the cleanup leaves the row alone
    for 5 minutes, so it never queues a second conversion while the first may still
    be posting to Discord. (An admin release: `TemporaryMediaAdminTests`.)"""

    def setUp(self):
        super().setUp()
        FeatureFlag.objects.update_or_create(
            name=FeatureFlagType.IMAGE_UPLOAD, defaults={"enabled": True}
        )
        old = now() - timedelta(minutes=10)
        self.held = self._set(
            self._staged(S.AWAITING_REVIEW, telegram_message_id=5, telegram_chat_id=-1),
            created=old,
            modified=old,
        )

    def _cleanup_dispatches(self) -> list:
        self.convert_dispatch.reset_mock()
        cleanup_temporary_media_task.apply()
        return [
            c.kwargs["kwargs"]["temporary_media_id"]
            for c in self.convert_dispatch.call_args_list
        ]

    def test_approve_queues_one_conversion_and_the_cleanup_waits(self):
        from telegram_provider import handlers

        User.objects.create(firebase_id="screening-admin", telegram_id="777")
        message = MagicMock(name="message")
        message.from_user.id = 777
        message.reply_to_message.message_id = 5
        message.reply_to_message.chat.id = -1
        message.reply_html = AsyncMock()

        with (
            patch("rosak.permissions.has_admin_claim", AsyncMock(return_value=True)),
            patch(
                "telegram_provider.handlers.account_enabled",
                AsyncMock(return_value=True),
            ),
        ):
            async_to_sync(handlers.approve)(MagicMock(message=message), MagicMock())

        self.held.refresh_from_db()
        self.assertEqual(self.held.status, S.OVERRIDE_CLEARED)
        self.assertGreater(self.held.modified, now() - timedelta(minutes=1))
        self.convert_dispatch.assert_called_once_with(
            kwargs={"temporary_media_id": self.held.id}
        )
        self.assertEqual(self._cleanup_dispatches(), [])


class LostScreeningIsRequeuedTests(NoBrokerTestCase):
    """A screening task lost to a broker restart or a killed worker is queued again;
    rows from before the marker existed never are."""

    def setUp(self):
        super().setUp()
        FeatureFlag.objects.update_or_create(
            name=FeatureFlagType.IMAGE_UPLOAD, defaults={"enabled": True}
        )

    def _pending(self, *, age=timedelta(minutes=10), fail_count=0, marked=True):
        row = self._staged()  # the signal queues it for screening
        metadata = {k: v for k, v in row.metadata.items() if marked or k != QUEUED}
        old = now() - age
        return self._set(
            row, metadata=metadata, created=old, modified=old, fail_count=fail_count
        )

    def _requeued(self) -> list:
        self.nsfw_dispatch.reset_mock()
        cleanup_temporary_media_task.apply()
        return [
            c.kwargs["kwargs"]["temporary_media_id"]
            for c in self.nsfw_dispatch.call_args_list
        ]

    def test_the_signal_marks_only_the_rows_it_queues_for_screening(self):
        self._trust(self.other)
        with self.captureOnCommitCallbacks(execute=True):
            queued = self._staged()
            held = self._staged(S.AWAITING_REVIEW)
            trusted = self._staged(uploader=self.other)

        self.nsfw_dispatch.assert_called_once_with(
            kwargs={"temporary_media_id": queued.id}
        )
        for row, marked in ((queued, True), (held, False), (trusted, False)):
            row.refresh_from_db()
            self.assertEqual(row.metadata.get(QUEUED), marked or None)

    def test_a_marked_row_left_pending_for_five_minutes_is_requeued(self):
        lost = self._pending()

        self.assertEqual(self._requeued(), [lost.id])

        lost.refresh_from_db()
        self.assertEqual(lost.status, S.PENDING)
        self.assertEqual(lost.fail_count, 1)
        # The re-queue counts as a change: the next minute's run waits again.
        self.assertEqual(self._requeued(), [])

    def test_fresh_unmarked_exhausted_and_screened_rows_are_not_requeued(self):
        rows = {
            "fresh": (self._pending(age=timedelta(minutes=2)), 0),
            "old backlog, no marker": (
                self._pending(marked=False, age=timedelta(days=90)),
                0,
            ),
            "exhausted": (self._pending(fail_count=5), 5),
            "screened": (self._set(self._pending(), status=S.CLEARED), 0),
        }

        self.assertEqual(self._requeued(), [])

        for label, (row, fail_count) in rows.items():
            with self.subTest(label):
                row.refresh_from_db()
                self.assertEqual(row.fail_count, fail_count)


class IncidentUploadTests(NoBrokerTestCase):
    def setUp(self):
        super().setUp()
        self.is_admin = self._start(
            patch("common.views.has_admin_claim", AsyncMock(return_value=False))
        )

    def _post(self, user: User, related_id) -> object:
        """POST an incident upload as `user`; tasks queued on commit are run."""
        fields = {
            "upload_type": TemporaryMediaType.INCIDENT_CALENDAR_INCIDENT,
            "image": SimpleUploadedFile("photo.jpg", _jpeg()),
        }
        if related_id is not None:
            fields["related_id"] = str(related_id)
        request = APIRequestFactory().post("/upload/", fields, format="multipart")
        with (
            patch("common.views.FirebaseUser") as firebase_user,
            patch(
                "storages.backends.s3boto3.S3Boto3Storage._save",
                autospec=True,
                side_effect=lambda storage, name, content: name,
            ),
        ):
            firebase_user.return_value.get_current_user = AsyncMock(return_value=user)
            with self.captureOnCommitCallbacks(execute=True):
                response = GenericUpload.as_view()(request)
        response.render()
        return response

    def test_a_bad_or_unknown_incident_is_404_and_stores_nothing(self):
        deleted = CalendarIncident.objects.create(
            title="Deleted", brief="b", severity="MINOR", start_datetime=now()
        )
        deleted.delete()  # soft delete

        for label, related_id in (
            ("not an integer", "abc"),
            ("a decimal", "1.5"),
            ("never existed", 987654321),
            ("out of range", "9" * 30),
            ("soft-deleted", deleted.id),
            ("missing", None),
        ):
            with self.subTest(label):
                response = self._post(self.author, related_id)

                self.assertEqual(response.status_code, 404)
                # The web drops a queued photo only on a 404 with no body.
                self.assertEqual(response.content, b"")
                self.assertFalse(TemporaryMedia.objects.exists())

    def test_the_author_upload_is_screened_as_before(self):
        response = self._post(self.author, self.incident.id)

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.content, b"")
        temp_media = TemporaryMedia.objects.get()
        self.assertEqual(temp_media.status, S.PENDING)
        self.assertEqual(temp_media.metadata["calendar_incident_id"], self.incident.id)
        self.nsfw_dispatch.assert_called_once()

    def test_an_admin_upload_to_anothers_incident_is_screened_as_before(self):
        self.is_admin.return_value = True

        response = self._post(self.other, self.incident.id)

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.content, b"")
        self.assertEqual(TemporaryMedia.objects.get().status, S.PENDING)

    def test_anyone_else_is_held_for_review(self):
        response = self._post(self.other, self.incident.id)

        self.assertEqual(response.status_code, 201)
        self.assertEqual(json.loads(response.content), {"status": "AWAITING_REVIEW"})
        temp_media = TemporaryMedia.objects.get()
        self.assertEqual(temp_media.status, S.AWAITING_REVIEW)
        self.assertEqual(temp_media.uploader, self.other)
        self.convert_dispatch.assert_not_called()
        self.nsfw_dispatch.assert_not_called()

    def test_a_trusted_uploader_is_still_held_on_anothers_incident(self):
        self._trust(self.other)

        response = self._post(self.other, self.incident.id)

        self.assertEqual(json.loads(response.content), {"status": "AWAITING_REVIEW"})
        self.assertEqual(TemporaryMedia.objects.get().status, S.AWAITING_REVIEW)
        self.convert_dispatch.assert_not_called()

    def test_a_failing_admin_check_holds(self):
        self.is_admin.side_effect = UnavailableError("firebase down")

        response = self._post(self.other, self.incident.id)

        self.assertEqual(response.status_code, 201)
        self.assertEqual(TemporaryMedia.objects.get().status, S.AWAITING_REVIEW)

    def test_an_incident_without_an_author_holds_non_admins(self):
        self.incident.created_by = None
        self.incident.save()

        response = self._post(self.other, self.incident.id)

        self.assertEqual(TemporaryMedia.objects.get().status, S.AWAITING_REVIEW)
        self.assertEqual(response.status_code, 201)


# Tests run with DEBUG off, so the toolbar's URLs are not mounted; keep it hidden.
@override_settings(
    DEBUG_TOOLBAR_CONFIG={"SHOW_TOOLBAR_CALLBACK": lambda request: False}
)
class TemporaryMediaAdminTests(NoBrokerTestCase):
    def setUp(self):
        super().setUp()
        admin = get_user_model().objects.create_superuser(
            "screening-admin", "admin@example.com", "pw"
        )
        self.client.force_login(admin)
        self.held = self._staged(
            status=S.AWAITING_REVIEW,
            uploader=self.other,
            review_reason="NSFW check failed",
        )
        self.changelist = reverse("admin:common_temporarymedia_changelist")

    def test_the_change_page_shows_the_metadata(self):
        response = self.client.get(
            reverse("admin:common_temporarymedia_change", args=[self.held.id])
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "review_reason")
        self.assertContains(response, "NSFW check failed")

    def test_the_changelist_filters_by_status_and_searches_by_uploader(self):
        self._staged(status=S.BLOCKED)

        held = self.client.get(self.changelist, {"status__exact": S.AWAITING_REVIEW})
        searched = self.client.get(self.changelist, {"q": "Ot"})

        self.assertEqual(held.status_code, 200)
        self.assertEqual(list(held.context["cl"].result_list), [self.held])
        self.assertEqual(searched.status_code, 200)
        self.assertEqual(list(searched.context["cl"].result_list), [self.held])

    def test_the_media_changelist_searches_by_uploader(self):
        response = self.client.get(reverse("admin:common_media_changelist"), {"q": "x"})

        self.assertEqual(response.status_code, 200)

    def test_an_admin_releases_a_held_upload(self):
        FeatureFlag.objects.update_or_create(
            name=FeatureFlagType.IMAGE_UPLOAD, defaults={"enabled": True}
        )

        response = self.client.post(
            reverse("admin:common_temporarymedia_change", args=[self.held.id]),
            {"status": S.OVERRIDE_CLEARED},
        )

        self.assertEqual(response.status_code, 302)
        self.held.refresh_from_db()
        self.assertEqual(self.held.status, S.OVERRIDE_CLEARED)
        # The save set `modified`: the cleanup converts it after 5 minutes.
        cleanup_temporary_media_task.apply()
        self.convert_dispatch.assert_not_called()
        self._set(self.held, modified=now() - timedelta(minutes=6))
        cleanup_temporary_media_task.apply()
        self.convert_dispatch.assert_called_once_with(
            kwargs={"temporary_media_id": self.held.id}
        )
