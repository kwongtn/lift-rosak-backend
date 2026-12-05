"""Types of the equipment fault API (build notes 6, phases 1a and 1b).

Plain Strawberry types built by the resolvers, never auto-mapped from a model or from
the rules' dataclasses: no field can reach `Report.reporter`, `Vote.user` or a user ID
held by `lifecycle.Entry`, `Evaluation` or `Phase` (they leave as counts and as
`isMine`). Fields that depend on the viewer read `info.context.user`; the moderators'
fields (`needsReview`, `labelSeen`, `locationHint`, `flags`) are null for everyone
else.
"""

import uuid
from datetime import date, datetime
from typing import List, Optional

import strawberry
from graphql import GraphQLError
from strawberry.types import Info

from operation.asset_classes import REGISTRY
from operation.enums import AssetStatus
from operation.models import Asset as AssetModel
from operation.schema.scalars import Asset
from reporting.models import Issue
from reporting.schema.enums import (
    ENTRY_KINDS,
    AssetReportError,
    AssetReportOutcome,
    IssueEntryKind,
    IssueResolution,
    IssueSeverity,
    IssueState,
    NoteFlagReason,
    NoteState,
    UnitStatusCode,
)
from reporting.schema.loaders import IssueLog, NoteFacts
from reporting.services import faults, lifecycle, notes
from reporting.services.lifecycle import Entry, EntryKind

MAX_ENTRIES = 200


def _loaders(info: Info) -> dict:
    return info.context.loaders["reporting"]


def viewer_id(info: Info) -> int | None:
    user = info.context.user
    return user.pk if user else None


async def viewer_is_moderator(info: Info) -> bool:
    """The `ASSET_MODERATOR` clearance, looked up once per request. A blocked
    account is not a moderator."""
    user = info.context.user
    if not user or user.is_blocked:
        return False
    return await _loaders(info)["moderator_loader"].load(user.pk)


@strawberry.type
class AssetProblem:
    code: str
    label: str
    blocks_use: bool
    countable: bool
    tell_staff: bool


@strawberry.type
class AssetClass:
    code: str
    label: str
    step_free: bool
    has_ratings: bool
    problems: List[AssetProblem]


@strawberry.type
class AssetRules:
    """The thresholds of product spec 8.7 (`reporting.services.lifecycle`), the
    kill switch and the notes switch. Telegram reporting (phase 2) adds more."""

    enabled: bool
    riders_to_confirm: int = lifecycle.RIDERS_TO_CONFIRM
    riders_to_close: int = lifecycle.RIDERS_TO_CLOSE
    quiet_close_hours: int = lifecycle.QUIET_CLOSE_HOURS
    nudge_days_reported: int = lifecycle.NUDGE_DAYS_REPORTED
    nudge_days_confirmed: int = lifecycle.NUDGE_DAYS_CONFIRMED
    unknown_days_reported: int = lifecycle.UNKNOWN_DAYS_REPORTED
    unknown_days_confirmed: int = lifecycle.UNKNOWN_DAYS_CONFIRMED
    repeat_hours: int = lifecycle.REPEAT_HOURS
    undo_minutes: int = lifecycle.UNDO_MINUTES
    new_issues_per_day: int = lifecycle.NEW_ISSUES_PER_DAY
    entries_per_day: int = lifecycle.ENTRIES_PER_DAY
    min_account_age_days: int = lifecycle.MIN_ACCOUNT_AGE_DAYS
    closed_shown_hours: int = lifecycle.CLOSED_SHOWN_HOURS
    quiet_close_shown_days: int = lifecycle.QUIET_CLOSE_SHOWN_DAYS
    review_after_close_hours: int = lifecycle.REVIEW_AFTER_CLOSE_HOURS
    team_mark_review_days: int = lifecycle.TEAM_MARK_REVIEW_DAYS
    note_max_length: int = lifecycle.NOTE_MAX_LENGTH
    flags_per_day: int = lifecycle.FLAGS_PER_DAY
    flag_accounts_to_hide: int = lifecycle.FLAG_ACCOUNTS_TO_HIDE
    note_hold_hours: int = lifecycle.NOTE_HOLD_HOURS
    notes_enabled: bool = False


@strawberry.type
class NoteFlag:
    """How many flags a note has for one reason. Never who flagged."""

    reason: NoteFlagReason
    count: int


@strawberry.type
class IssuePhase:
    state: IssueState
    started_at: datetime
    ended_at: Optional[datetime]
    broken_count: int
    works_count: int
    rider_count: int


@strawberry.type
class IssueEntry:
    """One entry of an issue's log. Never identifies the writer: `id` is opaque
    (`r:` a report, `v:` a vote) and `isMine` is the only link to a person. Its note
    is the claim's own, or one added later (`noteAt` says when)."""

    id: strawberry.ID
    kind: IssueEntryKind
    at: datetime
    by_moderator: bool
    problem: Optional[str]
    is_mine: bool
    asset_pk: strawberry.Private[int]

    @strawberry.field(description="Moderators only; null for everyone else.")
    async def label_seen(self, info: Info) -> Optional[str]:
        return await self._text(info, 0)

    @strawberry.field(description="Moderators only; null for everyone else.")
    async def location_hint(self, info: Info) -> Optional[str]:
        return await self._text(info, 1)

    async def _text(self, info: Info, index: int) -> Optional[str]:
        if not await viewer_is_moderator(info):
            return None
        texts = await _loaders(info)["texts_loader"].load(str(self.id))
        return texts[index] or None

    async def _facts(self, info: Info) -> NoteFacts:
        return await _loaders(info)["note_loader"].load(str(self.id))

    async def _seen(self, info: Info) -> tuple[NoteState, str | None]:
        facts = await self._facts(info)
        viewer = viewer_id(info)
        return notes.seen_by(
            text=facts.text,
            removed=facts.removed,
            hidden=facts.hidden,
            team_claim=facts.team_claim,
            notes_on=facts.notes_on,
            withheld=facts.withheld,
            is_writer=viewer is not None and facts.writer_id == viewer,
            moderator=await viewer_is_moderator(info),
        )

    @strawberry.field(
        description="The public note. Null when the viewer may not read it; "
        "moderators also get hidden text."
    )
    async def note(self, info: Info) -> Optional[str]:
        return (await self._seen(info))[1]

    @strawberry.field
    async def note_state(self, info: Info) -> NoteState:
        return (await self._seen(info))[0]

    @strawberry.field(
        description="When the note was written: with the claim, or later. Null "
        "without a note."
    )
    async def note_at(self, info: Info) -> Optional[datetime]:
        return (await self._facts(info)).at

    @strawberry.field
    async def flagged_by_me(self, info: Info) -> bool:
        viewer = viewer_id(info)
        return viewer is not None and viewer in (await self._facts(info)).flagged_by

    @strawberry.field(description="Moderators only; null for everyone else.")
    async def flags(self, info: Info) -> Optional[List[NoteFlag]]:
        if not await viewer_is_moderator(info):
            return None
        return [
            NoteFlag(reason=NoteFlagReason(reason), count=count)
            for reason, count in (await self._facts(info)).flags
        ]

    @strawberry.field(
        description="Whether addMyAssetNote would take a note for this entry now."
    )
    async def viewer_can_add_note(self, info: Info) -> bool:
        if not self.is_mine:
            return False
        key = (viewer_id(info), self.asset_pk)
        return await _loaders(info)["note_target_loader"].load(key) == str(self.id)


def issue_entry(entry: Entry, viewer: int | None, asset_pk: int) -> IssueEntry | None:
    """The API's view of one live entry; None for a hold row (never returned)."""
    kind = ENTRY_KINDS.get(entry.kind)
    if kind is None:
        return None
    return IssueEntry(
        id=strawberry.ID(entry.id),
        kind=kind,
        at=entry.at,
        by_moderator=entry.from_moderator,
        problem=entry.problem or None,
        is_mine=viewer is not None and entry.user_id == viewer,
        asset_pk=asset_pk,
    )


@strawberry.type
class AssetIssue:
    """An issue anyone may see (`loaders.public_issues()`). Counts come from the
    live entries; `mySide`, `myLastEntry` and `entries.isMine` are the viewer's."""

    id: strawberry.ID
    severity: IssueSeverity
    problem: str
    position: int
    state: IssueState
    resolution: Optional[IssueResolution]
    rider_count: int = strawberry.field(
        description='Riders with a live "broken"; 0 means marked by a moderator.'
    )
    opened_at: datetime
    last_broken_at: datetime
    last_entry_at: datetime
    confirmed_at: Optional[datetime]
    first_working_at: Optional[datetime]
    closed_at: Optional[datetime]
    issue_pk: strawberry.Private[uuid.UUID]
    asset_pk: strawberry.Private[int]
    flagged: strawberry.Private[bool]

    @classmethod
    def of(cls, issue: Issue) -> "AssetIssue":
        """From a row of `public_issues()` (annotated with `resolution`)."""
        resolution = getattr(issue, "resolution", None)
        return cls(
            id=strawberry.ID(str(issue.pk)),
            severity=IssueSeverity(issue.severity),
            problem=issue.problem,
            position=issue.position,
            state=IssueState(issue.state),
            resolution=IssueResolution(resolution) if resolution else None,
            rider_count=issue.rider_count,
            opened_at=issue.opened_at,
            last_broken_at=issue.last_broken_at,
            last_entry_at=issue.last_entry_at,
            confirmed_at=issue.confirmed_at,
            first_working_at=issue.first_working_at,
            closed_at=issue.closed_at,
            issue_pk=issue.pk,
            asset_pk=issue.asset_id,
            flagged=issue.needs_review,
        )

    async def _log(self, info: Info) -> IssueLog:
        return await _loaders(info)["entries_loader"].load(self.issue_pk)

    async def _evaluation(self, info: Info) -> lifecycle.Evaluation:
        return (await self._log(info)).evaluation

    @strawberry.field
    async def asset(self, info: Info) -> Asset:
        unit = await _loaders(info)["unit_loader"].load(self.asset_pk)
        if unit is None:  # public issues belong to visible units
            raise GraphQLError("That unit is no longer listed.")
        return unit

    @strawberry.field(description='Riders\' "broken" reports and votes.')
    async def broken_report_count(self, info: Info) -> int:
        return (await self._evaluation(info)).broken_report_count

    @strawberry.field(description='Riders whose latest counted claim is "broken".')
    async def still_broken_count(self, info: Info) -> int:
        return lifecycle.tally(await self._evaluation(info))[0]

    @strawberry.field(
        description='"Works" counting towards closing since the latest "broken".'
    )
    async def works_count(self, info: Info) -> int:
        return lifecycle.tally(await self._evaluation(info))[1]

    @strawberry.field(
        description="BROKEN or WORKS: the button the viewer is counted on, else null."
    )
    async def my_side(self, info: Info) -> Optional[IssueEntryKind]:
        user_id = viewer_id(info)
        if user_id is None:
            return None
        side = lifecycle.side(await self._evaluation(info), user_id)
        return ENTRY_KINDS[side] if side is not None else None

    @strawberry.field
    async def phases(self, info: Info) -> List[IssuePhase]:
        return [
            IssuePhase(
                state=IssueState(phase.state.value),
                started_at=phase.started_at,
                ended_at=phase.ended_at,
                broken_count=phase.broken_count,
                works_count=phase.works_count,
                rider_count=phase.rider_count,
            )
            for phase in (await self._evaluation(info)).phases
        ]

    @strawberry.field(
        description="Oldest first: the `first` oldest, or with `last` the newest "
        "ones (`first` is then ignored). Both are 1 to 200."
    )
    async def entries(
        self, info: Info, first: Optional[int] = 100, last: Optional[int] = None
    ) -> List[IssueEntry]:
        first = 100 if first is None else first
        for name, size in (("first", first), ("last", last)):
            if size is not None and not 1 <= size <= MAX_ENTRIES:
                raise GraphQLError(f"{name} must be from 1 to {MAX_ENTRIES}.")
        viewer = viewer_id(info)
        shown = [
            entry
            for e in (await self._log(info)).ordered
            if (entry := issue_entry(e, viewer, self.asset_pk)) is not None
        ]
        return shown[:first] if last is None else shown[-last:]

    @strawberry.field(description="The viewer's latest live claim on this issue.")
    async def my_last_entry(self, info: Info) -> Optional[IssueEntry]:
        viewer = viewer_id(info)
        if viewer is None:
            return None
        mine = [
            e
            for e in (await self._log(info)).ordered
            if e.user_id == viewer and e.kind in (EntryKind.BROKEN, EntryKind.WORKING)
        ]
        return issue_entry(mine[-1], viewer, self.asset_pk) if mine else None

    @strawberry.field(description="Null unless the viewer is a moderator.")
    async def needs_review(self, info: Info) -> Optional[bool]:
        return self.flagged if await viewer_is_moderator(info) else None


@strawberry.type
class UnitStatus:
    """One visible unit with its status code (product spec 9.1) and the issues that
    decide it."""

    asset: Asset
    code: UnitStatusCode
    team_marked_at: Optional[datetime]
    expected_back_on: Optional[date]
    open_issues: List[AssetIssue]
    last_closed: Optional[AssetIssue]
    now: strawberry.Private[datetime]

    @classmethod
    def of(
        cls,
        unit: AssetModel,
        code: lifecycle.UnitStatusCode,
        open_issues: list[Issue],
        last_closed: Issue | None,
        now: datetime,
    ) -> "UnitStatus":
        marked = unit.status == AssetStatus.UNDER_MAINTENANCE
        return cls(
            asset=unit,  # type: ignore[arg-type]  # the model backs the Asset type
            code=UnitStatusCode(code),
            team_marked_at=unit.status_changed_at if marked else None,
            expected_back_on=unit.status_expected_back_on if marked else None,
            open_issues=[AssetIssue.of(issue) for issue in open_issues],
            last_closed=AssetIssue.of(last_closed) if last_closed else None,
            now=now,
        )

    @property
    def _unit(self) -> AssetModel:
        return self.asset  # type: ignore[return-value]

    async def _can_say(self, info: Info, kind: EntryKind) -> bool:
        """False while the viewer's claim of `kind` on the open issue would be
        ignored as a repeat (the same check as the write). Worked out once per issue,
        viewer and kind per request, however many aliases ask: the first board's
        `now` stands for the request (the boards of one request are milliseconds
        apart)."""
        user = info.context.user
        if not user or not self.open_issues:
            return True
        loaders = _loaders(info)
        log = await loaders["entries_loader"].load(self.open_issues[0].issue_pk)
        moderator = await viewer_is_moderator(info)
        # no await from here on: the first alias stores it before the next one looks
        key = (user.pk, kind)
        if key not in log.can_say:
            log.can_say[key] = not faults.would_be_repeat(
                user.pk,
                first_seen=user.created,
                moderator=moderator,
                kind=kind,
                entries=log.entries,
                now=self.now,
            )
        return log.can_say[key]

    @strawberry.field(description="The viewer's latest claim, team claims included.")
    async def my_last_entry(self, info: Info) -> Optional[IssueEntry]:
        user_id = viewer_id(info)
        if user_id is None:
            return None
        claims = await _loaders(info)["viewer_claims_loader"].load(
            (user_id, self._unit.pk)
        )
        if claims.latest is None:
            return None
        return issue_entry(claims.latest, user_id, self._unit.pk)

    @strawberry.field(
        description="False while a repeat is ignored; true signed out and on "
        "escalators (naming the other problem counts)."
    )
    async def viewer_can_say_broken(self, info: Info) -> bool:
        blocking = [p for p in REGISTRY[self._unit.asset_type].problems if p.blocks]
        if len(blocking) > 1:
            return True
        return await self._can_say(info, EntryKind.BROKEN)

    @strawberry.field(
        description="False while a repeat is ignored, and when nothing is open and "
        "the unit has no team mark."
    )
    async def viewer_can_say_works(self, info: Info) -> bool:
        if self.open_issues:
            return await self._can_say(info, EntryKind.WORKING)
        if self._unit.status != AssetStatus.UNDER_MAINTENANCE:
            return False  # nothing to say it works about: the write answers CHANGED
        user_id = viewer_id(info)
        if user_id is None or await viewer_is_moderator(info):
            return True
        claims = await _loaders(info)["viewer_claims_loader"].load(
            (user_id, self._unit.pk)
        )
        since = self.now - faults.REPEAT  # one team claim per rider per 12 hours
        return claims.team_claim_at is None or claims.team_claim_at <= since


@strawberry.type
class AssetReportResult:
    """What a write did: `outcome` when it worked, else `error`. `issue` is null
    when there is none to show (a dismissed or withdrawn issue included)."""

    issue: Optional[AssetIssue]
    entry_id: Optional[strawberry.ID]
    asset_id: Optional[strawberry.ID]
    joined_existing: bool
    outcome: Optional[AssetReportOutcome]
    error: Optional[AssetReportError]
    similar_asset_ids: List[strawberry.ID]


@strawberry.type
class AssetIssuePageInfo:
    has_next_page: bool
    end_cursor: Optional[str]


@strawberry.type
class AssetIssueEdge:
    cursor: str
    node: AssetIssue


@strawberry.type
class AssetIssueConnection:
    edges: List[AssetIssueEdge]
    page_info: AssetIssuePageInfo
