from django.db import models


class ReportType(models.TextChoices):
    # "broken": cannot use (FUNCTIONAL) or usable with a problem (COSMETIC, phase 2)
    COSMETIC_BREAKDOWN = "COSMETIC_BREAKDOWN"
    FUNCTIONAL_BREAKDOWN = "FUNCTIONAL_BREAKDOWN"
    # "works"
    RESOLUTION = "RESOLUTION"
    # the sweep's 72-hour close, dated when it fell due
    AUTO_RESOLVE = "AUTO_RESOLVE"
    # a moderator's dismissal, with its DismissReason
    DISMISS = "DISMISS"
    # "a removal would have closed this": system rows, never retracted or returned
    HOLD = "HOLD"
    # a note added after its claim (product spec 1.1a): no rule, count or time reads it
    NOTE = "NOTE"


class ReportSource(models.TextChoices):
    WEB = "WEB"
    TELEGRAM = "TELEGRAM"
    ADMIN = "ADMIN"
    SYSTEM = "SYSTEM"


class VoteSource(models.TextChoices):
    WEB = "WEB"
    TELEGRAM = "TELEGRAM"


class DismissReason(models.TextChoices):
    INVALID = "INVALID"
    DUPLICATE = "DUPLICATE"


class FlagReason(models.TextChoices):
    """Why a rider flagged a note (`NoteFlagReason`)."""

    # names or describes a person: one such flag hides the note
    PERSONAL_INFO = "PERSONAL_INFO"
    ABUSE = "ABUSE"
    SPAM = "SPAM"
    WRONG = "WRONG"


class ModerationReason(models.TextChoices):
    """Why something is under To review (`assetModerationQueue`); not a column."""

    FLAGGED_NOTE = "FLAGGED_NOTE"
    TEAM_MARK_CLAIM = "TEAM_MARK_CLAIM"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    STATUS_UNKNOWN = "STATUS_UNKNOWN"
    NEW_UNIT = "NEW_UNIT"
    OLD_TEAM_MARK = "OLD_TEAM_MARK"


class IssueSeverity(models.TextChoices):
    BLOCKS_USE = "BLOCKS_USE"
    USABLE = "USABLE"


class IssueState(models.TextChoices):
    REPORTED = "REPORTED"
    CONFIRMED = "CONFIRMED"
    FIX_REPORTED = "FIX_REPORTED"
    RESOLVED = "RESOLVED"
    DISMISSED = "DISMISSED"


OPEN_ISSUE_STATES = (
    IssueState.REPORTED,
    IssueState.CONFIRMED,
    IssueState.FIX_REPORTED,
)


class ResolutionKind(models.TextChoices):
    REPORTER = "REPORTER"
    RIDERS = "RIDERS"
    ONE_RIDER = "ONE_RIDER"  # phase 2
    STAFF = "STAFF"
    NO_OBJECTION = "NO_OBJECTION"
    EXPIRED = "EXPIRED"  # phase 2
    INVALID = "INVALID"
    DUPLICATE = "DUPLICATE"
    # no "broken" left after an undo or a removal
    WITHDRAWN = "WITHDRAWN"


class AssetReportOutcome(models.TextChoices):
    """What a write did (`AssetReportResult.outcome`); not a column."""

    RECORDED = "RECORDED"
    # a new account's "works" on another rider's report: shown, changes nothing
    RECORDED_NOT_COUNTED = "RECORDED_NOT_COUNTED"
    # a repeat: nothing written
    ALREADY_SENT = "ALREADY_SENT"
    # "works" on a team-marked unit with nothing open
    SENT_TO_MODERATORS = "SENT_TO_MODERATORS"


class AssetReportError(models.TextChoices):
    """Why a write wrote nothing (`AssetReportResult.error`); not a column."""

    SIMILAR_UNIT = "SIMILAR_UNIT"
    PROBLEM_REQUIRED = "PROBLEM_REQUIRED"
    NOTE_REJECTED = "NOTE_REJECTED"
    NOTE_HELD = "NOTE_HELD"  # a note of the writer's is hidden
    LIMIT_REACHED = "LIMIT_REACHED"
    ACCOUNT_TOO_NEW = "ACCOUNT_TOO_NEW"  # flags
    UNDO_EXPIRED = "UNDO_EXPIRED"
    UNDO_REFUSED = "UNDO_REFUSED"
    UNIT_GONE = "UNIT_GONE"
    DISABLED = "DISABLED"
    BLOCKED = "BLOCKED"
    CHANGED = "CHANGED"
