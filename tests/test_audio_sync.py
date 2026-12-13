"""Tests for compute_audio_sync and audio lag measurement."""

from __future__ import annotations

import time
from unittest.mock import MagicMock, patch

import pytest

from meetings_countdown_pro.audio_player import AudioPlayer, compute_audio_sync, estimate_play_start


class TestComputeAudioSync:
    def test_audio_longer_than_countdown(self):
        seek_ms, delay = compute_audio_sync(90.0, 60.0)
        assert seek_ms == 30000
        assert delay == 0.0

    def test_audio_equal_to_countdown(self):
        seek_ms, delay = compute_audio_sync(60.0, 60.0)
        assert seek_ms == 0
        assert delay == 0.0

    def test_audio_shorter_than_countdown(self):
        seek_ms, delay = compute_audio_sync(45.0, 60.0)
        assert seek_ms == 0
        assert delay == 15.0

    def test_duration_zero(self):
        seek_ms, delay = compute_audio_sync(0.0, 60.0)
        assert seek_ms == 0
        assert delay == 0.0

    def test_duration_none(self):
        seek_ms, delay = compute_audio_sync(None, 60.0)
        assert seek_ms == 0
        assert delay == 0.0

    def test_duration_negative(self):
        seek_ms, delay = compute_audio_sync(-5.0, 60.0)
        assert seek_ms == 0
        assert delay == 0.0

    def test_late_start_reduced_countdown(self):
        """90s audio, only 30s remaining — seek deep into audio."""
        seek_ms, delay = compute_audio_sync(90.0, 30.0)
        assert seek_ms == 60000
        assert delay == 0.0

    def test_very_short_countdown(self):
        """Audio 60s, countdown 5s — seek to 55s."""
        seek_ms, delay = compute_audio_sync(60.0, 5.0)
        assert seek_ms == 55000
        assert delay == 0.0


def _staircase(play_at, start_after_s, seek_ms, duration_s=0.5, step_ms=52, sample_ms=10):
    """position() readings like the FFmpeg backend's: frozen at the seek, then ~52ms steps."""
    samples = []
    t = play_at
    while t < play_at + start_after_s + duration_s:
        elapsed_ms = (t - play_at - start_after_s) * 1000
        pos = seek_ms if elapsed_ms < 0 else seek_ms + (elapsed_ms // step_ms) * step_ms
        samples.append((t, float(pos)))
        t += sample_ms / 1000
    return samples


class TestEstimatePlayStart:
    def test_finds_start_within_sampling_resolution(self):
        samples = _staircase(100.0, start_after_s=0.120, seek_ms=30_000)
        started, edges = estimate_play_start(samples, 30_000)
        assert started == pytest.approx(100.120, abs=0.012)
        assert edges >= 6

    def test_ignores_seek_jump(self):
        """position() may still read 0 until the async seek lands."""
        samples = [(100.0, 0.0), (100.01, 0.0)] + _staircase(100.02, 0.1, 30_000)
        started, _ = estimate_play_start(samples, 30_000)
        assert started == pytest.approx(100.12, abs=0.012)

    def test_none_when_frozen(self):
        samples = [(100.0 + i * 0.01, 5_000.0) for i in range(30)]
        assert estimate_play_start(samples, 5_000) is None


class TestAudioLagMeasurement:
    def _player(self, *, target_in=30.0, duration_ms=90_000.0, seek_ms=60_000):
        player = AudioPlayer()
        now = time.monotonic()
        player._target_mono = now + target_in
        player._sync_duration_ms = duration_ms
        player._probe_seek_ms = seek_ms
        player._play_called_mono = now
        return player, now

    def test_on_schedule_reports_zero_lag(self, qtbot):
        player, now = self._player()
        # Seek 60s of a 90s file is due exactly 30s before the target, i.e. now
        with qtbot.waitSignal(player.audio_lag_measured, timeout=1000) as sig:
            player._finish_probe((now, 8))
        assert sig.args[0] == pytest.approx(0, abs=1)

    def test_late_start_reports_lag(self, qtbot):
        player, now = self._player()
        with qtbot.waitSignal(player.audio_lag_measured, timeout=1000) as sig:
            player._finish_probe((now + 0.143, 8))
        assert sig.args[0] == pytest.approx(143, abs=1)

    def test_delayed_playback_from_start(self, qtbot):
        """Audio shorter than countdown: position 0 is due at target - duration."""
        player, now = self._player(target_in=45.0, duration_ms=45_000.0, seek_ms=0)
        with qtbot.waitSignal(player.audio_lag_measured, timeout=1000) as sig:
            player._finish_probe((now + 0.2, 8))
        assert sig.args[0] == pytest.approx(200, abs=1)

    def test_no_signal_when_position_never_moves(self, qtbot):
        player, _ = self._player()
        callback = MagicMock()
        player.audio_lag_measured.connect(callback)
        player._finish_probe(None)
        callback.assert_not_called()

    def test_probe_finishes_after_enough_steps(self, qtbot, monkeypatch):
        player, now = self._player()
        samples = _staircase(now, 0.1, 60_000, duration_s=0.4)
        player._probe_samples = samples[:-1]
        player._probe_timer.start()
        monkeypatch.setattr(player._player, "position", lambda: int(samples[-1][1]))
        with qtbot.waitSignal(player.audio_lag_measured, timeout=1000):
            player._probe_position()
        assert not player._probe_timer.isActive()


class TestSeekAtLoad:
    def test_target_recorded(self, qtbot, tmp_path, monkeypatch):
        fake_file = tmp_path / "audio.mp3"
        fake_file.write_bytes(b"\x00")
        player = AudioPlayer()
        player._sound_file = str(fake_file)
        player._detected_duration = 90.0
        monkeypatch.setattr(player, "_ensure_source_and_play", lambda: None)
        before = time.monotonic()
        player.start_countdown_playback(60.0)
        assert player._target_mono == pytest.approx(before + 60.0, abs=0.05)
        assert player._pending_seek == 30_000

    def test_explicit_target_used_as_is(self, qtbot, tmp_path, monkeypatch):
        """A caller-supplied meeting start is not re-derived from a stale duration."""
        fake_file = tmp_path / "audio.mp3"
        fake_file.write_bytes(b"\x00")
        player = AudioPlayer()
        player._sound_file = str(fake_file)
        player._detected_duration = 90.0
        monkeypatch.setattr(player, "_ensure_source_and_play", lambda: None)
        target = time.monotonic() + 59.5
        # countdown_seconds is deliberately stale (computed 300ms "earlier")
        player.start_countdown_playback(59.8, target_mono=target)
        assert player._target_mono == target
        assert player._pending_seek == pytest.approx(30_500, abs=20)

    def test_seek_recomputed_for_load_time(self, qtbot):
        """Loading took 400ms: start 400ms further in so the audio still ends on time."""
        player = AudioPlayer()
        player._sync_duration_ms = 90_000.0
        player._pending_seek = 30_000
        player._target_mono = time.monotonic() + 59.6
        assert player._seek_for_now() == pytest.approx(30_400, abs=20)

    def test_play_from_start_not_recomputed(self, qtbot):
        """Audio planned from 0 (shorter than countdown) keeps its intro."""
        player = AudioPlayer()
        player._sync_duration_ms = 45_000.0
        player._pending_seek = 0
        player._target_mono = time.monotonic() + 44.8
        assert player._seek_for_now() == 0

    def test_no_sound_file_skips_target(self, qtbot):
        player = AudioPlayer()
        player._sound_file = ""
        player.start_countdown_playback(60.0)
        assert player._target_mono is None
