import hmac
import json

from asgiref.sync import async_to_sync
from django.conf import settings
from django.http import HttpRequest
from rest_framework import status
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView
from telegram import Update

from telegram_provider.apps import ptb_application
from telegram_provider.enums import MessageDirection
from telegram_provider.models import TelegramLogs


def has_valid_secret(request: Request | HttpRequest) -> bool:
    """Whether the request carries the configured webhook secret token.

    Compared as bytes, so a non-ASCII header is a mismatch, never an error.
    True when no secret is configured (see ``apps.register_webhook``).
    """
    secret = settings.TELEGRAM_WEBHOOK_SECRET
    if not secret:
        return True
    provided = request.META.get("HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN", "")
    return hmac.compare_digest(
        provided.encode("utf-8", "surrogatepass"),
        secret.encode("utf-8", "surrogatepass"),
    )


class TelegramInbound(APIView):
    # The secret header is the authentication: DRF's session and Basic classes would
    # run first, hashing a password for anyone who sends a Basic header.
    authentication_classes: list = []

    @async_to_sync
    async def post(self, request: Request | HttpRequest):
        # Before anything is parsed, stored or dispatched: a forged update could
        # otherwise act as any linked user.
        if not has_valid_secret(request):
            return Response(status=status.HTTP_403_FORBIDDEN)

        body = json.loads(request.body)

        await TelegramLogs.objects.acreate(
            payload=body, direction=MessageDirection.INBOUND
        )

        await ptb_application.process_update(
            Update.de_json(data=body, bot=ptb_application.bot)
        )

        return Response(status=status.HTTP_200_OK)
