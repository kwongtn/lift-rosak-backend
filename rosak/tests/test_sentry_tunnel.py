"""The /sentry/ tunnel forwards browser envelopes to the real Sentry project.

A local (DEBUG) backend must forward nothing: a production web build made with
BACKEND_URL=localhost tunnels its events here.
"""

import json
from unittest.mock import patch

from django.test import RequestFactory, SimpleTestCase, override_settings

from rosak import custom_view


class SentryTunnelTest(SimpleTestCase):
    def post_envelope(self):
        header = {"dsn": "https://key@o1331817.ingest.sentry.io/6596136"}
        request = RequestFactory().post(
            "/sentry/",
            data=json.dumps(header) + "\n{}",
            content_type="application/x-sentry-envelope",
        )
        with patch.object(custom_view.requests, "post") as post:
            response = custom_view.sentry(request)
        self.assertEqual(response.status_code, 200)
        return post

    @override_settings(DEBUG=True)
    def test_forwards_nothing_under_debug(self):
        self.post_envelope().assert_not_called()

    @override_settings(DEBUG=False)
    def test_forwards_outside_debug(self):
        post = self.post_envelope()
        post.assert_called_once()
        self.assertEqual(
            post.call_args.kwargs["url"],
            "https://o1331817.ingest.sentry.io/api/6596136/envelope/",
        )
