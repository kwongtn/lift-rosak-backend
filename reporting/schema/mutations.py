"""Writes of the equipment fault API (build notes 6, phase 1a). Signed-in users only
(`IsLoggedIn` on each root field); the services read the moderator clearance, the
block and the kill switch themselves. No reCAPTCHA: the daily limits cover abuse.

Each write is one service call through one `sync_to_async` (its transaction and
locks cannot span awaits). Expected outcomes come back in `AssetReportResult`;
malformed input (`FaultInputError`) raises the usual GraphQL error. Input times are
converted to naive Kuala Lumpur here, at the boundary.

Only the rider writes are wired. The admin-only services (`merge_units`,
`verify_unit`, `settle_team_claim`, `retract_all_by_user`) check no permission
themselves and must never get a mutation; moderation mutations arrive in 1b.
"""

from collections.abc import Callable
from datetime import datetime

import strawberry
from asgiref.sync import sync_to_async
from graphql import GraphQLError
from strawberry.types import Info

from reporting.schema.enums import AssetReportError, AssetReportOutcome
from reporting.schema.inputs import ReportAssetProblemInput, ReportAssetWorkingInput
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


async def _respond(info: Info, call: Callable[[], FaultResult]) -> AssetReportResult:
    """Run the write, then drop what this request's loaders hold about entries and
    claims: the result's fields, and any later mutation of the same document, read
    the log as the write left it."""
    answer = await sync_to_async(_run)(call)
    loaders = info.context.loaders["reporting"]
    loaders["entries_loader"].clear_all()
    loaders["viewer_claims_loader"].clear_all()
    return answer


def _writer(info: Info) -> Writer:
    return Writer.user(info.context.user.pk)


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
    from incident.schema.mutations.shared import naive_kl  # no module-level edge

    issue_id = value(input.issue_id)
    seen = value(input.seen_last_broken_at)
    writer = _writer(info)
    asset_id = int_id(input.asset_id, "assetId")
    issue = None if issue_id is None else uuid_id(issue_id, "issueId")
    seen_at = naive_kl(seen) if isinstance(seen, datetime) else None
    return await _respond(
        info,
        lambda: faults.report_working(
            writer,
            asset_id=asset_id,
            client_key=input.client_key,
            issue_id=issue,
            seen_last_broken_at=seen_at,
        ),
    )


async def retract_asset_entry(info: Info, entry_id: strawberry.ID) -> AssetReportResult:
    """Undo the viewer's own entry within 15 minutes. "Not found" and "not yours"
    answer alike (`CHANGED`)."""
    writer = _writer(info)
    return await _respond(info, lambda: faults.retract(writer, str(entry_id)))
