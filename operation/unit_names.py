"""Public names of units that riders add or that are imported (product spec 6.3).

No rider types a name: it is composed from the unit's details, for example
"KJ: Street to ticket level to platform 1A, floors G to 2".
"""

import re
from collections.abc import Collection, Iterable, Sequence

from operation.asset_classes import REGISTRY
from operation.enums import StationLevel
from operation.models import Asset, StationLine

MAX_NAME_LENGTH = 96  # Asset.short_description

# Floors in the order a name lists them, in the words riders see.
LEVEL_WORDS = {
    StationLevel.STREET: "street",
    StationLevel.LINK_BRIDGE: "link bridge",
    StationLevel.CONCOURSE: "ticket level",
    StationLevel.PLATFORM: "platform",
    StationLevel.OTHER: "other level",
}


def _platforms(platforms: Sequence[str]) -> str:
    if len(platforms) == 1:
        return f"platform {platforms[0]}"
    return f"platforms {', '.join(platforms[:-1])} and {platforms[-1]}"


def _cut(name: str, limit: int) -> str:
    return name[:limit].rstrip(" ,")


def compose_unit_name(
    *,
    asset_type: str,
    levels: Iterable[str],
    platforms: Sequence[str],
    entrance: str,
    floor_labels: Sequence[str],
    line_letters: str,
    taken: Collection[str],
) -> str:
    """Line letters, floors (or the class name), platforms, entrance, floor labels.

    `line_letters` is empty unless the station has several lines. `taken` holds
    the names to avoid; an identical name gets " (2)", " (3)" and so on.
    """
    levels = list(levels)
    floors = [word for level, word in LEVEL_WORDS.items() if level in levels]
    if platforms and StationLevel.PLATFORM in levels:
        floors[floors.index("platform")] = _platforms(platforms)
        platforms = ()

    if floors:
        floor_text = " to ".join(floors)
        parts = [floor_text[0].upper() + floor_text[1:]]
    else:
        parts = [REGISTRY[asset_type].label]
    if platforms:
        parts.append(_platforms(platforms))
    if entrance:
        parts.append(f"entrance {entrance}")
    if floor_labels:
        word = "floors" if len(floor_labels) > 1 else "floor"
        parts.append(f"{word} {' to '.join(floor_labels)}")

    name = ", ".join(parts)
    if line_letters:
        name = f"{line_letters}: {name}"

    candidate, number = _cut(name, MAX_NAME_LENGTH), 2
    while candidate in taken:
        suffix = f" ({number})"
        candidate = _cut(name, MAX_NAME_LENGTH - len(suffix)) + suffix
        number += 1
    return candidate


def unit_name_for(asset: Asset) -> str:
    """The composed name of `asset` at its station (sync ORM, two queries).

    Line letters are the leading letters of the station's `internal_representation`
    on the unit's line ("KJ15" gives "KJ"). Names of the other units of the same
    class at the station, hidden ones included, are avoided.
    """
    station_lines = dict(
        StationLine.objects.filter(station_id=asset.station_id).values_list(
            "line_id", "internal_representation"
        )
    )
    line_letters = ""
    if len(station_lines) > 1:
        code = station_lines.get(asset.line_id) or ""
        if match := re.match(r"[A-Z]+", code.upper()):
            line_letters = match.group()

    taken = set(
        Asset.objects.filter(station_id=asset.station_id, asset_type=asset.asset_type)
        .exclude(pk=asset.pk)
        .values_list("short_description", flat=True)
    )
    return compose_unit_name(
        asset_type=asset.asset_type,
        levels=asset.levels,
        platforms=asset.platforms,
        entrance=asset.entrance,
        floor_labels=asset.floor_labels,
        line_letters=line_letters,
        taken=taken,
    )
