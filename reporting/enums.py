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
