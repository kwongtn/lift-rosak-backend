"""The moderator's queue of OpenStreetMap elements (build notes 11.2): create a
unit, link to one, unlink, reject. Driven through the admin views."""

from django.contrib.admin.models import LogEntry
from django.contrib.gis.geos import Point
from django.urls import reverse

from operation import osm_units
from operation.enums import AssetSource, AssetStatus, AssetType, OsmType
from operation.models import Asset, OsmElement, Station
from reporting.test_fault_admin import (
    AdminActionTestCase,
    action_names,
    messages,
    staff,
)

CHANGELIST = "admin:operation_osmelement_changelist"
CONFIRM = "admin/operation/osmelement/link_confirmation.html"
CREATE_CONFIRM = "admin/operation/osmelement/create_confirmation.html"


class OsmAdminTestCase(AdminActionTestCase):
    def element(
        self, osm_id: int, kind: str = AssetType.LIFT, **fields: object
    ) -> OsmElement:
        fields.setdefault("station", self.station)
        return OsmElement.objects.create(
            osm_type=OsmType.NODE,
            osm_id=osm_id,
            kind=kind,
            tags={"highway": "elevator"},
            geom=Point(101.6, 3.1, srid=4326),
            **fields,
        )

    def run_action(self, action: str, *elements: OsmElement, **fields: object):
        pks = [element.pk for element in elements]
        return self.act("operation_osmelement", action, pks, **fields)

    def fresh(self, element: OsmElement) -> OsmElement:
        return OsmElement.objects.get(pk=element.pk)


class CreateUnitTests(OsmAdminTestCase):
    def test_creates_an_unverified_openstreetmap_unit_and_links_it(self):
        Asset.objects.create(
            station=self.station,
            asset_type=AssetType.LIFT,
            status=AssetStatus.IN_OPERATION,
            short_description="Lift",
        )
        element = self.element(1, needs_check=True, match_note="50 to 150 m")
        escalator = self.element(2, AssetType.ESCALATOR)
        before = list(Asset.objects.values().order_by("pk"))

        done = self.run_action("create_units", element, escalator, post="yes")

        unit = self.fresh(element).asset
        self.assertEqual(
            (unit.station, unit.asset_type, unit.source, unit.is_verified),
            (self.station, AssetType.LIFT, AssetSource.OSM, False),
        )
        self.assertEqual(
            (unit.status, unit.is_hidden), (AssetStatus.IN_OPERATION, False)
        )
        self.assertEqual(unit.short_description, "Lift (2)")  # "Lift" is taken
        self.assertEqual((unit.levels, unit.officialid), ([], None))
        element = self.fresh(element)
        self.assertEqual((element.needs_check, element.match_note), (False, ""))
        self.assertEqual(self.fresh(escalator).asset.asset_type, AssetType.ESCALATOR)
        # Nothing already listed changed.
        listed = Asset.objects.filter(pk__in=[row["id"] for row in before])
        self.assertEqual(list(listed.values().order_by("pk")), before)
        self.assertIn("Created 2 units.", messages(done))
        self.assertTrue(LogEntry.objects.filter(object_id=str(element.pk)).exists())

    def test_leaves_linked_rejected_and_ambiguous_ones(self):
        linked = self.element(1, asset=self.lift)
        rejected = self.element(2, rejected=True)
        ambiguous = self.element(3, ambiguous=True)
        units = Asset.objects.count()

        done = self.run_action("create_units", linked, rejected, ambiguous, post="yes")

        self.assertEqual(Asset.objects.count(), units)
        text = " ".join(messages(done))
        for part in ("already linked", "rejected", "ambiguous"):
            self.assertIn(part, text)
        self.assertIsNone(self.fresh(rejected).asset)
        self.assertIsNone(self.fresh(ambiguous).asset)

    def test_needs_the_moderate_unit_permission(self):
        element = self.element(1)
        self.client.force_login(self.viewer)

        page = self.client.get(reverse(CHANGELIST))

        self.assertEqual(page.status_code, 403)
        self.run_action("create_units", element, post="yes")
        self.assertIsNone(self.fresh(element).asset)

    def test_asks_first_and_says_the_units_become_public(self):
        element = self.element(1, needs_check=True, match_note="50 to 150 m")
        units = Asset.objects.count()

        page = self.run_action("create_units", element)

        self.assertTemplateUsed(page, CREATE_CONFIRM)
        for part in (
            "public at once",
            "open equipment download",
            "node 1",
            "Lift at ",
            self.station.display_name,
            "50 to 150 m",
            f'value="{element.pk}"',
        ):
            self.assertContains(page, part)
        self.assertEqual(Asset.objects.count(), units)  # not yet

    def private(self, osm_id: int, access: str) -> OsmElement:
        element = self.element(osm_id)
        element.tags = {"highway": "elevator", "access": access}
        element.save()
        return element

    def test_refuses_an_element_openstreetmap_says_is_private(self):
        elements = self.private(1, "private"), self.private(2, "no")
        units = Asset.objects.count()

        done = self.run_action("create_units", *elements, post="yes")

        self.assertEqual(Asset.objects.count(), units)
        self.assertIn("private or no access", " ".join(messages(done)))

    def test_a_private_element_can_still_be_linked(self):
        element = self.private(1, "private")

        self.run_action("link_to_unit", element, post="yes", target=str(self.lift.pk))

        self.assertEqual(self.fresh(element).asset, self.lift)


class LinkTests(OsmAdminTestCase):
    def setUp(self):
        super().setUp()
        self.elsewhere = Station.objects.create(display_name="Glenmarie")
        self.other_lift = Asset.objects.create(
            station=self.elsewhere,
            asset_type=AssetType.LIFT,
            status=AssetStatus.IN_OPERATION,
            short_description="Lift elsewhere",
        )
        self.escalator = Asset.objects.create(
            station=self.station,
            asset_type=AssetType.ESCALATOR,
            status=AssetStatus.IN_OPERATION,
            short_description="Escalator here",
        )

    def test_asks_which_unit_of_the_station_and_class_then_links(self):
        one, two = self.element(1), self.element(2, needs_check=True)
        before = Asset.objects.values().get(pk=self.lift.pk)

        page = self.run_action("link_to_unit", one, two)

        self.assertTemplateUsed(page, CONFIRM)
        self.assertContains(page, f'name="target" value="{self.lift.pk}"')
        self.assertNotContains(page, "Lift elsewhere")
        self.assertNotContains(page, "Escalator here")
        self.assertIsNone(self.fresh(one).asset)  # not yet

        done = self.run_action(
            "link_to_unit", one, two, post="yes", target=str(self.lift.pk)
        )

        self.assertEqual(self.fresh(one).asset, self.lift)
        self.assertEqual(self.fresh(two).asset, self.lift)
        self.assertFalse(self.fresh(two).needs_check)
        self.assertEqual(Asset.objects.values().get(pk=self.lift.pk), before)
        self.assertIn("Linked 2 elements to Lift A.", messages(done))

    def test_one_station_and_class_at_a_time(self):
        one = self.element(1)
        two = self.element(2, AssetType.ESCALATOR)

        done = self.run_action("link_to_unit", one, two)

        self.assertIn("Select elements of one station and class.", messages(done))

    def test_a_unit_of_another_station_or_class_is_refused(self):
        element = self.element(1)
        for target in (self.other_lift, self.escalator):
            done = self.run_action(
                "link_to_unit", element, post="yes", target=str(target.pk)
            )

            self.assertIsNone(self.fresh(element).asset)
            self.assertIn("nothing linked", " ".join(messages(done)))

    def test_link_element_itself_refuses_another_station_or_class(self):
        # The admin page offers no such unit, so only a direct call reaches this.
        element = self.element(1)
        for target in (self.other_lift, self.escalator):
            with self.assertRaisesMessage(osm_units.Refused, "at its station"):
                osm_units.link_element(element.pk, target.pk)

        self.assertIsNone(self.fresh(element).asset)

    def test_leaves_linked_rejected_and_ambiguous_ones(self):
        second = Asset.objects.create(
            station=self.station,
            asset_type=AssetType.LIFT,
            status=AssetStatus.IN_OPERATION,
        )
        linked = self.element(1, asset=second)
        rejected = self.element(2, rejected=True)
        ambiguous = self.element(3, ambiguous=True)

        done = self.run_action(
            "link_to_unit",
            linked,
            rejected,
            ambiguous,
            post="yes",
            target=str(self.lift.pk),
        )

        self.assertEqual(self.fresh(linked).asset, second)
        self.assertIsNone(self.fresh(rejected).asset)
        self.assertIsNone(self.fresh(ambiguous).asset)
        self.assertIn("Not linked", " ".join(messages(done)))


class UnlinkAndRejectTests(OsmAdminTestCase):
    def test_unlink_leaves_the_unit_as_it_is(self):
        element = self.element(1, asset=self.lift)

        done = self.run_action("unlink_units", element)

        self.assertIsNone(self.fresh(element).asset)
        self.assertTrue(Asset.objects.filter(pk=self.lift.pk).exists())
        self.assertIn("Unlinked 1 element.", messages(done))

    def test_reject(self):
        element = self.element(1)
        linked = self.element(2, asset=self.lift)

        done = self.run_action("reject_elements", element, linked)

        self.assertTrue(self.fresh(element).rejected)
        self.assertFalse(self.fresh(linked).rejected)
        text = " ".join(messages(done))
        self.assertIn("Rejected 1 element.", text)
        self.assertIn("Unlink it first", text)


class PageTests(OsmAdminTestCase):
    def test_lists_and_filters(self):
        elsewhere = Station.objects.create(display_name="Glenmarie")
        self.element(1, asset=self.lift)
        self.element(2, ambiguous=True)
        self.element(3, AssetType.ESCALATOR, station=elsewhere, needs_check=True)
        url = reverse(CHANGELIST)

        page = self.client.get(url)

        self.assertContains(page, "https://www.openstreetmap.org/node/1")
        self.assertContains(page, 'rel="noopener noreferrer"')
        self.assertContains(page, "Lift A")  # the linked unit, by name
        self.assertEqual(
            action_names(page) - {""},
            {"create_units", "link_to_unit", "unlink_units", "reject_elements"},
        )
        for query, count in (
            ("linked=yes", 1),
            ("linked=no", 2),
            ("ambiguous__exact=1", 1),
            ("needs_check__exact=1", 1),
            ("rejected__exact=0", 3),
            (f"station__id__exact={self.station.pk}", 2),
            (f"station__id__exact={elsewhere.pk}", 1),
            ("kind__exact=ESCALATOR", 1),
        ):
            with self.subTest(query):
                page = self.client.get(f"{url}?{query}")
                self.assertEqual(page.context["cl"].result_count, count)

    def test_the_list_shows_what_the_import_noted(self):
        self.element(1, match_note="Also within 150 m: Bravo.")

        page = self.client.get(reverse(CHANGELIST))

        self.assertContains(page, "Also within 150 m: Bravo.")

    def test_seeing_the_table_is_not_enough_to_decide(self):
        element = self.element(1)
        self.client.force_login(staff("looker", ("operation.view_osmelement",)))

        page = self.client.get(reverse(CHANGELIST))

        self.assertEqual((page.status_code, action_names(page)), (200, set()))
        self.run_action("reject_elements", element)
        self.change(element, station=self.station.pk, rejected="on")
        self.assertFalse(self.fresh(element).rejected)

    def change(self, element: OsmElement, **data: object):
        url = reverse("admin:operation_osmelement_change", args=[element.pk])
        return self.client.post(url, data, follow=True)

    def test_correcting_the_station_confirms_it(self):
        elsewhere = Station.objects.create(display_name="Glenmarie")
        element = self.element(
            1,
            ambiguous=True,
            needs_check=True,
            match_note="Also within 150 m",
            match_distance_m=60,
        )

        done = self.change(element, station=elsewhere.pk)

        self.assertEqual(done.status_code, 200)
        element = self.fresh(element)
        self.assertEqual(element.station, elsewhere)
        self.assertTrue(element.station_confirmed)
        self.assertEqual(
            (element.ambiguous, element.needs_check, element.match_note),
            (False, False, ""),
        )
        self.assertIsNone(element.match_distance_m)

    def test_confirming_the_station_as_it_is_clears_the_marks(self):
        element = self.element(1, ambiguous=True, needs_check=True, match_distance_m=60)

        self.change(element, station=self.station.pk, station_confirmed="on")

        element = self.fresh(element)
        self.assertEqual((element.ambiguous, element.needs_check), (False, False))
        self.assertEqual(element.match_distance_m, 60)

    def test_a_linked_element_keeps_its_station(self):
        elsewhere = Station.objects.create(display_name="Glenmarie")
        element = self.element(1, asset=self.lift)

        self.change(element, station=elsewhere.pk, rejected="on")

        element = self.fresh(element)
        self.assertEqual((element.station, element.rejected), (self.station, False))

    def test_the_element_page_shows_what_there_is_to_decide(self):
        free = self.element(1, match_note="50 to 150 m from the station.")
        linked = self.element(2, asset=self.lift)
        for element, expected, editable in (
            (free, "50 to 150 m", True),
            (linked, "Lift A", False),
        ):
            url = reverse("admin:operation_osmelement_change", args=[element.pk])

            page = self.client.get(url)

            self.assertContains(page, expected)
            self.assertContains(page, "highway")  # its tags
            self.assertContains(page, f"openstreetmap.org/node/{element.osm_id}")
            assert_field = self.assertContains if editable else self.assertNotContains
            assert_field(page, 'name="station"')

    def test_rejection_can_be_taken_back(self):
        element = self.element(1, rejected=True)

        self.change(element, station=self.station.pk)

        self.assertFalse(self.fresh(element).rejected)

    def test_nothing_is_added_or_deleted_by_hand(self):
        element = self.element(1)
        for url in (
            reverse("admin:operation_osmelement_add"),
            reverse("admin:operation_osmelement_delete", args=[element.pk]),
        ):
            self.assertEqual(self.client.get(url).status_code, 403)
