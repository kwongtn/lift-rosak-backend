from django.contrib import admin

from common.deletion import keeping_notes
from common.models import (
    Clearance,
    FeatureFlag,
    Media,
    TemporaryMedia,
    User,
    UserClearance,
    UserJejakTransaction,
)
from generic.admin import JsonPrettifyAdminMixin
from mlptf.admin import UserBadgeStackedInline


class MediaStackedInline(admin.StackedInline):
    model = Media


class MediaTabularInline(admin.TabularInline):
    model = Media


class UserStackedInline(admin.StackedInline):
    model = User


class MediaAdmin(admin.ModelAdmin):
    fields = [
        "id",
        "created",
        "modified",
        "file",
        "width_x_height",
        "image_widget",
        "uploader",
        # Set when its spotting is deleted; clear it to list the photo again.
        "hidden_at",
    ]
    readonly_fields = [
        "id",
        "created",
        "modified",
        "width_x_height",
        "image_widget",
    ]
    list_display = [
        "__str__",
        "created",
        "width_x_height",
        "uploader",
        "hidden_at",
    ]
    list_filter = [
        ("hidden_at", admin.EmptyFieldListFilter),
        "uploader",
    ]
    search_fields = [
        "uploader__nickname",
        "uploader__firebase_id",
    ]

    def width_x_height(self, instance):
        return f"{instance.width} x {instance.height}"


class TemporaryMediaAdmin(JsonPrettifyAdminMixin, admin.ModelAdmin):
    fields = (
        "id",
        "created",
        "modified",
        "file",
        "image_widget",
        "uploader",
        "status",
        "prettified_metadata",
        "fail_count",
    )

    readonly_fields = [
        "id",
        "created",
        "modified",
        "image_widget",
        "uploader",
        "prettified_metadata",
        "fail_count",
    ]
    list_display = [
        "id",
        "created",
        "uploader",
        "status",
        "fail_count",
    ]
    list_filter = [
        "uploader",
        "status",
        "fail_count",
    ]
    search_fields = [
        "uploader__nickname",
        "uploader__firebase_id",
    ]

    def prettified_metadata(self, instance):
        return self.prettify_json(instance.metadata)


class UserClearanceStackedInline(admin.StackedInline):
    model = UserClearance
    classes = ["collapse"]


class UserAdmin(admin.ModelAdmin):
    inlines = [UserBadgeStackedInline, UserClearanceStackedInline]
    list_display = [
        "__str__",
        "nickname",
        "firebase_id",
        "is_blocked",
    ]
    list_filter = [
        "is_blocked",
    ]
    search_fields = [
        "nickname",
        "firebase_id",
    ]
    readonly_fields = [
        "credit_balance",
        "free_credit_balance",
        "non_free_credit_balance",
        # Set and cleared by the "retract all and block" action, never typed.
        "is_blocked",
    ]
    actions = ["unlink_telegram", "unblock"]

    # Deleting an account hides its equipment notes (`reporting.signals`) unless the
    # confirmation page's choice says to keep them (templates/admin/common/user/).
    def delete_model(self, request, obj) -> None:
        with keeping_notes(request.POST.get("keep_equipment_notes") == "1"):
            super().delete_model(request, obj)

    def delete_queryset(self, request, queryset) -> None:
        with keeping_notes(request.POST.get("keep_equipment_notes") == "1"):
            super().delete_queryset(request, queryset)

    @admin.action(
        description="Unblock (entries retracted by “retract all” stay retracted)",
        permissions=["change"],
    )
    def unblock(self, request, queryset) -> None:
        count = queryset.filter(is_blocked=True).update(is_blocked=False)
        self.message_user(request, f"Unblocked {count} user(s).")

    @admin.action(description="Unlink Telegram account", permissions=["change"])
    def unlink_telegram(self, request, queryset) -> None:
        # NULL, not "": clearing the field in the form saves "", and the column is
        # unique, so a second user cleared that way fails to save.
        count = queryset.update(telegram_id=None)
        self.message_user(request, f"Unlinked Telegram from {count} user(s).")


class UserJejakTransactionAdmin(admin.ModelAdmin):
    list_display = [
        "__str__",
        "created",
        "category",
        "user",
        "credit_change",
    ]
    search_fields = [
        "user__firebase_id",
        "details",
    ]
    list_filter = [
        "user",
        "category",
    ]

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    # filter_horizontal = ("clearances",)


class ClearanceAdmin(admin.ModelAdmin):
    pass


class FeatureFlagAdmin(admin.ModelAdmin):
    list_display = [
        "name",
        "enabled",
    ]
    list_editable = [
        "enabled",
    ]


admin.site.register(Media, MediaAdmin)
admin.site.register(TemporaryMedia, TemporaryMediaAdmin)
admin.site.register(User, UserAdmin)
admin.site.register(UserJejakTransaction, UserJejakTransactionAdmin)
admin.site.register(Clearance, ClearanceAdmin)
admin.site.register(FeatureFlag, FeatureFlagAdmin)
