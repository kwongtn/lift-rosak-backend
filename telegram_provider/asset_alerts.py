"""The moderator alerts that can carry buttons (build notes 8, "1b, buttons").

While `TELEGRAM_WEBHOOK_SECRET` is set, each alert about one unit is kept as an
`AssetAlert`: the message, and a `version` that goes up (`bump`) with every change
to the unit or its issues, from the fault services and the unit's save signal. A
button's callback data (`fm:<verb>:<alert>:<version>`) carries the version it was
drawn at, so a tap on an older message is refused (`asset_handlers`). Each bump
queues a redraw of the message after the commit. Lift issues offer Confirm, Fixed
and Dismiss, a rider's new unit Verify and Dismiss, and every other alert links only.
"""

import contextlib
import html
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, NamedTuple

from asgiref.sync import async_to_sync, sync_to_async
from django.conf import settings
from django.core.cache import cache
from django.db import DatabaseError, transaction
from django.db.models import F, Q
from django.utils import timezone
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions

from operation.enums import AssetSource, AssetStatus, AssetType
from operation.models import Asset
from telegram_provider import utils
from telegram_provider.models import AssetAlert

# reporting is imported inside functions: no module-level cross-app import
if TYPE_CHECKING:
    from reporting.models import Issue

logger = logging.getLogger(__name__)

# values of `reporting.services.alerts.AlertTrigger` whose messages carry buttons
LIFT_TRIGGERS = ("NEW_LIFT_ISSUE", "NEEDS_REVIEW")
NEW_UNIT_TRIGGER = "RIDER_ADDED_UNIT"
BUTTON_TRIGGERS = (*LIFT_TRIGGERS, NEW_UNIT_TRIGGER)
LABELS = {
    "c": "Confirm",
    "f": "Fixed, checked",
    "d": "Dismiss",
    "v": "Verify",
    "u": "Undo",
    "fy": "Yes",
    "di": "Wrong report",
    "dd": "Duplicate",
    "b": "Back",
}
# the button that asked, for each button of a second tap
SECOND_TAP = {"fy": "f", "di": "d", "dd": "d"}
CHECK_QUESTION = "Did you or the operator check it? Riders will see it as working."
TEAM_QUESTION = (
    "Did you or the operator check it? The team mark stays, so riders still see "
    "'Under maintenance'. Only the MLPTF team can clear it."
)
DISMISS_QUESTION = "Dismiss it as a wrong report or a duplicate?"
ACTIONS = {
    "c": "Confirmed broken",
    "fy": "Fixed, checked",
    "di": "Dismissed as a wrong report",
    "dd": "Dismissed as a duplicate",
    "v": "Verified",
    "u": "Undone",
}
# how long a queued redraw stands for later changes, should its task never run
REDRAW_QUEUED_SECONDS = 300


class Prepared(NamedTuple):
    alert_id: int
    text: str
    keyboard: InlineKeyboardMarkup | None


@dataclass(frozen=True)
class Drawing:
    chat_id: str
    message_id: int
    version: int
    text: str
    keyboard: InlineKeyboardMarkup | None


# -- changes -------------------------------------------------------------------------


def _with_buttons() -> Q:
    """The rows whose messages can carry buttons."""
    lift_issue = Q(trigger__in=LIFT_TRIGGERS, asset__asset_type=AssetType.LIFT)
    return lift_issue | Q(trigger=NEW_UNIT_TRIGGER, unit_merged=False)


def bump(
    asset_id: int, issue_ids: Sequence[uuid.UUID] = (), *, unit: bool = False
) -> None:
    """The unit or one of `issue_ids` changed: the messages with buttons about them
    are out of date. Call it in the change's transaction. `unit`: the unit itself was
    saved, so its new-unit messages are out of date even if it is verified.

    A message about an old, closed issue is left alone: it offers nothing."""
    from reporting.enums import OPEN_ISSUE_STATES
    from reporting.services import lifecycle

    # shortcut: a Django admin save of a unit locks the unit's row and then these
    # rows; a rider's write that closes a due issue and then shows a hidden unit takes
    # them the other way round, so the two at the same moment on one unit could
    # deadlock (Postgres aborts one: try again).
    live = (
        Q(issue_id__in=issue_ids)
        | Q(issue__state__in=OPEN_ISSUE_STATES)
        | Q(done_at__gte=timezone.now() - timedelta(minutes=lifecycle.UNDO_MINUTES))
        | Q(trigger=NEW_UNIT_TRIGGER, asset__is_verified=False)
    )
    if unit:
        live |= Q(trigger=NEW_UNIT_TRIGGER)
    rows = AssetAlert.objects.filter(_with_buttons() & live, asset_id=asset_id)
    _advance(list(rows.values_list("pk", flat=True)))


def move_to_merged_unit(source_id: int, target_id: int) -> None:
    """Called by a merge before it deletes `source`, which would take its alerts: they
    move to the kept unit, as its issues did, and a new-unit one offers nothing."""
    rows = AssetAlert.objects.filter(asset_id=source_id)
    moved = list(rows.filter(_with_buttons()).values_list("pk", flat=True))
    rows.filter(trigger=NEW_UNIT_TRIGGER).update(unit_merged=True)
    rows.update(asset_id=target_id)
    _advance(moved)


def _advance(pks: list[int]) -> None:
    if not pks:
        return
    AssetAlert.objects.filter(pk__in=pks).update(version=F("version") + 1)
    for pk in pks:
        transaction.on_commit(partial(queue_redraw, pk), robust=True)


# -- redraws -------------------------------------------------------------------------


def _queued_key(alert_id: int) -> str:
    return f"asset-alert-redraw:{alert_id}"


def queue_redraw(alert_id: int) -> None:
    """Publish one redraw of the message, unless one waits already (Telegram takes
    about 20 messages a minute in a group, edits included). One publish attempt, like
    the alerts; never raises."""
    from reporting.services import alerts
    from telegram_provider.tasks import redraw_asset_alert  # tasks imports this

    key = _queued_key(alert_id)
    try:
        if not cache.add(key, True, REDRAW_QUEUED_SECONDS):
            return
    except Exception as error:  # boundary: the cache error may name its URL
        logger.warning("Redraw dedupe unavailable: %s", type(error).__name__)
    what = f"redraw of alert {alert_id}"
    if not alerts.publish(redraw_asset_alert, {"alert_id": alert_id}, what):
        with contextlib.suppress(Exception):
            cache.delete(key)


def redraw(alert_id: int) -> bool:
    """The queued redraw: edit the message if it shows an older version."""
    with contextlib.suppress(Exception):
        cache.delete(_queued_key(alert_id))  # a change from now on queues again
    behind = AssetAlert.objects.filter(pk=alert_id, message_id__isnull=False)
    if not behind.exclude(version=F("drawn_version")).exists():
        return False
    return async_to_sync(draw)(alert_id)


async def draw(
    alert_id: int,
    *,
    prompt: str | None = None,
    version: int | None = None,
    attempts: int = utils.MAX_RETRIES,
    ping_admin: bool = True,
) -> bool:
    """Edit the message to the unit's state now, asking the question of `prompt`
    ("f" or "d") if it is still offered and nothing changed since `version`, the
    tapped one. True when the message shows it. A message somebody deleted is
    forgotten: its row goes."""
    from reporting.services import faults

    drawing = await sync_to_async(faults.fresh_reads(compose))(
        alert_id, prompt, version
    )
    if drawing is None:
        return False
    edited = await utils.edit_message(
        drawing.chat_id,
        drawing.message_id,
        drawing.text,
        attempts=attempts,
        ping_admin=ping_admin,
        parse_mode="HTML",
        link_preview_options=LinkPreviewOptions(is_disabled=True),
        reply_markup=drawing.keyboard,
    )
    row = AssetAlert.objects.filter(pk=alert_id)
    if edited is None:
        await row.adelete()
        return False
    if edited:
        await row.aupdate(drawn_version=drawing.version)
        # Two redraws can cross, and the older edit land last: if the row has moved
        # on from what this one drew, draw again.
        # shortcut: should the other one record after this one although its edit
        # landed first, the queued redraw sees nothing to do; force it if a message
        # is ever seen stale.
        if await row.exclude(version=drawing.version).aexists():
            await sync_to_async(queue_redraw)(alert_id)
    return edited


def compose(
    alert_id: int, prompt: str | None = None, version: int | None = None
) -> Drawing | None:
    """The message as it reads now. The alert, and so its version, is read before the
    unit: a change committed meanwhile leaves these buttons stale, never current.
    None for a message in a chat that is no longer the moderators'."""
    from reporting.models import Issue
    from reporting.services import alerts

    alert = (
        AssetAlert.objects.select_related("done_report", "done_vote")
        .filter(pk=alert_id, message_id__isnull=False)
        .first()
    )
    if alert is None or alert.chat_id != settings.TELEGRAM_MODERATOR_CHAT_ID:
        return None
    unit = Asset.objects.select_related("station").filter(pk=alert.asset_id).first()
    if unit is None:
        return None
    issue = Issue.objects.filter(pk=alert.issue_id).first() if alert.issue_id else None
    now = timezone.now()
    verbs = offered(alert, unit, issue, now)
    lines = [
        line for line in (_status(alert, unit, issue), _action(alert, unit)) if line
    ]
    # a question is asked only about the state the tap saw
    if prompt in verbs and alert.version == version:
        lines.append(_question(prompt, unit))
    else:
        prompt = None
    text = alerts.body(alerts.AlertTrigger(alert.trigger), unit, now)
    if lines:
        text += "\n\n" + "\n".join(lines)
    if issue is not None:
        # what "fixed" and "dismiss" send back, unless the message is stale already
        AssetAlert.objects.filter(pk=alert.pk, version=alert.version).update(
            seen_last_broken_at=issue.last_broken_at
        )
    return Drawing(
        alert.chat_id,
        alert.message_id,
        alert.version,
        text,
        keyboard(alert, verbs, prompt),
    )


# -- what a message offers and says --------------------------------------------------


def offered(
    alert: AssetAlert, unit: Asset, issue: "Issue | None", now: datetime
) -> list[str]:
    """The buttons the message offers now. A tap is acted on only if its verb is one."""
    from reporting.enums import OPEN_ISSUE_STATES

    if alert.unit_merged:
        return []
    is_open = issue is not None and issue.state in OPEN_ISSUE_STATES
    verbs: list[str] = []
    if alert.trigger in LIFT_TRIGGERS:
        if unit.asset_type == AssetType.LIFT and is_open and not unit.is_hidden:
            verbs = ["c", "f", "d"]
    elif alert.trigger == NEW_UNIT_TRIGGER and not unit.is_hidden:
        if unit.source == AssetSource.RIDER and not unit.is_verified:
            verbs.append("v")
        if is_open:
            verbs.append("d")
    if _can_undo(alert, unit, now):
        # what Undo takes back is not offered again beside it
        done = {"c": "c", "fy": "f", "v": "v"}.get(alert.done_verb)
        verbs = [verb for verb in verbs if verb != done] + ["u"]
    return verbs


def keyboard(
    alert: AssetAlert, verbs: list[str], prompt: str | None = None
) -> InlineKeyboardMarkup | None:
    """The buttons at the alert's version; none while the webhook secret is unset."""
    if not settings.TELEGRAM_WEBHOOK_SECRET or not verbs:
        return None
    if prompt == "f":
        rows = [["fy", "b"]]
    elif prompt == "d":
        rows = [["di", "dd"], ["b"]]
    else:
        main = [verb for verb in verbs if verb != "u"]
        rows = [main[i : i + 2] for i in range(0, len(main), 2)]
        if "u" in verbs:
            rows.append(["u"])
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    LABELS[verb],
                    callback_data=f"fm:{verb}:{alert.pk}:{alert.version}",
                )
                for verb in row
            ]
            for row in rows
        ]
    )


def _can_undo(alert: AssetAlert, unit: Asset, now: datetime) -> bool:
    from reporting.services import lifecycle

    return (
        alert.done_by_id is not None
        and alert.done_at is not None
        and alert.done_verb != "u"
        and lifecycle.can_undo(alert.done_at, now)
        and not _taken_back(alert, unit)
    )


def _taken_back(alert: AssetAlert, unit: Asset) -> bool:
    """Whether what the last button wrote has been undone since."""
    if alert.done_verb in ("", "u"):
        return False
    if alert.done_verb == "v":
        return not (unit.is_verified and unit.verified_at == alert.done_at)
    row = alert.done_report or alert.done_vote
    return row is None or row.is_removed


def _status(alert: AssetAlert, unit: Asset, issue: "Issue | None") -> str | None:
    """What the state line does not say."""
    from reporting.enums import IssueState, ResolutionKind
    from reporting.models import Resolution

    if alert.unit_merged:
        return "The added unit was merged into this one."
    if unit.is_hidden:
        return "The unit is hidden from riders."
    if alert.trigger == NEW_UNIT_TRIGGER and unit.is_verified:
        return "The unit is verified."
    if issue is None:
        return None
    if issue.state == IssueState.RESOLVED:
        return "This report is closed."
    if issue.state != IssueState.DISMISSED:
        return None
    kind = (
        Resolution.available_objects.filter(issue=issue)
        .values_list("kind", flat=True)
        .first()
    )
    return {
        ResolutionKind.DUPLICATE: "This report was closed as a duplicate.",
        ResolutionKind.WITHDRAWN: "This report was withdrawn.",
    }.get(kind, "This report was dismissed.")


def _action(alert: AssetAlert, unit: Asset) -> str | None:
    """Which moderator last pressed a button (their Telegram name), what it did and
    when (naive Kuala Lumpur time, as stored)."""
    if not alert.done_verb or alert.done_at is None:
        return None
    name = html.escape(alert.done_name or "a moderator", quote=False)
    at = alert.done_at
    line = f"{ACTIONS[alert.done_verb]} by {name}, {at.day} {at:%b %H:%M}"
    return f"{line} (since undone)" if _taken_back(alert, unit) else line


def _question(prompt: str, unit: Asset) -> str:
    if prompt == "d":
        return DISMISS_QUESTION
    if unit.status == AssetStatus.UNDER_MAINTENANCE:
        return TEAM_QUESTION
    return CHECK_QUESTION


# -- the first send (reporting/tasks.py) ---------------------------------------------


def prepare(
    trigger: str,
    *,
    asset_id: int,
    issue_id: uuid.UUID | None,
    entry_id: str | None,
) -> Prepared | None:
    """Before an alert goes out: its row, text and buttons, all read under the unit's
    lock so no change slips in between. None when there is nothing left to say."""
    from reporting.services import faults

    return faults.fresh_reads(_prepare)(trigger, asset_id, issue_id, entry_id)


def _prepare(
    trigger: str, asset_id: int, issue_id: uuid.UUID | None, entry_id: str | None
) -> Prepared | None:
    from reporting.models import Issue
    from reporting.services import alerts, faults

    with transaction.atomic():
        faults.lock_unit(None, asset_id)
        text = alerts.alert_text(
            trigger, asset_id=asset_id, issue_id=issue_id, entry_id=entry_id
        )
        if text is None:
            return None
        unit = Asset.objects.get(pk=asset_id)
        issue = Issue.objects.filter(pk=issue_id).first() if issue_id else None
        alert = AssetAlert.objects.create(
            trigger=trigger,
            asset=unit,
            issue=issue,
            report_id=entry_id.removeprefix("r:") if entry_id else None,
            chat_id=settings.TELEGRAM_MODERATOR_CHAT_ID,
            seen_last_broken_at=issue.last_broken_at if issue else None,
        )
        verbs = offered(alert, unit, issue, timezone.now())
        return Prepared(alert.pk, text, keyboard(alert, verbs))


def record_send(alert_id: int, message: object | None) -> None:
    """After the send: keep the message's ID, or drop the row of a message that never
    went out. Redraws if the unit changed while it was sent. A database error is
    logged, not raised: the message is out, and a retry would send it twice."""
    message_id = getattr(message, "message_id", None)
    rows = AssetAlert.objects.filter(pk=alert_id)
    try:
        if message_id is None:
            rows.delete()
            return
        rows.update(message_id=message_id)
        changed = rows.exclude(version=F("drawn_version")).exists()
    except DatabaseError as error:
        logger.error(
            "Moderator alert %s not recorded: %s", alert_id, type(error).__name__
        )
        return
    if changed:
        queue_redraw(alert_id)
