"""Tests for the Rex options on the Settings window's AI Integration tab."""

from __future__ import annotations

import pytest
from PyQt6.QtCore import QObject, pyqtSignal

from meetings_countdown_pro import settings_window
from meetings_countdown_pro.settings import Settings
from meetings_countdown_pro.settings_window import SettingsWindow


class StubAudioPlayer(QObject):
    duration_detected = pyqtSignal(float)

    def stop(self):
        pass

    def set_sound_file(self, path):
        pass

    def preview(self, path):
        pass


@pytest.fixture
def make_window(qtbot, config_dir, monkeypatch):
    # Keep each window (and its stub player) referenced until pytest-qt
    # closes it at teardown.
    keep = []

    def make(settings: Settings, rex_found: bool = True):
        monkeypatch.setattr(
            settings_window, "find_rex_cli",
            lambda override="": "/x/rex" if rex_found else None,
        )
        audio = StubAudioPlayer()
        window = SettingsWindow(settings, audio, calendars={})
        qtbot.addWidget(window)
        keep.append((window, audio))
        return window

    return make


def _select_terminal(window: SettingsWindow, value: str) -> None:
    combo = window._agent_terminal
    combo.setCurrentIndex(combo.findData(value))


class TestRexOptions:
    def test_rex_in_terminal_list(self, make_window):
        window = make_window(Settings())
        assert window._agent_terminal.findData("rex") >= 0

    def test_group_hidden_for_other_terminals(self, make_window):
        window = make_window(Settings(agent_terminal="iterm2"))
        assert window._rex_group.isHidden()

    def test_group_follows_selection(self, make_window):
        window = make_window(Settings())
        _select_terminal(window, "rex")
        assert not window._rex_group.isHidden()
        _select_terminal(window, "ghostty")
        assert window._rex_group.isHidden()

    def test_loads_values(self, make_window):
        window = make_window(Settings(
            agent_terminal="rex", agent_rex_session="Prep",
            agent_rex_focus=False, agent_rex_close_old_tabs=True,
        ))
        assert not window._rex_group.isHidden()
        assert window._rex_session.text() == "Prep"
        assert window._rex_focus.isChecked() is False
        assert window._rex_close_old.isChecked() is True

    def test_not_found_message(self, make_window):
        window = make_window(Settings(agent_terminal="rex"), rex_found=False)
        assert "not found" in window._rex_status.text()

    def test_found_message(self, make_window):
        window = make_window(Settings(agent_terminal="rex"), rex_found=True)
        assert "not found" not in window._rex_status.text()

    def test_save(self, make_window):
        s = Settings()
        window = make_window(s)
        _select_terminal(window, "rex")
        window._rex_session.setText("  Prep  ")
        window._rex_focus.setChecked(False)
        window._rex_close_old.setChecked(True)
        window._save()
        assert s.agent_terminal == "rex"
        assert s.agent_rex_session == "Prep"
        assert s.agent_rex_focus is False
        assert s.agent_rex_close_old_tabs is True

    def test_blank_session_saves_default(self, make_window):
        s = Settings(agent_terminal="rex")
        window = make_window(s)
        window._rex_session.setText("")
        window._save()
        assert s.agent_rex_session == "meeting-prep"

    def test_window_grows_when_rex_selected(self, make_window, qtbot):
        window = make_window(Settings(agent_terminal="terminal"))
        window.show()
        qtbot.waitExposed(window)
        before = window.height()
        _select_terminal(window, "rex")
        assert window.height() > before
