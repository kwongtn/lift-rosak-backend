import secrets
import uuid

from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import IntegrityError, models, transaction
from django.db.models import Q
from model_utils.models import TimeStampedModel, UUIDModel

from common.enums import (
    ClearanceType,
    CreditType,
    FeatureFlagType,
    TemporaryMediaStatus,
    TemporaryMediaType,
    UserJejakTransactionCategory,
)
from common.imgur_field import ImgurField
from common.imgur_storage import ImgurStorage
from common.mixins import MediaMixin

STORAGE = ImgurStorage()


class Media(TimeStampedModel, UUIDModel, MediaMixin):
    file = ImgurField(  # TODO: Deprecate in future version
        upload_to=settings.IMGUR_ALBUM,
        storage=STORAGE,
        width_field="width",
        height_field="height",
        null=True,
        blank=True,
        default=None,
    )
    width = models.IntegerField(
        null=True,
        blank=True,
        default=None,
    )
    height = models.IntegerField(
        null=True,
        blank=True,
        default=None,
    )
    uploader = models.ForeignKey(
        to="common.User",
        on_delete=models.PROTECT,
    )

    message_id = models.CharField(max_length=32, null=True, blank=True, default=None)
    file_id = models.CharField(max_length=32, null=True, blank=True, default=None)
    file_name = models.CharField(max_length=128, null=True, blank=True, default=None)
    content_type = models.CharField(max_length=64, null=True, blank=True, default=None)
    caption = models.TextField(blank=True, default="")
    duration = models.PositiveIntegerField(null=True, blank=True, default=None)
    # Set when the spotting it documents is deleted (or by an admin): no public path
    # lists a hidden photo. Hidden, not deleted, so a takedown can still find every
    # copy; an admin clears it to undo.
    hidden_at = models.DateTimeField(null=True, blank=True, default=None)

    @property
    def discord_suffix(self) -> str:
        return (
            f"{settings.DISCORD_MEDIA_WEBHOOK_CHANNEL}/{self.file_id}/{self.file_name}"
        )

    @property
    def url(self) -> str:
        if self.file_id is None or self.file_name is None:
            return None

        return f"https://cdn.discordapp.com/attachments/{self.discord_suffix}"

    @property
    def discord_resizer_url(self) -> str:
        if self.file_id is None or self.file_name is None:
            return None

        return f"https://media.discordapp.net/attachments/{self.discord_suffix}"


def get_temporary_media_file_name(instance, filename: str) -> str:
    extension = filename.split(".")[-1]
    return f"temporary_media/{uuid.uuid4()}.{extension}"


class TemporaryMedia(TimeStampedModel, UUIDModel, MediaMixin):
    file = models.FileField(
        upload_to=get_temporary_media_file_name,
    )
    uploader = models.ForeignKey(
        to="common.User",
        on_delete=models.PROTECT,
    )
    upload_type = models.CharField(
        max_length=255,
        choices=TemporaryMediaType.choices,
    )
    metadata = models.JSONField(default=dict, blank=True)
    fail_count = models.IntegerField(default=0)
    status = models.CharField(
        max_length=255,
        choices=TemporaryMediaStatus.choices,
        default=TemporaryMediaStatus.PENDING,
    )

    uploaded_discord = models.BooleanField(default=False)
    discord_res = models.JSONField(default=dict, blank=True)


class User(TimeStampedModel):
    firebase_id = models.TextField(unique=True)
    nickname = models.CharField(max_length=255, default="", blank=True)

    badges = models.ManyToManyField(to="mlptf.Badge", through="mlptf.UserBadge")
    clearances = models.ManyToManyField(
        to="common.Clearance", through="common.UserClearance"
    )
    telegram_id = models.TextField(
        unique=True,
        default=None,
        null=True,
        blank=True,
    )
    spotting_data_public = models.BooleanField(
        default=False,
        db_default=False,
        help_text="Whether user's historical spotting data is publicly visible",
    )
    # Stops equipment reports and votes on the web and Telegram. Set and cleared
    # by the admin's "retract all and block", which takes the locks.
    is_blocked = models.BooleanField(default=False, db_default=False)

    @property
    def credit_balance(self) -> int:
        balance = self.userjejaktransaction_set.aggregate(
            sum=models.Sum("credit_change")
        )["sum"]

        if balance is None:
            return 0
        else:
            return balance

    @property
    def free_credit_balance(self) -> int:
        balance = self.userjejaktransaction_set.filter(
            credit_type=CreditType.FREE
        ).aggregate(sum=models.Sum("credit_change"))["sum"]

        if balance is None:
            return 0
        else:
            return balance

    @property
    @sync_to_async
    def afree_credit_balance(self) -> int:
        return self.free_credit_balance

    @property
    def non_free_credit_balance(self) -> int:
        balance = self.userjejaktransaction_set.filter(
            ~Q(credit_type=CreditType.FREE)
        ).aggregate(sum=models.Sum("credit_change"))["sum"]

        if balance is None:
            return 0
        else:
            return balance

    @property
    @sync_to_async
    def anon_free_credit_balance(self) -> int:
        return self.non_free_credit_balance

    def __str__(self) -> str:
        return self.firebase_id[:8]

    @property
    def display_name(self) -> str:
        return self.nickname or self.firebase_id[:8]


class UserJejakTransaction(TimeStampedModel):
    user = models.ForeignKey(
        to="common.User",
        on_delete=models.PROTECT,
    )
    category = models.CharField(
        choices=UserJejakTransactionCategory.choices,
        max_length=32,
    )
    credit_type = models.CharField(
        choices=CreditType.choices,
        max_length=16,
    )
    credit_change = models.IntegerField()
    details = models.TextField(
        null=True,
        default=None,
        blank=True,
    )


# Migration 0014 references this function by name: keep it.
def get_verification_code() -> int:
    return 100000 + secrets.randbelow(900000)


VERIFICATION_CODE_DRAWS = 5


class UserVerificationCode(TimeStampedModel):
    user = models.ForeignKey(to="common.User", on_delete=models.CASCADE)
    code = models.PositiveIntegerField(
        unique=True,
        default=get_verification_code,
        validators=[MinValueValidator(100000), MaxValueValidator(999999)],
    )

    @classmethod
    def issue_for_user(cls, user_id: int) -> "UserVerificationCode":
        """Replace the user's codes with one new code: one live code per user.

        The user row is locked so two requests at once cannot both leave a code.
        A code that collides with another user's live one is drawn again.
        """
        for draw in range(VERIFICATION_CODE_DRAWS):
            try:
                with transaction.atomic():
                    User.objects.select_for_update().get(id=user_id)
                    cls.objects.filter(user_id=user_id).delete()
                    return cls.objects.create(
                        user_id=user_id, code=get_verification_code()
                    )
            except IntegrityError:
                if draw == VERIFICATION_CODE_DRAWS - 1:
                    raise
        raise RuntimeError("unreachable")  # the loop returns or raises


class UserClearance(TimeStampedModel):
    user = models.ForeignKey(to="common.User", on_delete=models.CASCADE)
    clearance = models.ForeignKey(to="common.Clearance", on_delete=models.CASCADE)


class Clearance(TimeStampedModel):
    name = models.CharField(max_length=128, unique=True, choices=ClearanceType.choices)
    description = models.TextField(blank=True, null=True, default=None)
    users = models.ManyToManyField(to="common.User", through="common.UserClearance")


class FeatureFlag(TimeStampedModel):
    name = models.CharField(
        max_length=128, unique=True, choices=FeatureFlagType.choices
    )
    description = models.TextField(blank=True, null=True, default=None)
    enabled = models.BooleanField(default=False)

    def __str__(self) -> str:
        return f"{self.name}-{'Enabled' if self.enabled else 'Disabled'}"


class Vote(TimeStampedModel):
    """Universal voting model using ContentType framework for upvote/downvote on any object."""

    # common.User is the platform identity resolved from Firebase tokens in the GraphQL
    # context (rosak/context.py); django.contrib.auth users only exist for the admin site.
    user = models.ForeignKey(
        "common.User", on_delete=models.CASCADE, related_name="votes"
    )
    content_type = models.ForeignKey(ContentType, on_delete=models.PROTECT)
    object_id = models.PositiveBigIntegerField()
    content_object = GenericForeignKey("content_type", "object_id")
    value = models.SmallIntegerField(choices=[(1, "upvote"), (-1, "downvote")])

    class Meta:
        unique_together = ("user", "content_type", "object_id")
        indexes = [
            models.Index(fields=["content_type", "object_id"]),
            models.Index(fields=["user"]),
        ]

    def __str__(self) -> str:
        vote_type = "upvote" if self.value == 1 else "downvote"
        return f"{self.user} {vote_type} on {self.content_type} {self.object_id}"
