"""Root queries of the equipment fault API (build notes 6). Anyone may run them,
signed in or not; the viewer's fields are filled only for a signed-in viewer. The
moderators' list is in `moderation.py`.

A board (`unitBoard`, `similarAssets`) is one sync read of the units and their issues
(three queries), then the loaders batch every issue's entries and the viewer's claims,
so it costs the same number of queries for any number of units.
"""

import base64
import binascii
import uuid
from datetime import datetime, timedelta
from typing import List, Optional

import strawberry
from asgiref.sync import sync_to_async
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.utils import timezone
from graphql import GraphQLError
from strawberry.types import Info

from operation.asset_classes import REGISTRY
from operation.enums import AssetStatus
from operation.models import Asset, StationLine
from operation.schema.scalars import visible_units
from reporting.enums import OPEN_ISSUE_STATES, IssueState
from reporting.models import Issue
from reporting.schema.inputs import NewUnitInput
from reporting.schema.loaders import public_issues
from reporting.schema.scalars import (
    AssetClass,
    AssetIssue,
    AssetIssueConnection,
    AssetIssueEdge,
    AssetIssuePageInfo,
    AssetProblem,
    AssetRules,
    UnitStatus,
    viewer_is_moderator,
)
from reporting.services import faults, lifecycle
from reporting.services.faults import FaultInputError, NewUnit

# `unitBoard` with no filter at all (`problemsOnly` is never cut off)
BOARD_CAP = 200
ISSUES_PAGE_MAX = 50
_BIGINT = 2**63 - 1


def now() -> datetime:
    """Naive Kuala Lumpur, as the database stores times (`USE_TZ = False`)."""
    return timezone.now()


def int_id(value: object, name: str) -> int:
    """A numeric ID argument, or the usual GraphQL error."""
    try:
        number = int(str(value))
    except ValueError:
        raise GraphQLError(f"{name} must be a numeric ID.") from None
    if not 1 <= number <= _BIGINT:
        raise GraphQLError(f"{name} must be a numeric ID.")
    return number


def uuid_id(value: object, name: str) -> uuid.UUID:
    try:
        return uuid.UUID(str(value))
    except ValueError:
        raise GraphQLError(f"{name} must be an issue ID.") from None


def value(field: object) -> object:
    """A `Maybe` input: None when omitted or sent as null (both mean "not given")."""
    if field is None or field is strawberry.UNSET:
        return None
    return field.value  # type: ignore[attr-defined]


def new_unit_from(data: NewUnitInput) -> NewUnit:
    """The service's `NewUnit`; it validates the details itself."""
    line_id = value(data.line_id)
    return NewUnit(
        station_id=int_id(data.station_id, "stationId"),
        kind=data.kind.value,
        levels=[level.value for level in data.levels],
        floor_labels=value(data.floor_labels) or (),  # type: ignore[arg-type]
        location_hint=value(data.location_hint) or "",  # type: ignore[arg-type]
        line_id=None if line_id is None else int_id(line_id, "lineId"),
        platforms=value(data.platforms) or (),  # type: ignore[arg-type]
        entrance=value(data.entrance) or "",  # type: ignore[arg-type]
        going_up=value(data.going_up),  # type: ignore[arg-type]
        inside_gates=value(data.inside_gates),  # type: ignore[arg-type]
        is_different_unit=bool(data.is_different_unit),
    )


# -- boards ------------------------------------------------------------------------


def _could_show_a_problem(at: datetime) -> Q:
    """Units whose code can be other than NO_CURRENT_REPORTS: a team mark, an open
    issue, or a close recent enough to show (lifecycle.unit_status)."""
    shown_since = at - timedelta(days=lifecycle.QUIET_CLOSE_SHOWN_DAYS)
    issues = public_issues().filter(asset=OuterRef("pk"))
    return (
        Q(status=AssetStatus.UNDER_MAINTENANCE)
        | Exists(issues.filter(state__in=OPEN_ISSUE_STATES))
        | Exists(issues.filter(state=IssueState.RESOLVED, closed_at__gte=shown_since))
    )


def _board(
    units: QuerySet[Asset], at: datetime, *, problems_only: bool = False
) -> list[UnitStatus]:
    """Four queries: the units, their stations' lines, their open and recently
    closed issues, and each unit's latest closed issue."""
    if problems_only:
        units = units.filter(_could_show_a_problem(at))
    assets = list(
        units.select_related("station", "line").prefetch_related("station__lines")
    )
    ids = [asset.pk for asset in assets]
    shown_since = at - timedelta(days=lifecycle.QUIET_CLOSE_SHOWN_DAYS)
    issues = list(
        public_issues()
        .filter(asset_id__in=ids)
        .filter(
            Q(state__in=OPEN_ISSUE_STATES)
            | Q(state=IssueState.RESOLVED, closed_at__gte=shown_since)
        )
    )
    last_closed = {
        issue.asset_id: issue
        for issue in public_issues()
        .filter(asset_id__in=ids, state=IssueState.RESOLVED)
        .order_by("asset_id", "-closed_at", "-opened_at", "-id")
        .distinct("asset_id")
    }
    by_unit: dict[int, list[Issue]] = {pk: [] for pk in ids}
    for issue in issues:
        by_unit[issue.asset_id].append(issue)
    board = []
    for asset in assets:
        recent = by_unit[asset.pk]
        code = lifecycle.unit_status(
            at,
            recent,  # type: ignore[arg-type]  # annotated with `resolution`
            team_marked=asset.status == AssetStatus.UNDER_MAINTENANCE,
        )
        if problems_only and code == lifecycle.UnitStatusCode.NO_CURRENT_REPORTS:
            continue
        open_issues = [i for i in recent if i.state in OPEN_ISSUE_STATES]
        board.append(
            UnitStatus.of(asset, code, open_issues, last_closed.get(asset.pk), at)
        )
    return board


def _prime_units(info: Info, board: list[UnitStatus]) -> list[UnitStatus]:
    """`AssetIssue.asset` then reads the board's own units (no query)."""
    loader = info.context.loaders["reporting"]["unit_loader"]
    for status in board:
        loader.prime(status.asset.pk, status.asset)  # type: ignore[attr-defined]
    return board


def _stations_only_on(line_id: int) -> QuerySet[StationLine]:
    others = StationLine.objects.exclude(line_id=line_id).values("station_id")
    return (
        StationLine.objects.filter(line_id=line_id)
        .exclude(station_id__in=others)
        .values("station_id")
    )


async def unit_board(
    info: Info,
    station_id: Optional[strawberry.ID] = None,
    line_id: Optional[strawberry.ID] = None,
    asset_id: Optional[strawberry.ID] = None,
    problems_only: Optional[bool] = False,
) -> List[UnitStatus]:
    """Every visible unit with its status. Capped at 200 when no filter is given;
    `problemsOnly` returns every unit whose code is not NO_CURRENT_REPORTS and is
    never cut off. `lineId` also matches units with no line at stations served only
    by that line."""
    units = visible_units()
    filtered = False
    if station_id is not None:
        units = units.filter(station_id=int_id(station_id, "stationId"))
        filtered = True
    if line_id is not None:
        line = int_id(line_id, "lineId")
        units = units.filter(
            Q(line_id=line)
            | Q(line__isnull=True, station_id__in=_stations_only_on(line))
        )
        filtered = True
    if asset_id is not None:
        units = units.filter(pk=int_id(asset_id, "assetId"))
        filtered = True
    units = units.order_by("station_id", "asset_type", "short_description", "pk")
    problems = bool(problems_only)
    if not filtered and not problems:
        units = units[:BOARD_CAP]
    board = await sync_to_async(_board)(units, now(), problems_only=problems)
    return _prime_units(info, board)


def _similar(unit: NewUnit, at: datetime) -> list[UnitStatus]:
    candidates = [asset.pk for asset in faults.similar_units(unit)]
    units = visible_units().filter(pk__in=candidates).order_by("pk")
    return _board(units, at)


async def similar_assets(info: Info, input: NewUnitInput) -> List[UnitStatus]:
    """Listed units the described one may be (build notes 5.5), before anything is
    written. Malformed details raise the usual GraphQL error."""
    unit = new_unit_from(input)
    try:
        board = await sync_to_async(_similar)(unit, now())
    except FaultInputError as exc:
        raise GraphQLError(str(exc)) from exc
    return _prime_units(info, board)


# -- one unit's issues ---------------------------------------------------------------


def encode_cursor(opened_at: datetime, pk: uuid.UUID) -> str:
    return base64.b64encode(f"{opened_at.isoformat()}|{pk}".encode()).decode()


def decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        stamp, pk = base64.b64decode(cursor, validate=True).decode().split("|", 1)
        return datetime.fromisoformat(stamp), uuid.UUID(pk)
    except (binascii.Error, UnicodeDecodeError, ValueError):
        raise GraphQLError("after is not a cursor from assetIssues.") from None


def _issue_page(
    asset_pk: int, first: int, after: tuple[datetime, uuid.UUID] | None
) -> list[Issue]:
    issues = public_issues().filter(asset_id=asset_pk).order_by("-opened_at", "-id")
    if after is not None:
        opened_at, pk = after
        issues = issues.filter(
            Q(opened_at__lt=opened_at) | Q(opened_at=opened_at, id__lt=pk)
        )
    return list(issues[: first + 1])


async def asset_issues(
    info: Info,
    asset_id: strawberry.ID,
    first: Optional[int] = 20,
    after: Optional[str] = None,
) -> AssetIssueConnection:
    """A unit's issues, newest opened first, never a dismissed one. Keyset-paginated
    like the incident feeds: the cursor is base64("<opened_at iso>|<issue id>")."""
    first = 20 if first is None else first
    if not 1 <= first <= ISSUES_PAGE_MAX:
        raise GraphQLError(f"first must be from 1 to {ISSUES_PAGE_MAX}.")
    asset_pk = int_id(asset_id, "assetId")
    cursor = decode_cursor(after) if after is not None else None
    rows = await sync_to_async(_issue_page)(asset_pk, first, cursor)
    edges = [
        AssetIssueEdge(
            cursor=encode_cursor(issue.opened_at, issue.pk), node=AssetIssue.of(issue)
        )
        for issue in rows[:first]
    ]
    return AssetIssueConnection(
        edges=edges,
        page_info=AssetIssuePageInfo(
            has_next_page=len(rows) > first,
            end_cursor=edges[-1].cursor if edges else None,
        ),
    )


# -- reference data --------------------------------------------------------------------


def asset_classes() -> List[AssetClass]:
    return [
        AssetClass(
            code=code,
            label=kind.label,
            step_free=kind.step_free,
            has_ratings=kind.ratings,
            problems=[
                AssetProblem(
                    code=problem.code,
                    label=problem.label,
                    blocks_use=problem.blocks,
                    countable=problem.countable,
                    tell_staff=problem.tell_staff,
                )
                for problem in kind.problems
            ],
        )
        for code, kind in REGISTRY.items()
    ]


def _switches() -> tuple[bool, bool]:
    return faults.assets_enabled(), faults.notes_enabled()


async def asset_rules() -> AssetRules:
    enabled, notes_enabled = await sync_to_async(_switches)()
    return AssetRules(enabled=enabled, notes_enabled=notes_enabled)


async def can_moderate_assets(info: Info) -> bool:
    return await viewer_is_moderator(info)
