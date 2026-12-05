from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver

from common.enums import ClearanceType, TemporaryMediaStatus
from common.models import TemporaryMedia
from common.tasks import (
    check_temporary_media_nsfw,
    convert_temporary_media_to_media_task,
)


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
        transaction.on_commit(
            lambda: check_temporary_media_nsfw.apply_async(kwargs=task_kwargs)
        )
