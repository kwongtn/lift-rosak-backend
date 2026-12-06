"""Reading an Overpass extract and placing its lifts and escalators at stations
(build notes 11.2). No database here: `import_osm_assets` does the writing.

The data is © OpenStreetMap contributors, ODbL.
"""

import json
import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from django.contrib.gis.geos import (
    GeometryCollection,
    GEOSGeometry,
    LineString,
    MultiLineString,
    MultiPoint,
    MultiPolygon,
    Point,
    Polygon,
)

from operation.enums import AssetType, OsmType
from operation.import_utils import normalise_name, printable, project, split_codes

# Klang Valley. `--fetch` sends exactly this.
QUERY = """[out:json][timeout:120][bbox:2.70,101.30,3.45,101.95];
(
  nwr["railway"~"^(station|halt)$"];
  nwr["public_transport"="station"];
  nwr["railway"="platform"];
  node["railway"~"^(subway_entrance|train_station_entrance)$"];
  nwr["highway"="elevator"];
  way["highway"="steps"]["conveying"~"^(yes|forward|backward|reversible)$"];
);
out meta geom;
"""
MAX_ELEMENTS = 200_000
CHECK_M = 50  # further than this from its station: assigned, and marked for checking
MAX_M = 150  # further than this: not imported
ATTACH_M = 250  # a platform or entrance belongs to a station no further than this

CONVEYING = ("yes", "forward", "backward", "reversible")
ENTRANCES = ("subway_entrance", "train_station_entrance")
RAIL_KINDS = ("subway", "light_rail", "monorail", "train")
NAME_KEYS = ("name", "name:en", "name:ms")
ALIAS_KEYS = ("alt_name", "official_name", "short_name", "full_name")
# "KA05 Segambut": the station code some names start with.
_LEADING_CODE = re.compile(r"^[A-Z]{1,3}\d{1,3}[A-Z]?\s+")

LonLat = tuple[float, float]
Shape = tuple[str, list[LonLat]]  # "point", "line" or "polygon", and its positions
Box = tuple[float, float, float, float]  # xmin, ymin, xmax, ymax
_SINGLE = {"point": Point, "line": LineString, "polygon": Polygon}
_MANY = {"point": MultiPoint, "line": MultiLineString, "polygon": MultiPolygon}


class OsmDataError(ValueError):
    """The extract cannot be used; the message is for whoever runs the import."""


@dataclass
class Element:
    osm_type: str
    osm_id: int
    tags: dict[str, str]
    timestamp: datetime | None  # aware: OpenStreetMap gives UTC
    shapes: list[Shape]

    @property
    def key(self) -> tuple[str, int]:
        return self.osm_type, self.osm_id

    def geometry(self) -> GEOSGeometry:
        """Longitude and latitude, for storing."""
        return _geometry(self.shapes, srid=4326)

    def metric(self) -> GEOSGeometry:
        """Metres, for distances."""
        projected = [
            (kind, [project(*position) for position in positions])
            for kind, positions in self.shapes
        ]
        return _geometry(projected)


def _geometry(shapes: list[Shape], srid: int | None = None) -> GEOSGeometry:
    parts = [
        Point(*positions[0]) if kind == "point" else _SINGLE[kind](positions)
        for kind, positions in shapes
    ]
    if len(parts) == 1:
        geometry = parts[0]
    else:
        kinds = {kind for kind, _ in shapes}
        collection = _MANY[kinds.pop()] if len(kinds) == 1 else GeometryCollection
        geometry = collection(*parts)
    geometry.srid = srid
    return geometry


# --- reading -----------------------------------------------------------------


def parse(data: bytes) -> list[Element]:
    """The elements of an Overpass JSON result, each once. Refuses the whole result
    if anything in it is not what the query asks for."""
    try:
        document = json.loads(data, parse_constant=_refuse_constant)
    except (ValueError, RecursionError):  # not UTF-8 is a ValueError too
        raise OsmDataError("The file is not JSON.") from None
    if not isinstance(document, dict) or not isinstance(document.get("elements"), list):
        raise OsmDataError("This is not an Overpass JSON result: no list of elements.")
    if "remark" in document:
        raise OsmDataError(
            "The result is partial, so nothing was imported. The server said: "
            + printable(document["remark"], 300)
        )
    if len(document["elements"]) > MAX_ELEMENTS:
        raise OsmDataError(f"Too many elements (more than {MAX_ELEMENTS}): refused.")
    elements = (_element(raw, index) for index, raw in enumerate(document["elements"]))
    return list({e.key: e for e in elements if e is not None}.values())


def _refuse_constant(name: str) -> None:
    raise ValueError(name)  # NaN and Infinity are not JSON


def _element(raw: object, index: int) -> Element | None:
    if not isinstance(raw, dict) or raw.get("type") not in OsmType.values:
        raise OsmDataError(f"Element {index} is not an OpenStreetMap element.")
    osm_type, osm_id = raw["type"], raw.get("id")
    if type(osm_id) is not int or not 0 < osm_id < 2**63:
        raise OsmDataError(f"Element {index}: bad id.")
    where = f"{osm_type} {osm_id}"
    tags = raw.get("tags", {})
    if not isinstance(tags, dict) or not all(map(_is_text, [*tags, *tags.values()])):
        raise OsmDataError(f"{where}: bad tags.")
    shapes = _shapes(raw, where)
    if not shapes:
        return None  # a relation of relations: nothing to place
    # Only these: who edited the element (user, uid, changeset) is not kept.
    return Element(
        osm_type, osm_id, tags, _timestamp(raw.get("timestamp"), where), shapes
    )


def _is_text(value: object) -> bool:
    """Text the database takes: no NUL, no lone surrogate."""
    if not isinstance(value, str) or "\x00" in value:
        return False
    try:
        value.encode()
    except UnicodeEncodeError:
        return False
    return True


def _timestamp(value: object, where: str) -> datetime | None:
    if value is None:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        moment = None
    # The years keep the conversion to local time inside what a datetime holds.
    if moment is None or moment.tzinfo is None or not 2000 <= moment.year <= 2100:
        raise OsmDataError(f"{where}: bad timestamp.")
    return moment


def _position(raw: object, where: str) -> LonLat:
    lat, lon = (
        (raw.get("lat"), raw.get("lon")) if isinstance(raw, dict) else (None, None)
    )
    if not (
        type(lat) in (int, float)
        and type(lon) in (int, float)
        and -90 <= lat <= 90
        and -180 <= lon <= 180
    ):
        raise OsmDataError(f"{where}: bad or missing position.")
    return float(lon), float(lat)


def _positions(raw: object, where: str) -> list[LonLat]:
    if not isinstance(raw, list) or not raw:
        raise OsmDataError(f"{where}: bad geometry.")
    return [_position(item, where) for item in raw]


def _shape(positions: list[LonLat]) -> Shape:
    if len(positions) >= 4 and positions[0] == positions[-1]:
        return "polygon", positions
    return ("line" if len(positions) > 1 else "point"), positions


def _shapes(raw: dict, where: str) -> list[Shape]:
    if raw["type"] == OsmType.NODE:
        return [("point", [_position(raw, where)])]
    if raw["type"] == OsmType.WAY:
        if not raw.get("geometry"):
            raise OsmDataError(
                f"{where}: a way without geometry "
                "(the query must end with 'out meta geom')."
            )
        return [_shape(_positions(raw["geometry"], where))]
    return _relation_shapes(raw.get("members"), where)


def _relation_shapes(members: object, where: str) -> list[Shape]:
    """Areas and lines from the member ways (a split outline is joined), points from
    member nodes. "inner" members, which cut holes, are left out."""
    if not isinstance(members, list):
        raise OsmDataError(f"{where}: bad members.")
    shapes: list[Shape] = []
    lines: list[list[LonLat]] = []
    for member in members:
        if not isinstance(member, dict):
            raise OsmDataError(f"{where}: bad members.")
        if member.get("role") == "inner":
            continue
        if "geometry" in member:
            positions = _positions(member["geometry"], where)
            if len(positions) > 1:
                lines.append(positions)
            else:
                shapes.append(("point", positions))
        elif "lat" in member:
            shapes.append(("point", [_position(member, where)]))
    if lines:
        merged = MultiLineString([LineString(line) for line in lines]).merged
        parts = [merged] if merged.geom_type == "LineString" else list(merged)
        shapes += [_shape(list(part.coords)) for part in parts if not part.empty]
    return shapes


# --- what an element is ------------------------------------------------------


def kind_of(tags: dict[str, str]) -> AssetType | None:
    if tags.get("highway") == "elevator":
        return AssetType.LIFT
    if tags.get("highway") == "steps" and tags.get("conveying") in CONVEYING:
        return AssetType.ESCALATOR
    return None


def is_private(tags: dict[str, str]) -> bool:
    return tags.get("access") in ("private", "no")


def _is_station(tags: dict[str, str]) -> bool:
    return (
        tags.get("railway") in ("station", "halt")
        or tags.get("public_transport") == "station"
    )


def _is_rail(tags: dict[str, str]) -> bool:
    return (
        tags.get("railway") in ("station", "halt")
        or tags.get("station") in RAIL_KINDS
        or any(tags.get(key) == "yes" for key in RAIL_KINDS)
    )


def _is_station_part(tags: dict[str, str]) -> bool:
    return tags.get("railway") == "platform" or tags.get("railway") in ENTRANCES


def station_label(element: Element) -> str:
    """For the report: the station's name and code, cleaned."""
    name = element.tags.get("name") or f"{element.osm_type} {element.osm_id}"
    ref = element.tags.get("ref")
    return printable(f"{name} ({ref})" if ref else name)


# --- which station -----------------------------------------------------------


@dataclass
class StationRow:
    """One of our stations, as matching needs it."""

    pk: int
    name: str
    codes: set[str]
    names: set[str]  # normalised: its name and its names on each line
    position: LonLat | None


def _names(tags: dict[str, str], keys: Iterable[str]) -> set[str]:
    """The normalised names under these tags; `alt_name` lists several with ";"."""
    values = (part for key in keys for part in tags.get(key, "").split(";"))
    return {name for name in map(normalise_name, values) if name}


def _agree(first: set[str], second: set[str]) -> bool:
    """Whether some name holds another, spaces ignored."""
    ones = [name.replace(" ", "") for name in first]
    others = [name.replace(" ", "") for name in second]
    return any(one in other or other in one for one in ones for other in others)


def _by_ref(tags: dict[str, str], by_code: dict[str, set[int]]) -> set[int]:
    codes = split_codes(tags.get("ref"))
    return set().union(*(by_code.get(code, set()) for code in codes))


def _named_elsewhere(
    tags: dict[str, str],
    refs: set[int],
    rows: dict[int, StationRow],
    by_name: dict[str, set[int]],
) -> set[int]:
    """The other stations of ours a rail element is named after, although its `ref`
    says `refs`: one of the two tags is wrong. None while a name of it fits a `ref`
    station: "Sentul" fits "Sentul (KTM)", "Kepong Sentral" does not fit "Kepong"."""
    bare = {key: _LEADING_CODE.sub("", value) for key, value in tags.items()}
    theirs = [name.replace(" ", "") for pk in refs for name in rows[pk].names]
    if any(
        name.replace(" ", "") in other
        for name in _names(bare, NAME_KEYS + ALIAS_KEYS)
        for other in theirs
    ):
        return set()
    named = (by_name.get(name, set()) for name in _names(bare, NAME_KEYS))
    return set().union(*named) - refs


def _match_station(
    tags: dict[str, str],
    rows: dict[int, StationRow],
    by_code: dict[str, set[int]],
    by_name: dict[str, set[int]],
) -> set[int]:
    """By `ref`; a rail station also by name, then alias. Bus and ferry stations
    reuse station codes, so there the name has to agree as well."""
    pks = _by_ref(tags, by_code)
    if not _is_rail(tags):
        names = _names(tags, NAME_KEYS + ALIAS_KEYS)
        return {pk for pk in pks if _agree(names, rows[pk].names)}
    if pks:
        return pks
    for keys in (NAME_KEYS, ALIAS_KEYS):
        found = set()
        for name in _names(tags, keys):
            if len(by_name.get(name, ())) == 1:  # two stations' name: no guess
                found |= by_name[name]
        if found:
            return found
    return set()


def _near(first: Box, second: Box, metres: float) -> bool:
    """Cheap: whether the boxes around two shapes come within `metres`."""
    return not (
        first[0] - second[2] > metres
        or second[0] - first[2] > metres
        or first[1] - second[3] > metres
        or second[1] - first[3] > metres
    )


Placed = tuple[GEOSGeometry, Box]


def _part_owners(part: Placed, anchors: list[tuple[Placed, set[int]]]) -> set[int]:
    """The station(s) nearest a platform or entrance, within ATTACH_M. A station
    that is not ours counts, and keeps its own platforms from us."""
    best, owners = float(ATTACH_M), set()
    for (shape, box), pks in anchors:
        if not _near(part[1], box, best):
            continue
        distance = part[0].distance(shape)
        if distance < best:
            best, owners = distance, set(pks)
        elif distance == best:
            owners |= pks
    return owners


def _dispute(
    element: Element, refs: set[int], named: set[int], rows: dict[int, StationRow]
) -> str:
    """For the report."""
    says = [", ".join(sorted(rows[pk].name for pk in pks)) for pks in (refs, named)]
    return printable(
        f"{station_label(element)}: ref says {says[0]}, name says {says[1]}", 200
    )


@dataclass
class Match:
    station: int
    distance: float  # metres
    also: list[int]  # other stations within MAX_M: ambiguous


class StationAreas:
    """Where each station is: its OpenStreetMap station elements, platforms and
    entrances, or, when it has no element (a disputed one does not count), its
    stored position."""

    def __init__(self, elements: list[Element], rows: dict[int, StationRow]) -> None:
        by_code: dict[str, set[int]] = defaultdict(set)
        by_name: dict[str, set[int]] = defaultdict(set)
        for row in rows.values():
            for code in row.codes:
                by_code[code].add(row.pk)
            for name in row.names:
                by_name[name].add(row.pk)

        anchors: list[tuple[Placed, set[int]]] = []
        parts: list[Placed] = []
        matched: set[int] = set()
        self.unmatched: list[Element] = []  # rail stations of the extract not ours
        self.disputed: list[str] = []  # whose `ref` and name say different ones
        for element in elements:
            station = _is_station(element.tags)
            if not station and not _is_station_part(element.tags):
                continue
            shape = element.metric()
            placed = shape, shape.extent
            if not station:
                parts.append(placed)
                continue
            owners = _match_station(element.tags, rows, by_code, by_name)
            if (
                _is_rail(element.tags)
                and (refs := _by_ref(element.tags, by_code))
                and (named := _named_elsewhere(element.tags, refs, rows, by_name))
            ):
                owners = refs | named  # both: what is near is then ambiguous
                self.disputed.append(_dispute(element, refs, named, rows))
            else:  # a disputed one does not stand in for a stored position
                matched |= owners
            if not owners and not _is_rail(element.tags):
                continue
            anchors.append((placed, owners))
            if not owners:
                self.unmatched.append(element)
        for row in rows.values():
            if row.pk not in matched and row.position:
                shape = Point(*project(*row.position))
                anchors.append(((shape, shape.extent), {row.pk}))

        shapes: dict[int, list[Placed]] = defaultdict(list)
        for placed, owners in anchors:
            for pk in owners:
                shapes[pk].append(placed)
        for part in parts:
            for pk in _part_owners(part, anchors):
                shapes[pk].append(part)
        self.shapes = dict(shapes)

    def distance(self, shape: GEOSGeometry, pk: int) -> float | None:
        """Metres to station `pk`; None when nothing says where it is."""
        if not (placed := self.shapes.get(pk)):
            return None
        return min(shape.distance(other) for other, _ in placed)

    def match(self, shape: GEOSGeometry) -> Match | None:
        """The nearest station within MAX_M, and the others within it."""
        box = shape.extent
        found = []
        for pk, placed in self.shapes.items():
            distances = [
                shape.distance(other)
                for other, other_box in placed
                if _near(box, other_box, MAX_M)
            ]
            if distances and min(distances) <= MAX_M:
                found.append((min(distances), pk))
        if not found:
            return None
        found.sort()
        return Match(found[0][1], found[0][0], [pk for _, pk in found[1:]])
