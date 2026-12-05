"""httpx logs each request URL at INFO, and a Bot API URL holds the bot token.

The Celery worker logs at INFO and never imports the command handlers, so the mute
has to come with the app's own module, which every process imports.
"""

import logging
import subprocess
import sys

from django.conf import settings
from django.test import SimpleTestCase


class HttpxLogLevelTests(SimpleTestCase):
    def test_importing_the_app_alone_mutes_httpx(self):
        # A fresh interpreter: in this one something else may have muted it already.
        script = (
            "import logging, sys, telegram_provider.apps\n"
            "assert 'telegram_provider.handlers' not in sys.modules\n"
            "print(logging.getLogger('httpx').level)\n"
        )
        level = subprocess.check_output(
            [sys.executable, "-c", script],
            cwd=settings.BASE_DIR,
            text=True,
            timeout=60,
        )

        self.assertGreaterEqual(int(level), logging.WARNING)
