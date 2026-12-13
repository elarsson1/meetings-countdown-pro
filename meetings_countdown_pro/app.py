"""Main application — menu bar presence, calendar polling, countdown scheduling."""

from __future__ import annotations

import logging
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import objc
from PyQt6.QtCore import QByteArray, QTimer, Qt
from PyQt6.QtGui import QAction, QActionGroup, QColor, QIcon, QImage, QPainter, QPen, QPixmap
from PyQt6.QtSvg import QSvgRenderer
from PyQt6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from meetings_countdown_pro.about_window import AboutWindow
from meetings_countdown_pro.agent_launcher import launch_agent
from meetings_countdown_pro.audio_player import AudioPlayer
from meetings_countdown_pro.calendar_service import CalendarService
from meetings_countdown_pro.countdown_window import CountdownWindow
from meetings_countdown_pro.favicon_cache import FaviconCache
from meetings_countdown_pro.meeting import Attendee, Meeting
from meetings_countdown_pro.notification_state import NotificationState
from meetings_countdown_pro.settings import CONFIG_DIR, Settings
from meetings_countdown_pro.settings_window import SettingsWindow
from meetings_countdown_pro.sync_diagnostics import log as sync_log
from meetings_countdown_pro.sync_diagnostics import setup_sync_log

log = logging.getLogger(__name__)

ASSETS = Path(__file__).parent / "assets"
POLL_INTERVAL_MS = 30_000  # 30 seconds
MIN_COUNTDOWN_SECONDS = 5  # Skip countdown if less than this


def _no_op_began_tracking(self, notification) -> None:
    pass


def _no_op_clicked(self) -> None:
    pass


def patch_qt_status_item_delegate() -> bool:
    """Work around a Qt crash when the menu bar menu opens on macOS 27.

    Qt's QStatusItemDelegate reads ``NSApp.currentEvent.clickCount`` when the
    status item menu begins tracking (and on click) without checking that the
    current event is a mouse event. macOS 27 opens status item menus via a
    scene action where the current event may be a non-mouse event (e.g. after
    closing the About dialog), so AppKit raises an assertion and the app
    aborts. Both methods only exist to emit QSystemTrayIcon.activated, which
    this app does not use, so we replace them with no-ops.

    Fixed upstream in qtbase 65020b4; remove once a PyQt6-Qt6 release ships it.
    Returns True if the patch was applied.
    """
    try:
        cls = objc.lookUpClass("QStatusItemDelegate")
    except objc.nosuchclass_error:
        log.debug("QStatusItemDelegate not loaded; skipping tray patch")
        return False
    objc.classAddMethods(cls, [
        objc.selector(
            _no_op_began_tracking,
            selector=b"statusItemMenuBeganTracking:",
            signature=b"v@:@",
        ),
        objc.selector(_no_op_clicked, selector=b"statusItemClicked", signature=b"v@:"),
    ])
    log.debug("Patched QStatusItemDelegate to avoid NSEvent clickCount crash")
    return True


class App:
    """Core application controller."""

    def __init__(self, qapp: QApplication) -> None:
        self._qapp = qapp
        self._settings = Settings.load()
        self._settings.validate()

        self._calendar = CalendarService()
        self._notified = NotificationState()
        self._notified.prune()

        self._audio = AudioPlayer()
        self._favicons = FaviconCache()

        self._countdown_window: Optional[CountdownWindow] = None
        self._settings_window: Optional[SettingsWindow] = None
        self._about_window: Optional[AboutWindow] = None
        self._next_meeting: Optional[Meeting] = None
        self._trigger_timer: Optional[QTimer] = None
        self._trigger_due: Optional[datetime] = None  # sync diagnostics

        # Apply initial audio settings
        self._apply_audio_settings()

        self._setup_tray()
        self._setup_polling()

        # Clean up audio on quit to prevent segfault
        self._qapp.aboutToQuit.connect(self._cleanup)

        # Request calendar access
        self._calendar.request_access(self._on_calendar_access)

    # ------------------------------------------------------------------
    # System tray / menu bar
    # ------------------------------------------------------------------

    def _setup_tray(self) -> None:
        self._tray = QSystemTrayIcon(QIcon(), self._qapp)
        self._update_tray_icon()

        self._menu = QMenu()

        # Next meeting header
        self._next_meeting_action = QAction("No more meetings today", self._menu)
        self._next_meeting_action.setEnabled(False)
        self._menu.addAction(self._next_meeting_action)
        self._menu.addSeparator()

        # Mode radio group
        self._mode_group = QActionGroup(self._menu)
        self._mode_group.setExclusive(True)

        mode_labels = [
            ("countdown_music", "Countdown + Music"),
            ("silent", "Countdown (Silent)"),
            ("off", "Off"),
        ]
        self._mode_actions: dict[str, QAction] = {}
        for key, label in mode_labels:
            action = QAction(label, self._menu)
            action.setCheckable(True)
            action.setChecked(key == self._settings.mode)
            action.triggered.connect(lambda checked, k=key: self._set_mode(k))
            self._mode_group.addAction(action)
            self._menu.addAction(action)
            self._mode_actions[key] = action

        self._menu.addSeparator()

        # AI Agent toggle
        self._agent_action = QAction("Enable AI Integration", self._menu)
        self._agent_action.setCheckable(True)
        self._agent_action.setChecked(self._settings.agent_enabled)
        self._agent_action.triggered.connect(self._toggle_agent)
        self._menu.addAction(self._agent_action)

        self._menu.addSeparator()

        # Settings
        settings_action = QAction("Settings...", self._menu)
        settings_action.triggered.connect(self._open_settings)
        self._menu.addAction(settings_action)

        # About
        about_action = QAction("About Meetings Countdown Pro", self._menu)
        about_action.triggered.connect(self._open_about)
        self._menu.addAction(about_action)

        self._menu.addSeparator()

        # Quit
        quit_action = QAction("Quit Meetings Countdown Pro", self._menu)
        quit_action.triggered.connect(self._qapp.quit)
        self._menu.addAction(quit_action)

        self._tray.setContextMenu(self._menu)
        self._tray.show()
        patch_qt_status_item_delegate()

    def _set_mode(self, mode: str) -> None:
        self._settings.mode = mode
        self._mode_actions[mode].setChecked(True)
        self._settings.save()
        self._update_tray_icon()

    def _toggle_agent(self, checked: bool) -> None:
        self._settings.agent_enabled = checked
        self._settings.save()

    # ------------------------------------------------------------------
    # Tray icon rendering
    # ------------------------------------------------------------------

    _CLOCK_SVG = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="18" height="18" viewBox="0 0 18 18">'
        '<circle cx="9" cy="9" r="7.5" fill="none" stroke="{color}" stroke-width="1.5" opacity="{opacity}"/>'
        '<line x1="9" y1="9" x2="9" y2="4.5" stroke="{color}" stroke-width="1.5" stroke-linecap="round" opacity="{opacity}"/>'
        '<line x1="9" y1="9" x2="12.5" y2="9" stroke="{color}" stroke-width="1.5" stroke-linecap="round" opacity="{opacity}"/>'
        '<line x1="9" y1="1" x2="9" y2="2" stroke="{color}" stroke-width="1.2" stroke-linecap="round" opacity="{opacity}"/>'
        '{extras}'
        '</svg>'
    )

    _STRIKE_LINE = (
        '<line x1="3" y1="15" x2="15" y2="3" stroke="{color}" stroke-width="1.5" stroke-linecap="round"/>'
    )

    def _update_tray_icon(self) -> None:
        """Render and set the menu bar icon based on mode and working hours."""
        mode = self._settings.mode
        color = "#ffffff"
        extras = ""

        if mode == "off":
            opacity = "0.7"
            extras = self._STRIKE_LINE.format(color=color)
        elif mode == "silent":
            opacity = "0.7"
        else:
            opacity = "1"

        # Working hours badge dot
        if not self._is_within_working_hours():
            extras += (
                '<circle cx="14.5" cy="14.5" r="2.5" fill="#f59e0b" stroke="#000000" stroke-width="0.5"/>'
            )

        svg = self._CLOCK_SVG.format(color=color, opacity=opacity, extras=extras)

        renderer = QSvgRenderer(QByteArray(svg.encode()))
        pm = QPixmap(36, 36)  # 2x for retina
        pm.fill(QColor(0, 0, 0, 0))
        painter = QPainter(pm)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        renderer.render(painter)
        painter.end()

        self._tray.setIcon(QIcon(pm))

    def _update_next_meeting_display(self) -> None:
        if not self._calendar.is_authorized:
            self._next_meeting_action.setText(
                "\u26a0 Calendar access required"
            )
            return

        if not self._next_meeting:
            self._next_meeting_action.setText("No more meetings today")
            return

        m = self._next_meeting
        time_str = m.start.astimezone().strftime("%-I:%M %p")
        now = datetime.now(timezone.utc)
        delta = m.start - now
        minutes = int(delta.total_seconds() / 60)

        if minutes < 1:
            relative = "(now)"
        elif minutes < 60:
            relative = f"(in {minutes} min)"
        else:
            hours = minutes // 60
            mins = minutes % 60
            relative = f"(in {hours} hr{' ' + str(mins) + ' min' if mins else ''})"

        # Truncate title if needed
        title = m.title
        max_len = 28
        if len(title) > max_len:
            title = title[: max_len - 1] + "\u2026"

        self._next_meeting_action.setText(f"Next: {time_str} \u2014 {title} {relative}")

    # ------------------------------------------------------------------
    # Calendar polling & scheduling
    # ------------------------------------------------------------------

    def _setup_polling(self) -> None:
        self._poll_timer = QTimer()
        self._poll_timer.setInterval(POLL_INTERVAL_MS)
        self._poll_timer.timeout.connect(self._poll)
        self._poll_timer.start()

    def _on_calendar_access(self, granted: bool) -> None:
        if granted:
            log.info("Calendar access granted")
            # EventKit callback may arrive on a non-main thread.
            # Marshal to the main Qt thread to avoid creating UI
            # objects (NSWindow) from a background thread.
            QTimer.singleShot(0, self._poll)
        else:
            log.warning("Calendar access denied")
            QTimer.singleShot(0, self._update_next_meeting_display)

    def _poll(self) -> None:
        """Poll for upcoming meetings and schedule the next countdown."""
        self._update_tray_icon()
        log.debug("Polling for upcoming meetings (mode=%s)", self._settings.mode)

        poll_started = time.monotonic()
        meetings = self._calendar.fetch_upcoming(self._settings)
        poll_ms = (time.monotonic() - poll_started) * 1000
        sync_log.debug(
            "[sync] calendar poll: %.0fms on main thread%s",
            poll_ms, " (during countdown)" if self._countdown_window is not None else "",
        )
        log.info("Poll: %d meeting(s) found today", len(meetings))
        for m in meetings:
            log.debug("  %s at %s (%d attendees)", m.title, m.start.astimezone().strftime("%H:%M"), len(m.attendees))
        if not meetings:
            self._next_meeting = None
            self._update_next_meeting_display()
            return

        # Find the next non-notified meeting
        now = datetime.now(timezone.utc)
        eligible: list[Meeting] = []
        for m in meetings:
            if self._notified.is_notified(m.notification_key):
                log.debug("  Skipping (already notified): %s", m.title)
                continue
            if m.start <= now + timedelta(seconds=MIN_COUNTDOWN_SECONDS):
                # Meeting already started or too close — mark as notified, skip
                log.debug("  Skipping (already started): %s", m.title)
                self._notified.mark_notified(m.notification_key)
                continue
            eligible.append(m)

        if not eligible:
            log.debug("No eligible meetings remaining")
            self._next_meeting = None
            self._update_next_meeting_display()
            return

        # Group simultaneous meetings (same start time)
        primary = eligible[0]
        simultaneous = [m for m in eligible if m.start == primary.start]
        self._next_meeting = primary
        self._update_next_meeting_display()
        log.info("Next meeting: %s at %s", primary.title, primary.start.astimezone().strftime("%H:%M"))

        if self._settings.mode == "off":
            return

        if not self._is_within_working_hours(primary.start):
            log.info("Outside working hours — skipping countdown")
            return

        # Calculate trigger time
        trigger_time = primary.start - timedelta(seconds=self._settings.countdown_duration)
        delay_ms = int((trigger_time - now).total_seconds() * 1000)

        if delay_ms <= 0:
            # Late start — trigger immediately with reduced countdown
            log.info("Triggering countdown immediately (late start)")
            self._trigger_due = None
            self._trigger_countdown(simultaneous)
        else:
            # Schedule trigger
            log.info("Countdown scheduled in %.0fs", delay_ms / 1000)
            if self._trigger_timer:
                self._trigger_timer.stop()
            self._trigger_timer = QTimer()
            self._trigger_timer.setSingleShot(True)
            self._trigger_timer.timeout.connect(lambda ms=simultaneous: self._trigger_countdown(ms))
            self._trigger_timer.start(delay_ms)
            self._trigger_due = trigger_time

    def _is_within_working_hours(self, when: datetime | None = None) -> bool:
        """Return True if the given time (default: now) is within working hours.

        When working_hours_enabled is False, always returns True.
        """
        s = self._settings
        if not s.working_hours_enabled:
            return True
        if when is None:
            when = datetime.now().astimezone()
        local = when.astimezone()
        if local.weekday() not in s.working_hours_days:
            return False
        h_start, m_start = map(int, s.working_hours_start.split(":"))
        h_end, m_end = map(int, s.working_hours_end.split(":"))
        start_minutes = h_start * 60 + m_start
        end_minutes = h_end * 60 + m_end
        local_minutes = local.hour * 60 + local.minute
        return start_minutes <= local_minutes < end_minutes

    def _trigger_countdown(self, meetings: list[Meeting]) -> None:
        """Open the countdown window for the given meeting(s)."""
        if self._countdown_window:
            return  # A countdown is already in progress — skip

        trigger_started = time.monotonic()
        if self._trigger_due is not None:
            sync_log.debug(
                "[sync] trigger fired: late=%+.0fms vs scheduled trigger time",
                (datetime.now(timezone.utc) - self._trigger_due).total_seconds() * 1000,
            )
        else:
            sync_log.debug("[sync] trigger fired immediately (late start)")
        self._trigger_due = None

        # Mark all as notified
        for m in meetings:
            self._notified.mark_notified(m.notification_key)

        # Check back-to-back status
        if self._calendar.is_meeting_in_progress(self._settings):
            b2b = self._settings.back_to_back
            if b2b == "skip":
                log.info("Skipping countdown (back-to-back: skip)")
                return
            elif b2b == "silent":
                # Temporarily override to silent for this countdown
                effective_mode = "silent"
            else:
                effective_mode = self._settings.mode
        else:
            effective_mode = self._settings.mode

        if effective_mode == "off":
            return

        # Create effective settings for this countdown
        countdown_settings = Settings(**{
            f.name: getattr(self._settings, f.name)
            for f in self._settings.__dataclass_fields__.values()
        })
        countdown_settings.mode = effective_mode

        # Audio setup
        if countdown_settings.mode == "countdown_music" and countdown_settings.sound_file:
            self._audio.set_sound_file(countdown_settings.sound_file)
            self._audio.set_volume(countdown_settings.volume)
            self._audio.set_output_device(countdown_settings.audio_output_device)
        self._audio.set_muted(False)

        self._countdown_window = CountdownWindow(
            meetings=meetings,
            settings=countdown_settings,
            audio_player=self._audio,
            favicon_cache=self._favicons,
        )
        self._countdown_window.closed.connect(self._on_countdown_closed)
        self._countdown_window.show()
        sync_log.debug(
            "[sync] countdown window built and shown in %.0fms",
            (time.monotonic() - trigger_started) * 1000,
        )

        # Launch AI agent if enabled
        if self._settings.agent_enabled:
            self._launch_agent_timed(meetings, self._settings)

    def _on_countdown_closed(self) -> None:
        self._countdown_window = None
        # Trigger a fresh poll to pick up the next meeting
        self._poll()

    def _cleanup(self) -> None:
        """Release audio resources before quit to prevent segfault."""
        self._audio.cleanup()

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------

    def _open_about(self) -> None:
        if self._about_window and self._about_window.isVisible():
            self._about_window.raise_()
            self._about_window.activateWindow()
            return
        self._about_window = AboutWindow()
        self._about_window.show()
        self._about_window.raise_()
        self._about_window.activateWindow()

    def _open_settings(self) -> None:
        if self._settings_window and self._settings_window.isVisible():
            self._settings_window.raise_()
            self._settings_window.activateWindow()
            return

        calendars = self._calendar.get_calendars() if self._calendar.is_authorized else {}
        self._settings_window = SettingsWindow(
            settings=self._settings,
            audio_player=self._audio,
            calendars=calendars,
        )
        self._settings_window.settings_saved.connect(self._on_settings_saved)
        self._settings_window.test_countdown_requested.connect(self._run_test_countdown)
        self._settings_window.show()
        self._settings_window.raise_()
        self._settings_window.activateWindow()

    def _on_settings_saved(self, settings: Settings) -> None:
        self._settings = settings
        self._apply_audio_settings()
        self._update_launch_agent()
        # Update mode radio buttons
        for key, action in self._mode_actions.items():
            action.setChecked(key == settings.mode)
        # Sync agent toggle
        self._agent_action.setChecked(settings.agent_enabled)
        self._poll()

    def _apply_audio_settings(self) -> None:
        if self._settings.sound_file:
            self._audio.set_sound_file(self._settings.sound_file)
        self._audio.set_volume(self._settings.volume)
        self._audio.set_output_device(self._settings.audio_output_device)

    # ------------------------------------------------------------------
    # Test countdown
    # ------------------------------------------------------------------

    def _run_test_countdown(self, duration: int) -> None:
        """Launch a test countdown with mock data."""
        now = datetime.now(timezone.utc)
        target = now + timedelta(seconds=duration)

        mock_meetings = [
            Meeting(
                uid="test-meeting-001",
                title="Q1 Pipeline Review with Acme Corp",
                start=target,
                end=target + timedelta(minutes=30),
                calendar_name="Work",
                attendees=[
                    Attendee(email="alice@example.com", display_name="Alice Chen"),
                    Attendee(email="bob@example.com", display_name="Bob Martinez"),
                    Attendee(email="sarah@example.com", display_name="Sarah Kim"),
                    Attendee(email="carol@acme.com", display_name="Carol White"),
                    Attendee(email="dave@acme.com", display_name="Dave Johnson"),
                    Attendee(email="frank@acme.com", display_name="Frank Lee"),
                    Attendee(email="eve@globex.net", display_name="Eve Parker"),
                    Attendee(email="grace@globex.net", display_name="Grace Nakamura"),
                ],
                url="https://zoom.us/j/1234567890",
            )
        ]

        # Use internal domain "example.com" for test if none configured
        test_settings = Settings(**{
            f.name: getattr(self._settings, f.name)
            for f in self._settings.__dataclass_fields__.values()
        })
        if not test_settings.internal_domain:
            test_settings.internal_domain = "example.com"

        if test_settings.mode == "off":
            test_settings.mode = "countdown_music"

        if self._countdown_window:
            return  # A countdown is already in progress — close it first

        sync_log.debug("[sync] test countdown requested: duration=%ds", duration)
        trigger_started = time.monotonic()

        if test_settings.sound_file:
            self._audio.set_sound_file(test_settings.sound_file)
            self._audio.set_volume(test_settings.volume)
        self._audio.set_muted(False)

        self._countdown_window = CountdownWindow(
            meetings=mock_meetings,
            settings=test_settings,
            audio_player=self._audio,
            favicon_cache=self._favicons,
        )
        self._countdown_window.closed.connect(self._on_countdown_closed)
        self._countdown_window.show()
        sync_log.debug(
            "[sync] countdown window built and shown in %.0fms",
            (time.monotonic() - trigger_started) * 1000,
        )

        # Launch AI agent if enabled (test mode too, for config verification)
        if test_settings.agent_enabled:
            self._launch_agent_timed(mock_meetings, test_settings)

    @staticmethod
    def _launch_agent_timed(meetings: list[Meeting], settings: Settings) -> None:
        """Launch the AI agent, logging how long it blocks the main thread."""
        started = time.monotonic()
        launch_agent(meetings, settings)
        sync_log.debug(
            "[sync] AI agent launch blocked main thread for %.0fms",
            (time.monotonic() - started) * 1000,
        )

    # ------------------------------------------------------------------
    # Launch agent
    # ------------------------------------------------------------------

    def _update_launch_agent(self) -> None:
        plist_path = Path.home() / "Library/LaunchAgents/com.axeltech.meetingscountdownpro.plist"
        if self._settings.launch_at_login:
            exe = sys.executable
            script = str(Path(__file__).parent.parent / "main.py")
            plist_content = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.axeltech.meetingscountdownpro</string>
    <key>ProgramArguments</key>
    <array>
        <string>{exe}</string>
        <string>{script}</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <false/>
</dict>
</plist>
"""
            plist_path.parent.mkdir(parents=True, exist_ok=True)
            plist_path.write_text(plist_content)
            log.info("Launch agent installed: %s", plist_path)
        else:
            if plist_path.exists():
                plist_path.unlink()
                log.info("Launch agent removed")


def main() -> int:
    """Application entry point."""
    import argparse

    parser = argparse.ArgumentParser(description="Meetings Countdown Pro")
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")
    args, qt_args = parser.parse_known_args()

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    )
    if args.debug:
        sync_log_path = setup_sync_log(CONFIG_DIR)
        if sync_log_path:
            log.info("Sync diagnostics log: %s", sync_log_path)

    qapp = QApplication(sys.argv[:1] + qt_args)
    qapp.setQuitOnLastWindowClosed(False)  # Keep running as menu bar app
    qapp.setApplicationName("Meetings Countdown Pro")

    app = App(qapp)
    return qapp.exec()
