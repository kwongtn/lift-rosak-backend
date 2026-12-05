import asyncio
import contextlib
import time
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from datetime import time as time_of_day
from threading import Lock
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from telegram import Message
from telegram.error import BadRequest, Forbidden, RetryAfter

from operation.enums import VehicleStatus
from operation.models import VehicleLine
from spotting.models import Event
from telegram_provider.enums import MessageDirection
from telegram_provider.models import TelegramLogs

if TYPE_CHECKING:
    from telegram.ext import Application


class TelegramBotNotReady(RuntimeError):
    """A usable PTB ``Application`` could not be obtained.

    Raised when ``TELEGRAM_BOT_TOKEN`` is not configured and no
    application was started by the ASGI lifespan, so governed egress has
    nothing to send with.
    """


# The lazily built application and the event loop it was built on. Kept apart
# from ``apps.ptb_application`` so a stale lazy app is never mistaken for the
# ASGI lifespan's one.
_lazy_application: "tuple[Application, asyncio.AbstractEventLoop] | None" = None


async def get_ptb_application() -> "Application":
    """Return the PTB application, lazily building one when possible.

    Resolution order:

    1. The module global in ``telegram_provider.apps``, when the ASGI
       lifespan already started the application.
    2. A lazily built application (``initialize()`` + ``start()``, no
       webhook — registering that remains the ASGI server's job) so
       Celery workers, which never run the lifespan, can still send.

    The lazy application is cached per event loop. Celery tasks reach
    governed egress through ``async_to_sync``, which runs every call on a
    fresh loop and closes it afterwards; PTB's httpx pool stays bound to
    the loop it was opened on, so reusing the app on a later loop failed
    the first send attempt with ``RuntimeError('Event loop is closed')``.
    The superseded app is dropped without ``shutdown()`` — its loop is
    already closed, so there is nothing left to await on.

    The import is function-local on purpose: it reads the CURRENT value
    of the module global, which the ASGI startup signal rebinds. An
    import-time binding would capture the initial ``None`` forever (the
    documented import-time-binding bug).

    Accepted benign race: two concurrent first-callers on one loop may
    each build an app; last-writer-wins caches it and the loser is
    garbage-collected — harmless at digest scale.
    """
    from telegram.ext import Application

    import telegram_provider.apps as apps_module

    global _lazy_application

    if apps_module.ptb_application is not None:
        return apps_module.ptb_application

    loop = asyncio.get_running_loop()
    if _lazy_application is not None and _lazy_application[1] is loop:
        return _lazy_application[0]

    if not settings.TELEGRAM_BOT_TOKEN:
        raise TelegramBotNotReady(
            "TELEGRAM_BOT_TOKEN is not configured and no PTB Application "
            "was started by the ASGI lifespan; cannot send Telegram "
            "messages."
        )

    app = Application.builder().token(settings.TELEGRAM_BOT_TOKEN).updater(None).build()
    await app.initialize()
    await app.start()
    _lazy_application = (app, loop)
    return app


class PerChatRateLimiter:
    """Thread-safe in-process sliding-window rate limiter, per chat.

    Allows at most ``max_per_window`` sends per rolling ``window_seconds``
    for each chat. :meth:`acquire` never blocks and never holds the lock
    across an await: it either records the call and returns ``0.0``, or
    returns the number of seconds to sleep before the next slot opens.
    """

    def __init__(self, max_per_window: int = 30, window_seconds: float = 1.0) -> None:
        self._max_per_window = max_per_window
        self._window_seconds = window_seconds
        self._lock = Lock()
        self._timestamps: dict[int | str, deque[float]] = {}

    def acquire(self, chat_id: int | str) -> float:
        now = time.monotonic()
        window_start = now - self._window_seconds
        with self._lock:
            timestamps = self._timestamps.setdefault(chat_id, deque())
            while timestamps and timestamps[0] <= window_start:
                timestamps.popleft()
            if len(timestamps) >= self._max_per_window:
                return max(self._window_seconds - (now - timestamps[0]), 0.0)
            timestamps.append(now)
            return 0.0


rate_limiter = PerChatRateLimiter()

MAX_RETRIES = 3
BACKOFF_BASE_SECONDS = 2.0


def _json_serializable_kwargs(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Filter kwargs down to JSON-serializable primitives for audit storage."""
    return {
        key: value
        for key, value in kwargs.items()
        if value is None or isinstance(value, str | int | float | bool)
    }


def _outbound_message_payload(message: Message) -> dict[str, Any]:
    """Shape a sent ``Message`` the way an inbound webhook payload records it.

    ``payload["message"]`` is otherwise only ever written by
    ``views.TelegramInbound`` from PTB's raw ``Update.de_json``, and
    ``handlers.submit_link`` looks its audit row up through it. Mirroring the
    same block — ``message_id`` plus ``chat.id``, the two keys every
    reply-based lookup matches on — is what lets an **outbound** notification
    be resolved by a later ``/approve`` reply with no handler change. Read the
    values off the PTB object with ``getattr`` defaults so a partial/None
    message can never raise out of the audit write.
    """
    chat = getattr(message, "chat", None)
    return {
        "message_id": getattr(message, "message_id", None),
        "chat": {"id": getattr(chat, "id", chat)},
    }


async def send_message(
    chat_id: int | str, text: str, *, return_log: bool = False, **kwargs: Any
) -> Message | tuple[Message, TelegramLogs] | None:
    """Send a Telegram message through governed egress.

    Writes one OUTBOUND ``TelegramLogs`` audit row up front, then attempts
    delivery with bounded retries (exponential backoff, honoring PTB's
    ``RetryAfter`` delay). On success the row is stamped with ``sent_at``;
    once retries are exhausted the row keeps ``sent_at=None`` as the
    dead-letter record and the admin chat receives a best-effort direct
    notification. Returns the sent ``Message``, or ``None`` on failure.

    ``return_log`` is a keyword-only opt-in for callers that need the audit
    row — a notification a human can later act on by reply. On success it
    also stamps the sent message into ``log.payload["message"]`` (see
    :func:`_outbound_message_payload`) and returns ``(message, log)``. The
    default path is unchanged: it returns the bare ``Message`` and does not
    touch the payload, so every existing caller behaves exactly as before.
    ``return_log`` is consumed here and never forwarded to PTB or written to
    the audit payload.
    """
    app = await get_ptb_application()
    log = await TelegramLogs.objects.acreate(
        direction=MessageDirection.OUTBOUND,
        payload={
            "chat_id": chat_id,
            "text": text,
            **_json_serializable_kwargs(kwargs),
        },
    )

    async def send() -> Message:
        return await app.bot.send_message(chat_id=chat_id, text=text, **kwargs)

    delivered, message = await _deliver(app, log, chat_id, send, what="send")
    if not delivered:
        return None
    log.sent_at = timezone.now()
    if return_log:
        log.payload["message"] = _outbound_message_payload(message)
    await log.asave()
    return (message, log) if return_log else message


async def edit_message(
    chat_id: int | str,
    message_id: int,
    text: str,
    *,
    attempts: int = MAX_RETRIES,
    ping_admin: bool = True,
    **kwargs: Any,
) -> bool | None:
    """Edit a message the bot sent, through the same governed egress as
    `send_message` (one OUTBOUND audit row, the same retries and dead letter). True
    when the message reads `text` ("message is not modified" included), False when
    the edit failed, None when the message is no longer there (never retried, and
    the admin chat is not told: the caller should forget it). A refused edit
    (`BadRequest`, `Forbidden`) is not retried: it would be refused again.
    `ping_admin=False`: the caller has another try coming, so a failure is only
    audited.
    """
    app = await get_ptb_application()
    log = await TelegramLogs.objects.acreate(
        direction=MessageDirection.OUTBOUND,
        payload={
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            **_json_serializable_kwargs(kwargs),
        },
    )

    gone: list[BadRequest] = []

    async def edit() -> None:
        try:
            await app.bot.edit_message_text(
                text=text, chat_id=chat_id, message_id=message_id, **kwargs
            )
        except BadRequest as exc:
            reason = exc.message.lower()
            if "message to edit not found" in reason:
                gone.append(exc)  # not a failure to retry or report
            elif "message is not modified" not in reason:
                raise

    delivered, _ = await _deliver(
        app,
        log,
        chat_id,
        edit,
        what="edit",
        attempts=attempts,
        final=(BadRequest, Forbidden),
        ping_admin=ping_admin,
    )
    if gone:
        log.last_error = f"BadRequest: {gone[0].message}"
        await log.asave()
        return None
    if delivered:
        log.sent_at = timezone.now()
        await log.asave()
    return delivered


async def _deliver(
    app: "Application",
    log: TelegramLogs,
    chat_id: int | str,
    call: Callable[[], Awaitable[Any]],
    *,
    what: str,
    attempts: int = MAX_RETRIES,
    final: tuple[type[Exception], ...] = (),
    ping_admin: bool = True,
) -> tuple[bool, Any]:
    """One governed delivery: the per-chat rate limit, then at most `attempts` tries
    with backoff (honouring `RetryAfter`; an error in `final` ends them), each failure
    saved on the audit row. After the last, the row keeps `sent_at=None` (the dead
    letter) and, unless `ping_admin` is off, the admin chat is told. On success the
    caller stamps and saves it."""
    for attempt in range(1, attempts + 1):
        try:
            rate_delay = rate_limiter.acquire(chat_id)
            if rate_delay > 0:
                await asyncio.sleep(rate_delay)
            result = await call()
        except Exception as exc:  # boundary: every provider failure is audited
            log.retry_count = attempt
            log.last_error = f"{type(exc).__name__}: {exc}"
            await log.asave()
            if attempt == attempts or isinstance(exc, final):
                break
            backoff = BACKOFF_BASE_SECONDS**attempt
            if isinstance(exc, RetryAfter):
                retry_after = exc.retry_after
                if isinstance(retry_after, timedelta):
                    retry_after = retry_after.total_seconds()
                backoff = retry_after
            await asyncio.sleep(backoff)
        else:
            log.retry_count = attempt - 1
            return True, result

    # Dead-lettered (sent_at stays None). Best-effort admin ping — a direct
    # bot call, deliberately NOT recursing into send_message.
    if ping_admin and settings.TELEGRAM_ADMIN_CHAT_ID:
        with contextlib.suppress(Exception):
            await app.bot.send_message(
                chat_id=settings.TELEGRAM_ADMIN_CHAT_ID,
                text=(
                    f"[rosak] Telegram {what} failed after {log.retry_count} attempts "
                    f"to chat {chat_id}: {log.last_error}"
                ),
            )
    return False, None


async def retry_on_error(
    source_obj: Any,
    fn_name: str,
    *args: Any,
    max_retries: int = 3,
    backoff_base: float = 2.0,
    **kwargs: Any,
) -> Any:
    """Call ``source_obj.fn_name`` with bounded retries and backoff.

    Retries at most ``max_retries`` times, sleeping ``backoff_base **
    attempt`` seconds between attempts. ``BadRequest("Message to react not
    found")`` is terminal success — the reacted message is simply gone.
    Returns ``None`` immediately when ``source_obj`` is ``None``; re-raises
    the last exception once retries are exhausted.
    """
    if source_obj is None:
        return None

    for attempt in range(1, max_retries + 1):
        try:
            return await getattr(source_obj, fn_name)(*args, **kwargs)
        except BadRequest as exc:
            if "Message to react not found" in exc.message:
                return None
            if attempt == max_retries:
                raise
        except Exception:
            if attempt == max_retries:
                raise
        await asyncio.sleep(backoff_base**attempt)
    return None


DEFAULT_SPOTTING_CUTOFF = time_of_day(3, 0)


def effective_spotting_date(
    now: datetime, cutoff: time_of_day = DEFAULT_SPOTTING_CUTOFF
) -> date:
    """Return the spotting date ``now`` belongs to under a day-cutoff.

    An instant strictly before ``cutoff`` (wall-clock, in ``now``'s own
    timezone) belongs to the previous calendar day, so with the default
    03:00 cutoff a command run at 02:59 on 24 Sep reports 23 Sep. Pass
    ``time(0, 0)`` to disable the shift and use the actual date.
    """
    if now.time().replace(tzinfo=None) < cutoff:
        return now.date() - timedelta(days=1)
    return now.date()


def get_daily_updates(
    line_id: int,
    spotting_date: date | None = None,
    include_not_in_service: bool = False,
    *,
    created_between: tuple[datetime, datetime] | None = None,
) -> str:
    spotting_date = spotting_date or date.today()
    # A window selects by submission time, [start, end), instead of spotting_date.
    spotted_in = (
        Q(created__gte=created_between[0], created__lt=created_between[1])
        if created_between
        else Q(spotting_date=spotting_date)
    )
    spotted_today_vehicle_ids = (
        Event.objects.filter(spotted_in)
        .distinct("vehicle")
        .values_list("vehicle_id", flat=True)
    )

    query_prefix = (
        VehicleLine.objects.select_related("vehicle")
        .filter(
            Q(line_id=line_id),
            ~Q(
                vehicle__status__in=[
                    VehicleStatus.MARRIED,
                    VehicleStatus.DECOMMISSIONED,
                ]
            ),
        )
        .order_by("vehicle__identification_no")
    )

    if not include_not_in_service:
        query_prefix = query_prefix.exclude(
            vehicle__status=VehicleStatus.OUT_OF_SERVICE
        )

    base_criteria = Q(vehicle__id__in=spotted_today_vehicle_ids)
    no_review_criteria = Q(vehicle__status__in=[VehicleStatus.IN_SERVICE])
    sections_criteria = {
        "Not Spotted": ~base_criteria,
        "Spotted Today": base_criteria & no_review_criteria,
        "Spotted Today, to review": base_criteria & ~no_review_criteria,
    }

    output_str_arr = [
        f"<b><u>{spotting_date.isoformat()}</u></b>",
        "",
    ]

    for title, criteria in sections_criteria.items():
        output_str_arr.append(f"<u>{title}</u>")
        results = query_prefix.filter(criteria)

        output_str_arr.append(
            ", ".join(x.vehicle.identification_no for x in results)
            if results
            else "<i>None</i>"
        )
        output_str_arr.append("")

    return "\n".join(
        [
            *output_str_arr,
            "",
            "",
            '<i>* Does not include vehicles marked "Not in service", '
            '"Decommissioned" or "Married"</i>'
            if not include_not_in_service
            else '<i>* Does not include vehicles marked "Decommissioned" or "Married"</i>',
        ]
    )
