"""A Telegram bot token is part of every Bot API URL, and python-telegram-bot's
reprs hold it too. None of it may leave in a Sentry event or transaction.

The client here takes what rosak/settings.py passes to `sentry_sdk.init`, with a
made-up DSN and a transport that keeps the events: nothing is sent.
"""

import json
import os
import runpy
from unittest.mock import patch

import sentry_sdk
from django.conf import settings
from django.test import SimpleTestCase
from sentry_sdk.transport import Transport

# Made up, and put together so that no source line holds it: Sentry sends the lines
# around each frame too.
SECRET = "AA" + "Fake" * 8
TOKEN = f"123456789:{SECRET}"
URL = f"https://api.telegram.org/bot{TOKEN}/sendMessage"


class KeptEvents(Transport):
    def __init__(self):
        super().__init__()
        self.events: list[dict] = []

    def capture_envelope(self, envelope):
        payloads = (item.payload.json for item in envelope.items)
        self.events += [payload for payload in payloads if payload]


def init_options() -> dict:
    """The arguments rosak/settings.py gives `sentry_sdk.init` outside DEBUG."""
    with patch.dict(os.environ, {"DEBUG": "false"}), patch("sentry_sdk.init") as init:
        runpy.run_path(str(settings.BASE_DIR / "rosak" / "settings.py"))
    return init.call_args.kwargs


class SentryTokenRedactionTests(SimpleTestCase):
    def setUp(self):
        self.transport = KeptEvents()
        self.client = sentry_sdk.Client(
            **{
                **init_options(),
                "dsn": "https://public@sentry.invalid/1",
                "transport": self.transport,
                # they would patch Django and Celery for the whole test run
                "integrations": [],
                "default_integrations": False,
                "auto_enabling_integrations": False,
                "traces_sample_rate": 1.0,
                "profiles_sample_rate": 0.0,
            }
        )
        self.addCleanup(self.client.close)

    def assert_sent_without_the_token(self) -> dict:
        self.client.flush()
        self.assertEqual(len(self.transport.events), 1)
        event = self.transport.events[0]
        self.assertFalse(SECRET[:10] in json.dumps(event), "the token left")
        return event

    def test_frame_locals_and_breadcrumbs_of_an_error(self):
        def call(url):
            request = {"url": url, "repr": f"ExtBot[token={TOKEN}]"}
            # what Sentry leaves of a long value
            cut = f"{TOKEN[:22]}..."
            raise ConnectionError(f"cannot reach {request['url']} {cut}")

        with sentry_sdk.isolation_scope() as scope:
            scope.set_client(self.client)
            sentry_sdk.add_breadcrumb(type="http", data={"url": URL})
            try:
                call(URL)
            except ConnectionError:
                sentry_sdk.capture_exception()

        event = self.assert_sent_without_the_token()
        raised = event["exception"]["values"][0]
        frame_vars = raised["stacktrace"]["frames"][-1]["vars"]
        self.assertIn("[Filtered]", frame_vars["url"])
        self.assertIn("[Filtered]", frame_vars["request"]["repr"])
        self.assertIn("[Filtered]", frame_vars["cut"])
        self.assertIn("[Filtered]", raised["value"])
        self.assertEqual(
            event["breadcrumbs"]["values"][-1]["data"]["url"],
            "https://api.telegram.org/bot[Filtered]/sendMessage",
        )

    def transaction(self, path: str) -> None:
        """One request transaction with an outgoing Bot API call in it."""
        request = {"url": f"http://localhost{path}"}
        with sentry_sdk.isolation_scope() as scope:
            scope.set_client(self.client)
            # what the Django integration adds, and the health-check filter reads
            scope.add_event_processor(lambda event, hint: {**event, "request": request})
            with sentry_sdk.start_transaction(name=path, op="http.server"):
                with sentry_sdk.start_span(op="http.client", name=f"POST {URL}") as s:
                    s.set_data("url", URL)

    def test_a_transaction_span(self):
        self.transaction("/telegram_provider/")

        span = self.assert_sent_without_the_token()["spans"][0]
        self.assertIn("bot[Filtered]/sendMessage", span["description"])
        self.assertIn("bot[Filtered]/sendMessage", span["data"]["url"])

    def test_a_health_check_is_still_not_sent(self):
        self.transaction("/health-check/")

        self.client.flush()
        self.assertEqual(self.transport.events, [])
