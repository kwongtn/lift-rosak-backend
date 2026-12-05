import logging
import operator
from collections import defaultdict
from functools import reduce

from django.db.models import Exists, OuterRef, Q
from firebase_admin.exceptions import FirebaseError
from strawberry.dataloader import DataLoader

from common.models import Media
from rosak.permissions import has_admin_claim
from spotting.models import Event, EventMedia

logger = logging.getLogger(__name__)

# Legacy rows hold '' or NULL instead of a file. `~Q(file="")` alone keeps the NULL
# ones (SQL: NOT (file = '' AND file IS NOT NULL)), so the feed and its counts must
# exclude both with this.
FILELESS_MEDIA = Q(file="") | Q(file__isnull=True)


def hidden_media(prefix: str = "") -> Q:
    """Media no public path may list or count: its spotting was deleted, or an admin
    hid it. `prefix` reaches Media through a relation (`hidden_media("media__")`).
    """
    return Q(**{f"{prefix}hidden_at__isnull": False})


def linked_media() -> Q:
    """Media that some row links to: a spotting, an incident, a station, an asset or
    a report. Built from every relation to Media, so a new link table counts too.
    """
    links = {}  # one EXISTS per join table
    for rel in Media._meta.related_objects:
        if rel.many_to_many:
            links[rel.through] = rel.field.m2m_reverse_field_name()
        else:
            links[rel.related_model] = rel.field.name
    return reduce(
        operator.or_,
        (
            Q(Exists(model._base_manager.filter(**{field: OuterRef("pk")})))
            for model, field in links.items()
        ),
    )


def uploader_hidden_media() -> Q:
    """Media whose uploader only that user and admins may see: a photo on an
    anonymous spotting, or one linked to nothing (orphaned by a past deletion, or a
    deleted spotting's photo an admin unhid), which could name an anonymous reporter.
    """
    on_anonymous_spotting = Exists(
        EventMedia.objects.filter(media=OuterRef("pk"), event__is_anonymous=True)
    )
    return Q(on_anonymous_spotting) | ~linked_media()


async def batch_load_spottings_from_user(keys):
    events = Event.objects.filter(
        reporter_id__in=[key for key in keys],
    ).select_related("reporter")

    reporter_dict = defaultdict(set)
    async for event in events:
        reporter_dict[event.reporter_id].add(event)

    return [reporter_dict.get(key, set()) for key in keys]


async def batch_load_medias_from_period(keys):
    """The media of each (year, month, day) period, in id order.

    `month` / `day` are None for the coarser groupings of `mediasGroupByPeriod`, and
    the keys of one request can mix groupings, so each row is filed under the year,
    month and day key it matches.
    """
    buckets = {key: [] for key in keys}
    medias = (
        Media.objects.exclude(FILELESS_MEDIA | hidden_media())
        .filter(created__year__in={year for year, _, _ in keys})
        .order_by("id")
    )
    async for media in medias:
        created = media.created
        for key in (
            (created.year, None, None),
            (created.year, created.month, None),
            (created.year, created.month, created.day),
        ):
            if key in buckets:
                buckets[key].append(media)

    return [buckets[key] for key in keys]


async def batch_load_is_admin_from_user(keys):
    # has_admin_claim is an uncached Firebase call; loading it keeps that to one
    # call per viewer per request, however many rows ask.
    # Fail closed: a Firebase outage (quota, network, unavailable) must not fail the
    # field. The viewer just gets the non-admin view; nothing hidden is ever shown.
    is_admin = []
    for user in keys:
        try:
            is_admin.append(await has_admin_claim(user))
        except FirebaseError as exc:
            logger.warning(
                "Admin claim lookup failed; treating viewer as non-admin: %s", exc
            )
            is_admin.append(False)
    return is_admin


CommonContextLoaders = {
    "spottings_from_user_loader": DataLoader(load_fn=batch_load_spottings_from_user),
    "medias_from_period_loader": DataLoader(load_fn=batch_load_medias_from_period),
    "is_admin_from_user_loader": DataLoader(load_fn=batch_load_is_admin_from_user),
}
