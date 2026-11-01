"""Scan During Deposition timing rules.

Pure functions shared by the activities controller (editing rules),
the template loader (repairing hand-edited files), the workflow's
Start validation (the backstop) and the QML card (through the
controller). The scan starts one scan delay after the valve opens and
stops one scan delay before it closes, so::

    scan time = duration - 2 * scan delay

A deposition shorter than :data:`defaults.SCAN_MIN_DURATION_S` cannot
hold a scan at all (1 s delay + 1 s scan + 1 s delay).
"""
from __future__ import annotations

from .. import defaults


def scan_allowed(duration_s: int) -> bool:
    """True when ``duration_s`` can hold a scan at all."""
    return int(duration_s) >= defaults.SCAN_MIN_DURATION_S


def max_scan_delay(duration_s: int) -> int:
    """The largest scan delay that leaves the minimum scan time.

    Never below :data:`defaults.SCAN_DELAY_MIN_S`, even for durations
    too short for a scan (the delay keeps a valid value while the box
    is greyed out).
    """
    fits = (int(duration_s) - defaults.SCAN_TIME_MIN_S) // 2
    return max(defaults.SCAN_DELAY_MIN_S, fits)


def fit_scan_delay(duration_s: int, delay_s: int) -> int:
    """Clamp ``delay_s`` to ``[SCAN_DELAY_MIN_S, max_scan_delay]``.

    A duration change that leaves less than the minimum scan time
    shrinks the delay to the largest value that fits.
    """
    return max(
        defaults.SCAN_DELAY_MIN_S,
        min(int(delay_s), max_scan_delay(duration_s)),
    )


def scan_time(duration_s: int, delay_s: int) -> int:
    """The scan time for a duration and delay, at least the minimum."""
    return max(
        defaults.SCAN_TIME_MIN_S,
        int(duration_s) - 2 * int(delay_s),
    )


def scan_fits(duration_s: int, delay_s: int) -> bool:
    """True when the delay leaves the minimum scan time in the duration."""
    return (
        int(delay_s) >= defaults.SCAN_DELAY_MIN_S
        and int(duration_s) - 2 * int(delay_s) >= defaults.SCAN_TIME_MIN_S
    )


def frame_time_s(width: int, height: int, dwell_s: float) -> float:
    """The time one full frame takes: width × height × dwell."""
    return int(width) * int(height) * float(dwell_s)
