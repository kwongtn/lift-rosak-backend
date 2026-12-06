from django.db import models


class AssetType(models.TextChoices):
    ESCALATOR = "ESCALATOR"
    LIFT = "LIFT"


class AssetStatus(models.TextChoices):
    UNDER_MAINTENANCE = "UNDER_MAINTENANCE"
    IN_OPERATION = "IN_OPERATION"


class StationLevel(models.TextChoices):
    """A floor a unit connects. Riders see CONCOURSE as "ticket level"."""

    STREET = "STREET"
    CONCOURSE = "CONCOURSE"
    PLATFORM = "PLATFORM"
    LINK_BRIDGE = "LINK_BRIDGE"
    OTHER = "OTHER"


class AssetSource(models.TextChoices):
    """Who listed a unit: the MLPTF team, a rider, or an OpenStreetMap import."""

    TEAM = "TEAM"
    RIDER = "RIDER"
    OSM = "OSM"


class OsmType(models.TextChoices):
    """The kinds of OpenStreetMap element; an id is unique within one kind."""

    NODE = "node"
    WAY = "way"
    RELATION = "relation"


class VehicleStatus(models.TextChoices):
    IN_SERVICE = "IN_SERVICE"
    NOT_SPOTTED = "NOT_SPOTTED"
    OUT_OF_SERVICE = "OUT_OF_SERVICE"
    DECOMMISSIONED = "DECOMMISSIONED"
    MARRIED = "MARRIED"
    TESTING = "TESTING"
    UNKNOWN = "UNKNOWN"


class LineStatus(models.TextChoices):
    TESTING = "TESTING"
    DEFUNCT = "DEFUNCT"
    ACTIVE = "ACTIVE"

    # When part of the entire line is active. E.g. MRT Phase 1, 2
    # Extension does not count
    PARTIAL_ACTIVE = "PARTIAL_ACTIVE"

    # E.g. Ampang/Sri Petaling line during pillar crack
    PARTIAL_DISRUPTION = "PARTIAL_DISRUPTION"

    TOTAL_DISRUPTION = "TOTAL_DISRUPTION"


class WheelStatus(models.TextChoices):
    FRESH = "FRESH"
    NEAR_PERFECT = "NEAR_PERFECT"
    FLAT = "FLAT"
    WORN_OUT = "WORN_OUT"
    WORRYING = "WORRYING"
