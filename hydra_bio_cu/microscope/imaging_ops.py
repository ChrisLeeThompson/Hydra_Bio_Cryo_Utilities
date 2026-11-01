"""Imaging (quad) hardware ops.

Wraps AutoScript's ``microscope.imaging`` with the narrow surface Scan
During Deposition needs: the active quad (AutoScript's "view"), the
imaging device shown in it, starting, stopping and reading the state of
live acquisition, the active detector's contrast and brightness, and
xT's auto contrast and brightness routine. Every call acts on the
active quad, as the AutoScript functions do. Two implementations live side by side:

* :class:`ImagingOps` — real, backed by ``SdbMicroscopeClient.imaging``.
* :class:`SimulatedImagingOps` — in-memory simulation for offline development.

Devices are the string ids :data:`DEVICE_ELECTRON_BEAM` and
:data:`DEVICE_ION_BEAM`; the real ops translate them to and from
AutoScript's ``ImagingDevice`` integers (1 and 2). Any other device
in a quad is returned as its integer so a restore can put it back.
The imaging state is one of AutoScript's ``ImagingState`` strings,
:data:`STATE_ACQUIRING` or :data:`STATE_IDLE`.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Union

from .. import defaults

logger = logging.getLogger(__name__)


DEVICE_ELECTRON_BEAM: str = "electron_beam"
DEVICE_ION_BEAM: str = "ion_beam"

STATE_ACQUIRING: str = "Acquiring"
STATE_IDLE: str = "Idle"

# AutoScript ImagingDevice integers for the two beams.
_DEVICE_TO_ID: Dict[str, int] = {DEVICE_ELECTRON_BEAM: 1, DEVICE_ION_BEAM: 2}
_ID_TO_DEVICE: Dict[int, str] = {v: k for k, v in _DEVICE_TO_ID.items()}

# A device id as this module reports it: one of the two beam ids, or
# AutoScript's integer for any other device.
DeviceValue = Union[str, int]


def _to_autoscript_device(device: DeviceValue) -> int:
    if isinstance(device, str):
        return _DEVICE_TO_ID[device]
    return int(device)


def _from_autoscript_device(device: Any) -> DeviceValue:
    value = int(device)
    return _ID_TO_DEVICE.get(value, value)


class ImagingOps:
    """Real imaging ops backed by ``SdbMicroscopeClient.imaging``."""

    def __init__(self, sdb: Any) -> None:
        self._sdb = sdb

    @property
    def active_view(self) -> int:
        return int(self._sdb.imaging.get_active_view())

    @active_view.setter
    def active_view(self, index: int) -> None:
        logger.info("Imaging: selecting quad %d", index)
        self._sdb.imaging.set_active_view(int(index))

    @property
    def active_device(self) -> DeviceValue:
        """The imaging device shown in the active quad."""
        return _from_autoscript_device(self._sdb.imaging.get_active_device())

    @active_device.setter
    def active_device(self, device: DeviceValue) -> None:
        logger.info("Imaging: setting the active quad's device to %r", device)
        self._sdb.imaging.set_active_device(_to_autoscript_device(device))

    def start_acquisition(self) -> None:
        """Start live imaging in the active quad; returns at once."""
        logger.info("Imaging: start_acquisition")
        self._sdb.imaging.start_acquisition()

    def stop_acquisition(self) -> None:
        """Stop live imaging in the active quad immediately (abort)."""
        logger.info("Imaging: stop_acquisition")
        self._sdb.imaging.stop_acquisition()

    @property
    def state(self) -> str:
        """``"Acquiring"`` or ``"Idle"`` for the active quad."""
        return str(self._sdb.imaging.state)

    # --- Active detector ------------------------------------------------

    @property
    def detector_contrast(self) -> float:
        """The active quad's detector contrast, 0 to 1."""
        return float(self._sdb.detector.contrast.value)

    @detector_contrast.setter
    def detector_contrast(self, value: float) -> None:
        logger.info("Imaging: setting detector contrast to %.3f", value)
        self._sdb.detector.contrast.value = float(value)

    @property
    def detector_brightness(self) -> float:
        """The active quad's detector brightness, 0 to 1."""
        return float(self._sdb.detector.brightness.value)

    @detector_brightness.setter
    def detector_brightness(self, value: float) -> None:
        logger.info("Imaging: setting detector brightness to %.3f", value)
        self._sdb.detector.brightness.value = float(value)

    def run_auto_cb(self) -> None:
        """Run xT's auto contrast and brightness (standard method) on the
        active quad's detector; blocks for a few seconds."""
        logger.info("Imaging: run_auto_cb")
        self._sdb.auto_functions.run_auto_cb()


# --- Simulated implementation -------------------------------------------


# What the simulated auto contrast and brightness settles on.
_SIM_ACB_CONTRAST: float = 0.55
_SIM_ACB_BRIGHTNESS: float = 0.45


class SimulatedImagingOps:
    """Simulated imaging ops: four quads with a device and a state each.

    Quad 1 starts with the electron beam and quad 2 with the ion beam,
    as the app expects. With ``defaults.DEV_FORCE_SCAN_STOP_FAILURE``
    set, ``stop_acquisition`` leaves the quad acquiring so the
    "scan did not stop" path can be exercised without hardware.
    """

    def __init__(self) -> None:
        self._active_view: int = 1
        self._devices: Dict[int, DeviceValue] = {
            1: DEVICE_ELECTRON_BEAM, 2: DEVICE_ION_BEAM, 3: 4, 4: 3,
        }
        self._states: Dict[int, str] = {q: STATE_IDLE for q in range(1, 5)}
        self._contrast: Dict[int, float] = {q: 0.30 for q in range(1, 5)}
        self._brightness: Dict[int, float] = {q: 0.20 for q in range(1, 5)}
        self.auto_cb_runs: int = 0

    @property
    def active_view(self) -> int:
        return self._active_view

    @active_view.setter
    def active_view(self, index: int) -> None:
        index = int(index)
        if index not in self._states:
            raise ValueError(f"Quad index {index!r} is not in 1..4")
        logger.info("Simulated imaging: selecting quad %d", index)
        self._active_view = index

    @property
    def active_device(self) -> DeviceValue:
        return self._devices[self._active_view]

    @active_device.setter
    def active_device(self, device: DeviceValue) -> None:
        logger.info(
            "Simulated imaging: setting quad %d's device to %r",
            self._active_view, device,
        )
        self._devices[self._active_view] = device

    def start_acquisition(self) -> None:
        logger.info(
            "Simulated imaging: start_acquisition in quad %d", self._active_view,
        )
        self._states[self._active_view] = STATE_ACQUIRING

    def stop_acquisition(self) -> None:
        logger.info(
            "Simulated imaging: stop_acquisition in quad %d", self._active_view,
        )
        if defaults.DEV_FORCE_SCAN_STOP_FAILURE:
            logger.warning(
                "Simulated imaging: DEV_FORCE_SCAN_STOP_FAILURE is set; "
                "quad %d keeps acquiring", self._active_view,
            )
            return
        self._states[self._active_view] = STATE_IDLE

    @property
    def state(self) -> str:
        return self._states[self._active_view]

    @property
    def detector_contrast(self) -> float:
        return self._contrast[self._active_view]

    @detector_contrast.setter
    def detector_contrast(self, value: float) -> None:
        self._contrast[self._active_view] = float(value)

    @property
    def detector_brightness(self) -> float:
        return self._brightness[self._active_view]

    @detector_brightness.setter
    def detector_brightness(self, value: float) -> None:
        self._brightness[self._active_view] = float(value)

    def run_auto_cb(self) -> None:
        logger.info(
            "Simulated imaging: run_auto_cb in quad %d", self._active_view,
        )
        self.auto_cb_runs += 1
        self._contrast[self._active_view] = _SIM_ACB_CONTRAST
        self._brightness[self._active_view] = _SIM_ACB_BRIGHTNESS


# Type alias for callers that accept either implementation.
ImagingOpsLike = ImagingOps | SimulatedImagingOps
