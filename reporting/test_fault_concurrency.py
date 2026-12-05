"""Station equipment faults, package 1a-2: writes that race (build notes 5.1).

Real threads, each with its own database connection, so the advisory locks are what
keeps the unit's log in order. A short sleep inside the locked section widens the
window: without the locks both writers would read "nothing open" and the second
would hit the one-open-issue index (or add a second unit).
"""

import threading
import time
import uuid
from collections.abc import Callable
from datetime import datetime
from unittest import mock

from django.contrib.gis.geos import Point
from django.db import connection
from django.test import TransactionTestCase

from common.enums import FeatureFlagType
from common.models import FeatureFlag, User
from operation.enums import AssetStatus, AssetType
from operation.models import Asset, Station
from reporting.enums import AssetReportError, AssetReportOutcome, IssueState
from reporting.models import Issue, Report, Vote
from reporting.services import faults
from reporting.services.faults import FaultResult, NewUnit, Writer

T0 = datetime(2026, 12, 5, 8, 0)
ESTABLISHED = datetime(2026, 11, 1)


def race(*calls: Callable[[], FaultResult]) -> list[FaultResult]:
    """Run the calls at once, one thread and connection each; re-raise any error."""
    barrier = threading.Barrier(len(calls))
    results: list[FaultResult | None] = [None] * len(calls)
    errors: list[BaseException] = []

    def run(i: int, call: Callable[[], FaultResult]) -> None:
        try:
            barrier.wait(timeout=10)
            results[i] = call()
        except BaseException as exc:  # noqa: BLE001 - re-raised below
            errors.append(exc)
        finally:
            connection.close()

    threads = [threading.Thread(target=run, args=(i, c)) for i, c in enumerate(calls)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    if errors:
        raise errors[0]
    if any(r is None for r in results):
        raise AssertionError("a writer did not finish")
    return [r for r in results if r is not None]


def slowly(real: Callable) -> Callable:
    def wrapper(*args, **kwargs):
        found = real(*args, **kwargs)
        time.sleep(0.3)
        return found

    return wrapper


class ConcurrentWriteTests(TransactionTestCase):
    # keep the migrations' rows (flags, clearances) for the tests that follow
    serialized_rollback = True

    def setUp(self):
        FeatureFlag.objects.update_or_create(
            name=FeatureFlagType.ASSET_FAULTS, defaults={"enabled": True}
        )
        self.station = Station.objects.create(
            display_name="Kelana Jaya", location=Point(101.6, 3.1)
        )
        self.lift = Asset.objects.create(
            station=self.station,
            asset_type=AssetType.LIFT,
            status=AssetStatus.IN_OPERATION,
            short_description="Lift A",
        )
        self.riders = []
        for name in ("a", "b"):
            user = User.objects.create(firebase_id=name)
            User.objects.filter(pk=user.pk).update(created=ESTABLISHED)
            self.riders.append(user)
        patcher = mock.patch("reporting.services.alerts.queue_alert")
        patcher.start()
        self.addCleanup(patcher.stop)

    def broken(self, user: User, **kw) -> Callable[[], FaultResult]:
        kw.setdefault("asset_id", self.lift.pk)
        kw.setdefault("client_key", uuid.uuid4())
        return lambda: faults.report_problem(Writer.user(user.pk), now=T0, **kw)

    def test_two_riders_at_once_make_one_issue_with_two_riders(self):
        a, b = self.riders
        with mock.patch.object(faults, "_open_issue", slowly(faults._open_issue)):
            results = race(self.broken(a), self.broken(b))
        self.assertEqual(
            sorted((str(r.outcome or r.error), r.joined_existing) for r in results),
            [(AssetReportOutcome.RECORDED, False), (AssetReportOutcome.RECORDED, True)],
        )
        issue = Issue.objects.get()
        self.assertEqual((issue.state, issue.rider_count), (IssueState.CONFIRMED, 2))
        self.assertEqual((Report.all_objects.count(), Vote.all_objects.count()), (1, 1))

    def test_one_request_sent_twice_at_once_is_written_once(self):
        a, _ = self.riders
        key = uuid.uuid4()
        with mock.patch.object(faults, "_replay", slowly(faults._replay)):
            first, second = race(
                self.broken(a, client_key=key), self.broken(a, client_key=key)
            )
        self.assertEqual(first.issue_id, second.issue_id)
        self.assertEqual(first.entry_id, second.entry_id)
        self.assertEqual(Report.all_objects.count(), 1)

    def test_two_riders_adding_one_unit_at_once_add_it_once(self):
        a, b = self.riders
        unit = NewUnit(station_id=self.station.pk, kind=AssetType.ESCALATOR)
        problem = "STOPPED"
        with mock.patch.object(faults, "_candidates", slowly(faults._candidates)):
            results = race(
                self.broken(a, asset_id=None, new_unit=unit, problem=problem),
                self.broken(b, asset_id=None, new_unit=unit, problem=problem),
            )
        added = Asset.objects.filter(asset_type=AssetType.ESCALATOR)
        self.assertEqual(added.count(), 1)
        self.assertEqual(
            sorted(str(r.outcome or r.error) for r in results),
            sorted([AssetReportOutcome.RECORDED, AssetReportError.SIMILAR_UNIT]),
        )
        similar = next(r for r in results if r.error)
        self.assertEqual(similar.similar_asset_ids, (added.get().pk,))
