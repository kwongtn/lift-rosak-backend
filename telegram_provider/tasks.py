from datetime import datetime, timedelta

from django.conf import settings
from django.db import OperationalError

from rosak.celery import app as celery_app
from telegram_provider import asset_alerts
from telegram_provider.models import TelegramLogs


@celery_app.task(
    bind=True,
    name="telegram_provider.tasks.redraw_asset_alert",
    autoretry_for=(OperationalError,),
    max_retries=3,
    retry_backoff=True,
    retry_backoff_max=600,
    # Telegram takes about 20 messages a minute in one group, edits included.
    # shortcut: with the alert sends' 15 a minute a burst can pass 20; Telegram's
    # RetryAfter is honoured. Give both one limit if that shows up.
    rate_limit="10/m",
)
def redraw_asset_alert(self, alert_id: int) -> bool:
    """Bring one moderator message up to date (`asset_alerts.redraw`)."""
    return asset_alerts.redraw(alert_id)


@celery_app.task(bind=True)
def cleanup_telegram_logs(
    self,
    *args,
    **kwargs,
):
    TelegramLogs.objects.filter(
        created__lte=datetime.now() - timedelta(days=settings.TELEGRAM_CLEANUP_DAYS)
    ).delete()
