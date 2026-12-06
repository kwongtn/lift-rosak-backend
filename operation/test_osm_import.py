"""`import_osm_assets`: OpenStreetMap lifts and escalators into a holding table
(build notes 11.2).

Every extract here is synthetic: nothing is copied from OpenStreetMap.
"""

import io
import json
import math
import tempfile
from datetime import datetime
from pathlib import Path
from unittest import mock

from django.contrib.gis.geos import Point
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from operation.enums import AssetStatus, AssetType
from operation.models import Asset, Line, OsmElement, Station, StationLine
from operation.test_station_locations import FakeResponse

COMMAND = "operation.management.commands.import_osm_assets"

LAT, LON = 3.0, 101.5
# Metres per degree around 4 degrees north, as the importer measures them.
M_LAT = 110_574.0
M_LON = 111_320.0 * math.cos(math.radians(4.0))


def at(east: float = 0, north: float = 0) -> dict:
    """The position this many metres from the test origin."""
    return {"lat": LAT + north / M_LAT, "lon": LON + east / M_LON}


def point(east: float = 0, north: float = 0) -> Point:
    return Point(at(east, north)["lon"], at(east, north)["lat"], srid=4326)


def node(osm_id: int, tags: dict, east: float = 0, north: float = 0, **extra) -> dict:
    return {
        "type": "node",
        "id": osm_id,
        "timestamp": "2026-01-01T00:00:00Z",
        "tags": tags,
        **at(east, north),
        **extra,
    }


def way(osm_id: int, tags: dict, points: list, **extra) -> dict:
    return {
        "type": "way",
        "id": osm_id,
        "timestamp": "2026-01-01T00:00:00Z",
        "tags": tags,
        "geometry": [at(*p) for p in points],
        **extra,
    }


def member(role: str, points: list) -> dict:
    return {"type": "way", "ref": 1, "role": role, "geometry": [at(*p) for p in points]}


def relation(osm_id: int, tags: dict, members: list) -> dict:
    return {"type": "relation", "id": osm_id, "tags": tags, "members": members}


def lift(osm_id: int, east: float = 0, north: float = 0, **tags) -> dict:
    return node(osm_id, {"highway": "elevator", **tags}, east, north)


def escalator(osm_id: int, points: list, conveying: str = "yes", **tags) -> dict:
    return way(osm_id, {"highway": "steps", "conveying": conveying, **tags}, points)


def station_node(
    osm_id: int, name: str, ref: str | None = None, east: float = 0, **tags
) -> dict:
    tags = {"railway": "station", "name": name, **tags}
    if ref:
        tags["ref"] = ref
    return node(osm_id, tags, east)


def extract(*elements, **extra) -> bytes:
    return json.dumps({"version": 0.6, "elements": list(elements), **extra}).encode()


class OsmImportTestCase(TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.lines = 0

    def station(
        self, name: str, code: str | None = None, alias: str | None = None, **fields
    ) -> Station:
        station = Station.objects.create(display_name=name, **fields)
        if code or alias:
            self.lines += 1
            line = Line.objects.create(
                code=f"T{self.lines}",
                display_name=f"Test line {self.lines}",
                display_color="#000000",
            )
            StationLine.objects.create(
                station=station,
                line=line,
                display_name=alias or name,
                internal_representation=code,
                override_internal_representation_constraint=True,
            )
        return station

    def run_import(self, data: bytes, **options) -> str:
        path = self.directory / "extract.json"
        path.write_bytes(data)
        out = io.StringIO()
        call_command("import_osm_assets", f"--file={path}", stdout=out, **options)
        return out.getvalue()

    def element(self, osm_id: int, osm_type: str = "node") -> OsmElement:
        return OsmElement.objects.get(osm_id=osm_id, osm_type=osm_type)

    def ids(self) -> set[int]:
        return set(OsmElement.objects.values_list("osm_id", flat=True))


class StationMatchingTests(OsmImportTestCase):
    def test_by_ref_without_leading_zeros_split_on_semicolons(self):
        alpha = self.station("Alpha", "XA01")

        self.run_import(
            extract(station_node(1, "Something else", ref="xz9; XA1"), lift(2, east=10))
        )

        self.assertEqual(self.element(2).station, alpha)

    def test_by_name_when_no_ref_matches(self):
        alpha = self.station("Alpha Central", "XA1")

        self.run_import(extract(station_node(1, "ALPHA-CENTRAL"), lift(2, east=10)))

        self.assertEqual(self.element(2).station, alpha)

    def test_by_alias(self):
        # OpenStreetMap's alt_name, and our line-specific station name.
        alpha = self.station("Alpha", "XA1")
        bravo = self.station("Bravo", "XB1", alias="Bravo Interchange")

        self.run_import(
            extract(
                station_node(1, "Stesen Lain", alt_name="Alpha;Other"),
                station_node(3, "Bravo Interchange", east=1000),
                lift(2, east=10),
                lift(4, east=1010),
            )
        )

        self.assertEqual(self.element(2).station, alpha)
        self.assertEqual(self.element(4).station, bravo)

    def test_a_name_two_stations_use_is_not_guessed(self):
        self.station("Alpha", "XA1", alias="Central")
        self.station("Bravo", "XB1", alias="Central")

        self.run_import(extract(station_node(1, "Central"), lift(2, east=10)))

        self.assertEqual(self.ids(), set())

    def test_a_bus_station_needs_its_name_to_agree_as_well_as_its_code(self):
        # Bus stop references reuse station codes.
        self.station("Alpha", "XA1")
        bravo = self.station("Bravo Sentral", "XB1")

        def bus_station(osm_id, ref, name, east):
            tags = {
                "public_transport": "station",
                "amenity": "bus_station",
                "ref": ref,
                "name": name,
            }
            return node(osm_id, tags, east)

        self.run_import(
            extract(
                bus_station(1, "XA1", "Somewhere Else", 0),
                bus_station(2, "XB1", "BravoSentral BRT", 1000),
                lift(3, east=10),
                lift(4, east=1010),
            )
        )

        self.assertEqual(self.ids(), {4})
        self.assertEqual(self.element(4).station, bravo)

    def test_only_rail_stations_are_matched_by_name(self):
        self.station("Alpha", "XA1")
        ferry = {"public_transport": "station", "name": "Alpha"}

        self.run_import(extract(node(1, ferry), lift(2, east=10)))

        self.assertEqual(self.ids(), set())

    def test_a_name_that_says_another_station_than_the_ref_is_ambiguous(self):
        # One of the two tags is wrong: what is near goes to a person.
        kepong = self.station("Kepong", "XK6")
        self.station("Segambut", "XK5")

        out = self.run_import(
            extract(
                station_node(1, "XK6 Kepong", ref="XK6", east=3000),
                station_node(2, "XK5 Segambut", ref="XK6"),
                lift(3, east=10),
                lift(4, east=3010),
            )
        )

        near = self.element(3)
        self.assertEqual((near.station, near.ambiguous), (kepong, True))
        self.assertIn("Segambut", near.match_note)
        far = self.element(4)  # beside the well tagged one
        self.assertEqual((far.station, far.ambiguous), (kepong, False))
        self.assertIn("XK5 Segambut (XK6): ref says Kepong, name says Segambut", out)

    def test_a_name_that_fits_the_ref_station_is_no_dispute(self):
        ktm = self.station("Sentul (KTM)", "XC1")
        self.station("Sentul", "XR1")  # another station has the short name
        sentral = self.station("Sentral", "XS1", alias="Museum")  # its name on a line
        self.station("Museum")

        out = self.run_import(
            extract(
                station_node(1, "XC1 Sentul", ref="XC1"),
                station_node(2, "XS1 Museum", ref="XS1", east=1000),
                lift(3, east=10),
                lift(4, east=1010),
            )
        )

        for osm_id, station in ((3, ktm), (4, sentral)):
            element = self.element(osm_id)
            self.assertEqual((element.station, element.ambiguous), (station, False))
        self.assertNotIn("ref says", out)

    def test_a_longer_name_than_the_ref_stations_is_a_dispute(self):
        self.station("Kepong", "XK1")
        self.station("Kepong Sentral", "XK2")

        self.run_import(
            extract(
                station_node(1, "Kepong Sentral", ref="XK1"),
                lift(2, east=10),
            )
        )

        self.assertTrue(self.element(2).ambiguous)

    def test_a_disputed_element_does_not_replace_a_stored_position(self):
        # Which tag is wrong is unknown, so neither station loses its position.
        kepong = self.station("Kepong", "XK6", location=point(east=1000))
        segambut = self.station("Segambut", "XK5", location=point(east=3000))

        self.run_import(
            extract(
                station_node(1, "Segambut", ref="XK6"),
                lift(2, east=1010),
                lift(3, east=3010),
            )
        )

        self.assertEqual(self.ids(), {2, 3})
        self.assertEqual(self.element(2).station, kepong)
        self.assertEqual(self.element(3).station, segambut)

    def test_reports_rail_stations_that_match_none(self):
        out = self.run_import(extract(station_node(1, "Zu\x1b[31mlu", ref="XZ9")))

        self.assertIn("match no station here", out)
        self.assertIn("(XZ9)", out)
        self.assertNotIn("\x1b", out)  # outside text is cleaned before printing


class DistanceTests(OsmImportTestCase):
    def setUp(self):
        super().setUp()
        self.alpha = self.station("Alpha", "XA1")

    def import_around_alpha(self, *elements) -> str:
        return self.run_import(extract(station_node(1, "Alpha", ref="XA1"), *elements))

    def test_within_50_m_is_assigned(self):
        self.import_around_alpha(lift(2, east=49))

        element = self.element(2)
        self.assertEqual(
            (element.station, element.needs_check, element.ambiguous),
            (self.alpha, False, False),
        )
        self.assertAlmostEqual(element.match_distance_m, 49, delta=0.5)

    def test_50_to_150_m_is_assigned_and_marked(self):
        self.import_around_alpha(lift(2, east=51), lift(3, north=149))

        for osm_id in (2, 3):
            element = self.element(osm_id)
            self.assertEqual(element.station, self.alpha)
            self.assertTrue(element.needs_check)
            self.assertIn("50 to 150 m", element.match_note)

    def test_over_150_m_is_not_imported(self):
        out = self.import_around_alpha(lift(2, north=151))

        self.assertEqual(self.ids(), set())
        self.assertIn("1 more than 150 m from any station", out)

    def test_inside_the_station_area_is_distance_zero(self):
        square = [(-200, -200), (200, -200), (200, 200), (-200, 200), (-200, -200)]
        area = way(1, {"railway": "station", "ref": "XA1", "name": "Alpha"}, square)

        self.run_import(extract(area, lift(2, east=150, north=150)))

        element = self.element(2)
        self.assertEqual((element.match_distance_m, element.needs_check), (0, False))

    def test_a_station_relation_split_into_two_ways_is_one_area(self):
        members = [
            member("outer", [(-200, -200), (200, -200), (200, 200)]),
            member("outer", [(200, 200), (-200, 200), (-200, -200)]),
        ]
        tags = {"railway": "station", "ref": "XA1", "name": "Alpha"}

        self.run_import(extract(relation(1, tags, members), lift(2, east=0)))

        self.assertEqual(self.element(2).match_distance_m, 0)

    def test_platforms_and_entrances_extend_the_station(self):
        self.import_around_alpha(
            way(3, {"railway": "platform"}, [(200, 0), (260, 0)]),
            node(4, {"railway": "subway_entrance"}, north=220),
            lift(5, east=280),  # 20 m from the platform
            lift(6, north=250),  # 30 m from the entrance
        )

        self.assertAlmostEqual(self.element(5).match_distance_m, 20, delta=0.5)
        self.assertAlmostEqual(self.element(6).match_distance_m, 30, delta=0.5)

    def test_a_platform_nearer_another_station_is_not_borrowed(self):
        # "Zulu" is not one of ours, but its platform is not Alpha's.
        self.import_around_alpha(
            station_node(3, "Zulu", ref="XZ9", east=300),
            way(4, {"railway": "platform"}, [(200, 0), (280, 0)]),
            lift(5, east=210),
        )

        self.assertEqual(self.ids(), set())

    def test_the_stored_position_stands_in_for_a_missing_osm_station(self):
        bravo = self.station("Bravo", "XB1", location=point(east=1000))

        self.run_import(extract(lift(2, east=1030)))

        element = self.element(2)
        self.assertEqual(element.station, bravo)
        self.assertAlmostEqual(element.match_distance_m, 30, delta=0.5)

    def test_two_stations_in_range_is_ambiguous(self):
        self.station("Bravo", "XB1")

        self.import_around_alpha(
            station_node(3, "Bravo", ref="XB1", east=200),
            lift(4, east=90),
            lift(5, east=20),
        )

        element = self.element(4)
        self.assertEqual(element.station, self.alpha)  # the nearer
        self.assertTrue(element.ambiguous)
        self.assertTrue(element.needs_check)
        self.assertIn("Bravo", element.match_note)
        self.assertFalse(self.element(5).ambiguous)  # 180 m from Bravo

    def test_an_escalator_is_measured_by_its_nearest_point(self):
        self.import_around_alpha(escalator(2, [(40, 0), (400, 0)]))

        self.assertAlmostEqual(self.element(2, "way").match_distance_m, 40, delta=0.5)


class SelectionTests(OsmImportTestCase):
    def setUp(self):
        super().setUp()
        self.station("Alpha", "XA1")
        self.alpha_node = station_node(1, "Alpha", ref="XA1")

    def test_lifts_and_escalators_only(self):
        self.run_import(
            extract(
                self.alpha_node,
                lift(2, east=5),
                escalator(3, [(0, 5), (0, 15)]),
                escalator(4, [(5, 5), (5, 15)], conveying="reversible"),
                way(5, {"highway": "steps"}, [(0, 0), (1, 1)]),  # plain stairs
                way(6, {"highway": "footway", "conveying": "yes"}, [(0, 0), (9, 9)]),
                node(7, {"amenity": "toilets"}, east=5),
                escalator(8, [(2, 2), (3, 3)], conveying="no"),
            )
        )

        self.assertEqual(
            {(e.osm_id, e.kind) for e in OsmElement.objects.all()},
            {
                (2, AssetType.LIFT),
                (3, AssetType.ESCALATOR),
                (4, AssetType.ESCALATOR),
            },
        )

    def test_a_node_and_a_way_may_share_an_id(self):
        self.run_import(
            extract(self.alpha_node, lift(7, east=5), escalator(7, [(0, 5), (0, 9)]))
        )

        self.assertEqual(OsmElement.objects.count(), 2)

    def test_the_same_element_twice_is_one_row(self):
        out = self.run_import(
            extract(self.alpha_node, lift(2, east=5), lift(2, east=5))
        )

        self.assertIn("Added 1, updated 0", out)

    def test_private_and_closed_access_are_skipped(self):
        out = self.run_import(
            extract(
                self.alpha_node,
                lift(2, east=5, access="private"),
                lift(3, east=5, access="no"),
                lift(4, east=5, access="yes"),
            )
        )

        self.assertEqual(self.ids(), {4})
        self.assertIn("2 private or no access", out)


class StoredElementTests(OsmImportTestCase):
    def setUp(self):
        super().setUp()
        self.alpha = self.station("Alpha", "XA1")
        self.alpha_node = station_node(1, "Alpha", ref="XA1")

    def test_keeps_tags_geometry_and_time_but_nobody(self):
        element = node(
            2,
            {"highway": "elevator", "level": "0;1"},
            east=5,
            user="a mapper",
            uid=424242,
            changeset=515151,
        )

        self.run_import(extract(self.alpha_node, element))

        row = self.element(2)
        self.assertEqual(row.tags, {"highway": "elevator", "level": "0;1"})
        self.assertEqual(row.osm_timestamp, datetime(2026, 1, 1, 8, 0))  # Kuala Lumpur
        self.assertEqual((row.geom.geom_type, row.geom.srid), ("Point", 4326))
        self.assertAlmostEqual(row.geom.x, at(5)["lon"], places=7)
        self.assertEqual(
            (row.asset, row.rejected, row.station_confirmed), (None, False, False)
        )
        stored = str(OsmElement.objects.values().get(pk=row.pk))
        for private in ("a mapper", "424242", "515151"):
            self.assertNotIn(private, stored)

    def test_geometry_types(self):
        square = [(0, 0), (10, 0), (10, 10), (0, 10), (0, 0)]
        outer = [
            member("outer", [(0, 0), (20, 0), (20, 20)]),
            member("outer", [(20, 20), (0, 20), (0, 0)]),
            member("inner", [(5, 5), (6, 5), (6, 6), (5, 5)]),
        ]

        self.run_import(
            extract(
                self.alpha_node,
                escalator(2, [(0, 0), (10, 0)]),
                way(3, {"highway": "elevator"}, square),
                relation(4, {"highway": "elevator"}, outer),
            )
        )

        self.assertEqual(self.element(2, "way").geom.geom_type, "LineString")
        self.assertEqual(self.element(3, "way").geom.geom_type, "Polygon")
        self.assertEqual(self.element(4, "relation").geom.geom_type, "Polygon")

    def test_writes_nothing_but_the_holding_table(self):
        with CaptureQueriesContext(connection) as queries:
            self.run_import(extract(self.alpha_node, lift(2, east=5)))

        writes = [
            q["sql"]
            for q in queries
            if q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
        ]
        self.assertTrue(writes)
        self.assertTrue(all('"operation_osmelement"' in sql for sql in writes), writes)
        self.assertEqual(Asset.objects.count(), 0)


class RerunTests(OsmImportTestCase):
    def setUp(self):
        super().setUp()
        self.alpha = self.station("Alpha", "XA1")
        self.alpha_node = station_node(1, "Alpha", ref="XA1")
        self.run_import(extract(self.alpha_node, lift(2, east=10), lift(3, east=20)))

    def asset(self) -> Asset:
        return Asset.objects.create(
            station=self.alpha,
            asset_type=AssetType.LIFT,
            status=AssetStatus.IN_OPERATION,
        )

    def test_updates_by_id_and_never_deletes(self):
        pk = self.element(2).pk

        out = self.run_import(extract(self.alpha_node, lift(2, east=30, level="1")))

        element = self.element(2)
        self.assertEqual(element.pk, pk)
        self.assertEqual(element.tags["level"], "1")
        self.assertAlmostEqual(element.match_distance_m, 30, delta=0.5)
        self.assertEqual(self.ids(), {2, 3})
        self.assertIn("Added 0, updated 1, unchanged 0", out)
        self.assertIn("1 stored element is not in this file", out)

    def test_nothing_changed_is_said(self):
        out = self.run_import(
            extract(self.alpha_node, lift(2, east=10), lift(3, east=20))
        )

        self.assertIn("Added 0, updated 0, unchanged 2", out)

    def test_links_and_rejections_are_kept(self):
        bravo = self.station("Bravo", "XB1")
        asset = self.asset()
        OsmElement.objects.filter(osm_id=2).update(asset=asset)
        OsmElement.objects.filter(osm_id=3).update(rejected=True)

        self.run_import(
            extract(
                self.alpha_node,
                station_node(4, "Bravo", ref="XB1", east=50),
                lift(2, east=45),
                lift(3, east=45),
            )
        )

        linked = self.element(2)
        self.assertEqual((linked.asset, linked.station), (asset, self.alpha))
        self.assertEqual((linked.ambiguous, linked.needs_check), (False, False))
        self.assertAlmostEqual(linked.match_distance_m, 45, delta=0.5)
        rejected = self.element(3)
        self.assertTrue(rejected.rejected)
        self.assertEqual(rejected.station, bravo)  # nothing fixes its station

    def test_a_station_a_person_confirmed_is_kept(self):
        self.station("Bravo", "XB1")
        OsmElement.objects.filter(osm_id=2).update(station_confirmed=True)

        self.run_import(
            extract(
                self.alpha_node,
                station_node(4, "Bravo", ref="XB1", east=50),
                lift(2, east=45),
            )
        )

        element = self.element(2)
        self.assertEqual(element.station, self.alpha)
        self.assertTrue(element.station_confirmed)
        self.assertEqual((element.ambiguous, element.needs_check), (False, False))

    def test_a_confirmed_station_far_off_or_unplaced_is_not_marked(self):
        nowhere = self.station("Nowhere", "XN1")  # no element, no position
        OsmElement.objects.filter(osm_id=2).update(
            station=nowhere, station_confirmed=True
        )
        OsmElement.objects.filter(osm_id=3).update(station_confirmed=True)

        self.run_import(extract(self.alpha_node, lift(2, east=10), lift(3, east=400)))

        for osm_id in (2, 3):
            element = self.element(osm_id)
            self.assertEqual((element.needs_check, element.match_note), (False, ""))
        self.assertIsNone(self.element(2).match_distance_m)
        self.assertAlmostEqual(self.element(3).match_distance_m, 400, delta=0.5)

    def test_says_which_stored_elements_are_gone_or_retagged(self):
        stairs = node(3, {"highway": "steps"}, east=20)  # in the file, not a lift

        out = self.run_import(extract(self.alpha_node, stairs))

        self.assertIn(
            "1 stored element is not in this file, kept as before: node 2.", out
        )
        self.assertIn(
            "1 stored element is no longer tagged as a lift or escalator, "
            "kept as before: node 3.",
            out,
        )
        self.assertEqual(self.element(3).tags, {"highway": "elevator"})  # unchanged
        self.assertEqual(self.ids(), {2, 3})

    def test_a_linked_element_keeps_its_class_and_is_marked(self):
        asset = self.asset()
        OsmElement.objects.filter(osm_id=2).update(asset=asset)

        self.run_import(
            extract(
                self.alpha_node,
                node(2, {"highway": "steps", "conveying": "yes"}, east=10),
            )
        )

        element = self.element(2)
        self.assertEqual((element.kind, element.asset), (AssetType.LIFT, asset))
        self.assertTrue(element.needs_check)
        self.assertIn("escalator", element.match_note)

    def test_an_element_that_moved_out_of_range_is_kept_and_marked(self):
        self.run_import(extract(self.alpha_node, lift(2, east=400)))

        element = self.element(2)
        self.assertEqual(element.station, self.alpha)
        self.assertTrue(element.needs_check)
        self.assertIn("150 m", element.match_note)
        self.assertAlmostEqual(element.match_distance_m, 400, delta=0.5)

    def test_an_element_that_became_private_is_marked(self):
        self.run_import(extract(self.alpha_node, lift(2, east=10, access="private")))

        element = self.element(2)
        self.assertEqual(element.tags["access"], "private")
        self.assertTrue(element.needs_check)
        self.assertIn("access", element.match_note)

    def test_a_dry_run_writes_nothing(self):
        out = self.run_import(
            extract(self.alpha_node, lift(2, east=30), lift(9, east=5)),
            dry_run=True,
        )

        self.assertEqual(self.ids(), {2, 3})
        self.assertAlmostEqual(self.element(2).match_distance_m, 10, delta=0.5)
        self.assertIn("Would add 1, would update 1", out)
        self.assertIn("Dry run: nothing was written.", out)


class RefusalTests(OsmImportTestCase):
    def setUp(self):
        super().setUp()
        self.station("Alpha", "XA1")
        self.good = [station_node(1, "Alpha", ref="XA1"), lift(2, east=5)]

    def assert_refused(self, data: bytes, message: str = "") -> None:
        with self.assertRaisesMessage(CommandError, message):
            self.run_import(data)
        self.assertEqual(OsmElement.objects.count(), 0)

    def test_a_remark_means_the_data_is_partial(self):
        data = extract(*self.good, remark="runtime error: Query timed out")
        self.assert_refused(data, "partial")

    def test_not_an_extract(self):
        for data, message in (
            (b"<html>429 Too Many Requests</html>", "not JSON"),
            (b"[" * 100_000 + b"]" * 100_000, "not JSON"),
            (b"[1, 2]", "not an Overpass"),
            (b'{"version": 0.6}', "not an Overpass"),
        ):
            with self.subTest(data=data[:20]):
                self.assert_refused(data, message)

    def test_a_number_that_is_not_finite(self):
        bad = {**lift(9), "lat": float("nan")}
        self.assert_refused(extract(*self.good, bad), "not JSON")

    def test_malformed_elements(self):
        def bad(**changes):
            return {**lift(9), **changes}

        def tagged(**tags):
            return bad(tags={"highway": "elevator", **tags})

        no_lat = {key: value for key, value in lift(9).items() if key != "lat"}
        line = escalator(9, [(0, 0), (1, 1)])
        no_members = relation(9, {"highway": "elevator"}, [])
        cases = [
            (5, "not an OpenStreetMap element"),
            (bad(type="area"), "not an OpenStreetMap element"),
            (bad(id="9"), "bad id"),
            (bad(id=-1), "bad id"),
            (bad(id=True), "bad id"),
            (bad(id=2**64), "bad id"),
            (bad(tags=["highway"]), "bad tags"),
            (tagged(level=1), "bad tags"),
            (tagged(name="a\x00b"), "bad tags"),
            (tagged(name="\ud800"), "bad tags"),
            (bad(timestamp="yesterday"), "bad timestamp"),
            (bad(timestamp="2026-01-01T00:00:00"), "bad timestamp"),
            (bad(timestamp="9999-12-31T23:00:00Z"), "bad timestamp"),
            (bad(timestamp=5), "bad timestamp"),
            (bad(lat=200), "position"),
            (bad(lat="3.0"), "position"),
            (bad(lon=10**400), "position"),
            (no_lat, "position"),
            ({**line, "geometry": [None]}, "position"),
            ({**line, "geometry": {"lat": 1}}, "bad geometry"),
            ({**no_members, "members": 3}, "bad members"),
            ({**no_members, "members": [3]}, "bad members"),
        ]
        for element, message in cases:
            with self.subTest(element=str(element)[:100]):
                self.assert_refused(extract(*self.good, element), message)

    def test_a_way_without_geometry_names_the_fix(self):
        bare = {"type": "way", "id": 9, "tags": {"highway": "elevator"}, "nodes": [1]}
        self.assert_refused(extract(*self.good, bare), "out meta geom")

    def test_too_large(self):
        with mock.patch(f"{COMMAND}.MAX_BYTES", 10):
            self.assert_refused(extract(*self.good), "larger than")

    def test_more_than_10_mib_is_refused_before_it_is_parsed(self):
        self.assert_refused(b" " * (10 * 1024 * 1024 + 1), "larger than")

    def test_too_many_elements(self):
        with mock.patch("operation.osm.MAX_ELEMENTS", 1):
            self.assert_refused(extract(*self.good), "Too many elements")

    def test_needs_exactly_one_source(self):
        with self.assertRaises(CommandError):
            call_command("import_osm_assets")
        with self.assertRaises(CommandError):
            call_command("import_osm_assets", "--file=x", "--fetch")


class FetchTests(OsmImportTestCase):
    URL = "http://overpass.test/api/interpreter"

    def setUp(self):
        super().setUp()
        self.station("Alpha", "XA1")

    def fetch(self, response: FakeResponse) -> mock.MagicMock:
        with mock.patch("requests.request", return_value=response) as request:
            call_command(
                "import_osm_assets",
                "--fetch",
                f"--overpass-url={self.URL}",
                stdout=io.StringIO(),
            )
        return request

    def test_needs_a_server(self):
        # No default: the main public server must not be automated against.
        with mock.patch("requests.request") as request:
            with self.assertRaisesMessage(CommandError, "--overpass-url"):
                call_command("import_osm_assets", "--fetch")
        request.assert_not_called()

    def test_posts_the_query_with_a_generic_user_agent(self):
        from operation.osm import QUERY

        data = extract(station_node(1, "Alpha", ref="XA1"), lift(2, east=5))

        request = self.fetch(FakeResponse(data))

        self.assertEqual(request.call_args.args[:2], ("POST", self.URL))
        self.assertEqual(request.call_args.kwargs["data"], {"data": QUERY})
        self.assertEqual(
            request.call_args.kwargs["headers"],
            {"User-Agent": "equipment-import/1.0"},
        )
        self.assertTrue(request.call_args.kwargs["stream"])
        self.assertEqual(self.ids(), {2})

    def test_a_failed_request_writes_nothing(self):
        with self.assertRaisesMessage(CommandError, "504"):
            self.fetch(FakeResponse(b"", 504))
        self.assertEqual(self.ids(), set())

    def test_the_query_asks_for_what_the_rules_need(self):
        from operation.osm import QUERY

        for part in (
            "[out:json]",
            "[bbox:2.70,101.30,3.45,101.95]",
            '["railway"~"^(station|halt)$"]',
            '["public_transport"="station"]',
            '["railway"="platform"]',
            "(subway_entrance|train_station_entrance)",
            '["highway"="elevator"]',
            '["conveying"~"^(yes|forward|backward|reversible)$"]',
            "out meta geom;",
        ):
            self.assertIn(part, QUERY)
