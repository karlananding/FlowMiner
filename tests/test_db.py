import time

from privacy import REDACTED, is_sensitive_url, redact_text, sanitize_event


def test_insert_and_fetch(db):
    db.insert_event({"source": "os", "event_type": "FOCUS_CHANGE", "app_name": "notepad.exe",
                     "window_title": "notes.txt - Notepad"})
    rows = db.fetch_events()
    assert len(rows) == 1
    assert rows[0]["app_name"] == "notepad.exe"
    assert rows[0]["redacted"] == 0


def test_password_control_is_redacted(db):
    db.insert_event({"source": "chrome", "event_type": "CHROME_CLICK", "url": "https://example.com/account",
                     "element_name": "my-password", "input_type": "password", "text": "hunter2"})
    db.insert_event({"source": "uia", "event_type": "UI_FOCUS", "app_name": "app.exe",
                     "control_type": "EditControl", "element_name": "Password", "is_password": True,
                     "window_title": "Sign in"})
    for r in db.fetch_events():
        assert r["redacted"] == 1
        assert "hunter2" not in str(r)
        assert r["element_name"] == REDACTED


def test_password_manager_is_redacted(db):
    db.insert_event({"source": "clipboard", "event_type": "CLIPBOARD_COPY", "app_name": "Bitwarden.exe",
                     "window_title": "Bitwarden", "text": "correct horse battery staple"})
    r = db.fetch_events()[0]
    assert r["text"] == REDACTED and r["window_title"] == REDACTED and r["redacted"] == 1


def test_sensitive_domain_keeps_only_host(db):
    db.insert_event({"source": "chrome", "event_type": "CHROME_NAVIGATE",
                     "url": "https://www.chase.com/personal/accounts/12345?acct=99", "window_title": "Chase"})
    r = db.fetch_events()[0]
    assert r["url"] == "https://www.chase.com/" + REDACTED
    assert r["window_title"] == REDACTED


def test_inline_patterns_are_redacted():
    cases = {
        "card 4111 1111 1111 1111 ok": "4111",
        "ssn 123-45-6789": "123-45-6789",
        "key AIzaSyA1234567890abcdefghijklmnopqrstuv": "AIzaSy",
        "openai sk-proj-abcdefghijklmnopqrstuvwxyz123456": "sk-proj",
        "gh ghp_abcdefghijklmnopqrstuvwxyz0123456789": "ghp_",
        "aws AKIAIOSFODNN7EXAMPLE": "AKIA",
        "password=SuperSecret99": "SuperSecret99",
        "Authorization: Bearer abcdefghijklmnopqrstuvwxyz.123": "abcdefghijklmnop",
        "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U": "eyJhbGci",
        "rrn 900101-1234567": "900101-1234567",
    }
    for text, secret in cases.items():
        out, changed = redact_text(text)
        assert changed, text
        assert secret not in out, out
        assert REDACTED in out


def test_non_card_numbers_survive():
    out, changed = redact_text("order 1234 5678 9012 3456 shipped")  # fails Luhn
    assert not changed and "1234 5678" in out


def test_url_query_secrets_scrubbed():
    ev = sanitize_event({"url": "https://example.com/cb?code=abc123&page=2&access_token=xyz#frag"})
    assert "abc123" not in ev["url"] and "xyz" not in ev["url"] and "page=2" in ev["url"]
    assert ev["redacted"] == 1


def test_sensitive_url_detection():
    assert is_sensitive_url("https://accounts.google.com/signin")
    assert is_sensitive_url("https://obank.kbstar.com/quics")
    assert is_sensitive_url("https://mybank.example.com/")
    assert is_sensitive_url("https://github.com/login")
    assert not is_sensitive_url("https://www.linkedin.com/jobs/view/123")
    assert not is_sensitive_url("https://www.coursera.org/learn/ml")


def test_14_day_purge(db):
    now = time.time()
    db.insert_many([
        {"event_type": "OLD", "timestamp": now - 15 * 86400},
        {"event_type": "EDGE_OLD", "timestamp": now - 14 * 86400 - 5},
        {"event_type": "KEEP", "timestamp": now - 13 * 86400},
        {"event_type": "NEW", "timestamp": now},
    ])
    deleted = db.purge_older_than(14, now=now)
    assert deleted == 2
    assert {r["event_type"] for r in db.fetch_events()} == {"KEEP", "NEW"}


def test_maintenance_vacuums_weekly(db):
    first = db.maintenance()
    assert first["vacuumed"] is True
    second = db.maintenance()
    assert second["vacuumed"] is False
    assert db.get_meta("last_purge")


def test_stats_caps_idle_gaps(db):
    now = time.time()
    db.insert_many([
        {"event_type": "A", "app_name": "a.exe", "timestamp": now - 7200},
        {"event_type": "B", "app_name": "b.exe", "timestamp": now - 7140},  # 60 s
        {"event_type": "C", "app_name": "b.exe", "timestamp": now},         # idle gap capped at 300 s
    ])
    s = db.stats(now=now)
    assert s["active_apps"] == 2
    assert s["logged_hours"] == round(360 / 3600, 1)
