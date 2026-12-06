"""`import_station_locations`: station positions from GTFS static (build notes 11.1).

Every feed here is synthetic: nothing is copied from a real GTFS file.
"""

import io
import tempfile
import zipfile
from pathlib import Path
from unittest import mock

import requests
from django.contrib.gis.geos import Point
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase

from operation.import_utils import split_codes
from operation.models import Line, Station, StationLine

COMMAND = "operation.management.commands.import_station_locations"
HEADER = "stop_id,stop_name,stop_lat,stop_lon"


def feed(*rows: str, header: str = HEADER, files: dict | None = None) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        if files is None:
            archive.writestr("stops.txt", "\n".join([header, *rows]) + "\n")
            archive.writestr("__MACOSX/._stops.txt", "not a CSV file")
        for name, body in (files or {}).items():
            archive.writestr(name, body)
    return buffer.getvalue()


class StationCodeTests(SimpleTestCase):
    def test_codes_are_upper_case_without_spaces_or_leading_zeros(self):
        self.assertEqual(split_codes("kj 01; sp031"), {"KJ1", "SP31"})
        self.assertEqual(split_codes("KJ10"), {"KJ10"})
        self.assertEqual(split_codes("AG000"), {"AG0"})

    def test_the_forms_station_codes_take_here(self):
        # Two codes in one field, and a "(PKL)" suffix that keeps them unique.
        self.assertEqual(split_codes("XA01/XB01(PKL)"), {"XA1", "XB1"})
        self.assertEqual(split_codes("100(PRL)"), {"100"})
        self.assertEqual(split_codes(""), set())
        self.assertEqual(split_codes(None), set())


class StationLocationTestCase(TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.lines = 0

    def station(self, name: str, *codes: str, location=None) -> Station:
        station = Station.objects.create(display_name=name, location=location)
        for code in codes:
            self.lines += 1
            line = Line.objects.create(
                code=f"T{self.lines}",
                display_name=f"Test line {self.lines}",
                display_color="#000000",
            )
            StationLine.objects.create(
                station=station,
                line=line,
                display_name=name,
                internal_representation=code,
                override_internal_representation_constraint=True,
            )
        return station

    def run_command(self, *feeds: bytes, **options) -> str:
        paths = []
        for number, data in enumerate(feeds):
            path = self.directory / f"feed{number}.zip"
            path.write_bytes(data)
            paths.append(f"--file={path}")
        out = io.StringIO()
        call_command("import_station_locations", *paths, stdout=out, **options)
        return out.getvalue()

    def position(self, station: Station):
        station.refresh_from_db()
        if station.location is None:
            return None
        return (round(station.location.x, 5), round(station.location.y, 5))


class FillTests(StationLocationTestCase):
    def test_fills_empty_positions_only(self):
        alpha = self.station("Alpha", "XA01")
        bravo = self.station("Bravo", "XA2", location=Point(101.5, 3.0))
        modified = Station.objects.get(pk=alpha.pk).modified

        out = self.run_command(feed("XA1,ALPHA,3.1001,101.6001", "XA2,BRAVO,3.2,101.7"))

        self.assertEqual(self.position(alpha), (101.6001, 3.1001))
        self.assertEqual(Station.objects.get(pk=alpha.pk).location.srid, 4326)
        self.assertGreater(Station.objects.get(pk=alpha.pk).modified, modified)
        self.assertEqual(self.position(bravo), (101.5, 3.0))  # never overwritten
        self.assertIn("Filled 1 station position", out)
        self.assertIn("Alpha", out)
        self.assertIn("1 station already had a position", out)

    def test_dry_run_writes_nothing(self):
        alpha = self.station("Alpha", "XA1")

        out = self.run_command(feed("XA1,ALPHA,3.1,101.6"), dry_run=True)

        self.assertIsNone(self.position(alpha))
        self.assertIn("Would fill 1 station position", out)
        self.assertIn("Dry run: nothing was written.", out)

    def test_composite_and_suffixed_station_codes_match(self):
        charlie = self.station("Charlie", "XB3/XC04(PKL)")

        self.run_command(feed("XC4,CHARLIE,3.1,101.6"))

        self.assertEqual(self.position(charlie), (101.6, 3.1))

    def test_reports_what_it_could_not_match(self):
        self.station("Alpha", "XA1")
        delta = self.station("Delta", "XD1")

        out = self.run_command(feed("XA1,ALPHA,3.1,101.6", "ZZ9,NOWHERE,3.2,101.7"))

        self.assertIn("ZZ9 NOWHERE", out)
        self.assertIn("1 station still has no position: Delta", out)
        self.assertIsNone(self.position(delta))

    def test_one_station_listed_twice_at_one_place_is_filled(self):
        # An interchange: one station, two codes, the same coordinates in the feed.
        hotel = self.station("Hotel", "XE1", "XF1")

        self.run_command(feed("XE1,HOTEL,3.15,101.65", "XF1,HOTEL,3.15,101.65"))

        self.assertEqual(self.position(hotel), (101.65, 3.15))

    def test_positions_of_one_station_close_together_are_averaged(self):
        hotel = self.station("Hotel", "XE1", "XF1")

        self.run_command(
            feed("XE1,HOTEL,3.1500,101.65"), feed("XF1,HOTEL,3.1510,101.65")
        )

        self.assertEqual(self.position(hotel), (101.65, 3.1505))

    def test_stop_code_wins_over_stop_id_and_only_stops_and_stations_count(self):
        alpha = self.station("Alpha", "XA1")
        bravo = self.station("Bravo", "XB1")

        self.run_command(
            feed(
                "900,XA1,Alpha,3.1,101.6,0,extra",
                "XB1,,Bravo entrance,3.2,101.7,2,extra",  # an entrance: ignored
                header=(
                    "stop_id,stop_code,stop_name,stop_lat,stop_lon,location_type,isOKU"
                ),
            )
        )

        self.assertEqual(self.position(alpha), (101.6, 3.1))
        self.assertIsNone(self.position(bravo))

    def test_a_byte_order_mark_and_blank_positions_are_fine(self):
        alpha = self.station("Alpha", "XA1")
        body = f"\ufeff{HEADER}\nXA1,ALPHA,3.1,101.6\nXB1,BRAVO,,\n"

        out = self.run_command(feed(files={"stops.txt": body.encode()}))

        self.assertEqual(self.position(alpha), (101.6, 3.1))
        self.assertIn("1 stop without a position", out)


class SuspiciousTests(StationLocationTestCase):
    def test_two_stations_sharing_one_position_are_left_empty(self):
        delta = self.station("Delta", "XD1")
        echo = self.station("Echo", "XD2")

        out = self.run_command(feed("XD1,DELTA,3.1,101.6", "XD2,ECHO,3.1,101.6"))

        self.assertIsNone(self.position(delta))
        self.assertIsNone(self.position(echo))
        self.assertIn("Delta", out)
        self.assertIn("same coordinates", out)

    def test_the_position_of_a_differently_named_unmatched_stop_is_not_used(self):
        # The feed gives one station another's coordinates and we do not list the
        # other one: still suspicious.
        foxtrot = self.station("Foxtrot", "XD3")

        out = self.run_command(feed("XD3,FOXTROT,3.1,101.6", "XD4,GOLF,3.1,101.6"))

        self.assertIsNone(self.position(foxtrot))
        self.assertIn("same coordinates", out)

    def test_a_position_another_station_already_has_is_not_used(self):
        self.station("Alpha", "XA1", location=Point(101.6, 3.1))
        bravo = self.station("Bravo", "XB1")

        out = self.run_command(feed("XB1,BRAVO,3.1,101.6"))

        self.assertIsNone(self.position(bravo))
        self.assertIn("Alpha", out)

    def test_a_position_far_from_malaysia_is_not_used(self):
        alpha = self.station("Alpha", "XA1")
        bravo = self.station("Bravo", "XB1")

        out = self.run_command(feed("XA1,ALPHA,0,0", "XB1,BRAVO,13.75,100.5"))

        self.assertIsNone(self.position(alpha))
        self.assertIsNone(self.position(bravo))
        self.assertIn("far from Malaysia", out)

    def test_positions_of_one_station_far_apart_are_not_used(self):
        hotel = self.station("Hotel", "XE1", "XF1")

        out = self.run_command(feed("XE1,HOTEL,3.15,101.65", "XF1,HOTEL,3.17,101.65"))

        self.assertIsNone(self.position(hotel))
        self.assertIn("apart", out)

    def test_a_code_of_two_stations_is_not_guessed(self):
        alpha = self.station("Alpha", "XA1")
        bravo = self.station("Bravo", "XA01")

        out = self.run_command(feed("XA1,ALPHA,3.1,101.6"))

        self.assertIsNone(self.position(alpha))
        self.assertIsNone(self.position(bravo))
        self.assertIn("several stations", out)


class RefusalTests(StationLocationTestCase):
    def assert_refused(self, data: bytes, message: str) -> None:
        alpha = self.station("Alpha", "XA1")
        good = feed("XA1,ALPHA,3.1,101.6")
        with self.assertRaisesMessage(CommandError, message):
            self.run_command(good, data)
        self.assertIsNone(self.position(alpha))  # nothing written, good feed included

    def test_not_a_zip(self):
        self.assert_refused(b"<html>Too many requests</html>", "not a readable ZIP")

    def test_no_stops_file(self):
        self.assert_refused(feed(files={"routes.txt": "route_id\n"}), "stops.txt")

    def test_missing_columns(self):
        self.assert_refused(
            feed("XA1,ALPHA", header="stop_id,stop_name"), "stop_lat, stop_lon"
        )

    def test_a_position_that_is_not_a_number(self):
        self.assert_refused(feed("XA1,ALPHA,north,101.6"), "row 2")

    def test_a_position_that_is_not_on_earth(self):
        self.assert_refused(feed("XA1,ALPHA,3.1,500"), "row 2")

    def test_not_utf8(self):
        self.assert_refused(feed(files={"stops.txt": b"\xff\xfe\x00"}), "UTF-8")

    def test_a_damaged_zip(self):
        # zipfile and its decompressors raise many types on damaged input.
        data = feed("XA1,ALPHA,3.1,101.6")
        with mock.patch(
            "zipfile.ZipFile.open", side_effect=ValueError("negative seek")
        ):
            with self.assertRaisesMessage(CommandError, "not a readable ZIP"):
                self.run_command(data)

    def test_a_compression_method_that_cannot_be_bounded(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_BZIP2) as archive:
            archive.writestr("stops.txt", f"{HEADER}\nXA1,ALPHA,3.1,101.6\n")
        self.assert_refused(buffer.getvalue(), "compression")

    def test_a_zip_that_is_too_large(self):
        with mock.patch(f"{COMMAND}.MAX_ZIP_BYTES", 10):
            with self.assertRaisesMessage(CommandError, "larger than"):
                self.run_command(feed("XA1,ALPHA,3.1,101.6"))

    def test_a_stops_file_that_is_too_large(self):
        with mock.patch(f"{COMMAND}.MAX_STOPS_BYTES", 10):
            with self.assertRaisesMessage(CommandError, "larger than"):
                self.run_command(feed("XA1,ALPHA,3.1,101.6"))

    def test_a_file_that_is_not_there(self):
        with self.assertRaisesMessage(CommandError, "Cannot read"):
            call_command("import_station_locations", "--file=/nonexistent.zip")

    def test_needs_exactly_one_source(self):
        with self.assertRaises(CommandError):
            call_command("import_station_locations")
        with self.assertRaises(CommandError):
            call_command("import_station_locations", "--file=x", "--fetch")


class FakeResponse:
    def __init__(self, body: bytes, status: int = 200):
        self.body, self.status = body, status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def raise_for_status(self):
        if self.status >= 400:
            raise requests.HTTPError(f"{self.status} error")

    def iter_content(self, size: int):
        for start in range(0, len(self.body), size):
            yield self.body[start : start + size]


class FetchTests(StationLocationTestCase):
    def test_downloads_both_feeds_with_a_generic_user_agent(self):
        alpha = self.station("Alpha", "XA1")
        bravo = self.station("Bravo", "XB1")
        responses = [
            FakeResponse(feed("XA1,ALPHA,3.1,101.6")),
            FakeResponse(feed("XB1,BRAVO,3.2,101.7")),
        ]
        out = io.StringIO()
        with mock.patch("requests.request", side_effect=responses) as request:
            call_command("import_station_locations", "--fetch", stdout=out)

        self.assertEqual(
            [call.args[:2] for call in request.call_args_list],
            [
                (
                    "GET",
                    "https://api.data.gov.my/gtfs-static/prasarana?category=rapid-rail-kl",
                ),
                ("GET", "https://api.data.gov.my/gtfs-static/ktmb"),
            ],
        )
        for call in request.call_args_list:
            self.assertEqual(
                call.kwargs["headers"], {"User-Agent": "equipment-import/1.0"}
            )
            self.assertTrue(call.kwargs["stream"])
            self.assertIsNotNone(call.kwargs["timeout"])
        self.assertEqual(self.position(alpha), (101.6, 3.1))
        self.assertEqual(self.position(bravo), (101.7, 3.2))

    def test_a_failed_download_writes_nothing(self):
        alpha = self.station("Alpha", "XA1")
        responses = [FakeResponse(feed("XA1,ALPHA,3.1,101.6")), FakeResponse(b"", 429)]
        with mock.patch("requests.request", side_effect=responses):
            with self.assertRaisesMessage(CommandError, "429"):
                call_command("import_station_locations", "--fetch")
        self.assertIsNone(self.position(alpha))

    def test_a_download_that_is_too_large_is_refused(self):
        with mock.patch(f"{COMMAND}.MAX_ZIP_BYTES", 10):
            with mock.patch("requests.request", return_value=FakeResponse(b"x" * 100)):
                with self.assertRaisesMessage(CommandError, "larger than"):
                    call_command("import_station_locations", "--fetch")
