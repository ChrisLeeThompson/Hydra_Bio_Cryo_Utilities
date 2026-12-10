"""Records and restores the quads and both beams' scan settings.

A Scan During Deposition selects a quad, may change the device shown
in it, sets the scanning beam's horizontal field width, resolution and
dwell, and may run auto contrast and brightness on the quad's
detector. This recorder captures the active quad, the devices and the
detector contrast and brightness in the SEM and FIB quads, and both
beams' field width, resolution and dwell, and puts them back when the
run ends, on every exit path (ADR 0005). The capture is taken at
Start, or before the first scan when the scan was enabled during the
run. No setting governs it, and a failure is a warning, not a failed
run. A quad whose contrast and brightness cannot be read is left out
of the restore.

Capturing the devices in quads 1 and 2 selects each quad in turn
(AutoScript reads the device of the active quad), then re-selects the
quad that was active. Restores are single writes, skipped when the
readback already matches; a write that raises is reported and the
rest still attempted.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Tuple

from ... import defaults
from ..electron_beam_ops import ElectronBeamOpsLike
from ..imaging_ops import DeviceValue, ImagingOpsLike
from ..ion_beam_ops import IonBeamOpsLike
from .pfib_conditions import ABANDONED_FIELD, RestoreFailure, _exc_str

logger = logging.getLogger(__name__)


# The quads whose devices are captured: the SEM's and the FIB's.
_QUADS = (defaults.SCAN_QUAD_SEM, defaults.SCAN_QUAD_FIB)


@dataclass(frozen=True)
class BeamScanSnapshot:
    """One beam's field width (m), resolution and dwell (s)."""
    horizontal_field_width: float
    resolution: str
    dwell_time_s: float

    def __repr__(self) -> str:
        return (
            f"BeamScanSnapshot(hfw={self.horizontal_field_width:.3e}m, "
            f"resolution={self.resolution!r}, dwell={self.dwell_time_s:.3e}s)"
        )


@dataclass(frozen=True)
class ScanConditionsSnapshot:
    """The active quad, the devices and detector contrast / brightness
    in the SEM and FIB quads, and both beams' scan settings at capture."""
    active_view: int
    devices: Dict[int, DeviceValue]
    electron: BeamScanSnapshot
    ion: BeamScanSnapshot
    detectors: Dict[int, Tuple[float, float]] = field(default_factory=dict)


class ScanConditionsRecorder:
    """Captures and restores the quads and both beams' scan settings."""

    def __init__(
        self,
        imaging: ImagingOpsLike,
        electron_beam: ElectronBeamOpsLike,
        ion_beam: IonBeamOpsLike,
    ) -> None:
        self._imaging = imaging
        self._electron = electron_beam
        self._ion = ion_beam

    def capture(self) -> ScanConditionsSnapshot:
        """Read the quads and both beams' scan settings; failures propagate.

        The one read that may fail is a quad's detector contrast and
        brightness (a quad can show a device whose detector has
        neither): that quad then has no entry in ``detectors`` and the
        restore leaves its contrast and brightness alone. The quad that
        was active is selected again before returning, also when a read
        raises part-way.
        """
        active = self._imaging.active_view
        devices: Dict[int, DeviceValue] = {}
        detectors: Dict[int, Tuple[float, float]] = {}
        try:
            for quad in _QUADS:
                self._imaging.active_view = quad
                devices[quad] = self._imaging.active_device
                try:
                    detectors[quad] = (
                        self._imaging.detector_contrast,
                        self._imaging.detector_brightness,
                    )
                except Exception:
                    logger.warning(
                        "Scan conditions: quad %d contrast and brightness "
                        "could not be read; they will not be restored",
                        quad, exc_info=True,
                    )
        finally:
            if self._imaging.active_view != active:
                self._imaging.active_view = active
        snapshot = ScanConditionsSnapshot(
            active_view=active,
            devices=devices,
            electron=self._capture_beam(self._electron),
            ion=self._capture_beam(self._ion),
            detectors=detectors,
        )
        logger.info("Scan conditions captured: %r", snapshot)
        return snapshot

    @staticmethod
    def _capture_beam(beam) -> BeamScanSnapshot:
        return BeamScanSnapshot(
            horizontal_field_width=beam.horizontal_field_width,
            resolution=beam.resolution,
            dwell_time_s=beam.dwell_time_s,
        )

    def restore(
        self,
        snapshot: ScanConditionsSnapshot,
        *,
        should_abandon: Callable[[], bool] = lambda: False,
    ) -> List[RestoreFailure]:
        """Put back both beams' scan settings, the quad devices and the
        active quad; best-effort, abandonable between writes."""
        logger.info("Scan conditions restoring: %r", snapshot)
        failures: List[RestoreFailure] = []

        def abandoned(where: str) -> bool:
            if not should_abandon():
                return False
            logger.warning("Scan restore: abandoned by user (%s)", where)
            failures.append(RestoreFailure(
                field=ABANDONED_FIELD, error=f"abandoned by user ({where})",
            ))
            return True

        for label, beam, saved in (
            ("SEM", self._electron, snapshot.electron),
            ("FIB", self._ion, snapshot.ion),
        ):
            for field, attr, target in (
                ("field width", "horizontal_field_width",
                 saved.horizontal_field_width),
                ("resolution", "resolution", saved.resolution),
                ("dwell", "dwell_time_s", saved.dwell_time_s),
            ):
                if abandoned(f"before {label} {field}"):
                    return failures
                try:
                    if getattr(beam, attr) != target:
                        setattr(beam, attr, target)
                except Exception as exc:
                    logger.exception(
                        "Scan restore: failed to set %s %s", label, field,
                    )
                    failures.append(RestoreFailure(
                        field=f"{label} {field}", error=_exc_str(exc),
                    ))

        for quad, device in snapshot.devices.items():
            if abandoned(f"before quad {quad}"):
                return failures
            try:
                self._imaging.active_view = quad
                if self._imaging.active_device != device:
                    self._imaging.active_device = device
            except Exception as exc:
                logger.exception("Scan restore: failed to set quad %d", quad)
                failures.append(RestoreFailure(
                    field=f"quad {quad}", error=_exc_str(exc),
                ))
                continue
            # The detector's contrast and brightness, which auto
            # contrast and brightness changes.
            saved_cb = snapshot.detectors.get(quad)
            if saved_cb is None:
                continue
            try:
                contrast, brightness = saved_cb
                if self._imaging.detector_contrast != contrast:
                    self._imaging.detector_contrast = contrast
                if self._imaging.detector_brightness != brightness:
                    self._imaging.detector_brightness = brightness
            except Exception as exc:
                logger.exception(
                    "Scan restore: failed to set quad %d contrast/brightness",
                    quad,
                )
                failures.append(RestoreFailure(
                    field=f"quad {quad} contrast/brightness",
                    error=_exc_str(exc),
                ))

        if abandoned("before the active quad"):
            return failures
        try:
            if self._imaging.active_view != snapshot.active_view:
                self._imaging.active_view = snapshot.active_view
        except Exception as exc:
            logger.exception("Scan restore: failed to select the active quad")
            failures.append(RestoreFailure(
                field="active quad", error=_exc_str(exc),
            ))

        if failures:
            logger.warning(
                "Scan conditions restore finished with %d failure(s): %s",
                len(failures),
                "; ".join(f"{f.field} — {f.error}" for f in failures),
            )
        else:
            logger.info("Scan conditions restore complete")
        return failures
