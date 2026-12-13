"""Tests for tick/audio sync diagnostics (observation-only logging)."""

from __future__ import annotations

import logging
import time

import pytest

from meetings_countdown_pro import sync_diagnostics as sd
from meetings_countdown_pro.audio_player import AudioPlayer
from meetings_countdown_pro.sync_diagnostics import (
    StallWatchdog,
    audio_schedule_error_ms,
    beat_lag_ms,
    classify_step,
    fold_ms,
)

from test_countdown_window import _make_window, _meeting

SYNC_LOGGER = "meetings_countdown_pro.sync"


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

class TestFold:
    @pytest.mark.parametrize("value,expected", [
        (0, 0), (200, 200), (500, 500), (501, -499), (999, -1), (1200, 200), (-200, -200),
    ])
    def test_fold(self, value, expected):
        assert fold_ms(value) == pytest.approx(expected)


class TestAudioMetrics:
    def test_on_schedule(self):
        # 90s file, 30s to go: position should be 60s
        assert audio_schedule_error_ms(90_000, 60_000, 30.0) == pytest.approx(0)

    def test_audio_behind(self):
        assert audio_schedule_error_ms(90_000, 59_750, 30.0) == pytest.approx(250)

    def test_audio_ahead(self):
        assert audio_schedule_error_ms(90_000, 60_100, 30.0) == pytest.approx(-100)

    def test_beat_lag_on_beat(self):
        assert beat_lag_ms(90_000, 60_000) == pytest.approx(0)

    def test_beat_lag_audio_late(self):
        # Audio has 30.2s left: its beat comes 200ms after the tick
        assert beat_lag_ms(90_000, 59_800) == pytest.approx(200)

    def test_beat_lag_audio_early(self):
        assert beat_lag_ms(90_000, 60_150) == pytest.approx(-150)


class TestClassifyStep:
    def test_first_tick(self):
        assert classify_step(None, 59) == "ok"

    def test_normal(self):
        assert classify_step(60, 59) == "ok"

    def test_repeat(self):
        assert classify_step(59, 59) == "repeat"

    def test_skip(self):
        assert classify_step(59, 57) == "skip"

    def test_jump_up(self):
        assert classify_step(57, 59) == "jump"


# ---------------------------------------------------------------------------
# Stall watchdog
# ---------------------------------------------------------------------------

class TestStallWatchdog:
    def test_detects_gap(self, qtbot, caplog):
        now = [0.0]
        dog = StallWatchdog(interval_ms=50, threshold_ms=150, clock=lambda: now[0])
        dog._last = 0.0
        caplog.set_level(logging.WARNING, logger=SYNC_LOGGER)
        now[0] = 0.05
        dog.beat()
        now[0] = 0.45  # 400ms gap
        dog.beat()
        assert dog.stall_count == 1
        assert dog.max_gap_ms == pytest.approx(400)
        assert "main thread stall: 400ms" in caplog.text

    def test_normal_heartbeat_not_a_stall(self, qtbot):
        now = [0.0]
        dog = StallWatchdog(interval_ms=50, threshold_ms=150, clock=lambda: now[0])
        dog._last = 0.0
        for i in range(1, 10):
            now[0] = i * 0.06
            dog.beat()
        assert dog.stall_count == 0


# ---------------------------------------------------------------------------
# Sync log file
# ---------------------------------------------------------------------------

@pytest.fixture
def restore_sync_logger():
    logger = logging.getLogger(SYNC_LOGGER)
    handlers, level = list(logger.handlers), logger.level
    yield
    for h in logger.handlers:
        if h not in handlers:
            h.close()
    logger.handlers = handlers
    logger.setLevel(level)


class TestSyncLogFile:
    def test_writes_debug_records_to_file(self, tmp_path, restore_sync_logger):
        path = sd.setup_sync_log(tmp_path)
        assert path == tmp_path / "sync.log"
        sd.log.debug("[sync] hello file")
        for h in sd.log.handlers:
            h.flush()
        assert "[sync] hello file" in path.read_text()


# ---------------------------------------------------------------------------
# Countdown window instrumentation
# ---------------------------------------------------------------------------

def _pin(win, remaining, shown):
    win._target_mono = time.monotonic() + remaining
    win._seconds_remaining = shown


class TestWindowTickDiagnostics:
    def test_start_logged_with_debug(self, qtbot, caplog):
        caplog.set_level(logging.DEBUG, logger=SYNC_LOGGER)
        win, _ = _make_window(qtbot, [_meeting()])
        assert "[sync] countdown start" in caplog.text
        assert win._watchdog._timer.isActive()

    def test_quiet_without_debug(self, qtbot, caplog):
        caplog.set_level(logging.INFO, logger=SYNC_LOGGER)
        win, _ = _make_window(qtbot, [_meeting()])
        _pin(win, 20.0, 21)
        win._tick()
        assert "[sync]" not in caplog.text
        assert not win._watchdog._timer.isActive()

    def test_catch_up_is_warned(self, qtbot, caplog):
        caplog.set_level(logging.WARNING, logger=SYNC_LOGGER)
        win, _ = _make_window(qtbot, [_meeting()])
        _pin(win, 17.5, 21)
        win._tick()
        assert "tick 21 -> 18: caught up" in caplog.text

    def test_tick_lateness_measured(self, qtbot, caplog):
        caplog.set_level(logging.DEBUG, logger=SYNC_LOGGER)
        win, _ = _make_window(qtbot, [_meeting()])
        _pin(win, 20.0, 21)
        win._next_tick_due = time.monotonic() - 0.250
        win._tick()
        assert win._sync_max_late_ms >= 250

    def test_beat_err_accounts_for_offset(self, qtbot, caplog):
        caplog.set_level(logging.DEBUG, logger=SYNC_LOGGER)
        win, audio = _make_window(qtbot, [_meeting()], clock_offset=150)
        _pin(win, 20.0, 21)
        # The tick lands 150ms after its beat (audio 150ms past it) → beat_err 0
        audio.snapshot = (int(90_000 - (win._target_mono - time.monotonic()) * 1000) + 150, 90_000.0)
        win._tick()
        assert len(win._sync_beat_errs) == 1
        assert win._sync_beat_errs[0] == pytest.approx(0, abs=15)

    def test_no_audio_fields_when_silent(self, qtbot, caplog):
        caplog.set_level(logging.DEBUG, logger=SYNC_LOGGER)
        win, _ = _make_window(qtbot, [_meeting()])
        _pin(win, 20.0, 21)
        win._tick()
        assert "audio_err" not in caplog.text

    def test_summary_logged_once(self, qtbot, caplog):
        caplog.set_level(logging.DEBUG, logger=SYNC_LOGGER)
        win, _ = _make_window(qtbot, [_meeting()])
        win._enter_action_phase()
        win._enter_live_phase()
        win.close()
        assert caplog.text.count("[sync] summary") == 1
        assert "[sync] summary (live)" in caplog.text


# ---------------------------------------------------------------------------
# Audio player instrumentation
# ---------------------------------------------------------------------------

class TestAudioPlayerSnapshot:
    def test_snapshot_none_when_not_playing(self, qtbot):
        player = AudioPlayer()
        player._sync_duration_ms = 90_000.0
        assert player.sync_snapshot() is None

    def test_sync_duration_recorded(self, qtbot, tmp_path, monkeypatch):
        fake_file = tmp_path / "audio.mp3"
        fake_file.write_bytes(b"\x00")
        player = AudioPlayer()
        player._sound_file = str(fake_file)
        player._detected_duration = 90.0
        monkeypatch.setattr(player, "_ensure_source_and_play", lambda: None)
        player.start_countdown_playback(60.0)
        assert player._sync_duration_ms == pytest.approx(90_000)

    def test_stop_clears_sync_state(self, qtbot):
        player = AudioPlayer()
        player._sync_duration_ms = 90_000.0
        player._target_mono = 123.0
        player._probe_timer.start()
        player.stop()
        assert player._sync_duration_ms is None
        assert player._target_mono is None
        assert not player._probe_timer.isActive()
