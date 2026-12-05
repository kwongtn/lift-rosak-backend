import logging
import uuid
from typing import TYPE_CHECKING

from asgiref.sync import async_to_sync
from django.conf import settings
from django.core.cache import cache
from django.db import OperationalError

from reporting.models import Issue
from reporting.services import alerts, faults
from reporting.services.alerts import AlertTrigger
from rosak.celery import app as celery_app

if TYPE_CHECKING:
    from telegram import InlineKeyboardMarkup, Message

logger = logging.getLogger(__name__)

# One message per issue and trigger (an added unit: per issue its adding opened, so
# a unit shown again is news again), even when a close is undone and made again or
# a review flag turns off and on (a review flag: per moderator review). A send that
# fails gives its key back.
ALERT_SENT_SECONDS = 30 * 24 * 60 * 60
# "It works now" on a team-marked unit: one message per unit a day, however many
# riders say it.
TEAM_CLAIM_SECONDS = 24 * 60 * 60
# Telegram takes about 20 messages a minute in one group; a burst waits its turn in
# the worker and every message reads the state when it is sent.
# shortcut: Celery limits per task and worker node, not across nodes; with several
# worker nodes, divide the rate between them or move the limit into the cache.
ALERT_RATE_LIMIT = "15/m"
ALERT_TASK_OPTIONS = {
    "bind": True,
    "autoretry_for": (OperationalError,),
    "max_retries": 3,
    "retry_backoff": True,
    "retry_backoff_max": 600,
    "rate_limit": ALERT_RATE_LIMIT,
}


@celery_app.task(
    bind=True,
    name="reporting.tasks.sweep_asset_issues",
    autoretry_for=(OperationalError,),
    max_retries=3,
    retry_backoff=True,
    retry_backoff_max=600,
)
def sweep_asset_issues(self) -> int:
    """Hourly (`rosak/celery.py`): the 72-hour close of quiet one-report issues.
    Idempotent; closes nothing while `ASSET_FAULTS` is off. A dropped database
    connection is retried at most 3 times. Returns how many issues it closed."""
    return faults.sweep()


@celery_app.task(name="reporting.tasks.send_moderator_alert", **ALERT_TASK_OPTIONS)
def send_moderator_alert(
    self,
    trigger: str,
    asset_id: int,
    issue_id: str | None,
    entry_id: str | None,
) -> bool:
    """Send one moderator alert (`reporting.services.alerts`), reading the state as it
    is now. Sends nothing when the chat is unset, nothing is left to say, or this
    alert went out already. While `TELEGRAM_WEBHOOK_SECRET` is set the message is
    kept as an `AssetAlert` and may carry buttons (`telegram_provider/asset_alerts.py`).
    A dropped database connection before the send is retried at most 3 times; the
    send itself is never retried here (`send_message` retries and dead-letters).
    Returns whether a message went out."""
    chat_id = settings.TELEGRAM_MODERATOR_CHAT_ID
    if not chat_id:
        return False
    about = {
        "asset_id": asset_id,
        "issue_id": uuid.UUID(issue_id) if issue_id else None,
        "entry_id": entry_id,
    }
    text = alerts.alert_text(AlertTrigger(trigger), **about)
    if text is None:
        return False
    key = f"asset-alert:{trigger}:{issue_id or asset_id}"
    seconds = ALERT_SENT_SECONDS
    if trigger == AlertTrigger.TEAM_MARK_CLAIM:
        key, seconds = f"asset-alert:{trigger}:{asset_id}", TEAM_CLAIM_SECONDS
    elif trigger == AlertTrigger.NEEDS_REVIEW:
        # a flag raised after a moderator's review is news again
        reviewed = (
            Issue.objects.filter(pk=issue_id)
            .values_list("reviewed_at", flat=True)
            .first()
        )
        key += f":{reviewed.isoformat() if reviewed else 'never'}"
    elif trigger in alerts.NOTE_TRIGGERS:
        key = f"asset-alert:{trigger}:{entry_id}"
    if not _first_time(key, seconds):
        return False
    alert_id = keyboard = None
    if settings.TELEGRAM_WEBHOOK_SECRET:
        from telegram_provider import asset_alerts  # reporting -> telegram_provider

        try:
            prepared = asset_alerts.prepare(AlertTrigger(trigger), **about)
        except Exception:
            _release([key])  # nothing went out, so a retry or the next alert sends
            raise
        if prepared is None:
            _release([key])
            return False
        alert_id, text, keyboard = prepared
    message = _send(chat_id, text, f"{trigger} for asset {asset_id}", keyboard)
    if message is None:
        _release([key])
    if alert_id is not None:
        asset_alerts.record_send(alert_id, message)
    return message is not None


@celery_app.task(name="reporting.tasks.send_quiet_close_summary", **ALERT_TASK_OPTIONS)
def send_quiet_close_summary(self, issue_ids: list[str]) -> bool:
    """The sweep's one message for the lift issues it closed by the 72-hour rule,
    those still closed that way and not announced yet. Retries and sends like
    `send_moderator_alert`. Returns whether a message went out."""
    chat_id = settings.TELEGRAM_MODERATOR_CHAT_ID
    if not chat_id:
        return False
    trigger = AlertTrigger.LIFT_CLOSED_NO_OBJECTION
    closed = alerts.quietly_closed_lift_issues([uuid.UUID(pk) for pk in issue_ids])
    keys = {issue.pk: f"asset-alert:{trigger}:{issue.pk}" for issue in closed}
    issues = [issue for issue in closed if _first_time(keys[issue.pk])]
    if not issues:
        return False
    message = _send(chat_id, alerts.summary_text(issues), "summary of 72-hour closes")
    if message is None:
        _release([keys[issue.pk] for issue in issues])
    return message is not None


def _send(
    chat_id: str, text: str, what: str, keyboard: "InlineKeyboardMarkup | None" = None
) -> "Message | None":
    """The sent message, or None when it did not go out."""
    from telegram import LinkPreviewOptions

    from telegram_provider.utils import send_message  # reporting -> telegram_provider

    try:
        message = async_to_sync(send_message)(
            chat_id,
            text,
            parse_mode="HTML",
            link_preview_options=LinkPreviewOptions(is_disabled=True),
            **({"reply_markup": keyboard} if keyboard else {}),
        )
    except Exception as exc:  # boundary: its text can hold the bot token
        logger.error("Moderator alert %s failed: %s", what, type(exc).__name__)
        return None
    if message is None:
        logger.warning("Moderator alert %s was dead-lettered", what)
    return message


def _first_time(key: str, seconds: int = ALERT_SENT_SECONDS) -> bool:
    """Claim `key` (an atomic `cache.add`). If the cache fails, send anyway: a rare
    second message beats a lost one. Local `DEBUG` (`DummyCache`) never dedupes."""
    try:
        return cache.add(key, True, seconds)
    except Exception as exc:  # boundary: the cache error may name its URL
        logger.warning("Moderator alert dedupe unavailable: %s", type(exc).__name__)
        return True


def _release(keys: list[str]) -> None:
    """Give back the keys of a send that failed, so the next alert for the same thing
    tries again (one that timed out but arrived may then repeat: better than lost)."""
    try:
        cache.delete_many(keys)
    except Exception as exc:  # boundary: the cache error may name its URL
        logger.warning("Moderator alert dedupe unavailable: %s", type(exc).__name__)
