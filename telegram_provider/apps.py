import asyncio
import logging
import re
from typing import TYPE_CHECKING, Protocol

import httpx
from django.apps import AppConfig
from django.conf import settings
from telegram import Update
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    filters,
)

if TYPE_CHECKING:
    from telegram import Bot

ptb_application = None
logger = logging.getLogger(__name__)

# What Telegram accepts as setWebhook's secret_token.
WEBHOOK_SECRET_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,256}")
# Seconds to wait before each retry of set_webhook at start (three attempts in all).
WEBHOOK_RETRY_DELAYS = (1, 2)

# httpx logs each request URL at INFO, and a Bot API URL holds the bot token. Muted
# here because every process (web, Celery worker, beat) imports this module.
logging.getLogger("httpx").setLevel(logging.WARNING)

# Help function prioritizes help_prompt. If that does not exist, the key will be used.
# Help description prioritizes help_text. If that does not exist, description will be used.
handlers_dict = {
    "ping": {
        "description": "Checks if the bot is still alive and kicking",
    },
    "help": {
        "description": "Displays detailed help text",
    },
    "dadjoke": {
        "description": "Who doesn't love those?",
    },
    "verify": {
        "help_prompt": "verify [code]",
        "description": "Enter the verification code to link your telegram account with your Google Account.",
        "help_text": (
            "Link your telegram account with your Google Account. Send the code to "
            "me in a private chat; it lasts 5 minutes."
        ),
    },
    "unlink": {
        "description": "Unlink your telegram account from your Google Account (private chat only)",
    },
    "help_spotting": {
        "description": "Syntax for Spotting",
    },
    "fav": {
        "description": "Responds favourite vehicle for line",
    },
    "s": {
        "description": "Shorthand for /spot you lazy piece of shite",
    },
    "spot": {
        "description": "Enter spotting data",
    },
    "delete": {
        "description": "Delete spotting entry",
    },
    "spotting_today": {
        "description": "Displays spotting stats for today",
        "help_text": (
            "Displays spotting stats for today (default cutoff 3am; "
            "use --use-actual-date or --cutoff=HHMM to change it)"
        ),
    },
    "link": {
        "description": "Submit a social media link to an incident on this line",
    },
    "deletelink": {
        "description": "Delete a link you submitted (reply to it)",
    },
    "approve": {
        "description": "Approve media awaiting admin review (reply to the media message)"
    },
}


class HTTPXAppConfig(Protocol):
    httpx_client: httpx.AsyncClient


async def register_webhook(bot: "Bot") -> None:
    """Point Telegram at this deployment, with the secret token when one is set.

    With a secret, a Telegram error never stops startup: two pods can start at
    once (a rollout). ``views.has_valid_secret`` enforces the token.
    """
    webhook_url = f"{settings.TELEGRAM_TLD}/telegram_provider/"
    secret = settings.TELEGRAM_WEBHOOK_SECRET

    if not secret:
        # shortcut: with no secret the webhook accepts unsigned requests, so anyone
        # who can reach it can forge updates; refuse when unset once production
        # has the secret.
        logger.warning(
            "TELEGRAM_WEBHOOK_SECRET is not set: the Telegram webhook accepts "
            "requests from anyone. Set it so forged updates are refused."
        )
        webhook_info = await bot.get_webhook_info()
        if webhook_url != webhook_info.url:
            logger.info(
                f"Webhook URL does not match. Changing from {webhook_info.url} to {webhook_url}."
            )
            await bot.set_webhook(
                url=webhook_url,
                allowed_updates=Update.ALL_TYPES,
            )
        return

    if not WEBHOOK_SECRET_PATTERN.fullmatch(secret):
        # Keep enforcing it: refusing every update is the safe side.
        logger.error(
            "TELEGRAM_WEBHOOK_SECRET must be 1 to 256 characters from A-Z, a-z, "
            "0-9, _ and - (check for a trailing newline). Telegram will refuse it, "
            "so the webhook answers 403 to every update until it is fixed."
        )

    # Every start, even when the URL is unchanged: Telegram cannot tell us which
    # secret it holds. No exc_info: Sentry would get the frame locals.
    for delay in (*WEBHOOK_RETRY_DELAYS, None):
        try:
            await bot.set_webhook(
                url=webhook_url,
                allowed_updates=Update.ALL_TYPES,
                secret_token=secret,
            )
            return
        except TelegramError as exc:
            if delay is None:
                logger.error(
                    "Could not set the Telegram webhook with its secret token "
                    f"({type(exc).__name__}: {exc}). If Telegram holds another "
                    "secret, every update gets 403 until a restart sets it."
                )
                return
            logger.warning(
                f"Setting the Telegram webhook failed ({type(exc).__name__}: {exc}); "
                f"retrying in {delay} s."
            )
            await asyncio.sleep(delay)


class ASGILifespanSignalHandler:
    app_config: HTTPXAppConfig

    def __init__(self, app_config: HTTPXAppConfig):
        self.app_config = app_config

    async def startup(self, **_):
        global ptb_application
        ptb_application = (
            Application.builder()
            .token(settings.TELEGRAM_BOT_TOKEN)
            .updater(None)
            .build()
        )
        await ptb_application.initialize()
        await ptb_application.start()

        await register_webhook(ptb_application.bot)

        self.app_config.httpx_client = httpx.AsyncClient(
            timeout=settings.TELEGRAM_HTTPX_TIMEOUT,
        )

        from telegram_provider import asset_handlers
        from telegram_provider.handlers import (
            approve,
            dad_joke,
            delete,
            delete_link,
            error_handler,
            favourite_vehicle,
            help,
            help_spotting,
            media,
            ping,
            spot,
            spotting_today,
            submit_link,
            unlink,
            verify,
        )

        handlers_mapping = {
            "ping": ping,
            "help": help,
            "dadjoke": dad_joke,
            "verify": verify,
            "unlink": unlink,
            "help_spotting": help_spotting,
            "fav": favourite_vehicle,
            "s": spot,
            "spot": spot,
            "spotting_today": spotting_today,
            "delete": delete,
            "link": submit_link,
            "deletelink": delete_link,
            "approve": approve,
        }

        for k, v in handlers_mapping.items():
            handlers_dict[k]["handler"] = v

        has_changes = False
        existing_commands = set()
        for bot_command in await ptb_application.bot.get_my_commands():
            command = bot_command.command
            existing_commands.add(command)
            if (
                command not in handlers_dict.keys()
                or handlers_dict[command]["description"] != bot_command.description
            ):
                has_changes = True

        if has_changes or set(handlers_dict.keys()).symmetric_difference(
            existing_commands
        ):
            logger.info("Modification to bot command list required, updating now...")
            await ptb_application.bot.set_my_commands(
                [
                    (command, elem["description"])
                    for command, elem in handlers_dict.items()
                ]
            )

        ptb_application.add_handlers(
            [
                CommandHandler(command, elem["handler"])
                for command, elem in handlers_dict.items()
            ]
        )

        ptb_application.add_handler(
            MessageHandler(
                (
                    filters.PHOTO
                    | filters.VIDEO
                    | filters.ANIMATION
                    | filters.Document.ALL
                )
                & ~filters.COMMAND,
                media,
            )
        )
        # the buttons on the station equipment alerts
        ptb_application.add_handler(
            CallbackQueryHandler(
                asset_handlers.moderator_button, pattern=asset_handlers.PATTERN
            )
        )

        ptb_application.add_error_handler(error_handler)

    async def shutdown(self, **_):
        await ptb_application.stop()
        await self.app_config.httpx_client.aclose()


class TelegramProviderConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "telegram_provider"

    def ready(self):
        from telegram_provider import signals  # noqa: F401 - connects the receivers

        if not settings.TELEGRAM_BOT_TOKEN or not settings.TELEGRAM_TLD:
            logger.warning(
                "TELEGRAM_BOT_TOKEN and/or TELEGRAM_TLD not configured, "
                "telegram bot integration is disabled."
            )
            return

        from django_asgi_lifespan.signals import asgi_shutdown, asgi_startup

        handler = ASGILifespanSignalHandler(app_config=self)

        asgi_startup.connect(handler.startup, weak=False)
        asgi_shutdown.connect(handler.shutdown, weak=False)
