"""Audio player — QMediaPlayer wrapper with countdown sync logic."""

from __future__ import annotations

import logging
import statistics
import time
from pathlib import Path
from typing import Optional

from PyQt6.QtCore import QObject, Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtMultimedia import QAudioOutput, QMediaDevices, QMediaPlayer

from meetings_countdown_pro.sync_diagnostics import log as sync_log

log = logging.getLogger(__name__)

# Audio clock measurement: sample position() this often after play() ...
PROBE_INTERVAL_MS = 10
# ... until this many playback position updates have been seen ...
PROBE_MIN_EDGES = 6
# ... or give up after this long.
PROBE_TIMEOUT_S = 3.0
# Position jumps larger than this are seeks, not playback progress.
MAX_PROGRESS_STEP_MS = 250


def compute_audio_sync(
    audio_duration: float | None, countdown_seconds: float
) -> tuple[int, float]:
    """Compute seek position and delay for syncing audio to countdown.

    Returns (seek_position_ms, delay_seconds).
    """
    if not audio_duration or audio_duration <= 0:
        return 0, 0.0
    if audio_duration >= countdown_seconds:
        return int((audio_duration - countdown_seconds) * 1000), 0.0
    return 0, countdown_seconds - audio_duration


def estimate_play_start(samples: list[tuple[float, float]], seek_ms: float) -> Optional[tuple[float, int]]:
    """Estimate when the audio at ``seek_ms`` actually started playing.

    ``samples`` are (monotonic_s, position_ms) readings taken every few ms
    after ``play()``. The player updates its position in steps (~50 ms on the
    FFmpeg backend), so each step is a moment where the position is known
    precisely: at the midpoint between the two samples that bracket it, the
    playhead was at the new value. Each step therefore gives one estimate of
    the start time (assuming a 1x playback rate); the median of those
    estimates is returned with the number of steps used.

    Jumps backwards or larger than ``MAX_PROGRESS_STEP_MS`` (the seek being
    applied) are ignored. Returns None if no playback steps were seen.
    """
    estimates = []
    for (t0, p0), (t1, p1) in zip(samples, samples[1:]):
        step = p1 - p0
        if 0 < step <= MAX_PROGRESS_STEP_MS and p1 > seek_ms:
            t_edge = (t0 + t1) / 2
            estimates.append(t_edge - (p1 - seek_ms) / 1000.0)
    if not estimates:
        return None
    return statistics.median(estimates), len(estimates)


class AudioPlayer(QObject):
    """Manages countdown audio playback with sync to countdown timing."""

    duration_detected = pyqtSignal(float)  # seconds
    # How late the audio is versus the meeting-anchored schedule, in ms,
    # measured from the player's own clock shortly after playback starts.
    audio_lag_measured = pyqtSignal(float)

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)

        self._detected_duration: Optional[float] = None
        self._sound_file: str = ""
        self._play_on_load: bool = False
        self._pending_seek: int = 0
        self._target_mono: Optional[float] = None  # meeting start, monotonic clock
        self._preferred_device_id: str = ""
        self._active_real_device_id: Optional[str] = None  # actual device ID wired up
        self._volume: float = 1.0
        self._muted: bool = False

        # Audio clock measurement
        self._sync_duration_ms: Optional[float] = None  # duration used for countdown sync
        self._load_requested_mono: Optional[float] = None
        self._play_called_mono: Optional[float] = None
        self._probe_seek_ms: int = 0
        self._probe_samples: list[tuple[float, float]] = []
        self._probe_timer = QTimer(self)
        self._probe_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._probe_timer.setInterval(PROBE_INTERVAL_MS)
        self._probe_timer.timeout.connect(self._probe_position)

        self._player, self._audio_output = self._create_player()

        # Watch for device hotplug / default-device changes
        self._media_devices = QMediaDevices(self)
        self._media_devices.audioOutputsChanged.connect(self._on_devices_changed)

    def _create_player(self, device: object = None) -> tuple[QMediaPlayer, QAudioOutput]:
        """Create a fresh QMediaPlayer + QAudioOutput pair."""
        player = QMediaPlayer(self)
        if device is not None:
            audio_output = QAudioOutput(device, self)
        else:
            audio_output = QAudioOutput(self)
        player.setAudioOutput(audio_output)
        audio_output.setVolume(self._volume)
        audio_output.setMuted(self._muted)
        player.mediaStatusChanged.connect(self._on_media_status)
        player.playbackStateChanged.connect(self._on_playback_state)
        player.errorOccurred.connect(self._on_error)
        return player, audio_output

    # ------------------------------------------------------------------
    # Configuration
    # ------------------------------------------------------------------

    def set_sound_file(self, path: str) -> None:
        """Load a new sound file for duration detection."""
        if path == self._sound_file and self._detected_duration is not None:
            return  # Same file already loaded with known duration
        self._sound_file = path
        self._detected_duration = None
        self._play_on_load = False  # Don't auto-play on detection
        if path and Path(path).is_file():
            self._player.setSource(QUrl.fromLocalFile(path))
        else:
            self._player.setSource(QUrl())

    def set_volume(self, percent: int) -> None:
        """Set volume 0–100."""
        self._volume = max(0.0, min(1.0, percent / 100.0))
        self._audio_output.setVolume(self._volume)

    def set_muted(self, muted: bool) -> None:
        self._muted = muted
        self._audio_output.setMuted(muted)

    @property
    def is_muted(self) -> bool:
        return self._audio_output.isMuted()

    def set_output_device(self, device_id: str) -> None:
        """Set audio output device by ID. Empty string = system default.

        The preference is stored so it can be re-applied when the device
        reconnects. If the device is unavailable at playback time,
        _resolve_output_device() falls back to system default.
        """
        self._preferred_device_id = device_id
        self._apply_output_device()

    def _resolve_device(self) -> tuple[str, object | None]:
        """Resolve preferred device to an actual device.

        Returns (real_device_id, device_object).  When preferred is ""
        (system default) or the preferred device is unavailable, returns
        the current system default device.
        """
        if self._preferred_device_id:
            for dev in QMediaDevices.audioOutputs():
                if dev.id().data().decode() == self._preferred_device_id:
                    return self._preferred_device_id, dev
            log.info("Preferred audio device unavailable, falling back to system default")

        default = QMediaDevices.defaultAudioOutput()
        return default.id().data().decode(), None  # None = use QAudioOutput() default ctor

    def _apply_output_device(self) -> None:
        """Apply the preferred device if available, otherwise system default.

        Skips recreation when the resolved *real* device matches what's
        already wired up. When the device genuinely changes, rebuilds the
        entire QMediaPlayer + QAudioOutput pair — calling setAudioOutput()
        on an existing player does not reliably rewire the FFmpeg backend's
        audio pipeline.
        """
        resolved_real_id, resolved_dev = self._resolve_device()

        # Skip recreation if the real device already matches
        if self._active_real_device_id is not None and resolved_real_id == self._active_real_device_id:
            log.debug("Audio output device unchanged (%s) — skipping recreation", resolved_real_id)
            return

        log.info("Audio device changing: %s → %s",
                 self._active_real_device_id or "(none)",
                 resolved_real_id)

        # Tear down old player completely
        old_player = self._player
        old_output = self._audio_output
        old_player.stop()
        old_player.setSource(QUrl())
        old_player.setAudioOutput(None)

        # Build fresh player with the new device
        self._player, self._audio_output = self._create_player(device=resolved_dev)
        self._active_real_device_id = resolved_real_id

        if resolved_dev:
            log.info("Audio output: %s", resolved_dev.description())
        else:
            log.info("Audio output: system default (%s)", resolved_real_id)

        # Reload source on new player so duration detection carries over
        if self._sound_file and Path(self._sound_file).is_file():
            self._player.setSource(QUrl.fromLocalFile(self._sound_file))

        old_output.deleteLater()
        old_player.deleteLater()

    def _on_devices_changed(self) -> None:
        """Called when audio devices are added, removed, or the default changes."""
        resolved_real_id, _ = self._resolve_device()
        if resolved_real_id != self._active_real_device_id:
            log.info("Audio device landscape changed — re-evaluating (active=%s, resolved=%s)",
                     self._active_real_device_id, resolved_real_id)
            self._apply_output_device()

    @staticmethod
    def available_output_devices() -> list[dict[str, str]]:
        """Return list of available audio output devices."""
        devices = []
        for dev in QMediaDevices.audioOutputs():
            devices.append(
                {
                    "id": dev.id().data().decode(),
                    "name": dev.description(),
                }
            )
        return devices

    # ------------------------------------------------------------------
    # Playback
    # ------------------------------------------------------------------

    def start_countdown_playback(
        self,
        countdown_seconds: float,
        duration_override: Optional[float] = None,
        target_mono: Optional[float] = None,
    ) -> float:
        """Start audio synced to countdown. Returns delay before audio should start.

        Based on spec sync logic:
        - D > C: seek to D-C, play immediately
        - D == C: play from start
        - D < C: return delay = C-D (caller waits this long before calling play_now)

        ``target_mono`` is the meeting start on the monotonic clock. Pass it
        when known: a ``countdown_seconds`` computed earlier by the caller is
        already stale by however long the caller took to get here.
        """
        if target_mono is not None:
            countdown_seconds = target_mono - time.monotonic()
        log.debug(
            "start_countdown_playback: file=%s, countdown=%.1fs, override=%s, detected=%s, player_state=%s",
            self._sound_file, countdown_seconds, duration_override, self._detected_duration,
            self._player.playbackState(),
        )
        if not self._sound_file or not Path(self._sound_file).is_file():
            log.debug("No sound file or file missing — skipping audio")
            return 0.0

        duration = duration_override or self._detected_duration
        seek_ms, delay = compute_audio_sync(duration, countdown_seconds)
        self._target_mono = (
            target_mono if target_mono is not None else time.monotonic() + countdown_seconds
        )
        self._sync_duration_ms = duration * 1000 if duration else None
        sync_log.debug(
            "[sync] audio plan: duration=%s (override=%s detected=%s) countdown=%.3fs "
            "seek=%dms delay=%.3fs",
            f"{duration:.3f}s" if duration else "unknown", duration_override,
            self._detected_duration,
            countdown_seconds, seek_ms, delay,
        )

        if delay > 0:
            self._pending_seek = 0
            log.debug("Audio shorter than countdown — delaying %.1fs", delay)
            return delay

        self._pending_seek = seek_ms
        if seek_ms:
            log.debug("Audio longer than countdown — seeking to %dms", seek_ms)
        else:
            log.debug("Duration unknown or equal — playing from start")
        self._ensure_source_and_play()
        return 0.0

    def _ensure_source_and_play(self) -> None:
        """Set source if needed and play once media is loaded."""
        current_source = self._player.source().toLocalFile()
        log.debug(
            "_ensure_source_and_play: current_source=%s, wanted=%s, media_status=%s, playback_state=%s",
            current_source, self._sound_file, self._player.mediaStatus(), self._player.playbackState(),
        )
        # Always force a source reload to avoid QMediaPlayer quirk where
        # setPosition + play on a previously-completed source (EndOfMedia)
        # goes to BufferedMedia but produces no audio output.
        log.debug("Reloading source and deferring play until LoadedMedia")
        self._play_on_load = True
        self._load_requested_mono = time.monotonic()
        self._player.setSource(QUrl())
        self._player.setSource(QUrl.fromLocalFile(self._sound_file))

    def play_now(self) -> None:
        """Start playback from the beginning (used after a delay)."""
        log.debug("play_now called: file=%s, player_state=%s", self._sound_file, self._player.playbackState())
        if self._sound_file and Path(self._sound_file).is_file():
            self._pending_seek = 0
            self._ensure_source_and_play()

    def stop(self) -> None:
        log.debug("stop called: player_state=%s", self._player.playbackState())
        self._probe_timer.stop()
        self._player.stop()
        self._sync_duration_ms = None
        self._target_mono = None

    def cleanup(self) -> None:
        """Release all native resources. Call before application exit."""
        self._player.stop()
        self._player.setSource(QUrl())
        self._player.setAudioOutput(None)
        self._audio_output.deleteLater()
        self._player.deleteLater()

    @property
    def detected_duration(self) -> Optional[float]:
        return self._detected_duration

    @property
    def is_playing(self) -> bool:
        return self._player.playbackState() == QMediaPlayer.PlaybackState.PlayingState

    def sync_snapshot(self) -> Optional[tuple[int, float]]:
        """(position_ms, sync_duration_ms) while countdown audio plays, else None."""
        if self._sync_duration_ms is None or not self.is_playing:
            return None
        return self._player.position(), self._sync_duration_ms

    # ------------------------------------------------------------------
    # Preview (for settings)
    # ------------------------------------------------------------------

    def preview(self, path: str, duration_ms: int = 10000) -> None:
        """Play first N ms of a file for preview in settings."""
        if path and Path(path).is_file():
            self._player.setSource(QUrl.fromLocalFile(path))
            self._player.setPosition(0)
            self._player.play()
            # Stop after duration_ms via a single-shot timer
            from PyQt6.QtCore import QTimer

            QTimer.singleShot(duration_ms, self.stop)

    # ------------------------------------------------------------------
    # Signals
    # ------------------------------------------------------------------

    def _on_media_status(self, status: QMediaPlayer.MediaStatus) -> None:
        log.debug("Media status changed: %s (play_on_load=%s)", status, self._play_on_load)
        if status == QMediaPlayer.MediaStatus.LoadedMedia:
            dur_ms = self._player.duration()
            if dur_ms > 0:
                self._detected_duration = dur_ms / 1000.0
                self.duration_detected.emit(self._detected_duration)
                log.info("Audio duration detected: %.1fs", self._detected_duration)

            # Deferred play after source load
            if self._play_on_load:
                self._play_on_load = False
                seek = self._seek_for_now()
                if seek:
                    self._player.setPosition(seek)
                self._start_probe(seek)
                self._player.play()
                log.info("Deferred playback started at position %dms", seek)
            else:
                log.debug("LoadedMedia but play_on_load is False — not auto-playing")
        elif status == QMediaPlayer.MediaStatus.EndOfMedia:
            log.debug("Audio playback reached end of media")

    def _seek_for_now(self) -> int:
        """Seek position that puts the audio on the meeting-anchored schedule now.

        The planned seek was computed when playback was requested; loading
        the file takes 0.2 s on an idle machine and over a second under load.
        Recomputing it at load time keeps the audio ending at meeting start
        instead of starting (and ending) late by the load time. Playback that
        was planned from the start of the file (audio shorter than or equal
        to the countdown) keeps starting from 0 so the intro is not cut.
        """
        planned = self._pending_seek
        if not planned or self._target_mono is None or not self._sync_duration_ms:
            return planned
        remaining_ms = (self._target_mono - time.monotonic()) * 1000
        seek = int(max(0.0, min(self._sync_duration_ms - 1, self._sync_duration_ms - remaining_ms)))
        sync_log.debug("[sync] seek recomputed at load: planned=%dms now=%dms", planned, seek)
        return seek

    def _on_playback_state(self, state: QMediaPlayer.PlaybackState) -> None:
        if state == QMediaPlayer.PlaybackState.PlayingState and self._play_called_mono is not None:
            sync_log.debug(
                "[sync] PlayingState %.1fms after play() on %s",
                (time.monotonic() - self._play_called_mono) * 1000,
                self._audio_output.device().description(),
            )

    # ------------------------------------------------------------------
    # Audio clock measurement
    # ------------------------------------------------------------------

    def _start_probe(self, seek_ms: int) -> None:
        """Sample position() after play() to find when the audio really started.

        PlayingState is reported synchronously from play(), before any audio
        is produced, so it cannot tell when playback really begins. The
        player's position can.
        """
        now = time.monotonic()
        self._play_called_mono = now
        self._probe_seek_ms = seek_ms
        self._probe_samples = [(now, float(self._player.position()))]
        if self._load_requested_mono is not None:
            sync_log.debug(
                "[sync] play() called: seek=%dms load_time=%.0fms",
                seek_ms, (now - self._load_requested_mono) * 1000,
            )
        if self._target_mono is not None and self._sync_duration_ms:
            self._probe_timer.start()

    def _probe_position(self) -> None:
        now = time.monotonic()
        self._probe_samples.append((now, float(self._player.position())))
        estimate = estimate_play_start(self._probe_samples, self._probe_seek_ms)
        if estimate is not None and estimate[1] >= PROBE_MIN_EDGES:
            self._finish_probe(estimate)
        elif self._play_called_mono is not None and now - self._play_called_mono >= PROBE_TIMEOUT_S:
            self._finish_probe(estimate)

    def _finish_probe(self, estimate: Optional[tuple[float, int]]) -> None:
        self._probe_timer.stop()
        if estimate is None or self._target_mono is None or not self._sync_duration_ms:
            sync_log.warning(
                "[sync] audio clock: position never advanced after play() — "
                "visual ticks stay on the meeting clock"
            )
            return
        started_at, edges = estimate
        # When the seek position should have been playing for the audio to end
        # exactly at meeting start:
        scheduled_at = self._target_mono - (self._sync_duration_ms - self._probe_seek_ms) / 1000.0
        lag_ms = (started_at - scheduled_at) * 1000
        log.info(
            "Audio clock: playback started %.0fms after play(), %.0fms behind schedule (%d samples)",
            (started_at - self._play_called_mono) * 1000, lag_ms, edges,
        )
        self.audio_lag_measured.emit(lag_ms)

    def _on_error(self, error: QMediaPlayer.Error, message: str) -> None:
        log.warning("Audio player error: %s — %s", error, message)
