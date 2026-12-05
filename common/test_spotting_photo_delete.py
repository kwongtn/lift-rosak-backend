"""Deleting a spotting must not leave its photo public (package 0c).

On every delete path the spotting's photos are hidden (`Media.hidden_at`) and its
queued uploads withdrawn (`TO_DELETE`); public paths skip hidden photos; a photo that
nothing links to names its uploader only to that user and admins.

Every Celery dispatch is mocked, and so are Discord, Imgur and S3: nothing leaves the
process. Handlers and resolvers run on this thread (`async_to_sync`, async tests), so
they see the TestCase transaction.
"""

import io
from datetime import date, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from asgiref.sync import async_to_sync, sync_to_async
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.timezone import now
from PIL import Image
from rest_framework.test import APIRequestFactory
from strawberry.relay import GlobalID

from common import tasks
from common.enums import FeatureFlagType, TemporaryMediaStatus, TemporaryMediaType
from common.models import FeatureFlag, Media, TemporaryMedia, User
from common.tasks import (
    KEEP_FOR_TAKEDOWN,
    cleanup_temporary_media_task,
    convert_temporary_media_to_media_task,
)
from common.views import GenericUpload
from incident.models import (
    CalendarIncident,
    CalendarIncidentMedia,
    StationIncident,
    VehicleIncident,
)
from operation.enums import AssetStatus, AssetType
from operation.models import (
    Asset,
    AssetMedia,
    Station,
    StationMedia,
    Vehicle,
    VehicleType,
)
from reporting.enums import ReportType
from reporting.models import Report, ReportMedia
from rosak.tests import execute_graphql_async
from spotting.enums import SpottingEventType, SpottingVehicleStatus
from spotting.models import Event, EventMedia
from telegram_provider import handlers as tg_handlers
from telegram_provider.enums import MessageDirection
from telegram_provider.models import TelegramLogs, TelegramSpottingEventLog

S = TemporaryMediaStatus
CONVERT_DISPATCH = "common.tasks.convert_temporary_media_to_media_task.apply_async"
NSFW_DISPATCH = "common.tasks.check_temporary_media_nsfw.apply_async"
STORAGE_URL = "storages.backends.s3boto3.S3Boto3Storage.url"

FEED = "{ medias(first: 50) { edges { node { id uploader { nickname } } } } }"
NODE = "query ($id: ID!) { media(id: $id) { id uploader { nickname } } }"
PERIODS = "{ mediasGroupByPeriod(type: YEAR) { count medias { id } } }"
PROFILE = "query ($id: ID!) { publicUser(id: $id) { mediaCount } }"
EVENTS = "{ events { id mediaCount medias { id } } }"
INCIDENTS = "{ calendarIncidents { id medias { id } } }"
DELETE_EVENT = "mutation ($id: ID!) { deleteEvent(input: {id: $id}) { ok } }"


def _jpeg() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (3, 2), color="blue").save(buffer, format="JPEG")
    return buffer.getvalue()


class SpottingPhotoTestCase(TestCase):
    def setUp(self):
        super().setUp()
        for target in (CONVERT_DISPATCH, NSFW_DISPATCH):
            self._start(patch(target))
        self._start(patch(STORAGE_URL, return_value="https://storage.test/x.jpg"))
        self.reporter = User.objects.create(
            firebase_id="delete-reporter", nickname="Reporter", telegram_id="4242"
        )
        self.stranger = User.objects.create(firebase_id="delete-stranger")
        self.admin = User.objects.create(firebase_id="delete-admin")
        self.vehicle = Vehicle.objects.create(
            identification_no="Set 940",
            vehicle_type=VehicleType.objects.create(
                internal_name="DELETE_VT", display_name="Delete VT"
            ),
            status=SpottingVehicleStatus.IN_SERVICE,
        )

    def _start(self, patcher):
        mock = patcher.start()
        self.addCleanup(patcher.stop)
        return mock

    def _event(self, *, anonymous: bool = True, vehicle=None) -> Event:
        return Event.objects.create(
            reporter=self.reporter,
            vehicle=vehicle or self.vehicle,
            type=SpottingEventType.JUST_SPOTTING,
            status=SpottingVehicleStatus.IN_SERVICE,
            spotting_date=date(2026, 12, 1),
            is_anonymous=anonymous,
        )

    def _media(self) -> Media:
        # Dimensions set: an empty one makes the image field read the file (Imgur).
        return Media.objects.create(
            uploader=self.reporter, file="photo.jpg", width=1, height=1
        )

    def _photo(self, event: Event) -> Media:
        media = self._media()
        EventMedia.objects.create(event=event, media=media)
        return media

    def _upload(self, event_id, status=S.CLEARED, **fields) -> TemporaryMedia:
        upload = TemporaryMedia.objects.create(
            uploader=self.reporter,
            file="temporary_media/photo.jpg",
            upload_type=TemporaryMediaType.SPOTTING_EVENT,
            status=status,
            metadata={"spotting_event_id": event_id},
        )
        if fields:
            TemporaryMedia.objects.filter(id=upload.id).update(**fields)
            upload.refresh_from_db()
        return upload

    async def _query(self, query, variables=None, viewer=None):
        """`self.admin` is the only admin."""
        claim = AsyncMock(side_effect=lambda user: user.id == self.admin.id)
        with patch("common.schema.loaders.has_admin_claim", new=claim):
            result = await execute_graphql_async(query, variables, user=viewer)
        self.assertIsNone(result.errors)
        return result.data

    def _assert_withdrawn(self, photo: Media, *uploads: TemporaryMedia) -> None:
        photo.refresh_from_db()
        self.assertIsNotNone(photo.hidden_at)
        self.assertFalse(EventMedia.objects.filter(media=photo).exists())
        for upload in uploads:
            upload.refresh_from_db()
            self.assertEqual(upload.status, S.TO_DELETE)


class DeletePathTests(SpottingPhotoTestCase):
    def test_deleting_on_the_web_hides_the_photo_and_withdraws_every_upload(self):
        event = self._event()
        photo = self._photo(event)
        queued_telegram = self._upload(event.id)  # Telegram stores an int
        queued_web = self._upload(str(event.id), status=S.PENDING)  # the web, a string
        held = self._upload(event.id, status=S.AWAITING_REVIEW)
        on_discord = self._upload(event.id, uploaded_discord=True)
        published = self._upload(
            event.id,
            status=S.TO_DELETE,
            uploaded_discord=True,
            metadata={"spotting_event_id": event.id, "media_id": str(photo.id)},
        )
        other_event = self._event()
        untouched = self._upload(other_event.id)

        with patch(
            "rosak.permissions.IsRecaptchaChallengePassed.has_permission",
            return_value=True,
        ):
            data = async_to_sync(self._query)(
                DELETE_EVENT, {"id": str(event.id)}, self.reporter
            )

        self.assertTrue(data["deleteEvent"]["ok"])
        self._assert_withdrawn(
            photo, queued_telegram, queued_web, held, on_discord, published
        )
        # Only a Discord copy that never became a Media needs its row for a takedown.
        self.assertEqual(on_discord.metadata[KEEP_FOR_TAKEDOWN], True)
        for upload in (queued_telegram, queued_web, held, published):
            self.assertNotIn(KEEP_FOR_TAKEDOWN, upload.metadata)
        untouched.refresh_from_db()
        self.assertEqual(untouched.status, S.CLEARED)

    def _telegram_delete(self, event: Event | None) -> MagicMock:
        log = TelegramLogs.objects.create(
            direction=MessageDirection.INBOUND,
            payload={"message": {"message_id": 10, "chat": {"id": -100}}},
        )
        TelegramSpottingEventLog.objects.create(spotting_event=event, telegram_log=log)
        message = MagicMock(name="message")
        message.from_user.id = 4242
        message.reply_to_message.message_id = 10
        message.reply_to_message.chat.id = -100
        message.reply_html = AsyncMock()
        update = MagicMock(name="update", message=message)
        with (
            patch("telegram_provider.handlers.retry_on_error", new_callable=AsyncMock),
            patch(
                "telegram_provider.handlers.account_enabled",
                AsyncMock(return_value=True),
            ),
        ):
            async_to_sync(tg_handlers.delete)(update, MagicMock(name="context"))
        return message

    def test_telegram_delete_hides_the_photo_and_withdraws_uploads(self):
        event = self._event()
        photo = self._photo(event)
        upload = self._upload(event.id)

        message = self._telegram_delete(event)

        message.reply_html.assert_not_awaited()
        self.assertFalse(Event.objects.filter(id=event.id).exists())
        self._assert_withdrawn(photo, upload)

    def test_telegram_delete_of_a_log_whose_spotting_is_gone_says_not_found(self):
        # The log's spotting_event is SET_NULL when the spotting goes; the handler
        # crashed on it.
        message = self._telegram_delete(None)

        message.reply_html.assert_awaited_once_with(
            text="No spotting entry found for this message."
        )

    def _admin_client(self):
        admin = get_user_model().objects.create_superuser(
            "delete-admin", "admin@example.com", "pw"
        )
        self.client.force_login(admin)

    @override_settings(
        DEBUG_TOOLBAR_CONFIG={"SHOW_TOOLBAR_CALLBACK": lambda request: False}
    )
    def test_admin_delete_hides_the_photo(self):
        self._admin_client()
        event = self._event()
        photo = self._photo(event)
        upload = self._upload(event.id)

        response = self.client.post(
            reverse("admin:spotting_event_delete", args=[event.id]), {"post": "yes"}
        )

        self.assertEqual(response.status_code, 302)
        self.assertFalse(Event.objects.filter(id=event.id).exists())
        self._assert_withdrawn(photo, upload)

    @override_settings(
        DEBUG_TOOLBAR_CONFIG={"SHOW_TOOLBAR_CALLBACK": lambda request: False}
    )
    def test_admin_bulk_delete_hides_every_photo(self):
        self._admin_client()
        events = [self._event(), self._event(anonymous=False)]
        photos = [self._photo(event) for event in events]
        uploads = [self._upload(event.id) for event in events]

        response = self.client.post(
            reverse("admin:spotting_event_changelist"),
            {
                "action": "delete_selected",
                "_selected_action": [event.id for event in events],
                "post": "yes",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertFalse(Event.objects.exists())
        for photo, upload in zip(photos, uploads):
            self._assert_withdrawn(photo, upload)

    def test_deleting_a_vehicle_hides_the_photos_of_each_of_its_spottings(self):
        events = [self._event(), self._event(anonymous=False)]
        photos = [self._photo(event) for event in events]
        uploads = [self._upload(event.id) for event in events]

        self.vehicle.delete()

        self.assertFalse(Event.objects.exists())
        for photo, upload in zip(photos, uploads):
            self._assert_withdrawn(photo, upload)

    def test_a_spotting_costs_the_same_queries_however_many_photos_it_has(self):
        def delete_cost(photos: int) -> int:
            event = self._event()
            for _ in range(photos):
                self._photo(event)
                self._upload(event.id, uploaded_discord=True)
            with CaptureQueriesContext(connection) as queries:
                event.delete()
            return len(queries)

        self.assertEqual(delete_cost(1), delete_cost(4))

    def test_a_photo_linked_elsewhere_stays_shown(self):
        event = self._event()
        photo = self._photo(event)
        incident = CalendarIncident.objects.create(
            title="Linked", brief="b", severity="MINOR", start_datetime=now()
        )
        CalendarIncidentMedia.objects.create(calendar_incident=incident, media=photo)

        event.delete()

        photo.refresh_from_db()
        self.assertIsNone(photo.hidden_at)
        self.assertFalse(EventMedia.objects.filter(media=photo).exists())

    def test_a_withdrawn_discord_copy_survives_the_purge(self):
        FeatureFlag.objects.update_or_create(
            name=FeatureFlagType.IMAGE_UPLOAD, defaults={"enabled": True}
        )
        old = now() - timedelta(days=31)
        event = self._event()
        on_discord = self._upload(event.id, uploaded_discord=True, created=old)
        self._upload(event.id, created=old)  # never reached Discord: purged

        event.delete()
        cleanup_temporary_media_task.apply()

        self.assertEqual(
            set(TemporaryMedia.objects.values_list("id", flat=True)), {on_discord.id}
        )


class PublicPathTests(SpottingPhotoTestCase):
    async def _listed(self, media: Media, viewer) -> dict:
        """Where `media` shows up for `viewer`, path by path."""
        feed = await self._query(FEED, viewer=viewer)
        node = await self._query(
            NODE, {"id": str(GlobalID("MediaType", str(media.id)))}, viewer
        )
        periods = await self._query(PERIODS, viewer=viewer)
        profile = await self._query(PROFILE, {"id": self.reporter.firebase_id}, viewer)
        return {
            "medias": [
                GlobalID.from_id(e["node"]["id"]).node_id
                for e in feed["medias"]["edges"]
            ],
            "media(id)": node["media"] is not None,
            "periods.count": sum(p["count"] for p in periods["mediasGroupByPeriod"]),
            "periods.medias": [
                m["id"] for p in periods["mediasGroupByPeriod"] for m in p["medias"]
            ],
            "mediaCount": profile["publicUser"]["mediaCount"],
        }

    async def test_a_deleted_spottings_photo_is_listed_nowhere(self):
        event = await sync_to_async(self._event)()
        photo = await sync_to_async(self._photo)(event)
        shown = {
            "medias": [str(photo.id)],
            "media(id)": True,
            "periods.count": 1,
            "periods.medias": [str(photo.id)],
            "mediaCount": 1,
        }
        self.assertEqual(await self._listed(photo, self.reporter), shown)

        await event.adelete()

        gone = {
            "medias": [],
            "media(id)": False,
            "periods.count": 0,
            "periods.medias": [],
            "mediaCount": 0,
        }
        for viewer in (None, self.stranger, self.reporter, self.admin):
            with self.subTest(viewer=getattr(viewer, "firebase_id", None)):
                self.assertEqual(await self._listed(photo, viewer), gone)

    async def test_a_hidden_photo_leaves_spotting_and_incident_lists(self):
        def setup():
            event = self._event(anonymous=False)
            hidden, shown = self._photo(event), self._photo(event)
            incident = CalendarIncident.objects.create(
                title="Hidden", brief="b", severity="MINOR", start_datetime=now()
            )
            for media in (hidden, shown):
                CalendarIncidentMedia.objects.create(
                    calendar_incident=incident, media=media
                )
            Media.objects.filter(id=hidden.id).update(hidden_at=now())
            return shown

        shown = await sync_to_async(setup)()

        events = await self._query(EVENTS, viewer=self.stranger)
        incidents = await self._query(INCIDENTS, viewer=self.stranger)

        self.assertEqual(
            [
                (e["mediaCount"], [m["id"] for m in e["medias"]])
                for e in events["events"]
            ],
            [(1, [str(shown.id)])],
        )
        self.assertEqual(
            [[m["id"] for m in i["medias"]] for i in incidents["calendarIncidents"]],
            [[str(shown.id)]],
        )


class UploaderPrivacyTests(SpottingPhotoTestCase):
    async def _uploader(self, media: Media, viewer) -> dict:
        """The uploader shown on the feed and on media(id), or None when hidden."""
        feed = await self._query(FEED, viewer=viewer)
        node = await self._query(
            NODE, {"id": str(GlobalID("MediaType", str(media.id)))}, viewer
        )
        (from_feed,) = [
            e["node"]["uploader"]
            for e in feed["medias"]["edges"]
            if GlobalID.from_id(e["node"]["id"]).node_id == str(media.id)
        ]
        return {"medias": from_feed, "media(id)": node["media"]["uploader"]}

    async def test_an_undone_delete_names_the_uploader_only_to_them_and_admins(self):
        event = await sync_to_async(self._event)(anonymous=True)
        photo = await sync_to_async(self._photo)(event)
        await event.adelete()

        # The admin's undo: the photo is listed again, now linked to nothing.
        await Media.objects.filter(id=photo.id).aupdate(hidden_at=None)

        named = {"nickname": "Reporter"}
        for viewer, expected in (
            (None, None),
            (self.stranger, None),
            (self.reporter, named),
            (self.admin, named),
        ):
            with self.subTest(viewer=getattr(viewer, "firebase_id", None)):
                self.assertEqual(
                    await self._uploader(photo, viewer),
                    {"medias": expected, "media(id)": expected},
                )

    async def test_a_photo_linked_to_nothing_hides_its_uploader_from_strangers(self):
        # A photo orphaned by a deletion before this change: no hidden_at, no link.
        orphan = await sync_to_async(self._media)()

        self.assertEqual(
            await self._uploader(orphan, self.stranger),
            {"medias": None, "media(id)": None},
        )
        profile = await self._query(
            PROFILE, {"id": self.reporter.firebase_id}, self.stranger
        )
        self.assertEqual(profile["publicUser"]["mediaCount"], 0)
        profile = await self._query(
            PROFILE, {"id": self.reporter.firebase_id}, self.reporter
        )
        self.assertEqual(profile["publicUser"]["mediaCount"], 1)

    async def test_a_link_of_any_kind_keeps_the_uploader_public(self):
        def linked_photos() -> dict:
            station = Station.objects.create(display_name="Delete Station")
            asset = Asset.objects.create(
                station=station,
                asset_type=AssetType.LIFT,
                status=AssetStatus.IN_OPERATION,
            )
            report = Report.objects.create(
                reporter=self.reporter, type=ReportType.COSMETIC_BREAKDOWN
            )
            incident = CalendarIncident.objects.create(
                title="Link", brief="b", severity="MINOR", start_datetime=now()
            )
            incident_fields = {
                "date": date(2026, 12, 1),
                "severity": "MINOR",
                "title": "t",
                "brief": "b",
            }
            vehicle_incident = VehicleIncident.objects.create(
                vehicle=self.vehicle, **incident_fields
            )
            station_incident = StationIncident.objects.create(
                station=station, **incident_fields
            )
            photos = {
                kind: self._media()
                for kind in (
                    "spotting",
                    "station",
                    "asset",
                    "report",
                    "calendar incident",
                    "vehicle incident",
                    "station incident",
                )
            }
            EventMedia.objects.create(
                event=self._event(anonymous=False), media=photos["spotting"]
            )
            StationMedia.objects.create(station=station, media=photos["station"])
            AssetMedia.objects.create(asset=asset, media=photos["asset"])
            ReportMedia.objects.create(report=report, media=photos["report"])
            CalendarIncidentMedia.objects.create(
                calendar_incident=incident, media=photos["calendar incident"]
            )
            vehicle_incident.medias.add(photos["vehicle incident"])
            station_incident.medias.add(photos["station incident"])
            return photos

        photos = await sync_to_async(linked_photos)()

        for kind, photo in photos.items():
            with self.subTest(kind):
                self.assertEqual(
                    await self._uploader(photo, self.stranger),
                    {
                        "medias": {"nickname": "Reporter"},
                        "media(id)": {"nickname": "Reporter"},
                    },
                )


class ConvertAfterDeleteTests(SpottingPhotoTestCase):
    def setUp(self):
        super().setUp()
        FeatureFlag.objects.update_or_create(
            name=FeatureFlagType.IMAGE_UPLOAD, defaults={"enabled": True}
        )
        self.event = self._event()
        self.upload = self._upload(self.event.id)

    def _convert(self, on_discord_post=None):
        """Run convert with S3, the download, Discord and Imgur mocked."""
        with (
            patch(
                "storages.backends.s3boto3.S3Boto3Storage.open",
                return_value=io.BytesIO(_jpeg()),
            ) as s3_open,
            patch("common.tasks.requests.get") as get,
            patch("common.tasks.DiscordWebhook") as webhook,
            patch(
                "common.imgur_storage.ImgurStorage._save", return_value="stored"
            ) as imgur,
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
                kwargs={"temporary_media_id": self.upload.id}
            )
        self.assertTrue(result.successful(), result.traceback)
        self.upload.refresh_from_db()
        return {"s3": s3_open, "get": get, "webhook": webhook, "imgur": imgur}

    def test_a_deleted_spotting_gets_no_download_no_copy_and_no_media(self):
        self.event.delete()
        TemporaryMedia.objects.filter(id=self.upload.id).update(status=S.CLEARED)

        calls = self._convert()

        for name, mock in calls.items():
            with self.subTest(name):
                mock.assert_not_called()
        self.assertFalse(Media.objects.exists())
        self.assertEqual(self.upload.status, S.TO_DELETE)
        self.assertNotIn(KEEP_FOR_TAKEDOWN, self.upload.metadata)

    def test_a_spotting_deleted_during_the_discord_post_gets_no_media(self):
        calls = self._convert(on_discord_post=self.event.delete)

        calls["imgur"].assert_not_called()
        self.assertFalse(Media.objects.exists())
        self.assertFalse(Event.objects.exists())
        self.assertEqual(self.upload.status, S.TO_DELETE)
        self.assertTrue(self.upload.uploaded_discord)
        self.assertEqual(self.upload.metadata[KEEP_FOR_TAKEDOWN], True)

    def test_a_spotting_gone_without_its_delete_hook_gets_no_media(self):
        # Removed behind the ORM's back after the first check: publishing finds it
        # gone under the event lock.
        def raw_delete():
            Event.objects.filter(id=self.event.id)._raw_delete(connection.alias)

        calls = self._convert(on_discord_post=raw_delete)

        calls["imgur"].assert_not_called()
        self.assertFalse(Media.objects.exists())
        self.assertEqual(self.upload.status, S.TO_DELETE)
        self.assertEqual(self.upload.metadata[KEEP_FOR_TAKEDOWN], True)

    def test_a_live_spotting_still_gets_its_photo(self):
        self._convert()

        media = Media.objects.get()
        self.assertTrue(
            EventMedia.objects.filter(event=self.event, media=media).exists()
        )
        self.assertEqual(self.upload.status, S.TO_DELETE)
        self.assertNotIn(KEEP_FOR_TAKEDOWN, self.upload.metadata)

    def test_the_download_and_the_discord_post_have_timeouts(self):
        calls = self._convert()

        timeout = tasks.CONVERT_HTTP_TIMEOUT_SECONDS
        self.assertEqual(calls["get"].call_args.kwargs["timeout"], timeout)
        self.assertEqual(calls["webhook"].call_args.kwargs["timeout"], timeout)


class SpottingUploadTests(SpottingPhotoTestCase):
    def _post(self, related_id):
        fields = {
            "upload_type": TemporaryMediaType.SPOTTING_EVENT,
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
            firebase_user.return_value.get_current_user = AsyncMock(
                return_value=self.reporter
            )
            response = GenericUpload.as_view()(request)
        response.render()
        return response

    def test_an_upload_for_no_live_spotting_is_404_and_stores_nothing(self):
        deleted = self._event()
        deleted.delete()

        for label, related_id in (
            ("missing", None),
            ("not an id", "abc"),
            ("never existed", 987654321),
            ("just deleted", deleted.id),
        ):
            with self.subTest(label):
                response = self._post(related_id)

                self.assertEqual(response.status_code, 404)
                # The web drops a queued photo only on a 404 with no body.
                self.assertEqual(response.content, b"")
                self.assertFalse(TemporaryMedia.objects.exists())

    def test_the_reporters_upload_records_the_event_id(self):
        event = self._event()

        response = self._post(event.id)

        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            TemporaryMedia.objects.get().metadata["spotting_event_id"], event.id
        )


# Tests run with DEBUG off, so the toolbar's URLs are not mounted; keep it hidden.
@override_settings(
    DEBUG_TOOLBAR_CONFIG={"SHOW_TOOLBAR_CALLBACK": lambda request: False}
)
class MediaAdminTests(SpottingPhotoTestCase):
    def setUp(self):
        super().setUp()
        admin = get_user_model().objects.create_superuser(
            "media-admin", "admin@example.com", "pw"
        )
        self.client.force_login(admin)
        self.hidden = self._media()
        Media.objects.filter(id=self.hidden.id).update(hidden_at=now())
        self.shown = self._media()

    def test_the_changelist_filters_on_hidden_at(self):
        response = self.client.get(
            reverse("admin:common_media_changelist"), {"hidden_at__isempty": "0"}
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context["cl"].result_list), [self.hidden])

    def test_an_admin_clears_hidden_at_to_undo(self):
        url = reverse("admin:common_media_change", args=[self.hidden.id])
        self.assertContains(self.client.get(url), "hidden_at")

        response = self.client.post(
            url,
            {
                "uploader": self.reporter.id,
                "hidden_at_0": "",
                "hidden_at_1": "",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.hidden.refresh_from_db()
        self.assertIsNone(self.hidden.hidden_at)
