import datetime
import logging

import requests
from discord_webhook import DiscordEmbed, DiscordWebhook
from django.conf import settings
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import F
from django.utils.timezone import now
from PIL import ExifTags, Image, Jpeg2KImagePlugin, JpegImagePlugin, TiffImagePlugin
from pillow_heif import register_heif_opener

from common.enums import (
    ClearanceType,
    TemporaryMediaStatus,
    TemporaryMediaType,
)
from common.exif import strip_gps
from incident.models import CalendarIncident, CalendarIncidentMedia
from rosak.celery import app as celery_app
from spotting.models import Event, EventMedia

register_heif_opener()

logger = logging.getLogger(__name__)

# The only statuses that passed screening: the classifier, a trusted uploader or an
# admin cleared them. Convert publishes nothing else.
PUBLISHABLE_STATUSES = (
    TemporaryMediaStatus.CLEARED,
    TemporaryMediaStatus.TRUSTED_CLEARED,
    TemporaryMediaStatus.OVERRIDE_CLEARED,
)
NSFW_CHECK_TIMEOUT_SECONDS = 30
# The staged file's download and the Discord post (a Telegram video can be 20 MB).
CONVERT_HTTP_TIMEOUT_SECONDS = 60
# TemporaryMedia.metadata key: never purge this row (see cleanup_temporary_media_task).
KEEP_FOR_TAKEDOWN = "keep_for_takedown"
# TemporaryMedia.metadata key: the post_save signal queued screening for this row, so
# the cleanup may queue it again if it is still PENDING (the task was lost).
SCREENING_QUEUED = "screening_queued"
# A row changed this recently may still have a task queued or running.
CLEANUP_RETRY_AFTER = datetime.timedelta(minutes=5)
# Cleanup re-queues of a row (conversion and screening share the count).
CLEANUP_MAX_RETRIES = 5


def withdraw_upload(temp_media) -> None:
    """Set an upload of a deleted spotting TO_DELETE, in memory: the caller saves
    `status` and `metadata`.

    One already on Discord that never became a Media is the only reference to that
    copy, so it is marked KEEP_FOR_TAKEDOWN and the 30-day purge keeps it.
    """
    temp_media.status = TemporaryMediaStatus.TO_DELETE
    if temp_media.uploaded_discord and "media_id" not in temp_media.metadata:
        temp_media.metadata[KEEP_FOR_TAKEDOWN] = True


def _record_screening(temp_media, status: str, review_reason: str = "") -> bool:
    """Store a verdict on a row that is still PENDING.

    False when the row left PENDING meanwhile (an admin decided first): a verdict
    never overwrites that decision.
    """
    if review_reason:
        temp_media.metadata["review_reason"] = review_reason
    return bool(
        type(temp_media)
        .objects.filter(id=temp_media.id, status=TemporaryMediaStatus.PENDING)
        .update(status=status, metadata=temp_media.metadata, modified=now())
    )


def _unscorable(temp_media) -> str:
    """Why the classifier cannot vouch for the whole file, or "".

    It scores one frame, so anything that plays more is held. An MPO is a phone's JPEG
    with extras of the same shot (thumbnail, HDR gain map) that viewers do not play.
    """
    try:
        with temp_media.file.open() as stream:
            image = Image.open(stream)
            if getattr(image, "is_animated", False) and image.format != "MPO":
                return "animated image: the classifier scores one frame"
    except Exception as e:
        # A web upload carries no MIME type, so a video lands here too.
        logger.warning("Could not read upload %s to screen it: %r", temp_media.id, e)
        return f"unreadable image: {e!r}"[:300]
    return ""


@celery_app.task(bind=True)
def check_temporary_media_nsfw(self, *, temporary_media_id: str | int):
    from common.models import TemporaryMedia

    temp_media: TemporaryMedia = TemporaryMedia.objects.filter(
        id=temporary_media_id,
    ).first()
    if not temp_media:
        # Dispatched on commit, so a missing row was deleted: nothing to screen.
        logger.info("Temporary media %s not found, skipping", temporary_media_id)
        return

    # By value: the column holds a plain string, never the enum member itself.
    if temp_media.status != TemporaryMediaStatus.PENDING:
        logger.info(
            f"Temporary media id {temp_media.id} of status {temp_media.status}, skipping..."
        )
        return

    hold = TemporaryMediaStatus.AWAITING_REVIEW
    if (temp_media.metadata.get("mime_type") or "").startswith("video/"):
        _record_screening(temp_media, hold, "video: the classifier scores images only")
        return

    if temp_media.uploader.clearances.filter(
        name=ClearanceType.TRUSTED_MEDIA_UPLOADER
    ).exists():
        if _record_screening(temp_media, TemporaryMediaStatus.TRUSTED_CLEARED):
            convert_temporary_media_to_media_task.apply_async(
                kwargs={"temporary_media_id": temp_media.id}
            )
        return

    if not (settings.RAPID_API_KEY and settings.RAPID_API_NSFW_TEST_URL):
        _record_screening(temp_media, hold, "NSFW classifier not configured")
        return

    if reason := _unscorable(temp_media):
        _record_screening(temp_media, hold, reason)
        return

    # Any answer that is not a usable score holds the upload for an admin.
    try:
        response = requests.post(
            url=settings.RAPID_API_NSFW_TEST_URL,
            json={
                "url": temp_media.file.url,
            },
            headers={
                "content-type": "application/json",
                "X-RapidAPI-Key": settings.RAPID_API_KEY,
                "X-RapidAPI-Host": settings.RAPID_API_NSFW_HOST,
            },
            timeout=NSFW_CHECK_TIMEOUT_SECONDS,
        )
        if not 200 <= response.status_code < 300:
            raise ValueError(f"HTTP {response.status_code}")
        nsfw_probability = response.json()["NSFW_Prob"]
        # bool is an int; NaN and infinity fail the range check.
        if isinstance(nsfw_probability, bool) or not (
            isinstance(nsfw_probability, (int, float)) and 0 <= nsfw_probability <= 1
        ):
            raise ValueError(f"unusable score {nsfw_probability!r}")
    except Exception as e:
        # No traceback: the frames of a failed send hold the request, key included.
        logger.error("NSFW check failed for %s; holding it: %r", temp_media.id, e)
        _record_screening(temp_media, hold, f"NSFW check failed: {e!r}"[:300])
        return

    temp_media.metadata["nsfw_probability"] = nsfw_probability
    if nsfw_probability > settings.RAPID_API_NSFW_THRESHOLD:
        _record_screening(temp_media, TemporaryMediaStatus.BLOCKED)
    elif _record_screening(temp_media, TemporaryMediaStatus.CLEARED):
        convert_temporary_media_to_media_task.apply_async(
            kwargs={"temporary_media_id": temp_media.id}
        )


def _publish(temp_media, *, taken: datetime.datetime | None, **media_fields) -> None:
    """Create the public Media row and its link, and mark the upload TO_DELETE.

    One transaction, so a failed link never leaves a public, unattached photo. Lock
    order: the TemporaryMedia row first, then the target.
    """
    from common.models import Media, TemporaryMedia
    from common.utils import parse_int_id

    with transaction.atomic():
        # Re-read under the lock: an admin may have held or blocked the upload, or
        # another run published it, while this run worked.
        locked = (
            TemporaryMedia.objects.select_for_update().filter(id=temp_media.id).first()
        )
        if locked is None or locked.status not in PUBLISHABLE_STATUSES:
            if locked is not None and locked.status == TemporaryMediaStatus.TO_DELETE:
                # Its spotting was deleted while this run posted it to Discord.
                withdraw_upload(locked)
                locked.save(update_fields=["metadata"])
            logger.info(f"Temporary media {temp_media.id} changed, skipping...")
            return

        event = incident_id = None
        if temp_media.upload_type == TemporaryMediaType.SPOTTING_EVENT:
            # Locked until the link is written: a delete of the spotting waits for
            # it, or this run finds it gone. No Media row outlives its spotting, and
            # nothing is copied (Imgur) once it is gone.
            event = (
                Event.objects.select_for_update()
                .filter(id=parse_int_id(temp_media.metadata.get("spotting_event_id")))
                .first()
            )
            if event is None:
                withdraw_upload(locked)
                locked.save(update_fields=["status", "metadata"])
                return
            if temp_media.uploader_id != event.reporter_id:
                raise RuntimeError(
                    f"User {temp_media.uploader_id} is not the event reporter for event {event.id}"
                )

        elif temp_media.upload_type == TemporaryMediaType.INCIDENT_CALENDAR_INCIDENT:
            incident_id = parse_int_id(temp_media.metadata.get("calendar_incident_id"))
            # The default manager hides soft-deleted incidents.
            if not CalendarIncident.objects.filter(id=incident_id).exists():
                locked.status = TemporaryMediaStatus.INVALID_UPLOAD
                locked.save(update_fields=["status"])
                return

        else:
            raise RuntimeError(f"Invalid upload type: {temp_media.upload_type}")

        media = Media.objects.create(
            created=temp_media.created,
            file=ContentFile(temp_media.file.url, name=temp_media.file.name),
            uploader_id=temp_media.uploader_id,
            caption=temp_media.metadata.get("caption", "") or "",
            duration=temp_media.metadata.get("duration"),
            **media_fields,
        )

        if event is not None:
            EventMedia.objects.create(
                media_id=media.id,
                event_id=event.id,
            )
        elif incident_id is not None:
            CalendarIncidentMedia.objects.create(
                media_id=media.id,
                calendar_incident_id=incident_id,
                timestamp=taken,
            )

        # The Media row now holds the Discord copy's reference, so a takedown starts
        # there and this row need not be kept (see KEEP_FOR_TAKEDOWN).
        locked.metadata["media_id"] = str(media.id)
        locked.status = TemporaryMediaStatus.TO_DELETE
        locked.save(update_fields=["status", "metadata"])


@celery_app.task(bind=True)
def convert_temporary_media_to_media_task(self, *, temporary_media_id: str | int):
    from common.models import TemporaryMedia
    from common.utils import parse_int_id, should_upload_media

    if not should_upload_media():
        return

    temp_media: TemporaryMedia = TemporaryMedia.objects.filter(
        id=temporary_media_id
    ).first()
    if not temp_media:
        # Dispatched on commit, so a missing row was deleted: nothing to publish.
        logger.info("Temporary media %s not found, skipping", temporary_media_id)
        return

    if temp_media.status not in PUBLISHABLE_STATUSES:
        logger.info(f"Temporary media is of type {temp_media.status}, skipping...")
        return

    if temp_media.upload_type not in [i[0] for i in TemporaryMediaType.choices]:
        temp_media.status = TemporaryMediaStatus.INVALID_UPLOAD
        temp_media.save(update_fields=["status"])

        raise RuntimeError(f"Invalid upload type: {temp_media.upload_type}")

    if (
        temp_media.upload_type == TemporaryMediaType.SPOTTING_EVENT
        and not Event.objects.filter(
            id=parse_int_id(temp_media.metadata.get("spotting_event_id"))
        ).exists()
    ):
        # Before the download and any copy outside: a deleted spotting gets nothing.
        with transaction.atomic():
            locked = (
                TemporaryMedia.objects.select_for_update()
                .filter(id=temp_media.id)
                .first()
            )
            if locked is not None:
                withdraw_upload(locked)
                locked.save(update_fields=["status", "metadata"])
        return

    mime_type = temp_media.metadata.get("mime_type") or ""
    is_video = mime_type.startswith("video/")

    exif = {}
    image_get_exif = {}

    try:
        with temp_media.file.open() as stream:
            if not is_video:
                image_open = Image.open(stream)
                image_open.verify()

                if isinstance(
                    image_open,
                    (JpegImagePlugin.JpegImageFile, Jpeg2KImagePlugin.Jpeg2KImageFile),
                ):
                    if image_get_exif := image_open.getexif():
                        exif = {
                            # Ensure we're not getting "TypeError: Object of type IFDRational is not JSON serializable".
                            ExifTags.TAGS[k]: v
                            for k, v in image_get_exif.items()
                            if k in ExifTags.TAGS
                            and type(v) not in [bytes, TiffImagePlugin.IFDRational]
                        }

                    logger.info(exif)
                else:
                    logger.info(f"No exif data for {temp_media.file.name}")

            image_response = requests.get(
                url=temp_media.file.url, timeout=CONVERT_HTTP_TIMEOUT_SECONDS
            )

            # Do not reupload if already uploaded to discord
            if not temp_media.uploaded_discord:
                webhook = DiscordWebhook(
                    url=settings.DISCORD_MEDIA_WEBHOOK_URL,
                    timeout=CONVERT_HTTP_TIMEOUT_SECONDS,
                )
                # Defence in depth: the upload view and the Telegram handler already
                # strip GPS, but staged files predating them still hold it.
                webhook.add_file(
                    file=strip_gps(image_response.content),
                    filename=temp_media.file.name.split("/")[-1],
                )

                title = "Unknown Event"
                if temp_media.upload_type == TemporaryMediaType.SPOTTING_EVENT:
                    title = "Spotting"

                elif (
                    temp_media.upload_type
                    == TemporaryMediaType.INCIDENT_CALENDAR_INCIDENT
                ):
                    title = "Calendar Incident"

                embed = DiscordEmbed(
                    title=title,
                    color=settings.DISCORD_MEDIA_WEBHOOK_EMBED_COLOR,
                )
                embed.set_timestamp()
                embed.set_author(name=temp_media.uploader.display_name)

                for k, v in exif.items():
                    embed.add_embed_field(
                        name=k,
                        value=v if isinstance(v, (str, int)) else str(v),
                    )

                # TODO: Add a link to the entry
                # TODO: Add GPS coordinate data
                webhook.add_embed(embed)
                discord_res = webhook.execute().json()

                logger.info(discord_res)

                temp_media.uploaded_discord = True
                temp_media.discord_res = discord_res
                temp_media.save(update_fields=["uploaded_discord", "discord_res"])
            else:
                discord_res = temp_media.discord_res

            # If there is no attachment, there is a big issue
            discord_attachment: dict = discord_res["attachments"][0]

            # EXIF DateTime is a "YYYY:MM:DD HH:MM:SS" string; parse it before the Media
            # row exists so a bad value can never orphan one. Naive: USE_TZ is off.
            try:
                taken = datetime.datetime.strptime(
                    image_get_exif.get(ExifTags.Base.DateTime) or "",
                    "%Y:%m:%d %H:%M:%S",
                )
            except (ValueError, TypeError):
                taken = None

            _publish(
                temp_media,
                taken=taken,
                message_id=discord_res["id"],
                file_id=discord_attachment.get("id", None),
                file_name=discord_attachment.get("filename")
                or temp_media.metadata.get("file_name"),
                width=discord_attachment.get("width")
                or temp_media.metadata.get("width"),
                height=discord_attachment.get("height")
                or temp_media.metadata.get("height"),
                content_type=discord_attachment.get("content_type")
                or mime_type
                or None,
            )

    except Exception as e:
        logger.exception(e)
        temp_media.fail_count += 1
        temp_media.save(update_fields=["fail_count"])


@celery_app.task(bind=True)
def cleanup_temporary_media_task(self, *args, **kwargs):
    from common.models import TemporaryMedia
    from common.utils import should_upload_media

    if not should_upload_media():
        return

    stale = now() - CLEANUP_RETRY_AFTER

    # Only screened rows are converted. One untouched for 5 minutes is not queued
    # or running any more, an admin release included: `/approve` queues its own
    # conversion, and a second run at once would post to Discord twice.
    for temp_media_id in TemporaryMedia.objects.filter(
        status__in=PUBLISHABLE_STATUSES,
        modified__lt=stale,
        fail_count__lt=CLEANUP_MAX_RETRIES,
    ).values_list("id", flat=True):
        # Conditional, and it sets `modified`: while the worker is backlogged, the
        # next minute's run does not queue another conversion of the same row.
        if TemporaryMedia.objects.filter(
            id=temp_media_id,
            status__in=PUBLISHABLE_STATUSES,
            modified__lt=stale,
        ).update(modified=now()):
            convert_temporary_media_to_media_task.apply_async(
                kwargs={"temporary_media_id": temp_media_id}
            )

    # A screening task lost to a broker restart or a killed worker leaves its row
    # PENDING for good. Only rows the signal marked are queued again: rows from
    # before the marker were never meant to be screened by this path.
    for temp_media_id in TemporaryMedia.objects.filter(
        status=TemporaryMediaStatus.PENDING,
        metadata__contains={SCREENING_QUEUED: True},
        modified__lt=stale,
        fail_count__lt=CLEANUP_MAX_RETRIES,
    ).values_list("id", flat=True):
        # Conditional, and it sets `modified`: an overlapping run, or the next
        # minute's, does not queue it again.
        if TemporaryMedia.objects.filter(
            id=temp_media_id,
            status=TemporaryMediaStatus.PENDING,
            modified__lt=stale,
        ).update(fail_count=F("fail_count") + 1, modified=now()):
            check_temporary_media_nsfw.apply_async(
                kwargs={"temporary_media_id": temp_media_id}
            )

    # A row marked KEEP_FOR_TAKEDOWN holds the only reference to a Discord copy that
    # never became a Media, which a later takedown needs, so it stays.
    TemporaryMedia.objects.filter(
        status=TemporaryMediaStatus.TO_DELETE,
        created__lte=now() - datetime.timedelta(days=30),
    ).exclude(metadata__has_key=KEEP_FOR_TAKEDOWN).delete()


@celery_app.task(bind=True)
def add_width_height_to_media_task(
    self,
    *,
    filename,
    width,
    height,
    content_type,
    **kwargs,
):
    from common.models import Media

    # We assume that filename is unique
    media: Media = Media.objects.filter(file=filename).first()
    if not media:
        # ImgurStorage queues this before the Media row commits; wait, but not forever.
        logger.info(f"Media '{filename}' not found, retrying in 2 seconds")
        raise self.retry(countdown=2, max_retries=5)

    media.width = width
    media.height = height
    media.content_type = content_type
    media.save()


@celery_app.task(bind=True)
def cleanup_expired_verification_codes(self):
    from common.models import UserVerificationCode

    UserVerificationCode.objects.filter(
        created__lte=now()
        - datetime.timedelta(minutes=settings.VERIFICATION_CODE_EXPIRE_MINUTES)
    ).delete()
