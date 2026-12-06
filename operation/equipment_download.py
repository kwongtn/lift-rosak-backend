"""The equipment list as open data (build notes 11.2): a CSV under ODbL 1.0,
because it holds OpenStreetMap data and is offered back on the same terms.

Only facts about each machine: no name, description, note, photo, report or user.
`published_number` is the operator's tag (`Asset.officialid`), which a moderator
sets once checked; a number a rider typed is never here. Station positions (from
data.gov.my GTFS, CC BY 4.0) are left out.

Made on each request: it is small, and there is no stored file to keep fresh.
"""

import csv
import io
from datetime import datetime
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db.models import Prefetch, QuerySet
from django.http import HttpResponse

from operation.import_utils import without_suffix
from operation.models import Asset, OsmElement
from operation.schema.scalars import visible_units

ROW_CAP = 50_000  # more than the network can hold; the response says if it cut
MAX_AGE_SECONDS = 24 * 60 * 60
LICENSE = "ODbL-1.0 (https://opendatacommons.org/licenses/odbl/1-0/)"
ATTRIBUTION = "© OpenStreetMap contributors (https://www.openstreetmap.org/copyright)"
COLUMNS = (
    "asset_id",
    "station_code",
    "line",
    "type",
    "floors",
    "floor_labels",
    "platforms",
    "entrance",
    "inside_gates",
    "direction",
    "published_number",
    "osm_ids",
    "source",
    "verified_date",
)
# What a spreadsheet may run as a formula, full-width forms included.
_FORMULA_STARTS = ("=", "+", "-", "@", "＝", "＋", "－", "＠")


def _units() -> QuerySet[Asset]:
    return (
        visible_units()
        .select_related("line", "station")
        .prefetch_related(
            "station__stationline_set",
            Prefetch(
                "osm_elements",
                queryset=OsmElement.objects.filter(rejected=False).order_by(
                    "osm_type", "osm_id"
                ),
                to_attr="published_elements",
            ),
        )
        .order_by("station_id", "asset_type", "pk")
    )


def _either(value: bool | None, yes: str, no: str) -> str:
    return "" if value is None else yes if value else no


def _row(unit: Asset) -> list[str]:
    codes = {
        link.line_id: without_suffix(link.internal_representation)
        for link in unit.station.stationline_set.all()
    }
    # The code on the unit's line, else every code of the station.
    station_code = codes.get(unit.line_id) or ";".join(
        sorted(set(codes.values()) - {""})
    )
    verified = unit.is_verified and unit.verified_at
    return [
        str(unit.pk),
        station_code,
        unit.line.code if unit.line else "",
        str(unit.asset_type),
        ";".join(unit.levels),
        ";".join(unit.floor_labels),
        ";".join(unit.platforms),
        unit.entrance,
        _either(unit.inside_gates, "yes", "no"),
        _either(unit.going_up, "up", "down"),
        unit.officialid or "",
        ";".join(f"{e.osm_type}/{e.osm_id}" for e in unit.published_elements),
        str(unit.source),
        unit.verified_at.date().isoformat() if verified else "",
    ]


def _defused(value: str) -> str:
    """A cell no spreadsheet runs as a formula."""
    if value.startswith(("\t", "\r", "\n")) or value.lstrip().startswith(
        _FORMULA_STARTS
    ):
        return f"'{value}"
    return value


def response() -> HttpResponse:
    units = list(_units()[: ROW_CAP + 1])
    truncated, units = len(units) > ROW_CAP, units[:ROW_CAP]
    generated = datetime.now(ZoneInfo(settings.TIME_ZONE)).replace(microsecond=0)
    source = (
        f"MLPTF station equipment list ({settings.FRONTEND_BASE_URL}) and {ATTRIBUTION}"
    )

    buffer = io.StringIO()
    # A byte order mark for spreadsheets, then the notice inside the file itself: one
    # comment line, without commas so that it stays one cell.
    buffer.write(
        f"\ufeff# source={source}; license={LICENSE}; "
        f"generated_at={generated.isoformat()}; rows={len(units)}\r\n"
    )
    writer = csv.writer(buffer, quoting=csv.QUOTE_ALL, lineterminator="\r\n")
    writer.writerow(COLUMNS)
    writer.writerows([_defused(cell) for cell in _row(unit)] for unit in units)

    result = HttpResponse(
        buffer.getvalue().encode(), content_type="text/csv; charset=utf-8"
    )
    result["Content-Disposition"] = (
        f'attachment; filename="mlptf-equipment-{generated:%Y%m%d}.csv"'
    )
    # A day in the reader's own browser. `private`: no shared cache (the per-site
    # cache included) keeps a copy past a switch-off or a unit being hidden.
    result["Cache-Control"] = f"private, max-age={MAX_AGE_SECONDS}"
    # Header values stay ASCII; the file itself keeps the sign.
    result["X-Export-Source"] = source.replace("©", "(c)")
    result["X-Export-License"] = LICENSE
    result["X-Export-Generated-At"] = generated.isoformat()
    result["X-Export-Row-Count"] = str(len(units))
    if truncated:
        result["X-Export-Truncated"] = "true"
    return result
