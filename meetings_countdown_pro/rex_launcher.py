"""AI Integration: launch the agent in a tab of a Rex session.

Rex (https://www.superlogical.com/rex) is a terminal with a built-in
multiplexer. Its server keeps sessions (projects), windows (tabs) and blocks
(panes) running whether or not the app is open, and the `rex` CLI drives it.

The flow, run on a worker thread so it never blocks the countdown:

1. Find the `rex` CLI. It is not on PATH outside terminals Rex opens.
2. Find the prep session (`rex ls --json`): the one this app used last, by
   ID, else the first whose label matches. Agents (Claude Code's Rex skill)
   rename sessions after their work, so the app renames it back.
3. Create it with the agent as its first tab (`rex new`), or add a tab to it
   (`rex window new`). The tab is named "<start time> <title>".
4. Optionally close prep tabs this app opened on earlier days.
5. Optionally bring Rex to the front showing that session, through Rex's
   AppleScript `show` command (which also launches Rex), then switch the app
   to the new tab with its `session.select` action. That action needs Rex's
   Remote Control setting; without it Rex shows the session on whichever
   tab it last showed there.
"""

from __future__ import annotations

import json
import logging
import os
import shlex
import shutil
import subprocess
import threading
import time
from copy import copy
from datetime import date
from pathlib import Path

from meetings_countdown_pro.meeting import Meeting
from meetings_countdown_pro.settings import CONFIG_DIR, Settings

log = logging.getLogger(__name__)

TRACKED_TABS_FILE = CONFIG_DIR / "rex-tabs.json"

TAB_LABEL_MAX = 40
TRACKED_TABS_MAX = 200  # far more than Rex's 64-window limit
DEFAULT_SESSION_LABEL = "meeting-prep"

# Rex sets these in its own terminals; they would aim every command at that
# terminal's session (e.g. when the app is run from a Rex tab during
# development). The prep session is always on this Mac's own server.
_REX_TARGET_ENV = ("REX_BLOCK", "REX_SESSION", "REX_SERVER", "REX_CLIENT")

# Exit statuses documented for the rex CLI.
REX_EXIT_NOT_FOUND = 3
REX_EXIT_UNREACHABLE = 4

_CLI_TIMEOUT = 15  # seconds, per rex command
_SHOW_TIMEOUT = 30  # seconds, covers Rex starting from cold
_CLIENT_WAIT_TRIES = 10  # the app may still be connecting after a cold start
_CLIENT_WAIT_STEP = 0.3  # seconds between tries

# One launch at a time, so two countdowns close together can't both create
# the prep session.
_launch_lock = threading.Lock()


class RexError(Exception):
    """A rex command failed. returncode is the CLI's exit status, if it ran."""

    def __init__(self, message: str, returncode: int | None = None) -> None:
        super().__init__(message)
        self.returncode = returncode


# ----------------------------------------------------------------------
# Locating the CLI
# ----------------------------------------------------------------------

def rex_cli_candidates(override: str = "") -> list[str]:
    """Paths to try for the rex CLI, best first.

    The server's own copy matches the running server, so it comes before the
    copy shipped inside Rex.app. Neither location is documented by Rex.
    """
    home = Path.home()
    candidates = []
    if override:
        candidates.append(os.path.expanduser(override))
    candidates.append(str(
        home / "Library/Application Support/com.superlogical.rex/RexServer"
        / "Versions/Current/Rex Server.app/Contents/MacOS/rex"
    ))
    for apps in (Path("/Applications"), home / "Applications"):
        candidates.append(str(
            apps / "Rex.app/Contents/Helpers/Rex Server.rex/Contents/MacOS/rex"
        ))
    on_path = shutil.which("rex")
    if on_path:
        candidates.append(on_path)
    return candidates


def find_rex_cli(override: str = "") -> str | None:
    """Return the path of an executable rex CLI, or None if Rex isn't installed."""
    for path in rex_cli_candidates(override):
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def _rex_env() -> dict[str, str]:
    env = dict(os.environ)
    for name in _REX_TARGET_ENV:
        env.pop(name, None)
    return env


def _run_rex(rex: str, args: list[str]) -> str:
    """Run a rex command and return its stdout. Raises RexError on failure."""
    log.debug("rex %s", " ".join(shlex.quote(a) for a in args[:8]))
    # Name the command in errors: "do session.select" rather than "-C".
    what = " ".join(args[2:4]) if args[0] == "-C" else args[0]
    try:
        proc = subprocess.run(
            [rex, *args],
            capture_output=True, text=True,
            timeout=_CLI_TIMEOUT, env=_rex_env(),
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RexError(f"rex {what} failed: {e}") from e
    if proc.returncode != 0:
        raise RexError(
            f"rex {what} exited with {proc.returncode}: {proc.stderr.strip()}",
            proc.returncode,
        )
    return proc.stdout


# ----------------------------------------------------------------------
# Building the commands
# ----------------------------------------------------------------------

def build_tab_label(meetings: list[Meeting]) -> str:
    """Name the tab "<start time> <title>", with "+N" for simultaneous meetings."""
    first = meetings[0]
    start = first.start.astimezone().strftime("%-I:%M %p")
    title = " ".join(first.title.split()) or "Meeting"
    suffix = f" +{len(meetings) - 1}" if len(meetings) > 1 else ""
    label = f"{start} {title}"
    room = TAB_LABEL_MAX - len(suffix)
    if len(label) > room:
        label = label[: room - 1].rstrip() + "…"
    return label + suffix


def build_agent_argv(command: str, working_dir: str) -> list[str]:
    """The program Rex runs in the new tab.

    `cd` inside the command (as well as Rex's --cwd) makes a missing working
    directory fail visibly in the tab, as it does with the other terminals,
    instead of Rex silently starting in the home directory.
    """
    resolved = os.path.expanduser(working_dir)
    return ["/bin/zsh", "-c", f"cd {shlex.quote(resolved)} && {command}"]


def build_new_session_args(
    session_label: str, tab_label: str, command: str, working_dir: str,
) -> list[str]:
    """`rex new`: create the prep session with the agent as its first tab."""
    return [
        "new", session_label,
        "--window", tab_label,
        "--cwd", os.path.expanduser(working_dir),
        "--interactive",
        "--json",
        "--", *build_agent_argv(command, working_dir),
    ]


def build_new_tab_args(
    session_id: str, tab_label: str, command: str, working_dir: str, focus: bool,
) -> list[str]:
    """`rex window new`: add the agent tab to an existing prep session."""
    args = [
        "window", "new",
        "--session", session_id,
        tab_label,
        "--cwd", os.path.expanduser(working_dir),
        "--interactive",
        "--json",
    ]
    if not focus:
        args.append("--focus=false")
    return [*args, "--", *build_agent_argv(command, working_dir)]


def build_show_applescript(session_id: str) -> str:
    """AppleScript that brings Rex to the front showing a session.

    Rex's scripting ids are "<host id>/<server session id>", so match the end.
    `tell` launches Rex if needed; the loop waits until the app has loaded its
    sessions (up to 10 seconds on a cold start).
    """
    suffix = "/" + session_id.replace("\\", "").replace('"', "")
    return f'''
        tell application "Rex"
            activate
            set targetSession to missing value
            repeat 50 times
                try
                    set matches to (every session whose id ends with "{suffix}")
                    if (count of matches) > 0 then
                        set targetSession to item 1 of matches
                        exit repeat
                    end if
                end try
                delay 0.2
            end repeat
            if targetSession is missing value then
                error "Rex did not list the session within 10 seconds"
            end if
            show targetSession
            -- On a cold start the first activate can land before Rex has a
            -- window, leaving it behind; activating again brings it forward.
            activate
        end tell
    '''


# ----------------------------------------------------------------------
# Rex state
# ----------------------------------------------------------------------

def _same_label(a: str, b: str) -> bool:
    return a.strip().casefold() == b.strip().casefold()


def list_sessions(rex: str) -> list[dict]:
    """The sessions on this Mac's Rex server: [{session_id, label}, ...]."""
    data = json.loads(_run_rex(rex, ["ls", "--json"]) or "{}")
    return [s for s in data.get("sessions", []) if isinstance(s, dict)]


def pick_session(
    sessions: list[dict], label: str, remembered: dict | None,
) -> dict | None:
    """Choose the prep session from a `rex ls` listing.

    The session this app created or used last comes first, matched by ID, so
    it is found even after an agent renames it (Claude Code's Rex skill
    renames sessions after the work in them). It is only used while the
    Session setting still names it. Otherwise: the first session whose label
    matches, ignoring case.
    """
    if remembered and _same_label(remembered.get("label", ""), label):
        for session in sessions:
            if session.get("session_id") == remembered.get("id"):
                return session
    for session in sessions:
        if _same_label(str(session.get("label", "")), label):
            return session
    return None


def _load_state() -> dict:
    try:
        data = json.loads(TRACKED_TABS_FILE.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(state: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    TRACKED_TABS_FILE.write_text(json.dumps(state, indent=2))


def load_prep_session() -> dict | None:
    """The remembered prep session: {"id", "label"}, or None."""
    prep = _load_state().get("prep_session")
    return prep if isinstance(prep, dict) else None


def remember_prep_session(session_id: str, label: str) -> None:
    state = _load_state()
    state["prep_session"] = {"id": session_id, "label": label}
    _save_state(state)


def load_tracked_tabs() -> list[dict]:
    tabs = _load_state().get("tabs", [])
    return [t for t in tabs if isinstance(t, dict)] if isinstance(tabs, list) else []


def save_tracked_tabs(tabs: list[dict]) -> None:
    state = _load_state()
    state["tabs"] = tabs
    _save_state(state)


def track_tab(session_id: str, window_id: str, today: date) -> None:
    tabs = load_tracked_tabs()
    tabs.append({
        "session_id": session_id,
        "window_id": window_id,
        "date": today.isoformat(),
    })
    save_tracked_tabs(tabs[-TRACKED_TABS_MAX:])


def close_old_tabs(rex: str, today: date) -> None:
    """Close the prep tabs this app opened before today.

    Only tabs listed in rex-tabs.json are touched, never the user's own.
    A tab that is already gone (exit 3) is simply forgotten.
    """
    keep = []
    for tab in load_tracked_tabs():
        if tab.get("date", "") >= today.isoformat():
            keep.append(tab)
            continue
        try:
            _run_rex(rex, ["window", "close", str(tab.get("window_id", ""))])
            log.info("Closed earlier Rex prep tab %s", tab.get("window_id"))
        except RexError as e:
            if e.returncode != REX_EXIT_NOT_FOUND:
                log.warning("Could not close Rex prep tab: %s", e)
                keep.append(tab)
    save_tracked_tabs(keep)


def restore_session_label(rex: str, session: dict, label: str) -> None:
    """Rename the prep session back to the configured name if an agent changed it.

    A failed rename is logged and otherwise ignored: the tab still opens.
    """
    current = str(session.get("label", ""))
    if _same_label(current, label):
        return
    try:
        _run_rex(rex, ["session", "rename", session["session_id"], label.strip()])
        log.info("Renamed Rex prep session %r back to %r", current, label.strip())
    except RexError as e:
        log.warning("Could not rename the Rex prep session back: %s", e)


def find_local_app_client(rex: str) -> str | None:
    """The ID of the Rex app connected from this Mac, or None.

    Rex lists every connected program as a client. The Rex app has kind
    "app"; this Mac's own connects over the local Unix socket, while an
    iPad or another Mac connects over the network.
    """
    data = json.loads(_run_rex(rex, ["client", "ls", "--json"]) or "{}")
    for client in data.get("clients", []):
        if not isinstance(client, dict):
            continue
        info = client.get("info") or {}
        principal = client.get("principal") or {}
        if (
            info.get("kind") == "app"
            and principal.get("transport") == "unix"
            and client.get("connection_state", "connected") == "connected"
        ):
            return client["client_id"]
    return None


def select_tab(rex: str, session_id: str, window_id: str) -> None:
    """Make the Rex app on this Mac show a particular tab.

    The app keeps its own selected tab per session, so making the new tab the
    session's active tab on the server isn't enough once the user has viewed
    the session. The app's `session.select` action takes the tab, but Rex
    only accepts actions from the CLI when its Remote Control setting is on.
    """
    client = None
    for attempt in range(_CLIENT_WAIT_TRIES):
        client = find_local_app_client(rex)
        if client:
            break
        if attempt < _CLIENT_WAIT_TRIES - 1:
            time.sleep(_CLIENT_WAIT_STEP)
    if client is None:
        raise RexError("no Rex app is connected on this Mac")
    _run_rex(rex, [
        "-C", client, "do", "session.select",
        f"session_id={session_id}", f"window_id={window_id}",
    ])


def show_session(session_id: str) -> None:
    """Bring Rex to the front showing the session (and its new active tab)."""
    proc = subprocess.run(
        ["osascript", "-e", build_show_applescript(session_id)],
        capture_output=True, text=True, timeout=_SHOW_TIMEOUT,
    )
    if proc.returncode != 0:
        raise RexError(f"Rex show failed: {proc.stderr.strip()}")


# ----------------------------------------------------------------------
# Launch
# ----------------------------------------------------------------------

def launch_in_rex_sync(
    command: str, meetings: list[Meeting], settings: Settings,
    today: date | None = None,
) -> None:
    """Run the whole Rex flow on the calling thread. Never raises."""
    today = today or date.today()
    with _launch_lock:
        rex = find_rex_cli(settings.agent_rex_cli_path)
        if rex is None:
            log.warning(
                "AI Integration: Rex selected but the rex CLI was not found "
                "(is Rex installed?)"
            )
            return

        session_label = settings.agent_rex_session.strip() or DEFAULT_SESSION_LABEL
        tab_label = build_tab_label(meetings)
        focus = settings.agent_rex_focus
        try:
            if settings.agent_rex_close_old_tabs:
                close_old_tabs(rex, today)

            session = pick_session(
                list_sessions(rex), session_label, load_prep_session(),
            )
            session_id = session["session_id"] if session else None
            if session_id is None:
                out = json.loads(_run_rex(rex, build_new_session_args(
                    session_label, tab_label, command, settings.agent_working_dir,
                )))
                session_id = out["session_id"]
                window_id = out["initial_windows"][0]["window_id"]
                log.info("Created Rex session %r (%s)", session_label, session_id)
            else:
                restore_session_label(rex, session, session_label)
                out = json.loads(_run_rex(rex, build_new_tab_args(
                    session_id, tab_label, command, settings.agent_working_dir, focus,
                )))
                window_id = out["window_id"]
            log.info("Opened Rex tab %r (%s) in %s", tab_label, window_id, session_id)
            remember_prep_session(session_id, session_label)
            track_tab(session_id, window_id, today)
        except (RexError, ValueError, KeyError, IndexError, TypeError) as e:
            if getattr(e, "returncode", None) == REX_EXIT_UNREACHABLE:
                log.warning("AI Integration: the Rex server could not be reached: %s", e)
            else:
                log.warning("AI Integration: Rex launch failed: %s", e)
            return

        if focus:
            try:
                show_session(session_id)
            except (RexError, OSError, subprocess.TimeoutExpired) as e:
                log.warning("AI Integration: could not bring Rex to the front: %s", e)
                return
            try:
                select_tab(rex, session_id, window_id)
            except RexError as e:
                log.warning(
                    "AI Integration: Rex shows the prep session but could not "
                    "switch to the new tab (%s). Turn on Remote Control in "
                    "Rex Settings > General to land on the tab.", e,
                )


def launch_in_rex(command: str, meetings: list[Meeting], settings: Settings) -> None:
    """Start the Rex flow on a background thread and return at once."""
    thread = threading.Thread(
        target=launch_in_rex_sync,
        # A copy, so later changes in Settings can't affect a launch in flight.
        args=(command, list(meetings), copy(settings)),
        name="rex-launch",
        daemon=True,
    )
    thread.start()
