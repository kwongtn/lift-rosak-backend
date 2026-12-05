import asyncio
import enum
import html
import json
import logging
import re
import traceback
from argparse import ArgumentError
from datetime import datetime, time, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import requests
from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.cache import cache, caches
from django.core.cache.backends.dummy import DummyCache
from django.core.files import File
from django.core.files.base import ContentFile
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.utils.timezone import now
from telegram import Update
from telegram.constants import ChatType, ReactionEmoji

from common.enums import ClearanceType, TemporaryMediaStatus, TemporaryMediaType
from common.exif import strip_gps
from common.models import TemporaryMedia, User, UserVerificationCode
from common.tasks import convert_temporary_media_to_media_task
from common.utils import should_upload_media
from incident import services
from incident.enums import SocialMediaLinkStatus
from operation.enums import VehicleStatus
from operation.models import Line, StationLine, Vehicle
from spotting.enums import (
    SpottingDataSource,
    SpottingEventType,
    SpottingVehicleStatus,
    SpottingWheelStatus,
)
from spotting.models import Event, EventSource
from telegram_provider.models import (
    TelegramLogs,
    TelegramSocialMediaLinkLog,
    TelegramSpottingEventLog,
)
from telegram_provider.parsers import (
    link_parser,
    spotting_parser,
    spotting_today_parser,
)
from telegram_provider.utils import (
    DEFAULT_SPOTTING_CUTOFF,
    effective_spotting_date,
    get_daily_updates,
    retry_on_error,
    send_message,
)

if TYPE_CHECKING:
    from telegram.ext import ContextTypes

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)
# set higher logging level for httpx to avoid all GET and POST requests being logged
logging.getLogger("httpx").setLevel(logging.WARNING)

logger = logging.getLogger(__name__)


env_url_dict = {
    "local": "localhost:4200",
    "staging": "staging-community.mlptf.org.my",
    "production": "community.mlptf.org.my",
}


async def error_handler(update: object, context: "ContextTypes.DEFAULT_TYPE") -> None:
    update: "Update"
    print(update)
    print(context.error)
    # """Log the error and send a telegram message to notify the developer."""
    # Log the error before we do anything else, so we can see it even if something breaks.
    logger.error("Exception while handling an update:", exc_info=context.error)

    # traceback.format_exception returns the usual python message about an exception, but as a
    # list of strings rather than a single string, so we have to join them together.
    tb_list = traceback.format_exception(
        None, context.error, context.error.__traceback__
    )
    tb_string = "".join(tb_list)

    # Build the message with some markup and additional information about what happened.
    # You might need to add some logic to deal with messages longer than the 4096 character limit.
    update_str = update.to_dict() if isinstance(update, Update) else str(update)
    message = (
        "An exception was raised while handling an update\n"
        f"<pre>update = {html.escape(json.dumps(update_str, indent=2, ensure_ascii=False))}"
        "</pre>\n\n"
        f"<pre>context.chat_data = {html.escape(str(context.chat_data))}</pre>\n\n"
        f"<pre>context.user_data = {html.escape(str(context.user_data))}</pre>\n\n"
        f"<pre>{html.escape(tb_string)}</pre>"
    )
    print(message)

    if settings.TELEGRAM_ADMIN_CHAT_ID:
        await send_message(
            chat_id=settings.TELEGRAM_ADMIN_CHAT_ID,
            text=message,
            parse_mode="HTML",
        )


async def help(update: Update, context) -> None:
    """Display a message with instructions on how to use this bot."""
    from telegram_provider.apps import handlers_dict

    text = "Command List: \n"
    for k, v in handlers_dict.items():
        text += f"<code>/{v.get('help_prompt', k)}</code> - {v.get('help_text', v['description'])}\n"
    await update.message.reply_html(text=text)


async def dad_joke(update: Update, context) -> None:
    response = requests.get(
        url="https://icanhazdadjoke.com/",
        headers={
            "Accept": "text/plain",
            "User-Agent": "MLPTF Community Bot (https://github.com/kwongtn/lift-rosak-backend)",
        },
    )
    await update.message.reply_text(response.text)


async def ping(update: Update, context) -> None:
    """Reacts to the sent message to prove that bot is alive and kicking."""
    try:
        await update.message.set_reaction(ReactionEmoji.THUMBS_UP)
    except Exception as e:
        print(e)


VERIFY_CODE_PATTERN = re.compile(r"[0-9]{6}")  # \d would also match other scripts
VERIFY_ATTEMPT_WINDOW_SECONDS = 15 * 60
VERIFY_ATTEMPTS_PER_TELEGRAM_ID = 5
VERIFY_ATTEMPTS_OVERALL = 60

VERIFY_WIKI_URL = "https://github.com/kwongtn/rosak_firebase/wiki/Linking-to-Telegram"
VERIFY_SYNTAX_TEXT = (
    "Please submit according to the following syntax:\n"
    "<code>/verify [6 digit code]</code> \n"
    f'The code is a 6 digit number obtainable from the side panel at the <a href="https://community.mlptf.org.my">TranSPOT</a> site, or you may visit <a href="{VERIFY_WIKI_URL}">our wiki</a> for a detailed tutorial.'
)
VERIFY_PRIVATE_ONLY_TEXT = (
    "For your safety, <code>/verify</code> only works in a private chat with me. "
    "If that code was valid, it no longer works: request a new code on the "
    '<a href="https://community.mlptf.org.my">TranSPOT</a> site and send it to me '
    "in a private chat."
)
VERIFY_TOO_MANY_TEXT = (
    "Too many verification attempts. Please wait 15 minutes, then request a new "
    "code and try again."
)


class VerifyOutcome(enum.Enum):
    LINKED = enum.auto()
    INVALID = enum.auto()
    TELEGRAM_ID_LINKED_ELSEWHERE = enum.auto()
    ACCOUNT_LINKED_ELSEWHERE = enum.auto()


def _count_verify_attempt(key: str) -> int:
    """Count one attempt in a window that starts at the window's first attempt."""
    cache.add(key, 0, timeout=VERIFY_ATTEMPT_WINDOW_SECONDS)
    # The sync incr is atomic and keeps the expiry; BaseCache.aincr is a get then
    # a set, which loses concurrent counts and resets the window.
    count = cache.incr(key)
    if count == 1:
        # Redis incr is EXISTS then INCR: a key that expired in between comes back
        # with no expiry, and would then count for ever.
        cache.touch(key, VERIFY_ATTEMPT_WINDOW_SECONDS)
    return count


async def _verify_attempt_allowed(telegram_id: int) -> bool:
    """Count one /verify attempt, per Telegram ID and then overall.

    False when either limit is passed, or when the cache fails (fail closed). An
    ID over its own limit stops before the overall count, so one ID cannot use
    up everyone's attempts.
    """
    if isinstance(caches["default"], DummyCache):
        # Local DEBUG runs swap the cache for DummyCache, which stores nothing and
        # whose incr raises ValueError: there is nothing to count with.
        return True
    try:
        per_id = await sync_to_async(_count_verify_attempt)(
            f"telegram-verify-attempts:{telegram_id}"
        )
        if per_id > VERIFY_ATTEMPTS_PER_TELEGRAM_ID:
            return False
        overall = await sync_to_async(_count_verify_attempt)(
            "telegram-verify-attempts:all"
        )
    except Exception:
        logger.exception("Could not count a /verify attempt, so it was refused.")
        return False
    if overall == VERIFY_ATTEMPTS_OVERALL + 1:  # once per window
        logger.error(
            f"The overall /verify limit ({VERIFY_ATTEMPTS_OVERALL} attempts in "
            f"{VERIFY_ATTEMPT_WINDOW_SECONDS // 60} minutes) was reached: nobody "
            "can link a Telegram account until the window ends."
        )
    return overall <= VERIFY_ATTEMPTS_OVERALL


def _link_telegram_account(
    code: int, telegram_id: str
) -> tuple[VerifyOutcome, User | None]:
    cutoff = now() - timedelta(minutes=settings.VERIFICATION_CODE_EXPIRE_MINUTES)
    code_obj = UserVerificationCode.objects.filter(
        code=code, created__gt=cutoff
    ).first()
    if code_obj is None:
        return VerifyOutcome.INVALID, None

    with transaction.atomic():
        # The account first, as UserVerificationCode.issue_for_user does, so the
        # two paths take their locks in one order and cannot deadlock.
        user = User.objects.select_for_update().get(id=code_obj.user_id)
        # Claim the code: only the caller whose delete removes it goes on, so two
        # Telegram IDs never both use one code. It is used up whatever follows.
        claimed, _ = UserVerificationCode.objects.filter(id=code_obj.id).delete()
        if not claimed:
            return VerifyOutcome.INVALID, None
        if User.objects.filter(telegram_id=telegram_id).exclude(id=user.id).exists():
            return VerifyOutcome.TELEGRAM_ID_LINKED_ELSEWHERE, user
        if user.telegram_id and user.telegram_id != telegram_id:
            return VerifyOutcome.ACCOUNT_LINKED_ELSEWHERE, user
        user.telegram_id = telegram_id
        try:
            with transaction.atomic():
                user.save(update_fields=["telegram_id"])
        except IntegrityError:
            # Another account took this Telegram ID after the check above.
            return VerifyOutcome.TELEGRAM_ID_LINKED_ELSEWHERE, user
    return VerifyOutcome.LINKED, user


def _verify_reply(outcome: VerifyOutcome, user: User | None) -> str:
    if outcome is VerifyOutcome.LINKED and user is not None:
        return f"🎉 Success! Account linked to <code>{html.escape(user.display_name)}</code>. Happy spotting!"
    if outcome is VerifyOutcome.TELEGRAM_ID_LINKED_ELSEWHERE:
        return (
            "This Telegram account is already linked to a different TranSPOT "
            "account. Send <code>/unlink</code> here first, then request a new "
            "code and try again."
        )
    if outcome is VerifyOutcome.ACCOUNT_LINKED_ELSEWHERE:
        return (
            "That TranSPOT account is already linked to another Telegram account. "
            "Send <code>/unlink</code> to me from that other Telegram account "
            "first, then request a new code and try again. If you no longer have "
            f'it, see <a href="{VERIFY_WIKI_URL}">our wiki</a> to ask an admin.'
        )
    return (
        "Verification code is invalid or has expired (a code lasts "
        f"{settings.VERIFICATION_CODE_EXPIRE_MINUTES} minutes). Please request a "
        "new code and try again."
    )


async def verify(update: Update, context) -> None:
    message = update.message
    # Command handlers also fire on edited messages, which have no `message`.
    if message is None or message.from_user is None:
        return
    sender = message.from_user

    parts = (message.text or "").split()
    code = parts[1] if len(parts) == 2 else ""
    well_formed = VERIFY_CODE_PATTERN.fullmatch(code) is not None

    if message.chat.type != ChatType.PRIVATE:
        if well_formed:
            # Everyone in the chat has seen this code: burn it, even over the
            # limit. The attempt still counts against both limits.
            await UserVerificationCode.objects.filter(code=int(code)).adelete()
            await _verify_attempt_allowed(sender.id)
        # One reply for every case, so a group learns nothing about which codes exist.
        await message.reply_html(text=VERIFY_PRIVATE_ONLY_TEXT)
        return

    if not well_formed:
        await message.reply_html(text=VERIFY_SYNTAX_TEXT)
        return

    # Counted before the code is checked.
    if not await _verify_attempt_allowed(sender.id):
        await message.reply_html(text=VERIFY_TOO_MANY_TEXT)
        return

    outcome, user = await sync_to_async(_link_telegram_account)(
        int(code), str(sender.id)
    )
    # Only now: the link is saved and the code deleted.
    await message.reply_html(text=_verify_reply(outcome, user))


async def unlink(update: Update, context) -> None:
    message = update.message
    if message is None or message.from_user is None:
        return

    if message.chat.type != ChatType.PRIVATE:
        await message.reply_html(
            text="Please send <code>/unlink</code> to me in a private chat."
        )
        return

    unlinked = await User.objects.filter(telegram_id=str(message.from_user.id)).aupdate(
        telegram_id=None, modified=now()
    )
    if unlinked:
        await message.reply_html(
            text=(
                "Done: this Telegram account is no longer linked to a TranSPOT "
                "account. Send <code>/verify [code]</code> to link it again."
            )
        )
    else:
        await message.reply_html(
            text="This Telegram account is not linked to any TranSPOT account."
        )


async def help_spotting(update: Update, context) -> None:
    parser = spotting_parser()

    await update.message.reply_html(
        text=parser.format_help()
        + "\nPhotos and videos: send them as a <b>reply</b> to your own "
        "<code>/spot</code> message in this chat, within "
        f"{settings.TELEGRAM_CLEANUP_DAYS} days. Media sent any other way is "
        "ignored.",
    )


async def delete(update: Update, context) -> None:
    # Check if user has verified account
    user = await User.objects.filter(telegram_id=update.message.from_user.id).afirst()

    # If no, send error and ask user to verify before proceeding
    if user is None:
        await update.message.reply_html(
            text=f'Please use the <code>/verify [code]</code> command to verify your telegram account before proceeding. You may obtain the code from the <a href="{env_url_dict.get(settings.ENVIRONMENT)}">TranSPOT</a> site, or visit <a href="https://github.com/kwongtn/rosak_firebase/wiki/Linking-to-Telegram">our wiki</a> for a detailed tutorial.'
        )
        return

    # Check if is a reply for another message
    source_message = update.message.reply_to_message
    if source_message is None:
        await update.message.reply_html(
            text="Please reply to the spotting entry you want to delete."
        )
        return

    event_log = (
        await TelegramSpottingEventLog.objects.filter(
            telegram_log__payload__message__message_id=source_message.message_id,
            telegram_log__payload__message__chat__id=source_message.chat.id,
            # SET_NULL once the spotting is deleted.
            spotting_event__isnull=False,
        )
        .select_related("spotting_event")
        .afirst()
    )
    if event_log is None:
        await update.message.reply_html(
            text="No spotting entry found for this message."
        )
        return

    event: "Event" = event_log.spotting_event
    try:
        await event.auser_deletion(user_id=user.id)
        await retry_on_error(update.message, "set_reaction", ReactionEmoji.THUMBS_UP)
    except Exception as e:
        await update.message.reply_html(
            text=f"Failed to delete spotting entry for {event.id}: {str(e)}"
        )
        return


def normalize_vehicle_number(vehicle_number: str) -> str:
    """Remove spaces from a vehicle number when spaces are its only special characters."""
    if all(character.isalnum() or character.isspace() for character in vehicle_number):
        return vehicle_number.replace(" ", "")
    return vehicle_number


def vehicle_number_match_key(vehicle_number: str) -> str:
    """Return the case-insensitive key used to match a vehicle number.

    Matching is exact on the characters before the first space after
    normalisation, so ``EMU 03`` matches ``EMU03`` while ``03`` matches
    ``03 (40 renum)``.
    """
    key = normalize_vehicle_number(vehicle_number).split(" ", 1)[0]
    return key.casefold()


async def spot(update: Update, context) -> None:
    # Check if user has verified account
    user = await User.objects.filter(telegram_id=update.message.from_user.id).afirst()

    # If no, send error and ask user to verify before proceeding
    if user is None:
        await update.message.reply_html(
            text=f'Please use the <code>/verify [code]</code> command to verify your telegram account before proceeding. You may obtain the code from the <a href="{env_url_dict.get(settings.ENVIRONMENT)}">TranSPOT</a> site, or visit <a href="https://github.com/kwongtn/rosak_firebase/wiki/Linking-to-Telegram">our wiki</a> for a detailed tutorial.'
        )
        return

    # Else, parse syntax
    parser = spotting_parser()
    args = None
    try:
        args = parser.parse_args(update.message.text.split(" ")[1:])
        # await update.message.reply_text(text=str(args))
    except ArgumentError as e:
        await update.message.reply_text(
            text=str(e),
        )
        await retry_on_error(update.message, "set_reaction", ReactionEmoji.THUMBS_DOWN)
        raise e

    try:
        # If syntax is correct, create entry accordingly, then react thumbs up

        # Search for line
        lines = Line.objects.filter(telegram_channel_id=update.effective_chat.id)

        if not await lines.aexists():
            error_text = "No line assigned for this channel."
            await update.message.reply_html(text=error_text)
            raise Exception(error_text)

        # Search for vehicle among every vehicle assigned to the channel's
        # lines. Identification numbers such as "EMU 03" or "03 (40 renum)"
        # cannot be compared with a plain __istartswith lookup, so candidates
        # are filtered in Python on their exact match key instead.
        vehicle_key = vehicle_number_match_key(args.vehicle_number)
        vehicle: Vehicle | None = None
        async for candidate in Vehicle.objects.filter(lines__in=lines).exclude(
            status__in=[
                VehicleStatus.MARRIED,
                VehicleStatus.DECOMMISSIONED,
            ]
        ):
            if vehicle_number_match_key(candidate.identification_no) == vehicle_key:
                vehicle = candidate
                break

        if vehicle is None:
            error_text = (
                f"No vehicle found with the number <code>{args.vehicle_number}</code>"
            )
            await update.message.reply_html(text=error_text)
            raise Exception(error_text)

        wheel_status_map = {
            1: SpottingWheelStatus.FRESH,
            2: SpottingWheelStatus.NEAR_PERFECT,
            3: SpottingWheelStatus.FLAT,
            4: SpottingWheelStatus.WORN_OUT,
            5: SpottingWheelStatus.WORRYING,
        }
        status_map = {
            1: SpottingVehicleStatus.IN_SERVICE,
            2: SpottingVehicleStatus.NOT_IN_SERVICE,
            3: SpottingVehicleStatus.DECOMMISSIONED,
            4: SpottingVehicleStatus.TESTING,
        }

        notes = args.notes or ""
        if isinstance(notes, list):
            notes = " ".join(notes)

        event_source = await EventSource.objects.filter(
            name=SpottingDataSource.TELEGRAM
        ).afirst()
        event = Event(
            spotting_date=update.message.date.astimezone(ZoneInfo("UTC"))
            .astimezone(ZoneInfo(settings.TIME_ZONE))
            .date(),
            reporter_id=user.id,
            vehicle_id=vehicle.id,
            is_anonymous=args.anon,
            run_number=args.run_number,
            notes=notes,
            status=status_map[args.status],
            type=SpottingEventType.JUST_SPOTTING,
            data_source_id=event_source.id,
        )

        if args.wheel_status:
            event.wheel_status = wheel_status_map[args.wheel_status]

        # TODO: Location to determine spotting type

        telegram_log, _ = await asyncio.gather(
            TelegramLogs.objects.filter(
                payload__message__message_id=update.message.message_id,
                # Message ids are per chat.
                payload__message__chat__id=update.effective_chat.id,
            )
            .order_by("-id")
            .afirst(),
            event.asave(),
        )

        await TelegramSpottingEventLog.objects.acreate(
            spotting_event_id=event.id,
            telegram_log_id=telegram_log.id,
        )

        if update.message is None:
            # Flag message as error and do sentry bug record
            print(f"Message is None: {update.to_json()}")
            return

        await retry_on_error(update.message, "set_reaction", ReactionEmoji.THUMBS_UP)

    except Exception as e:
        print(e)
        print(e.__class__)
        if update.message is None:
            # Flag message as error and do sentry bug record
            print(f"Message is None: {update.to_json()}")
            return

        await retry_on_error(update.message, "set_reaction", ReactionEmoji.THUMBS_DOWN)
        raise e


async def submit_link(update: Update, context) -> None:
    # Check if user has verified account
    user = await User.objects.filter(telegram_id=update.message.from_user.id).afirst()

    # If no, send error and ask user to verify before proceeding
    if user is None:
        await update.message.reply_html(
            text=f'Please use the <code>/verify [code]</code> command to verify your telegram account before proceeding. You may obtain the code from the <a href="{env_url_dict.get(settings.ENVIRONMENT)}">TranSPOT</a> site, or visit <a href="https://github.com/kwongtn/rosak_firebase/wiki/Linking-to-Telegram">our wiki</a> for a detailed tutorial.'
        )
        return

    # Else, parse syntax
    parser = link_parser()
    args = None
    try:
        args = parser.parse_args(update.message.text.split(" ")[1:])
    except ArgumentError as e:
        await update.message.reply_text(
            text=str(e),
        )
        await retry_on_error(update.message, "set_reaction", ReactionEmoji.THUMBS_DOWN)
        raise e

    try:
        # Search for line
        lines = Line.objects.filter(telegram_channel_id=update.effective_chat.id)

        if not await lines.aexists():
            error_text = "No line assigned for this channel."
            await update.message.reply_html(text=error_text)
            raise Exception(error_text)

        line = await lines.afirst()

        # Resolve optional vehicle within the line
        vehicle_id = None
        if args.vehicle:
            vehicle = await Vehicle.objects.filter(
                Q(identification_no__istartswith=args.vehicle)
                & Q(lines__in=lines)
                & ~Q(
                    status__in=[
                        VehicleStatus.MARRIED,
                        VehicleStatus.DECOMMISSIONED,
                    ]
                )
            ).afirst()

            if vehicle is None:
                error_text = (
                    f"No vehicle found with the number <code>{args.vehicle}</code>"
                )
                await update.message.reply_html(text=error_text)
                raise Exception(error_text)

            vehicle_id = vehicle.id

        # Resolve optional station within the line
        station_id = None
        if args.station:
            station_line = None
            for lookup in (
                Q(internal_representation__iexact=args.station),
                Q(station__display_name__iexact=args.station),
                Q(display_name__iexact=args.station),
            ):
                station_line = (
                    await StationLine.objects.filter(line__in=lines)
                    .filter(lookup)
                    .select_related("station")
                    .afirst()
                )
                if station_line is not None:
                    break

            if station_line is None:
                error_text = (
                    f"No station found with the name <code>{args.station}</code>"
                )
                await update.message.reply_html(text=error_text)
                raise Exception(error_text)

            station_id = station_line.station_id

        write = services.SocialMediaLinkWrite(
            url=args.url,
            title=args.title or "",
            incident_id=args.incident_id,
            line_ids=(line.id,),
            vehicle_ids=(vehicle_id,) if vehicle_id is not None else (),
            station_ids=(station_id,) if station_id is not None else (),
        )

        from rosak.permissions import has_admin_claim

        is_admin = await has_admin_claim(user)
        telegram_log, link = await asyncio.gather(
            TelegramLogs.objects.filter(
                payload__message__message_id=update.message.message_id,
                # Message ids are per chat.
                payload__message__chat__id=update.effective_chat.id,
            )
            .order_by("-id")
            .afirst(),
            services.submit_social_media_link(
                user=user, is_admin=is_admin, write=write
            ),
        )

        await TelegramSocialMediaLinkLog.objects.acreate(
            social_media_link_id=link.id,
            telegram_log_id=telegram_log.id,
        )

        if update.message is None:
            # Flag message as error and do sentry bug record
            print(f"Message is None: {update.to_json()}")
            return

        await retry_on_error(update.message, "set_reaction", ReactionEmoji.THUMBS_UP)

    except services.IncidentServiceError as e:
        await update.message.reply_html(text=f"Failed to submit link: {str(e)}")
        await retry_on_error(update.message, "set_reaction", ReactionEmoji.THUMBS_DOWN)
        return
    except Exception as e:
        print(e)
        print(e.__class__)
        if update.message is None:
            # Flag message as error and do sentry bug record
            print(f"Message is None: {update.to_json()}")
            return

        await retry_on_error(update.message, "set_reaction", ReactionEmoji.THUMBS_DOWN)
        raise e


async def delete_link(update: Update, context) -> None:
    # Check if user has verified account
    user = await User.objects.filter(telegram_id=update.message.from_user.id).afirst()

    # If no, send error and ask user to verify before proceeding
    if user is None:
        await update.message.reply_html(
            text=f'Please use the <code>/verify [code]</code> command to verify your telegram account before proceeding. You may obtain the code from the <a href="{env_url_dict.get(settings.ENVIRONMENT)}">TranSPOT</a> site, or visit <a href="https://github.com/kwongtn/rosak_firebase/wiki/Linking-to-Telegram">our wiki</a> for a detailed tutorial.'
        )
        return

    # Check if is a reply for another message
    source_message = update.message.reply_to_message
    if source_message is None:
        await update.message.reply_html(
            text="Please reply to the link entry you want to delete."
        )
        return

    link_log = (
        await TelegramSocialMediaLinkLog.objects.filter(
            telegram_log__payload__message__message_id=source_message.message_id,
            telegram_log__payload__message__chat__id=source_message.chat.id,
        )
        .select_related("social_media_link")
        .afirst()
    )
    if link_log is None:
        await update.message.reply_html(text="No link entry found for this message.")
        return

    link = link_log.social_media_link
    try:
        await services.delete_social_media_link(user=user, link_id=link.id)
        await retry_on_error(update.message, "set_reaction", ReactionEmoji.THUMBS_UP)
    except services.IncidentServiceError as e:
        await update.message.reply_html(text=f"Failed to delete link: {str(e)}")
        await retry_on_error(update.message, "set_reaction", ReactionEmoji.THUMBS_DOWN)
        return
    except Exception as e:
        await update.message.reply_html(
            text=f"Failed to delete link {link.id}: {str(e)}"
        )
        await retry_on_error(update.message, "set_reaction", ReactionEmoji.THUMBS_DOWN)
        return


async def spotting_today(update: Update, context) -> None:
    if update.message is None:
        return

    line = await Line.objects.filter(
        telegram_channel_id=update.effective_chat.id
    ).afirst()

    if line is None:
        await update.message.reply_html(text="No line assigned for this channel.")
        return

    spotting_date = None
    include_not_in_service = False
    args = (
        context.args
        if context and hasattr(context, "args") and context.args is not None
        else None
    )
    if args is None and update.message.text:
        parts = update.message.text.strip().split()
        args = parts[1:]

    try:
        parsed = spotting_today_parser().parse_args(args or [])
        include_not_in_service = parsed.include_not_in_service
        if parsed.date:
            spotting_date = datetime.strptime(parsed.date, "%Y-%m-%d").date()
        else:
            if parsed.use_actual_date:
                cutoff = time(0, 0)
            elif parsed.cutoff is not None:
                cutoff = parsed.cutoff
            else:
                cutoff = DEFAULT_SPOTTING_CUTOFF
            spotting_date = effective_spotting_date(
                datetime.now(ZoneInfo(settings.TIME_ZONE)), cutoff
            )
    except ArgumentError as e:
        await update.message.reply_html(text=str(e))
        return
    except ValueError:
        await update.message.reply_html(
            text="Invalid date format. Please use yyyy-mm-dd format (e.g., 2026-08-17)"
        )
        return

    @sync_to_async
    def aget_daily_updates(*args, **kwargs):
        return get_daily_updates(*args, **kwargs)

    await update.message.reply_html(
        text=await aget_daily_updates(
            line_id=line.id,
            spotting_date=spotting_date,
            include_not_in_service=include_not_in_service,
        ),
    )


async def favourite_vehicle(update: Update, context) -> None:
    # Check if user has verified account
    user = await User.objects.filter(telegram_id=update.message.from_user.id).afirst()

    # If no, send error and ask user to verify before proceeding
    if user is None:
        await update.message.reply_html(
            text=f'Please use the <code>/verify [code]</code> command to verify your telegram account before proceeding. You may obtain the code from the <a href="{env_url_dict.get(settings.ENVIRONMENT)}">TranSPOT</a> site, or visit <a href="https://github.com/kwongtn/rosak_firebase/wiki/Linking-to-Telegram">our wiki</a> for a detailed tutorial.'
        )
        return

    line = await Line.objects.filter(
        telegram_channel_id=update.effective_chat.id
    ).afirst()

    vehicles = Vehicle.objects.filter(lines__in=[line])
    stat_dict = await (
        Event.objects.filter(vehicle__in=vehicles, reporter_id=user.id)
        .values("vehicle")
        .annotate(count=Count("id"))
        .order_by("-count")
        .afirst()
    )

    if stat_dict is None:
        await update.message.reply_html(
            text="No favourite vehicle found for this line."
        )
        return

    vehicle = await Vehicle.objects.filter(id=stat_dict["vehicle"]).afirst()
    last_spotting_event = (
        await Event.objects.filter(
            vehicle_id=vehicle.id,
            reporter_id=user.id,
        )
        .order_by("-spotting_date")
        .afirst()
    )

    output_html = (
        "Your favourite vehicle for this line is "
        f"<code>{vehicle.identification_no}</code> with "
        f"<b>{stat_dict['count']}</b> spottings. You saw it last on "
        f"<i>{last_spotting_event.spotting_date}</i>."
    )

    await update.message.reply_html(text=output_html)


def _media_extension(file_name: str | None, mime_type: str | None) -> str:
    if file_name and "." in file_name:
        return file_name.rsplit(".", 1)[-1].lower()
    return {
        "image/jpeg": "jpg",
        "image/png": "png",
        "image/gif": "gif",
        "video/mp4": "mp4",
        "video/quicktime": "mov",
    }.get(mime_type, "bin")


# Extensions that mark a document as an image when its mime type does not
# (older Android clients send application/octet-stream for HEIC and AVIF).
_IMAGE_EXTENSIONS = {
    "jpg",
    "jpeg",
    "png",
    "gif",
    "webp",
    "bmp",
    "tif",
    "tiff",
    "heic",
    "heif",
    "avif",
}


async def _download_without_gps(message, context, file_id, file_size) -> bytes | None:
    """The attachment's bytes with their EXIF GPS removed.

    None, after replying to the user, for a file over 20 MB.
    """
    if file_size and file_size > 20 * 1024 * 1024:
        await message.reply_html(text="File is too large (max 20 MB).")
        return None

    tg_file = await context.bot.get_file(file_id)
    downloaded = bytes(await tg_file.download_as_bytearray())
    # Telegram strips EXIF from photos, but not from images sent as a file.
    # strip_gps cleans JPEG only, so HEIC and other formats are staged as sent.
    return strip_gps(downloaded)


async def media(update: Update, context) -> None:
    """Stage a photo or video sent as a reply to the sender's own `/spot`.

    A line chat carries everyone's media; only a reply to your own `/spot` in this
    chat says which spotting it documents. Anything else is ignored without a
    query, a reply or a reaction.
    """
    message = update.message
    if message is None:
        return

    source = message.reply_to_message
    if message.from_user is None or source is None:
        return

    # Message ids are per chat. The log row is purged with its Telegram log after
    # TELEGRAM_CLEANUP_DAYS, so an older /spot no longer takes replies.
    spot_log = (
        await TelegramSpottingEventLog.objects.filter(
            telegram_log__payload__message__message_id=source.message_id,
            telegram_log__payload__message__chat__id=message.chat.id,
            spotting_event__isnull=False,
            spotting_event__reporter__telegram_id=str(message.from_user.id),
        )
        .select_related("spotting_event__reporter")
        .afirst()
    )
    if spot_log is None:
        return
    event = spot_log.spotting_event
    user = event.reporter

    width = None
    height = None
    duration = None
    file_name = None
    file_size = None

    if message.photo:
        largest = message.photo[-1]
        kind = "image"
        mime_type = "image/jpeg"
        file_id = largest.file_id
        width = largest.width
        height = largest.height
        file_size = largest.file_size
    elif message.video:
        kind = "video"
        file_id = message.video.file_id
        width = message.video.width
        height = message.video.height
        duration = message.video.duration
        file_name = message.video.file_name
        mime_type = message.video.mime_type
        file_size = message.video.file_size
    elif message.animation:
        kind = "video"
        mime_type = "video/mp4"
        file_id = message.animation.file_id
        width = message.animation.width
        height = message.animation.height
        duration = message.animation.duration
        file_name = message.animation.file_name
        file_size = message.animation.file_size
    elif message.document:
        document = message.document
        mime = document.mime_type or ""
        if mime.startswith("video/"):
            kind = "video"
        elif (
            mime.startswith("image/")
            or _media_extension(document.file_name, None) in _IMAGE_EXTENSIONS
        ):
            kind = "image"
        else:
            await message.reply_html(text="Unsupported attachment type.")
            return
        file_id = document.file_id
        file_name = document.file_name
        mime_type = document.mime_type
        file_size = document.file_size
    else:
        return

    uploads_disabled = not await sync_to_async(should_upload_media)()

    if not await Line.objects.filter(
        telegram_channel_id=update.effective_chat.id
    ).aexists():
        await message.reply_html(text="No line assigned for this channel.")
        return

    content = await _download_without_gps(message, context, file_id, file_size)
    if content is None:
        return

    ext = _media_extension(file_name, mime_type)
    file_obj = File(ContentFile(content), name=f"telegram_{file_id}.{ext}")

    @sync_to_async
    def _is_trusted(u):
        return u.clearances.filter(name=ClearanceType.TRUSTED_MEDIA_UPLOADER).exists()

    trusted = await _is_trusted(user)

    if trusted:
        status = TemporaryMediaStatus.TRUSTED_CLEARED
    elif kind == "video":
        status = TemporaryMediaStatus.AWAITING_REVIEW
    else:
        status = TemporaryMediaStatus.PENDING

    metadata = {
        "spotting_event_id": event.id,
        "telegram_message_id": message.message_id,
        "telegram_chat_id": message.chat.id,
        "caption": message.caption or "",
        "file_name": file_name,
        "mime_type": mime_type,
        "width": width,
        "height": height,
        "duration": duration,  # None for images
        "source": "telegram",
        "uploads_disabled": uploads_disabled,
    }

    # The post_save signal drives conversion for trusted / untrusted-image;
    # AWAITING_REVIEW is held until an admin approves it. The conversion task
    # re-checks should_upload_media() itself, so a disabled flag leaves the
    # entry queued instead of publishing it.
    temp_media = await TemporaryMedia.objects.acreate(
        uploader_id=user.id,
        file=file_obj,
        upload_type=TemporaryMediaType.SPOTTING_EVENT,
        metadata=metadata,
        status=status,
    )

    if status == TemporaryMediaStatus.AWAITING_REVIEW:
        sent = await retry_on_error(
            message,
            "reply_html",
            text="Video received. Awaiting admin review before displaying in site.",
        )
        if sent is not None:
            temp_media.metadata["review_message_id"] = sent.message_id
            await temp_media.asave(update_fields=["metadata"])
    elif uploads_disabled:
        await retry_on_error(
            message,
            "reply_html",
            text=(
                "Media received, but uploads are paused. It is kept, and is "
                "reviewed when uploads resume before it can appear on the site."
            ),
        )
    else:
        await retry_on_error(message, "set_reaction", ReactionEmoji.THUMBS_UP)


async def approve(update: Update, context) -> None:
    message = update.message
    if message is None:
        return

    # Check if user has verified account
    user = await User.objects.filter(telegram_id=message.from_user.id).afirst()

    # If no, send error and ask user to verify before proceeding
    if user is None:
        await message.reply_html(
            text=f'Please use the <code>/verify [code]</code> command to verify your telegram account before proceeding. You may obtain the code from the <a href="{env_url_dict.get(settings.ENVIRONMENT)}">TranSPOT</a> site, or visit <a href="https://github.com/kwongtn/rosak_firebase/wiki/Linking-to-Telegram">our wiki</a> for a detailed tutorial.'
        )
        return

    from rosak.permissions import has_admin_claim

    if not await has_admin_claim(user):
        await message.reply_html(text="You are not authorised to approve media.")
        return

    source = message.reply_to_message
    if source is None:
        await message.reply_html(
            text="Please reply to a media message awaiting review."
        )
        return

    temp_media = await TemporaryMedia.objects.filter(
        Q(metadata__telegram_message_id=source.message_id)
        | Q(metadata__review_message_id=source.message_id),
        metadata__telegram_chat_id=source.chat.id,
        status=TemporaryMediaStatus.AWAITING_REVIEW,
    ).afirst()

    if temp_media is None:
        link_log = (
            await TelegramSocialMediaLinkLog.objects.filter(
                telegram_log__payload__message__message_id=source.message_id,
                telegram_log__payload__message__chat__id=source.chat.id,
            )
            .select_related("social_media_link")
            .afirst()
        )
        if link_log is not None:
            link = link_log.social_media_link
            if link.status != SocialMediaLinkStatus.PENDING_APPROVAL:
                await message.reply_html(text="Link is not awaiting approval.")
                return
            link.status = SocialMediaLinkStatus.LIVE
            await link.asave(update_fields=["status"])
            await message.reply_html(text="Approved. Link is now live.")
            return

        await message.reply_html(
            text="No media awaiting review found for this message."
        )
        return

    temp_media.status = TemporaryMediaStatus.OVERRIDE_CLEARED
    await temp_media.asave(update_fields=["status"])
    convert_temporary_media_to_media_task.apply_async(
        kwargs={"temporary_media_id": temp_media.id}
    )
    await message.reply_html(text="Approved. Media will be published.")
