"""Station equipment fault tracking, package 1a-1: the `operation` half.

The class registry, the new `Asset` columns (defaults, database defaults for a
rollout, validators, the per-station `officialid` constraint), public unit names,
and the Django admin rules for the team mark and composed names.
"""

from datetime import date, datetime

from django.contrib.admin.sites import site
from django.contrib.auth import get_user_model
from django.contrib.gis.geos import Point
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from operation.admin import AssetAdmin, AssetTabularInline
from operation.asset_classes import REGISTRY
from operation.enums import AssetSource, AssetStatus, AssetType, StationLevel
from operation.models import Asset, Line, Station, StationLine
from operation.unit_names import MAX_NAME_LENGTH, compose_unit_name, unit_name_for

STREET = StationLevel.STREET
CONCOURSE = StationLevel.CONCOURSE
PLATFORM = StationLevel.PLATFORM
LINK_BRIDGE = StationLevel.LINK_BRIDGE
OTHER = StationLevel.OTHER

NO_TOOLBAR = override_settings(
    DEBUG_TOOLBAR_CONFIG={"SHOW_TOOLBAR_CALLBACK": lambda request: False}
)


class AssetClassRegistryTests(SimpleTestCase):
    def test_every_asset_type_has_a_class(self):
        self.assertEqual(set(REGISTRY), set(AssetType.values))

    def test_phase_1a_problem_lists_match_the_product_spec(self):
        # Product spec 6.1, phase 1a rows: every problem is "cannot use".
        def problems(asset_type: str) -> list[tuple[str, str, bool, bool, bool]]:
            return [
                (p.code, p.label, p.blocks, p.countable, p.tell_staff)
                for p in REGISTRY[asset_type].problems
            ]

        self.assertEqual(
            problems(AssetType.LIFT),
            [("NOT_WORKING", "Not working", True, False, False)],
        )
        self.assertEqual(
            problems(AssetType.ESCALATOR),
            [
                ("STOPPED", "Stopped, can be walked", True, False, False),
                ("CLOSED_OFF", "Closed off", True, False, False),
            ],
        )

    def test_class_facts(self):
        lift, escalator = REGISTRY[AssetType.LIFT], REGISTRY[AssetType.ESCALATOR]
        self.assertEqual((lift.label, lift.step_free), ("Lift", True))
        self.assertEqual((escalator.label, escalator.step_free), ("Escalator", False))
        for asset_class in REGISTRY.values():
            self.assertFalse(asset_class.ratings)
            self.assertEqual(asset_class.children, ())
            self.assertEqual(asset_class.properties, ())

    def test_problem_codes_are_unique_within_a_class(self):
        for asset_type, asset_class in REGISTRY.items():
            codes = [p.code for p in asset_class.problems]
            self.assertEqual(len(codes), len(set(codes)), asset_type)


class ComposeUnitNameTests(SimpleTestCase):
    # (description, kwargs, expected); kwargs not given default to "unknown"
    CASES = [
        (
            "build notes 4.1 / product spec 6.3",
            dict(levels=[STREET, CONCOURSE, PLATFORM], platforms=["1A"], line="KJ"),
            "KJ: Street to ticket level to platform 1A",
        ),
        (
            "floor labels are added",
            dict(
                levels=[STREET, CONCOURSE, PLATFORM],
                platforms=["1A"],
                line="KJ",
                floor_labels=["G", "2"],
            ),
            "KJ: Street to ticket level to platform 1A, floors G to 2",
        ),
        (
            "no floors: the class name first",
            dict(entrance="A"),
            "Lift, entrance A",
        ),
        (
            "product spec 9.1 banner",
            dict(levels=[CONCOURSE, PLATFORM], platforms=["2"], line="KJ"),
            "KJ: Ticket level to platform 2",
        ),
        (
            "product spec 9.2 row with an entrance",
            dict(levels=[STREET, CONCOURSE], entrance="A"),
            "Street to ticket level, entrance A",
        ),
        (
            "product spec 9.2 row",
            dict(levels=[CONCOURSE, PLATFORM], platforms=["1"]),
            "Ticket level to platform 1",
        ),
        (
            "escalator, product spec 9.2",
            dict(asset_type=AssetType.ESCALATOR, levels=[STREET, CONCOURSE]),
            "Street to ticket level",
        ),
        (
            "floors in the stated order, whatever order they come in",
            dict(levels=[OTHER, PLATFORM, CONCOURSE, LINK_BRIDGE, STREET]),
            "Street to link bridge to ticket level to platform to other level",
        ),
        ("nothing known", dict(), "Lift"),
        (
            "nothing known, escalator",
            dict(asset_type=AssetType.ESCALATOR),
            "Escalator",
        ),
        (
            "line letters before the class name",
            dict(line="KJ", entrance="B"),
            "KJ: Lift, entrance B",
        ),
        (
            "platforms without the platform floor",
            dict(levels=[STREET, CONCOURSE], platforms=["1"]),
            "Street to ticket level, platform 1",
        ),
        (
            "platforms with no floors",
            dict(platforms=["3"]),
            "Lift, platform 3",
        ),
        (
            "two platforms",
            dict(levels=[CONCOURSE, PLATFORM], platforms=["1", "2"]),
            "Ticket level to platforms 1 and 2",
        ),
        (
            "three platforms",
            dict(levels=[CONCOURSE, PLATFORM], platforms=["1", "2", "3"]),
            "Ticket level to platforms 1, 2 and 3",
        ),
        (
            "one floor label",
            dict(levels=[STREET, CONCOURSE], floor_labels=["G"]),
            "Street to ticket level, floor G",
        ),
        (
            "floor labels with no floors",
            dict(floor_labels=["G", "2"]),
            "Lift, floors G to 2",
        ),
        (
            "everything, in order: line, floors, platform, entrance, floor labels",
            dict(
                levels=[PLATFORM, STREET],
                platforms=["1"],
                entrance="C",
                floor_labels=["G", "1"],
                line="SP",
            ),
            "SP: Street to platform 1, entrance C, floors G to 1",
        ),
        (
            "an identical name gets (2)",
            dict(levels=[STREET, CONCOURSE], taken={"Street to ticket level"}),
            "Street to ticket level (2)",
        ),
        (
            "and then (3)",
            dict(
                levels=[STREET, CONCOURSE],
                taken={"Street to ticket level", "Street to ticket level (2)"},
            ),
            "Street to ticket level (3)",
        ),
        (
            "a free (2) is used even when (3) is taken",
            dict(
                levels=[STREET, CONCOURSE],
                taken={"Street to ticket level", "Street to ticket level (3)"},
            ),
            "Street to ticket level (2)",
        ),
        (
            "another name being taken changes nothing",
            dict(levels=[STREET, CONCOURSE], taken={"Lift, entrance A"}),
            "Street to ticket level",
        ),
    ]

    @staticmethod
    def compose(
        asset_type: str = AssetType.LIFT,
        levels: list[str] | None = None,
        platforms: list[str] | None = None,
        entrance: str = "",
        floor_labels: list[str] | None = None,
        line: str = "",
        taken: set[str] | None = None,
    ) -> str:
        return compose_unit_name(
            asset_type=asset_type,
            levels=levels or [],
            platforms=platforms or [],
            entrance=entrance,
            floor_labels=floor_labels or [],
            line_letters=line,
            taken=taken or set(),
        )

    def test_cases(self):
        for description, kwargs, expected in self.CASES:
            with self.subTest(description):
                self.assertEqual(self.compose(**kwargs), expected)

    def test_a_long_name_is_cut_to_the_column(self):
        kwargs = dict(
            levels=list(StationLevel.values),
            platforms=[f"{n}A" for n in range(1, 40)],
            entrance="Z",
            floor_labels=["G", "1", "2", "3"],
            line="KJ",
        )
        name = self.compose(**kwargs)
        self.assertGreater(len(name), MAX_NAME_LENGTH - 4)
        self.assertLessEqual(len(name), MAX_NAME_LENGTH)
        self.assertTrue(name.startswith("KJ: Street to link bridge"))

        second = self.compose(**kwargs, taken={name})
        self.assertLessEqual(len(second), MAX_NAME_LENGTH)
        self.assertTrue(second.endswith(" (2)"))
        self.assertNotEqual(second, name)

    def test_a_cut_never_ends_on_a_separator(self):
        for count in range(20, 50):
            name = self.compose(levels=[CONCOURSE, PLATFORM], platforms=["1"] * count)
            with self.subTest(count=count):
                self.assertLessEqual(len(name), MAX_NAME_LENGTH)
                self.assertFalse(name.endswith((" ", ",")), name)

    def test_max_length_is_the_column(self):
        self.assertEqual(
            MAX_NAME_LENGTH, Asset._meta.get_field("short_description").max_length
        )


def make_station(name: str, *line_codes: tuple[str, str]) -> Station:
    station = Station.objects.create(display_name=name, location=Point(101.6, 3.1))
    for code, internal_representation in line_codes:
        line, _ = Line.objects.get_or_create(
            code=code, defaults={"display_name": code, "display_color": "#ff0000"}
        )
        StationLine.objects.create(
            station=station,
            line=line,
            display_name=name,
            internal_representation=internal_representation,
        )
    return station


def make_asset(station: Station, **fields) -> Asset:
    fields.setdefault("asset_type", AssetType.LIFT)
    fields.setdefault("status", AssetStatus.IN_OPERATION)
    return Asset.objects.create(station=station, **fields)


class UnitNameForTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.interchange = make_station(
            "KL Sentral", ("LRT KJL", "KJ15"), ("MRT KGL", "KG15A")
        )
        cls.kjl = Line.objects.get(code="LRT KJL")
        cls.single = make_station("Pasar Seni", ("LRT KJL2", "KJ14"))
        cls.kjl2 = Line.objects.get(code="LRT KJL2")

    def test_line_letters_at_a_station_with_several_lines(self):
        asset = make_asset(
            self.interchange,
            line=self.kjl,
            levels=[CONCOURSE, PLATFORM],
            platforms=["2"],
            source=AssetSource.RIDER,
        )
        self.assertEqual(unit_name_for(asset), "KJ: Ticket level to platform 2")

    def test_no_line_letters_at_a_station_with_one_line(self):
        asset = make_asset(
            self.single, line=self.kjl2, levels=[CONCOURSE, PLATFORM], platforms=["2"]
        )
        self.assertEqual(unit_name_for(asset), "Ticket level to platform 2")

    def test_no_line_no_letters(self):
        asset = make_asset(self.interchange, levels=[STREET, CONCOURSE])
        self.assertEqual(unit_name_for(asset), "Street to ticket level")

    def test_a_line_whose_code_has_no_letters_adds_none(self):
        line = Line.objects.create(code="X", display_name="X", display_color="#000")
        StationLine.objects.create(
            station=self.interchange, line=line, display_name="KL Sentral"
        )
        asset = make_asset(self.interchange, line=line, levels=[STREET, CONCOURSE])
        self.assertEqual(unit_name_for(asset), "Street to ticket level")

    def test_identical_names_of_the_same_class_at_the_station(self):
        make_asset(self.interchange, short_description="Street to ticket level")
        # Another class, or another station, does not count.
        make_asset(
            self.interchange,
            asset_type=AssetType.ESCALATOR,
            short_description="Street to ticket level (2)",
        )
        make_asset(self.single, short_description="Street to ticket level (2)")
        asset = make_asset(self.interchange, levels=[STREET, CONCOURSE])
        self.assertEqual(unit_name_for(asset), "Street to ticket level (2)")

    def test_the_unit_itself_does_not_count(self):
        asset = make_asset(
            self.interchange,
            levels=[STREET, CONCOURSE],
            short_description="Street to ticket level",
        )
        self.assertEqual(unit_name_for(asset), "Street to ticket level")


class AssetColumnTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.station = make_station("Ampang Park", ("LRT KJL", "KJ8"))
        cls.other_station = make_station("KLCC", ("LRT KJL", "KJ10"))

    def test_defaults_of_a_team_unit(self):
        asset = make_asset(self.station)
        asset.refresh_from_db()
        self.assertEqual(asset.source, AssetSource.TEAM)
        self.assertTrue(asset.is_verified)
        self.assertFalse(asset.is_hidden)
        self.assertEqual(
            (asset.levels, asset.floor_labels, asset.platforms, asset.entrance),
            ([], [], [], ""),
        )
        for name in (
            "line",
            "going_up",
            "inside_gates",
            "verified_at",
            "status_changed_at",
            "status_expected_back_on",
        ):
            self.assertIsNone(getattr(asset, name), name)

    def test_levels_read_back_as_the_enum(self):
        asset = make_asset(self.station, levels=["STREET", "PLATFORM"])
        asset.refresh_from_db()
        self.assertEqual(asset.levels, [STREET, PLATFORM])
        self.assertIsInstance(asset.levels[0], StationLevel)

    def _insert_old_shaped_row(
        self, table: str, extra_columns: str = "", extra_values: str = ""
    ) -> None:
        # What code from before this change writes: none of the new columns.
        with connection.cursor() as cursor:
            cursor.execute(
                f"INSERT INTO {table} (created, modified, officialid, station_id,"
                f" short_description, long_description, asset_type, status"
                f"{extra_columns}) VALUES (now(), now(), NULL, %s, 'old', '', 'LIFT',"
                f" 'IN_OPERATION'{extra_values})",
                [self.station.pk],
            )

    def test_a_pod_on_the_old_code_can_still_insert_a_unit(self):
        self._insert_old_shaped_row("operation_asset")
        asset = Asset.objects.get(short_description="old")
        self.assertEqual(
            (asset.source, asset.is_verified, asset.is_hidden),
            (AssetSource.TEAM, True, False),
        )
        self.assertEqual(
            (asset.levels, asset.floor_labels, asset.platforms, asset.entrance),
            ([], [], [], ""),
        )

    def test_a_pod_on_the_old_code_can_still_write_history(self):
        self._insert_old_shaped_row(
            "operation_historicalasset",
            ", id, history_date, history_type",
            ", 999, now(), '~'",
        )
        row = Asset.history.get(short_description="old")
        self.assertEqual(
            (row.source, row.is_verified, row.is_hidden, row.levels),
            (AssetSource.TEAM, True, False, []),
        )

    def test_history_records_the_new_columns(self):
        asset = make_asset(self.station, levels=[STREET], entrance="A")
        asset.is_hidden = True
        asset.save()
        latest = asset.history.latest()
        self.assertEqual((latest.entrance, latest.is_hidden), ("A", True))
        self.assertEqual(latest.levels, [STREET])

    def assert_invalid(self, field: str, value: object) -> None:
        asset = Asset(
            station=self.station,
            asset_type=AssetType.LIFT,
            status=AssetStatus.IN_OPERATION,
            **{field: value},
        )
        with self.assertRaises(ValidationError) as caught:
            asset.full_clean()
        self.assertIn(field, caught.exception.message_dict)

    def assert_valid(self, **fields: object) -> None:
        Asset(
            station=self.station,
            asset_type=AssetType.LIFT,
            status=AssetStatus.IN_OPERATION,
            **fields,
        ).full_clean()

    def test_validators(self):
        self.assert_valid(
            levels=[STREET, LINK_BRIDGE],
            floor_labels=["G", "2", "LG", "M1", "10"],
            platforms=["1", "1A", "12", "12B"],
            entrance="A",
        )
        self.assert_valid(entrance="Z", platforms=["9Z"], floor_labels=["ABC"])
        for field, value in (
            ("levels", ["ROOF"]),
            ("floor_labels", ["g"]),
            ("floor_labels", ["ABCD"]),
            ("floor_labels", [""]),
            ("floor_labels", ["G-1"]),
            ("platforms", ["0"]),
            ("platforms", ["01"]),
            ("platforms", ["100"]),
            ("platforms", ["1a"]),
            ("platforms", ["1AB"]),
            ("platforms", [""]),
            ("entrance", "a"),
            ("entrance", "1"),
            ("entrance", "AB"),
        ):
            with self.subTest(field=field, value=value):
                self.assert_invalid(field, value)

    def assert_duplicate_refused(self, **fields: object) -> None:
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_asset(**fields)

    def test_officialid_is_unique_per_station_and_class(self):
        make_asset(self.station, officialid="L1")
        self.assert_duplicate_refused(station=self.station, officialid="L1")
        # The same tag at another station, or on another class, is fine.
        make_asset(self.other_station, officialid="L1")
        make_asset(self.station, asset_type=AssetType.ESCALATOR, officialid="L1")

    def test_missing_officialids_never_clash(self):
        for officialid in (None, None, "", ""):
            make_asset(self.station, officialid=officialid)
        self.assertEqual(Asset.objects.filter(station=self.station).count(), 4)


@NO_TOOLBAR
class AssetAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.station = make_station(
            "Masjid Jamek", ("LRT KJL", "KJ13"), ("LRT AGL", "AG7")
        )
        cls.kjl = Line.objects.get(code="LRT KJL")
        cls.admin_user = get_user_model().objects.create_superuser(
            "asset-admin", "asset-admin@example.com", "pw"
        )

    def setUp(self):
        self.model_admin = AssetAdmin(Asset, site)
        self.request = RequestFactory().post("/")
        self.request.user = self.admin_user

    def save(self, asset: Asset | None, **changes: object) -> Asset:
        """Save the admin form for `asset` (None: add) with `changes` applied."""
        form_class = self.model_admin.get_form(self.request, asset, change=bool(asset))
        initial = form_class(instance=asset).initial if asset else {}
        data = {**initial, **changes}
        for key, value in list(data.items()):
            if value is None:
                data[key] = ""
            elif isinstance(value, list):
                data[key] = (
                    value if key == "levels" else ",".join(str(v) for v in value)
                )
            elif hasattr(value, "pk"):
                data[key] = value.pk
            elif isinstance(value, date):
                data[key] = value.isoformat()
        form = form_class(data, instance=asset)
        self.assertTrue(form.is_valid(), form.errors)
        obj = self.model_admin.save_form(self.request, form, change=bool(asset))
        self.model_admin.save_model(self.request, obj, form, change=bool(asset))
        obj.refresh_from_db()
        return obj

    def new_asset(self, **fields: object) -> Asset:
        return make_asset(self.station, **fields)

    def test_derived_fields_are_read_only(self):
        form_class = self.model_admin.get_form(self.request, self.new_asset())
        for name in (
            "source",
            "is_verified",
            "verified_at",
            "is_hidden",
            "status_changed_at",
        ):
            self.assertNotIn(name, form_class.base_fields, name)
        for name in (
            "line",
            "levels",
            "floor_labels",
            "platforms",
            "entrance",
            "going_up",
            "inside_gates",
            "status",
            "status_expected_back_on",
            "long_description",
            "officialid",
        ):
            self.assertIn(name, form_class.base_fields, name)

    def test_a_status_change_is_dated(self):
        asset = self.new_asset()
        before = datetime.now()
        asset = self.save(
            asset,
            status=AssetStatus.UNDER_MAINTENANCE,
            status_expected_back_on=date(2026, 12, 12),
        )
        self.assertGreaterEqual(asset.status_changed_at, before)
        self.assertIsNone(asset.status_changed_at.tzinfo)  # naive KL, USE_TZ off
        self.assertEqual(asset.status_expected_back_on, date(2026, 12, 12))

    def test_other_edits_keep_the_date(self):
        asset = self.new_asset(
            status=AssetStatus.UNDER_MAINTENANCE,
            status_changed_at=datetime(2026, 12, 1, 9, 0),
        )
        asset = self.save(asset, long_description="Beside the ticket machines")
        self.assertEqual(asset.status_changed_at, datetime(2026, 12, 1, 9, 0))

    def test_back_in_operation_clears_the_expected_date(self):
        asset = self.new_asset(
            status=AssetStatus.UNDER_MAINTENANCE,
            status_expected_back_on=date(2026, 12, 12),
        )
        asset = self.save(asset, status=AssetStatus.IN_OPERATION)
        self.assertIsNone(asset.status_expected_back_on)
        self.assertIsNotNone(asset.status_changed_at)

    def test_an_expected_date_means_nothing_in_operation(self):
        asset = self.save(self.new_asset(), status_expected_back_on=date(2026, 12, 12))
        self.assertIsNone(asset.status_expected_back_on)

    def test_a_new_team_unit(self):
        asset = self.save(
            None,
            station=self.station,
            asset_type=AssetType.LIFT,
            status=AssetStatus.UNDER_MAINTENANCE,
            short_description="Lift A",
        )
        self.assertEqual(asset.source, AssetSource.TEAM)
        self.assertTrue(asset.is_verified)
        self.assertIsNotNone(asset.status_changed_at)

    def test_editing_a_rider_unit_recomposes_its_name(self):
        for source in (AssetSource.RIDER, AssetSource.OSM):
            with self.subTest(source=source):
                asset = self.new_asset(
                    source=source,
                    is_verified=False,
                    levels=[STREET, CONCOURSE],
                    short_description="Street to ticket level",
                )
                asset = self.save(
                    asset, line=self.kjl, levels=[CONCOURSE, PLATFORM], platforms=["1"]
                )
                self.assertEqual(
                    asset.short_description, "KJ: Ticket level to platform 1"
                )
                asset.delete()

    def test_a_recomposed_name_avoids_an_identical_one(self):
        self.new_asset(short_description="Street to ticket level, entrance B")
        asset = self.new_asset(source=AssetSource.RIDER, levels=[STREET, CONCOURSE])
        asset = self.save(asset, entrance="B")
        self.assertEqual(
            asset.short_description, "Street to ticket level, entrance B (2)"
        )

    def test_other_edits_keep_a_rider_units_name(self):
        asset = self.new_asset(
            source=AssetSource.RIDER, levels=[STREET], short_description="Kept"
        )
        asset = self.save(asset, long_description="Near exit A")
        self.assertEqual(asset.short_description, "Kept")

    def test_a_name_typed_with_the_edit_wins(self):
        asset = self.new_asset(source=AssetSource.RIDER, levels=[STREET])
        asset = self.save(asset, entrance="A", short_description="Typed by admin")
        self.assertEqual(asset.short_description, "Typed by admin")

    def test_a_team_units_name_is_never_composed(self):
        asset = self.new_asset(short_description="Lift B")
        asset = self.save(asset, levels=[STREET, CONCOURSE], entrance="A")
        self.assertEqual(asset.short_description, "Lift B")

    def test_the_station_page_inline_applies_the_same_rules(self):
        inline = AssetTabularInline(Station, site)
        form_class = inline.get_formset(self.request, self.station).form
        for name in ("source", "is_verified", "is_hidden", "status_changed_at"):
            self.assertNotIn(name, form_class.base_fields, name)
        asset = self.new_asset(
            status=AssetStatus.UNDER_MAINTENANCE,
            status_expected_back_on=date(2026, 12, 12),
        )
        form = form_class(
            {
                "asset_type": AssetType.LIFT,
                "officialid": "",
                "short_description": "",
                "status": AssetStatus.IN_OPERATION,
                "status_expected_back_on": "2026-12-12",
            },
            instance=asset,
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        asset.refresh_from_db()
        self.assertIsNotNone(asset.status_changed_at)
        self.assertIsNone(asset.status_expected_back_on)

    def test_changelist_filters(self):
        self.client.force_login(self.admin_user)
        hidden = self.new_asset(
            source=AssetSource.RIDER, is_verified=False, is_hidden=True
        )
        url = reverse("admin:operation_asset_changelist")
        response = self.client.get(
            url,
            {
                "source__exact": "RIDER",
                "is_verified__exact": "0",
                "is_hidden__exact": "1",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context["cl"].result_list), [hidden])

    def test_change_page_opens(self):
        self.client.force_login(self.admin_user)
        asset = self.new_asset(levels=[STREET], status_changed_at=datetime(2026, 12, 1))
        response = self.client.get(
            reverse("admin:operation_asset_change", args=[asset.pk])
        )
        self.assertContains(response, 'name="status_expected_back_on"')
        self.assertContains(response, 'name="levels"')
