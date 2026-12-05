from typing import Any

from django.contrib import admin
from django.db.models import Model, QuerySet
from django.http import HttpRequest

from reporting.models import (
    Issue,
    Report,
    ReportMedia,
    ReportResolution,
    Resolution,
    Vote,
)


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
    "user",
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
    ordering = ["occurred_at", "created", "id"]


class VoteTabularInline(LockedAdminMixin, admin.TabularInline):
    model = Vote
    fields = VOTE_INLINE_FIELDS
    ordering = ["occurred_at", "created", "id"]


class ReportResolutionStackedInline(LockedAdminMixin, admin.StackedInline):
    model = ReportResolution


class ReportAdmin(LockedAdminMixin, admin.ModelAdmin):
    inlines = [
        ReportMediaStackedInline,
        VoteStackedInline,
    ]
    list_display = [
        "id",
        "occurred_at",
        "type",
        "asset",
        "issue",
        "problem",
        "source",
        "reporter",
        "from_moderator",
        "is_removed",
    ]
    list_filter = ["type", "source", "from_moderator", "is_removed"]
    list_select_related = ["asset", "issue", "reporter"]
    ordering = ["-occurred_at", "-created"]


class ResolutionAdmin(LockedAdminMixin, admin.ModelAdmin):
    inlines = [
        ReportResolutionStackedInline,
    ]
    list_display = ["id", "created", "issue", "kind", "user", "is_removed"]
    list_filter = ["kind", "is_removed"]
    list_select_related = ["issue", "user"]
    ordering = ["-created"]


class VoteAdmin(LockedAdminMixin, admin.ModelAdmin):
    list_display = [
        "id",
        "occurred_at",
        "is_upvote",
        "report",
        "user",
        "source",
        "from_moderator",
        "from_new_account",
        "is_removed",
    ]
    list_filter = ["is_upvote", "source", "from_moderator", "is_removed"]
    list_select_related = ["report", "user"]
    ordering = ["-occurred_at", "-created"]


class IssueAdmin(LockedAdminMixin, admin.ModelAdmin):
    list_display = [
        "id",
        "asset",
        "state",
        "severity",
        "problem",
        "rider_count",
        "opened_at",
        "last_entry_at",
        "needs_review",
    ]
    list_filter = ["state", "severity", "needs_review"]
    list_select_related = ["asset"]
    ordering = ["-opened_at"]


admin.site.register(Report, ReportAdmin)
admin.site.register(Resolution, ResolutionAdmin)
admin.site.register(Vote, VoteAdmin)
admin.site.register(Issue, IssueAdmin)
