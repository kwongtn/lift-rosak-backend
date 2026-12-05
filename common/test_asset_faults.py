"""Station equipment fault tracking, package 1a-1: the `common` half.

The moderator clearance, the feature flag (seeded off), `User.is_blocked` and its
place in the Django admin.
"""

import importlib

from django.apps import apps as global_apps
from django.contrib.admin.sites import site
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from common.admin import UserAdmin
from common.enums import ClearanceType, FeatureFlagType
from common.models import Clearance, FeatureFlag, User

seed = importlib.import_module("common.migrations.0024_asset_fault_tracking")


class SeedTests(TestCase):
    def test_the_moderator_clearance_exists(self):
        self.assertEqual(ClearanceType.ASSET_MODERATOR, "ASSET_MODERATOR")
        self.assertTrue(Clearance.objects.filter(name="ASSET_MODERATOR").exists())

    def test_the_feature_flag_exists_and_is_off(self):
        self.assertEqual(FeatureFlagType.ASSET_FAULTS, "ASSET_FAULTS")
        self.assertFalse(FeatureFlag.objects.get(name="ASSET_FAULTS").enabled)

    def test_seeding_again_changes_nothing(self):
        # A flag someone already switched on, locally, stays as it is.
        FeatureFlag.objects.filter(name="ASSET_FAULTS").update(enabled=True)
        seed.add_rows(global_apps, None)
        self.assertEqual(FeatureFlag.objects.filter(name="ASSET_FAULTS").count(), 1)
        self.assertTrue(FeatureFlag.objects.get(name="ASSET_FAULTS").enabled)
        self.assertEqual(Clearance.objects.filter(name="ASSET_MODERATOR").count(), 1)

    def test_a_missing_row_is_seeded_off(self):
        FeatureFlag.objects.filter(name="ASSET_FAULTS").delete()
        Clearance.objects.filter(name="ASSET_MODERATOR").delete()
        seed.add_rows(global_apps, None)
        self.assertFalse(FeatureFlag.objects.get(name="ASSET_FAULTS").enabled)
        self.assertTrue(Clearance.objects.filter(name="ASSET_MODERATOR").exists())


class IsBlockedTests(TestCase):
    def test_default(self):
        user = User.objects.create(firebase_id="not-blocked")
        user.refresh_from_db()
        self.assertFalse(user.is_blocked)

    def test_a_pod_on_the_old_code_can_still_create_a_user(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO common_user (created, modified, firebase_id, nickname)"
                " VALUES (now(), now(), 'old-pod-user', '')"
            )
        self.assertFalse(User.objects.get(firebase_id="old-pod-user").is_blocked)


@override_settings(DEBUG_TOOLBAR_CONFIG={"SHOW_TOOLBAR_CALLBACK": lambda r: False})
class UserAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin_user = get_user_model().objects.create_superuser(
            "blocked-admin", "blocked-admin@example.com", "pw"
        )
        cls.blocked = User.objects.create(firebase_id="blocked-rider", is_blocked=True)
        cls.rider = User.objects.create(firebase_id="fine-rider")

    def test_filter_by_blocked(self):
        self.client.force_login(self.admin_user)
        response = self.client.get(
            reverse("admin:common_user_changelist"), {"is_blocked__exact": "1"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context["cl"].result_list), [self.blocked])

    def test_shown_in_the_list_and_read_only_on_the_form(self):
        model_admin = UserAdmin(User, site)
        request = RequestFactory().get("/")
        request.user = self.admin_user
        self.assertIn("is_blocked", model_admin.get_list_display(request))
        self.assertIn(
            "is_blocked", model_admin.get_readonly_fields(request, self.rider)
        )
        form_class = model_admin.get_form(request, self.rider)
        self.assertNotIn("is_blocked", form_class.base_fields)

    def test_change_page_opens(self):
        self.client.force_login(self.admin_user)
        response = self.client.get(
            reverse("admin:common_user_change", args=[self.blocked.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Is blocked")
