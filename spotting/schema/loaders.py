from collections import defaultdict

from django.db.models import Count, Q
from strawberry.dataloader import DataLoader

from spotting.models import Event, EventMedia, EventRead, LocationEvent


async def batch_load_reporter_from_event(keys):
    events = Event.objects.filter(
        id__in=[key for key in keys],
        is_anonymous=False,
    ).select_related("reporter")

    event_dict = defaultdict()
    async for event in events:
        event_dict[event.id] = event.reporter

    return [event_dict.get(key, None) for key in keys]


async def batch_load_is_read_from_event(keys):
    filter = Q()
    for key in keys:
        filter |= Q(Q(event_id=key[0]) & Q(reader_id=key[1]))

    event_read_list = []
    async for read_obj in EventRead.objects.filter(filter):
        event_read_list.append((read_obj.event_id, read_obj.reader_id))

    return [(key[0], key[1]) in event_read_list for key in keys]


async def batch_load_location_event_from_event(keys):
    event_dict = defaultdict()
    # select_related: the resolver needs event.is_anonymous / reporter_id to decide
    # visibility, and this keeps that to the same single query.
    async for location_event in LocationEvent.objects.select_related("event").filter(
        event_id__in=keys
    ):
        event_dict[location_event.event_id] = location_event

    return [event_dict.get(key, None) for key in keys]


async def batch_load_media_count_from_event(keys):
    from common.schema.loaders import hidden_media

    counts = {
        str(event_id): count
        async for event_id, count in EventMedia.objects.filter(event_id__in=keys)
        .exclude(hidden_media("media__"))
        .values("event_id")
        .annotate(count=Count("id"))
        .values_list("event_id", "count")
    }

    return [counts.get(str(key), 0) for key in keys]


async def batch_load_media_from_event(keys):
    from common.schema.loaders import hidden_media

    event_dict = defaultdict(list)
    async for event_media in (
        EventMedia.objects.filter(event_id__in=keys)
        .exclude(hidden_media("media__"))
        .select_related("media")
    ):
        event_dict[event_media.event_id].append(event_media.media)

    return [event_dict.get(key, []) for key in keys]


async def batch_load_anonymous_uploader_from_media(keys):
    """media id -> uploader id when strangers may not see the uploader
    (`uploader_hidden_media`: on an anonymous spotting, or linked to nothing); else
    None.

    One query however many photos a request lists. It only says WHOSE photo it is;
    the viewer check stays in `viewer_can_see_uploader`.
    """
    from common.models import Media
    from common.schema.loaders import uploader_hidden_media

    # By string: a key in another form than the row's UUID would miss and show the
    # uploader.
    rows = {
        str(media_id): uploader_id
        async for media_id, uploader_id in Media.objects.filter(id__in=keys)
        .filter(uploader_hidden_media())
        .values_list("id", "uploader_id")
    }

    return [rows.get(str(key)) for key in keys]


SpottingContextLoaders = {
    "is_read_from_event_loader": DataLoader(load_fn=batch_load_is_read_from_event),
    "location_event_from_event_loader": DataLoader(
        load_fn=batch_load_location_event_from_event
    ),
    "reporter_from_event_loader": DataLoader(load_fn=batch_load_reporter_from_event),
    "media_count_from_event_loader": DataLoader(
        load_fn=batch_load_media_count_from_event
    ),
    "media_from_event_loader": DataLoader(load_fn=batch_load_media_from_event),
    "anonymous_uploader_from_media_loader": DataLoader(
        load_fn=batch_load_anonymous_uploader_from_media
    ),
}
