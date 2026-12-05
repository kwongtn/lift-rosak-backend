"""`requestVerificationCode`: one live code per user, codes from `secrets`."""

from unittest.mock import patch

from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import RequestFactory, TestCase

from common import models as common_models
from common.admin import UserAdmin
from common.models import User, UserVerificationCode
from rosak.tests import execute_graphql_async

REQUEST_CODE = "mutation { requestVerificationCode { code } }"


class GetVerificationCodeTests(TestCase):
    def test_codes_come_from_secrets_and_span_six_digits(self):
        with patch.object(common_models.secrets, "randbelow", return_value=0) as rb:
            self.assertEqual(common_models.get_verification_code(), 100000)
        rb.assert_called_once_with(900000)

        with patch.object(common_models.secrets, "randbelow", return_value=899999):
            self.assertEqual(common_models.get_verification_code(), 999999)


class RequestVerificationCodeTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(firebase_id="request-code-uid")
        self.other = User.objects.create(firebase_id="request-code-other-uid")
        self.other_code = UserVerificationCode.objects.create(
            user=self.other, code=111111
        )

    async def _request(self) -> int:
        result = await execute_graphql_async(REQUEST_CODE, user=self.user)
        self.assertIsNone(result.errors)
        return result.data["requestVerificationCode"]["code"]

    async def _codes(self, user: User) -> list[int]:
        return [
            code
            async for code in UserVerificationCode.objects.filter(
                user_id=user.id
            ).values_list("code", flat=True)
        ]

    async def test_a_new_code_replaces_the_users_earlier_codes(self):
        await UserVerificationCode.objects.acreate(user=self.user, code=222222)

        with patch.object(
            common_models, "get_verification_code", side_effect=[444444, 555555]
        ):
            self.assertEqual(await self._request(), 444444)
            self.assertEqual(await self._codes(self.user), [444444])

            self.assertEqual(await self._request(), 555555)

        self.assertEqual(await self._codes(self.user), [555555])
        self.assertEqual(await self._codes(self.other), [111111])

    async def test_a_colliding_code_is_drawn_again(self):
        with patch.object(
            common_models, "get_verification_code", side_effect=[111111, 333333]
        ):
            code = await self._request()

        self.assertEqual(code, 333333)
        self.assertEqual(await self._codes(self.user), [333333])
        self.assertEqual(await self._codes(self.other), [111111])

    async def test_endless_collisions_give_an_error_and_keep_the_old_code(self):
        await UserVerificationCode.objects.acreate(user=self.user, code=222222)

        with patch.object(common_models, "get_verification_code", return_value=111111):
            result = await execute_graphql_async(REQUEST_CODE, user=self.user)

        self.assertIsNotNone(result.errors)
        self.assertEqual(await self._codes(self.user), [222222])
        self.assertEqual(await self._codes(self.other), [111111])


class UserAdminUnlinkTelegramTests(TestCase):
    """A rider who lost their Telegram account cannot /unlink: an admin clears it."""

    def test_action_clears_telegram_id_to_null_for_several_users(self):
        first = User.objects.create(firebase_id="admin-unlink-1", telegram_id="1")
        second = User.objects.create(firebase_id="admin-unlink-2", telegram_id="2")
        kept = User.objects.create(firebase_id="admin-unlink-3", telegram_id="3")
        model_admin = UserAdmin(User, AdminSite())

        with patch.object(model_admin, "message_user"):
            model_admin.unlink_telegram(
                request=None, queryset=User.objects.filter(id__in=[first.id, second.id])
            )

        # NULL, not "": the column is unique, and the admin form saves "".
        self.assertEqual(
            list(
                User.objects.filter(id__in=[first.id, second.id]).values_list(
                    "telegram_id", flat=True
                )
            ),
            [None, None],
        )
        self.assertEqual(User.objects.get(id=kept.id).telegram_id, "3")

    def test_action_is_only_offered_with_the_change_permission_on_users(self):
        model_admin = UserAdmin(User, AdminSite())
        staff = get_user_model().objects.create_user("unlink-staff", is_staff=True)

        def offered(codename: str) -> bool:
            staff.user_permissions.add(
                Permission.objects.get(
                    content_type__app_label="common", codename=codename
                )
            )
            request = RequestFactory().get("/")
            # Fetched again: Django caches a user's permissions on the instance.
            request.user = get_user_model().objects.get(pk=staff.pk)
            return "unlink_telegram" in model_admin.get_actions(request)

        self.assertFalse(offered("view_user"))
        self.assertTrue(offered("change_user"))
