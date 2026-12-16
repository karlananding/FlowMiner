"""FlowMiner background daemon (system tray, no windows).

Starts: game guard, foreground/UIA watcher, clipboard listener, folder
watcher, the 127.0.0.1:18923 Chrome ingestion server, and a 60-second
scheduler that handles the Monday 08:00 weekly trigger, wake-from-sleep
detection and the 24-hour retention purge.

Dev:   python src/daemon.py          (use pythonw to hide the console)
Build: scripts/build.ps1 -> dist/FlowMinerDaemon.exe
"""
from __future__ import annotations

import logging
import logging.handlers
import os
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import appconfig
from analyzer import weekly_trigger_due
from db import Database
from game_guard import GameGuard
from local_server import IngestServer

log = logging.getLogger("flowminer")

SCHEDULER_TICK_S = 60
WAKE_GAP_S = 150          # a tick arriving this late means the PC slept
RELAUNCH_COOLDOWN_S = 6 * 3600
MAINTENANCE_EVERY_S = 24 * 3600


def setup_logging() -> None:
    handler = logging.handlers.RotatingFileHandler(appconfig.log_path(), maxBytes=1_000_000,
                                                   backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    if sys.stderr and not getattr(sys, "frozen", False):
        root.addHandler(logging.StreamHandler())


def dashboard_command(*args: str) -> list[str]:
    """Frozen: sibling FlowMinerDashboard.exe. Dev: (pythonw) src/dashboard.py."""
    if getattr(sys, "frozen", False):
        return [str(Path(sys.executable).with_name("FlowMinerDashboard.exe")), *args]
    py = Path(sys.executable)
    pyw = py.with_name("pythonw.exe")
    return [str(pyw if pyw.exists() else py), str(Path(__file__).with_name("dashboard.py")), *args]


def launch_dashboard(*args: str) -> None:
    """Focus (and pass the request to) a running dashboard; spawn one only if none exists."""
    import singleton

    action = singleton.action_from_args("--auto-analyze" in args, "--analyze-now" in args)
    try:
        if singleton.focus_or_signal_running_dashboard(action):
            log.info("Dashboard already running - focused it (request: %s)", action)
            return
    except Exception:
        log.exception("Could not check for a running dashboard; launching a new one")
    cmd = dashboard_command(*args)
    log.info("Launching dashboard: %s", " ".join(cmd))
    singleton.allow_foreground_for_others()
    try:
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        subprocess.Popen(cmd, cwd=str(appconfig.home()), creationflags=flags, close_fds=True)
    except OSError:
        log.exception("Could not launch dashboard")


class FlowMinerDaemon:
    def __init__(self):
        self.db = Database()
        self.manual_pause = False
        self.last_chrome_url: str | None = None
        self.guard = GameGuard(on_change=self._on_guard_change)
        self.collectors: list = []
        self.http: IngestServer | None = None
        self.token = ""
        self.icon = None
        self._stop = threading.Event()
        self._last_tick = time.time()
        self._last_maintenance = 0.0
        self._events_written = 0

    # ------------------------------------------------------------ state
    def is_paused(self) -> bool:
        return self.manual_pause or self.guard.active

    def status_text(self) -> str:
        if self.guard.active:
            return f"Paused: {self.guard.detected} running"
        if self.manual_pause:
            return "Paused by user"
        return f"Logging ({self._events_written} events this session)"

    def sink(self, event: dict) -> None:
        if self.is_paused():
            return
        if event.get("source") == "chrome" and event.get("url"):
            self.last_chrome_url = event["url"]
        try:
            self.db.insert_event(event)
            self._events_written += 1
        except Exception:
            log.exception("insert failed")

    def _on_guard_change(self, found: str | None) -> None:
        self._refresh_icon()

    # ------------------------------------------------------- collectors
    def start_collectors(self) -> None:
        from collectors import ClipboardWatcher, FileWatcher, WinEventWatcher

        cfg = appconfig.load_config()
        self.collectors = [
            WinEventWatcher(self.sink, self.is_paused),
            ClipboardWatcher(self.sink, self.is_paused, url_context=lambda: self.last_chrome_url),
            FileWatcher(self.sink, self.is_paused, cfg.get("tracked_folders", [])),
        ]
        for c in self.collectors:
            try:
                c.start()
            except Exception:
                log.exception("collector %s failed to start", type(c).__name__)
        self.http = IngestServer(self.sink, self.is_paused, token=self.token)
        try:
            self.http.start()
        except OSError:
            log.exception("Port %s busy - Chrome ingestion disabled", appconfig.HTTP_PORT)
            self.http = None

    # -------------------------------------------------------- scheduler
    def scheduler_tick(self, now: datetime | None = None) -> None:
        now = now or datetime.now()
        t = now.timestamp()
        if t - self._last_tick > WAKE_GAP_S:
            log.info("Wake from sleep detected (gap %.0fs)", t - self._last_tick)
        self._last_tick = t

        if t - self._last_maintenance >= MAINTENANCE_EVERY_S:
            self._last_maintenance = t
            try:
                log.info("Retention maintenance: %s", self.db.maintenance())
            except Exception:
                log.exception("maintenance failed")

        state = appconfig.load_state()
        if weekly_trigger_due(now, state):
            week = appconfig.iso_week_key(now)
            last = state.get("last_auto_launch", {})
            if last.get("week") == week and t - float(last.get("at", 0)) < RELAUNCH_COOLDOWN_S:
                return
            appconfig.update_state(last_auto_launch={"week": week, "at": t})
            log.info("Weekly trigger due for %s - launching auto analysis", week)
            launch_dashboard("--auto-analyze")

    def _scheduler_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.scheduler_tick()
            except Exception:
                log.exception("scheduler tick failed")
            self._stop.wait(SCHEDULER_TICK_S)

    # -------------------------------------------------------------- tray
    def _icon_image(self):
        from PIL import Image, ImageDraw

        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        color = (148, 163, 184) if self.is_paused() else (37, 99, 235)
        d.rounded_rectangle((2, 2, 62, 62), radius=14, fill=color)
        # three ascending "flow" bars
        for i, h in enumerate((18, 30, 42)):
            x = 14 + i * 13
            d.rounded_rectangle((x, 52 - h, x + 9, 52), radius=3, fill=(255, 255, 255))
        return img

    def _refresh_icon(self) -> None:
        if self.icon:
            self.icon.icon = self._icon_image()
            self.icon.title = f"FlowMiner - {self.status_text()}"
            self.icon.update_menu()

    def _toggle_pause(self, icon=None, item=None) -> None:
        self.manual_pause = not self.manual_pause
        log.info("Manual pause -> %s", self.manual_pause)
        self._refresh_icon()

    def _exit(self, icon=None, item=None) -> None:
        self.shutdown()

    def run_tray(self) -> None:
        import pystray
        from pystray import Menu, MenuItem as Item

        menu = Menu(
            Item(lambda _i: self.status_text(), None, enabled=False),
            Menu.SEPARATOR,
            Item("Pause / Resume Logging", self._toggle_pause, checked=lambda _i: self.manual_pause),
            Item("Open Dashboard", lambda: launch_dashboard(), default=True),
            Item("Analyze Now (Past 14 Days)", lambda: launch_dashboard("--analyze-now")),
            Menu.SEPARATOR,
            Item("Exit", self._exit),
        )
        self.icon = pystray.Icon("FlowMiner", self._icon_image(), "FlowMiner", menu)
        self.icon.run()

    # --------------------------------------------------------- lifecycle
    def start(self) -> None:
        log.info("FlowMiner daemon starting (data: %s)", appconfig.data_dir())
        appconfig.load_blacklist()  # create default file if missing
        self.token = appconfig.get_or_create_token()
        cfg_js = appconfig.write_extension_config(self.token)
        log.info("Local auth token ready%s", f"; mirrored to {cfg_js}" if cfg_js else
                 " (chrome_extension folder not found - copy data/auth_token.txt into config.js manually)")
        try:
            import hardening

            hardening.harden_all()
        except Exception:
            log.exception("permission hardening failed")
        self._last_maintenance = time.time()
        log.info("Startup retention maintenance: %s", self.db.maintenance())
        self.guard.start()
        self.start_collectors()
        threading.Thread(target=self._scheduler_loop, name="fm-scheduler", daemon=True).start()

    def shutdown(self) -> None:
        log.info("FlowMiner daemon exiting")
        self._stop.set()
        self.guard.stop()
        for c in self.collectors:
            try:
                c.stop()
            except Exception:
                pass
        if self.http:
            self.http.stop()
        if self.icon:
            self.icon.stop()
        self.db.close()


def single_instance() -> object | None:
    """Named mutex so autostart + manual launch never run two daemons."""
    try:
        import win32api
        import win32event
        import winerror

        mutex = win32event.CreateMutex(None, False, "Local\\FlowMinerDaemon")
        if win32api.GetLastError() == winerror.ERROR_ALREADY_EXISTS:
            return None
        return mutex
    except ImportError:
        return object()


def main() -> None:
    setup_logging()
    mutex = single_instance()
    if mutex is None:
        log.info("Another FlowMiner daemon is already running - exiting.")
        return
    os.chdir(appconfig.home())
    daemon = FlowMinerDaemon()
    daemon.start()
    try:
        daemon.run_tray()
    finally:
        if not daemon._stop.is_set():
            daemon.shutdown()


if __name__ == "__main__":
    main()
