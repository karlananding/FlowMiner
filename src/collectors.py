"""OS / desktop-app collectors (Windows only).

Only safe, documented, out-of-process APIs are used:

* ``SetWinEventHook`` (WINEVENT_OUTOFCONTEXT) for EVENT_SYSTEM_FOREGROUND,
  EVENT_OBJECT_INVOKED and EVENT_OBJECT_FOCUS - these are accessibility
  events, NOT the low-level WH_KEYBOARD_LL / WH_MOUSE_LL input hooks.
* Windows UI Automation (``uiautomation``/``comtypes``) to name the element
  that was invoked or focused, on its own COM thread.
* ``AddClipboardFormatListener`` on a hidden message-only window.
* ``watchdog`` for file create / rename / move in the tracked folders.

Every collector calls ``sink(event_dict)`` and checks ``is_paused()`` first.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
import os
import queue
import threading
import time
from pathlib import Path
from typing import Callable

import psutil

log = logging.getLogger("flowminer.collect")

Sink = Callable[[dict], None]
Paused = Callable[[], bool]

user32 = ctypes.WinDLL("user32", use_last_error=True)

EVENT_SYSTEM_FOREGROUND = 0x0003
EVENT_OBJECT_FOCUS = 0x8005
EVENT_OBJECT_INVOKED = 0x8013
WINEVENT_OUTOFCONTEXT = 0x0000
WINEVENT_SKIPOWNPROCESS = 0x0002
WM_QUIT = 0x0012
WM_CLIPBOARDUPDATE = 0x031D
OBJID_CLIENT = -4

WinEventProc = ctypes.WINFUNCTYPE(None, wt.HANDLE, wt.DWORD, wt.HWND, wt.LONG, wt.LONG, wt.DWORD, wt.DWORD)
user32.SetWinEventHook.restype = wt.HANDLE
user32.SetWinEventHook.argtypes = [wt.DWORD, wt.DWORD, wt.HMODULE, WinEventProc, wt.DWORD, wt.DWORD, wt.DWORD]
user32.UnhookWinEvent.argtypes = [wt.HANDLE]
user32.GetWindowTextLengthW.argtypes = [wt.HWND]
user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
user32.GetForegroundWindow.restype = wt.HWND

_proc_cache: dict[int, str] = {}


def window_title(hwnd) -> str:
    n = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def window_pid(hwnd) -> int:
    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def process_name(pid: int) -> str:
    if pid in _proc_cache:
        return _proc_cache[pid]
    try:
        name = psutil.Process(pid).name()
    except (psutil.NoSuchProcess, psutil.AccessDenied, ValueError):
        name = ""
    if len(_proc_cache) > 2048:
        _proc_cache.clear()
    _proc_cache[pid] = name
    return name


def foreground_context() -> tuple[str, str]:
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return "", ""
    return process_name(window_pid(hwnd)), window_title(hwnd)


# ===================================================== WinEvent + UIA watcher
class WinEventWatcher:
    """Foreground switches + UIA element names for invoke / focus events."""

    UIA_FOCUS_TYPES = {"EditControl", "DocumentControl", "ComboBoxControl"}
    SKIP_UIA_APPS = {"chrome.exe"}  # the Chrome extension is more precise there

    def __init__(self, sink: Sink, is_paused: Paused):
        self.sink = sink
        self.is_paused = is_paused
        self._thread: threading.Thread | None = None
        self._thread_id = 0
        self._uia_q: queue.Queue = queue.Queue(maxsize=200)
        self._uia_thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._last_fg: tuple[str, str] | None = None
        self._last_focus_key: tuple | None = None
        self._own_pid = os.getpid()
        self._proc = WinEventProc(self._callback)  # keep a reference!

    # hook thread ------------------------------------------------------
    def _callback(self, hook, event, hwnd, id_object, id_child, thread, ms):
        try:
            if self.is_paused() or not hwnd:
                return
            if event == EVENT_SYSTEM_FOREGROUND:
                app = process_name(window_pid(hwnd))
                title = window_title(hwnd)
                if (app, title) == self._last_fg:
                    return
                self._last_fg = (app, title)
                self.sink({"source": "os", "event_type": "FOCUS_CHANGE", "app_name": app,
                           "window_title": title, "timestamp": time.time()})
            elif event in (EVENT_OBJECT_INVOKED, EVENT_OBJECT_FOCUS):
                try:
                    self._uia_q.put_nowait((event, hwnd, time.time()))
                except queue.Full:
                    pass
        except Exception:
            log.debug("winevent callback failed", exc_info=True)

    def _hook_loop(self) -> None:
        self._thread_id = ctypes.windll.kernel32.GetCurrentThreadId()
        flags = WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS
        hooks = [
            user32.SetWinEventHook(EVENT_SYSTEM_FOREGROUND, EVENT_SYSTEM_FOREGROUND, None, self._proc, 0, 0, flags),
            user32.SetWinEventHook(EVENT_OBJECT_FOCUS, EVENT_OBJECT_FOCUS, None, self._proc, 0, 0, flags),
            user32.SetWinEventHook(EVENT_OBJECT_INVOKED, EVENT_OBJECT_INVOKED, None, self._proc, 0, 0, flags),
        ]
        msg = wt.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        for h in hooks:
            if h:
                user32.UnhookWinEvent(h)

    # UIA worker -------------------------------------------------------
    def _uia_loop(self) -> None:
        import uiautomation as auto

        with auto.UIAutomationInitializerInThread():
            while not self._stop.is_set():
                try:
                    event, hwnd, ts = self._uia_q.get(timeout=0.5)
                except queue.Empty:
                    continue
                if self.is_paused():
                    continue
                try:
                    self._resolve(auto, event, hwnd, ts)
                except Exception:
                    log.debug("uia resolve failed", exc_info=True)

    def _resolve(self, auto, event, hwnd, ts) -> None:
        app = process_name(window_pid(hwnd))
        if not app or app.lower() in self.SKIP_UIA_APPS:
            return
        ctrl = auto.ControlFromCursor() if event == EVENT_OBJECT_INVOKED else auto.GetFocusedControl()
        if ctrl is None:
            return
        ctype = ctrl.ControlTypeName
        name = (ctrl.Name or "").strip()
        try:
            is_pw = bool(ctrl.GetPropertyValue(30019))  # UIA_IsPasswordPropertyId
        except Exception:
            is_pw = False
        top = ctrl.GetTopLevelControl()
        title = top.Name if top else window_title(hwnd)
        if event == EVENT_OBJECT_INVOKED:
            et = "UI_CLICK"
        else:
            if ctype not in self.UIA_FOCUS_TYPES:
                return
            key = (app, ctype, name)
            if key == self._last_focus_key:
                return
            self._last_focus_key = key
            et = "UI_FOCUS"
        self.sink({"source": "uia", "event_type": et, "app_name": app, "window_title": title,
                   "control_type": ctype, "element_name": name[:300], "is_password": is_pw,
                   "timestamp": ts})

    # public -----------------------------------------------------------
    def start(self) -> None:
        self._thread = threading.Thread(target=self._hook_loop, name="fm-winevent", daemon=True)
        self._thread.start()
        self._uia_thread = threading.Thread(target=self._uia_loop, name="fm-uia", daemon=True)
        self._uia_thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread_id:
            user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)


# ============================================================== clipboard
class ClipboardWatcher:
    """Hidden message-only window registered with AddClipboardFormatListener."""

    def __init__(self, sink: Sink, is_paused: Paused, url_context: Callable[[], str | None] = lambda: None):
        self.sink = sink
        self.is_paused = is_paused
        self.url_context = url_context
        self.hwnd = None
        self._last_sig: tuple | None = None
        self._last_at = 0.0
        self._thread: threading.Thread | None = None

    def _wndproc(self, hwnd, msg, wparam, lparam):
        import win32gui

        if msg == WM_CLIPBOARDUPDATE:
            if not self.is_paused():
                try:
                    self._on_copy()
                except Exception:
                    log.debug("clipboard read failed", exc_info=True)
            return 0
        if msg == 0x0010:  # WM_CLOSE
            user32.RemoveClipboardFormatListener(hwnd)
            win32gui.DestroyWindow(hwnd)
            win32gui.PostQuitMessage(0)
            return 0
        return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)

    def _on_copy(self) -> None:
        import win32clipboard
        import win32con

        owner_app = ""
        owner = user32.GetClipboardOwner()
        if owner:
            owner_app = process_name(window_pid(owner))
        fg_app, fg_title = foreground_context()
        app = owner_app or fg_app

        # Password managers mark secrets with these formats - honour them.
        excl = win32clipboard.RegisterClipboardFormat("ExcludeClipboardContentFromMonitorProcessing")
        hist = win32clipboard.RegisterClipboardFormat("CanIncludeInClipboardHistory")
        text, sensitive = None, False
        for _ in range(5):
            try:
                win32clipboard.OpenClipboard()
                break
            except Exception:
                time.sleep(0.05)
        else:
            return
        try:
            if win32clipboard.IsClipboardFormatAvailable(excl):
                sensitive = True
            elif win32clipboard.IsClipboardFormatAvailable(hist):
                try:
                    val = win32clipboard.GetClipboardData(hist)
                    sensitive = bool(val) and int.from_bytes(bytes(val)[:4], "little") == 0
                except Exception:
                    pass
            if not sensitive and win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                text = win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)
        finally:
            win32clipboard.CloseClipboard()
        if not text and not sensitive:
            return
        # One copy often fires several WM_CLIPBOARDUPDATEs (one per format set).
        sig = (app, hash(text), sensitive)
        if sig == self._last_sig and time.time() - self._last_at < 2.0:
            return
        self._last_sig, self._last_at = sig, time.time()
        url = self.url_context() if app.lower() == "chrome.exe" else None
        self.sink({"source": "clipboard", "event_type": "CLIPBOARD_COPY", "app_name": app,
                   "window_title": fg_title, "url": url, "text": text or "",
                   "is_password": sensitive, "timestamp": time.time()})

    def _loop(self) -> None:
        import win32api
        import win32gui

        wc = win32gui.WNDCLASS()
        wc.lpfnWndProc = self._wndproc
        wc.lpszClassName = "FlowMinerClipboardListener"
        wc.hInstance = win32api.GetModuleHandle(None)
        try:
            win32gui.RegisterClass(wc)
        except Exception:
            pass  # already registered
        self.hwnd = win32gui.CreateWindow(wc.lpszClassName, "FlowMiner", 0, 0, 0, 0, 0,
                                          -3, 0, wc.hInstance, None)  # HWND_MESSAGE = -3
        user32.AddClipboardFormatListener(self.hwnd)
        win32gui.PumpMessages()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="fm-clipboard", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self.hwnd:
            import win32gui

            win32gui.PostMessage(self.hwnd, 0x0010, 0, 0)


# ================================================================== files
IGNORED_SUFFIXES = (".tmp", ".crdownload", ".part", ".partial", ".download", ".lnk", ".ini", ".lock")


def _ignored(path: str) -> bool:
    name = os.path.basename(path).lower()
    return name.startswith(("~$", ".~", "~")) or name.endswith(IGNORED_SUFFIXES) or name == "thumbs.db"


class FileWatcher:
    def __init__(self, sink: Sink, is_paused: Paused, folders: list[str]):
        self.sink = sink
        self.is_paused = is_paused
        self.folders = [f for f in folders if os.path.isdir(f)]
        self.observer = None

    def _handler(self):
        from watchdog.events import FileSystemEventHandler

        outer = self

        class H(FileSystemEventHandler):
            def on_created(self, e):
                if e.is_directory or outer.is_paused() or _ignored(e.src_path):
                    return
                outer.sink({"source": "fs", "event_type": "FILE_CREATED", "app_name": "explorer.exe",
                            "element_name": os.path.basename(e.src_path), "text": e.src_path,
                            "timestamp": time.time()})

            def on_moved(self, e):
                if e.is_directory or outer.is_paused() or _ignored(e.dest_path):
                    return
                same_dir = os.path.dirname(e.src_path) == os.path.dirname(e.dest_path)
                outer.sink({"source": "fs", "event_type": "FILE_RENAMED" if same_dir else "FILE_MOVED",
                            "app_name": "explorer.exe", "element_name": os.path.basename(e.dest_path),
                            "text": f"{e.src_path} -> {e.dest_path}", "timestamp": time.time()})

        return H()

    def start(self) -> None:
        from watchdog.observers import Observer

        self.observer = Observer()
        handler = self._handler()
        for f in self.folders:
            self.observer.schedule(handler, f, recursive=True)
            log.info("Watching folder %s", f)
        self.observer.daemon = True
        self.observer.start()

    def stop(self) -> None:
        if self.observer:
            self.observer.stop()


def tracked_folders_exist(folders: list[str]) -> list[str]:
    return [str(Path(f)) for f in folders if Path(f).is_dir()]
