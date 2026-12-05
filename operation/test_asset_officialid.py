"""A unit with no official ID must not break the station and line asset queries.

``Asset.officialid`` is a nullable column. GraphQL typed it ``String!``, so one
NULL row errored every query that selected it: both web queries mirrored below.
"""

from django.contrib.gis.geos import Point
from django.test import TestCase

from operation.enums import AssetStatus, AssetType
from operation.models import Asset, Line, Station, StationLine
from rosak.tests import execute_graphql


class AssetWithoutOfficialIdTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.line = Line.objects.create(
            code="KJL", display_name="Kelana Jaya Line", display_color="#ff0000"
        )
        cls.station = Station.objects.create(
            display_name="KL Sentral", location=Point(101.6869, 3.1341)
        )
        StationLine.objects.create(
            station=cls.station,
            line=cls.line,
            display_name="KL Sentral",
            internal_representation="KJ15",
        )
        for officialid in ("LIFT-01", None):
            Asset.objects.create(
                station=cls.station,
                officialid=officialid,
                asset_type=AssetType.LIFT,
                status=AssetStatus.IN_OPERATION,
            )

    def assert_both_units(self, assets: list[dict]) -> None:
        self.assertCountEqual(
            [asset["officialid"] for asset in assets], ["LIFT-01", None]
        )

    def test_station_page_query(self):
        result = execute_graphql(
            """
            query ($id: ID!) {
              stations(filters: { id: $id }) {
                assets {
                  id assetType status officialid shortDescription longDescription
                }
              }
            }
            """,
            {"id": str(self.station.pk)},
        )

        self.assertIsNone(result.errors)
        self.assert_both_units(result.data["stations"][0]["assets"])

    def test_line_station_assets_query(self):
        result = execute_graphql(
            """
            query ($lineId: ID!) {
              lines(filters: { id: $lineId }) {
                stations {
                  assets { id assetType status officialid shortDescription }
                }
              }
            }
            """,
            {"lineId": str(self.line.pk)},
        )

        self.assertIsNone(result.errors)
        self.assert_both_units(result.data["lines"][0]["stations"][0]["assets"])
