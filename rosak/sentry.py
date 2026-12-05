import re
from urllib.parse import urlparse

from sentry_sdk.scrubber import DEFAULT_DENYLIST, EventScrubber

# Sentry's default scrubber, plus the Telegram webhook secret header: with
# send_default_pii=True every request header (this one included) is sent with each
# error and transaction. Keep send_default_pii here equal to the one in settings.py.
# Recursive: frame locals hold secrets inside dicts (the RapidAPI key in the
# classifier's and requests' `headers`), and the match is on key names only.
event_scrubber = EventScrubber(
    denylist=[
        *DEFAULT_DENYLIST,
        "x-telegram-bot-api-secret-token",
        "x-rapidapi-key",
        "secret_token",
    ],
    recursive=True,
    send_default_pii=True,
)


def filter_transactions(event, hint):
    url_string = event["request"]["url"]
    parsed_url = urlparse(url_string)

    if parsed_url.path in ["/health-check", "/health-check/"]:
        return None

    return event


# A Telegram bot token, "<bot id>:<secret>". It is part of every Bot API URL and of
# python-telegram-bot's reprs, so it sits in frame locals, breadcrumbs and spans
# under names the scrubber above does not know: this matches the value. The short
# tail also matches a secret that Sentry has cut off.
BOT_TOKEN = re.compile(r"\d{5,}:[A-Za-z0-9_-]{10,}")


def _without_bot_tokens(value):
    if isinstance(value, str):
        return BOT_TOKEN.sub("[Filtered]", value)
    if isinstance(value, dict):
        return {
            _without_bot_tokens(k): _without_bot_tokens(v) for k, v in value.items()
        }
    if isinstance(value, list):
        return [_without_bot_tokens(item) for item in value]
    return value


# Sentry has other ways out (logs, metrics), all off in settings.py. Give them the
# same redaction before turning one on: they do not pass through these two.
def before_send(event, hint):
    return _without_bot_tokens(event)


def before_send_transaction(event, hint):
    return _without_bot_tokens(filter_transactions(event, hint))
