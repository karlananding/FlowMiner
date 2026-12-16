"""Auth token, extension config mirror, NTFS hardening and secret-window redaction."""
import os
import subprocess

import pytest

import appconfig
import hardening
from privacy import REDACTED, redact_text


# ------------------------------------------------------------- token
def test_token_created_once_and_reused():
    t1 = appconfig.get_or_create_token()
    assert len(t1) == 64 and int(t1, 16) >= 0
    assert appconfig.get_or_create_token() == t1
    assert appconfig.token_path().read_text().strip() == t1


def test_corrupt_token_is_regenerated():
    appconfig.token_path().write_text("short")
    assert len(appconfig.get_or_create_token()) == 64


def test_extension_config_mirror():
    assert appconfig.write_extension_config("ab" * 32) is None  # no extension folder yet
    appconfig.extension_dir().mkdir()
    path = appconfig.write_extension_config("ab" * 32)
    assert path and 'self.FLOWMINER_TOKEN = "' + "ab" * 32 + '";' in path.read_text()


def test_gitignore_excludes_secrets():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    text = open(os.path.join(root, ".gitignore"), encoding="utf-8").read()
    for entry in (".env", "data/*.db", "data/state.json", "data/auth_token.txt",
                  "chrome_extension/config.js", "data/reports/*"):
        assert entry in text.splitlines(), entry


# ------------------------------------------------------------ hardening
def test_icacls_args_shape(tmp_path):
    f = tmp_path / "x.txt"
    f.write_text("x")
    args = hardening.icacls_args(f, user="PC\\me")
    assert args == ["icacls", str(f), "/inheritance:r", "/grant:r", "PC\\me:F", "*S-1-5-18:F"]
    assert hardening.icacls_args(tmp_path, user="PC\\me")[-1] == "*S-1-5-18:(OI)(CI)F"


@pytest.mark.skipif(os.name != "nt", reason="NTFS only")
def test_restrict_to_current_user_real_acl(tmp_path):
    f = tmp_path / "secret.txt"
    f.write_text("x")
    assert hardening.restrict_to_current_user(f)
    out = subprocess.run(["icacls", str(f)], capture_output=True, text=True).stdout
    lines = [ln for ln in out.splitlines() if ":" in ln and "(" in ln]
    assert len(lines) == 2, out                       # exactly: current user + SYSTEM
    assert os.environ["USERNAME"].lower() in out.lower()
    assert "(I)" not in out                           # no inherited entries left
    assert f.read_text() == "x"                       # owner can still read


@pytest.mark.skipif(os.name != "nt", reason="NTFS only")
def test_harden_all_covers_sensitive_files():
    appconfig.env_path().write_text("GEMINI_API_KEY=x")
    appconfig.get_or_create_token()
    appconfig.db_path().write_bytes(b"")
    results = hardening.harden_all()
    for p in (appconfig.env_path(), appconfig.token_path(), appconfig.db_path(), appconfig.reports_dir()):
        assert results.get(str(p)) is True, p


# ------------------------------------------------------------ redaction
@pytest.mark.parametrize("title", [
    ".env - FlowMiner - Visual Studio Code",
    "credentials.json - Notepad",
    "AWS Credentials",
    "client_secret.json",
    "Keychain Access",
])
def test_secret_windows_fully_redacted(db, title):
    db.insert_event({"source": "clipboard", "event_type": "CLIPBOARD_COPY", "app_name": "Code.exe",
                     "window_title": title, "text": "GEMINI_API_KEY=whatever"})
    r = db.fetch_events()[0]
    assert r["redacted"] == 1 and r["window_title"] == REDACTED and r["text"] == REDACTED


def test_normal_window_not_redacted(db):
    db.insert_event({"source": "os", "event_type": "FOCUS_CHANGE", "app_name": "Code.exe",
                     "window_title": "daemon.py - FlowMiner - Visual Studio Code"})
    assert db.fetch_events()[0]["redacted"] == 0


@pytest.mark.parametrize("text,secret", [
    ("token eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0", "eyJzdWIi"),           # 2-segment JWT
    ("pat github_pat_11ABCDEFG0123456789_abcdef", "github_pat_11"),
    ("anthropic sk-ant-api03-abcdefghijklmnopqrstuvwx", "sk-ant"),
    ("key=AIza" + "B" * 35, "AIza"),
])
def test_expanded_token_patterns(text, secret):
    out, changed = redact_text(text)
    assert changed and secret not in out
