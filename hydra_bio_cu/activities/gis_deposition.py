"""GIS Deposition activity service.

Hardware-side implementation of the GIS Deposition activity used in
Cryo Prep workflows. Sequence:

1. Resolve the GIS port (looked up by name from settings).
2. With a Scan During Deposition, set up the scanning beam before
   anything moves: select the scan quad (SEM quad 1, FIB quad 2),
   stop any scan there and confirm it is idle, show the beam in the
   quad (confirming idle again after a device change), turn the beam
   on if it is off, switch the SEM to mode 1 if needed, and set the
   species (FIB), voltage and current, each read back and logged. A
   failure here ends the activity before the stage moves.
3. Select the xT holder the position needs (``required_holder``: the
   holder the position was saved with, else the Start holder), verified
   by readback — Microscope Control refuses moves to positions outside
   the selected holder's limits. When the holder changes the stage
   first tilts to 0° under the holder selected now, so the holder
   changes while the stage is flat (see ``microscope/holder.py``).
4. Move the stage to the deposition position: a staged move (tilt to
   0°, move X/Y/Z/R, tilt to the position's tilt) when ``staged`` is
   set, one five-axis move otherwise. Every stage ends with an arrival
   check; a shortfall ends the activity before the needle moves. See
   ``microscope/stage_moves.py``.
5. With a scan, after arrival: read the field width limits (logged
   with the pre-move limits), set the field width capped at 95% of the
   reported maximum, then the resolution and dwell.
6. Insert the GIS needle.
7. Open the valve.
8. Per-second interruptible deposition loop. With a scan, the scan
   starts one scan delay after the valve opens and stops one scan
   delay before it closes. Once the quad reads acquiring, a beam that
   reads blanked is unblanked. With auto contrast and brightness ticked,
   xT's routine runs on the scan quad as soon as the scan starts; it
   blocks for a few seconds, which count as scan time (the loop
   credits them so the valve-open time stays the duration).
9. Stop the scan — always, if it was started.
10. Close the valve — always, including on stop.
11. Retract the needle — always, including on stop and exception.
12. Per-second interruptible chamber recovery.

The cleanup guarantees are implemented with nested try/finally: the
outer block owns the needle (insert/retract), the middle block owns
the valve (open/close), the inner block owns the scan (start/stop).
Stop checks happen at every safe point; the retract itself is never
skipped. Timed waits use ``stop_event.wait(1)`` so a Stop press is
honoured at once. A valve close or needle retract that raises fails
the activity, whatever the deposition's own result, so the workflow
does not go on with the valve open or the needle in.

Stopping the scan selects the scan quad again, aborts the acquisition
and reads the imaging state until it is idle. If it is still
acquiring after ``defaults.SCAN_STOP_TIMEOUT_S`` the beam is blanked,
the valve still closes and the needle retracts, and the activity
fails ("scan did not stop, beam blanked"), which halts the workflow.

A scan that may have delivered no dose does not end the deposition:
when the quad does not read acquiring within
``defaults.SCAN_START_TIMEOUT_S`` of the start, or the beam still
reads blanked after the unblank, the activity completes with a
warning as its last status and under ``warning`` in its summary,
which the workflow adds to its final status.

The activity receives target coordinates already resolved to a
:class:`StageTarget`, plus the position name for status messages;
the workflow runner resolves the position id before the run starts.
Without a scan, GIS Deposition does not modify beam state.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from .. import defaults
from ..microscope.electron_beam_ops import ElectronBeamOpsLike
from ..microscope.gis_ops import GISOpsLike
from ..microscope.holder import (
    SHORTFALL_HOLDER_HINT,
    HolderSwitchAborted,
    reach_holder,
)
from ..microscope.imaging_ops import (
    DEVICE_ELECTRON_BEAM,
    DEVICE_ION_BEAM,
    STATE_ACQUIRING,
    STATE_IDLE,
    ImagingOpsLike,
)
from ..microscope.ion_beam_ops import (
    IonBeamOpsLike,
    PlasmaGasValue,
    resolve_plasma_gas_enum,
)
from ..microscope.stage_moves import (
    StageMoveShortfall,
    StageTarget,
    staged_move,
)
from ..microscope.stage_ops import StageOpsLike
from ..pre_start_checks import PreStartCheck
from ..pre_start_checks.checks import (
    StagePositionWithinSafeRangeCheck,
    ZLinkedToFreeWorkingDistanceCheck
)
from ..cryo.scan_timing import scan_time
from ..status_text import SEE_LOG, exception_detail
from .base import (
    ActivityResult,
    ActivityService,
    ProgressCallback,
    StatusCallback,
    report_activity_exception,
    report_indeterminate,
)
from .beam_setup import prepare_electron_beam, prepare_ion_beam

logger = logging.getLogger(__name__)


#: Status after a scan that would not stop (the beam was blanked).
SCAN_DID_NOT_STOP_STATUS = f"scan did not stop, beam blanked {SEE_LOG}"

#: Warnings for a scan that may have delivered no dose; ``{beam}`` is
#: the beam label. The deposition itself goes on.
SCAN_BEAM_BLANKED_WARNING = "{beam} beam blanked, no scan " + SEE_LOG
SCAN_NOT_CONFIRMED_WARNING = "{beam} scan did not start " + SEE_LOG


@dataclass(frozen=True)
class ScanSettings:
    """The Scan During Deposition settings an activity runs with.

    Built by the workflow from a :class:`GISDepositionRecord` whose
    scan is ticked. Only the selected beam's values are carried:
    ``species_name`` / ``species_value`` and ``current_a`` at 12 kV for
    the FIB; ``voltage_v`` and ``current_a`` for the SEM. ``hfw_m`` is
    the selected beam's field width; the resolution, dwell and delay
    are shared.
    """
    beam: str
    current_a: float
    voltage_v: float
    hfw_m: float
    resolution: str
    dwell_s: float
    delay_s: int
    acb: bool = True
    species_name: str = ""
    species_value: PlasmaGasValue = None

    @property
    def is_sem(self) -> bool:
        return self.beam == defaults.SCAN_BEAM_SEM

    @property
    def beam_label(self) -> str:
        """``"SEM"`` or ``"FIB"`` for status text and the session log."""
        return "SEM" if self.is_sem else "FIB"

    @property
    def quad(self) -> int:
        return defaults.SCAN_QUAD_SEM if self.is_sem else defaults.SCAN_QUAD_FIB

    @property
    def device(self) -> str:
        return DEVICE_ELECTRON_BEAM if self.is_sem else DEVICE_ION_BEAM

    @classmethod
    def from_record(cls, record: Any) -> "ScanSettings":
        """Build the settings for the beam a record selects."""
        if record.scan_beam == defaults.SCAN_BEAM_SEM:
            return cls(
                beam=defaults.SCAN_BEAM_SEM,
                current_a=float(record.scan_sem_current_a),
                voltage_v=float(record.scan_sem_voltage_v),
                hfw_m=float(record.scan_sem_hfw_m),
                resolution=str(record.scan_resolution),
                dwell_s=float(record.scan_dwell_s),
                delay_s=int(record.scan_delay_s),
                acb=bool(record.scan_acb),
            )
        species_name = defaults.PLASMA_GAS_SPECIES_NAMES[
            int(record.scan_ion_species_index)
        ]
        return cls(
            beam=defaults.SCAN_BEAM_FIB,
            current_a=float(record.scan_fib_current_a),
            voltage_v=float(defaults.SCAN_FIB_HIGH_VOLTAGE_V),
            hfw_m=float(record.scan_fib_hfw_m),
            resolution=str(record.scan_resolution),
            dwell_s=float(record.scan_dwell_s),
            delay_s=int(record.scan_delay_s),
            acb=bool(record.scan_acb),
            species_name=species_name,
            species_value=resolve_plasma_gas_enum(species_name),
        )


class GISDepositionService(ActivityService):
    """Activity that performs a single-site GIS deposition."""

    activity_id = "gis_deposition"

    def __init__(
        self,
        gis_ops: GISOpsLike,
        stage_ops: StageOpsLike,
        gis_port_name: str,
        target_position: StageTarget,
        position_name: str,
        duration_s: int,
        chamber_recovery_s: int,
        staged: bool,
        instance_id: str,
        required_holder: str = "",
        scan: Optional[ScanSettings] = None,
        imaging_ops: Optional[ImagingOpsLike] = None,
        electron_beam_ops: Optional[ElectronBeamOpsLike] = None,
        ion_beam_ops: Optional[IonBeamOpsLike] = None,
    ) -> None:
        """Construct the activity.

        Parameters mirror the :class:`GISDepositionRecord` fields,
        with two enrichments done by the workflow runner:

        * ``gis_port_name`` — pulled from
          :attr:`SettingsController.gisGasPortName`.
        * ``target_position`` / ``position_name`` — resolved from
          ``position_id`` against the StagePositionsController. The
          runner refuses to start if the resolution fails, so the
          activity gets a guaranteed-valid position.

        ``staged`` comes from
        :attr:`SettingsController.zeroTiltBeforeStageMoves` (via the
        workflow settings snapshot). When True, the move to
        ``target_position`` is a staged move — see the module
        docstring.

        ``required_holder`` is the xT holder to select before the move
        to the position (the holder the position was saved with, else
        the Start holder); empty means "leave the holder alone". When
        the holder changes, the stage tilts to 0° under the holder
        selected now first.

        ``scan`` carries the Scan During Deposition settings, or None
        for a plain deposition. With a scan, ``imaging_ops`` and the
        ops of the scanning beam (``electron_beam_ops`` for the SEM,
        ``ion_beam_ops`` for the FIB) are required.
        """
        super().__init__()
        self._gis = gis_ops
        self._stage = stage_ops
        self._imaging = imaging_ops
        self._electron_beam = electron_beam_ops
        self._ion_beam = ion_beam_ops

        self._gis_port_name = str(gis_port_name)
        self._target_position = target_position
        self._position_name = str(position_name)
        self._duration_s = int(duration_s)
        self._chamber_recovery_s = int(chamber_recovery_s)
        self._staged = bool(staged)
        self._required_holder = str(required_holder)
        self._scan = scan
        if scan is not None:
            if imaging_ops is None:
                raise ValueError(
                    "GISDepositionService needs imaging_ops for a scan"
                )
            if scan.is_sem and electron_beam_ops is None:
                raise ValueError(
                    "GISDepositionService needs electron_beam_ops for an "
                    "SEM scan"
                )
            if not scan.is_sem and ion_beam_ops is None:
                raise ValueError(
                    "GISDepositionService needs ion_beam_ops for a FIB scan"
                )
        # Filled in during the run for the session log: what the beam
        # read back after setup, and the field width limits before and
        # after the stage move.
        self._scan_readback: Dict[str, Any] = {}
        # How long the scan actually ran (seconds of the deposition
        # clock, the auto contrast and brightness included), once it
        # has started.
        self._scan_window_s: Optional[int] = None
        self._hfw_limits_before: Optional[Tuple[float, float]] = None
        self._scan_stop_failed = False
        # A failure reported while the valve or needle still had to be
        # put back: (status, detail), repeated once the cleanup is done.
        self._failure_status: Optional[Tuple[str, str]] = None
        # Set when the valve close or the needle retract raised.
        self._cleanup_failed = False
        # A scan that may have delivered no dose: (warning, detail).
        self._scan_warning: Optional[Tuple[str, str]] = None
        # Override the class default with this instance's id. Read by
        # the workflow runner for per-instance status routing.
        self.instance_id = str(instance_id)

    @property
    def _scan_beam(self) -> Any:
        """The ops of the scanning beam (the scan is set)."""
        return self._electron_beam if self._scan.is_sem else self._ion_beam

    def run(
        self,
        stop_event: threading.Event,
        on_progress: ProgressCallback,
        on_status: StatusCallback,
    ) -> ActivityResult:
        log_prefix = f"GIS Deposition [{self.instance_id}]"
        # Distinct from log_prefix: omits the instance_id (which the
        # user can't see and doesn't need) and uses the user-facing
        # capitalization. Threaded through report_activity_exception
        # to compose tooltip-ready status messages on failure.
        status_prefix = "GIS deposition"

        logger.info(
            "%s: starting (port=%r, position=%r, duration=%ds, "
            "recovery=%ds, scan=%r)",
            log_prefix,
            self._gis_port_name,
            self._position_name,
            self._duration_s,
            self._chamber_recovery_s,
            self._scan,
        )

        # ---------------------------------------------------------------
        # Resolve the GIS port. A bad name produces an AutoScript
        # exception, which we treat as a fatal error for the activity.
        # ---------------------------------------------------------------
        try:
            port = self._gis.get_port(self._gis_port_name)
        except Exception as exc:
            report_activity_exception(
                on_status, log_prefix, status_prefix, "port lookup", exc,
            )
            return ActivityResult.EXCEPTION

        if stop_event.is_set():
            return ActivityResult.STOP

        report_indeterminate(on_progress)

        # ---------------------------------------------------------------
        # Scan During Deposition: set the beam up before anything moves.
        # ---------------------------------------------------------------
        if self._scan is not None:
            early = self._set_up_beam(
                stop_event, on_status, log_prefix, status_prefix,
            )
            if early is not None:
                return early
            if stop_event.is_set():
                return ActivityResult.STOP

        # ---------------------------------------------------------------
        # Select the holder the position needs before moving there:
        # Microscope Control refuses positions outside the selected
        # holder's limits. When the holder changes the stage tilts to
        # 0° first, under the holder selected now, whatever the Zero
        # Tilt Before Stage Moves setting says (see
        # microscope/holder.py); the switch is verified by readback and
        # a failed or overridden switch ends the activity before the
        # stage moves to the position. No-op when the holder is already
        # selected.
        # ---------------------------------------------------------------
        if self._required_holder:
            try:
                reach_holder(
                    self._stage, self._required_holder,
                    should_abort=stop_event.is_set,
                    on_status=on_status,
                )
            except StageMoveShortfall as exc:
                return self._stopped_short(
                    on_status, log_prefix, status_prefix, exc,
                )
            except HolderSwitchAborted:
                logger.info("%s: stopped during the holder selection", log_prefix)
                return ActivityResult.STOP
            except Exception as exc:
                report_activity_exception(
                    on_status, log_prefix, status_prefix,
                    "holder selection", exc,
                )
                return ActivityResult.EXCEPTION
            if stop_event.is_set():
                return ActivityResult.STOP

        # ---------------------------------------------------------------
        # Move the stage to the deposition position: a staged move (tilt
        # to 0°, move X/Y/Z/R, tilt to the position's tilt) when the Zero
        # Tilt Before Stage Moves setting is on, one move otherwise. Each
        # stage is read back; a shortfall (xT clamping the move at the
        # holder limits) ends the activity before the needle moves.
        # AutoScript stage moves are uninterruptible; stop requests are
        # honoured between stages. Indeterminate progress throughout.
        # ---------------------------------------------------------------
        try:
            arrived = staged_move(
                self._stage, self._target_position,
                staged=self._staged, name=self._position_name,
                on_status=on_status, should_stop=stop_event.is_set,
            )
        except StageMoveShortfall as exc:
            return self._stopped_short(
                on_status, log_prefix, status_prefix, exc,
            )
        except Exception as exc:
            report_activity_exception(
                on_status, log_prefix, status_prefix, "stage move", exc,
            )
            return ActivityResult.EXCEPTION

        if not arrived or stop_event.is_set():
            return ActivityResult.STOP

        # ---------------------------------------------------------------
        # Scan During Deposition: field width, resolution and dwell,
        # once the stage is at the position (the field width limits may
        # depend on it).
        # ---------------------------------------------------------------
        if self._scan is not None:
            early = self._set_scan_field(on_status, log_prefix, status_prefix)
            if early is not None:
                return early
            if stop_event.is_set():
                return ActivityResult.STOP

        # ---------------------------------------------------------------
        # Insert needle, open valve, deposit, close valve, retract
        # needle. Nested try/finally guarantees cleanup on every exit
        # path — see module docstring for the unwinding model.
        # ---------------------------------------------------------------
        on_status(f"Inserting {self._gis_port_name} GIS needle...")
        try:
            port.insert()
        except Exception as exc:
            report_activity_exception(
                on_status, log_prefix, status_prefix,
                "inserting GIS needle", exc,
            )
            return ActivityResult.EXCEPTION

        try:
            result = self._run_deposition_with_inserted_needle(
                port, stop_event, on_progress, on_status, log_prefix,
                status_prefix,
            )
        finally:
            # The retract always runs — stop, completion, exception.
            try:
                on_status(f"Retracting {self._gis_port_name} GIS needle...")
                port.retract()
            except Exception as exc:
                self._cleanup_failed = True
                self._report_failure_before_cleanup(
                    on_status, log_prefix, status_prefix,
                    "retracting GIS needle", exc,
                )

        if self._scan_stop_failed:
            # Reported last so the status survives the valve and needle
            # cleanup messages: the beam is blanked and the workflow
            # halts on this failure.
            on_status(
                f"{status_prefix}: {SCAN_DID_NOT_STOP_STATUS}",
                f"The {self._scan.beam_label} scan in quad {self._scan.quad} "
                f"was still acquiring {defaults.SCAN_STOP_TIMEOUT_S:.0f} s "
                "after the stop; the beam was blanked.",
            )
            return ActivityResult.EXCEPTION
        if self._failure_status is not None:
            # Repeated so the reason outlasts the cleanup messages.
            on_status(*self._failure_status)
        if self._cleanup_failed:
            return ActivityResult.EXCEPTION
        if (result is ActivityResult.COMPLETE
                and self._scan_warning is not None):
            warning, detail = self._scan_warning
            on_status(f"{status_prefix}: {warning}", detail)
        return result

    def _report_failure_before_cleanup(
        self,
        on_status: StatusCallback,
        log_prefix: str,
        status_prefix: str,
        phase: str,
        exc: BaseException,
    ) -> None:
        """Report a failure in, or followed by, the valve and needle cleanup.

        The cleanup reports its own steps, so the failure status is
        kept and ``run`` repeats it as the activity's last status.
        """
        def _remember(text: str, detail: str = "") -> None:
            self._failure_status = (text, detail)
            on_status(text, detail)

        report_activity_exception(
            _remember, log_prefix, status_prefix, phase, exc,
        )

    @staticmethod
    def _stopped_short(
        on_status: StatusCallback,
        log_prefix: str,
        status_prefix: str,
        exc: StageMoveShortfall,
    ) -> ActivityResult:
        """Report a shortfall before the needle moves; called in ``except``."""
        logger.exception("%s: stage move stopped short", log_prefix)
        logger.warning("%s: %s", log_prefix, SHORTFALL_HOLDER_HINT)
        on_status(
            f"{status_prefix}: stage did not reach position {SEE_LOG}",
            exception_detail(exc),
        )
        return ActivityResult.EXCEPTION

    # --- Scan During Deposition: beam setup ---------------------------------

    def _set_up_beam(
        self,
        stop_event: threading.Event,
        on_status: StatusCallback,
        log_prefix: str,
        status_prefix: str,
    ) -> Optional[ActivityResult]:
        """Step 2 of the module docstring; None when the beam is ready.

        The quad is prepared here; the beam itself goes through the
        helpers shared with Sputter Coat (``beam_setup``), which name
        the failing step and honour stop requests between steps.
        """
        scan = self._scan
        beam = self._scan_beam
        label = scan.beam_label
        on_status(f"Setting up {label} scan...")

        # Select the scan quad, make sure nothing is scanning there,
        # then show the beam in it: a quad's device is only changed
        # while the quad is idle. The state read before the change
        # belongs to the device shown then, so it is read again after.
        try:
            self._imaging.active_view = scan.quad
            self._confirm_quad_idle()
            if self._show_scan_beam():
                self._confirm_quad_idle()
        except Exception as exc:
            report_activity_exception(
                on_status, log_prefix, status_prefix, "scan quad", exc,
            )
            return ActivityResult.EXCEPTION
        if stop_event.is_set():
            return ActivityResult.STOP

        if scan.is_sem:
            early = prepare_electron_beam(
                beam,
                high_voltage_v=scan.voltage_v,
                current_a=scan.current_a,
                optical_modes=defaults.SCAN_SEM_MODE_1_NAMES,
                stop_event=stop_event, on_status=on_status,
                log_prefix=log_prefix, status_prefix=status_prefix,
                readback=self._scan_readback,
            )
        else:
            early = prepare_ion_beam(
                beam,
                species_name=scan.species_name,
                species_value=scan.species_value,
                high_voltage_v=scan.voltage_v,
                current_a=scan.current_a,
                stop_event=stop_event, on_status=on_status,
                log_prefix=log_prefix, status_prefix=status_prefix,
                readback=self._scan_readback,
            )
        if early is not None:
            return early

        # The field width limits before the stage move, to compare with
        # the limits read after it (a question only the tool answers).
        try:
            self._hfw_limits_before = beam.hfw_limits
        except Exception:
            logger.warning(
                "%s: could not read the %s field width limits before the "
                "move", log_prefix, label, exc_info=True,
            )
        logger.info(
            "%s: %s beam ready for the scan; readback %r; field width "
            "limits before the move %r",
            log_prefix, label, self._scan_readback, self._hfw_limits_before,
        )
        return None

    def _show_scan_beam(self) -> bool:
        """Show the scanning beam in the active (scan) quad.

        Returns True when the quad's device was changed.
        """
        scan = self._scan
        device = self._imaging.active_device
        if device == scan.device:
            return False
        logger.info(
            "Quad %d shows %r; switching it to %r for the scan",
            scan.quad, device, scan.device,
        )
        self._imaging.active_device = scan.device
        return True

    def _confirm_quad_idle(self) -> None:
        """Stop any scan in the active quad and confirm it is idle."""
        if self._imaging.state == STATE_ACQUIRING:
            logger.info(
                "Quad %d is acquiring; stopping it before the setup",
                self._scan.quad,
            )
            self._imaging.stop_acquisition()
        if not self._wait_until_idle():
            raise RuntimeError(
                f"quad {self._scan.quad} is still acquiring "
                f"{defaults.SCAN_STOP_TIMEOUT_S:.0f} s after the stop"
            )

    def _wait_until_idle(self) -> bool:
        """Poll the active quad's state until idle, within the stop timeout."""
        return self._wait_for_state(STATE_IDLE, defaults.SCAN_STOP_TIMEOUT_S)

    def _wait_for_state(self, state: str, timeout_s: float) -> bool:
        """Poll the active quad until it reads ``state``; False on timeout."""
        deadline = time.monotonic() + timeout_s
        while True:
            if self._imaging.state == state:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(defaults.SCAN_STOP_POLL_S)

    # --- Scan During Deposition: field width, resolution, dwell -------------

    def _set_scan_field(
        self,
        on_status: StatusCallback,
        log_prefix: str,
        status_prefix: str,
    ) -> Optional[ActivityResult]:
        """Step 5 of the module docstring; None on success."""
        scan = self._scan
        beam = self._scan_beam
        on_status(f"Setting {scan.beam_label} scan field...")
        # One guarded phase per write, so a refusal names the setting.
        try:
            limits = beam.hfw_limits
        except Exception as exc:
            report_activity_exception(
                on_status, log_prefix, status_prefix, "field width limits", exc,
            )
            return ActivityResult.EXCEPTION
        logger.info(
            "%s: %s field width limits after the move %r (before %r)",
            log_prefix, scan.beam_label, limits, self._hfw_limits_before,
        )
        cap = limits[1] * defaults.SCAN_HFW_CAP_FRACTION
        hfw = scan.hfw_m
        if hfw > cap:
            logger.warning(
                "%s: field width %.3e m capped at %.3e m (%.0f%% of the "
                "reported maximum %.3e m)",
                log_prefix, hfw, cap,
                defaults.SCAN_HFW_CAP_FRACTION * 100, limits[1],
            )
            hfw = cap
        if hfw < limits[0]:
            logger.warning(
                "%s: field width %.3e m raised to the reported minimum "
                "%.3e m", log_prefix, hfw, limits[0],
            )
            hfw = limits[0]
        self._scan_readback.update({
            "hfw_limits_before_m": self._hfw_limits_before,
            "hfw_limits_after_m": limits,
        })
        # The field width has a safe substitute (the widest field is the
        # lowest dose per area), so a refused write falls back to it.
        try:
            self._set_field_width(beam, hfw, log_prefix)
        except Exception as exc:
            report_activity_exception(
                on_status, log_prefix, status_prefix, "setting field width", exc,
            )
            return ActivityResult.EXCEPTION
        for phase, attr, value in (
            ("resolution", "resolution", scan.resolution),
            ("dwell time", "dwell_time_s", scan.dwell_s),
        ):
            logger.info("%s: setting %s %s to %r", log_prefix, scan.beam_label,
                        phase, value)
            try:
                setattr(beam, attr, value)
                self._scan_readback[attr] = getattr(beam, attr)
            except Exception as exc:
                report_activity_exception(
                    on_status, log_prefix, status_prefix,
                    f"setting {phase}", exc,
                )
                return ActivityResult.EXCEPTION
        logger.info("%s: scan readback %r", log_prefix, self._scan_readback)
        return None

    def _set_field_width(self, beam: Any, hfw: float, log_prefix: str) -> None:
        """Write the field width; on a refusal, fall back to the widest field.

        The fallback re-reads the limits and writes
        ``SCAN_HFW_CAP_FRACTION`` of the reported maximum, logging the
        refusal and the value used (console log only; the scan goes
        on). A second refusal propagates and fails the activity.
        """
        label = self._scan.beam_label
        logger.info("%s: setting %s field width to %r", log_prefix, label, hfw)
        try:
            beam.horizontal_field_width = hfw
        except Exception:
            limits = beam.hfw_limits
            fallback = limits[1] * defaults.SCAN_HFW_CAP_FRACTION
            logger.warning(
                "%s: %s refused field width %.3e m; falling back to %.3e m "
                "(%.0f%% of the reported maximum %.3e m)",
                log_prefix, label, hfw, fallback,
                defaults.SCAN_HFW_CAP_FRACTION * 100, limits[1], exc_info=True,
            )
            beam.horizontal_field_width = fallback
            self._scan_readback["hfw_fallback_m"] = fallback
        self._scan_readback["horizontal_field_width_m"] = (
            beam.horizontal_field_width
        )

    # --- Scan During Deposition: start / stop -------------------------------

    def _start_scan(self) -> None:
        """Select the scan quad, start live imaging and check the beam."""
        self._imaging.active_view = self._scan.quad
        self._imaging.start_acquisition()
        scan = self._scan
        logger.info("%s scan started in quad %d", scan.beam_label, scan.quad)
        if not self._wait_for_state(
            STATE_ACQUIRING, defaults.SCAN_START_TIMEOUT_S,
        ):
            # The blanker is left alone: a quad that is not acquiring
            # may read blanked without the blanker being in.
            logger.warning(
                "%s scan in quad %d did not read acquiring within %.0f s "
                "of the start; the deposition goes on",
                scan.beam_label, scan.quad, defaults.SCAN_START_TIMEOUT_S,
            )
            self._scan_readback["scan_start_unconfirmed"] = True
            self._scan_warning = (
                SCAN_NOT_CONFIRMED_WARNING.format(beam=scan.beam_label),
                f"Quad {scan.quad} did not read acquiring within "
                f"{defaults.SCAN_START_TIMEOUT_S:.0f} s of the scan start; "
                "the deposition went on.",
            )
            return
        self._unblank_if_blanked()

    def _unblank_if_blanked(self) -> None:
        """Unblank the scanning beam when it reads blanked mid-scan.

        A scan that would not stop leaves its beam blanked (see
        :meth:`_stop_scan`); a later scan under that blanker would
        deliver no dose. Checked once the quad reads acquiring, when a
        blanked reading can only mean the blanker is in. The scan goes
        on either way: a failed read is logged, and a beam that stays
        blanked is recorded as the activity's warning.
        """
        label = self._scan.beam_label
        try:
            blanked = self._scan_beam.is_blanked
        except Exception:
            logger.warning(
                "%s is_blanked could not be read; the scan goes on",
                label, exc_info=True,
            )
            return
        logger.info(
            "%s is_blanked reads %r with the scan running", label, blanked,
        )
        if not blanked:
            return
        self._scan_readback["beam_was_blanked"] = True
        detail = (
            f"The {label} beam stayed blanked after an unblank; the "
            "deposition went on without the scan."
        )
        try:
            self._scan_beam.unblank()
            still_blanked = self._scan_beam.is_blanked
        except Exception as exc:
            logger.warning(
                "%s beam could not be unblanked", label, exc_info=True,
            )
            still_blanked = True
            detail = f"{detail} {exception_detail(exc)}"
        if not still_blanked:
            logger.warning(
                "%s beam was blanked when the scan started; unblanked", label,
            )
            return
        logger.warning(
            "%s beam still reads blanked after the unblank; the deposition "
            "goes on without the scan", label,
        )
        self._scan_readback["beam_still_blanked"] = True
        self._scan_warning = (
            SCAN_BEAM_BLANKED_WARNING.format(beam=label), detail,
        )

    def _auto_contrast_brightness(
        self, on_status: StatusCallback, log_prefix: str,
    ) -> float:
        """Run xT's auto contrast and brightness on the scan quad.

        Blocks for a few seconds (uninterruptible); returns how long it
        took, which the deposition loop counts as scan time. A failure
        is a warning: the scan goes on, only darker or brighter than
        it could be.
        """
        on_status("Adjusting contrast and brightness...")
        t0 = time.monotonic()
        try:
            self._imaging.active_view = self._scan.quad
            self._imaging.run_auto_cb()
            self._scan_readback["detector_contrast"] = (
                self._imaging.detector_contrast
            )
            self._scan_readback["detector_brightness"] = (
                self._imaging.detector_brightness
            )
            logger.info(
                "%s: auto contrast and brightness done in %.1f s "
                "(contrast %.3f, brightness %.3f)",
                log_prefix, time.monotonic() - t0,
                self._scan_readback["detector_contrast"],
                self._scan_readback["detector_brightness"],
            )
        except Exception:
            logger.warning(
                "%s: auto contrast and brightness failed; the scan goes on",
                log_prefix, exc_info=True,
            )
        return time.monotonic() - t0

    def _stop_scan(self, on_status: StatusCallback, log_prefix: str) -> bool:
        """Abort the scan and confirm the quad idle; blank the beam if not.

        Returns True when the quad read back idle. On False the beam has
        been blanked (best-effort) and the caller fails the activity.
        """
        scan = self._scan
        on_status(f"Stopping {scan.beam_label} scan...")
        idle = False
        try:
            self._imaging.active_view = scan.quad
            self._imaging.stop_acquisition()
            idle = self._wait_until_idle()
        except Exception:
            logger.exception("%s: stopping the scan raised", log_prefix)
        if idle:
            logger.info("%s: %s scan stopped", log_prefix, scan.beam_label)
            return True
        logger.error(
            "%s: %s scan in quad %d did not stop within %.0f s; blanking "
            "the beam",
            log_prefix, scan.beam_label, scan.quad, defaults.SCAN_STOP_TIMEOUT_S,
        )
        try:
            self._scan_beam.blank()
            logger.warning("%s: %s beam blanked", log_prefix, scan.beam_label)
        except Exception:
            logger.exception(
                "%s: blanking the %s beam failed", log_prefix, scan.beam_label,
            )
        return False

    # --- Deposition ---------------------------------------------------------

    def _run_deposition_with_inserted_needle(
        self,
        port: Any,
        stop_event: threading.Event,
        on_progress: ProgressCallback,
        on_status: StatusCallback,
        log_prefix: str,
        status_prefix: str,
    ) -> ActivityResult:
        """Run the deposition and recovery, with the GIS already inserted.

        Caller's ``finally`` block handles needle retraction on every
        exit path. This method's own ``finally`` handles valve closure,
        and the one inside it stops the scan.
        """
        on_status(f"Opening {self._gis_port_name} valve...")
        try:
            port.open()
        except Exception as exc:
            self._report_failure_before_cleanup(
                on_status, log_prefix, status_prefix, "opening valve", exc,
            )
            return ActivityResult.EXCEPTION

        try:
            result = self._deposit(
                stop_event, on_progress, on_status, log_prefix, status_prefix,
            )
        finally:
            try:
                on_status(f"Closing {self._gis_port_name} valve...")
                port.close()
            except Exception as exc:
                self._cleanup_failed = True
                self._report_failure_before_cleanup(
                    on_status, log_prefix, status_prefix,
                    "closing valve", exc,
                )
        if self._cleanup_failed:
            return ActivityResult.EXCEPTION
        if result is not ActivityResult.COMPLETE:
            return result

        # Chamber recovery — only reached on successful deposition.
        # Same loop structure as the deposition phase; status message
        # is "Chamber recovery: {elapsed}/{total} s" to match GIS
        # Purge's recovery format (the two activities share this
        # conceptual phase, so they should look identical in the
        # StatusBar).
        if self._chamber_recovery_s > 0:
            if stop_event.is_set():
                return ActivityResult.STOP

            for elapsed in range(self._chamber_recovery_s):
                if stop_event.is_set():
                    logger.info(
                        "%s: cancelled during chamber recovery",
                        log_prefix,
                    )
                    return ActivityResult.STOP
                on_progress(elapsed, self._chamber_recovery_s)
                on_status(
                    f"Chamber recovery: {elapsed}/{self._chamber_recovery_s} s"
                )
                stop_event.wait(1)
            on_progress(
                self._chamber_recovery_s, self._chamber_recovery_s
            )
            on_status(
                f"Chamber recovery: {self._chamber_recovery_s}/{self._chamber_recovery_s} s"
            )
            stop_event.wait(1)

        on_status(
            f"GIS deposition at {self._position_name} complete"
        )
        logger.info("%s: complete", log_prefix)
        return ActivityResult.COMPLETE

    def _deposit(
        self,
        stop_event: threading.Event,
        on_progress: ProgressCallback,
        on_status: StatusCallback,
        log_prefix: str,
        status_prefix: str,
    ) -> ActivityResult:
        """The timed deposition with the valve open; the scan inside it.

        Counts elapsed seconds from 0 to N-1, emitting progress and
        status before each one-second wait, then emits the terminal N/N
        frame and holds for one second so the progress bar visibly
        reaches 100%. With a scan, the scan starts once ``elapsed``
        reaches the delay and stops once it reaches ``N - delay``; auto
        contrast and brightness runs right after the start and the
        seconds it took are credited to ``elapsed`` so the valve-open
        time stays the duration. The ``finally`` stops a scan that is
        still running on any other exit.
        """
        scan = self._scan
        total = self._duration_s
        scan_started = False
        scan_stopped = False
        scan_start = 0
        elapsed = 0
        try:
            while elapsed < total:
                if stop_event.is_set():
                    logger.info(
                        "%s: cancelled during deposition", log_prefix,
                    )
                    return ActivityResult.STOP
                if scan is not None:
                    if not scan_started and elapsed >= scan.delay_s:
                        # Marked before the call so the finally stops a
                        # scan that started even though the call raised.
                        scan_started = True
                        scan_start = elapsed
                        try:
                            self._start_scan()
                        except Exception as exc:
                            self._report_failure_before_cleanup(
                                on_status, log_prefix, status_prefix,
                                "starting scan", exc,
                            )
                            return ActivityResult.EXCEPTION
                        if scan.acb:
                            took = self._auto_contrast_brightness(
                                on_status, log_prefix,
                            )
                            elapsed = min(total, elapsed + int(round(took)))
                    if (scan_started and not scan_stopped
                            and elapsed >= total - scan.delay_s):
                        scan_stopped = True
                        self._scan_window_s = elapsed - scan_start
                        if not self._stop_scan(on_status, log_prefix):
                            self._scan_stop_failed = True
                            return ActivityResult.EXCEPTION
                if elapsed >= total:
                    break
                scanning = scan_started and not scan_stopped
                on_progress(elapsed, total)
                on_status(
                    f"GIS deposition: {elapsed}/{total} s"
                    + (f", {scan.beam_label} scanning" if scanning else "")
                )
                stop_event.wait(1)
                elapsed += 1
            on_progress(total, total)
            on_status(f"GIS deposition: {total}/{total} s")
            stop_event.wait(1)
            return ActivityResult.COMPLETE
        finally:
            if scan_started and not scan_stopped:
                scan_stopped = True
                self._scan_window_s = elapsed - scan_start
                if not self._stop_scan(on_status, log_prefix):
                    self._scan_stop_failed = True

    @classmethod
    def pre_start_checks(cls) -> List[PreStartCheck]:
        """GIS Deposition requires Z linked to FWD and verifies the
        stage is in a safe position before moving.

        The Z-link requirement is a hard precondition (REFUSE on
        failure): an unlinked Z makes the deposition position's Z
        value meaningless and risks needle collision. The stage
        position check is advisory (ASK_CONFIRM on failure) —
        operationally unusual positions are surfaced for user
        confirmation, not blocked. The SEM mode check for an SEM scan
        belongs to the workflow, which knows which activities scan.
        """
        return [
            ZLinkedToFreeWorkingDistanceCheck(),
            StagePositionWithinSafeRangeCheck(),
        ]

    def parameter_summary(self) -> Dict[str, Any]:
        """Provenance summary — captured from the activity as constructed.

        ``gis_port_name`` comes from the workflow's settings snapshot at
        commit time, so the recorded value reflects what the activity
        actually used — not whatever the user might set later. The
        ``position_name`` is the saved-position name captured at
        construction; if the user renames that saved position after
        the run, the log still records the name as it was at run time,
        which is the lab-notebook-correct behavior. ``position_id`` is
        intentionally not surfaced — the service doesn't carry it, and
        widening the constructor just for logging would violate the
        "activity self-describes from its constructor state" principle.

        With a scan, the ``scan_*`` keys record the beam and settings
        the scan ran with, ``scan_readback`` what the beam read back
        during the run, and ``scan_time_actual_s`` how long the scan
        ran once it started (the auto contrast and brightness
        included), beside the nominal ``scan_time_s``. ``warning`` is
        present when the scan may have delivered no dose. The runner
        captures the summary again when the activity finishes.
        """
        summary: Dict[str, Any] = {
            "gis_port_name": self._gis_port_name,
            "position_name": self._position_name,
            "duration_s": self._duration_s,
            "chamber_recovery_s": self._chamber_recovery_s,
            "staged_move": self._staged,
            # The holder selected for the position (its saved holder,
            # else the Start holder); empty = the holder was left alone.
            "holder": self._required_holder,
            # "SEM" / "FIB" when the deposition scans, else "".
            "scan_beam": "" if self._scan is None else self._scan.beam_label,
        }
        if self._scan is not None:
            scan = self._scan
            summary.update({
                "scan_ion_species": scan.species_name,
                "scan_voltage_v": scan.voltage_v,
                "scan_current_a": scan.current_a,
                "scan_hfw_m": scan.hfw_m,
                "scan_resolution": scan.resolution,
                "scan_dwell_s": scan.dwell_s,
                "scan_delay_s": scan.delay_s,
                "scan_time_s": scan_time(self._duration_s, scan.delay_s),
                "scan_acb": scan.acb,
                "scan_readback": dict(self._scan_readback),
            })
            if self._scan_window_s is not None:
                summary["scan_time_actual_s"] = self._scan_window_s
            if self._scan_warning is not None:
                summary["warning"] = self._scan_warning[0]
        return summary
