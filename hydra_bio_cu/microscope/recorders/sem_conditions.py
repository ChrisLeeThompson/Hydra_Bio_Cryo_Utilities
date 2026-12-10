"""Records and restores the SEM's high voltage and beam current.

Captured at Start by the Cryo Prep workflow (or before the first SEM
scan, when that scan was enabled during the run) when the "Restore SEM
Voltage and Current" setting is on, and restored when the run ends on
every exit path (ADR 0005): a run stopped mid-scan would otherwise
leave the SEM at the deposition current. Changing the voltage or the
current moves nothing and re-strikes nothing, so both are single
idempotent writes, skipped when the readback already matches. The
beam's on/off state is captured too and put back only after a
successful run (``restore_on_off``), as the PFIB's is: an SEM scan
turns the SEM on when it was off. Nothing else (optical mode, field
width, blanking) is saved here; the quads and scan settings have their
own recorder.

Failures do not raise; they come back as :class:`RestoreFailure`
entries, as the PFIB recorder reports them, so the workflow can fold
them into the final status and the session log.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable, List

from ..electron_beam_ops import ElectronBeamOpsLike
from .pfib_conditions import ABANDONED_FIELD, RestoreFailure, _exc_str

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SEMConditionsSnapshot:
    """The SEM's high voltage (V), beam current (A) and on/off state at
    capture."""
    high_voltage: float
    beam_current: float
    is_on: bool = True

    def __repr__(self) -> str:
        return (
            f"SEMConditionsSnapshot("
            f"high_voltage={self.high_voltage:.0f}V, "
            f"beam_current={self.beam_current:.3e}A, "
            f"is_on={self.is_on})"
        )


class SEMConditionsRecorder:
    """Captures and restores the SEM's voltage and current."""

    def __init__(self, electron_beam: ElectronBeamOpsLike) -> None:
        self._beam = electron_beam

    def capture(self) -> SEMConditionsSnapshot:
        """Read the SEM's voltage and current; failures propagate."""
        snapshot = SEMConditionsSnapshot(
            high_voltage=self._beam.high_voltage,
            beam_current=self._beam.beam_current,
            is_on=self._beam.is_on,
        )
        logger.info("SEM conditions captured: %r", snapshot)
        return snapshot

    def restore(
        self,
        snapshot: SEMConditionsSnapshot,
        *,
        restore_on_off: bool = False,
        should_abandon: Callable[[], bool] = lambda: False,
    ) -> List[RestoreFailure]:
        """Write the captured voltage, then the current, then (with
        ``restore_on_off``) the on/off state; best-effort.

        Each value is written only when the readback differs. A write
        that raises is reported and the next value is still attempted.
        ``should_abandon`` is checked before each write; when it turns
        true the rest is skipped with an :data:`ABANDONED_FIELD` marker.
        The Cryo Prep workflow passes ``restore_on_off`` only after a
        successful run.
        """
        logger.info(
            "SEM conditions restoring (on_off=%s): %r", restore_on_off, snapshot,
        )
        failures: List[RestoreFailure] = []
        steps = [
            ("high voltage", "high_voltage", snapshot.high_voltage),
            ("beam current", "beam_current", snapshot.beam_current),
        ]
        if restore_on_off:
            steps.append(("beam on/off", "is_on", snapshot.is_on))
        for field, attr, target in steps:
            if should_abandon():
                logger.warning(
                    "SEM restore: abandoned by user (before %s)", field,
                )
                failures.append(RestoreFailure(
                    field=ABANDONED_FIELD,
                    error=f"abandoned by user (before {field})",
                ))
                return failures
            try:
                if getattr(self._beam, attr) != target:
                    if attr == "is_on":
                        if target:
                            self._beam.turn_on()
                        else:
                            self._beam.turn_off()
                    else:
                        setattr(self._beam, attr, target)
            except Exception as exc:
                logger.exception("SEM restore: failed to set %s", field)
                failures.append(RestoreFailure(field=field, error=_exc_str(exc)))
        if failures:
            logger.warning(
                "SEM conditions restore finished with %d failure(s): %s",
                len(failures),
                "; ".join(f"{f.field} — {f.error}" for f in failures),
            )
        else:
            logger.info("SEM conditions restore complete")
        return failures
