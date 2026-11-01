"""JSON-serializable parameter records for Cryo activities.

Each activity type has a dedicated dataclass holding its parameters.
Records carry a stable :attr:`instance_id` (assigned at creation) so
status signals from the workflow runner can be routed to the matching
QML delegate row regardless of reordering.

Records are used by:

* :class:`CryoActivitiesModel` — held as the underlying row data, with
  per-field roles exposed to QML.
* :class:`CryoActivitiesController` — JSON-serialized for QSettings
  persistence and the Templates feature.
* :class:`CPWorkflow._build_activities` — to construct concrete
  :class:`ActivityService` instances at workflow start.

The two record types share an :attr:`activity_type` discriminator
(matching ``ActivityService.activity_id``) so the controller can
dispatch JSON-loaded dicts to the right ``from_dict`` constructor.
"""
from __future__ import annotations

import logging
import uuid
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Dict, Union

from .. import defaults
from . import scan_timing

logger = logging.getLogger(__name__)


# Activity-type discriminators. Match the corresponding
# ActivityService.activity_id on the execution side. Re-declared here as
# constants rather than imported to keep this module independent of the
# activities subpackage — the records are pure data and don't need to
# import the services they describe.
ACTIVITY_TYPE_SPUTTER_COAT = "sputter_coat"
ACTIVITY_TYPE_GIS_DEPOSITION = "gis_deposition"


def _clamp_hfw(value: Any, max_m: float) -> float:
    """A stored field width (metres) within the spin box range."""
    return min(max(float(value), defaults.SCAN_HFW_MIN_M), max_m)


def _new_instance_id() -> str:
    """Stable, opaque, collision-resistant id for an activity instance.

    Matches the format used by :func:`stage_positions.positions_model._new_id` —
    8 hex chars from a UUID4. Long enough to be visually distinct in
    logs, short enough to be unobtrusive in serialized form.
    """
    return uuid.uuid4().hex[:8]


@dataclass
class SputterCoatRecord:
    """Parameters for a single Sputter Coat activity instance."""

    instance_id: str = field(default_factory=_new_instance_id)
    grid_index: int = defaults.SPUTTER_GRID_DEFAULT_INDEX
    ion_species_index: int = defaults.SPUTTER_ION_SPECIES_DEFAULT_INDEX
    # Beam current in amperes. Stored as the actual current value
    # rather than a UI-list index — the index would only be valid
    # against a specific species' UI list, and switching species
    # would invalidate it. Storing the value lets the activity send
    # the value directly to AutoScript, which snaps to the nearest
    # available current for the active species.
    ion_current_a: float = defaults.SPUTTER_ION_CURRENT_DEFAULT_A
    duration_s: int = defaults.SPUTTER_COAT_DURATION_DEFAULT_S
    chamber_recovery_s: int = defaults.SPUTTER_COAT_CHAMBER_RECOVERY_DEFAULT_S

    @property
    def activity_type(self) -> str:
        return ACTIVITY_TYPE_SPUTTER_COAT

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        # Discriminator goes in the serialized form so from_dict-on-a-dict
        # can dispatch to the right record type.
        d["activity_type"] = ACTIVITY_TYPE_SPUTTER_COAT
        return d

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "SputterCoatRecord":
        # Defensive — supply defaults for any missing fields so older
        # persisted data without a future field doesn't crash on load.
        return cls(
            instance_id=str(d.get("instance_id") or _new_instance_id()),
            grid_index=int(d.get(
                "grid_index", defaults.SPUTTER_GRID_DEFAULT_INDEX
            )),
            ion_species_index=int(d.get(
                "ion_species_index", defaults.SPUTTER_ION_SPECIES_DEFAULT_INDEX
            )),
            ion_current_a=float(d.get(
                "ion_current_a", defaults.SPUTTER_ION_CURRENT_DEFAULT_A
            )),
            duration_s=int(d.get(
                "duration_s", defaults.SPUTTER_COAT_DURATION_DEFAULT_S
            )),
            chamber_recovery_s=int(d.get(
                "chamber_recovery_s",
                defaults.SPUTTER_COAT_CHAMBER_RECOVERY_DEFAULT_S,
            )),
        )

    def with_changes(self, **kwargs: Any) -> "SputterCoatRecord":
        """Return a new record with the given fields changed.

        Records are nominally immutable — the model swaps in a new
        record on edit rather than mutating in place. ``instance_id``
        is preserved unless explicitly overridden.
        """
        return replace(self, **kwargs)


@dataclass
class GISDepositionRecord:
    """Parameters for a single GIS Deposition activity instance.

    The ``scan_*`` fields hold the Scan During Deposition settings.
    Each beam keeps its own values (species and current for the FIB;
    voltage and current for the SEM; a field width per beam) so
    switching beams loses nothing; resolution, dwell and delay are
    shared. Currents are in amperes, voltages in volts, field widths
    in metres and the dwell in seconds, as AutoScript uses them.
    """

    instance_id: str = field(default_factory=_new_instance_id)
    # Position id from the StagePositionsController. Empty string means
    # "no position selected" — the workflow refuses to start an
    # activity with an unselected position. Stale ids (referring to
    # deleted positions) are detected at workflow Start, not eagerly.
    position_id: str = defaults.GIS_DEPOSITION_POSITION_ID_DEFAULT
    duration_s: int = defaults.GIS_DEPOSITION_DURATION_DEFAULT_S
    chamber_recovery_s: int = defaults.GIS_DEPOSITION_CHAMBER_RECOVERY_DEFAULT_S
    scan_enabled: bool = defaults.SCAN_ENABLED_DEFAULT
    scan_beam: str = defaults.SCAN_BEAM_DEFAULT
    scan_ion_species_index: int = defaults.SCAN_ION_SPECIES_DEFAULT_INDEX
    scan_fib_current_a: float = defaults.SCAN_FIB_CURRENT_DEFAULT_A
    scan_sem_voltage_v: float = defaults.SCAN_SEM_VOLTAGE_DEFAULT_V
    scan_sem_current_a: float = defaults.SCAN_SEM_CURRENT_DEFAULT_A
    scan_fib_hfw_m: float = defaults.SCAN_FIB_HFW_DEFAULT_M
    scan_sem_hfw_m: float = defaults.SCAN_SEM_HFW_DEFAULT_M
    scan_resolution: str = defaults.SCAN_RESOLUTION_DEFAULT
    scan_dwell_s: float = defaults.SCAN_DWELL_DEFAULT_S
    scan_delay_s: int = defaults.SCAN_DELAY_DEFAULT_S
    scan_acb: bool = defaults.SCAN_ACB_DEFAULT

    @property
    def activity_type(self) -> str:
        return ACTIVITY_TYPE_GIS_DEPOSITION

    @property
    def scan_hfw_m(self) -> float:
        """The field width of the selected scan beam."""
        if self.scan_beam == defaults.SCAN_BEAM_SEM:
            return self.scan_sem_hfw_m
        return self.scan_fib_hfw_m

    def normalized(self) -> "GISDepositionRecord":
        """A copy with every scan setting inside the card's ranges.

        The one place the rules live for data that arrives from
        outside the card: a saved list or a template. Unknown beam,
        species or resolution fall back to the defaults; field widths
        and the dwell are clamped; the delay shrinks to fit the
        duration; the scan is off below the minimum duration.
        """
        beam = (
            self.scan_beam if self.scan_beam in defaults.SCAN_BEAM_IDS
            else defaults.SCAN_BEAM_DEFAULT
        )
        species = self.scan_ion_species_index
        if not 0 <= species < len(defaults.PLASMA_GAS_SPECIES_NAMES):
            species = defaults.SCAN_ION_SPECIES_DEFAULT_INDEX
        resolution = (
            self.scan_resolution
            if self.scan_resolution in defaults.SCAN_RESOLUTION_VALUES
            else defaults.SCAN_RESOLUTION_DEFAULT
        )
        return replace(
            self,
            scan_beam=beam,
            scan_ion_species_index=species,
            scan_resolution=resolution,
            scan_fib_hfw_m=_clamp_hfw(self.scan_fib_hfw_m, defaults.SCAN_FIB_HFW_MAX_M),
            scan_sem_hfw_m=_clamp_hfw(self.scan_sem_hfw_m, defaults.SCAN_SEM_HFW_MAX_M),
            scan_dwell_s=min(
                max(float(self.scan_dwell_s), defaults.SCAN_DWELL_MIN_S),
                defaults.SCAN_DWELL_MAX_S,
            ),
            scan_delay_s=scan_timing.fit_scan_delay(self.duration_s, self.scan_delay_s),
            scan_enabled=bool(self.scan_enabled)
            and scan_timing.scan_allowed(self.duration_s),
        )

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["activity_type"] = ACTIVITY_TYPE_GIS_DEPOSITION
        return d

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "GISDepositionRecord":
        # Defaults for every missing field, so a list persisted before
        # the scan settings existed loads with the scan off; the scan
        # settings are then normalised (see :meth:`normalized`), so a
        # value saved under an older limit does not sit outside the
        # card's range.
        return cls(
            instance_id=str(d.get("instance_id") or _new_instance_id()),
            position_id=str(d.get(
                "position_id", defaults.GIS_DEPOSITION_POSITION_ID_DEFAULT
            )),
            duration_s=int(d.get(
                "duration_s", defaults.GIS_DEPOSITION_DURATION_DEFAULT_S
            )),
            chamber_recovery_s=int(d.get(
                "chamber_recovery_s",
                defaults.GIS_DEPOSITION_CHAMBER_RECOVERY_DEFAULT_S,
            )),
            scan_enabled=bool(d.get(
                "scan_enabled", defaults.SCAN_ENABLED_DEFAULT
            )),
            scan_beam=str(d.get("scan_beam", defaults.SCAN_BEAM_DEFAULT)),
            scan_ion_species_index=int(d.get(
                "scan_ion_species_index",
                defaults.SCAN_ION_SPECIES_DEFAULT_INDEX,
            )),
            scan_fib_current_a=float(d.get(
                "scan_fib_current_a", defaults.SCAN_FIB_CURRENT_DEFAULT_A
            )),
            scan_sem_voltage_v=float(d.get(
                "scan_sem_voltage_v", defaults.SCAN_SEM_VOLTAGE_DEFAULT_V
            )),
            scan_sem_current_a=float(d.get(
                "scan_sem_current_a", defaults.SCAN_SEM_CURRENT_DEFAULT_A
            )),
            scan_fib_hfw_m=float(d.get(
                "scan_fib_hfw_m", defaults.SCAN_FIB_HFW_DEFAULT_M
            )),
            scan_sem_hfw_m=float(d.get(
                "scan_sem_hfw_m", defaults.SCAN_SEM_HFW_DEFAULT_M
            )),
            scan_resolution=str(d.get(
                "scan_resolution", defaults.SCAN_RESOLUTION_DEFAULT
            )),
            scan_dwell_s=float(d.get(
                "scan_dwell_s", defaults.SCAN_DWELL_DEFAULT_S
            )),
            scan_delay_s=int(d.get(
                "scan_delay_s", defaults.SCAN_DELAY_DEFAULT_S
            )),
            scan_acb=bool(d.get("scan_acb", defaults.SCAN_ACB_DEFAULT)),
        ).normalized()

    def with_changes(self, **kwargs: Any) -> "GISDepositionRecord":
        return replace(self, **kwargs)


# --- Type alias and dispatch ----------------------------------------------

# A row in the activities model is one of these two record types.
ActivityRecord = Union[SputterCoatRecord, GISDepositionRecord]


def record_from_dict(d: Dict[str, Any]) -> ActivityRecord:
    """Construct the appropriate record subtype from a serialized dict.

    Dispatches on the ``activity_type`` discriminator. Raises
    :class:`ValueError` for unknown types — defensive against
    partially-corrupted or future-version persisted state.
    """
    activity_type = d.get("activity_type")
    if activity_type == ACTIVITY_TYPE_SPUTTER_COAT:
        return SputterCoatRecord.from_dict(d)
    if activity_type == ACTIVITY_TYPE_GIS_DEPOSITION:
        return GISDepositionRecord.from_dict(d)
    raise ValueError(
        f"Unknown activity_type {activity_type!r} in record dict; "
        f"cannot deserialize"
    )


def copy_record(record: ActivityRecord) -> ActivityRecord:
    """A copy of ``record`` with a fresh instance id.

    Used when the user clicks Add Sputter / Add GIS and the list already
    holds an activity of that type: the new one copies every parameter
    of the last one (the GIS position and the scan settings included).
    """
    return record.with_changes(instance_id=_new_instance_id())


def make_default_record(activity_type: str) -> ActivityRecord:
    """Construct a fresh record of the given type with all defaults.

    Used when the user clicks Add Sputter / Add GIS and the list holds
    no activity of that type yet, and by Reset Parameters — the record
    gets a fresh instance_id and all parameters at factory-default
    values.
    """
    if activity_type == ACTIVITY_TYPE_SPUTTER_COAT:
        return SputterCoatRecord()
    if activity_type == ACTIVITY_TYPE_GIS_DEPOSITION:
        return GISDepositionRecord()
    raise ValueError(
        f"Unknown activity_type {activity_type!r}; cannot make default record"
    )