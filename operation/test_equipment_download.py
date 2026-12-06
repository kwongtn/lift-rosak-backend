"""The public equipment download (build notes 11.2): an ODbL CSV of the listed
units, with nothing a rider or a moderator wrote."""

import csv
import io
import re
import uuid
from datetime import datetime, timedelta
from unittest import mock

from cachalot.api import cachalot_disabled
from django.contrib.gis.geos import Point
from django.core.cache import caches
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from rest_framework.throttling import ScopedRateThrottle

from common.enums import FeatureFlagType
from common.models import FeatureFlag, User
from operation.enums import AssetSource, AssetStatus, AssetType, OsmType, StationLevel
from operation.models import Asset, Line, OsmElement, Station, StationLine
from reporting.services import faults
from reporting.services.faults import NewUnit, Writer

COLUMNS = [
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
]
ATTRIBUTION = "© OpenStreetMap contributors"
# A cache that keeps what it is given (DEBUG uses a dummy one).
REAL_CACHE = {
    "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
    "celery": {"BACKEND": "django.core.cache.backends.dummy.DummyCache"},
}


def set_flag(enabled: bool) -> None:
    FeatureFlag.objects.update_or_create(
        name=FeatureFlagType.ASSET_FAULTS, defaults={"enabled": enabled}
    )


@override_settings(DEBUG_TOOLBAR_CONFIG={"SHOW_TOOLBAR_CALLBACK": lambda r: False})
class DownloadTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        set_flag(True)
        cls.line = Line.objects.create(
            code="LRT KJL", display_name="Kelana Jaya Line", display_color="#e00"
        )
        cls.other_line = Line.objects.create(
            code="MRT KGL", display_name="Kajang Line", display_color="#0e0"
        )
        cls.station = Station.objects.create(
            display_name="Kelana Jaya", location=Point(101.6, 3.1)
        )
        for line, code in ((cls.line, "KJ24"), (cls.other_line, "KG08")):
            StationLine.objects.create(
                station=cls.station,
                line=line,
                display_name="Kelana Jaya",
                internal_representation=code,
            )

    def unit(self, kind: str = AssetType.LIFT, **fields: object) -> Asset:
        fields.setdefault("status", AssetStatus.IN_OPERATION)
        return Asset.objects.create(station=self.station, asset_type=kind, **fields)

    def element(self, unit: Asset, osm_type: str, osm_id: int, **fields) -> None:
        OsmElement.objects.create(
            osm_type=osm_type,
            osm_id=osm_id,
            kind=unit.asset_type,
            geom=Point(101.6, 3.1, srid=4326),
            station=self.station,
            asset=unit,
            **fields,
        )

    def download(self, **extra: str):
        return self.client.get(reverse("operation:equipment_download"), **extra)

    def rows(self) -> list[dict[str, str]]:
        response = self.download()
        self.assertEqual(response.status_code, 200)
        _, table = response.content.decode("utf-8-sig").split("\r\n", 1)
        return list(csv.DictReader(io.StringIO(table, newline="")))


class FlagTests(DownloadTestCase):
    def test_not_found_while_the_feature_is_off(self):
        self.unit()
        for state in ("off", "no flag row"):
            with self.subTest(state):
                if state == "off":
                    set_flag(False)
                else:
                    FeatureFlag.objects.filter(
                        name=FeatureFlagType.ASSET_FAULTS
                    ).delete()

                response = self.download()

                self.assertEqual(response.status_code, 404)
                self.assertNotIn(b"asset_id", response.content)

    def test_options_tells_nothing_while_off(self):
        set_flag(False)

        response = self.client.options(reverse("operation:equipment_download"))

        self.assertEqual(response.status_code, 405)
        self.assertNotIn(b"equipment list", response.content)

    @override_settings(CACHES=REAL_CACHE)
    def test_switching_off_takes_effect_at_once(self):
        # The per-site cache must not keep serving a copy.
        caches["default"].clear()
        self.unit()
        self.assertEqual(self.download().status_code, 200)

        set_flag(False)

        self.assertEqual(self.download().status_code, 404)


class FileTests(DownloadTestCase):
    def test_says_its_licence_source_time_and_size(self):
        self.unit()
        self.unit()

        response = self.download()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/csv; charset=utf-8")
        today = timezone.now().strftime("%Y%m%d")
        self.assertEqual(
            response["Content-Disposition"],
            f'attachment; filename="mlptf-equipment-{today}.csv"',
        )
        self.assertEqual(response["Cache-Control"], "private, max-age=86400")
        self.assertTrue(response["X-Export-License"].startswith("ODbL-1.0 ("))
        self.assertTrue(response["X-Export-Source"].isascii())
        self.assertIn("(c) OpenStreetMap contributors", response["X-Export-Source"])
        self.assertEqual(response["X-Export-Row-Count"], "2")
        self.assertTrue(response["X-Export-Generated-At"].endswith("+08:00"))
        self.assertNotIn("X-Export-Truncated", response)
        self.assertTrue(response.content.startswith(b"\xef\xbb\xbf"))
        # The notice travels inside the file too: one comment line, no commas.
        first, header, *_ = response.content.decode("utf-8-sig").split("\r\n")
        self.assertRegex(first, r"^# source=[^,]+$")
        for part in ("license=ODbL-1.0", ATTRIBUTION, "generated_at=", "rows=2"):
            self.assertIn(part, first)
        self.assertEqual(header, ",".join(f'"{name}"' for name in COLUMNS))

    def test_the_facts_about_each_unit(self):
        lift = self.unit(
            line=self.line,
            levels=[StationLevel.STREET, StationLevel.PLATFORM],
            floor_labels=["G", "2"],
            platforms=["1", "1A"],
            entrance="B",
            inside_gates=False,
            officialid="LIF-1",
            verified_at=datetime(2026, 12, 1, 10, 30),
        )
        self.element(lift, OsmType.WAY, 3)
        self.element(lift, OsmType.NODE, 5)
        self.element(lift, OsmType.NODE, 9, rejected=True)
        escalator = self.unit(AssetType.ESCALATOR, going_up=True, inside_gates=True)
        down = self.unit(
            AssetType.ESCALATOR,
            line=self.other_line,
            going_up=False,
            source=AssetSource.OSM,
            is_verified=False,
        )

        rows = {row["asset_id"]: row for row in self.rows()}

        self.assertEqual(
            rows[str(lift.pk)],
            {
                "asset_id": str(lift.pk),
                "station_code": "KJ24",
                "line": "LRT KJL",
                "type": "LIFT",
                "floors": "STREET;PLATFORM",
                "floor_labels": "G;2",
                "platforms": "1;1A",
                "entrance": "B",
                "inside_gates": "no",
                "direction": "",
                "published_number": "LIF-1",
                "osm_ids": "node/5;way/3",
                "source": "TEAM",
                "verified_date": "2026-12-01",
            },
        )
        # No line of its own: every code of the station.
        row = rows[str(escalator.pk)]
        self.assertEqual(
            (row["station_code"], row["line"], row["inside_gates"], row["direction"]),
            ("KG08;KJ24", "", "yes", "up"),
        )
        self.assertEqual((row["osm_ids"], row["verified_date"]), ("", ""))
        row = rows[str(down.pk)]
        self.assertEqual(
            (row["station_code"], row["direction"], row["source"], row["inside_gates"]),
            ("KG08", "down", "OSM", ""),
        )

    def test_station_codes_come_without_the_internal_suffix(self):
        station = Station.objects.create(display_name="Sentral")
        lines = []
        for number, code in enumerate(
            ("XA01/XS01(PKL)", "XA01/XS01(SRL)", "XK04(PKL)")
        ):
            line = Line.objects.create(
                code=f"S{number}",
                display_name=f"Suffix line {number}",
                display_color="#000000",
            )
            StationLine.objects.create(
                station=station,
                line=line,
                display_name="Sentral",
                internal_representation=code,
                override_internal_representation_constraint=True,
            )
            lines.append(line)
        fields = {
            "station": station,
            "asset_type": AssetType.LIFT,
            "status": AssetStatus.IN_OPERATION,
        }
        every_code = Asset.objects.create(**fields)
        one_code = Asset.objects.create(line=lines[2], **fields)

        codes = {row["asset_id"]: row["station_code"] for row in self.rows()}

        self.assertEqual(
            (codes[str(every_code.pk)], codes[str(one_code.pk)]),
            ("XA01/XS01;XK04", "XK04"),
        )

    def test_a_verification_taken_back_has_no_date(self):
        self.unit(is_verified=False, verified_at=datetime(2026, 12, 1))

        self.assertEqual(self.rows()[0]["verified_date"], "")

    def test_hidden_units_are_left_out(self):
        shown = self.unit()
        self.unit(source=AssetSource.RIDER, is_verified=False, is_hidden=True)

        self.assertEqual([row["asset_id"] for row in self.rows()], [str(shown.pk)])

    def test_nothing_a_rider_or_moderator_wrote(self):
        self.unit(
            short_description="Name typed by the team",
            long_description="Beside the surau",
        )
        rider = User.objects.create(firebase_id="download-rider-uid")
        User.objects.filter(pk=rider.pk).update(
            created=timezone.now() - timedelta(days=30)
        )
        with mock.patch("reporting.services.alerts.queue_alert"):
            added = faults.report_problem(
                Writer.user(rider.pk),
                new_unit=NewUnit(
                    station_id=self.station.pk,
                    kind=AssetType.LIFT,
                    location_hint="behind the kiosk",
                    is_different_unit=True,
                ),
                label_seen="PMA 998877",
                client_key=uuid.uuid4(),
            )

        body = self.download().content.decode("utf-8-sig")

        for private in (
            "Name typed by the team",
            "surau",
            "kiosk",
            "998877",
            "download-rider-uid",
        ):
            self.assertNotIn(private, body)
        rows = {row["asset_id"]: row for row in self.rows()}
        rider_row = rows[str(added.asset_id)]  # rider units are listed
        self.assertEqual(
            (rider_row["source"], rider_row["published_number"]), ("RIDER", "")
        )

    def test_cells_a_spreadsheet_would_run_are_defused(self):
        texts = ["=1+1", "+1", "-1", "@SUM(1)", "  =1", "\t1", "\r1", "＝1"]
        for number, text in enumerate(texts):
            self.unit(officialid=text, entrance=chr(ord("A") + number))

        cells = {row["entrance"]: row["published_number"] for row in self.rows()}

        for number, text in enumerate(texts):
            with self.subTest(text=text):
                self.assertEqual(cells[chr(ord("A") + number)], f"'{text}")

    def test_ordinary_text_is_left_alone(self):
        self.unit(officialid="PMA WP 1234")

        self.assertEqual(self.rows()[0]["published_number"], "PMA WP 1234")


class ServingTests(DownloadTestCase):
    def test_the_file_whatever_the_accept_header_asks_for(self):
        self.unit()
        for accept in ("text/csv", "text/html", "*/*"):
            with self.subTest(accept):
                response = self.download(HTTP_ACCEPT=accept)

                self.assertEqual(response.status_code, 200)
                self.assertEqual(response["Content-Type"], "text/csv; charset=utf-8")

    def test_read_only(self):
        url = reverse("operation:equipment_download")
        for send in (self.client.post, self.client.put, self.client.delete):
            self.assertEqual(send(url).status_code, 405)
        self.assertEqual(self.client.options(url).status_code, 405)
        self.assertEqual(self.client.head(url).status_code, 200)

    def test_stops_at_a_row_cap_and_says_so(self):
        self.unit()
        self.unit()
        with mock.patch("operation.equipment_download.ROW_CAP", 1):
            response = self.download()

        self.assertEqual(response["X-Export-Truncated"], "true")
        self.assertEqual(response["X-Export-Row-Count"], "1")
        self.assertEqual(len(response.content.decode("utf-8-sig").splitlines()), 3)

    @override_settings(CACHES=REAL_CACHE)
    def test_one_address_may_not_ask_without_end(self):
        caches["default"].clear()
        with mock.patch.dict(
            ScopedRateThrottle.THROTTLE_RATES, {"export_anon": "2/hour"}
        ):
            statuses = [self.download().status_code for _ in range(3)]

        self.assertEqual(statuses, [200, 200, 429])

    def test_the_throttle_rate_is_configured(self):
        self.assertRegex(
            ScopedRateThrottle.THROTTLE_RATES["export_anon"], re.compile(r"^\d+/hour$")
        )

    def test_the_query_count_does_not_grow_with_the_units(self):
        def count() -> int:
            # cachalot keeps results for the whole of a test's transaction
            with cachalot_disabled(), CaptureQueriesContext(connection) as queries:
                self.assertEqual(self.download().status_code, 200)
            return len(queries)

        self.element(self.unit(line=self.line), OsmType.NODE, 1)
        one = count()
        for number in range(2, 8):
            self.element(self.unit(), OsmType.NODE, number)

        self.assertEqual(count(), one)
