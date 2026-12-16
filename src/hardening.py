"""NTFS permission hardening for FlowMiner's sensitive files.

Restricts the API key, activity database, auth token, Chrome-extension token
mirror and reports folder to the current Windows user and SYSTEM only:

    icacls <path> /inheritance:r /grant:r "<DOMAIN\\user>:(F)" "*S-1-5-18:(F)"

(S-1-5-18 is the well-known SID of SYSTEM, which works on every Windows
display language.) Folders get ``(OI)(CI)F`` so new files inherit the same
ACL. Called at daemon startup, after saving the API key, and from
``scripts/install_autostart.ps1`` (via ``scripts/harden_permissions.ps1``).
"""
from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path

import appconfig

log = logging.getLogger("flowminer.hardening")

SYSTEM_SID = "*S-1-5-18"


def current_user() -> str:
    user = os.environ.get("USERNAME") or os.getlogin()
    domain = os.environ.get("USERDOMAIN")
    return f"{domain}\\{user}" if domain else user


def icacls_args(path: Path, user: str | None = None) -> list[str]:
    user = user or current_user()
    perm = "(OI)(CI)F" if path.is_dir() else "F"
    return ["icacls", str(path), "/inheritance:r",
            "/grant:r", f"{user}:{perm}", f"{SYSTEM_SID}:{perm}"]


def restrict_to_current_user(path: Path) -> bool:
    """Apply the user+SYSTEM-only ACL. Returns True on success (or if missing)."""
    path = Path(path)
    if not path.exists() or os.name != "nt":
        return True
    try:
        res = subprocess.run(icacls_args(path), capture_output=True, text=True, timeout=30,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired):
        log.exception("icacls failed for %s", path)
        return False
    if res.returncode != 0:
        log.warning("icacls %s -> %s %s", path, res.returncode, (res.stdout + res.stderr).strip()[:300])
        return False
    return True


def sensitive_paths() -> list[Path]:
    db = appconfig.db_path()
    return [
        appconfig.env_path(),
        db,
        db.with_name(db.name + "-wal"),
        db.with_name(db.name + "-shm"),
        appconfig.token_path(),
        appconfig.reports_dir(),
        appconfig.extension_config_path(),
    ]


def harden_all() -> dict[str, bool]:
    results = {}
    for p in sensitive_paths():
        if p.exists():
            results[str(p)] = restrict_to_current_user(p)
    log.info("Permission hardening: %d ok, %d failed",
             sum(results.values()), sum(not v for v in results.values()))
    return results


if __name__ == "__main__":
    for path, ok in harden_all().items():
        print(("OK    " if ok else "FAIL  ") + path)
