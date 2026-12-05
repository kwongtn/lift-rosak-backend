from typing import Any

from advanced_filters.admin import AdminAdvancedFiltersMixin
from django import forms
from django.contrib.gis import admin
from django.db.models import Field
from django.http import HttpRequest
from django.utils import timezone
from ordered_model.admin import OrderedInlineModelAdminMixin

from generic.views import GeometricForm
from incident.admin import StationIncidentInlineAdmin, VehicleIncidentInlineAdmin
from operation.enums import AssetSource, AssetStatus, StationLevel
from operation.models import (
    Asset,
    AssetMedia,
    Line,
    Station,
    StationLine,
    StationMedia,
    Vehicle,
    VehicleLine,
    VehicleType,
)
from operation.unit_names import unit_name_for

# The details a rider or imported unit's name is composed from.
NAME_DETAILS = frozenset(
    {"station", "asset_type", "line", "levels", "floor_labels", "platforms", "entrance"}
)


class AssetAdminForm(forms.ModelForm):
    """Admin edits of a unit, on its own page and in the station page's inline."""

    class Meta:
        model = Asset
        fields = "__all__"

    def save(self, commit: bool = True) -> Asset:
        asset, changed = self.instance, set(self.changed_data)
        # The team mark: dated when set or cleared; no expected date in operation.
        if "status" in changed:
            asset.status_changed_at = timezone.now()
        if asset.status == AssetStatus.IN_OPERATION:
            asset.status_expected_back_on = None
        # A name typed in the same edit wins.
        if (
            asset.source != AssetSource.TEAM
            and changed & NAME_DETAILS
            and "short_description" not in changed
        ):
            asset.short_description = unit_name_for(asset)
        return super().save(commit)


class AssetStackedInline(admin.StackedInline):
    model = Asset
    classes = ["collapse"]


class AssetTabularInline(admin.TabularInline):
    model = Asset
    form = AssetAdminForm
    classes = ["collapse"]
    # The listing and verification fields stay off the station page.
    fields = [
        "officialid",
        "short_description",
        "long_description",
        "asset_type",
        "status",
        "status_expected_back_on",
    ]
    show_change_link = True


class VehicleTabularInline(admin.TabularInline):
    model = Vehicle


class AssetMediaStackedInline(admin.StackedInline):
    model = AssetMedia
    classes = ["collapse"]


class AssetMediaTabluarInline(admin.TabularInline):
    model = AssetMedia


class AssetAdmin(admin.ModelAdmin):
    form = AssetAdminForm
    inlines = [AssetMediaTabluarInline]
    list_display = [
        "__str__",
        "station",
        "short_description",
        "asset_type",
        "status",
        "status_expected_back_on",
        "source",
        "is_verified",
        "is_hidden",
    ]
    list_filter = [
        "asset_type",
        "status",
        "source",
        "is_verified",
        "is_hidden",
    ]
    search_fields = [
        "short_description",
        "long_description",
    ]
    # Set by the services (verify, hide) or by save(), never typed.
    readonly_fields = [
        "source",
        "is_verified",
        "verified_at",
        "is_hidden",
        "status_changed_at",
    ]
    fieldsets = [
        (
            None,
            {
                "fields": [
                    "station",
                    "asset_type",
                    "officialid",
                    "short_description",
                    "long_description",
                ]
            },
        ),
        (
            "Team mark",
            {"fields": ["status", "status_changed_at", "status_expected_back_on"]},
        ),
        (
            "Telling units apart",
            {
                "fields": [
                    "line",
                    "levels",
                    "floor_labels",
                    "platforms",
                    "entrance",
                    "going_up",
                    "inside_gates",
                ]
            },
        ),
        ("Listing", {"fields": ["source", "is_verified", "verified_at", "is_hidden"]}),
    ]

    def formfield_for_dbfield(
        self, db_field: Field, request: HttpRequest, **kwargs: Any
    ) -> forms.Field | None:
        # Ticks, not "STREET,PLATFORM" typed in a text box.
        if db_field.name == "levels":
            return forms.TypedMultipleChoiceField(
                choices=StationLevel.choices,
                coerce=StationLevel,
                required=False,
                widget=forms.CheckboxSelectMultiple,
                help_text=db_field.help_text,
            )
        return super().formfield_for_dbfield(db_field, request, **kwargs)


class StationStackedInline(admin.StackedInline):
    model = Station
    classes = ["collapse"]


class StationMediaStackedInline(admin.StackedInline):
    model = StationMedia
    classes = ["collapse"]


class LineStackedInline(admin.StackedInline):
    model = Line


class StationLineStackedInline(admin.StackedInline):
    model = StationLine
    classes = ["collapse"]


class StationLineTabularInline(admin.TabularInline):
    model = StationLine
    classes = ["collapse"]
    autocomplete_fields = ("line",)


class VehicleLineTabularInline(admin.TabularInline):
    model = VehicleLine
    classes = ["collapse"]
    autocomplete_fields = ("line",)


class LineAdmin(AdminAdvancedFiltersMixin, admin.ModelAdmin):
    # The calendar_incidents M2M is edited from CalendarIncidentAdmin; rendering it
    # here loads every CalendarIncident into a multi-select on each Line page.
    exclude = ("calendar_incidents",)
    inlines = [
        StationLineTabularInline,
        VehicleLineTabularInline,
    ]
    list_editable = [
        "status",
    ]
    list_display = [
        "__str__",
        "official_numbering",
        "code",
        "status",
        "display_name",
        "display_color",
    ]
    search_fields = [
        "code",
        "display_name",
        "display_color",
        "status",
    ]
    advanced_filter_fields = [
        "code",
        "display_name",
        "display_color",
    ]
    list_editable = [
        "official_numbering",
    ]


class StationForm(GeometricForm):
    field_name = "location"
    required = False
    GeometricForm.Meta.model = Station
    # GeometricForm.Meta.widgets = {field_name: forms.HiddenInput()}


class StationAdmin(
    AdminAdvancedFiltersMixin, OrderedInlineModelAdminMixin, admin.ModelAdmin
):
    inlines = [
        StationLineTabularInline,
        StationMediaStackedInline,
        AssetTabularInline,
        StationIncidentInlineAdmin,
    ]
    form = StationForm
    list_display = [
        "__str__",
        "display_name",
        "location",
    ]
    search_fields = [
        "display_name",
    ]
    advanced_filter_fields = [
        "display_name",
        "location",
    ]


class StationLineAdmin(AdminAdvancedFiltersMixin, admin.ModelAdmin):
    list_display = [
        "__str__",
        "internal_representation",
        "station",
        "line",
        "override_internal_representation_constraint",
    ]
    list_filter = [
        "line",
    ]
    search_fields = [
        "station__display_name",
        "display_name",
        "internal_representation",
    ]
    list_editable = [
        "override_internal_representation_constraint",
    ]
    advanced_filter_fields = [
        "display_name",
        "internal_representation",
        ("station__display_name", "Station display name"),
        ("line__display_name", "Line display name"),
        ("line__code", "Line code"),
        "override_internal_representation_constraint",
    ]


class VehicleAdmin(OrderedInlineModelAdminMixin, admin.ModelAdmin):
    inlines = [VehicleLineTabularInline, VehicleIncidentInlineAdmin]
    list_display = [
        "__str__",
        "identification_no",
        "vehicle_type",
        "status",
        "wheel_status",
        "in_service_since",
    ]
    list_filter = [
        "vehicle_type",
        "status",
        "wheel_status",
        "in_service_since",
        "vehicle_lines__display_name",
    ]
    search_fields = [
        "identification_no",
        "vehicle_type__internal_name",
        "vehicle_type__display_name",
    ]
    list_editable = [
        "status",
        "wheel_status",
    ]
    autocomplete_fields = ("vehicle_type",)


class VehicleTypeAdmin(admin.ModelAdmin):
    inlines = [VehicleTabularInline]
    list_display = [
        "__str__",
        "internal_name",
        "display_name",
    ]
    search_fields = [
        "internal_name",
        "display_name",
    ]


class VehicleLineAdmin(admin.ModelAdmin):
    list_display = [
        "__str__",
        "vehicle",
        "line",
    ]
    list_filter = [
        "line",
    ]


admin.site.register(Line, LineAdmin)
admin.site.register(Station, StationAdmin)
admin.site.register(StationLine, StationLineAdmin)
admin.site.register(Asset, AssetAdmin)
admin.site.register(Vehicle, VehicleAdmin)
admin.site.register(VehicleType, VehicleTypeAdmin)
admin.site.register(VehicleLine, VehicleLineAdmin)
