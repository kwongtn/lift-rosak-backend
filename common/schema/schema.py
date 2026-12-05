from typing import List, Optional
from uuid import UUID

import strawberry
import strawberry_django
from asgiref.sync import sync_to_async
from django.db.models import Count
from django.db.models.functions import ExtractDay, ExtractMonth, ExtractYear
from strawberry.relay import GlobalID
from strawberry.types import Info
from strawberry_django.relay import DjangoListConnection

from common.models import Media, User, UserVerificationCode, Vote
from common.schema.filters import MediaFilter
from common.schema.inputs import UserInput
from common.schema.loaders import FILELESS_MEDIA, hidden_media
from common.schema.scalars import (
    MediasGroupByPeriodScalar,
    MediaType,
    UserScalar,
    UserVerificationCodeScalar,
)
from common.utils import get_date_key
from generic.schema.enums import DateGroupings
from rosak.permissions import IsLoggedIn


@strawberry.type
class CommonScalars:
    medias: DjangoListConnection[MediaType] = strawberry_django.connection(
        filters=MediaFilter
    )

    @strawberry.field
    async def media(self, info: Info, id: strawberry.ID) -> Optional[MediaType]:
        """One photo by the Relay global id that `medias` nodes expose.

        Resolves through `MediaType.resolve_node`, which starts from the same
        default queryset and `MediaType.get_queryset` hook as the `medias`
        connection, so it never returns a row the feed hides. A missing,
        malformed or other-type id gives null, not an error: a stale shared
        link is "not found".
        """
        try:
            global_id = GlobalID.from_id(id)
            UUID(global_id.node_id)  # a non-UUID pk would make the ORM raise
        except ValueError:
            return None
        if global_id.type_name != MediaType.__strawberry_definition__.name:
            return None

        return await global_id.resolve_node(info)

    @strawberry.field(permission_classes=[IsLoggedIn])
    async def user(self, info: Info) -> UserScalar:
        if not info.context.user:
            return None

        from common.models import User

        return await User.objects.aget(id=info.context.user.id)

    @strawberry.field(permission_classes=[IsLoggedIn])
    async def my_votes_cast(self, info: Info) -> int:
        """Total votes (up + down) the caller has cast across all content types.

        Spec AC3: only the aggregate is public; what was voted on stays private —
        no list, no per-content-type breakdown. Single COUNT query, no N+1.
        """
        if not info.context.user:
            return 0

        return await Vote.objects.filter(user=info.context.user).acount()

    @strawberry.field
    async def public_user(self, info: Info, id: strawberry.ID) -> Optional[UserScalar]:
        """
        Fetch any user's public profile by ID.
        Public stats are always visible; historical spottings respect privacy flag.
        """
        try:
            from common.models import User

            return await User.objects.aget(firebase_id=id)
        except User.DoesNotExist:
            return None

    @strawberry.field
    async def medias_group_by_period(
        self, info: Info, type: DateGroupings
    ) -> List[MediasGroupByPeriodScalar]:
        # One GROUP BY in the database. `medias` is a lazy field, so a count-only
        # selection (the gallery's year slider) never loads a media row. `created`
        # is a naive local datetime (USE_TZ = False), so EXTRACT needs no time zone.
        groupings = {"year": ExtractYear("created")}

        if type in [DateGroupings.MONTH, DateGroupings.DAY]:
            groupings["month"] = ExtractMonth("created")

            if type == DateGroupings.DAY:
                groupings["day"] = ExtractDay("created")

        periods = (
            Media.objects.exclude(FILELESS_MEDIA | hidden_media())
            .values(**groupings)
            .annotate(count=Count("id"))
            .order_by(*groupings)
        )

        return [
            MediasGroupByPeriodScalar(
                type=type,
                date_key=get_date_key(
                    year=elem["year"],
                    month=elem.get("month", None),
                    day=elem.get("day", None),
                ),
                year=elem["year"],
                month=elem.get("month", None),
                day=elem.get("day", None),
                count=elem["count"],
            )
            async for elem in periods
        ]


@strawberry.type
class CommonMutations:
    #     create_medias: List[Media] = strawberry_django.mutations.create(MediaInput)
    #     delete_medias: List[Media] = strawberry_django.mutations.delete()

    @strawberry.mutation(permission_classes=[IsLoggedIn])
    async def update_user(self, input: UserInput, info: Info) -> UserScalar:
        user: User = info.context.user
        user.nickname = input.nickname

        if (
            input.spotting_data_public is not None
            and input.spotting_data_public is not strawberry.UNSET
        ):
            user.spotting_data_public = input.spotting_data_public.value

        await user.asave()

        return user

    @strawberry.mutation(permission_classes=[IsLoggedIn])
    async def request_verification_code(self, info: Info) -> UserVerificationCodeScalar:
        user: User = info.context.user

        return await sync_to_async(UserVerificationCode.issue_for_user)(user.id)
