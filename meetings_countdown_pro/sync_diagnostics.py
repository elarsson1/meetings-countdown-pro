"""Diagnostics for countdown tick / audio synchronization.

Everything here observes timing; nothing changes it. Records go to the
``meetings_countdown_pro.sync`` logger. With ``--debug``, ``setup_sync_log()``
also writes them to a small rotating file, and the per-tick detail, the
main-thread stall watchdog and the per-countdown summary are enabled.

Glossary used in the log lines:

- ``late``: how far after its due time a timer actually fired (ms).
- ``shift``: how far the visual ticks were moved to follow the measured
  audio lag (ms).
- ``audio_err``: how far the audio position is behind where it should be if
  the audio were ending exactly at meeting start (ms, positive = behind).
- ``beat_err``: how far a tick landed from its audio beat (a whole second
  before the end of the file, per the player's position) after allowing for
  the user's clock offset (ms, positive = tick early). Excludes output-device
  latency, which the clock offset is meant to absorb.
- ``catch_ups``: ticks that ran more than a second late and jumped ahead.
"""

from __future__ import annotations

import logging
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Callable, Optional

from PyQt6.QtCore import QObject, Qt, QTimer

log = logging.getLogger("meetings_countdown_pro.sync")

SYNC_LOG_NAME = "sync.log"
STALL_HEARTBEAT_MS = 50
STALL_THRESHOLD_MS = 150


def setup_sync_log(config_dir: Path) -> Optional[Path]:
    """Write all sync diagnostics (DEBUG and up) to ``config_dir/sync.log``."""
    try:
        config_dir.mkdir(parents=True, exist_ok=True)
        path = config_dir / SYNC_LOG_NAME
        handler = RotatingFileHandler(path, maxBytes=1_000_000, backupCount=2, encoding="utf-8")
    except OSError as exc:
        log.warning("Could not open sync log: %s", exc)
        return None
    handler.setLevel(logging.DEBUG)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.DEBUG)
    return path


# ----------------------------------------------------------------------
# Pure helpers
# ----------------------------------------------------------------------

def fold_ms(value_ms: float) -> float:
    """Fold a millisecond phase into the range (-500, 500]."""
    folded = value_ms % 1000.0
    return folded - 1000.0 if folded > 500.0 else folded


def audio_schedule_error_ms(duration_ms: float, position_ms: float, remaining_s: float) -> float:
    """How far the audio is behind the meeting-anchored schedule (ms)."""
    expected_ms = duration_ms - remaining_s * 1000.0
    return expected_ms - position_ms


def beat_lag_ms(duration_ms: float, position_ms: float) -> float:
    """Time until the next whole-second-before-end beat, folded to (-500, 500]."""
    return fold_ms(duration_ms - position_ms)


def classify_step(previous: Optional[int], current: int) -> str:
    """Classify a change in the displayed number: ok, repeat, or skip."""
    if previous is None or current == previous - 1:
        return "ok"
    if current == previous:
        return "repeat"
    return "skip" if current < previous - 1 else "jump"


def system_power_state() -> str:
    """Thermal state and Low Power Mode, which both affect timer throttling."""
    try:
        from Foundation import NSProcessInfo

        info = NSProcessInfo.processInfo()
        thermal = {0: "nominal", 1: "fair", 2: "serious", 3: "critical"}.get(
            int(info.thermalState()), str(info.thermalState())
        )
        low_power = bool(info.isLowPowerModeEnabled())
        return f"thermal={thermal} low_power={low_power}"
    except Exception as exc:  # pragma: no cover - platform specific
        return f"power_state_unavailable({exc.__class__.__name__})"


# ----------------------------------------------------------------------
# Main-thread stall watchdog
# ----------------------------------------------------------------------

class StallWatchdog(QObject):
    """Detect main-thread stalls with a fast precise heartbeat timer.

    Any gap between heartbeats longer than ``threshold_ms`` means the event
    loop could not service timers for that long, so a tick due in that window
    fired late by up to the same amount.
    """

    def __init__(
        self,
        parent: Optional[QObject] = None,
        *,
        interval_ms: int = STALL_HEARTBEAT_MS,
        threshold_ms: int = STALL_THRESHOLD_MS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(parent)
        self._interval_ms = interval_ms
        self._threshold_ms = threshold_ms
        self._clock = clock
        self._last: Optional[float] = None
        self.stall_count = 0
        self.max_gap_ms = 0.0
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.setInterval(interval_ms)
        self._timer.timeout.connect(self.beat)

    def start(self) -> None:
        self._last = self._clock()
        self._timer.start()

    def stop(self) -> None:
        self._timer.stop()
        self._last = None

    def beat(self) -> None:
        now = self._clock()
        if self._last is not None:
            gap_ms = (now - self._last) * 1000.0
            self.max_gap_ms = max(self.max_gap_ms, gap_ms)
            if gap_ms > self._threshold_ms:
                self.stall_count += 1
                log.warning("[sync] main thread stall: %.0fms without servicing timers", gap_ms)
        self._last = now
