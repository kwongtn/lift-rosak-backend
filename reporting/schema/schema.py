from typing import List

import strawberry

from reporting.schema.moderation import ModerationItem, asset_moderation_queue
from reporting.schema.mutations import (
    add_my_asset_note,
    flag_asset_note,
    moderate_asset_entry,
    moderate_asset_issue,
    moderate_asset_unit,
    remove_my_asset_note,
    report_asset_problem,
    report_asset_working,
    retract_asset_entry,
)
from reporting.schema.resolvers import (
    asset_classes,
    asset_issues,
    asset_rules,
    can_moderate_assets,
    similar_assets,
    unit_board,
)
from reporting.schema.scalars import (
    AssetClass,
    AssetIssueConnection,
    AssetReportResult,
    AssetRules,
    UnitStatus,
)
from rosak.permissions import IsLoggedIn


@strawberry.type
class ReportingScalars:
    """Station equipment faults. Anyone may read; viewer fields are filled only
    for a signed-in viewer."""

    asset_classes: List[AssetClass] = strawberry.field(resolver=asset_classes)
    asset_rules: AssetRules = strawberry.field(resolver=asset_rules)
    unit_board: List[UnitStatus] = strawberry.field(resolver=unit_board)
    similar_assets: List[UnitStatus] = strawberry.field(resolver=similar_assets)
    asset_issues: AssetIssueConnection = strawberry.field(resolver=asset_issues)
    can_moderate_assets: bool = strawberry.field(resolver=can_moderate_assets)
    asset_moderation_queue: List[ModerationItem] = strawberry.field(
        resolver=asset_moderation_queue
    )


@strawberry.type
class ReportingMutations:
    report_asset_problem: AssetReportResult = strawberry.mutation(
        resolver=report_asset_problem, permission_classes=[IsLoggedIn]
    )
    report_asset_working: AssetReportResult = strawberry.mutation(
        resolver=report_asset_working, permission_classes=[IsLoggedIn]
    )
    retract_asset_entry: AssetReportResult = strawberry.mutation(
        resolver=retract_asset_entry, permission_classes=[IsLoggedIn]
    )
    add_my_asset_note: AssetReportResult = strawberry.mutation(
        resolver=add_my_asset_note, permission_classes=[IsLoggedIn]
    )
    remove_my_asset_note: AssetReportResult = strawberry.mutation(
        resolver=remove_my_asset_note, permission_classes=[IsLoggedIn]
    )
    flag_asset_note: AssetReportResult = strawberry.mutation(
        resolver=flag_asset_note, permission_classes=[IsLoggedIn]
    )
    moderate_asset_issue: AssetReportResult = strawberry.mutation(
        resolver=moderate_asset_issue, permission_classes=[IsLoggedIn]
    )
    moderate_asset_entry: AssetReportResult = strawberry.mutation(
        resolver=moderate_asset_entry, permission_classes=[IsLoggedIn]
    )
    moderate_asset_unit: AssetReportResult = strawberry.mutation(
        resolver=moderate_asset_unit, permission_classes=[IsLoggedIn]
    )
