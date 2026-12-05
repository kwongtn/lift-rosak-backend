"""Moderator buttons on the station equipment alerts (build notes 8, "1b, buttons").

A tap is a callback query `fm:<verb>:<alert>:<version>`. Before it changes anything,
in order: the webhook secret is set (`views` has checked the request's header), it
comes from the moderator chat, on the message the alert holds, from a linked account
that is not blocked, that Firebase says exists and is enabled, and that holds
`ASSET_MODERATOR` (group membership is never enough); then the button's version is
the current one. Writes go through `reporting.services.faults` with
`source=TELEGRAM`, under the unit's lock, with a `client_key` made from the alert,
verb and version. Every query is answered.
"""

import logging
import re
import traceback
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from telegram import CallbackQuery, Update
from telegram.error import TelegramError

from common.models import User
from telegram_provider import asset_alerts
from telegram_provider.accounts import account_enabled
from telegram_provider.models import AssetAlert

# reporting is imported inside functions: no module-level cross-app import
if TYPE_CHECKING:
    from reporting.services.faults import FaultResult

logger = logging.getLogger(__name__)

PATTERN = r"^fm:"
DATA = re.compile(r"fm:([a-z]{1,2}):([0-9]{1,18}):([0-9]{1,9})")
# the namespace of the buttons' client keys
NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "rosak:asset-alert-button")

REFUSED = "You cannot use this button."
STALE = "This changed. Check again."
FAILED = "That did not work. Try again."
DONE = "Done."
NOT_YOURS = "Only the moderator who pressed it can undo it."
TOO_LATE = "Undo works for 15 minutes."
UNDO_BLOCKED = "Cannot undo: the unit has another open report."


@dataclass(frozen=True)
class Tap:
    verb: str
    alert_id: int
    version: int
    telegram_id: int
    name: str
    chat_id: int
    chat_username: str | None
    message_id: int


@dataclass(frozen=True)
class Reply:
    """What a tap is answered with, and whether to redraw the message after."""

    answer: str | None = None
    draw: bool = False
    prompt: str | None = None


STALE_REPLY = Reply(STALE, draw=True)


async def moderator_button(update: Update, context) -> None:
    """The handler of `fm:` callback queries. Never raises: the application's error
    handler would log the frames and send the update to the admin chat."""
    query = update.callback_query
    if query is None:
        return
    tap = None
    try:
        tap = _parse(query)
        reply = await _press(tap) if tap else Reply(REFUSED)
    except Exception as error:  # boundary: see above
        _log_failure(error)
        reply = Reply(FAILED)
    try:
        await query.answer(text=reply.answer)
    except TelegramError as error:
        logger.warning("Moderator button not answered: %s", type(error).__name__)
    if tap is None or not reply.draw:
        return
    try:
        # One try, so the webhook is not held: a failed redraw is queued instead (a
        # question is not), and that one tells the admin chat if it fails too.
        queued = reply.prompt is None
        drawn = await asset_alerts.draw(
            tap.alert_id,
            prompt=reply.prompt,
            version=tap.version,
            attempts=1,
            ping_admin=not queued,
        )
        if not drawn and queued:
            await sync_to_async(asset_alerts.queue_redraw)(tap.alert_id)
    except Exception as error:  # boundary: see above
        _log_failure(error)


def _log_failure(error: Exception) -> None:
    # The type and place only: frames hold the bot, whose repr has its token.
    place = traceback.extract_tb(error.__traceback__)[-1]
    logger.error(
        "Moderator button failed: %s at %s:%s",
        type(error).__name__,
        place.filename,
        place.lineno,
    )


def _parse(query: CallbackQuery) -> Tap | None:
    data = DATA.fullmatch(query.data or "")
    if data is None or data[1] not in asset_alerts.LABELS or query.message is None:
        return None
    return Tap(
        verb=data[1],
        alert_id=int(data[2]),
        version=int(data[3]),
        telegram_id=query.from_user.id,
        name=query.from_user.full_name,
        chat_id=query.message.chat.id,
        chat_username=query.message.chat.username,
        message_id=query.message.message_id,
    )


async def _press(tap: Tap) -> Reply:
    from reporting.services import faults

    user = await sync_to_async(_tapper)(tap)
    if user is None or not await account_enabled(user):
        return Reply(REFUSED)
    try:
        return await sync_to_async(faults.fresh_reads(_act))(tap, user.pk)
    except PermissionError:
        return Reply(REFUSED)
    except faults.FaultInputError as error:
        return Reply(str(error)[:200], draw=True)


def _tapper(tap: Tap) -> User | None:
    """The account a tap acts as: the secret is set, the tap is on the alert's message
    (one that has buttons) in the moderator chat, and the account linked to the
    Telegram user is not blocked. None otherwise."""
    chat = settings.TELEGRAM_MODERATOR_CHAT_ID
    if not settings.TELEGRAM_WEBHOOK_SECRET or not chat or not _is_chat(tap, chat):
        return None
    if not AssetAlert.objects.filter(
        pk=tap.alert_id,
        chat_id=chat,
        message_id=tap.message_id,
        trigger__in=asset_alerts.BUTTON_TRIGGERS,
    ).exists():
        return None
    return User.objects.filter(
        telegram_id=str(tap.telegram_id), is_blocked=False
    ).first()


def _is_chat(tap: Tap, configured: str) -> bool:
    if configured.startswith("@"):  # a public group set by its name
        return f"@{tap.chat_username or ''}".lower() == configured.lower()
    return str(tap.chat_id) == configured


def _act(tap: Tap, user_id: int) -> Reply:
    """Under the locks: the account and its clearance, then the version, then the
    button."""
    from reporting.services import faults

    with transaction.atomic():
        row = AssetAlert.objects.filter(pk=tap.alert_id, message_id=tap.message_id)
        asset_id = row.values_list("asset_id", flat=True).first()
        if asset_id is None:
            return Reply(REFUSED)
        faults.lock_unit(user_id, asset_id)
        linked = User.objects.filter(
            pk=user_id, telegram_id=str(tap.telegram_id), is_blocked=False
        )
        if not linked.exists() or not faults.is_moderator(user_id):
            return Reply(REFUSED)
        current = row.filter(asset_id=asset_id, version=tap.version)
        if not current.exists():
            return STALE_REPLY
        # as on any write, a due 72-hour close comes first, and makes the tap stale
        faults.close_if_due(asset_id)
        alert = current.select_related(
            "asset", "issue", "done_report", "done_vote"
        ).first()
        if alert is None:
            return STALE_REPLY
        if tap.verb == "u":
            return _undo(tap, alert, user_id)
        if tap.verb == "b":
            return Reply(draw=True)
        verbs = asset_alerts.offered(alert, alert.asset, alert.issue, timezone.now())
        if asset_alerts.SECOND_TAP.get(tap.verb, tap.verb) not in verbs:
            return STALE_REPLY
        if tap.verb in ("f", "d"):
            return Reply(draw=True, prompt=tap.verb)
        return _write(tap, alert, user_id)


def _write(tap: Tap, alert: AssetAlert, user_id: int) -> Reply:
    """Confirm, "Yes" (fixed), Verify, "Wrong report" or Duplicate."""
    from reporting.enums import DismissReason, ReportSource
    from reporting.services import faults

    writer = faults.Writer.user(user_id, ReportSource.TELEGRAM)
    # one write per button, however often the tap is delivered
    key = uuid.uuid5(NAMESPACE, f"{alert.pk}:{tap.verb}:{tap.version}")
    now = timezone.now()
    # "fixed" and "dismiss" send back what the message showed, so a newer "broken"
    # refuses them
    seen = alert.seen_last_broken_at
    if tap.verb in ("fy", "di", "dd") and (seen is None or alert.issue_id is None):
        return STALE_REPLY
    match tap.verb:
        case "c":
            result = faults.report_problem(
                writer,
                client_key=key,
                asset_id=alert.asset_id,
                issue_id=alert.issue_id,
            )
        case "fy":
            result = faults.report_working(
                writer,
                asset_id=alert.asset_id,
                client_key=key,
                issue_id=alert.issue_id,
                seen_last_broken_at=seen,
            )
        case "v":
            result = faults.moderate_unit(writer, alert.asset_id, verify=True, now=now)
        case _:
            result = faults.moderate_issue(
                writer,
                alert.issue_id,
                dismiss=(
                    DismissReason.INVALID
                    if tap.verb == "di"
                    else DismissReason.DUPLICATE
                ),
                seen_last_broken_at=seen,
            )
    if reply := _refusal(result):
        return reply
    _record(tap, alert, user_id, now, result.entry_id)
    return Reply(DONE, draw=True)


def _undo(tap: Tap, alert: AssetAlert, user_id: int) -> Reply:
    """Take back what the last button wrote, for the moderator who pressed it, within
    15 minutes."""
    from reporting.enums import ReportSource
    from reporting.services import faults, lifecycle

    if alert.done_verb in ("", "u"):
        return STALE_REPLY
    if alert.done_by_id != user_id:
        return Reply(NOT_YOURS)
    now = timezone.now()
    if not lifecycle.can_undo(alert.done_at, now):
        return Reply(TOO_LATE, draw=True)
    # only while the message offers it: not merged away, and what the button wrote
    # (its own verification too) not taken back since
    if "u" not in asset_alerts.offered(alert, alert.asset, alert.issue, now):
        return STALE_REPLY
    writer = faults.Writer.user(user_id, ReportSource.TELEGRAM)
    if alert.done_verb == "v":
        result = faults.moderate_unit(writer, alert.asset_id, verify=False)
    elif alert.done_report_id:
        result = faults.retract(writer, f"r:{alert.done_report_id}")
    elif alert.done_vote_id:
        result = faults.retract(writer, f"v:{alert.done_vote_id}")
    else:
        return STALE_REPLY
    if reply := _refusal(result):
        return reply
    _record(tap, alert, user_id, now, None)
    return Reply(DONE, draw=True)


def _refusal(result: "FaultResult") -> Reply | None:
    from reporting.enums import AssetReportError

    match result.error:
        case None:
            return None
        case AssetReportError.CHANGED | AssetReportError.UNIT_GONE:
            return STALE_REPLY
        case AssetReportError.BLOCKED:
            return Reply(REFUSED)
        case AssetReportError.UNDO_REFUSED:
            return Reply(UNDO_BLOCKED, draw=True)
        case AssetReportError.UNDO_EXPIRED:
            return Reply(TOO_LATE, draw=True)
        case _:
            return Reply(FAILED, draw=True)


def _record(
    tap: Tap,
    alert: AssetAlert,
    user_id: int,
    now: datetime,
    entry_id: str | None,
) -> None:
    """Who pressed what, and what it wrote: for the message and Undo."""
    from reporting.services import faults

    kind, pk = faults.parse_entry_id(entry_id) if entry_id else (None, None)
    AssetAlert.objects.filter(pk=alert.pk).update(
        done_verb=tap.verb,
        done_by_id=user_id,
        done_name=tap.name[:130],
        done_at=now,
        done_report_id=pk if kind == "r" else None,
        done_vote_id=pk if kind == "v" else None,
        modified=now,
    )
