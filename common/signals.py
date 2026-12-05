from django.db import transaction
from django.db.models import Q
from django.db.models.signals import post_save, pre_delete
from django.dispatch import receiver
from django.utils.timezone import now

from common.enums import ClearanceType, TemporaryMediaStatus, TemporaryMediaType
from common.models import Media, TemporaryMedia
from common.schema.loaders import linked_media
from common.tasks import (
    SCREENING_QUEUED,
    check_temporary_media_nsfw,
    convert_temporary_media_to_media_task,
    withdraw_upload,
)
from spotting.models import Event, EventMedia


@receiver(post_save, sender=TemporaryMedia)
def convert_temporary_media_to_media(
    sender, instance: TemporaryMedia, created, **kwargs
):
    if not created:
        return

    if instance.status == TemporaryMediaStatus.AWAITING_REVIEW:
        return

    # Tasks are queued on commit: the upload view is atomic, and a task must find
    # the row it is given.
    task_kwargs = {"temporary_media_id": instance.id}
    if instance.uploader.clearances.filter(
        name=ClearanceType.TRUSTED_MEDIA_UPLOADER
    ).exists():
        instance.status = TemporaryMediaStatus.TRUSTED_CLEARED
        instance.save(update_fields=["status"])
        transaction.on_commit(
            lambda: convert_temporary_media_to_media_task.apply_async(
                kwargs=task_kwargs
            )
        )

    elif instance.status == TemporaryMediaStatus.PENDING:
        # Screening only: the classifier queues convert when it clears the upload.
        # The marker lets the cleanup queue screening again if this task is lost.
        instance.metadata[SCREENING_QUEUED] = True
        instance.save(update_fields=["metadata"])
        transaction.on_commit(
            lambda: check_temporary_media_nsfw.apply_async(kwargs=task_kwargs)
        )


@receiver(pre_delete, sender=Event)
def withdraw_spotting_photos(sender, instance: Event, **kwargs) -> None:
    """A deleted spotting publishes nothing and leaves no photo listed.

    `pre_delete` runs in the delete's transaction on every path, queryset deletes
    and cascades included (deleting a vehicle deletes its spottings), at a fixed
    number of queries per spotting. Lock order is the conversion task's: the upload
    rows, then the event.
    """
    # 1. Withdraw its uploads. The event id is an int from Telegram, a string from
    # older web uploads. The lock waits for a conversion holding one.
    uploads = list(
        TemporaryMedia.objects.select_for_update().filter(
            Q(metadata__spotting_event_id=instance.id)
            | Q(metadata__spotting_event_id=str(instance.id)),
            upload_type=TemporaryMediaType.SPOTTING_EVENT,
        )
    )
    for upload in uploads:
        withdraw_upload(upload)
    TemporaryMedia.objects.bulk_update(uploads, ["status", "metadata"])

    # 2. A conversion that got here first holds the event until its photo is linked.
    list(Event.objects.select_for_update().filter(id=instance.id).values_list("id"))

    # 3. Unlink the photos here: a link added after the delete collected its rows
    # would fail the delete.
    links = EventMedia.objects.filter(event_id=instance.id)
    media_ids = list(links.values_list("media_id", flat=True))
    links.delete()

    # 4. Hide those nothing else links to. Hidden, not deleted: a takedown needs
    # the row's references to the copies.
    Media.objects.filter(id__in=media_ids, hidden_at__isnull=True).exclude(
        linked_media()
    ).update(hidden_at=now(), modified=now())
