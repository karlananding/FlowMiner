"""Single-instance dashboard: mutex, request hand-off, focus-existing-window logic."""
import json
import os
import time
import uuid

import pytest

import singleton

win_only = pytest.mark.skipif(os.name != "nt", reason="Win32 only")


# ------------------------------------------------------------------ mutex
@win_only
def test_second_mutex_reports_already_running():
    name = f"Local\\FlowMinerTest-{uuid.uuid4()}"
    first = singleton.Mutex(name)
    second = singleton.Mutex(name)
    try:
        assert first.already_running is False
        assert second.already_running is True
    finally:
        second.release()
        first.release()
    third = singleton.Mutex(name)  # free again once every handle is closed
    assert third.already_running is False
    third.release()


# --------------------------------------------------------------- requests
def test_action_from_args():
    assert singleton.action_from_args() == "show"
    assert singleton.action_from_args(analyze_now=True) == "analyze-now"
    assert singleton.action_from_args(auto_analyze=True, analyze_now=True) == "auto-analyze"


def test_request_roundtrip_is_consumed_once():
    singleton.post_request("auto-analyze")
    assert singleton.take_request() == "auto-analyze"
    assert singleton.take_request() is None


def test_stale_or_invalid_requests_ignored():
    singleton.request_path().write_text(json.dumps({"action": "analyze-now", "at": time.time() - 3600}))
    assert singleton.take_request() is None
    singleton.request_path().write_text(json.dumps({"action": "rm -rf", "at": time.time()}))
    assert singleton.take_request() is None
    with pytest.raises(ValueError):
        singleton.post_request("delete-everything")


# ------------------------------------------------- focus-or-spawn decision
def test_no_running_dashboard_means_spawn():
    focused = []
    handled = singleton.focus_or_signal_running_dashboard(
        "show", is_running=lambda: False, finder=lambda: [], focuser=focused.append)
    assert handled is False and focused == [] and singleton.take_request() is None


def test_existing_window_is_focused_and_receives_request():
    focused = []
    handled = singleton.focus_or_signal_running_dashboard(
        "analyze-now", is_running=lambda: True, finder=lambda: [4242], focuser=focused.append)
    assert handled is True and focused == [4242]
    assert singleton.take_request() == "analyze-now"


def test_starting_dashboard_is_waited_for_not_duplicated():
    calls = {"n": 0}

    def finder():
        calls["n"] += 1
        return [777] if calls["n"] >= 3 else []  # window appears on the 3rd look

    focused = []
    handled = singleton.focus_or_signal_running_dashboard(
        "auto-analyze", is_running=lambda: True, finder=finder, focuser=focused.append, wait_s=5)
    assert handled is True and focused == [777]
    assert singleton.take_request() == "auto-analyze"


def test_daemon_does_not_spawn_when_dashboard_running(monkeypatch):
    import subprocess

    import daemon

    monkeypatch.setattr(singleton, "focus_or_signal_running_dashboard", lambda action: True)

    def boom(*a, **k):
        raise AssertionError("must not spawn a second dashboard")

    monkeypatch.setattr(subprocess, "Popen", boom)
    daemon.launch_dashboard("--analyze-now")  # no exception = no spawn


def test_daemon_spawns_when_no_dashboard(monkeypatch):
    import subprocess

    import daemon

    monkeypatch.setattr(singleton, "focus_or_signal_running_dashboard", lambda action: False)
    spawned = []
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **k: spawned.append(cmd))
    daemon.launch_dashboard()
    assert spawned and spawned[0][-1].endswith("dashboard.py")


# ------------------------------------------------- real Win32 window focus
@win_only
def test_find_and_restore_real_minimized_window():
    import win32con
    import win32gui

    title = f"FlowMiner test window {uuid.uuid4()}"
    hwnd = win32gui.CreateWindow("STATIC", title, win32con.WS_OVERLAPPEDWINDOW,
                                 100, 100, 300, 200, 0, 0, 0, None)
    try:
        win32gui.ShowWindow(hwnd, win32con.SW_SHOWMINIMIZED)
        assert win32gui.IsIconic(hwnd)
        assert singleton.find_windows(title) == [hwnd]
        singleton.focus_window(hwnd)
        assert not win32gui.IsIconic(hwnd)  # restored
    finally:
        win32gui.DestroyWindow(hwnd)
    assert singleton.find_windows(title) == []
