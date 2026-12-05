"""Station equipment faults, package 1a-2: random sequences through the real services.

Each seed runs a random mix of "broken", "works", undo, moderator dismissals and
"retract all and block" on a lift and an escalator, through `services/faults.py`,
and the same claims through the stand-in service of `test_lifecycle.py` (the rules
alone, in memory). After every step both are swept and must agree issue by issue
(state, resolution, riders, times and the review flag), and the stored rows must
keep their invariants:

- at most one open "cannot use" issue per unit, and a report's unit is its issue's;
- every stored issue equals what its live log decides (`lifecycle.evaluate`);
- a closed issue has exactly one live resolution of the decided kind, an open one none;
- after the sweep no open issue is overdue; a dismissed issue never needs review.

Limits are not modelled: a claim the service refuses for a limit is skipped in both.
New accounts are left to `test_fault_services.py` (the service narrows
`from_new_account`; the stand-in does not).
"""

import random
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from unittest import mock

from django.contrib.gis.geos import Point
from django.db.models import Count, F
from django.test import TestCase

from common.enums import ClearanceType, FeatureFlagType
from common.models import Clearance, FeatureFlag, UserClearance
from common.models import User as DbUser
from operation.asset_classes import REGISTRY
from operation.enums import AssetSource, AssetStatus, AssetType
from operation.models import Asset, Station
from reporting.enums import (
    OPEN_ISSUE_STATES,
    AssetReportError,
    AssetReportOutcome,
    DismissReason,
    IssueState,
)
from reporting.models import Issue, Report, Resolution
from reporting.services import board, faults, lifecycle
from reporting.services.faults import FaultResult, Writer
from reporting.services.lifecycle import Entry, ResolutionKind
from reporting.test_lifecycle import Refused, Unit, User

T0 = datetime(2026, 12, 5, 8, 0)
ESTABLISHED = T0 - timedelta(days=30)
SEEDS = 16
STEPS = 45
UNDO_WINDOW = timedelta(minutes=lifecycle.UNDO_MINUTES)
ERR = AssetReportError
OUT = AssetReportOutcome


@dataclass
class Sim:
    """One unit in both worlds."""

    asset: Asset
    model: Unit
    codes: tuple[str, ...]


@dataclass
class Written:
    """A claim both worlds recorded, for a later undo."""

    entry: Entry
    entry_id: str
    sim: Sim
    user: User
    at: datetime


@dataclass
class Run:
    rng: random.Random
    sims: list[Sim]
    riders: list[User]
    mod: User
    now: datetime
    written: list[Written] = field(default_factory=list)


class RandomSequenceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        FeatureFlag.objects.update_or_create(
            name=FeatureFlagType.ASSET_FAULTS, defaults={"enabled": True}
        )
        cls.station = Station.objects.create(
            display_name="Kelana Jaya", location=Point(101.6, 3.1)
        )
        cls.users = {}
        for name in ("a", "b", "c", "e", "mod"):
            user = DbUser.objects.create(firebase_id=f"random-{name}")
            DbUser.objects.filter(pk=user.pk).update(created=ESTABLISHED)
            cls.users[name] = User(user.pk, ESTABLISHED, moderator=name == "mod")
        clearance = Clearance.objects.get(name=ClearanceType.ASSET_MODERATOR)
        UserClearance.objects.create(user_id=cls.users["mod"].id, clearance=clearance)

    def setUp(self):
        patcher = mock.patch("reporting.services.alerts.queue_alert")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_random_sequences_agree_with_the_rules(self):
        for seed in range(SEEDS):
            with self.subTest(seed=seed):
                self.run_seed(seed)

    # -- one sequence --------------------------------------------------------------
    def run_seed(self, seed: int) -> None:
        DbUser.objects.update(is_blocked=False)
        sims = [
            self.make_sim(AssetType.LIFT, f"Lift {seed}"),
            self.make_sim(AssetType.ESCALATOR, f"Escalator {seed}"),
        ]
        # far apart, so one seed's claims never count towards another's limits
        start = T0 + timedelta(days=90 * seed)
        riders = [self.users[n] for n in "abce"]
        run = Run(random.Random(seed), sims, riders, self.users["mod"], start)
        for step in range(STEPS):
            what = self.step(run)
            self.compare(run, f"seed {seed} step {step}: {what}")

    def make_sim(self, kind: str, name: str) -> Sim:
        asset = Asset.objects.create(
            station=self.station,
            asset_type=kind,
            status=AssetStatus.IN_OPERATION,
            source=AssetSource.TEAM,
            is_verified=True,
            short_description=name,
        )
        codes = tuple(p.code for p in REGISTRY[kind].problems if p.blocks)
        return Sim(asset, Unit(kind), codes)

    @staticmethod
    def gap(rng: random.Random, undo: bool) -> timedelta:
        """Often within the 15-minute undo window (mostly before an undo), sometimes
        past the 72-hour close."""
        roll = rng.random() * (0.5 if undo else 1)
        if roll < 0.35:
            seconds = rng.randint(30, 600)
        elif roll < 0.85:
            seconds = rng.randint(600, 30 * 3600)
        else:
            seconds = rng.randint(30 * 3600, 5 * 24 * 3600)
        return timedelta(seconds=seconds)

    def step(self, run: Run) -> str:
        rng = run.rng
        op = rng.choices(
            ["broken", "works", "undo", "dismiss", "mod", "retract_all"],
            weights=[32, 34, 20, 4, 8, 5],
        )[0]
        run.now += self.gap(rng, undo=op == "undo")
        if op == "undo" and run.written:
            recent = [w for w in run.written if run.now - w.at <= UNDO_WINDOW]
            pool = recent if recent and rng.random() < 0.85 else run.written
            return self.undo(run, rng.choice(pool))
        if op == "dismiss":
            return self.dismiss(run, rng.choice(run.sims))
        if op == "retract_all":
            return self.retract_all(run, rng.choice(run.riders))
        user = run.mod if op == "mod" else rng.choice(run.riders)
        if op == "broken" or (op == "mod" and rng.random() < 0.5):
            return self.broken(run, rng.choice(run.sims), user)
        # "works" mostly where something is open, so issues get to close
        busy = [s for s in run.sims if s.model.open_fault() is not None]
        sim = rng.choice(busy if busy and rng.random() < 0.9 else run.sims)
        return self.works(run, sim, user)

    # -- the operations, applied to both worlds -------------------------------------
    def broken(self, run: Run, sim: Sim, user: User) -> str:
        sim.model.sweep(run.now)
        opening = sim.model.open_fault() is None
        if sim.asset.asset_type == AssetType.LIFT:
            # what the service stores: the class's one problem on the opening report
            code = sim.codes[0] if opening else ""
        else:
            code = run.rng.choice(sim.codes)
        result = faults.report_problem(
            Writer.user(user.id),
            asset_id=sim.asset.pk,
            client_key=uuid.uuid4(),
            problem=code,
            now=run.now,
        )
        label = f"{user.id} broken {sim.asset.asset_type} {code}"
        if result.error == ERR.LIMIT_REACHED:
            return label + " (limit)"
        expected = sim.model.broken(run.now, user, code)
        self.assertIsNone(result.error, label)
        self.record(run, sim, user, expected, result, label)
        return label

    def works(self, run: Run, sim: Sim, user: User) -> str:
        sim.model.sweep(run.now)
        fault = sim.model.open_fault()
        seen = None
        if user.moderator and fault is not None:
            seen = fault.ev().last_broken_at
        result = faults.report_working(
            Writer.user(user.id),
            asset_id=sim.asset.pk,
            client_key=uuid.uuid4(),
            seen_last_broken_at=seen,
            now=run.now,
        )
        label = f"{user.id} works {sim.asset.asset_type}"
        if result.error == ERR.LIMIT_REACHED:
            return label + " (limit)"
        if fault is None or (user.moderator and seen is None):
            self.assertEqual(result.error, ERR.CHANGED, label)
            return label + " (nothing open)"
        expected = sim.model.working(run.now, user, seen)
        self.assertIsNone(result.error, label)
        self.record(run, sim, user, expected, result, label)
        return label

    def record(
        self,
        run: Run,
        sim: Sim,
        user: User,
        expected: Entry | None,
        result: FaultResult,
        label: str,
    ) -> None:
        if expected is None:
            self.assertEqual(result.outcome, OUT.ALREADY_SENT, label)
            return
        self.assertIn(result.outcome, (OUT.RECORDED, OUT.RECORDED_NOT_COUNTED), label)
        if result.entry_id is None:
            self.fail(f"{label}: no entry ID")
        run.written.append(Written(expected, result.entry_id, sim, user, run.now))

    def undo(self, run: Run, written: Written) -> str:
        label = f"{written.user.id} undo {written.entry_id}"
        result = faults.retract(
            Writer.user(written.user.id), written.entry_id, now=run.now
        )
        try:
            written.sim.model.undo(run.now, written.entry)
        except Refused as refused:
            want = ERR.UNDO_EXPIRED if str(refused) == "too late" else ERR.UNDO_REFUSED
            self.assertEqual(result.error, want, label)
            if want == ERR.UNDO_EXPIRED:
                run.written.remove(written)
            return f"{label} ({want})"
        self.assertEqual((result.outcome, result.error), (OUT.RECORDED, None), label)
        run.written.remove(written)
        return label

    def dismiss(self, run: Run, sim: Sim) -> str:
        sim.model.sweep(run.now)
        fault = sim.model.open_fault()
        label = f"dismiss {sim.asset.asset_type}"
        if fault is None:
            return label + " (nothing open)"
        issue = faults._open_issue(sim.asset.pk)
        if issue is None:
            self.fail(f"{label}: the stand-in has an open issue, the service none")
        seen = fault.ev().last_broken_at
        if seen is None:
            self.fail(f"{label}: an open issue with no broken")
        if run.rng.random() < 0.25:
            seen -= timedelta(hours=1)  # the moderator's page is out of date
        reason = run.rng.choice([DismissReason.INVALID, DismissReason.DUPLICATE])
        result = faults.moderate_issue(
            Writer.user(run.mod.id),
            issue.pk,
            dismiss=reason,
            seen_last_broken_at=seen,
            now=run.now,
        )
        try:
            sim.model.dismiss(run.now, run.mod, seen, ResolutionKind(reason))
        except Refused:
            self.assertEqual(result.error, ERR.CHANGED, label)
            return label + " (stale page)"
        self.assertEqual((result.outcome, result.error), (OUT.RECORDED, None), label)
        return label

    def retract_all(self, run: Run, user: User) -> str:
        faults.retract_all_by_user(user.id, now=run.now)
        self.assertTrue(DbUser.objects.get(pk=user.id).is_blocked)
        blocked = faults.report_problem(
            Writer.user(user.id),
            asset_id=run.sims[0].asset.pk,
            client_key=uuid.uuid4(),
            now=run.now,
        )
        self.assertEqual(blocked.error, ERR.BLOCKED)
        for sim in run.sims:
            sim.model.retract_all(run.now, user)
        run.written = [w for w in run.written if w.user != user]
        # unblocked again (Django admin), so the rider keeps taking part
        DbUser.objects.filter(pk=user.id).update(is_blocked=False)
        return f"retract all {user.id}"

    # -- the checks ----------------------------------------------------------------
    def compare(self, run: Run, label: str) -> None:
        faults.sweep(run.now)
        units = Asset.objects.filter(pk__in=[s.asset.pk for s in run.sims])
        codes = board.unit_codes(units, run.now)
        for sim in run.sims:
            sim.model.sweep(run.now)
            self.assertEqual(self.stored(sim), self.modelled(sim), label)
            code = codes[sim.asset.pk]
            self.assertEqual(code, sim.model.status(run.now), label)
            if code == lifecycle.UnitStatusCode.CHECKED_WORKING:
                # acceptance criterion 3: only a moderator turns a unit green
                staff = Resolution.available_objects.filter(
                    issue__asset=sim.asset, kind=ResolutionKind.STAFF
                )
                self.assertTrue(staff.exists(), label)
        self.check_invariants(run, label)

    @staticmethod
    def modelled(sim: Sim) -> list[tuple]:
        out = []
        for fault in sim.model.faults:
            if not fault.rows:
                continue
            ev = fault.ev()
            if ev.opened_at is None:
                out.append(("withdrawn",))
                continue
            closes = [
                other.ev().closed_at
                for other in sim.model.faults
                if other is not fault
                and other.ev().state is lifecycle.IssueState.RESOLVED
                and other.ev().closed_at <= ev.opened_at
            ]
            review = ev.state is not lifecycle.IssueState.DISMISSED and (
                lifecycle.needs_review(fault.live(), None, max(closes, default=None))
            )
            out.append(
                (
                    str(ev.state),
                    str(ev.resolution) if ev.resolution else None,
                    ev.rider_count,
                    ev.opened_at,
                    ev.confirmed_at,
                    ev.first_working_at,
                    ev.closed_at,
                    review,
                )
            )
        return out

    @staticmethod
    def stored(sim: Sim) -> list[tuple]:
        out = []
        issues = (
            Issue.objects.filter(asset=sim.asset)
            .annotate(rows=Count("reports", distinct=True))  # removed rows too
            .order_by("created")
        )
        for issue in issues:
            if issue.rows == 0:
                continue  # combined into an older issue
            log = board.load_entries([issue.pk])[issue.pk]
            if not any(e.kind is lifecycle.EntryKind.BROKEN for e in log):
                out.append(("withdrawn",))
                continue
            live = Resolution.available_objects.filter(issue=issue).first()
            out.append(
                (
                    issue.state,
                    live.kind if live else None,
                    issue.rider_count,
                    issue.opened_at,
                    issue.confirmed_at,
                    issue.first_working_at,
                    issue.closed_at,
                    issue.needs_review,
                )
            )
        return out

    def check_invariants(self, run: Run, label: str) -> None:
        open_per_unit = (
            Issue.objects.filter(state__in=OPEN_ISSUE_STATES)
            .values("asset_id")
            .annotate(n=Count("id"))
            .filter(n__gt=1)
        )
        self.assertFalse(open_per_unit.exists(), label)
        mismatched = Report.all_objects.filter(issue__isnull=False).exclude(
            asset=F("issue__asset")
        )
        self.assertFalse(mismatched.exists(), label)
        self.assertFalse(
            Issue.objects.filter(
                state=IssueState.DISMISSED, needs_review=True
            ).exists(),
            label,
        )
        issues = list(Issue.objects.filter(asset__in=[s.asset for s in run.sims]))
        logs = board.load_entries(i.pk for i in issues)
        for issue in issues:
            ev = lifecycle.evaluate(logs[issue.pk])
            live = list(
                Resolution.available_objects.filter(issue=issue).values_list(
                    "kind", flat=True
                )
            )
            where = f"{label}, issue {issue.pk}"
            if ev.opened_at is None:  # withdrawn or combined away
                self.assertEqual(issue.state, IssueState.DISMISSED, where)
                self.assertEqual(len(live), 1, where)
                continue
            self.assertEqual(
                (
                    issue.state,
                    issue.rider_count,
                    issue.opened_at,
                    issue.last_broken_at,
                    issue.confirmed_at,
                    issue.first_working_at,
                    issue.closed_at,
                    issue.problem,
                ),
                (
                    ev.state,
                    ev.rider_count,
                    ev.opened_at,
                    ev.last_broken_at,
                    ev.confirmed_at,
                    ev.first_working_at,
                    ev.closed_at,
                    ev.problem,
                ),
                where,
            )
            if ev.is_open:
                self.assertEqual(live, [], where)
                due = lifecycle.auto_close_due(ev)
                self.assertTrue(due is None or due > run.now, where)
            else:
                self.assertEqual(live, [ev.resolution], where)
