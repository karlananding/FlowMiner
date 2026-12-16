"""Single-instance dashboard: named mutex, window lookup/focus, request hand-off.

* The dashboard takes ``Local\\FlowMinerDashboardSingleton`` at startup. If the
  mutex already exists (ERROR_ALREADY_EXISTS = 183), the new process hands its
  request (``--auto-analyze`` / ``--analyze-now``) to the running window via
  ``data/dashboard_request.json``, restores + focuses that window, and exits.
* The daemon calls :func:`focus_or_signal_running_dashboard` before spawning a
  dashboard, so tray clicks never create a second window.

All Win32 access goes through ``ctypes``; nothing here installs hooks.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import os
import time
from pathlib import Path
from typing import Callable

import appconfig

MUTEX_NAME = "Local\\FlowMinerDashboardSingleton"
WINDOW_TITLE = "FlowMiner – Workflow Automation Insights"
ERROR_ALREADY_EXISTS = 183
SW_RESTORE = 9
ASFW_ANY = -1
VALID_ACTIONS = ("show", "analyze-now", "auto-analyze")

_IS_WIN = os.name == "nt"
if _IS_WIN:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32.CreateMutexW.restype = wt.HANDLE
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.LPCWSTR]
    kernel32.CloseHandle.argtypes = [wt.HANDLE]
    EnumWindowsProc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    user32.EnumWindows.argtypes = [EnumWindowsProc, wt.LPARAM]
    user32.GetWindowTextLengthW.argtypes = [wt.HWND]
    user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    user32.IsWindowVisible.argtypes = [wt.HWND]
    user32.IsIconic.argtypes = [wt.HWND]
    user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
    user32.SetForegroundWindow.argtypes = [wt.HWND]
    user32.BringWindowToTop.argtypes = [wt.HWND]
    user32.AllowSetForegroundWindow.argtypes = [wt.DWORD]


# ------------------------------------------------------------------ mutex
class Mutex:
    """Named mutex; ``already_running`` is True when another process owns the name."""

    def __init__(self, name: str = MUTEX_NAME):
        self.name = name
        self.handle = None
        self.already_running = False
        if not _IS_WIN:
            return
        ctypes.set_last_error(0)
        self.handle = kernel32.CreateMutexW(None, False, name)
        self.already_running = ctypes.get_last_error() == ERROR_ALREADY_EXISTS

    def release(self) -> None:
        if self.handle:
            kernel32.CloseHandle(self.handle)
            self.handle = None


# ---------------------------------------------------------------- windows
def _title(hwnd) -> str:
    n = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def find_windows(title: str = WINDOW_TITLE) -> list[int]:
    """Top-level windows whose title equals ``title``."""
    if not _IS_WIN:
        return []
    found: list[int] = []

    def cb(hwnd, _lparam):
        if _title(hwnd) == title:
            found.append(hwnd)
        return True

    user32.EnumWindows(EnumWindowsProc(cb), 0)
    return found


def focus_window(hwnd: int) -> bool:
    """Restore (if minimized or hidden) and bring ``hwnd`` to the foreground."""
    if not _IS_WIN or not hwnd:
        return False
    if user32.IsIconic(hwnd) or not user32.IsWindowVisible(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    user32.BringWindowToTop(hwnd)
    return bool(user32.SetForegroundWindow(hwnd))


def allow_foreground_for_others() -> None:
    """Let the next process we start/signal take the foreground (tray clicks)."""
    if _IS_WIN:
        user32.AllowSetForegroundWindow(ASFW_ANY & 0xFFFFFFFF)


def wait_and_focus(timeout_s: float = 8.0, finder: Callable[[], list[int]] = find_windows,
                   focuser: Callable[[int], bool] = focus_window) -> bool:
    """Focus the existing window, waiting for it while that instance is still starting."""
    deadline = time.time() + timeout_s
    while True:
        wins = finder()
        if wins:
            focuser(wins[0])
            return True
        if time.time() >= deadline:
            return False
        time.sleep(0.25)


# --------------------------------------------------------------- requests
def request_path() -> Path:
    return appconfig.data_dir() / "dashboard_request.json"


def action_from_args(auto_analyze: bool = False, analyze_now: bool = False) -> str:
    return "auto-analyze" if auto_analyze else "analyze-now" if analyze_now else "show"


def post_request(action: str) -> None:
    if action not in VALID_ACTIONS:
        raise ValueError(action)
    path = request_path()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"action": action, "at": time.time()}), encoding="utf-8")
    os.replace(tmp, path)


def take_request(max_age_s: float = 600) -> str | None:
    """Pop the pending request (if any and fresh)."""
    path = request_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    try:
        path.unlink()
    except OSError:
        pass
    action = data.get("action") if isinstance(data, dict) else None
    if action not in VALID_ACTIONS or time.time() - float(data.get("at", 0)) > max_age_s:
        return None
    return action


# ------------------------------------------------------------- running?
def dashboard_process_running() -> bool:
    """FlowMinerDashboard.exe, or python(w) running src/dashboard.py."""
    import psutil

    me = os.getpid()
    for p in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            if p.info["pid"] == me:
                continue
            name = (p.info.get("name") or "").lower()
            if name == "flowminerdashboard.exe":
                return True
            if name.startswith("python") and any(
                    str(a).replace("\\", "/").endswith("src/dashboard.py") for a in (p.info.get("cmdline") or [])):
                return True
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return False


def focus_or_signal_running_dashboard(action: str = "show",
                                      is_running: Callable[[], bool] | None = None,
                                      finder: Callable[[], list[int]] = find_windows,
                                      focuser: Callable[[int], bool] = focus_window,
                                      wait_s: float = 8.0) -> bool:
    """If a dashboard already exists, pass it ``action`` and focus it.

    Returns True when an existing instance handled it (caller must NOT spawn).
    """
    wins = finder()
    running = bool(wins) or (is_running or dashboard_process_running)()
    if not running:
        return False
    # Always post: the running dashboard also raises itself on "show", which works even
    # when Windows' foreground lock refuses our SetForegroundWindow from this process.
    post_request(action)
    allow_foreground_for_others()
    if wins:
        focuser(wins[0])
    else:  # starting up: give it a moment to create its window
        wait_and_focus(wait_s, finder, focuser)
    return True
