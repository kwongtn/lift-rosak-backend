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
