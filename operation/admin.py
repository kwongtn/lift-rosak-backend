from collections.abc import Callable
from typing import Any

from advanced_filters.admin import AdminAdvancedFiltersMixin
from django import forms
from django.contrib import messages
from django.contrib.admin import (
    RelatedOnlyFieldListFilter,
    SimpleListFilter,
    helpers,
)
from django.contrib.gis import admin
from django.db.models import Field, QuerySet
from django.http import HttpRequest
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from ordered_model.admin import OrderedInlineModelAdminMixin

from generic.views import GeometricForm
from incident.admin import StationIncidentInlineAdmin, VehicleIncidentInlineAdmin
from operation import osm_units
from operation.enums import AssetSource, AssetStatus, StationLevel
from operation.models import (
    Asset,
    AssetMedia,
    Line,
    OsmElement,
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


class AssetToReviewFilter(SimpleListFilter):
    """ "To review" (build notes 4.5). A team mark's age comes from `reporting`
    (function-local: operation -> reporting, admin only)."""

    title = "to review"
    parameter_name = "to_review"

    def lookups(self, request: HttpRequest, model_admin: Any) -> list[tuple[str, str]]:
        from reporting.services.lifecycle import TEAM_MARK_REVIEW_DAYS

        return [
            ("unverified", "Unverified units"),
            (
                "team_mark",
                f"Team marks older than {TEAM_MARK_REVIEW_DAYS} days, undated or "
                "past their expected date",
            ),
        ]

    def queryset(self, request: HttpRequest, queryset: QuerySet[Any]) -> QuerySet[Any]:
        if self.value() == "unverified":
            # hidden ones (withdrawn, nothing left to check) are not listed
            return queryset.filter(is_verified=False, is_hidden=False)
        if self.value() == "team_mark":
            from reporting.services.board import team_marks_to_review

            return queryset.filter(team_marks_to_review(timezone.now()))
        return queryset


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
        else:
            asset.is_hidden = False  # a marked unit is never hidden: riders see it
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
    # Moderation actions: they call reporting's services (function-local imports,
    # admin only) and need `reporting.moderate_unit`, not the change permission.
    actions = ["verify_units", "hide_units", "show_units", "merge_units"]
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
        AssetToReviewFilter,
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

    def has_moderate_unit_permission(self, request: HttpRequest) -> bool:
        return request.user.has_perm("reporting.moderate_unit")

    @admin.action(
        description="Verify (a moderator checked the unit)",
        permissions=["moderate_unit"],
    )
    def verify_units(self, request: HttpRequest, queryset: QuerySet[Any]) -> None:
        from reporting.services import faults  # operation -> reporting, admin only

        verified = 0
        for pk in queryset.values_list("pk", flat=True):
            if faults.verify_unit(pk).error is None:
                verified += 1
        noun = "unit" if verified == 1 else "units"
        self.message_user(request, f"Verified {verified} {noun}.")

    @admin.action(
        description="Hide unit (riders no longer see it)",
        permissions=["moderate_unit"],
    )
    def hide_units(self, request: HttpRequest, queryset: QuerySet[Any]) -> None:
        self._set_hidden(request, queryset, hidden=True)

    @admin.action(description="Show again", permissions=["moderate_unit"])
    def show_units(self, request: HttpRequest, queryset: QuerySet[Any]) -> None:
        self._set_hidden(request, queryset, hidden=False)

    def _set_hidden(
        self, request: HttpRequest, queryset: QuerySet[Any], hidden: bool
    ) -> None:
        """Each unit under its own lock (the service re-checks it there); says how
        many changed and, per reason, which units were left as they were."""
        from reporting.services import faults  # operation -> reporting, admin only

        changed = 0
        skipped: dict[str, list[str]] = {}
        for unit in queryset.order_by("pk"):
            try:
                gone = faults.set_unit_hidden(unit.pk, hidden).error is not None
            except faults.FaultInputError as exc:
                skipped.setdefault(str(exc), []).append(str(unit.pk))
                continue
            if gone:
                skipped.setdefault("It no longer exists.", []).append(str(unit.pk))
                continue
            changed += 1
            note = "Hidden from riders." if hidden else "Shown to riders again."
            self.log_change(request, unit, note)
        noun = "unit" if changed == 1 else "units"
        done = f"Hid {changed} {noun}." if hidden else f"Showed {changed} {noun} again."
        self.message_user(request, done)
        for reason, pks in skipped.items():
            units = f"unit {pks[0]}" if len(pks) == 1 else f"units {', '.join(pks)}"
            verb = "hidden" if hidden else "shown again"
            self.message_user(
                request, f"Not {verb}: {units}. {reason}", messages.WARNING
            )

    @admin.action(description="Merge into another unit…", permissions=["moderate_unit"])
    def merge_units(
        self, request: HttpRequest, queryset: QuerySet[Any]
    ) -> TemplateResponse | None:
        """The selected unverified units into one unit of the same station and
        class, chosen on the confirmation page. Not undoable."""
        from reporting.services import faults  # operation -> reporting, admin only

        sources = list(queryset.order_by("pk"))
        places = {(u.station_id, u.asset_type) for u in sources}
        if len(places) != 1:
            self.message_user(
                request, "Select units of one station and class.", messages.ERROR
            )
            return None
        station_id, kind = places.pop()
        targets = (
            Asset.objects.filter(station_id=station_id, asset_type=kind)
            .exclude(pk__in=[u.pk for u in sources])
            .order_by("pk")
        )
        chosen = request.POST.get("target")
        if not (request.POST.get("post") and chosen):
            context = {
                **self.admin_site.each_context(request),
                "title": "Merge units",
                "opts": self.model._meta,
                "action": "merge_units",
                "action_checkbox_name": helpers.ACTION_CHECKBOX_NAME,
                "selected": [str(u.pk) for u in sources],
                "sources": sources,
                "targets": targets,
                "media": self.media,
            }
            return TemplateResponse(
                request, "admin/operation/asset/merge_confirmation.html", context
            )
        target = targets.filter(pk=chosen).first() if chosen.isdigit() else None
        if target is None:
            self.message_user(
                request,
                "That unit is no longer a choice: nothing merged.",
                messages.ERROR,
            )
            return None
        merged = 0
        for source in sources:
            try:
                result = faults.merge_units(source.pk, target.pk)
            except faults.FaultInputError as exc:
                self.message_user(
                    request, f"Unit {source.pk} not merged: {exc}", messages.ERROR
                )
                continue
            if result.error is not None:
                self.message_user(
                    request, f"Unit {source.pk} is gone: not merged.", messages.ERROR
                )
                continue
            merged += 1
            self.log_change(request, target, f"Merged unit {source.pk} into this one.")
        if merged:
            noun = "unit" if merged == 1 else "units"
            name = target.short_description or f"unit {target.pk}"
            self.message_user(request, f"Merged {merged} {noun} into {name}.")
        return None


class LinkedFilter(SimpleListFilter):
    title = "linked to a unit"
    parameter_name = "linked"

    def lookups(self, request: HttpRequest, model_admin: Any) -> list[tuple[str, str]]:
        return [("yes", "Yes"), ("no", "No")]

    def queryset(self, request: HttpRequest, queryset: QuerySet[Any]) -> QuerySet[Any]:
        if self.value() in ("yes", "no"):
            return queryset.filter(asset__isnull=self.value() == "no")
        return queryset


class OsmElementAdmin(admin.ModelAdmin):
    """The queue `import_osm_assets` fills: a moderator makes each element into a
    unit, links it to one, or rejects it. © OpenStreetMap contributors (ODbL)."""

    actions = ["create_units", "link_to_unit", "unlink_units", "reject_elements"]
    list_display = [
        "__str__",
        "osm_link",
        "station",
        "kind",
        "match_distance_m",
        "needs_check",
        "ambiguous",
        "match_note",
        "unit",
        "rejected",
    ]
    list_select_related = ["station", "asset"]
    list_filter = [
        "needs_check",
        "ambiguous",
        "rejected",
        LinkedFilter,
        "kind",
        ("station", RelatedOnlyFieldListFilter),
    ]
    # Not `geom`: the map widget is not needed to decide.
    fields = [
        "osm_link",
        "kind",
        "station",
        "station_confirmed",
        "match_distance_m",
        "needs_check",
        "ambiguous",
        "match_note",
        "unit",
        "rejected",
        "tags",
        "osm_timestamp",
        "modified",
    ]

    def get_readonly_fields(self, request: HttpRequest, obj: Any = None) -> list[str]:
        """The import owns the rest. A linked element is settled: unlink it first."""
        editable = {"station", "station_confirmed", "rejected"}
        if obj is not None and obj.asset_id is not None:
            editable = set()
        return [name for name in self.fields if name not in editable]

    def save_model(
        self, request: HttpRequest, obj: OsmElement, form: forms.ModelForm, change: bool
    ) -> None:
        changed = set(form.changed_data)
        if "station" in changed:
            obj.station_confirmed, obj.match_distance_m = True, None
        if changed & {"station", "station_confirmed"} and obj.station_confirmed:
            obj.ambiguous, obj.needs_check, obj.match_note = False, False, ""
        # Only these: a full save could undo a link made meanwhile.
        obj.save(
            update_fields=[
                "station",
                "station_confirmed",
                "rejected",
                "match_distance_m",
                "needs_check",
                "ambiguous",
                "match_note",
                "modified",
            ]
        )

    @admin.display(description="OpenStreetMap")
    def osm_link(self, obj: OsmElement) -> str:
        return format_html(
            '<a href="https://www.openstreetmap.org/{}/{}" target="_blank" '
            'rel="noopener noreferrer">view</a>',
            obj.osm_type,
            obj.osm_id,
        )

    @admin.display(description="unit")
    def unit(self, obj: OsmElement) -> str:
        if obj.asset_id is None:
            return "-"
        url = reverse("admin:operation_asset_change", args=[obj.asset_id])
        name = obj.asset.short_description or f"unit {obj.asset_id}"
        return format_html('<a href="{}">{}</a>', url, name)

    def has_moderate_unit_permission(self, request: HttpRequest) -> bool:
        return request.user.has_perm("reporting.moderate_unit")

    def has_view_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        return super().has_view_permission(
            request, obj
        ) or self.has_moderate_unit_permission(request)

    def has_change_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        return self.has_moderate_unit_permission(request)

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False  # rows come from the import only

    def has_delete_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        return False  # a deleted row would come back with the next import: reject it

    def _each(
        self,
        request: HttpRequest,
        queryset: QuerySet[Any],
        change: Callable[[int], object],
        note: str,
        left: str,
    ) -> int:
        """Runs `change` on each element; says which were left as they were, and
        why. Answers how many were changed."""
        done = 0
        skipped: dict[str, list[str]] = {}
        for element in queryset.order_by("pk"):
            try:
                change(element.pk)
            except osm_units.Refused as exc:
                skipped.setdefault(str(exc), []).append(str(element))
                continue
            done += 1
            self.log_change(request, element, note)
        for reason, names in skipped.items():
            self.message_user(
                request, f"{left}: {', '.join(names)}. {reason}", messages.WARNING
            )
        return done

    def _say(self, request: HttpRequest, verb: str, count: int, noun: str) -> None:
        if count:
            plural = "" if count == 1 else "s"
            self.message_user(request, f"{verb} {count} {noun}{plural}.")

    def _confirm(
        self,
        request: HttpRequest,
        template: str,
        title: str,
        action: str,
        elements: list[OsmElement],
        **extra: object,
    ) -> TemplateResponse:
        """The page that asks before an action on these elements."""
        context = {
            **self.admin_site.each_context(request),
            "title": title,
            "opts": self.model._meta,
            "action": action,
            "action_checkbox_name": helpers.ACTION_CHECKBOX_NAME,
            "selected": [str(e.pk) for e in elements],
            "elements": elements,
            "media": self.media,
            **extra,
        }
        return TemplateResponse(
            request, f"admin/operation/osmelement/{template}", context
        )

    @admin.action(
        description="Create unit (unverified)…", permissions=["moderate_unit"]
    )
    def create_units(
        self, request: HttpRequest, queryset: QuerySet[Any]
    ) -> TemplateResponse | None:
        """Asks first: a new unit is public at once."""
        if not request.POST.get("post"):
            return self._confirm(
                request,
                "create_confirmation.html",
                "Create units",
                "create_units",
                list(queryset.select_related("station").order_by("pk")),
            )
        done = self._each(
            request, queryset, osm_units.create_unit, "Made a unit.", "Not created"
        )
        self._say(request, "Created", done, "unit")
        return None

    @admin.action(description="Unlink from its unit", permissions=["moderate_unit"])
    def unlink_units(self, request: HttpRequest, queryset: QuerySet[Any]) -> None:
        done = self._each(
            request, queryset, osm_units.unlink_element, "Unlinked.", "Not unlinked"
        )
        self._say(request, "Unlinked", done, "element")

    @admin.action(description="Reject", permissions=["moderate_unit"])
    def reject_elements(self, request: HttpRequest, queryset: QuerySet[Any]) -> None:
        done = self._each(
            request, queryset, osm_units.reject_element, "Rejected.", "Not rejected"
        )
        self._say(request, "Rejected", done, "element")

    @admin.action(description="Link to unit…", permissions=["moderate_unit"])
    def link_to_unit(
        self, request: HttpRequest, queryset: QuerySet[Any]
    ) -> TemplateResponse | None:
        """The selected elements to one unit of their station and class, chosen on
        the confirmation page."""
        elements = list(queryset.select_related("station").order_by("pk"))
        places = {(e.station_id, e.kind) for e in elements}
        if len(places) != 1:
            self.message_user(
                request, "Select elements of one station and class.", messages.ERROR
            )
            return None
        station_id, kind = places.pop()
        targets = Asset.objects.filter(station_id=station_id, asset_type=kind).order_by(
            "pk"
        )
        chosen = request.POST.get("target")
        if not (request.POST.get("post") and chosen):
            return self._confirm(
                request,
                "link_confirmation.html",
                "Link to a unit",
                "link_to_unit",
                elements,
                station=elements[0].station,
                targets=targets,
            )
        target = targets.filter(pk=chosen).first() if chosen.isdigit() else None
        if target is None:
            self.message_user(
                request,
                "That unit is no longer a choice: nothing linked.",
                messages.ERROR,
            )
            return None
        done = self._each(
            request,
            queryset,
            lambda pk: osm_units.link_element(pk, target.pk),
            f"Linked to unit {target.pk}.",
            "Not linked",
        )
        if done:
            name = target.short_description or f"unit {target.pk}"
            noun = "element" if done == 1 else "elements"
            self.message_user(request, f"Linked {done} {noun} to {name}.")
        return None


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
admin.site.register(OsmElement, OsmElementAdmin)
admin.site.register(Vehicle, VehicleAdmin)
admin.site.register(VehicleType, VehicleTypeAdmin)
admin.site.register(VehicleLine, VehicleLineAdmin)
