"""Keeps the moderator alerts (`AssetAlert`) right for changes the fault services do
not see."""

from typing import Any

from django.db.models.signals import post_save, pre_delete
from django.dispatch import receiver

from telegram_provider import asset_alerts
from telegram_provider.models import AssetAlert


# Senders are named by string, so no app is imported for its model.
@receiver(post_save, sender="operation.Asset")
def unit_saved(
    sender: type, instance: Any, created: bool, raw: bool, **kwargs: Any
) -> None:
    """Django admin, verify and hide save the unit: its messages are out of date."""
    if not created and not raw:
        asset_alerts.bump(instance.pk, unit=True)


@receiver(pre_delete, sender="common.User")
def account_deleted(sender: type, instance: Any, **kwargs: Any) -> None:
    """A deleted moderator's Telegram name leaves their alerts; `SET_NULL` unlinks."""
    AssetAlert.objects.filter(done_by_id=instance.pk).update(done_name="")
