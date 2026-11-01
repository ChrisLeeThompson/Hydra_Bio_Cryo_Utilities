"""Beam preparation shared by Sputter Coat and Scan During Deposition.

Both activities bring a beam to a known state before they use it. The
sequences live here so a change to the strike handling or the status
wording reaches both:

* :func:`prepare_ion_beam` — species, then on, then high voltage, then
  current. The species goes first because a plasma-gas switch
  re-strikes the source and shifts the valid voltage and current
  ranges; the beam is turned on (when off) only after it, and read
  back until it reports on.
* :func:`prepare_electron_beam` — on, then the optical mode (xT's SEM
  mode 1, by whichever name the column reports it), then high voltage,
  then current.

Each step is its own guarded phase, reported through
:func:`report_activity_exception` so a failure names what it was
doing, and the stop event is honoured between steps (a species
switch can take minutes). Each function returns None when the beam
is ready, or the :class:`ActivityResult` the activity should return.
An optional ``readback`` dict receives what the beam reported after
each write, for the session log.
"""
from __future__ import annotations

import logging
import threading
from typing import Any, Dict, Optional, Sequence

from .. import defaults
from ..status_text import format_beam_current
from .base import ActivityResult, StatusCallback, report_activity_exception

logger = logging.getLogger(__name__)


def _turn_on(
    beam: Any,
    label: str,
    stop_event: threading.Event,
    on_status: StatusCallback,
    log_prefix: str,
) -> None:
    """Turn ``beam`` on when it is off and wait until it reads on.

    Raises :class:`RuntimeError` when the beam still reads off after
    ``defaults.BEAM_ON_CONFIRM_TIMEOUT_S``; hardware errors propagate.
    A stop request ends the wait early (the caller's stop check then
    returns STOP).
    """
    if beam.is_on:
        return
    on_status(f"Turning on {label}...")
    beam.turn_on()
    deadline = defaults.BEAM_ON_CONFIRM_TIMEOUT_S
    waited = 0.0
    while not beam.is_on:
        if stop_event.is_set() or waited >= deadline:
            break
        stop_event.wait(defaults.BEAM_ON_CONFIRM_POLL_S)
        waited += defaults.BEAM_ON_CONFIRM_POLL_S
    if beam.is_on:
        logger.info("%s: %s is on", log_prefix, label)
        return
    if stop_event.is_set():
        logger.info(
            "%s: stop requested while waiting for the %s to turn on",
            log_prefix, label,
        )
        return
    raise RuntimeError(f"{label} did not turn on within {deadline:.0f} s")


def prepare_ion_beam(
    ion_beam: Any,
    *,
    species_name: str,
    species_value: Any,
    high_voltage_v: float,
    current_a: float,
    stop_event: threading.Event,
    on_status: StatusCallback,
    log_prefix: str,
    status_prefix: str,
    readback: Optional[Dict[str, Any]] = None,
) -> Optional[ActivityResult]:
    """Set the PFIB species, turn it on, and set its voltage and current.

    AutoScript snaps the current to the nearest preset of the active
    species; ``readback`` records what it chose.
    """
    readback = {} if readback is None else readback

    on_status(f"Setting PFIB species to {species_name}...")
    try:
        ion_beam.plasma_gas = species_value
        readback["ion_species"] = str(ion_beam.plasma_gas)
    except Exception as exc:
        report_activity_exception(
            on_status, log_prefix, status_prefix, "setting ion species", exc,
        )
        return ActivityResult.EXCEPTION
    if stop_event.is_set():
        return ActivityResult.STOP

    try:
        _turn_on(ion_beam, "ion beam", stop_event, on_status, log_prefix)
    except Exception as exc:
        report_activity_exception(
            on_status, log_prefix, status_prefix, "turning on ion beam", exc,
        )
        return ActivityResult.EXCEPTION
    if stop_event.is_set():
        return ActivityResult.STOP

    on_status(f"Setting PFIB high voltage to {high_voltage_v / 1000:.0f} kV...")
    try:
        ion_beam.high_voltage = high_voltage_v
        readback["high_voltage_v"] = ion_beam.high_voltage
    except Exception as exc:
        report_activity_exception(
            on_status, log_prefix, status_prefix, "setting high voltage", exc,
        )
        return ActivityResult.EXCEPTION
    if stop_event.is_set():
        return ActivityResult.STOP

    on_status(f"Setting beam current to {format_beam_current(current_a)}...")
    try:
        ion_beam.beam_current = current_a
        readback["beam_current_a"] = ion_beam.beam_current
    except Exception as exc:
        report_activity_exception(
            on_status, log_prefix, status_prefix, "setting beam current", exc,
        )
        return ActivityResult.EXCEPTION
    logger.info("%s: ion beam ready; readback %r", log_prefix, readback)
    return None


def prepare_electron_beam(
    electron_beam: Any,
    *,
    high_voltage_v: float,
    current_a: float,
    optical_modes: Sequence[str],
    stop_event: threading.Event,
    on_status: StatusCallback,
    log_prefix: str,
    status_prefix: str,
    readback: Optional[Dict[str, Any]] = None,
) -> Optional[ActivityResult]:
    """Turn the SEM on, switch it to mode 1, and set its voltage and current.

    ``optical_modes`` are the names a column may report for xT's SEM
    mode 1 (``defaults.SCAN_SEM_MODE_1_NAMES``). The SEM is left alone
    when its mode is one of them; otherwise it is switched to the first
    of them it lists in ``available_values`` (never switched back), and
    the activity fails when it lists none. The current mode and the
    list are logged at every setup.
    """
    readback = {} if readback is None else readback

    try:
        _turn_on(electron_beam, "SEM beam", stop_event, on_status, log_prefix)
    except Exception as exc:
        report_activity_exception(
            on_status, log_prefix, status_prefix, "turning on SEM beam", exc,
        )
        return ActivityResult.EXCEPTION
    if stop_event.is_set():
        return ActivityResult.STOP

    try:
        mode = electron_beam.optical_mode
        available = list(electron_beam.optical_modes_available)
        logger.info(
            "%s: SEM optical mode %r; available %r; mode 1 names %r",
            log_prefix, mode, available, list(optical_modes),
        )
        if mode not in optical_modes:
            target = next((m for m in optical_modes if m in available), None)
            if target is None:
                raise RuntimeError(
                    f"the SEM lists no mode 1 ({', '.join(optical_modes)}) "
                    f"among its optical modes {available}"
                )
            on_status("Switching SEM to mode 1...")
            logger.info(
                "%s: SEM optical mode %r -> %r", log_prefix, mode, target,
            )
            electron_beam.optical_mode = target
        readback["optical_mode"] = electron_beam.optical_mode
        readback["optical_modes_available"] = available
    except Exception as exc:
        report_activity_exception(
            on_status, log_prefix, status_prefix, "switching SEM mode", exc,
        )
        return ActivityResult.EXCEPTION
    if stop_event.is_set():
        return ActivityResult.STOP

    on_status(f"Setting SEM high voltage to {high_voltage_v / 1000:g} kV...")
    try:
        electron_beam.high_voltage = high_voltage_v
        readback["high_voltage_v"] = electron_beam.high_voltage
    except Exception as exc:
        report_activity_exception(
            on_status, log_prefix, status_prefix, "setting high voltage", exc,
        )
        return ActivityResult.EXCEPTION
    if stop_event.is_set():
        return ActivityResult.STOP

    on_status(
        f"Setting SEM beam current to {format_beam_current(current_a)}..."
    )
    try:
        electron_beam.beam_current = current_a
        readback["beam_current_a"] = electron_beam.beam_current
    except Exception as exc:
        report_activity_exception(
            on_status, log_prefix, status_prefix, "setting beam current", exc,
        )
        return ActivityResult.EXCEPTION
    logger.info("%s: SEM beam ready; readback %r", log_prefix, readback)
    return None
