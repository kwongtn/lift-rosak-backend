from django.db import models
from django.db.models.functions import Now
from django.utils import timezone
from django_choices_field import TextChoicesField
from model_utils.models import SoftDeletableModel, TimeStampedModel, UUIDModel

from reporting.enums import (
    OPEN_ISSUE_STATES,
    DismissReason,
    FlagReason,
    IssueSeverity,
    IssueState,
    ReportSource,
    ReportType,
    ResolutionKind,
    VoteSource,
)

# Create your models here.

# A problem code from `operation.asset_classes`; blank when a claim names none.
PROBLEM_MAX_LENGTH = 32

# The log of an issue is `Report` and `Vote` together: rows are added, retracted
# (soft delete) or annotated, never rewritten. Read live rows with
# `available_objects`; `objects` is deprecated by django-model-utils and admin,
# replay checks and limits use `all_objects`. New NOT NULL columns carry
# db_default, so a pod still on the old code can insert during a rollout.
#
# Deleting an account unlinks its reports, votes, resolutions and flags: the user
# becomes null and `unlinked_key` stands in for it (`faults.unlink_account`, from
# `reporting.signals`).


class Issue(TimeStampedModel, UUIDModel):
    """One thing wrong with one unit, from the first report until it closes.

    A projection of the live entries, recomputed after every write and never
    edited by hand. Not soft-deletable.
    """

    asset = models.ForeignKey(
        to="operation.Asset",
        on_delete=models.PROTECT,
        related_name="issues",
    )
    # From the problem code, never from the client.
    severity = TextChoicesField(max_length=16, choices_enum=IssueSeverity)
    problem = models.CharField(max_length=PROBLEM_MAX_LENGTH, blank=True, default="")
    # "Which one?" (phase 2); 0 when none.
    position = models.PositiveSmallIntegerField(default=0)
    state = TextChoicesField(max_length=16, choices_enum=IssueState)
    # Distinct non-moderator riders with a live "broken" report or vote.
    rider_count = models.PositiveIntegerField(default=0)
    opened_at = models.DateTimeField()
    last_broken_at = models.DateTimeField()
    last_entry_at = models.DateTimeField()
    confirmed_at = models.DateTimeField(null=True, blank=True, default=None)
    # The first counted "works" since the latest "broken".
    first_working_at = models.DateTimeField(null=True, blank=True, default=None)
    closed_at = models.DateTimeField(null=True, blank=True, default=None)
    needs_review = models.BooleanField(default=False)
    reviewed_at = models.DateTimeField(null=True, blank=True, default=None)

    class Meta:
        constraints = [
            # Phase 2 adds one open USABLE issue per (asset, problem, position).
            models.UniqueConstraint(
                fields=["asset"],
                condition=models.Q(
                    severity=IssueSeverity.BLOCKS_USE, state__in=OPEN_ISSUE_STATES
                ),
                name="%(app_label)s_%(class)s_one_open_blocking_per_asset",
            ),
        ]
        indexes = [
            models.Index(
                fields=["asset", "-opened_at"], name="reporting_issue_asset_opened"
            ),
        ]
        # The Django admin actions (reporting/admin.py, operation/admin.py), so a
        # moderator can be a staff user with only these and the view permissions.
        permissions = [
            ("moderate_issue", "Can dismiss issues and mark issues or claims seen"),
            ("moderate_unit", "Can verify and merge units"),
            ("block_account", "Can retract all of an account's entries and block it"),
        ]


class Report(TimeStampedModel, UUIDModel, SoftDeletableModel):
    """A claim that opens an issue, a team claim, a claim with typed text, a note
    added after a claim (`NOTE`), or a system or moderator row (auto close,
    dismissal, hold). Every other claim is a `Vote`. `is_removed` means retracted."""

    asset = models.ForeignKey(
        to="operation.Asset",
        on_delete=models.PROTECT,
        blank=True,
        null=True,
        default=None,
    )
    # Null for ratings and for claims against a team mark.
    issue = models.ForeignKey(
        to="reporting.Issue",
        on_delete=models.PROTECT,
        related_name="reports",
        null=True,
        blank=True,
        default=None,
    )
    # Null for system and Django-admin rows, and for a deleted account's rows, which
    # alone carry `unlinked_key`.
    reporter = models.ForeignKey(
        to="common.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    # The rules' stand-in for a deleted account: random, one per account and station.
    # Never shown or served.
    unlinked_key = models.UUIDField(null=True, blank=True, default=None, editable=False)
    # The public note: at most 280 characters and filtered, enforced by the service
    # (`services/notes.py`). Hidden and removed notes keep it; it is only withheld.
    description = models.TextField(default="")
    type = models.TextField(choices=ReportType.choices)
    medias = models.ManyToManyField(
        to="common.Media",
        through="reporting.ReportMedia",
    )
    problem = models.CharField(
        max_length=PROBLEM_MAX_LENGTH, blank=True, default="", db_default=""
    )
    # What a rider typed about a number and how to find the unit: moderators only.
    label_seen = models.CharField(max_length=120, blank=True, default="", db_default="")
    location_hint = models.CharField(
        max_length=120, blank=True, default="", db_default=""
    )
    dismiss_reason = TextChoicesField(
        max_length=16,
        choices_enum=DismissReason,
        null=True,
        blank=True,
        default=None,
    )
    # Server-set; rules order by (occurred_at, created, id). `created` records when
    # the row was written, not when the event happened.
    occurred_at = models.DateTimeField(default=timezone.now, db_default=Now())
    source = TextChoicesField(  # type: ignore[call-overload]  # stub lacks db_default
        max_length=8,
        choices_enum=ReportSource,
        default=ReportSource.WEB,
        db_default=ReportSource.WEB,
    )
    # Facts as they were at write time.
    from_moderator = models.BooleanField(default=False, db_default=False)
    from_new_account = models.BooleanField(default=False, db_default=False)
    is_dispute = models.BooleanField(default=False, db_default=False)
    # Serves the daily limit of new issues.
    opened_issue = models.BooleanField(default=False, db_default=False)
    client_key = models.UUIDField(null=True, blank=True, default=None)
    # Set when a moderator marks a team claim seen, or hides or keeps this row's
    # note. A reviewed note is never hidden by flags again.
    reviewed_at = models.DateTimeField(null=True, blank=True, default=None)
    # The note is hidden from riders: by a moderator (`note_hidden_by`), or by flags
    # or the deletion of its account (nobody).
    note_hidden_at = models.DateTimeField(null=True, blank=True, default=None)
    note_hidden_by = models.ForeignKey(
        to="common.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        default=None,
        related_name="+",
    )
    # "Remove my note": the text is served to nobody afterwards.
    note_removed_at = models.DateTimeField(null=True, blank=True, default=None)
    # Which claim a `NOTE` row's text belongs to: exactly one of the two.
    note_for_report = models.ForeignKey(
        to="self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        default=None,
        related_name="+",
    )
    note_for_vote = models.ForeignKey(
        to="reporting.Vote",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        default=None,
        related_name="+",
    )

    class Meta:
        constraints = [
            # The service also keeps report.asset == issue.asset.
            models.CheckConstraint(
                condition=models.Q(issue__isnull=True) | models.Q(asset__isnull=False),
                name="%(app_label)s_%(class)s_issue_needs_asset",
            ),
            models.UniqueConstraint(
                fields=["reporter", "client_key"],
                condition=models.Q(client_key__isnull=False),
                name="%(app_label)s_%(class)s_unique_reporter_client_key",
            ),
            # A rider's row left with neither would read as automatic.
            models.CheckConstraint(
                condition=models.Q(reporter__isnull=False)
                | models.Q(unlinked_key__isnull=False)
                | models.Q(source__in=[ReportSource.SYSTEM, ReportSource.ADMIN]),
                name="%(app_label)s_%(class)s_reporter_or_unlinked",
            ),
            # A `NOTE` row belongs to one claim, and no other row to any.
            models.CheckConstraint(
                condition=models.Q(
                    type=ReportType.NOTE,
                    note_for_report__isnull=False,
                    note_for_vote__isnull=True,
                )
                | models.Q(
                    type=ReportType.NOTE,
                    note_for_report__isnull=True,
                    note_for_vote__isnull=False,
                )
                | models.Q(
                    ~models.Q(type=ReportType.NOTE),
                    note_for_report__isnull=True,
                    note_for_vote__isnull=True,
                ),
                name="%(app_label)s_%(class)s_note_has_one_claim",
            ),
            # One note per claim; an undone one does not count.
            models.UniqueConstraint(
                fields=["note_for_report"],
                condition=models.Q(note_for_report__isnull=False, is_removed=False),
                name="%(app_label)s_%(class)s_one_note_per_report",
            ),
            models.UniqueConstraint(
                fields=["note_for_vote"],
                condition=models.Q(note_for_vote__isnull=False, is_removed=False),
                name="%(app_label)s_%(class)s_one_note_per_vote",
            ),
        ]


class ReportFlag(TimeStampedModel):
    """One account's flag on one note (`report` is the row holding the text). A table
    of its own, so a flag can never count as a vote."""

    report = models.ForeignKey(
        to="reporting.Report",
        on_delete=models.PROTECT,
        related_name="flags",
    )
    # Null only for a deleted account's flags, which carry `unlinked_key`, so they
    # still count as another account.
    user = models.ForeignKey(
        to="common.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    unlinked_key = models.UUIDField(null=True, blank=True, default=None, editable=False)
    reason = TextChoicesField(max_length=16, choices_enum=FlagReason)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["report", "user"],
                name="%(app_label)s_%(class)s_unique_report_user",
            ),
            models.CheckConstraint(
                condition=models.Q(user__isnull=False)
                | models.Q(unlinked_key__isnull=False),
                name="%(app_label)s_%(class)s_user_or_unlinked",
            ),
        ]
        indexes = [
            # The daily limit.
            models.Index(fields=["user", "created"], name="reporting_flag_user_at"),
        ]


class ReportMedia(models.Model):
    report = models.ForeignKey(
        to="reporting.Report",
        on_delete=models.PROTECT,
    )
    media = models.ForeignKey(
        to="common.Media",
        on_delete=models.PROTECT,
    )


class Resolution(TimeStampedModel, UUIDModel, SoftDeletableModel):
    """How an issue closed. Written only by the recompute step; `reports` holds the
    live "broken" reports it resolves. Soft-deleted when the issue reopens. Rows
    from before issues existed have no issue and no kind."""

    reports = models.ManyToManyField(
        to="reporting.Report",
        through="reporting.ReportResolution",
    )
    issue = models.ForeignKey(
        to="reporting.Issue",
        on_delete=models.PROTECT,
        related_name="resolutions",
        null=True,
        blank=True,
        default=None,
    )
    kind = TextChoicesField(
        max_length=16,
        choices_enum=ResolutionKind,
        null=True,
        blank=True,
        default=None,
    )
    # The rules write none; rows from before name one, until the account is deleted.
    user = models.ForeignKey(
        to="common.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    unlinked_key = models.UUIDField(null=True, blank=True, default=None, editable=False)
    notes = models.TextField(default="")  # unused by the fault rules

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["issue"],
                condition=models.Q(issue__isnull=False, is_removed=False),
                name="%(app_label)s_%(class)s_one_live_per_issue",
            ),
        ]


class ReportResolution(models.Model):
    resolution = models.ForeignKey(
        to="reporting.Resolution",
        on_delete=models.PROTECT,
    )
    report = models.ForeignKey(
        to="reporting.Report",
        on_delete=models.PROTECT,
    )


class Vote(TimeStampedModel, SoftDeletableModel):
    """One "Still broken" (`is_upvote`) or "It works now" on an open issue.

    It belongs to the issue of the report it points at, and counts whether or not
    that report was retracted. Votes on reports with no issue (old rows) are
    ignored. `is_removed` means undone, or removed by "retract all". No unique
    (report, user): a rider votes again after 12 hours or switches sides.
    """

    report = models.ForeignKey(
        to="reporting.Report",
        on_delete=models.PROTECT,
    )
    # Null only for a deleted account's votes, which carry `unlinked_key`.
    user = models.ForeignKey(
        to="common.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    unlinked_key = models.UUIDField(null=True, blank=True, default=None, editable=False)
    is_upvote = models.BooleanField()
    # SoftDeletableModel's column, with a database default for the rollout.
    is_removed = models.BooleanField(default=False, db_default=False)
    occurred_at = models.DateTimeField(default=timezone.now, db_default=Now())
    source = TextChoicesField(  # type: ignore[call-overload]  # stub lacks db_default
        max_length=8,
        choices_enum=VoteSource,
        default=VoteSource.WEB,
        db_default=VoteSource.WEB,
    )
    # The escalator choice; blank for lifts.
    problem = models.CharField(
        max_length=PROBLEM_MAX_LENGTH, blank=True, default="", db_default=""
    )
    from_moderator = models.BooleanField(default=False, db_default=False)
    from_new_account = models.BooleanField(default=False, db_default=False)
    is_dispute = models.BooleanField(default=False, db_default=False)
    client_key = models.UUIDField(null=True, blank=True, default=None)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "client_key"],
                condition=models.Q(client_key__isnull=False),
                name="%(app_label)s_%(class)s_unique_user_client_key",
            ),
            models.CheckConstraint(
                condition=models.Q(user__isnull=False)
                | models.Q(unlinked_key__isnull=False),
                name="%(app_label)s_%(class)s_user_or_unlinked",
            ),
        ]
        indexes = [
            models.Index(
                fields=["report", "occurred_at"], name="reporting_vote_report_at"
            ),
            # The daily limit.
            models.Index(fields=["user", "occurred_at"], name="reporting_vote_user_at"),
        ]

    @property
    def is_downvote(self):
        return not self.is_upvote
