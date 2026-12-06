"""Merging a unit keeps the OpenStreetMap elements linked to it (build notes 5.2)."""

from django.contrib.gis.geos import Point

from operation.enums import AssetSource, AssetType, OsmType
from operation.models import OsmElement
from reporting.services import faults
from reporting.test_fault_services import FaultTestCase, make_unit


class MergeOsmLinkTests(FaultTestCase):
    def test_links_move_to_the_unit_that_stays(self):
        source = make_unit(self.station, source=AssetSource.OSM, is_verified=False)
        element = OsmElement.objects.create(
            osm_type=OsmType.NODE,
            osm_id=1,
            kind=AssetType.LIFT,
            geom=Point(101.6, 3.1, srid=4326),
            station=self.station,
            asset=source,
        )

        faults.merge_units(source.pk, self.lift.pk)

        element.refresh_from_db()
        self.assertEqual(element.asset, self.lift)
