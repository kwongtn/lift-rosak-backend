from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from typing import Any

from django.contrib import admin, messages
from django.contrib.admin import helpers
from django.db.models import Model, QuerySet
from django.http import HttpRequest
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from django.utils.text import Truncator

from reporting.enums import OPEN_ISSUE_STATES, DismissReason, ReportType
from reporting.models import (
    Issue,
    Report,
    ReportFlag,
    ReportMedia,
    ReportResolution,
    Resolution,
    Vote,
)
from reporting.services import faults, lifecycle
from reporting.services.board import claim_entry_id, pending_flags, report_entry_id
from reporting.services.faults import Writer


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def _account_column(field: str, label: str) -> Callable[[Any, Any], Any]:
    """The account a row names in `field`, linked as Django links a read-only foreign
    key; "Deleted account" once unlinked, "-" for system and admin rows."""

    @admin.display(description=label, ordering=field)
    def column(self: Any, obj: Any) -> Any:
        if obj.unlinked_key:
            return "Deleted account"
        user = getattr(obj, field)
        if user is None:
            return "-"
        url = reverse("admin:common_user_change", args=[user.pk])
        return format_html('<a href="{}">{}</a>', url, user)

    return column


class AccountFieldsMixin:
    """The change page shows `account_field` through its `<field>_account` column."""

    account_field = "user"

    def get_fields(self, request: HttpRequest, obj: Any = None) -> list[str]:
        fields = super().get_fields(request, obj)  # type: ignore[misc]
        return [f"{f}_account" if f == self.account_field else f for f in fields]


def _confirmation_context(
    modeladmin: admin.ModelAdmin, request: HttpRequest, title: str, action: str,
    selected: Iterable[Any],
) -> dict[str, Any]:  # fmt: skip
    """What a confirmation page needs to post the action back to the changelist."""
    return {
        **modeladmin.admin_site.each_context(request),
        "title": title,
        "opts": modeladmin.model._meta,
        "action": action,
        "action_checkbox_name": helpers.ACTION_CHECKBOX_NAME,
        "selected": [str(pk) for pk in selected],
        "media": modeladmin.media,
    }


class LockedAdminMixin:
    """Every row, removed ones included; nothing is added, edited or deleted here.

    Reports, votes, issues and resolutions change only through the reporting
    services, whose admin actions come with them. Issue fields are derived.
    """

    model: type[Model]

    def get_queryset(self, request: HttpRequest) -> QuerySet[Any]:
        queryset: QuerySet[Any] = super().get_queryset(request)  # type: ignore[misc]
        # Empty: an inline the user may not see. Kept as Django built it.
        if queryset.query.is_empty() or not hasattr(self.model, "all_objects"):
            return queryset
        # The default manager of a soft-deletable model hides removed rows.
        return self.model.all_objects.order_by(*queryset.query.order_by)

    def has_add_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        return False


class ReportStackedInline(LockedAdminMixin, admin.StackedInline):
    model = Report


class ReportMediaStackedInline(LockedAdminMixin, admin.StackedInline):
    model = ReportMedia


class ResolutionStackedInline(LockedAdminMixin, admin.StackedInline):
    model = Resolution


VOTE_INLINE_FIELDS = [
    "occurred_at",
    "is_upvote",
    "user_account",
    "source",
    "problem",
    "from_moderator",
    "from_new_account",
    "is_dispute",
    "is_removed",
]


class VoteStackedInline(LockedAdminMixin, admin.StackedInline):
    model = Vote
    fields = VOTE_INLINE_FIELDS
    readonly_fields = ["user_account"]
    ordering = ["occurred_at", "created", "id"]
    user_account = _account_column("user", "User")


class VoteTabularInline(LockedAdminMixin, admin.TabularInline):
    model = Vote
    fields = VOTE_INLINE_FIELDS
    readonly_fields = ["user_account"]
    ordering = ["occurred_at", "created", "id"]
    user_account = _account_column("user", "User")


class ReportResolutionStackedInline(LockedAdminMixin, admin.StackedInline):
    model = ReportResolution


class ReportFlagInline(LockedAdminMixin, admin.TabularInline):
    """The flags on this row's note: needs `reporting.view_reportflag`."""

    model = ReportFlag
    fields = ["created", "reason", "user_account"]
    readonly_fields = ["created", "user_account"]
    ordering = ["created", "id"]
    user_account = _account_column("user", "Flagged by")


class ModerationPermissions:
    """The moderation actions' own permissions (`Issue.Meta.permissions`); none
    depends on the change permission, which the locked pages never grant."""

    def has_moderate_issue_permission(self, request: HttpRequest) -> bool:
        return request.user.has_perm("reporting.moderate_issue")

    def has_block_account_permission(self, request: HttpRequest) -> bool:
        return request.user.has_perm("reporting.block_account")


class RetractAllMixin(ModerationPermissions):
    """ "Retract all by these accounts and block them": from the selected reports or
    votes to the accounts that wrote them. The confirmation page lists, per account,
    what would be retracted and which issues would reopen, be withdrawn or combined
    (a dry run); the POST carries that preview's digest back and the service keeps
    nothing for an account whose result no longer matches it."""

    def account_ids(self, queryset: QuerySet[Any]) -> set[int]:
        raise NotImplementedError

    @admin.action(
        description="Retract all by these accounts and block them…",
        permissions=["block_account"],
    )
    def retract_all_and_block(
        self, request: HttpRequest, queryset: QuerySet[Any]
    ) -> TemplateResponse | None:
        from common.models import User  # no module-level reporting -> common import

        user_ids = sorted(self.account_ids(queryset))
        if not user_ids:
            self.message_user(  # type: ignore[attr-defined]
                request,
                "No account to block: the selected rows are system or admin rows, "
                "or a deleted account's.",
                messages.WARNING,
            )
            return None
        if request.POST.get("post"):
            self._retract_all(request, user_ids)
            return None
        users = User.objects.in_bulk(user_ids)
        accounts = [self._preview(users[pk]) for pk in user_ids]
        context = _confirmation_context(
            self,  # type: ignore[arg-type]
            request,
            "Retract all and block",
            "retract_all_and_block",
            queryset.values_list("pk", flat=True),
        )
        context["accounts"] = accounts
        return TemplateResponse(
            request, "admin/reporting/retract_all_confirmation.html", context
        )

    @staticmethod
    def _preview(user: Any) -> dict[str, Any]:
        result = faults.retract_all_by_user(user.pk, dry_run=True)
        ids = {
            *result.reopened,
            *result.withdrawn,
            *(p for c in result.combined for p in c),
        }
        issues = Issue.objects.select_related("asset").in_bulk(ids)
        return {
            "user": user,
            "reports": result.reports,
            "votes": result.votes,
            "reopened": [issues[pk] for pk in result.reopened],
            "withdrawn": [issues[pk] for pk in result.withdrawn],
            "combined": [(issues[a], issues[b]) for a, b in result.combined],
            "preview": result.digest(),
        }

    def _retract_all(self, request: HttpRequest, user_ids: list[int]) -> None:
        from common.models import User

        reports = votes = blocked = 0
        changed = []
        for pk in user_ids:
            # One run: it compares itself with the page under its own locks (a
            # separate dry run's locks go when its savepoint rolls back).
            shown = request.POST.get(f"preview_{pk}", "")
            result = faults.retract_all_by_user(pk, expected=shown)
            if result.changed:
                changed.append(pk)
                continue
            reports, votes, blocked = (
                reports + result.reports, votes + result.votes, blocked + 1,
            )  # fmt: skip
            self.log_change(  # type: ignore[attr-defined]
                request,
                User.objects.get(pk=pk),
                f"Retracted all ({_count(result.reports, 'report')}, "
                f"{_count(result.votes, 'vote')}) and blocked.",
            )
        if blocked:
            self.message_user(  # type: ignore[attr-defined]
                request,
                f"Retracted {_count(reports, 'report')} and {_count(votes, 'vote')} "
                f"and blocked {_count(blocked, 'account')}.",
            )
        if changed:
            self.message_user(  # type: ignore[attr-defined]
                request,
                f"{_count(len(changed), 'account')} changed since the page was shown "
                f"(accounts {', '.join(map(str, changed))}): nothing done for them. "
                "Look again.",
                messages.WARNING,
            )


class ReportToReviewFilter(admin.SimpleListFilter):
    title = "to review"
    parameter_name = "to_review"

    def lookups(self, request: HttpRequest, model_admin: Any) -> list[tuple[str, str]]:
        return [
            ("team_claims", "Team claims not yet seen"),
            ("flagged_notes", "Flagged notes not yet reviewed"),
        ]

    def queryset(self, request: HttpRequest, queryset: QuerySet[Any]) -> QuerySet[Any]:
        if self.value() == "flagged_notes":
            return queryset.filter(pk__in=pending_flags().values("report_id"))
        if self.value() == "team_claims":
            # "works" on a team-marked unit with nothing open (no issue)
            return queryset.filter(
                type=ReportType.RESOLUTION,
                issue=None,
                asset__isnull=False,
                reviewed_at=None,
                is_removed=False,
            )
        return queryset


class ReportAdmin(
    AccountFieldsMixin, RetractAllMixin, LockedAdminMixin, admin.ModelAdmin
):
    inlines = [
        ReportMediaStackedInline,
        VoteStackedInline,
        ReportFlagInline,
    ]
    account_field = "reporter"
    reporter_account = _account_column("reporter", "Reporter")
    actions = [
        "mark_team_claims_seen",
        "hide_note",
        "keep_note",
        "retract_all_and_block",
    ]
    list_display = [
        "id",
        "occurred_at",
        "type",
        "asset",
        "issue",
        "problem",
        "note",
        "source",
        "reporter_account",
        "from_moderator",
        "is_removed",
    ]
    list_filter = [
        ReportToReviewFilter,
        "type",
        "source",
        "from_moderator",
        "is_removed",
        # "Not empty": the hidden notes
        ("note_hidden_at", admin.EmptyFieldListFilter),
    ]
    list_select_related = ["asset", "issue", "reporter"]
    ordering = ["-occurred_at", "-created"]

    @admin.display(description="Note", ordering="description")
    def note(self, obj: Report) -> str:
        if not obj.description:
            return "-"
        if obj.note_removed_at:
            return "Removed by its writer"
        hidden = "Hidden: " if obj.note_hidden_at else ""
        return hidden + Truncator(obj.description).chars(80)

    @admin.action(description="Hide note", permissions=["moderate_issue"])
    def hide_note(self, request: HttpRequest, queryset: QuerySet[Any]) -> None:
        self._moderate_notes(request, queryset, hide=True)

    @admin.action(
        description="Keep note showing (restores a hidden one)",
        permissions=["moderate_issue"],
    )
    def keep_note(self, request: HttpRequest, queryset: QuerySet[Any]) -> None:
        self._moderate_notes(request, queryset, hide=False)

    def _moderate_notes(
        self, request: HttpRequest, queryset: QuerySet[Any], *, hide: bool
    ) -> None:
        rows = list(queryset)
        done = 0
        for row in rows:
            # an undone note is named by its own row: its claim may have a new one
            entry_id = (
                report_entry_id(row.pk)
                if row.is_removed
                else claim_entry_id(
                    row.pk, row.note_for_report_id, row.note_for_vote_id
                )
            )
            result = faults.moderate_entry(Writer.admin(), entry_id, hide_note=hide)
            if result.error is None:
                done += 1
                self.log_change(
                    request, row, "Hid the note." if hide else "Kept the note showing."
                )
        notes = _count(done, "note")
        self.message_user(
            request, f"Hid {notes}." if hide else f"Kept {notes} showing."
        )
        if left := len(rows) - done:
            self.message_user(
                request,
                f"{_count(left, 'selected report')} "
                f"{'has' if left == 1 else 'have'} no note to act on.",
                messages.WARNING,
            )

    def account_ids(self, queryset: QuerySet[Any]) -> set[int]:
        return set(
            queryset.exclude(reporter=None).values_list("reporter_id", flat=True)
        )

    @admin.action(description="Mark team claims seen", permissions=["moderate_issue"])
    def mark_team_claims_seen(
        self, request: HttpRequest, queryset: QuerySet[Any]
    ) -> None:
        pks = list(queryset.values_list("pk", flat=True))
        seen = sum(
            faults.settle_team_claim(report_entry_id(pk)).error is None for pk in pks
        )
        self.message_user(request, f"Marked {_count(seen, 'team claim')} seen.")
        if len(pks) > seen:
            self.message_user(
                request,
                f"{_count(len(pks) - seen, 'selected report')} not a team claim: "
                "left as it was.",
                messages.WARNING,
            )


class ResolutionAdmin(AccountFieldsMixin, LockedAdminMixin, admin.ModelAdmin):
    inlines = [
        ReportResolutionStackedInline,
    ]
    user_account = _account_column("user", "User")
    list_display = ["id", "created", "issue", "kind", "user_account", "is_removed"]
    list_filter = ["kind", "is_removed"]
    list_select_related = ["issue", "user"]
    ordering = ["-created"]


class VoteAdmin(
    AccountFieldsMixin, RetractAllMixin, LockedAdminMixin, admin.ModelAdmin
):
    user_account = _account_column("user", "User")
    actions = ["retract_all_and_block"]
    list_display = [
        "id",
        "occurred_at",
        "is_upvote",
        "report",
        "user_account",
        "source",
        "from_moderator",
        "from_new_account",
        "is_removed",
    ]
    list_filter = ["is_upvote", "source", "from_moderator", "is_removed"]
    list_select_related = ["report", "user"]
    ordering = ["-occurred_at", "-created"]

    def account_ids(self, queryset: QuerySet[Any]) -> set[int]:
        return set(queryset.exclude(user=None).values_list("user_id", flat=True))


class IssueToReviewFilter(admin.SimpleListFilter):
    """ "To review" (build notes 4.5). "No news" starts when the first "Status
    unknown" can (`UNKNOWN_DAYS_REPORTED`), for every open issue, confirmed ones
    included, as the build notes ask."""

    title = "to review"
    parameter_name = "to_review"

    def lookups(self, request: HttpRequest, model_admin: Any) -> list[tuple[str, str]]:
        return [
            ("needs_review", "Needs review"),
            ("quiet", f"Open, no news for {lifecycle.UNKNOWN_DAYS_REPORTED} days"),
        ]

    def queryset(self, request: HttpRequest, queryset: QuerySet[Any]) -> QuerySet[Any]:
        if self.value() == "needs_review":
            return queryset.filter(needs_review=True)
        if self.value() == "quiet":
            since = timezone.now() - timedelta(days=lifecycle.UNKNOWN_DAYS_REPORTED)
            return queryset.filter(state__in=OPEN_ISSUE_STATES, last_entry_at__lt=since)
        return queryset


def _parse_seen(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


class IssueAdmin(ModerationPermissions, LockedAdminMixin, admin.ModelAdmin):
    actions = ["dismiss_issues", "mark_reviewed"]
    list_display = [
        "id",
        "asset",
        "state",
        "severity",
        "problem",
        "rider_count",
        "opened_at",
        "last_broken_at",
        "last_entry_at",
        "needs_review",
        "reviewed_at",
    ]
    list_filter = [IssueToReviewFilter, "state", "severity", "needs_review"]
    list_select_related = ["asset"]
    ordering = ["-opened_at"]

    @admin.action(
        description="Dismiss (wrong report or duplicate)…",
        permissions=["moderate_issue"],
    )
    def dismiss_issues(
        self, request: HttpRequest, queryset: QuerySet[Any]
    ) -> TemplateResponse | None:
        """The confirmation page asks the reason and carries each open issue's
        `last_broken_at` as shown; a newer "broken" since then, or an issue no longer
        open, dismisses nothing (the service answers `CHANGED`)."""
        issues = list(queryset.select_related("asset").order_by("opened_at"))
        reason = request.POST.get("reason")
        if request.POST.get("post") and reason in DismissReason.values:
            self._dismiss(request, issues, DismissReason(reason))
            return None
        shown = [i for i in issues if i.state in OPEN_ISSUE_STATES]
        if not shown:
            self.message_user(
                request, "None of the selected issues is open.", messages.WARNING
            )
            return None
        context = _confirmation_context(
            self, request, "Dismiss issues", "dismiss_issues", (i.pk for i in shown)
        )
        context["issues"] = [(i, i.last_broken_at.isoformat()) for i in shown]
        context["skipped"] = len(issues) - len(shown)
        context["reasons"] = [
            (DismissReason.INVALID, "Wrong report: the unit was not broken"),
            (DismissReason.DUPLICATE, "Duplicate of another issue"),
        ]
        return TemplateResponse(
            request, "admin/reporting/issue/dismiss_confirmation.html", context
        )

    def _dismiss(
        self, request: HttpRequest, issues: list[Issue], reason: DismissReason
    ) -> None:
        dismissed, changed = 0, []
        for issue in issues:
            seen = _parse_seen(request.POST.get(f"seen_{issue.pk}"))
            if seen is None:
                continue  # not on the page: it was not open then
            result = faults.moderate_issue(
                Writer.admin(), issue.pk, dismiss=reason, seen_last_broken_at=seen
            )
            if result.error is not None:
                changed.append(str(issue.pk))
                continue
            dismissed += 1
            self.log_change(request, issue, f"Dismissed ({reason.label}).")
        self.message_user(request, f"Dismissed {_count(dismissed, 'issue')}.")
        if changed:
            self.message_user(
                request,
                f"{_count(len(changed), 'issue')} changed since the page was shown "
                f"(a newer report, or no longer open): not dismissed. Look again: "
                f"{', '.join(changed)}.",
                messages.WARNING,
            )

    @admin.action(description="Mark reviewed", permissions=["moderate_issue"])
    def mark_reviewed(self, request: HttpRequest, queryset: QuerySet[Any]) -> None:
        reviewed = 0
        for issue in queryset:
            result = faults.moderate_issue(Writer.admin(), issue.pk, mark_reviewed=True)
            if result.error is None:
                reviewed += 1
                self.log_change(request, issue, "Marked reviewed.")
        self.message_user(request, f"Marked {_count(reviewed, 'issue')} reviewed.")


admin.site.register(Report, ReportAdmin)
admin.site.register(Resolution, ResolutionAdmin)
admin.site.register(Vote, VoteAdmin)
admin.site.register(Issue, IssueAdmin)
