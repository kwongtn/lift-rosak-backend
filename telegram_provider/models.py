from django.db import models
from model_utils.models import TimeStampedModel

from telegram_provider.enums import MessageDirection


class TelegramLogs(TimeStampedModel):
    direction = models.IntegerField(choices=MessageDirection.choices)
    payload = models.JSONField()
    retry_count = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True, default="")
    sent_at = models.DateTimeField(null=True, blank=True)


class TelegramSpottingEventLog(models.Model):
    spotting_event = models.ForeignKey(
        "spotting.Event",
        on_delete=models.SET_NULL,
        null=True,
        related_name="telegram_logs",
    )
    telegram_log = models.ForeignKey(
        "telegram_provider.TelegramLogs",
        on_delete=models.CASCADE,
        related_name="telegram_logs",
    )


class TelegramSocialMediaLinkLog(models.Model):
    social_media_link = models.ForeignKey(
        "incident.SocialMediaLink",
        on_delete=models.CASCADE,
        related_name="telegram_social_media_link_logs",
    )
    telegram_log = models.ForeignKey(
        "telegram_provider.TelegramLogs",
        on_delete=models.CASCADE,
        related_name="social_media_link_logs",
    )


class AssetAlert(TimeStampedModel):
    """A station equipment alert sent to the moderator group while the webhook secret
    is set (`telegram_provider/asset_alerts.py`): which message, about what, and what
    its buttons last did."""

    # an `AlertTrigger` of `reporting.services.alerts`
    trigger = models.CharField(max_length=32)
    # A merge moves the unit's rows to the kept unit first; deleting a unit takes its.
    asset = models.ForeignKey(
        "operation.Asset", on_delete=models.CASCADE, related_name="+"
    )
    issue = models.ForeignKey(
        "reporting.Issue",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="+",
    )
    # the claim or note a links-only alert is about
    report = models.ForeignKey(
        "reporting.Report",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    chat_id = models.CharField(max_length=64)
    # empty while the message is being sent
    message_id = models.BigIntegerField(null=True, blank=True)
    # Goes up with every change to the unit or its issues: a button carrying an older
    # one is refused.
    version = models.PositiveIntegerField(default=0)
    # the version the message shows
    drawn_version = models.PositiveIntegerField(default=0)
    # the issue's `last_broken_at` as shown, which "fixed" and "dismiss" send back
    seen_last_broken_at = models.DateTimeField(null=True, blank=True)
    # a new-unit alert whose unit was merged away
    unit_merged = models.BooleanField(default=False)
    # The last button used: its verb, who, when, and what it wrote (for Undo). The
    # name is the moderator's Telegram name, cleared when their account is deleted.
    done_verb = models.CharField(max_length=2, blank=True, default="")
    done_by = models.ForeignKey(
        "common.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    done_name = models.CharField(max_length=130, blank=True, default="")
    done_at = models.DateTimeField(null=True, blank=True)
    done_report = models.ForeignKey(
        "reporting.Report",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    done_vote = models.ForeignKey(
        "reporting.Vote",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
