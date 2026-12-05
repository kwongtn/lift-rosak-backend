"""Writes of the equipment fault API (build notes 6). Signed-in users only
(`IsLoggedIn` on each root field); the services read the moderator clearance, the
block and the kill switches themselves. No reCAPTCHA: the daily limits cover abuse.

Each write is one service call through one `sync_to_async` (its transaction and
locks cannot span awaits). Expected outcomes come back in `AssetReportResult`;
malformed input (`FaultInputError`) raises the usual GraphQL error. Input times are
converted to naive Kuala Lumpur here, at the boundary.

The moderators' mutations call services that read the clearance first
(`moderate_issue`, `moderate_entry`, `moderate_unit`). The services behind them
(`merge_units`, `verify_unit`, `unverify_unit`, `set_unit_hidden`) and the admin-only
ones (`settle_team_claim`, `retract_all_by_user`) check no permission themselves and
must never get a mutation of their own.
"""

import uuid
from collections.abc import Callable
from datetime import datetime

import strawberry
from asgiref.sync import sync_to_async
from graphql import GraphQLError
from strawberry.types import Info

from reporting.schema.enums import (
    AssetReportError,
    AssetReportOutcome,
    NoteFlagReason,
)
from reporting.schema.inputs import (
    ModerateAssetEntryInput,
    ModerateAssetIssueInput,
    ModerateAssetUnitInput,
    ReportAssetProblemInput,
    ReportAssetWorkingInput,
)
from reporting.schema.loaders import public_issues
from reporting.schema.resolvers import int_id, new_unit_from, uuid_id, value
from reporting.schema.scalars import AssetIssue, AssetReportResult
from reporting.services import faults
from reporting.services.faults import FaultInputError, FaultResult, Writer


def _write(call: Callable[[], FaultResult]) -> FaultResult:
    """Run one service write; refused input becomes the usual GraphQL error."""
    try:
        return call()
    except FaultInputError as exc:
        raise GraphQLError(str(exc)) from exc
    except PermissionError as exc:  # a rider calling a moderator write
        raise GraphQLError("Moderators only.") from exc


def _answer(result: FaultResult) -> AssetReportResult:
    """The result, with its issue only if anyone may see it: an issue the write left
    dismissed (withdrawn, combined) or on a hidden unit gives `issue: null`."""
    issue = None
    if result.issue_id is not None:
        issue = public_issues().filter(pk=result.issue_id).first()
    return AssetReportResult(
        issue=AssetIssue.of(issue) if issue is not None else None,
        entry_id=strawberry.ID(result.entry_id) if result.entry_id else None,
        asset_id=strawberry.ID(str(result.asset_id)) if result.asset_id else None,
        joined_existing=result.joined_existing,
        outcome=AssetReportOutcome(result.outcome) if result.outcome else None,
        error=AssetReportError(result.error.value) if result.error else None,
        similar_asset_ids=[strawberry.ID(str(pk)) for pk in result.similar_asset_ids],
    )


def _run(call: Callable[[], FaultResult]) -> AssetReportResult:
    return _answer(_write(call))


# what a write can change; the moderator clearance it cannot
_STALE_AFTER_A_WRITE = (
    "entries_loader",
    "unit_loader",
    "texts_loader",
    "viewer_claims_loader",
    "note_loader",
    "note_target_loader",
)


async def _respond(info: Info, call: Callable[[], FaultResult]) -> AssetReportResult:
    """Run the write, then drop what this request's loaders hold about units, entries,
    claims and notes: the result's fields, and any later mutation of the same
    document, read the log as the write left it."""
    answer = await sync_to_async(_run)(call)
    loaders = info.context.loaders["reporting"]
    for name in _STALE_AFTER_A_WRITE:
        loaders[name].clear_all()
    return answer


def _writer(info: Info) -> Writer:
    return Writer.user(info.context.user.pk)


def _kl(moment: object) -> datetime | None:
    """A client's time as the database stores it (naive Kuala Lumpur), or None."""
    from incident.schema.mutations.shared import naive_kl  # no module-level edge

    return naive_kl(moment) if isinstance(moment, datetime) else None


async def report_asset_problem(
    info: Info, input: ReportAssetProblemInput
) -> AssetReportResult:
    """A "broken" claim: opens an issue or joins the open one. Send `issueId`
    whenever the screen shows an open issue; if that issue has closed meanwhile,
    this opens a new one (`joinedExisting: false`)."""
    asset_id = value(input.asset_id)
    issue_id = value(input.issue_id)
    new_unit = value(input.new_unit)
    writer = _writer(info)
    kwargs = dict(
        client_key=input.client_key,
        asset_id=None if asset_id is None else int_id(asset_id, "assetId"),
        new_unit=None if new_unit is None else new_unit_from(new_unit),  # type: ignore[arg-type]
        issue_id=None if issue_id is None else uuid_id(issue_id, "issueId"),
        problem=value(input.problem) or "",
        label_seen=value(input.label_seen) or "",
        note=value(input.note) or "",
    )
    return await _respond(
        info,
        lambda: faults.report_problem(writer, **kwargs),  # type: ignore[arg-type]
    )


async def report_asset_working(
    info: Info, input: ReportAssetWorkingInput
) -> AssetReportResult:
    """An "It works now" claim. A moderator must send `seenLastBrokenAt` (the
    issue's `lastBrokenAt` as their page showed it) with `issueId`, or nothing
    closes (`CHANGED`)."""
    issue_id = value(input.issue_id)
    writer = _writer(info)
    asset_id = int_id(input.asset_id, "assetId")
    issue = None if issue_id is None else uuid_id(issue_id, "issueId")
    seen_at = _kl(value(input.seen_last_broken_at))
    note = value(input.note) or ""
    return await _respond(
        info,
        lambda: faults.report_working(
            writer,
            asset_id=asset_id,
            client_key=input.client_key,
            issue_id=issue,
            seen_last_broken_at=seen_at,
            note=note,  # type: ignore[arg-type]
        ),
    )


async def retract_asset_entry(info: Info, entry_id: strawberry.ID) -> AssetReportResult:
    """Undo the viewer's own entry within 15 minutes. "Not found" and "not yours"
    answer alike (`CHANGED`)."""
    writer = _writer(info)
    return await _respond(info, lambda: faults.retract(writer, str(entry_id)))


async def add_my_asset_note(
    info: Info, entry_id: strawberry.ID, note: str, client_key: uuid.UUID
) -> AssetReportResult:
    """Add a note to the viewer's own claim after sending it, while
    `IssueEntry.viewerCanAddNote` says so (`faults.note_targets`). It counts in
    nothing. The result's `entryId` is the note's, for undo."""
    writer = _writer(info)
    return await _respond(
        info,
        lambda: faults.add_note(writer, str(entry_id), note, client_key=client_key),
    )


async def remove_my_asset_note(
    info: Info, entry_id: strawberry.ID
) -> AssetReportResult:
    """ "Remove my note": always allowed to its writer; the claim still counts."""
    writer = _writer(info)
    return await _respond(info, lambda: faults.remove_note(writer, str(entry_id)))


async def flag_asset_note(
    info: Info, entry_id: strawberry.ID, reason: NoteFlagReason
) -> AssetReportResult:
    """Flag an entry's note: an account at least a day old, once per note."""
    writer = _writer(info)
    return await _respond(
        info,
        lambda: faults.flag_note(writer, str(entry_id), reason),  # type: ignore[arg-type]
    )


async def moderate_asset_issue(
    info: Info, input: ModerateAssetIssueInput
) -> AssetReportResult:
    """Moderators: dismiss an open issue (undo with the result's `entryId`) and/or
    mark it reviewed."""
    writer = _writer(info)
    issue = uuid_id(input.issue_id, "issueId")
    dismiss = value(input.dismiss)
    reviewed = bool(value(input.mark_reviewed))
    seen_at = _kl(value(input.seen_last_broken_at))
    return await _respond(
        info,
        lambda: faults.moderate_issue(
            writer,
            issue,
            dismiss=dismiss,  # type: ignore[arg-type]
            mark_reviewed=reviewed,
            seen_last_broken_at=seen_at,
        ),
    )


async def moderate_asset_entry(
    info: Info, input: ModerateAssetEntryInput
) -> AssetReportResult:
    """Moderators: hide or keep (restore) an entry's note; marks a team claim seen."""
    writer = _writer(info)
    entry_id = str(input.entry_id)
    hide = value(input.hide_note)
    return await _respond(
        info,
        lambda: faults.moderate_entry(writer, entry_id, hide_note=hide),  # type: ignore[arg-type]
    )


async def moderate_asset_unit(
    info: Info, input: ModerateAssetUnitInput
) -> AssetReportResult:
    """Moderators: verify a unit or take it back, hide or show it, or merge it into
    another (not undoable)."""
    writer = _writer(info)
    asset_id = int_id(input.asset_id, "assetId")
    verify = value(input.verify)
    hide = value(input.hide)
    target = value(input.merge_into_asset_id)
    merge_into = None if target is None else int_id(target, "mergeIntoAssetId")
    return await _respond(
        info,
        lambda: faults.moderate_unit(
            writer,
            asset_id,
            verify=verify,  # type: ignore[arg-type]
            hide=hide,  # type: ignore[arg-type]
            merge_into=merge_into,
        ),
    )
