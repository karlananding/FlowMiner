"""Anti-cheat safety: pause every collector while a blacklisted game runs.

FlowMiner never installs WH_KEYBOARD_LL / WH_MOUSE_LL hooks. On top of that,
whenever a process from ``data/blacklist.json`` is running (League of Legends,
VALORANT, Vanguard tray, ...) UI Automation, clipboard and HTTP ingestion are
all paused until the process exits.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Iterable

import psutil

import appconfig

log = logging.getLogger("flowminer.guard")


def find_blacklisted(running: Iterable[str], blacklist: Iterable[str]) -> str | None:
    bl = {b.lower() for b in blacklist}
    for name in running:
        if name and name.lower() in bl:
            return name
    return None


def running_process_names() -> list[str]:
    names = []
    for p in psutil.process_iter(["name"]):
        try:
            if p.info.get("name"):
                names.append(p.info["name"])
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return names


class GameGuard:
    def __init__(self, interval_s: float = 3.0, on_change: Callable[[str | None], None] | None = None,
                 blacklist_loader: Callable[[], list[str]] = appconfig.load_blacklist,
                 process_lister: Callable[[], list[str]] = running_process_names):
        self.interval_s = interval_s
        self.on_change = on_change
        self._load = blacklist_loader
        self._list = process_lister
        self.detected: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._blacklist: list[str] = []
        self._bl_loaded_at = 0.0

    @property
    def active(self) -> bool:
        return self.detected is not None

    def check_once(self) -> str | None:
        if time.time() - self._bl_loaded_at > 30:
            self._blacklist = self._load()
            self._bl_loaded_at = time.time()
        found = find_blacklisted(self._list(), self._blacklist)
        if found != self.detected:
            log.info("Game guard: %s", f"PAUSED ({found} running)" if found else "resumed")
            self.detected = found
            if self.on_change:
                self.on_change(found)
        return found

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.check_once()
            except Exception:  # never let the guard die
                log.exception("game guard check failed")
            self._stop.wait(self.interval_s)

    def start(self) -> None:
        self.check_once()
        self._thread = threading.Thread(target=self._run, name="fm-guard", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
