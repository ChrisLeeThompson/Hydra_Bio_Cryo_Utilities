"""Sputter Coat activity service.

Hardware-side implementation of the Sputter Coat activity used in
Cryo Prep workflows on Hydra Bio systems (``prepare()`` /
``recover()`` are not supported). Sequence:

1. Verify the sputter coater is installed (else fail early with
   :class:`ActivityResult.EXCEPTION`).
2. Tilt the stage to 0° under the holder selected now, verified by an
   arrival check. The coater routine moves the stage and returns it to
   where it started, so a high-tilt position left by a GIS deposition
   must not be the return point.
3. Select the holder the coater runs under (``required_holder``, the
   AutoGrid shuttle holder in the workflow), verified by readback — a
   GIS deposition may have left another holder selected. No-op when
   already selected.
4. Rotate the stage to ``rotation_deg`` (−70° in the workflow) in
   ``rotation_coordinate_system`` (xT's Specimen frame in the
   workflow: the coater position is defined there, and the RAW frame
   the app uses elsewhere does not land on it), compucentrically when
   ``rotation_compucentric`` is set (the workflow sets it: X and Y
   follow the rotation so the point under the beam stays put),
   verified by an arrival check of the rotation read back in that
   frame. The coater returns the stage here; nothing moves it back
   afterwards.
5. Home the sputter coater if not already homed (uninterruptible).
6. Set ion species (plasma gas).
7. Turn on the ion beam.
8. Set ion beam high voltage to the sputter coat HV (12 kV).
9. Set ion beam current and sputter coater current to matching values.
10. Run the sputter (uninterruptible; capped in simulation mode).
11. Run the chamber recovery (interruptible per-second loop).

Steps 2–4 run only when the activity was given a stage position to
take (``rotation_deg``) or a holder; the Cryo Prep workflow always
passes both.

Stop checks are issued before every AutoScript call and immediately
after the two uninterruptible ones (``home()`` and ``run()``); a stop
noticed there returns :class:`ActivityResult.STOP` and skips the
remaining steps.

Sputter Coat mutates plasma gas, high voltage, beam current, and
beam-on state but does not undo them itself — in a multi-coat
sequence, restoring between consecutive coats would revert state
about to be set again. Capture and restore happen at the workflow
level (:meth:`CPWorkflow._before_run` / :meth:`CPWorkflow._after_run`).

Beam current is stored as an amperes value rather than a UI-list
index; AutoScript snaps it to the nearest available current for the
active species, so the value is portable across species changes.
The progress bar rides in indeterminate mode through the opaque
hardware steps and flips to determinate for chamber recovery.
"""
from __future__ import annotations

import logging
import math
import threading
import time
from typing import Any, Dict, List, Optional

from .. import defaults
from ..microscope.holder import select_holder
from ..microscope.ion_beam_ops import IonBeamOpsLike, resolve_plasma_gas_enum
from ..microscope.sputter_ops import SputterOpsLike
from ..microscope.stage_moves import rotate_to, tilt_to_zero
from ..microscope.stage_ops import StageOpsLike
from ..pre_start_checks import PreStartCheck
from ..pre_start_checks.checks import StagePositionWithinSafeRangeCheck
from .base import (
    ActivityResult,
    ActivityService,
    ProgressCallback,
    StatusCallback,
    report_activity_exception,
    report_indeterminate,
)

logger = logging.getLogger(__name__)


# Grid index → AutoScript grid list. Matches MicroscopeConfig.qml's sputterGrids ordering:
#   0 → Grid 1
#   1 → Grid 2
#   2 → Grid 1 and 2
_GRID_LISTS: List[List[int]] = [
    [1],
    [2],
    [1, 2],
]
_GRID_LABELS: List[str] = ["Grid 1", "Grid 2", "Grids 1 and 2"]


def _format_ion_current(value_a: float) -> str:
    """Format an ion beam current value for user-facing display.

    Picks a magnitude-appropriate unit prefix so the rendered string
    matches microscopy convention (the catalog's curated display
    strings in :data:`defaults.SPUTTER_ION_SPECIES` follow the same
    rules — though with bespoke decimal counts per entry rather than
    the uniform per-unit rule used here).

    * ``value >= 1 µA``            → ``"0.12 µA"`` etc., two decimal places.
    * ``1 nA <= value <  1 µA``    → ``"70.0 nA"`` etc., one decimal place.
    * ``value < 1 nA``             → ``"1.00e-10 A"`` (scientific) as a
                                     defensive fallback for unexpected
                                     values; not reached with any
                                     catalog-driven value today.

    Used by the user-facing status emit just before the activity sets
    the beam current. Log lines and JSONL records continue to use the
    raw amperes value for precision.
    """
    if value_a >= 1e-6:
        return f"{value_a * 1e6:.2f} µA"
    if value_a >= 1e-9:
        return f"{value_a * 1e9:.1f} nA"
    return f"{value_a:.2e} A"


class SputterCoatService(ActivityService):
    """Activity that sputter-coats one or both grids on a Hydra Bio system."""

    activity_id = "sputter_coat"

    def __init__(
        self,
        ion_beam_ops: IonBeamOpsLike,
        sputter_ops: SputterOpsLike,
        grid_index: int,
        ion_species_index: int,
        ion_current_a: float,
        duration_s: int,
        chamber_recovery_s: int,
        instance_id: str,
        stage_ops: Optional[StageOpsLike] = None,
        required_holder: str = "",
        rotation_deg: Optional[float] = None,
        rotation_coordinate_system: Optional[str] = None,
        rotation_compucentric: bool = False,
    ) -> None:
        """Construct the activity.

        Parameters mirror the :class:`SputterCoatRecord` fields. The
        ``instance_id`` is forwarded so log messages can disambiguate
        multiple Sputter Coat instances in the same workflow.

        ``required_holder`` is the xT holder the coater runs under
        (``defaults.SPUTTER_COAT_HOLDER`` in the Cryo Prep workflow);
        empty means "leave the holder alone". ``rotation_deg`` is the
        rotation the stage takes, flat, before the coater
        (``defaults.SPUTTER_COAT_ROTATION_DEG`` in the workflow); ``None``
        leaves the rotation alone. ``rotation_coordinate_system`` names
        the frame of that rotation, a ``CoordinateSystem`` enumeration
        value (the workflow passes
        ``defaults.SPUTTER_COAT_ROTATION_COORDINATE_SYSTEM``, xT's
        Specimen frame); ``None`` is the stage's default frame.
        ``rotation_compucentric`` makes that rotation compucentric (the
        workflow passes ``defaults.SPUTTER_COAT_ROTATION_COMPUCENTRIC``).
        Either a holder or a rotation makes the activity tilt the stage
        to 0° first. ``stage_ops`` carries the holder, tilt and
        rotation API and is required whenever either is set.
        """
        super().__init__()
        self._ion_beam = ion_beam_ops
        self._sputter = sputter_ops
        self._stage = stage_ops

        self._grid_index = int(grid_index)
        self._ion_species_index = int(ion_species_index)
        self._ion_current_a = float(ion_current_a)
        self._duration_s = int(duration_s)
        self._chamber_recovery_s = int(chamber_recovery_s)
        self._required_holder = str(required_holder)
        self._rotation_deg = (
            None if rotation_deg is None else float(rotation_deg)
        )
        self._rotation_coordinate_system = (
            None if rotation_coordinate_system is None
            else str(rotation_coordinate_system)
        )
        self._rotation_compucentric = bool(rotation_compucentric)
        if self._moves_stage and self._stage is None:
            raise ValueError(
                "SputterCoatService needs stage_ops when required_holder "
                "or rotation_deg is set"
            )
        # Override the class default with this instance's id. Read by
        # the workflow runner for per-instance status routing.
        self.instance_id = str(instance_id)

    @property
    def _moves_stage(self) -> bool:
        """True when the activity positions the stage before the coater."""
        return bool(self._required_holder) or self._rotation_deg is not None

    def run(
        self,
        stop_event: threading.Event,
        on_progress: ProgressCallback,
        on_status: StatusCallback,
    ) -> ActivityResult:
        log_prefix = f"Sputter Coat [{self.instance_id}]"
        # Distinct from log_prefix: omits the instance_id (which the
        # user can't see and doesn't need) and uses the user-facing
        # capitalization. Threaded through report_activity_exception
        # to compose tooltip-ready status messages on failure.
        status_prefix = "Sputter coat"

        # ---------------------------------------------------------------
        # Validate parameters and resolve translations.
        # ---------------------------------------------------------------
        if not (0 <= self._grid_index < len(_GRID_LISTS)):
            logger.error(
                "%s: grid_index %d out of range; aborting",
                log_prefix, self._grid_index,
            )
            on_status("Sputter coat: invalid grid selection")
            return ActivityResult.EXCEPTION

        if not (0 <= self._ion_species_index
                < len(defaults.PLASMA_GAS_SPECIES_NAMES)):
            logger.error(
                "%s: ion_species_index %d out of range; aborting",
                log_prefix, self._ion_species_index,
            )
            on_status("Sputter coat: invalid ion species selection")
            return ActivityResult.EXCEPTION

        species_name = defaults.PLASMA_GAS_SPECIES_NAMES[self._ion_species_index]
        species_value = resolve_plasma_gas_enum(species_name)
        grids = _GRID_LISTS[self._grid_index]
        grid_label = _GRID_LABELS[self._grid_index]

        logger.info(
            "%s: starting (grid=%s, species=%s, current=%.3e A, "
            "duration=%ds, recovery=%ds)",
            log_prefix, grid_label, species_name, self._ion_current_a,
            self._duration_s, self._chamber_recovery_s,
        )

        # ---------------------------------------------------------------
        # Verify hardware is present.
        # ---------------------------------------------------------------
        if not self._sputter.is_installed:
            logger.error("%s: sputter coater not installed", log_prefix)
            on_status("Sputter coat: sputter coater not installed")
            return ActivityResult.EXCEPTION

        return self._run_inner(
            stop_event, on_progress, on_status,
            log_prefix, status_prefix, species_name, species_value,
            grids, grid_label,
        )

    def _run_inner(
        self,
        stop_event: threading.Event,
        on_progress: ProgressCallback,
        on_status: StatusCallback,
        log_prefix: str,
        status_prefix: str,
        species_name: str,
        species_value: Any,
        grids: List[int],
        grid_label: str,
    ) -> ActivityResult:
        # AutoScript's sputter_coater.run() is opaque from our side —
        # we hand it a duration and grid list and wait for it to
        # return; there's no per-second hook to report progress
        # against. Rather than scattering indeterminate emits before
        # each opaque step (homing, sputter run), emit it once here
        # at activity start and let the bar ride in indeterminate
        # mode until chamber recovery's per-second loop takes over
        # (which is the one phase we *can* report determinate
        # progress for, because it's our own time.sleep loop).
        report_indeterminate(on_progress)

        # ---------------------------------------------------------------
        # Tilt the stage to 0° first, under the holder selected now.
        # The coater routine moves the stage and returns it to where it
        # was when the routine started; a preceding GIS Deposition may
        # have left it at a high-tilt position that the holder selected
        # below does not permit. Flat first, so the routine's return
        # lands at 0° tilt. Verified by an arrival check — see
        # microscope/stage_moves.py.
        # ---------------------------------------------------------------
        if stop_event.is_set():
            return ActivityResult.STOP

        if self._moves_stage:
            try:
                tilt_to_zero(self._stage, on_status=on_status)
            except Exception as exc:
                report_activity_exception(
                    on_status, log_prefix, status_prefix, "tilt to zero", exc,
                )
                return ActivityResult.EXCEPTION

        # ---------------------------------------------------------------
        # Select the holder the coater runs under (the AutoGrid shuttle
        # holder in the workflow). A preceding GIS Deposition may have
        # left the holder its position was saved with selected. Selected
        # while the stage is flat; verified by readback — see
        # microscope/holder.py.
        # ---------------------------------------------------------------
        if stop_event.is_set():
            return ActivityResult.STOP

        if self._required_holder:
            try:
                select_holder(
                    self._stage, self._required_holder,
                    should_abort=stop_event.is_set,
                    on_status=on_status,
                )
            except Exception as exc:
                report_activity_exception(
                    on_status, log_prefix, status_prefix,
                    "holder selection", exc,
                )
                return ActivityResult.EXCEPTION

        # ---------------------------------------------------------------
        # Rotate the stage, flat, to the coater rotation in the
        # rotation's frame (xT's Specimen frame in the workflow),
        # compucentrically in the workflow. The coater returns the
        # stage here; nothing moves it back. Verified by an arrival
        # check of the rotation read back in the same frame.
        # ---------------------------------------------------------------
        if stop_event.is_set():
            return ActivityResult.STOP

        if self._rotation_deg is not None:
            try:
                rotate_to(
                    self._stage, math.radians(self._rotation_deg),
                    coordinate_system=self._rotation_coordinate_system,
                    compucentric=self._rotation_compucentric,
                    on_status=on_status,
                )
            except Exception as exc:
                report_activity_exception(
                    on_status, log_prefix, status_prefix, "rotation", exc,
                )
                return ActivityResult.EXCEPTION

        # ---------------------------------------------------------------
        # Home the sputter coater if not already homed.
        # ---------------------------------------------------------------
        if stop_event.is_set():
            return ActivityResult.STOP

        if not self._sputter.is_homed:
            on_status("Homing sputter coater...")
            try:
                self._sputter.home()
            except Exception as exc:
                report_activity_exception(
                    on_status, log_prefix, status_prefix, "homing", exc,
                )
                return ActivityResult.EXCEPTION

        if stop_event.is_set():
            return ActivityResult.STOP

        # ---------------------------------------------------------------
        # Set ion species.
        # ---------------------------------------------------------------
        on_status(f"Setting PFIB species to {species_name}...")
        try:
            self._ion_beam.plasma_gas = species_value
        except Exception as exc:
            report_activity_exception(
                on_status, log_prefix, status_prefix,
                "setting ion species", exc,
            )
            return ActivityResult.EXCEPTION

        if stop_event.is_set():
            return ActivityResult.STOP

        # ---------------------------------------------------------------
        # Turn on ion beam.
        # ---------------------------------------------------------------
        on_status("Turning on ion beam...")
        try:
            self._ion_beam.turn_on()
        except Exception as exc:
            report_activity_exception(
                on_status, log_prefix, status_prefix,
                "turning on ion beam", exc,
            )
            return ActivityResult.EXCEPTION

        if stop_event.is_set():
            return ActivityResult.STOP

        # ---------------------------------------------------------------
        # Set ion beam high voltage.
        #
        # On Hydra Bio with the MicroSputter, the sputter HV is
        # effectively fixed at 12 kV — but it is set explicitly in
        # case something else changed it earlier in the user's
        # session.
        # ---------------------------------------------------------------
        on_status(f"Setting PFIB high voltage to "
                  f"{defaults.SPUTTER_HIGH_VOLTAGE_V / 1000:.0f} kV...")
        try:
            self._ion_beam.high_voltage = defaults.SPUTTER_HIGH_VOLTAGE_V
        except Exception as exc:
            report_activity_exception(
                on_status, log_prefix, status_prefix,
                "setting high voltage", exc,
            )
            return ActivityResult.EXCEPTION

        if stop_event.is_set():
            return ActivityResult.STOP

        # ---------------------------------------------------------------
        # Set beam current — both ion_beam and sputter_coater receive
        # the same value. AutoScript snaps to the nearest available
        # current for the active species, so we don't need to look up
        # the species-specific available list ourselves.
        # ---------------------------------------------------------------
        on_status(f"Setting beam current to {_format_ion_current(self._ion_current_a)}...")
        try:
            self._ion_beam.beam_current = self._ion_current_a
            self._sputter.current = self._ion_current_a
        except Exception as exc:
            report_activity_exception(
                on_status, log_prefix, status_prefix,
                "setting beam current", exc,
            )
            return ActivityResult.EXCEPTION

        if stop_event.is_set():
            return ActivityResult.STOP

        # ---------------------------------------------------------------
        # Run the sputter.
        #
        # Uninterruptible — we call run() and wait for it to return.
        # In simulation mode, this sleeps for up to _SIM_SPUTTER_MAX_S
        # seconds; on real hardware, the full duration.
        # ---------------------------------------------------------------
        on_status(
            f"Sputtering {grid_label} for {self._duration_s} second"
            f"{'' if self._duration_s == 1 else 's'}..."
        )
        try:
            self._sputter.run(self._duration_s, grids)
        except Exception as exc:
            report_activity_exception(
                on_status, log_prefix, status_prefix, "sputter run", exc,
            )
            return ActivityResult.EXCEPTION

        if stop_event.is_set():
            logger.info(
                "%s: cancelled after sputter run; skipping recovery",
                log_prefix,
            )
            return ActivityResult.STOP

        # ---------------------------------------------------------------
        # Chamber recovery.
        # ---------------------------------------------------------------
        if self._chamber_recovery_s > 0:
            on_status(
                f"Chamber recovery for {self._chamber_recovery_s} second"
                f"{'' if self._chamber_recovery_s == 1 else 's'}..."
            )
            on_progress(0, self._chamber_recovery_s)
            for i in range(1, self._chamber_recovery_s + 1):
                if stop_event.is_set():
                    logger.info(
                        "%s: cancelled during recovery", log_prefix,
                    )
                    return ActivityResult.STOP
                time.sleep(1)
                on_progress(i, self._chamber_recovery_s)

        on_status(f"Sputter coat ({grid_label}) complete")
        logger.info("%s: complete", log_prefix)
        return ActivityResult.COMPLETE
    
    @classmethod
    def pre_start_checks(cls) -> List[PreStartCheck]:
        """Sputter Coat verifies the stage is in a safe position
        before any of the activity's hardware steps.

        Advisory (ASK_CONFIRM on failure) — Sputter Coat only tilts
        and rotates the stage in place before the coater, but it runs
        in a workflow where adjacent activities (GIS Deposition, Home
        Stage) move it, and the stage's starting position is the
        operationally meaningful one to surface. Whether Microscope
        Control lists the holder the coater runs under is checked by
        the workflow's Start validation, not here.
        """
        return [StagePositionWithinSafeRangeCheck()]

    def parameter_summary(self) -> Dict[str, Any]:
        """Provenance summary — labels for enum choices, raw SI for numerics.

        Defensive on the index lookups: an out-of-range ``grid_index``
        or ``ion_species_index`` returns a tagged sentinel string rather
        than raising, so a bad parameter that :meth:`run` would catch
        and report as an EXCEPTION result doesn't also crash the log
        capture. The validation inside :meth:`run` remains the
        load-bearing check; this is just resilience for the log.

        Hardcoded invariants (the 12 kV sputter HV) are intentionally
        excluded — the log records the user's choices, not constants
        applied by the activity. If HV ever becomes user-tunable,
        adding the key here is purely additive thanks to the tolerant
        JSONL loader.
        """
        grids = (
            _GRID_LABELS[self._grid_index]
            if 0 <= self._grid_index < len(_GRID_LABELS)
            else f"<invalid grid_index {self._grid_index}>"
        )
        species = (
            defaults.PLASMA_GAS_SPECIES_NAMES[self._ion_species_index]
            if 0 <= self._ion_species_index < len(defaults.PLASMA_GAS_SPECIES_NAMES)
            else f"<invalid ion_species_index {self._ion_species_index}>"
        )
        return {
            "grids": grids,
            "ion_species": species,
            "ion_current_a": self._ion_current_a,
            "duration_s": self._duration_s,
            "chamber_recovery_s": self._chamber_recovery_s,
            # The holder the coater ran under; empty = the holder was
            # left alone.
            "holder": self._required_holder,
            # The rotation the stage took before the coater, its frame
            # and whether it was compucentric; None = the rotation was
            # left alone / the stage's default frame.
            "rotation_deg": self._rotation_deg,
            "rotation_coordinate_system": self._rotation_coordinate_system,
            "rotation_compucentric": self._rotation_compucentric,
        }