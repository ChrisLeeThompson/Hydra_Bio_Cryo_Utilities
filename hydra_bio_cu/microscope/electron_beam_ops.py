"""Electron beam hardware ops.

Wraps AutoScript's ``microscope.beams.electron_beam`` with a narrow,
intention-revealing surface. Two implementations live side by side:

* :class:`ElectronBeamOps` — real, backed by ``SdbMicroscopeClient.beams.electron_beam``.
* :class:`SimulatedElectronBeamOps` — in-memory simulation for offline UI development.

The surface covers what the Stage / Scan page needs (scan rotation)
and what Scan During Deposition needs: beam on/off, high voltage,
beam current, the optical mode (xT's SEM mode), the horizontal field
width and its limits, the scan resolution and dwell, and blanking.
The class structure mirrors :mod:`ion_beam_ops` so the two beams stay
symmetric.

Units are AutoScript's: volts, amperes, metres, seconds, radians.
The optical mode and the resolution are strings (``"Standard"``,
``"4096x3536"``); AutoScript's ``OpticalMode`` and
``ScanningResolution`` enumerations hold the same strings.
"""
from __future__ import annotations

import logging
import math
from typing import Any, List, Tuple

from .. import defaults

logger = logging.getLogger(__name__)


class ElectronBeamOps:
    """Real electron beam ops backed by ``SdbMicroscopeClient.beams.electron_beam``."""

    def __init__(self, sdb: Any) -> None:
        self._sdb = sdb

    @property
    def _beam(self) -> Any:
        return self._sdb.beams.electron_beam

    # --- On / off ---------------------------------------------------------

    @property
    def is_on(self) -> bool:
        return bool(self._beam.is_on)

    def turn_on(self) -> None:
        logger.info("Electron beam: turn_on")
        self._beam.turn_on()

    def turn_off(self) -> None:
        logger.info("Electron beam: turn_off")
        self._beam.turn_off()

    # --- Voltage and current -----------------------------------------------

    @property
    def high_voltage(self) -> float:
        return float(self._beam.high_voltage.value)

    @high_voltage.setter
    def high_voltage(self, value: float) -> None:
        logger.info("Electron beam: setting high voltage to %.0f V", value)
        self._beam.high_voltage.value = float(value)

    @property
    def beam_current(self) -> float:
        return float(self._beam.beam_current.value)

    @beam_current.setter
    def beam_current(self, value: float) -> None:
        logger.info("Electron beam: setting beam current to %.3e A", value)
        self._beam.beam_current.value = float(value)

    # --- Optical mode (SEM mode) -------------------------------------------

    @property
    def optical_mode(self) -> str:
        return str(self._beam.optical_mode.value)

    @optical_mode.setter
    def optical_mode(self, value: str) -> None:
        logger.info("Electron beam: setting optical mode to %r", value)
        self._beam.optical_mode.value = str(value)

    @property
    def optical_modes_available(self) -> List[str]:
        return [str(m) for m in self._beam.optical_mode.available_values]

    # --- Field width, resolution, dwell ------------------------------------

    @property
    def horizontal_field_width(self) -> float:
        return float(self._beam.horizontal_field_width.value)

    @horizontal_field_width.setter
    def horizontal_field_width(self, value: float) -> None:
        logger.info(
            "Electron beam: setting horizontal field width to %.3e m", value,
        )
        self._beam.horizontal_field_width.value = float(value)

    @property
    def hfw_limits(self) -> Tuple[float, float]:
        """``(min, max)`` of the horizontal field width, in metres."""
        limits = self._beam.horizontal_field_width.limits
        return float(limits.min), float(limits.max)

    @property
    def resolution(self) -> str:
        return str(self._beam.scanning.resolution.value)

    @resolution.setter
    def resolution(self, value: str) -> None:
        logger.info("Electron beam: setting resolution to %r", value)
        self._beam.scanning.resolution.value = str(value)

    @property
    def dwell_time_s(self) -> float:
        return float(self._beam.scanning.dwell_time.value)

    @dwell_time_s.setter
    def dwell_time_s(self, value: float) -> None:
        logger.info("Electron beam: setting dwell time to %.3e s", value)
        self._beam.scanning.dwell_time.value = float(value)

    # --- Blanking ----------------------------------------------------------

    @property
    def is_blanked(self) -> bool:
        return bool(self._beam.is_blanked)

    def blank(self) -> None:
        logger.info("Electron beam: blank")
        self._beam.blank()

    def unblank(self) -> None:
        logger.info("Electron beam: unblank")
        self._beam.unblank()

    # --- Scan rotation -----------------------------------------------------

    @property
    def scan_rotation_rad(self) -> float:
        """Current scan rotation, in radians.

        Used by the Stage / Scan page's "Scan Rotate SEM and FIB
        180°" operation, which canonically toggles between 0 and π.
        """
        return float(self._beam.scanning.rotation.value)

    @scan_rotation_rad.setter
    def scan_rotation_rad(self, value: float) -> None:
        logger.info("Electron beam: setting scan rotation to %.4f rad", value)
        self._beam.scanning.rotation.value = float(value)


# --- Simulated implementation -------------------------------------------


# Field width limits the simulated SEM reports (xT's mode 1 maximum).
_SIM_HFW_LIMITS_M: Tuple[float, float] = (1e-6, 2.8e-3)
# The modes the Hydra's Elstar column lists (mode 1 is "FieldFree").
_SIM_OPTICAL_MODES: List[str] = ["FieldFree", "Immersion", "EDX"]


class SimulatedElectronBeamOps:
    """Simulated electron beam ops for offline development.

    Tracks state in memory so subsequent reads reflect prior writes.
    Starts in the mode named by ``defaults.DEV_SIMULATED_SEM_OPTICAL_MODE``
    so the SEM mode pre-start check can be exercised without hardware.
    """

    def __init__(self) -> None:
        self._is_on: bool = True
        # 2 kV at 0.10 nA — a plausible imaging setting to restore.
        self._high_voltage: float = 2000.0
        self._beam_current: float = 0.10e-9
        self._optical_mode: str = str(defaults.DEV_SIMULATED_SEM_OPTICAL_MODE)
        self._hfw: float = 500e-6
        self._resolution: str = "1536x1024"
        self._dwell_time_s: float = 1e-6
        self._is_blanked: bool = False
        # Scan rotation starts at 0 rad — the canonical "untoggled"
        # state expected by the Stage / Scan page's flip operation.
        # Pairs with :class:`SimulatedIonBeamOps`'s same default so
        # the two beams start in a canonical (0, 0) pair.
        self._scan_rotation_rad: float = 0.0

    @property
    def is_on(self) -> bool:
        return self._is_on

    def turn_on(self) -> None:
        logger.info("Simulated electron beam: turn_on")
        self._is_on = True

    def turn_off(self) -> None:
        logger.info("Simulated electron beam: turn_off")
        self._is_on = False

    @property
    def high_voltage(self) -> float:
        return self._high_voltage

    @high_voltage.setter
    def high_voltage(self, value: float) -> None:
        logger.info(
            "Simulated electron beam: setting high voltage to %.0f V", value,
        )
        self._high_voltage = float(value)

    @property
    def beam_current(self) -> float:
        return self._beam_current

    @beam_current.setter
    def beam_current(self, value: float) -> None:
        logger.info(
            "Simulated electron beam: setting beam current to %.3e A", value,
        )
        self._beam_current = float(value)

    @property
    def optical_mode(self) -> str:
        return self._optical_mode

    @optical_mode.setter
    def optical_mode(self, value: str) -> None:
        value = str(value)
        if value not in _SIM_OPTICAL_MODES:
            raise ValueError(f"Optical mode {value!r} is not available")
        logger.info("Simulated electron beam: setting optical mode to %r", value)
        self._optical_mode = value

    @property
    def optical_modes_available(self) -> List[str]:
        return list(_SIM_OPTICAL_MODES)

    @property
    def horizontal_field_width(self) -> float:
        return self._hfw

    @horizontal_field_width.setter
    def horizontal_field_width(self, value: float) -> None:
        value = float(value)
        lo, hi = _SIM_HFW_LIMITS_M
        if not lo <= value <= hi:
            raise ValueError(
                f"Specified value is out of range: {value!r} m "
                f"(horizontal field width accepts [{lo!r}, {hi!r}])"
            )
        logger.info(
            "Simulated electron beam: setting horizontal field width to "
            "%.3e m", value,
        )
        self._hfw = value

    @property
    def hfw_limits(self) -> Tuple[float, float]:
        return _SIM_HFW_LIMITS_M

    @property
    def resolution(self) -> str:
        return self._resolution

    @resolution.setter
    def resolution(self, value: str) -> None:
        logger.info("Simulated electron beam: setting resolution to %r", value)
        self._resolution = str(value)

    @property
    def dwell_time_s(self) -> float:
        return self._dwell_time_s

    @dwell_time_s.setter
    def dwell_time_s(self, value: float) -> None:
        logger.info(
            "Simulated electron beam: setting dwell time to %.3e s", value,
        )
        self._dwell_time_s = float(value)

    @property
    def is_blanked(self) -> bool:
        return self._is_blanked

    def blank(self) -> None:
        logger.info("Simulated electron beam: blank")
        self._is_blanked = True

    def unblank(self) -> None:
        logger.info("Simulated electron beam: unblank")
        self._is_blanked = False

    @property
    def scan_rotation_rad(self) -> float:
        return self._scan_rotation_rad

    @scan_rotation_rad.setter
    def scan_rotation_rad(self, value: float) -> None:
        value = float(value)
        # Mirror the real hardware's input domain. AutoScript's
        # scanning.rotation rejects writes outside [0, 2π) — observed
        # on hardware, where a write of exactly 2π raised "specified
        # value is out of range". Enforcing the same domain here makes
        # out-of-range writes fail in simulation instead of passing
        # silently.
        if not 0.0 <= value < math.tau:
            raise ValueError(
                f"Specified value is out of range: {value!r} rad "
                "(scan rotation accepts [0, 2*pi))"
            )
        logger.info(
            "Simulated electron beam: setting scan rotation to %.4f rad", value,
        )
        self._scan_rotation_rad = value


# Type alias for callers that accept either implementation.
ElectronBeamOpsLike = ElectronBeamOps | SimulatedElectronBeamOps
