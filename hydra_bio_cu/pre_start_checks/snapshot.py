"""Hardware snapshot used by the pre-start check system.

A :class:`HardwareSnapshot` is a frozen capture of every piece
of hardware state any pre-start check needs to read. Built once
at the start of an orchestrator pass and passed to every
:meth:`PreStartCheck.evaluate` call in that pass — so checks
become pure functions of state, and a single hardware read
serves all checks that need the same field.

Growing the snapshot
--------------------
New checks may need new hardware fields. Add them to
:class:`HardwareSnapshot` and to :func:`gather_snapshot`. The
dataclass is the explicit registry of "what hardware state
pre-start checks can see" — keeping it as a dataclass rather
than a free-form dict keeps that surface auditable in one place.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from ..microscope import MicroscopeClientLike

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class HardwareSnapshot:
    """Frozen capture of hardware state at pre-start evaluation.

    All distances are in metres; all angles in radians — matching
    AutoScript's native units. User-facing display in dialogs
    converts to mm / degrees at the check site, where the
    conversion stays co-located with the threshold constant.

    Attributes:
        stage_x_m: Stage X coordinate, metres.
        stage_y_m: Stage Y coordinate, metres.
        stage_z_m: Stage Z coordinate, metres.
        stage_r_rad: Stage rotation angle, radians.
        stage_t_rad: Stage tilt angle, radians.
        stage_is_linked: True if stage Z is linked to free
            working distance. See
            ``microscope.specimen.stage.is_linked`` in the
            AutoScript reference.
        sem_optical_mode: The SEM's optical mode (xT's SEM mode) as
            AutoScript names it, e.g. ``"Standard"``; ``""`` when the
            read failed, which the SEM mode check treats as unknown
            and passes.
    """
    stage_x_m: float
    stage_y_m: float
    stage_z_m: float
    stage_r_rad: float
    stage_t_rad: float
    stage_is_linked: bool
    sem_optical_mode: str = ""


def gather_snapshot(
    microscope: MicroscopeClientLike, *, with_sem_mode: bool = False,
) -> HardwareSnapshot:
    """Read hardware state into a :class:`HardwareSnapshot`.

    One stage position read and one is-linked read — done once per
    orchestrator pass and shared across all checks — plus one SEM mode
    read when ``with_sem_mode`` is set (the Cryo Prep workflow sets it
    only when an enabled GIS Deposition scans with the SEM, the one
    case :class:`SEMModeCheck` runs). Defensive
    ``float`` / ``bool`` casts protect against any SDK quirks
    (e.g., numpy scalars on the real facade); they're cheap and
    keep the snapshot's field types predictable.

    Args:
        microscope: The microscope client (real or simulated).
            Must expose ``stage.current_position`` and
            ``stage.is_linked``, and ``electron_beam.optical_mode``
            when ``with_sem_mode`` is set.
        with_sem_mode: Read the SEM optical mode too.

    Returns:
        A fresh :class:`HardwareSnapshot` reflecting the
        hardware state at this call site.
    """
    pos = microscope.stage.current_position
    # The SEM mode is advisory (an ASK_CONFIRM check): a failed read
    # must not refuse a Start the stage reads would have allowed.
    sem_optical_mode = ""
    if with_sem_mode:
        try:
            sem_optical_mode = str(microscope.electron_beam.optical_mode)
        except Exception:
            logger.warning(
                "gather_snapshot: SEM optical mode read failed; the SEM "
                "mode check will pass", exc_info=True,
            )
    snapshot = HardwareSnapshot(
        stage_x_m=float(pos.x),
        stage_y_m=float(pos.y),
        stage_z_m=float(pos.z),
        stage_r_rad=float(pos.r),
        stage_t_rad=float(pos.t),
        stage_is_linked=bool(microscope.stage.is_linked),
        sem_optical_mode=sem_optical_mode,
    )
    logger.debug("gather_snapshot: %r", snapshot)
    return snapshot