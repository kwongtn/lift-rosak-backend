import logging

import boto3
from asgiref.sync import async_to_sync
from django.conf import settings
from django.core.files import File
from django.core.files.base import ContentFile
from django.db import transaction
from django.http import HttpRequest
from rest_framework import status
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from common.enums import TemporaryMediaStatus, TemporaryMediaType
from common.exif import JPEG_MAGIC, strip_gps
from common.models import TemporaryMedia, User
from common.utils import FirebaseUser, parse_int_id
from rosak.permissions import has_admin_claim
from spotting.models import Event

logger = logging.getLogger(__name__)


def get_s3_resource():
    kwargs = {}
    if settings.AWS_S3_REGION_NAME:
        kwargs["region_name"] = settings.AWS_S3_REGION_NAME
    if settings.AWS_SECRET_ACCESS_KEY:
        kwargs["aws_secret_access_key"] = settings.AWS_SECRET_ACCESS_KEY
    if settings.AWS_ACCESS_KEY_ID:
        kwargs["aws_access_key_id"] = settings.AWS_ACCESS_KEY_ID
    if settings.AWS_S3_ENDPOINT_URL and not settings.AWS_S3_ENDPOINT_URL.startswith(
        "https://.compat.objectstorage"
    ):
        kwargs["endpoint_url"] = settings.AWS_S3_ENDPOINT_URL

    return boto3.resource("s3", **kwargs)


def _head(file) -> bytes:
    """The first bytes of the upload, so a large video is not read into memory to sniff it."""
    file.seek(0)
    head = file.read(12)
    file.seek(0)

    return head


def _without_gps(file):
    """The upload with its EXIF GPS removed; anything but a JPEG passes through."""
    if not _head(file).startswith(JPEG_MAGIC):
        return file

    return ContentFile(strip_gps(file.read()))


async def _is_admin(user: User) -> bool:
    """The house admin check; a check that fails counts as not an admin."""
    try:
        return await has_admin_claim(user)
    except Exception:
        # Fail closed: the caller holds the upload for review instead.
        logger.warning("Admin check failed for user %s", user.id, exc_info=True)
        return False


class GenericUpload(APIView):
    @transaction.atomic
    @async_to_sync
    async def post(self, request: Request | HttpRequest, format=None):
        """
        Possible values:
            - upload_type
            - image
            - related_id
        """
        data = request.data.dict()
        extension = str(request.data.dict()["image"]).split(".")[-1]
        upload_type = data["upload_type"]
        file = data["image"].file

        if upload_type not in [i[0] for i in TemporaryMediaType.choices]:
            return Response(status=status.HTTP_400_BAD_REQUEST)

        user = await FirebaseUser(request).get_current_user()
        if user is None:
            return Response(status=status.HTTP_401_UNAUTHORIZED)

        # Create metadata & some checks
        metadata = {}
        media_status = TemporaryMediaStatus.PENDING
        if upload_type == TemporaryMediaType.SPOTTING_EVENT:
            event = await Event.objects.filter(
                id=parse_int_id(data.get("related_id"))
            ).afirst()
            if event is None:
                return Response(status=status.HTTP_404_NOT_FOUND)

            if user.id != event.reporter_id:
                return Response(status=status.HTTP_403_FORBIDDEN)
            metadata["spotting_event_id"] = event.id

        elif upload_type == TemporaryMediaType.INCIDENT_CALENDAR_INCIDENT:
            from incident.models import CalendarIncident

            # The default manager hides soft-deleted incidents.
            incident = await CalendarIncident.objects.filter(
                id=parse_int_id(data.get("related_id"))
            ).afirst()
            if incident is None:
                return Response(status=status.HTTP_404_NOT_FOUND)

            metadata["calendar_incident_id"] = incident.id
            # Anyone but the author or an admin waits for an admin to release it.
            if incident.created_by_id != user.id and not await _is_admin(user):
                media_status = TemporaryMediaStatus.AWAITING_REVIEW

        else:
            return Response(status=status.HTTP_400_BAD_REQUEST)

        # Upload to temporary media bucket. The GPS is stripped from a JPEG here, before
        # anything is stored, so temp storage, the Discord webhook and the Imgur copy
        # never see it, whichever client sent the photo. Other formats (HEIC, PNG,
        # WebP, ...) are stored as received, GPS included: the owner chose to never
        # refuse an image.
        await TemporaryMedia.objects.acreate(
            uploader_id=user.id,
            file=File(file=_without_gps(file), name=extension),
            upload_type=upload_type,
            metadata=metadata,
            status=media_status,
        )

        # Return valid response; the web tells a held uploader it awaits review.
        if media_status == TemporaryMediaStatus.AWAITING_REVIEW:
            return Response(
                {"status": TemporaryMediaStatus.AWAITING_REVIEW.value},
                status=status.HTTP_201_CREATED,
            )
        return Response(None, status=status.HTTP_201_CREATED)
