"""Tests for the Rex launcher — command building, session lookup, tab cleanup, launch flow.

No test runs the real rex CLI or osascript: `_run_rex` and `show_session` are
replaced with fakes that record calls.
"""

from __future__ import annotations

import json
import os
import shlex
from datetime import date, datetime, timedelta

import pytest

from meetings_countdown_pro import agent_launcher, rex_launcher
from meetings_countdown_pro.rex_launcher import (
    RexError,
    build_agent_argv,
    build_new_session_args,
    build_new_tab_args,
    build_show_applescript,
    build_tab_label,
)
from meetings_countdown_pro.settings import Settings
from tests.conftest import make_meeting

TODAY = date(2026, 12, 14)
SESSION = "session:01a27106-44e2-78f1-8b86-3f6256a77097"
WINDOW = "window:01a27106-512d-781a-b780-4047ab441e3a"


def _local(hour: int, minute: int) -> datetime:
    return datetime(2026, 12, 14, hour, minute).astimezone()


# ===================================================================
# build_tab_label
# ===================================================================

class TestBuildTabLabel:
    def test_time_and_title(self):
        m = make_meeting(title="Q1 Pipeline Review", start=_local(14, 0))
        assert build_tab_label([m]) == "2:00 PM Q1 Pipeline Review"

    def test_morning_time_has_no_leading_zero(self):
        m = make_meeting(title="Standup", start=_local(9, 5))
        assert build_tab_label([m]) == "9:05 AM Standup"

    def test_simultaneous_meetings_suffix(self):
        a = make_meeting(title="Acme sync", start=_local(14, 0))
        b = make_meeting(title="Other", start=_local(14, 0))
        c = make_meeting(title="Third", start=_local(14, 0))
        assert build_tab_label([a, b, c]) == "2:00 PM Acme sync +2"

    def test_long_title_truncated(self):
        m = make_meeting(title="A" * 100, start=_local(14, 0))
        label = build_tab_label([m])
        assert len(label) == rex_launcher.TAB_LABEL_MAX
        assert label.endswith("…")
        assert label.startswith("2:00 PM AAA")

    def test_long_title_keeps_suffix(self):
        a = make_meeting(title="B" * 100, start=_local(14, 0))
        b = make_meeting(title="Other", start=_local(14, 0))
        label = build_tab_label([a, b])
        assert len(label) == rex_launcher.TAB_LABEL_MAX
        assert label.endswith("… +1")

    def test_whitespace_collapsed(self):
        m = make_meeting(title="  Weekly\n\tsync  ", start=_local(14, 0))
        assert build_tab_label([m]) == "2:00 PM Weekly sync"

    def test_empty_title(self):
        m = make_meeting(title="", start=_local(14, 0))
        assert build_tab_label([m]) == "2:00 PM Meeting"


# ===================================================================
# Command building
# ===================================================================

class TestBuildArgs:
    def test_agent_argv_cds_into_expanded_dir(self):
        argv = build_agent_argv("claude 'hi'", "~/Meeting Notes")
        assert argv[:2] == ["/bin/zsh", "-c"]
        expected_dir = shlex.quote(os.path.expanduser("~/Meeting Notes"))
        assert argv[2] == f"cd {expected_dir} && claude 'hi'"

    def test_new_session_args(self):
        args = build_new_session_args("meeting-prep", "2:00 PM Acme", "claude 'x'", "~")
        sep = args.index("--")
        opts = args[:sep]
        assert opts[:2] == ["new", "meeting-prep"]
        assert opts[opts.index("--window") + 1] == "2:00 PM Acme"
        assert opts[opts.index("--cwd") + 1] == os.path.expanduser("~")
        assert "--interactive" in opts
        assert "--json" in opts
        assert args[sep + 1:] == build_agent_argv("claude 'x'", "~")

    def test_new_tab_args_focus(self):
        args = build_new_tab_args(SESSION, "2:00 PM Acme", "claude 'x'", "~", focus=True)
        sep = args.index("--")
        opts = args[:sep]
        assert opts[:2] == ["window", "new"]
        assert opts[opts.index("--session") + 1] == SESSION
        assert "2:00 PM Acme" in opts
        assert "--interactive" in opts
        assert "--json" in opts
        assert "--focus=false" not in opts
        assert args[sep + 1:] == build_agent_argv("claude 'x'", "~")

    def test_new_tab_args_no_focus(self):
        args = build_new_tab_args(SESSION, "Tab", "claude", "~", focus=False)
        assert "--focus=false" in args[: args.index("--")]

    def test_show_applescript(self):
        script = build_show_applescript(SESSION)
        assert 'tell application "Rex"' in script
        assert "activate" in script
        assert f'ends with "/{SESSION}"' in script
        assert "show targetSession" in script

    def test_show_applescript_strips_quotes(self):
        script = build_show_applescript('session:x" & do shell script "boom')
        assert 'do shell script "boom' not in script


# ===================================================================
# Locating the CLI and its environment
# ===================================================================

class TestFindRexCli:
    def _exe(self, path):
        path.write_text("#!/bin/sh\n")
        path.chmod(0o755)
        return str(path)

    def test_override_comes_first(self):
        assert rex_launcher.rex_cli_candidates("~/bin/rex")[0] == os.path.expanduser("~/bin/rex")

    def test_server_copy_before_app_copy(self):
        candidates = rex_launcher.rex_cli_candidates()
        server = next(i for i, c in enumerate(candidates) if "RexServer/Versions/Current" in c)
        app = next(i for i, c in enumerate(candidates) if c.startswith("/Applications/Rex.app"))
        assert server < app

    def test_first_executable_wins(self, tmp_path, monkeypatch):
        missing = str(tmp_path / "missing")
        not_exec = tmp_path / "plain"
        not_exec.write_text("x")
        good = self._exe(tmp_path / "rex")
        monkeypatch.setattr(
            rex_launcher, "rex_cli_candidates",
            lambda override="": [missing, str(not_exec), good],
        )
        assert rex_launcher.find_rex_cli() == good

    def test_none_when_not_installed(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            rex_launcher, "rex_cli_candidates",
            lambda override="": [str(tmp_path / "nope")],
        )
        assert rex_launcher.find_rex_cli() is None

    def test_env_drops_rex_targets(self, monkeypatch):
        for name in ("REX_BLOCK", "REX_SESSION", "REX_SERVER", "REX_CLIENT"):
            monkeypatch.setenv(name, "x")
        monkeypatch.setenv("HOME_TEST_KEEP", "1")
        env = rex_launcher._rex_env()
        assert not {"REX_BLOCK", "REX_SESSION", "REX_SERVER", "REX_CLIENT"} & env.keys()
        assert env["HOME_TEST_KEEP"] == "1"


class TestRunRex:
    def test_failure_carries_exit_status(self, monkeypatch):
        class Proc:
            returncode = 4
            stdout = ""
            stderr = "server unreachable"

        monkeypatch.setattr(rex_launcher.subprocess, "run", lambda *a, **k: Proc())
        with pytest.raises(RexError) as exc:
            rex_launcher._run_rex("/x/rex", ["ls", "--json"])
        assert exc.value.returncode == 4

    def test_passes_clean_env(self, monkeypatch):
        seen = {}

        class Proc:
            returncode = 0
            stdout = "{}"
            stderr = ""

        def fake_run(args, **kwargs):
            seen.update(kwargs)
            seen["args"] = args
            return Proc()

        monkeypatch.setenv("REX_BLOCK", "block:abc")
        monkeypatch.setattr(rex_launcher.subprocess, "run", fake_run)
        assert rex_launcher._run_rex("/x/rex", ["ls", "--json"]) == "{}"
        assert seen["args"] == ["/x/rex", "ls", "--json"]
        assert "REX_BLOCK" not in seen["env"]
        assert seen["timeout"] > 0


# ===================================================================
# Fake rex for the flow tests
# ===================================================================

class FakeRex:
    """Stands in for _run_rex: records each command, answers like the CLI."""

    def __init__(self, sessions=None, fail=None, close_status=None, clients=None):
        self.sessions = [dict(x) for x in (sessions or [])]
        self.clients = clients or []
        self.fail = fail or {}  # command word -> exit status
        self.close_status = close_status or {}  # window_id -> exit status
        self.calls: list[list[str]] = []

    def __call__(self, rex, args):
        self.calls.append(args)
        if args[0] == "-C":
            key = "do"
        elif args[0] in ("window", "session", "client"):
            key = " ".join(args[:2])
        else:
            key = args[0]
        if key in self.fail:
            raise RexError(f"{key} failed", self.fail[key])
        if args[0] == "ls":
            return json.dumps({"sessions": self.sessions})
        if args[0] == "new":
            return json.dumps({
                "session_id": SESSION,
                "initial_windows": [{"window_id": WINDOW, "block_ids": ["block:1"]}],
            })
        if args[:2] == ["window", "new"]:
            return json.dumps({"window_id": WINDOW, "block_ids": ["block:2"]})
        if args[:2] == ["session", "rename"]:
            for session in self.sessions:
                if session["session_id"] == args[2]:
                    session["label"] = args[3]
            return ""
        if args[:2] == ["window", "close"]:
            status = self.close_status.get(args[2])
            if status:
                raise RexError("close failed", status)
            return ""
        if args[:2] == ["client", "ls"]:
            return json.dumps({"clients": self.clients})
        if args[0] == "-C":
            return ""
        raise AssertionError(f"unexpected rex command {args}")

    def commands(self):
        out = []
        for c in self.calls:
            if c[0] == "-C":
                out.append("do")
            elif c[0] in ("window", "session", "client"):
                out.append(" ".join(c[:2]))
            else:
                out.append(c[0])
        return out


@pytest.fixture
def fake_rex(monkeypatch):
    def install(**kwargs):
        fake = FakeRex(**kwargs)
        monkeypatch.setattr(rex_launcher, "_run_rex", fake)
        monkeypatch.setattr(rex_launcher, "find_rex_cli", lambda override="": "/x/rex")
        return fake
    return install


class _ShowCalls(list):
    """Sessions passed to show_session; .selected holds select_tab calls."""

    def __init__(self):
        super().__init__()
        self.selected: list[tuple[str, str]] = []


@pytest.fixture
def shown(monkeypatch):
    calls = _ShowCalls()
    monkeypatch.setattr(rex_launcher, "show_session", lambda sid: calls.append(sid))
    monkeypatch.setattr(
        rex_launcher, "select_tab",
        lambda rex, sid, wid: calls.selected.append((sid, wid)),
    )
    return calls


LOCAL_APP = {
    "client_id": "client:mac-app",
    "info": {"kind": "app", "platform": "macos", "name": "Rex"},
    "principal": {"kind": "peer", "transport": "unix"},
    "connection_state": "connected",
}


def _settings(**overrides) -> Settings:
    defaults = dict(agent_enabled=True, agent_terminal="rex", agent_working_dir="~")
    defaults.update(overrides)
    return Settings(**defaults)


# ===================================================================
# pick_session / list_sessions
# ===================================================================

class TestPickSession:
    SESSIONS = [
        {"session_id": "session:a", "label": "work"},
        {"session_id": "session:b", "label": "Meeting-Prep"},
        {"session_id": "session:c", "label": "meeting-prep"},
        {"session_id": "session:d", "label": "acme-pipeline-prep"},
    ]

    def test_label_match_ignores_case_first_wins(self):
        assert rex_launcher.pick_session(self.SESSIONS, "meeting-prep", None)["session_id"] == "session:b"

    def test_no_match(self):
        assert rex_launcher.pick_session(self.SESSIONS, "Other", None) is None

    def test_remembered_id_wins_after_rename(self):
        remembered = {"id": "session:d", "label": "meeting-prep"}
        picked = rex_launcher.pick_session(self.SESSIONS, "meeting-prep", remembered)
        assert picked["session_id"] == "session:d"

    def test_remembered_for_another_name_is_ignored(self):
        remembered = {"id": "session:d", "label": "Old Prep"}
        picked = rex_launcher.pick_session(self.SESSIONS, "meeting-prep", remembered)
        assert picked["session_id"] == "session:b"

    def test_remembered_but_closed_falls_back_to_label(self):
        remembered = {"id": "session:gone", "label": "meeting-prep"}
        picked = rex_launcher.pick_session(self.SESSIONS, "meeting-prep", remembered)
        assert picked["session_id"] == "session:b"

    def test_list_sessions(self, fake_rex):
        fake_rex(sessions=[{"session_id": "session:a", "label": "work"}])
        assert rex_launcher.list_sessions("/x/rex") == [{"session_id": "session:a", "label": "work"}]


# ===================================================================
# launch_in_rex_sync — the whole flow
# ===================================================================

class TestLaunchFlow:
    def test_creates_session_when_missing(self, config_dir, fake_rex, shown):
        fake = fake_rex(sessions=[{"session_id": "session:other", "label": "work"}])
        m = make_meeting(title="Acme sync", start=_local(14, 0))
        rex_launcher.launch_in_rex_sync("claude 'p'", [m], _settings(), today=TODAY)

        assert fake.commands() == ["ls", "new"]
        new = fake.calls[1]
        assert new[1] == "meeting-prep"
        assert new[new.index("--window") + 1] == "2:00 PM Acme sync"
        assert shown == [SESSION]

    def test_adds_tab_to_existing_session(self, config_dir, fake_rex, shown):
        fake = fake_rex(sessions=[{"session_id": SESSION, "label": "meeting-prep"}])
        rex_launcher.launch_in_rex_sync("claude", [make_meeting()], _settings(), today=TODAY)

        assert fake.commands() == ["ls", "window new"]
        tab = fake.calls[1]
        assert tab[tab.index("--session") + 1] == SESSION
        assert "--focus=false" not in tab
        assert shown == [SESSION]
        assert shown.selected == [(SESSION, WINDOW)]

    def test_custom_session_name(self, config_dir, fake_rex, shown):
        fake = fake_rex(sessions=[{"session_id": SESSION, "label": "prep"}])
        rex_launcher.launch_in_rex_sync(
            "claude", [make_meeting()], _settings(agent_rex_session="Prep"), today=TODAY,
        )
        assert fake.commands() == ["ls", "window new"]

    def test_blank_session_name_uses_default(self, config_dir, fake_rex, shown):
        fake = fake_rex()
        rex_launcher.launch_in_rex_sync(
            "claude", [make_meeting()], _settings(agent_rex_session="  "), today=TODAY,
        )
        assert fake.calls[1][1] == "meeting-prep"

    def test_focus_off_stays_in_background(self, config_dir, fake_rex, shown):
        fake = fake_rex(sessions=[{"session_id": SESSION, "label": "meeting-prep"}])
        rex_launcher.launch_in_rex_sync(
            "claude", [make_meeting()], _settings(agent_rex_focus=False), today=TODAY,
        )
        assert "--focus=false" in fake.calls[1]
        assert shown == []
        assert shown.selected == []

    def test_rex_not_installed(self, config_dir, monkeypatch, shown):
        ran = []
        monkeypatch.setattr(rex_launcher, "find_rex_cli", lambda override="": None)
        monkeypatch.setattr(rex_launcher, "_run_rex", lambda *a: ran.append(a))
        rex_launcher.launch_in_rex_sync("claude", [make_meeting()], _settings(), today=TODAY)
        assert ran == []
        assert shown == []

    def test_cli_override_is_used(self, config_dir, monkeypatch, shown):
        seen = []
        monkeypatch.setattr(rex_launcher, "find_rex_cli", lambda override="": seen.append(override))
        rex_launcher.launch_in_rex_sync(
            "claude", [make_meeting()], _settings(agent_rex_cli_path="/opt/rex"), today=TODAY,
        )
        assert seen == ["/opt/rex"]

    @pytest.mark.parametrize("status", [1, 4])
    def test_rex_failure_is_contained(self, config_dir, fake_rex, shown, status):
        fake_rex(fail={"ls": status})
        rex_launcher.launch_in_rex_sync("claude", [make_meeting()], _settings(), today=TODAY)
        assert shown == []
        assert rex_launcher.load_tracked_tabs() == []

    def test_bad_json_is_contained(self, config_dir, monkeypatch, shown):
        monkeypatch.setattr(rex_launcher, "find_rex_cli", lambda override="": "/x/rex")
        monkeypatch.setattr(rex_launcher, "_run_rex", lambda rex, args: "not json")
        rex_launcher.launch_in_rex_sync("claude", [make_meeting()], _settings(), today=TODAY)
        assert shown == []

    def test_show_failure_is_contained(self, config_dir, fake_rex, monkeypatch):
        fake_rex()

        def boom(sid):
            raise RexError("no automation permission")

        monkeypatch.setattr(rex_launcher, "show_session", boom)
        rex_launcher.launch_in_rex_sync("claude", [make_meeting()], _settings(), today=TODAY)
        # The tab was still created and recorded.
        assert len(rex_launcher.load_tracked_tabs()) == 1

    def test_renamed_session_is_reused_and_renamed_back(self, config_dir, fake_rex, shown):
        # First launch creates the session and remembers it.
        fake = fake_rex()
        rex_launcher.launch_in_rex_sync("claude", [make_meeting()], _settings(), today=TODAY)
        assert rex_launcher.load_prep_session() == {"id": SESSION, "label": "meeting-prep"}

        # The agent in the tab renames the session after the meeting.
        fake = fake_rex(sessions=[{"session_id": SESSION, "label": "acme-pipeline-prep"}])
        rex_launcher.launch_in_rex_sync("claude", [make_meeting()], _settings(), today=TODAY)

        assert fake.commands() == ["ls", "session rename", "window new"]
        assert fake.calls[1] == ["session", "rename", SESSION, "meeting-prep"]
        assert fake.sessions[0]["label"] == "meeting-prep"
        assert shown == [SESSION, SESSION]

    def test_no_rename_when_label_matches_ignoring_case(self, config_dir, fake_rex, shown):
        fake = fake_rex(sessions=[{"session_id": SESSION, "label": "Meeting-Prep"}])
        rex_launcher.launch_in_rex_sync("claude", [make_meeting()], _settings(), today=TODAY)
        assert fake.commands() == ["ls", "window new"]

    def test_rename_failure_still_opens_tab(self, config_dir, fake_rex, shown):
        rex_launcher.remember_prep_session(SESSION, "meeting-prep")
        fake = fake_rex(
            sessions=[{"session_id": SESSION, "label": "acme-pipeline-prep"}],
            fail={"session rename": 1},
        )
        rex_launcher.launch_in_rex_sync("claude", [make_meeting()], _settings(), today=TODAY)
        assert fake.commands() == ["ls", "session rename", "window new"]
        assert shown == [SESSION]

    def test_changed_setting_uses_new_session(self, config_dir, fake_rex, shown):
        rex_launcher.remember_prep_session(SESSION, "meeting-prep")
        fake = fake_rex(sessions=[{"session_id": SESSION, "label": "acme-pipeline-prep"}])
        rex_launcher.launch_in_rex_sync(
            "claude", [make_meeting()], _settings(agent_rex_session="Client Prep"), today=TODAY,
        )
        assert fake.commands() == ["ls", "new"]
        assert fake.calls[1][1] == "Client Prep"
        assert rex_launcher.load_prep_session()["label"] == "Client Prep"

    def test_show_failure_skips_tab_select(self, config_dir, fake_rex, monkeypatch):
        fake_rex()
        selected = []

        def boom(sid):
            raise RexError("no automation permission")

        monkeypatch.setattr(rex_launcher, "show_session", boom)
        monkeypatch.setattr(rex_launcher, "select_tab", lambda *a: selected.append(a))
        rex_launcher.launch_in_rex_sync("claude", [make_meeting()], _settings(), today=TODAY)
        assert selected == []

    def test_select_failure_is_contained(self, config_dir, fake_rex, monkeypatch):
        fake_rex()
        shows = []
        monkeypatch.setattr(rex_launcher, "show_session", lambda sid: shows.append(sid))

        def refuse(rex, sid, wid):
            raise RexError("Remote Control is off", 1)

        monkeypatch.setattr(rex_launcher, "select_tab", refuse)
        rex_launcher.launch_in_rex_sync("claude", [make_meeting()], _settings(), today=TODAY)
        assert shows == [SESSION]
        assert len(rex_launcher.load_tracked_tabs()) == 1

    def test_tab_is_tracked(self, config_dir, fake_rex, shown):
        fake_rex()
        rex_launcher.launch_in_rex_sync("claude", [make_meeting()], _settings(), today=TODAY)
        assert rex_launcher.load_tracked_tabs() == [
            {"session_id": SESSION, "window_id": WINDOW, "date": "2026-12-14"},
        ]

    def test_cleanup_off_closes_nothing(self, config_dir, fake_rex, shown):
        rex_launcher.save_tracked_tabs([
            {"session_id": SESSION, "window_id": "window:old", "date": "2026-12-01"},
        ])
        fake = fake_rex()
        rex_launcher.launch_in_rex_sync("claude", [make_meeting()], _settings(), today=TODAY)
        assert "window close" not in fake.commands()

    def test_cleanup_on_closes_before_lookup(self, config_dir, fake_rex, shown):
        rex_launcher.save_tracked_tabs([
            {"session_id": SESSION, "window_id": "window:old", "date": "2026-12-01"},
        ])
        fake = fake_rex()
        rex_launcher.launch_in_rex_sync(
            "claude", [make_meeting()], _settings(agent_rex_close_old_tabs=True), today=TODAY,
        )
        assert fake.commands() == ["window close", "ls", "new"]


# ===================================================================
# Selecting the tab in the Rex app
# ===================================================================

class TestSelectTab:
    def test_picks_local_app(self, fake_rex):
        remote_app = dict(LOCAL_APP, client_id="client:ipad",
                          principal={"kind": "peer", "transport": "tcp"})
        cli = {"client_id": "client:cli", "info": {"kind": "cli"},
               "principal": {"transport": "unix"}, "connection_state": "connected"}
        unnamed = {"client_id": "client:x", "info": None,
                   "principal": {"transport": "unix"}, "connection_state": "connected"}
        fake_rex(clients=[remote_app, cli, unnamed, LOCAL_APP])
        assert rex_launcher.find_local_app_client("/x/rex") == "client:mac-app"

    def test_none_when_app_not_connected(self, fake_rex):
        gone = dict(LOCAL_APP, connection_state="disconnected")
        fake_rex(clients=[gone])
        assert rex_launcher.find_local_app_client("/x/rex") is None

    def test_select_tab_sends_session_select(self, fake_rex):
        fake = fake_rex(clients=[LOCAL_APP])
        rex_launcher.select_tab("/x/rex", SESSION, WINDOW)
        assert fake.calls[-1] == [
            "-C", "client:mac-app", "do", "session.select",
            f"session_id={SESSION}", f"window_id={WINDOW}",
        ]

    def test_select_tab_waits_for_app_then_gives_up(self, fake_rex, monkeypatch):
        fake = fake_rex(clients=[])
        sleeps = []
        monkeypatch.setattr(rex_launcher.time, "sleep", lambda s: sleeps.append(s))
        with pytest.raises(RexError):
            rex_launcher.select_tab("/x/rex", SESSION, WINDOW)
        assert fake.commands().count("client ls") == rex_launcher._CLIENT_WAIT_TRIES
        assert len(sleeps) == rex_launcher._CLIENT_WAIT_TRIES - 1
        assert "do" not in fake.commands()

    def test_select_tab_refused(self, fake_rex):
        fake_rex(clients=[LOCAL_APP], fail={"do": 1})
        with pytest.raises(RexError) as exc:
            rex_launcher.select_tab("/x/rex", SESSION, WINDOW)
        assert exc.value.returncode == 1

    def test_error_names_the_action(self, monkeypatch):
        class Proc:
            returncode = 1
            stdout = ""
            stderr = "remote control is off"

        monkeypatch.setattr(rex_launcher.subprocess, "run", lambda *a, **k: Proc())
        with pytest.raises(RexError, match="rex do session.select exited with 1"):
            rex_launcher._run_rex("/x/rex", ["-C", "client:a", "do", "session.select"])


# ===================================================================
# close_old_tabs / tracking
# ===================================================================

class TestCloseOldTabs:
    def test_closes_only_earlier_days(self, config_dir, fake_rex):
        rex_launcher.save_tracked_tabs([
            {"session_id": SESSION, "window_id": "window:old", "date": "2026-12-13"},
            {"session_id": SESSION, "window_id": "window:today", "date": "2026-12-14"},
        ])
        fake = fake_rex()
        rex_launcher.close_old_tabs("/x/rex", TODAY)
        assert fake.calls == [["window", "close", "window:old"]]
        assert [t["window_id"] for t in rex_launcher.load_tracked_tabs()] == ["window:today"]

    def test_already_closed_tab_is_forgotten(self, config_dir, fake_rex):
        rex_launcher.save_tracked_tabs([
            {"session_id": SESSION, "window_id": "window:gone", "date": "2026-12-01"},
        ])
        fake_rex(close_status={"window:gone": rex_launcher.REX_EXIT_NOT_FOUND})
        rex_launcher.close_old_tabs("/x/rex", TODAY)
        assert rex_launcher.load_tracked_tabs() == []

    def test_failed_close_is_kept_for_next_time(self, config_dir, fake_rex):
        rex_launcher.save_tracked_tabs([
            {"session_id": SESSION, "window_id": "window:stuck", "date": "2026-12-01"},
        ])
        fake_rex(close_status={"window:stuck": rex_launcher.REX_EXIT_UNREACHABLE})
        rex_launcher.close_old_tabs("/x/rex", TODAY)
        assert [t["window_id"] for t in rex_launcher.load_tracked_tabs()] == ["window:stuck"]

    def test_corrupt_file_reads_as_empty(self, config_dir):
        (config_dir / "rex-tabs.json").write_text("{not json")
        assert rex_launcher.load_tracked_tabs() == []
        assert rex_launcher.load_prep_session() is None

    def test_tabs_and_prep_session_share_the_file(self, config_dir):
        rex_launcher.remember_prep_session(SESSION, "meeting-prep")
        rex_launcher.track_tab(SESSION, WINDOW, TODAY)
        rex_launcher.save_tracked_tabs([])
        assert rex_launcher.load_prep_session() == {"id": SESSION, "label": "meeting-prep"}
        rex_launcher.remember_prep_session("session:new", "Prep")
        rex_launcher.track_tab(SESSION, WINDOW, TODAY)
        assert len(rex_launcher.load_tracked_tabs()) == 1

    def test_tracking_is_capped(self, config_dir):
        start = TODAY - timedelta(days=1)
        for i in range(rex_launcher.TRACKED_TABS_MAX + 5):
            rex_launcher.track_tab(SESSION, f"window:{i}", start)
        tabs = rex_launcher.load_tracked_tabs()
        assert len(tabs) == rex_launcher.TRACKED_TABS_MAX
        assert tabs[-1]["window_id"] == f"window:{rex_launcher.TRACKED_TABS_MAX + 4}"


# ===================================================================
# Dispatch from launch_agent and the background thread
# ===================================================================

class TestDispatch:
    def test_launch_agent_routes_rex(self, config_dir, monkeypatch):
        rex_calls, terminal_calls = [], []
        monkeypatch.setattr(agent_launcher, "launch_in_rex", lambda *a: rex_calls.append(a))
        monkeypatch.setattr(agent_launcher, "launch_in_terminal", lambda *a: terminal_calls.append(a))

        m = make_meeting(title="Standup")
        agent_launcher.launch_agent([m], _settings())
        assert terminal_calls == []
        assert len(rex_calls) == 1
        command, meetings, settings = rex_calls[0]
        assert "Standup" in command
        assert meetings == [m]
        assert settings.agent_terminal == "rex"

    def test_launch_in_rex_runs_on_a_thread(self, monkeypatch):
        import threading

        ran = threading.Event()
        seen = {}

        def fake_sync(command, meetings, settings):
            seen["thread"] = threading.current_thread().name
            seen["settings"] = settings
            ran.set()

        monkeypatch.setattr(rex_launcher, "launch_in_rex_sync", fake_sync)
        s = _settings()
        rex_launcher.launch_in_rex("claude", [make_meeting()], s)
        assert ran.wait(5)
        assert seen["thread"] == "rex-launch"
        # The worker gets a copy, so later edits to Settings can't reach it.
        assert seen["settings"] is not s
        assert seen["settings"].agent_terminal == "rex"
