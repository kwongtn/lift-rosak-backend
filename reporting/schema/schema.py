from typing import List

import strawberry

from reporting.schema.mutations import (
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
    """Station equipment faults (phase 1a). Anyone may read; viewer fields are
    filled only for a signed-in viewer."""

    asset_classes: List[AssetClass] = strawberry.field(resolver=asset_classes)
    asset_rules: AssetRules = strawberry.field(resolver=asset_rules)
    unit_board: List[UnitStatus] = strawberry.field(resolver=unit_board)
    similar_assets: List[UnitStatus] = strawberry.field(resolver=similar_assets)
    asset_issues: AssetIssueConnection = strawberry.field(resolver=asset_issues)
    can_moderate_assets: bool = strawberry.field(resolver=can_moderate_assets)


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
