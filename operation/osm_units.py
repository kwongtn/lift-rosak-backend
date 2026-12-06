"""A moderator's decisions on an `OsmElement`, for the Django admin: make it a unit,
link it to one, unlink it or reject it. No listed unit is ever changed.

Writes run like the unit writes of `reporting.services.faults`, under its locks
(function-local imports: operation -> reporting, admin only).
"""

from collections.abc import Callable
from typing import TypeVar

from django.db import transaction

from operation import osm
from operation.enums import AssetSource, AssetStatus
from operation.models import Asset, OsmElement
from operation.unit_names import unit_name_for

R = TypeVar("R")


class Refused(ValueError):
    """Why nothing was done, for the moderator."""


def _write(change: Callable[[], R]) -> R:
    """`change` in one transaction, with cachalot off."""
    from reporting.services import faults

    @faults.fresh_reads
    def run() -> R:
        with transaction.atomic():
            return change()

    return run()


def _element(pk: int) -> OsmElement:
    element = OsmElement.objects.select_for_update().filter(pk=pk).first()
    if element is None:
        raise Refused("It no longer exists.")
    return element


def _undecided(element: OsmElement) -> None:
    if element.asset_id is not None:
        raise Refused("It is already linked to a unit.")
    if element.rejected:
        raise Refused("It was rejected.")
    if element.ambiguous:
        raise Refused("It is ambiguous: open it and check its station first.")


def _link(element: OsmElement, unit: Asset) -> None:
    element.asset = unit
    element.needs_check, element.match_note = False, ""  # a person has decided
    element.save(update_fields=["asset", "needs_check", "match_note", "modified"])


def create_unit(element_pk: int) -> Asset:
    """A new unverified `source=OSM` unit at the element's station, linked to it.
    Only the class is taken from the element: a moderator adds the details."""
    from reporting.services import faults

    def change() -> Asset:
        element = _element(element_pk)
        _undecided(element)
        if osm.is_private(element.tags):  # a unit is public; linking one is fine
            raise Refused("OpenStreetMap tags it private or no access.")
        faults.lock_station_class(element.station_id, element.kind)
        unit = Asset(
            station_id=element.station_id,
            asset_type=element.kind,
            status=AssetStatus.IN_OPERATION,
            source=AssetSource.OSM,
            is_verified=False,
        )
        unit.short_description = unit_name_for(unit)
        unit.save()
        _link(element, unit)
        return unit

    return _write(change)


def link_element(element_pk: int, asset_pk: int) -> None:
    from reporting.services import faults

    def change() -> None:
        faults.lock_unit(None, asset_pk)  # before the row, as a merge takes them
        element = _element(element_pk)
        _undecided(element)
        unit = Asset.objects.filter(
            pk=asset_pk, station_id=element.station_id, asset_type=element.kind
        ).first()
        if unit is None:
            raise Refused("That is not a unit of this class at its station.")
        _link(element, unit)

    _write(change)


def unlink_element(element_pk: int) -> None:
    """Takes a link back. The unit stays as it is."""

    def change() -> None:
        element = _element(element_pk)
        if element.asset_id is None:
            raise Refused("It is not linked to a unit.")
        element.asset = None
        element.save(update_fields=["asset", "modified"])

    _write(change)


def reject_element(element_pk: int) -> None:
    def change() -> None:
        element = _element(element_pk)
        if element.asset_id is not None:
            raise Refused("Unlink it first.")
        if element.rejected:
            raise Refused("It was rejected already.")
        element.rejected = True
        element.save(update_fields=["rejected", "modified"])

    _write(change)
