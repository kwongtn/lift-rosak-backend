"""The moderator alert hook (build notes 8, "1a, alerts").

The fault services call `queue_alert` through `transaction.on_commit(..., robust=True)`,
once per transition, with IDs and a trigger only: the sender re-reads the state when it
runs and never receives names, notes, `label_seen` or `location_hint`. Bulk paths (the
sweep, retract all, merge) send nothing. It does nothing yet: package 1a-4 fills it in
(a bounded Celery task through `telegram_provider/utils.py::send_message`).
"""

import uuid
from enum import StrEnum


class AlertTrigger(StrEnum):
    # an issue opened on a lift
    NEW_LIFT_ISSUE = "NEW_LIFT_ISSUE"
    # a lift issue closed by its reporter's or two riders' "works" (not the 72-hour
    # close, which the sweep may make: bulk, no alert)
    LIFT_CLOSED_BY_RIDERS = "LIFT_CLOSED_BY_RIDERS"
    # a rider added a unit (not when an exact hidden one was shown again)
    RIDER_ADDED_UNIT = "RIDER_ADDED_UNIT"
    # `Issue.needs_review` turned on
    NEEDS_REVIEW = "NEEDS_REVIEW"
    # "works" on a team-marked unit with no open issue; `entry_id` is the claim
    TEAM_MARK_CLAIM = "TEAM_MARK_CLAIM"


def queue_alert(
    trigger: AlertTrigger,
    *,
    asset_id: int,
    issue_id: uuid.UUID | None,
    entry_id: str | None,
) -> None:
    """Queue one moderator alert. Runs after the write committed; an exception here
    is logged by Django and never undoes the write. One call per issue (or, for
    `TEAM_MARK_CLAIM`, per claim) and trigger. `entry_id` is `"r:<uuid>"`."""
