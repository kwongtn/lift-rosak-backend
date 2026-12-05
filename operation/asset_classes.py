"""Equipment classes and the problems riders can report on each.

The lists live in code, so a new class is a small release rather than a new database
design. Keys are `operation.enums.AssetType` values. Phase 1a rows only: lifts and
escalators, "cannot use" problems only. `reporting` imports this registry; `operation`
never imports `reporting`.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Problem:
    code: str
    label: str
    blocks: bool  # True: "cannot use"
    countable: bool = False  # ask "which one?"
    tell_staff: bool = False


@dataclass(frozen=True)
class AssetClass:
    label: str
    problems: tuple[Problem, ...]
    step_free: bool = False
    ratings: bool = False
    children: tuple[str, ...] = ()
    properties: tuple[str, ...] = ()


REGISTRY: dict[str, AssetClass] = {
    "LIFT": AssetClass(
        label="Lift",
        problems=(Problem("NOT_WORKING", "Not working", blocks=True),),
        step_free=True,
    ),
    "ESCALATOR": AssetClass(
        label="Escalator",
        problems=(
            Problem("STOPPED", "Stopped, can be walked", blocks=True),
            Problem("CLOSED_OFF", "Closed off", blocks=True),
        ),
    ),
}
