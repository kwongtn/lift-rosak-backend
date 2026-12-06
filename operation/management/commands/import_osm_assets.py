"""Hold OpenStreetMap lifts and escalators for a moderator (build notes 11.2).

A person runs this now and then: there is no schedule. It writes only
`OsmElement`, updates by OpenStreetMap id and never deletes. A moderator then
makes each row into a unit, links it to one, or rejects it in the Django admin.

Run `import_station_locations` first: a station that has neither an
OpenStreetMap element nor a stored position gets nothing.

    python manage.py import_osm_assets --file extract.json --dry-run
    python manage.py import_osm_assets --fetch --overpass-url <server> --dry-run

An extract file is the Overpass JSON result of `operation.osm.QUERY`.
"""

from collections import Counter
from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import transaction
from django.utils import timezone

from operation import osm
from operation.enums import AssetType
from operation.import_utils import (
    download,
    normalise_name,
    printable,
    read_file,
    split_codes,
)
from operation.models import OsmElement, Station, StationLine

# Parsing takes about 25 times the file's size in memory; the Klang Valley is 1 MB.
MAX_BYTES = 10 * 1024 * 1024


def _station_rows() -> dict[int, osm.StationRow]:
    rows = {
        station.pk: osm.StationRow(
            station.pk,
            station.display_name,
            set(),
            {normalise_name(station.display_name)},
            (station.location.x, station.location.y) if station.location else None,
        )
        for station in Station.objects.all()
    }
    for pk, code, name in StationLine.objects.values_list(
        "station_id", "internal_representation", "display_name"
    ):
        rows[pk].codes |= split_codes(code)
        rows[pk].names.add(normalise_name(name))
    for row in rows.values():
        row.names.discard("")
    return rows


def _set_source(row: OsmElement, element: osm.Element) -> None:
    """What OpenStreetMap says: refreshed by every run."""
    row.tags = element.tags
    row.geom = element.geometry()
    row.osm_timestamp = (
        timezone.make_naive(element.timestamp) if element.timestamp else None
    )


def _set_match(
    row: OsmElement, match: osm.Match, rows: dict[int, osm.StationRow]
) -> None:
    row.station_id = match.station
    row.match_distance_m = round(match.distance, 1)
    row.needs_check = match.distance > osm.CHECK_M
    row.ambiguous = bool(match.also)
    notes = []
    if row.needs_check:
        notes.append(f"{osm.CHECK_M} to {osm.MAX_M} m from the station.")
    if match.also:
        others = ", ".join(rows[pk].name for pk in match.also)
        notes.append(f"Also within {osm.MAX_M} m: {others}.")
    row.match_note = printable(" ".join(notes), 255)


def _refresh(
    row: OsmElement,
    element: osm.Element,
    areas: osm.StationAreas,
    rows: dict[int, osm.StationRow],
) -> None:
    """An element seen before. What a person decided (the unit, a rejection, a
    confirmed station) stays; whatever no longer fits is marked for checking."""
    _set_source(row, element)
    kind, shape = osm.kind_of(element.tags), element.metric()
    private = osm.is_private(element.tags)
    match = None if private else areas.match(shape)
    problems = []
    if private:
        problems.append("Now access=private or access=no in OpenStreetMap.")
    if row.asset_id is None:
        row.kind = kind
    elif row.kind != kind:
        problems.append(f"OpenStreetMap now tags it: {kind.label.lower()}.")

    if row.asset_id is None and not row.station_confirmed and match is not None:
        _set_match(row, match, rows)
        return
    distance = areas.distance(shape, row.station_id)
    # A station a person confirmed may be far off or unplaced: that is settled.
    if not row.station_confirmed:
        if distance is None:
            problems.append("Nothing says where its station is any more.")
        elif distance > osm.MAX_M:
            problems.append(f"Now more than {osm.MAX_M} m from its station.")
    row.match_distance_m = None if distance is None else round(distance, 1)
    row.needs_check = bool(problems)
    row.ambiguous = False
    row.match_note = printable(" ".join(problems), 255)


def _values(row: OsmElement) -> tuple:
    """What an import may change, to tell an update from no change."""
    return (
        row.kind,
        row.tags,
        bytes(row.geom.ewkb),
        row.osm_timestamp,
        row.station_id,
        row.match_distance_m,
        row.needs_check,
        row.ambiguous,
        row.match_note,
    )


def _store(
    elements: list[osm.Element],
    areas: osm.StationAreas,
    rows: dict[int, osm.StationRow],
) -> tuple[Counter, list[str], list[str]]:
    """Writes the lifts and escalators. Also answers the stored elements this file
    no longer has, and those it no longer tags as one: both are left as they are."""
    existing = {
        (str(row.osm_type), row.osm_id): row
        for row in OsmElement.objects.select_for_update()
    }
    counts: Counter = Counter()
    retagged: list[str] = []
    for element in elements:
        if (kind := osm.kind_of(element.tags)) is None:
            if stored := existing.pop(element.key, None):
                retagged.append(str(stored))
            continue  # else a station, platform or entrance
        counts[kind] += 1
        row = existing.pop(element.key, None)
        if row is None:
            private = osm.is_private(element.tags)
            match = None if private else areas.match(element.metric())
            if match is None:
                counts["private" if private else "far"] += 1
                continue
            row = OsmElement(
                osm_type=element.osm_type, osm_id=element.osm_id, kind=kind
            )
            _set_source(row, element)
            _set_match(row, match, rows)
            row.save()
            counts["added"] += 1
        else:
            before = _values(row)
            _refresh(row, element, areas, rows)
            if _values(row) == before:
                counts["unchanged"] += 1
            else:
                row.save()
                counts["updated"] += 1
        counts["check"] += row.needs_check
        counts["ambiguous"] += row.ambiguous
    gone = [str(existing[key]) for key in sorted(existing)]  # never deleted
    return counts, gone, retagged


class Command(BaseCommand):
    help = (
        "Hold the lifts and escalators of an OpenStreetMap extract for a moderator. "
        "Writes only OsmElement; never deletes."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        source = parser.add_mutually_exclusive_group(required=True)
        source.add_argument(
            "--file", help="An Overpass JSON result of the query in operation/osm.py."
        )
        source.add_argument(
            "--fetch", action="store_true", help="Run that query on --overpass-url."
        )
        parser.add_argument(
            "--overpass-url",
            help=(
                "An Overpass API interpreter URL. There is no default: do not use "
                "the main public server (overpass-api.de) from a command."
            ),
        )
        parser.add_argument(
            "--dry-run", action="store_true", help="Report only; write nothing."
        )

    def handle(self, *args: Any, **options: Any) -> None:
        try:
            elements = osm.parse(self._read(options))
        except osm.OsmDataError as exc:
            raise CommandError(str(exc)) from None
        dry_run = options["dry_run"]
        with transaction.atomic():
            rows = _station_rows()
            areas = osm.StationAreas(elements, rows)
            counts, gone, retagged = _store(elements, areas, rows)
            if dry_run:
                transaction.set_rollback(True)
        self._report(counts, areas, gone, retagged, dry_run)

    def _read(self, options: dict[str, Any]) -> bytes:
        if options["file"]:
            return read_file(options["file"], MAX_BYTES)
        if not options["overpass_url"]:
            raise CommandError(
                "--fetch needs --overpass-url: there is no default server."
            )
        return download(
            options["overpass_url"],
            MAX_BYTES,
            form={"data": osm.QUERY},
            timeout=(10, 200),
        )

    def _report(
        self,
        counts: Counter,
        areas: osm.StationAreas,
        gone: list[str],
        retagged: list[str],
        dry_run: bool,
    ) -> None:
        write = self.stdout.write
        write(
            f"{counts[AssetType.LIFT]} lifts and {counts[AssetType.ESCALATOR]} "
            "escalators in the extract."
        )
        added, updated = (
            ("Would add", "would update") if dry_run else ("Added", "updated")
        )
        write(
            f"{added} {counts['added']}, {updated} {counts['updated']}, "
            f"unchanged {counts['unchanged']}."
        )
        write(
            f"Not imported: {counts['far']} more than {osm.MAX_M} m from any station, "
            f"{counts['private']} private or no access."
        )
        write(
            f"Marked for checking: {counts['check']}. "
            f"Ambiguous between stations: {counts['ambiguous']}."
        )
        for stored, why in (
            (gone, "not in this file"),
            (retagged, "no longer tagged as a lift or escalator"),
        ):
            if stored:
                noun = (
                    "stored element is" if len(stored) == 1 else "stored elements are"
                )
                write(
                    f"{len(stored)} {noun} {why}, kept as before: {', '.join(stored)}."
                )
        if gone:
            write(
                "Not in this file: deleted from OpenStreetMap, retagged so that the "
                "query no longer returns it, or outside the extract."
            )
        if areas.disputed:
            write("Stations whose ref and name disagree (what is near is ambiguous):")
            for line in sorted(set(areas.disputed)):
                write(f"  {line}")
        if areas.unmatched:
            write("Rail stations in the extract that match no station here:")
            for label in sorted(set(map(osm.station_label, areas.unmatched))):
                write(f"  {label}")
        if dry_run:
            write("Dry run: nothing was written.")
