from datetime import date, datetime
from typing import TYPE_CHECKING, Annotated, Any, List, Optional

import strawberry
import strawberry_django
from django.db.models import Q, QuerySet, Subquery
from strawberry.types import Info

from chartography import models as chartography_models
from chartography.schema.scalars import Source
from common.utils import get_default_start_time, get_trends
from generic.schema.enums import DateGroupings
from generic.schema.scalars import GeoPoint
from incident.enums import PassengerStatus
from operation import models
from operation import models as operation_models
from operation.enums import StationLevel, VehicleStatus
from operation.schema.types import LineVehicleSpottingTrend, VehicleSpottingTrend
from spotting import models as spotting_models
from spotting.enums import SpottingEventType

# incident.schema imports this module, so its types are lazily referenced;
# incident.enums has no such cycle and is imported directly.
SocialMediaLinkScalar = Annotated[
    "SocialMediaLinkScalar", strawberry.lazy("incident.schema.scalars")
]


@strawberry.type
class VehicleStatusCount:
    status: VehicleStatus
    count: int


@strawberry.type
class PassengerStatusCount:
    status: PassengerStatus
    count: int


@strawberry_django.type(models.Station)
class Station:
    id: strawberry.ID
    display_name: str
    location: Optional["GeoPoint"]
    lines: List["Line"]
    assets: List["Asset"]


@strawberry_django.type(models.StationLine)
class StationLine:
    id: strawberry.ID
    display_name: str
    internal_representation: Optional[str]
    stations: List["Station"]
    lines: List["Line"]


@strawberry_django.type(models.Line)
class Line:
    if TYPE_CHECKING:
        from incident.schema.scalars import CalendarIncidentScalar

    id: strawberry.ID
    code: str
    display_name: str
    display_color: str
    status: strawberry.auto
    stations: List["Station"]
    station_lines: List["StationLine"]
    # line_vehicles: List["Vehicle"]
    status: strawberry.auto
    calendar_incidents: List[
        Annotated["CalendarIncidentScalar", strawberry.lazy("incident.schema.scalars")]
    ]

    @strawberry.field
    async def in_service_vehicle_count(self, info: Info) -> int:
        counts = await info.context.loaders["operation"][
            "line_vehicle_counts_loader"
        ].load(self.id)
        return counts["in_service"]

    @strawberry.field
    async def total_vehicle_count(self, info: Info) -> int:
        counts = await info.context.loaders["operation"][
            "line_vehicle_counts_loader"
        ].load(self.id)
        return counts["total"]

    @strawberry.field
    async def vehicle_status_counts(self, info: Info) -> List[VehicleStatusCount]:
        counts = await info.context.loaders["operation"][
            "line_vehicle_counts_loader"
        ].load(self.id)
        return [
            VehicleStatusCount(
                status=status, count=counts["status_counts"][status.value]
            )
            for status in VehicleStatus
        ]

    @strawberry.field
    async def passenger_status(self, info: Info) -> Optional[PassengerStatus]:
        pulse = await info.context.loaders["operation"]["line_pulse_loader"].load(
            self.id
        )
        return PassengerStatus(pulse.status) if pulse.status else None

    @strawberry.field
    async def passenger_status_message(self, info: Info) -> Optional[str]:
        pulse = await info.context.loaders["operation"]["line_pulse_loader"].load(
            self.id
        )
        return pulse.message

    @strawberry.field
    async def status_report_count(self, info: Info) -> int:
        pulse = await info.context.loaders["operation"]["line_pulse_loader"].load(
            self.id
        )
        return pulse.count

    @strawberry.field
    async def passenger_status_count(self, info: Info) -> int:
        pulse = await info.context.loaders["operation"]["line_pulse_loader"].load(
            self.id
        )
        return pulse.status_count

    @strawberry.field
    async def passenger_status_counts(self, info: Info) -> List[PassengerStatusCount]:
        pulse = await info.context.loaders["operation"]["line_pulse_loader"].load(
            self.id
        )
        return [
            PassengerStatusCount(status=status, count=pulse.status_counts[status.value])
            for status in PassengerStatus
            if pulse.status_counts.get(status.value, 0) >= 1
        ]

    @strawberry.field
    async def status_window_minutes(self, info: Info) -> int:
        pulse = await info.context.loaders["operation"]["line_pulse_loader"].load(
            self.id
        )
        return pulse.window_minutes

    @strawberry.field
    async def pulse_links(self, info: Info) -> List[SocialMediaLinkScalar]:
        pulse = await info.context.loaders["operation"]["line_pulse_loader"].load(
            self.id
        )
        return pulse.links

    @strawberry_django.field
    async def vehicle_types(self, info: Info) -> List["VehicleType"]:
        return await info.context.loaders["operation"][
            "vehicle_type_from_line_loader"
        ].load(self.id)

    @strawberry_django.field
    async def vehicles(
        self,
        info: Info,
        spotted_today: Optional[bool] = None,
    ) -> List["Vehicle"]:
        return await info.context.loaders["operation"]["vehicle_from_line_loader"].load(
            (self.id, spotted_today)
        )

    @strawberry_django.field
    def vehicle_spotting_trends(
        self,
        start: strawberry.Maybe[date] = None,
        end: strawberry.Maybe[date] = None,
        date_group: Optional[DateGroupings] = DateGroupings.DAY,
        type_group: Optional[bool] = False,
        free_range: Optional[bool] = False,
        add_zero: Optional[bool] = True,
    ) -> List["LineVehicleSpottingTrend"]:
        if start is None:
            start = get_default_start_time(type=date_group)
        else:
            start = start.value

        if end is None:
            end = date.today()
        else:
            end = end.value

        vehicles = operation_models.Vehicle.objects.filter(lines=self.id).in_bulk()

        results = get_trends(
            start=start,
            end=end,
            date_group=date_group,
            groupby_field="spotting_date",
            count_model=spotting_models.Event,
            filters=Q(vehicle__lines=self.id),
            add_zero=add_zero,
            additional_groupby={
                "type": [event_type.value for event_type in SpottingEventType],
                "vehicle_id": [k for k in vehicles.keys()],
            }
            if type_group
            else {
                "vehicle_id": [k for k in vehicles.keys()],
            },
            free_range=free_range,
        )

        return [
            LineVehicleSpottingTrend(
                date_key=value["date_key"],
                count=value["count"],
                vehicle=vehicles[value["vehicle_id"]],
                event_type=value.get("type", None),
                year=value.get("spotting_date__year", None),
                month=value.get("spotting_date__month", None),
                day=value.get("spotting_date__day", None),
                day_of_week=value.get("day_of_week", None),
                week_of_month=value.get("week_of_month", None),
                week_of_year=value.get("week_of_year", None),
                is_last_day_of_month=value.get("is_last_day_of_month", None),
                is_last_week_of_month=value.get("is_last_week_of_month", None),
            )
            for value in results
        ]

    @strawberry_django.field
    async def chartography_sources(self, info: Info) -> List["Source"]:
        snapshot_histories = (
            (
                chartography_models.LineVehicleStatusCountHistory.objects.filter(
                    Q(line_id=self.id) | Q(custom_line__mapped_lines=self)
                )
            )
            .values_list("snapshot_id", flat=True)
            .distinct()
        )

        snapshots = (
            chartography_models.Snapshot.objects.filter(
                id__in=Subquery(snapshot_histories),
            )
            .values_list("source_id", flat=True)
            .distinct()
        )

        return chartography_models.Source.objects.filter(
            id__in=Subquery(snapshots),
        )


strawberry.enum(StationLevel)


def visible_units(
    queryset: Optional[QuerySet[models.Asset]] = None,
) -> QuerySet[models.Asset]:
    """The units anyone may see: all but hidden ones (an unverified rider unit with
    no issue other than dismissed ones and no team mark, or one a moderator hid; the
    fault services set `is_hidden`). The one filter behind the `Asset` type and every equipment-fault
    resolver, so no path lists a hidden unit, except moderators' flagged notes under To
    review."""
    units = models.Asset.objects.all() if queryset is None else queryset
    return units.filter(is_hidden=False)


@strawberry_django.type(models.Asset)
class Asset:
    id: strawberry.auto
    asset_type: strawberry.auto
    status: strawberry.auto
    officialid: Optional[str]
    short_description: str
    long_description: str
    station: "Station"
    # Details that tell units apart (product spec 6.3); empty or null: not known.
    line_id: Optional[strawberry.ID]
    levels: List[StationLevel]  # by hand: an ArrayField would show as [String!]!
    floor_labels: List[str]
    platforms: List[str]
    entrance: str
    going_up: Optional[bool]
    inside_gates: Optional[bool]
    is_verified: bool
    source: strawberry.auto

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[models.Asset], info: Info, **kwargs: Any
    ) -> QuerySet[models.Asset]:
        # Root `assets`, `Station.assets` and the line page's `stations { assets }`.
        return visible_units(queryset)


@strawberry_django.type(models.VehicleType)
class VehicleType:
    id: strawberry.auto
    internal_name: str
    display_name: str
    info: str

    @strawberry_django.field
    async def vehicles(self, info: Info) -> List["Vehicle"]:
        return await info.context.loaders["operation"][
            "vehicle_from_vehicle_type_loader"
        ].load(self.id)

    @strawberry.field
    async def vehicle_status_in_service_count(self, info: Info) -> int:
        return await info.context.loaders["operation"][
            "vehicle_status_count_from_vehicle_type_loader"
        ].load((self.id, VehicleStatus.IN_SERVICE))

    @strawberry.field
    async def vehicle_status_not_spotted_count(self, info: Info) -> int:
        return await info.context.loaders["operation"][
            "vehicle_status_count_from_vehicle_type_loader"
        ].load((self.id, VehicleStatus.NOT_SPOTTED))

    @strawberry.field
    async def vehicle_status_out_of_service_count(self, info: Info) -> int:
        return await info.context.loaders["operation"][
            "vehicle_status_count_from_vehicle_type_loader"
        ].load((self.id, VehicleStatus.OUT_OF_SERVICE))

    @strawberry.field
    async def vehicle_status_decommissioned_count(self, info: Info) -> int:
        return await info.context.loaders["operation"][
            "vehicle_status_count_from_vehicle_type_loader"
        ].load((self.id, VehicleStatus.DECOMMISSIONED))

    @strawberry.field
    async def vehicle_status_married_count(self, info: Info) -> int:
        return await info.context.loaders["operation"][
            "vehicle_status_count_from_vehicle_type_loader"
        ].load((self.id, VehicleStatus.MARRIED))

    @strawberry.field
    async def vehicle_status_testing_count(self, info: Info) -> int:
        return await info.context.loaders["operation"][
            "vehicle_status_count_from_vehicle_type_loader"
        ].load((self.id, VehicleStatus.TESTING))

    @strawberry.field
    async def vehicle_status_unknown_count(self, info: Info) -> int:
        return await info.context.loaders["operation"][
            "vehicle_status_count_from_vehicle_type_loader"
        ].load((self.id, VehicleStatus.UNKNOWN))

    @strawberry.field
    async def vehicle_total_count(self, info: Info) -> int:
        return await info.context.loaders["operation"][
            "vehicle_count_from_vehicle_type_loader"
        ].load(self.id)


@strawberry_django.type(models.Vehicle)
class Vehicle:
    if TYPE_CHECKING:
        from incident.schema.scalars import VehicleIncident
        from spotting.schema.scalars import EventScalar

    id: strawberry.auto
    identification_no: str
    status: strawberry.auto
    lines: List["Line"]
    notes: str
    nickname: Optional[str]
    in_service_since: Optional[date]
    vehicle_type: "VehicleType" = strawberry_django.field(
        select_related=["vehicle_type"]
    )
    wheel_status: strawberry.auto

    @strawberry_django.field
    async def last_spotting_date(self, info: Info) -> Optional[date]:
        return await info.context.loaders["operation"][
            "last_spotting_date_from_vehicle_loader"
        ].load(self.id)

    @strawberry_django.field(
        description="Creation time of the latest spotting; orders vehicles that share a lastSpottingDate."
    )
    async def last_spotted_at(self, info: Info) -> Optional[datetime]:
        return await info.context.loaders["operation"][
            "last_spotted_at_from_vehicle_loader"
        ].load(self.id)

    @strawberry.field
    async def spottingCount(
        self, info: Info, after: Optional[date] = None, before: Optional[date] = None
    ) -> int:
        filter = Q(vehicle_id=self.id)

        if after is not None:
            filter &= Q(spotting_date__gte=after)

        if before is not None:
            filter &= Q(spotting_date__lte=before)

        return await info.context.loaders["operation"][
            "spotting_count_from_vehicle_loader"
        ].load((self.id, filter))

    @strawberry_django.field
    async def incidents(
        self, info: Info
    ) -> List[Annotated["VehicleIncident", strawberry.lazy("incident.schema.scalars")]]:
        return await info.context.loaders["operation"][
            "incident_from_vehicle_loader"
        ].load(self.id)

    @strawberry_django.field
    async def spottings(
        self, info: Info
    ) -> List[Annotated["EventScalar", strawberry.lazy("spotting.schema.scalars")]]:
        return await info.context.loaders["operation"][
            "spottings_from_vehicle_loader"
        ].load(self.id)

    @strawberry.field
    async def incident_count(self, info: Info) -> int:
        return await info.context.loaders["operation"][
            "incident_count_from_vehicle_loader"
        ].load(self.id)

    @strawberry.field
    async def can_expand(self, info: Info) -> bool:
        return (
            await info.context.loaders["operation"][
                "incident_count_from_vehicle_loader"
            ].load(self.id)
        ) > 0 or (
            await info.context.loaders["operation"][
                "spotting_count_from_vehicle_loader"
            ].load((self.id, Q(vehicle_id=self.id)))
        ) > 0

    @strawberry_django.field
    def spotting_trends(
        self,
        start: strawberry.Maybe[date] = None,
        end: strawberry.Maybe[date] = None,
        date_group: Optional[DateGroupings] = DateGroupings.DAY,
        type_group: Optional[bool] = False,
        free_range: Optional[bool] = False,
        add_zero: Optional[bool] = True,
    ) -> List["VehicleSpottingTrend"]:
        if start is None:
            start = get_default_start_time(type=date_group)
        else:
            start = start.value

        if end is None:
            end = date.today()
            end.isocalendar()
        else:
            end = end.value

        results = get_trends(
            start=start,
            end=end,
            date_group=date_group,
            groupby_field="spotting_date",
            count_model=spotting_models.Event,
            filters=Q(vehicle_id=self.id),
            add_zero=add_zero,
            additional_groupby={
                "type": [event_type.value for event_type in SpottingEventType],
            }
            if type_group
            else {},
            free_range=free_range,
        )

        return [
            VehicleSpottingTrend(
                date_key=value["date_key"],
                count=value["count"],
                event_type=value.get("type", None),
                year=value.get("spotting_date__year", None),
                month=value.get("spotting_date__month", None),
                day=value.get("spotting_date__day", None),
                day_of_week=value.get("day_of_week", None),
                week_of_month=value.get("week_of_month", None),
                week_of_year=value.get("week_of_year", None),
                is_last_day_of_month=value.get("is_last_day_of_month", None),
                is_last_week_of_month=value.get("is_last_week_of_month", None),
            )
            for value in results
        ]
