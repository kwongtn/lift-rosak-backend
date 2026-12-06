"""Fill empty `Station.location` from data.gov.my GTFS static (CC BY 4.0).

Station positions are needed to place OpenStreetMap equipment at stations
(`import_osm_assets`). A person runs this; there is no schedule. It never
overwrites a position, and it leaves a station empty rather than use a doubtful
one. GTFS coordinates stay out of the equipment download (it is ODbL).

    python manage.py import_station_locations --fetch --dry-run
    python manage.py import_station_locations --file rapid.zip --file ktmb.zip
"""

import csv
import io
import math
import os
import zipfile
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from django.contrib.gis.geos import Point
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import transaction
from django.utils import timezone

from operation.import_utils import (
    download,
    normalise_name,
    printable,
    project,
    read_file,
    split_codes,
)
from operation.models import Station, StationLine

FEEDS = (
    "https://api.data.gov.my/gtfs-static/prasarana?category=rapid-rail-kl",
    "https://api.data.gov.my/gtfs-static/ktmb",
)
MAX_ZIP_BYTES = 20 * 1024 * 1024
MAX_STOPS_BYTES = 5 * 1024 * 1024  # stops.txt, unpacked
# Other methods unpack without a size bound.
SAFE_COMPRESSION = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
MALAYSIA_LAT, MALAYSIA_LON = (0.8, 7.5), (99.5, 119.5)
MAX_SPREAD_M = 500  # one station's stops further apart than this: check by hand

LonLat = tuple[float, float]


@dataclass(frozen=True)
class Stop:
    code: str
    name: str
    point: LonLat  # rounded to 6 decimals, so equal coordinates compare equal


@dataclass
class StationRow:
    name: str
    position: LonLat | None
    codes: set[str]


def read_stops(data: bytes, source: str) -> tuple[list[Stop], int]:
    """The stops and stations of a GTFS ZIP, and how many had no position."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            members = [
                info
                for info in archive.infolist()
                if info.filename.split("/")[-1] == "stops.txt"
                and not info.filename.startswith("__MACOSX/")
            ]
            raw = None
            if len(members) == 1 and members[0].compress_type in SAFE_COMPRESSION:
                with archive.open(members[0]) as handle:
                    raw = handle.read(MAX_STOPS_BYTES + 1)
    # zipfile and its decompressors raise many types on a damaged file
    except Exception:
        raise CommandError(f"{source} is not a readable ZIP file.") from None
    if len(members) != 1:
        raise CommandError(f"{source}: expected one stops.txt, found {len(members)}.")
    if raw is None:
        raise CommandError(f"{source}: stops.txt uses an unsupported ZIP compression.")
    if len(raw) > MAX_STOPS_BYTES:
        raise CommandError(
            f"{source}: stops.txt is larger than {MAX_STOPS_BYTES} bytes: refused."
        )
    try:
        text = raw.decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(text, newline=""))
        missing = [
            column
            for column in ("stop_id", "stop_lat", "stop_lon")
            if column not in (reader.fieldnames or ())
        ]
        if missing:
            raise CommandError(
                f"{source}: stops.txt has no column {', '.join(missing)}."
            )
        return _stops(reader, source)
    except UnicodeDecodeError:
        raise CommandError(f"{source}: stops.txt is not UTF-8.") from None
    except csv.Error as exc:
        raise CommandError(f"{source}: stops.txt: {exc}") from None


def _stops(reader: csv.DictReader, source: str) -> tuple[list[Stop], int]:
    stops, blank = [], 0
    for number, row in enumerate(reader, start=2):
        # 0 stop, 1 station; entrances, generic nodes and boarding areas are not.
        if (row.get("location_type") or "0").strip() not in ("0", "1"):
            continue
        lat_text = (row.get("stop_lat") or "").strip()
        lon_text = (row.get("stop_lon") or "").strip()
        if not lat_text or not lon_text:
            blank += 1
            continue
        try:
            lat, lon = float(lat_text), float(lon_text)
        except ValueError:
            lat = lon = math.nan
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):  # False for NaN too
            raise CommandError(f"{source}: stops.txt row {number}: bad position.")
        code = (row.get("stop_code") or row.get("stop_id") or "").strip()
        name = (row.get("stop_name") or "").strip()
        stops.append(Stop(code, name, (round(lon, 6), round(lat, 6))))
    return stops, blank


def _stations() -> dict[int, StationRow]:
    stations = {
        station.pk: StationRow(
            station.display_name,
            (round(station.location.x, 6), round(station.location.y, 6))
            if station.location
            else None,
            set(),
        )
        for station in Station.objects.all()
    }
    for pk, code in StationLine.objects.values_list(
        "station_id", "internal_representation"
    ):
        stations[pk].codes |= split_codes(code)
    return stations


def _label(stop: Stop) -> str:
    return f"{printable(stop.code, 20)} {printable(stop.name)}".strip()


@dataclass
class Plan:
    fills: dict[int, LonLat]
    matched: set[int]  # stations some stop belongs to
    unmatched: list[Stop]
    problems: list[str]  # to check by hand


def plan(stops: list[Stop], stations: dict[int, StationRow]) -> Plan:
    """What to fill: each empty station's position from its stops, unless doubtful."""
    index: dict[str, set[int]] = defaultdict(set)
    for pk, station in stations.items():
        for code in station.codes:
            index[code].add(pk)
    result = Plan({}, set(), [], [])
    located: list[tuple[Stop, int | None]] = []
    for stop in stops:
        pks = set().union(*(index.get(code, set()) for code in split_codes(stop.code)))
        if len(pks) > 1:
            names = ", ".join(sorted(stations[pk].name for pk in pks))
            result.problems.append(
                f"{_label(stop)}: the code belongs to several stations ({names})."
            )
        elif not pks:
            result.unmatched.append(stop)
        pk = pks.pop() if len(pks) == 1 else None
        located.append((stop, pk))
        if pk is not None:
            result.matched.add(pk)

    shared = _shared_points(located, stations, result.problems)
    candidates = _candidates(located, stations, shared, result.problems)
    for pk, points in candidates.items():
        # the diagonal of the box around them: one pass, never less than the spread
        xs, ys = zip(*(project(*point) for point in points))
        spread = math.hypot(max(xs) - min(xs), max(ys) - min(ys))
        if spread > MAX_SPREAD_M:
            result.problems.append(
                f"{stations[pk].name}: its stops are {spread:.0f} m apart."
            )
            continue
        result.fills[pk] = (
            round(sum(lon for lon, _ in points) / len(points), 6),
            round(sum(lat for _, lat in points) / len(points), 6),
        )
    return result


def _shared_points(
    located: list[tuple[Stop, int | None]],
    stations: dict[int, StationRow],
    problems: list[str],
) -> set[LonLat]:
    """Coordinates the feeds give to two stations: one of them is wrong."""
    at: dict[LonLat, list[tuple[Stop, int | None]]] = defaultdict(list)
    for stop, pk in located:
        at[stop.point].append((stop, pk))
    shared = set()
    for point, group in at.items():
        owners = {pk for _, pk in group if pk is not None}
        # An unlisted stop of another name counts as another station.
        names = {normalise_name(stop.name) for stop, _ in group}
        unlisted = any(pk is None for _, pk in group)
        if owners and (len(owners) > 1 or (unlisted and len(names) > 1)):
            shared.add(point)
            who = ", ".join(
                sorted(
                    {
                        _label(stop) if pk is None else stations[pk].name
                        for stop, pk in group
                    }
                )
            )
            problems.append(f"{who}: same coordinates ({point[1]}, {point[0]}).")
    return shared


def _candidates(
    located: list[tuple[Stop, int | None]],
    stations: dict[int, StationRow],
    shared: set[LonLat],
    problems: list[str],
) -> dict[int, set[LonLat]]:
    """The usable positions of each station that has none yet."""
    taken = {s.position: pk for pk, s in stations.items() if s.position}
    candidates: dict[int, set[LonLat]] = defaultdict(set)
    for stop, pk in located:
        if pk is None:
            continue
        lon, lat = stop.point
        if not (
            MALAYSIA_LAT[0] <= lat <= MALAYSIA_LAT[1]
            and MALAYSIA_LON[0] <= lon <= MALAYSIA_LON[1]
        ):
            problems.append(
                f"{stations[pk].name}: {_label(stop)} is far from Malaysia "
                f"({lat}, {lon})."
            )
        elif stop.point in shared or stations[pk].position:
            continue
        elif (other := taken.get(stop.point)) is not None:
            problems.append(
                f"{stations[pk].name}: {stations[other].name} already has exactly "
                f"these coordinates ({lat}, {lon})."
            )
        else:
            candidates[pk].add(stop.point)
    return candidates


def _count(number: int, one: str, many: str) -> str:
    return f"{number} {one if number == 1 else many}"


class Command(BaseCommand):
    help = (
        "Fill empty station positions from data.gov.my GTFS static (CC BY 4.0). "
        "Never overwrites a position."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        source = parser.add_mutually_exclusive_group(required=True)
        source.add_argument(
            "--file",
            action="append",
            help="A GTFS ZIP file. Give it twice for two feeds.",
        )
        source.add_argument(
            "--fetch",
            action="store_true",
            help="Download the rapid-rail-kl and ktmb feeds from data.gov.my.",
        )
        parser.add_argument(
            "--dry-run", action="store_true", help="Report only; write nothing."
        )

    def handle(self, *args: Any, **options: Any) -> None:
        if options["fetch"]:
            feeds = [(url, download(url, MAX_ZIP_BYTES)) for url in FEEDS]
        else:
            feeds = [
                (os.path.basename(path), read_file(path, MAX_ZIP_BYTES))
                for path in options["file"]
            ]
        stops, blank = [], 0
        for source, data in feeds:
            found, without = read_stops(data, source)
            self.stdout.write(f"Read {len(found)} stops from {source}.")
            stops += found
            blank += without

        dry_run = options["dry_run"]
        with transaction.atomic():
            stations = _stations()
            result = plan(stops, stations)
            filled = [
                pk
                for pk, (lon, lat) in result.fills.items()
                # the filter keeps a position set meanwhile from being overwritten
                if Station.objects.filter(pk=pk, location__isnull=True).update(
                    location=Point(lon, lat, srid=4326), modified=timezone.now()
                )
            ]
            if dry_run:
                transaction.set_rollback(True)
        self._report(stations, result, filled, blank, dry_run)

    def _report(
        self,
        stations: dict[int, StationRow],
        result: Plan,
        filled: list[int],
        blank: int,
        dry_run: bool,
    ) -> None:
        write = self.stdout.write
        verb = "Would fill" if dry_run else "Filled"
        write(f"{verb} {_count(len(filled), 'station position', 'station positions')}:")
        for pk in sorted(filled, key=lambda pk: stations[pk].name):
            lon, lat = result.fills[pk]
            write(f"  {stations[pk].name}: {lat}, {lon}")
        already = sum(1 for pk in result.matched if stations[pk].position)
        write(
            f"{_count(already, 'station', 'stations')} already had a position: "
            "not changed."
        )
        if blank:
            write(f"{_count(blank, 'stop', 'stops')} without a position.")
        if result.unmatched:
            write(
                f"{_count(len(result.unmatched), 'stop matches', 'stops match')} "
                "no station code:"
            )
            for stop in result.unmatched:
                write(f"  {_label(stop)}")
        if result.problems:
            write("Check these by hand; their doubtful positions were not used:")
            for problem in dict.fromkeys(result.problems):
                write(f"  {problem}")
        empty = sorted(
            station.name
            for pk, station in stations.items()
            if not station.position and pk not in filled
        )
        if empty:
            has = "station still has" if len(empty) == 1 else "stations still have"
            write(f"{len(empty)} {has} no position: {', '.join(empty)}")
        if dry_run:
            write("Dry run: nothing was written.")
