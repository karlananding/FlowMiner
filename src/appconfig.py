"""Shared paths, JSON config files and small helpers for FlowMiner.

All runtime data lives under ``<FLOWMINER_HOME>/data``. FLOWMINER_HOME is
resolved in this order:

1. the ``FLOWMINER_HOME`` environment variable (used by tests);
2. when frozen by PyInstaller, the folder holding the .exe (or its parent if
   the .exe sits in ``dist/``);
3. otherwise the repository root (parent of ``src/``).
"""
from __future__ import annotations

import json
import os
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

APP_NAME = "FlowMiner"
HTTP_HOST = "127.0.0.1"
HTTP_PORT = 18923
RETENTION_DAYS = 14
DEFAULT_FALLBACK_MODEL = "gemini-2.5-pro"

DEFAULT_BLACKLIST = [
    "League of Legends.exe",
    "LeagueClient.exe",
    "VALORANT-Win64-Shipping.exe",
]
# Not blacklisted on purpose: Riot Vanguard's tray app (vgtray.exe) runs all the time
# once Vanguard is installed, so listing it would pause logging permanently. The game
# executables above cover actual play sessions.


def _resolve_home() -> Path:
    env = os.environ.get("FLOWMINER_HOME")
    if env:
        return Path(env).resolve()
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        return exe_dir.parent if exe_dir.name.lower() == "dist" else exe_dir
    return Path(__file__).resolve().parent.parent


def home() -> Path:
    return _resolve_home()


def data_dir() -> Path:
    d = home() / "data"
    d.mkdir(parents=True, exist_ok=True)
    return d


def db_path() -> Path:
    return data_dir() / "activity_logs.db"


def state_path() -> Path:
    return data_dir() / "state.json"


def blacklist_path() -> Path:
    return data_dir() / "blacklist.json"


def config_path() -> Path:
    return data_dir() / "config.json"


def reports_dir() -> Path:
    d = data_dir() / "reports"
    d.mkdir(parents=True, exist_ok=True)
    return d


def scripts_out_dir() -> Path:
    d = data_dir() / "scripts"
    d.mkdir(parents=True, exist_ok=True)
    return d


def env_path() -> Path:
    return home() / ".env"


def log_path() -> Path:
    return data_dir() / "daemon.log"


# ---------------------------------------------------------------- JSON files
_json_lock = threading.Lock()


def _read_json(path: Path, default: Any) -> Any:
    try:
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return default


def _write_json(path: Path, data: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with _json_lock:
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(tmp, path)


def load_state() -> dict:
    data = _read_json(state_path(), {})
    return data if isinstance(data, dict) else {}


def save_state(state: dict) -> None:
    _write_json(state_path(), state)


def update_state(**changes: Any) -> dict:
    state = load_state()
    state.update(changes)
    save_state(state)
    return state


def load_blacklist() -> list[str]:
    """Return the process blacklist, creating the default file if missing."""
    path = blacklist_path()
    data = _read_json(path, None)
    if data is None:
        save_blacklist(DEFAULT_BLACKLIST)
        return list(DEFAULT_BLACKLIST)
    if isinstance(data, dict):
        data = data.get("processes", [])
    return [str(p).strip() for p in data if str(p).strip()]


def save_blacklist(processes: list[str]) -> None:
    clean = sorted({p.strip() for p in processes if p.strip()}, key=str.lower)
    _write_json(blacklist_path(), {"processes": clean})


def default_tracked_folders() -> list[str]:
    user = Path.home()
    return [str(user / n) for n in ("Downloads", "Desktop", "Documents")]


def load_config() -> dict:
    cfg = _read_json(config_path(), {})
    if not isinstance(cfg, dict):
        cfg = {}
    cfg.setdefault("tracked_folders", default_tracked_folders())
    cfg.setdefault("model_override", "")
    return cfg


def save_config(cfg: dict) -> None:
    _write_json(config_path(), cfg)


# ---------------------------------------------------------------- .env / key
def load_env() -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:  # pragma: no cover
        return
    load_dotenv(env_path(), override=True)


def get_api_key() -> str:
    load_env()
    return os.environ.get("GEMINI_API_KEY", "").strip()


def set_api_key(key: str) -> None:
    from dotenv import set_key

    path = env_path()
    path.touch(exist_ok=True)
    set_key(str(path), "GEMINI_API_KEY", key.strip(), quote_mode="never")
    os.environ["GEMINI_API_KEY"] = key.strip()


def iso_week_key(dt: datetime) -> str:
    y, w, _ = dt.isocalendar()
    return f"{y}-W{w:02d}"
