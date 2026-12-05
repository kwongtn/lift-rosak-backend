"""Whether the account behind a Telegram identity may still act.

Owner decision: every Telegram path that acts as a linked account refuses a
disabled or deleted Firebase account, and refuses when the lookup fails.
"""

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

from firebase_admin import auth

if TYPE_CHECKING:
    from common.models import User

logger = logging.getLogger(__name__)

LOOKUP_TIMEOUT_SECONDS = 5.0

# A pool of its own: closing an event loop waits for its default executor, so a
# hung lookup there would hold the webhook request open.
# shortcut: a lookup that hangs keeps its thread until Firebase's own HTTP timeout
# (120 s), and four of them make every check refuse until then; give the Firebase
# app a shorter httpTimeout if that shows up.
_lookups = ThreadPoolExecutor(max_workers=4, thread_name_prefix="firebase-account")


async def account_enabled(user: "User") -> bool:
    """True only when Firebase says the account exists and is enabled.

    Any error, or no answer in time, refuses. Nothing is cached, so a disabled
    account stops at its next message.
    """
    try:
        record = await asyncio.wait_for(
            asyncio.get_running_loop().run_in_executor(
                _lookups, auth.get_user, user.firebase_id
            ),
            LOOKUP_TIMEOUT_SECONDS,
        )
        return record.disabled is False
    except Exception as error:
        # The type only: Firebase errors can name the account.
        logger.warning("Telegram account check refused: %s", type(error).__name__)
        return False
