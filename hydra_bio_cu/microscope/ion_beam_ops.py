"""Ion beam hardware ops.

Wraps AutoScript's ``microscope.beams.ion_beam`` with a narrow,
intention-revealing surface. Two implementations live side by side:

* :class:`IonBeamOps` — real, backed by ``SdbMicroscopeClient.beams.ion_beam``.
* :class:`SimulatedIonBeamOps` — in-memory simulation for offline UI development.

The exposed surface covers what Sputter Coat, Scan During Deposition
and the Stage / Scan page need: beam on/off, plasma gas selection,
high voltage, beam current, the horizontal field width and its limits,
the scan resolution and dwell, blanking, and scan rotation.

Plasma-gas opacity
------------------
On the real client, ``plasma_gas`` values are AutoScript's
``PlasmaGasType`` enum members; on the simulated client they're
strings. Both are accepted as setter inputs and returned by the
getter — activities should treat the value as opaque and compare
only via ``==``.

Plasma-gas name ↔ opaque value translation
------------------------------------------
The module-level :func:`resolve_plasma_gas_enum` helper translates an
activity-domain species name (``"Xenon"``, ``"Argon"``, …) into the
opaque value the setter accepts. Two callers use it today:

* :mod:`hydra_bio_cu.activities.sputter_coat` — to set the gas on the
  real beam (``ion_beam.plasma_gas = resolve_plasma_gas_enum(name)``)
  during a sputter run.
* :class:`hydra_bio_cu.workflows.cp_workflow.CPWorkflow` — to map the
  microscope's live ``plasma_gas`` reading *back* to a catalog index
  for the SputterCoat toggle-on auto-sync UX. The reverse lookup walks
  the catalog names, resolves each to its opaque value, and compares
  to the microscope reading via ``==`` (per the contract above).

The helper lives here rather than next to either consumer so the
name→enum mapping has one source of truth — same boundary as the
rest of this module.
"""
from __future__ import annotations

import logging
import math
from typing import Any, List, Tuple

logger = logging.getLogger(__name__)


# Plasma gas type — opaque to activity code. See module docstring.
PlasmaGasValue = Any


def resolve_plasma_gas_enum(species_name: str) -> PlasmaGasValue:
    """Translate a species name string to an AutoScript ``PlasmaGasType``.

    Done as a lazy import so this module can be loaded in a
    simulation-only environment where AutoScript isn't installed. The
    returned value is opaque to callers — they just hand it to the
    ``ion_beam.plasma_gas`` setter, or compare it to the getter's
    return value via ``==``.

    For simulation environments (where importing ``PlasmaGasType`` would
    fail), the helper falls back to returning the species name as a
    string. The
    simulated ion beam ops accept strings, so this works transparently.
    The real ion beam ops would reject a string with a clear AutoScript
    error, but that path is never taken with the real client.

    Unknown names (not in the four-element catalog) also fall back to
    the string, with a warning log — caller can still use the result
    as an opaque value, but a real-client setter call will fail
    informatively.
    """
    try:
        from autoscript_sdb_microscope_client.enumerations import PlasmaGasType
    except ImportError:
        logger.debug(
            "AutoScript not available; passing plasma gas as string %r",
            species_name,
        )
        return species_name

    enum_lookup = {
        "Xenon":    PlasmaGasType.XENON,
        "Argon":    PlasmaGasType.ARGON,
        "Oxygen":   PlasmaGasType.OXYGEN,
        "Nitrogen": PlasmaGasType.NITROGEN,
    }
    if species_name not in enum_lookup:
        logger.warning(
            "Unknown plasma gas species %r; passing through as string",
            species_name,
        )
        return species_name
    return enum_lookup[species_name]


class IonBeamOps:
    """Real ion beam ops backed by ``SdbMicroscopeClient.beams.ion_beam``."""

    def __init__(self, sdb: Any) -> None:
        self._sdb = sdb

    @property
    def is_on(self) -> bool:
        return bool(self._sdb.beams.ion_beam.is_on)

    def turn_on(self) -> None:
        logger.info("Ion beam: turn_on")
        self._sdb.beams.ion_beam.turn_on()

    def turn_off(self) -> None:
        logger.info("Ion beam: turn_off")
        self._sdb.beams.ion_beam.turn_off()

    @property
    def plasma_gas(self) -> PlasmaGasValue:
        return self._sdb.beams.ion_beam.source.plasma_gas.value

    @plasma_gas.setter
    def plasma_gas(self, value: PlasmaGasValue) -> None:
        logger.info("Ion beam: setting plasma gas to %r", value)
        self._sdb.beams.ion_beam.source.plasma_gas.value = value

    @property
    def plasma_gas_available(self) -> List[PlasmaGasValue]:
        return list(self._sdb.beams.ion_beam.source.plasma_gas.available_values)

    @property
    def high_voltage(self) -> float:
        return float(self._sdb.beams.ion_beam.high_voltage.value)

    @high_voltage.setter
    def high_voltage(self, value: float) -> None:
        logger.info("Ion beam: setting high voltage to %.0f V", value)
        self._sdb.beams.ion_beam.high_voltage.value = float(value)

    @property
    def beam_current(self) -> float:
        return float(self._sdb.beams.ion_beam.beam_current.value)

    @beam_current.setter
    def beam_current(self, value: float) -> None:
        logger.info("Ion beam: setting beam current to %.3e A", value)
        self._sdb.beams.ion_beam.beam_current.value = float(value)

    # --- Field width, resolution, dwell ------------------------------------

    @property
    def horizontal_field_width(self) -> float:
        return float(self._sdb.beams.ion_beam.horizontal_field_width.value)

    @horizontal_field_width.setter
    def horizontal_field_width(self, value: float) -> None:
        logger.info("Ion beam: setting horizontal field width to %.3e m", value)
        self._sdb.beams.ion_beam.horizontal_field_width.value = float(value)

    @property
    def hfw_limits(self) -> Tuple[float, float]:
        """``(min, max)`` of the horizontal field width, in metres."""
        limits = self._sdb.beams.ion_beam.horizontal_field_width.limits
        return float(limits.min), float(limits.max)

    @property
    def resolution(self) -> str:
        return str(self._sdb.beams.ion_beam.scanning.resolution.value)

    @resolution.setter
    def resolution(self, value: str) -> None:
        logger.info("Ion beam: setting resolution to %r", value)
        self._sdb.beams.ion_beam.scanning.resolution.value = str(value)

    @property
    def dwell_time_s(self) -> float:
        return float(self._sdb.beams.ion_beam.scanning.dwell_time.value)

    @dwell_time_s.setter
    def dwell_time_s(self, value: float) -> None:
        logger.info("Ion beam: setting dwell time to %.3e s", value)
        self._sdb.beams.ion_beam.scanning.dwell_time.value = float(value)

    # --- Blanking ----------------------------------------------------------

    @property
    def is_blanked(self) -> bool:
        return bool(self._sdb.beams.ion_beam.is_blanked)

    def blank(self) -> None:
        logger.info("Ion beam: blank")
        self._sdb.beams.ion_beam.blank()

    def unblank(self) -> None:
        logger.info("Ion beam: unblank")
        self._sdb.beams.ion_beam.unblank()

    # --- Scan rotation -----------------------------------------------------

    @property
    def scan_rotation_rad(self) -> float:
        """Current scan rotation, in radians.

        Used by the Stage / Scan page's "Scan Rotate SEM and FIB
        180°" operation, which canonically toggles between 0 and π.
        """
        return float(self._sdb.beams.ion_beam.scanning.rotation.value)

    @scan_rotation_rad.setter
    def scan_rotation_rad(self, value: float) -> None:
        logger.info("Ion beam: setting scan rotation to %.4f rad", value)
        self._sdb.beams.ion_beam.scanning.rotation.value = float(value)


# --- Simulated implementation -------------------------------------------


# Plasma gas values for the simulated client. Strings — comparable via
# == in activity code without depending on AutoScript's enum. Names
# match the real PlasmaGasType members so log output looks identical.
_SIM_PLASMA_GASES: List[str] = ["Xenon", "Argon", "Oxygen", "Nitrogen"]

# Field width limits the simulated FIB reports (xT's 12 kV maximum).
_SIM_HFW_LIMITS_M: Tuple[float, float] = (1e-6, 2.0e-3)


class SimulatedIonBeamOps:
    """Simulated ion beam ops for offline development.

    Tracks state in memory so subsequent reads reflect prior writes.
    Useful for verifying recorder save/restore without hardware.
    """

    def __init__(self) -> None:
        self._is_on: bool = False
        self._plasma_gas: str = _SIM_PLASMA_GASES[0]
        # 12 kV — a plausible Hydra Bio sputter HV starting value.
        self._high_voltage: float = 12000.0
        # 0.12 µA — matches the Xenon sputter default.
        self._beam_current: float = 0.12e-6
        self._hfw: float = 300e-6
        self._resolution: str = "1536x1024"
        self._dwell_time_s: float = 1e-6
        self._is_blanked: bool = False
        # Scan rotation starts at 0 rad — the canonical "untoggled"
        # state expected by the Stage / Scan page's flip operation.
        self._scan_rotation_rad: float = 0.0

    @property
    def is_on(self) -> bool:
        return self._is_on

    def turn_on(self) -> None:
        logger.info("Simulated ion beam: turn_on")
        self._is_on = True

    def turn_off(self) -> None:
        logger.info("Simulated ion beam: turn_off")
        self._is_on = False

    @property
    def plasma_gas(self) -> str:
        return self._plasma_gas

    @plasma_gas.setter
    def plasma_gas(self, value: str) -> None:
        canonical = str(value)
        logger.info("Simulated ion beam: setting plasma gas to %r", canonical)
        self._plasma_gas = canonical

    @property
    def plasma_gas_available(self) -> List[str]:
        return list(_SIM_PLASMA_GASES)

    @property
    def high_voltage(self) -> float:
        return self._high_voltage

    @high_voltage.setter
    def high_voltage(self, value: float) -> None:
        logger.info("Simulated ion beam: setting high voltage to %.0f V", value)
        self._high_voltage = float(value)

    @property
    def beam_current(self) -> float:
        return self._beam_current

    @beam_current.setter
    def beam_current(self, value: float) -> None:
        logger.info("Simulated ion beam: setting beam current to %.3e A", value)
        self._beam_current = float(value)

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
            "Simulated ion beam: setting horizontal field width to %.3e m",
            value,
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
        logger.info("Simulated ion beam: setting resolution to %r", value)
        self._resolution = str(value)

    @property
    def dwell_time_s(self) -> float:
        return self._dwell_time_s

    @dwell_time_s.setter
    def dwell_time_s(self, value: float) -> None:
        logger.info("Simulated ion beam: setting dwell time to %.3e s", value)
        self._dwell_time_s = float(value)

    @property
    def is_blanked(self) -> bool:
        return self._is_blanked

    def blank(self) -> None:
        logger.info("Simulated ion beam: blank")
        self._is_blanked = True

    def unblank(self) -> None:
        logger.info("Simulated ion beam: unblank")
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
            "Simulated ion beam: setting scan rotation to %.4f rad", value,
        )
        self._scan_rotation_rad = value


# Type alias for callers that accept either implementation.
IonBeamOpsLike = IonBeamOps | SimulatedIonBeamOps