from datetime import datetime

from compressor import (WEEK1, WEEK2, build_digest, collapse_duplicates, sessionize, short_url,
                        week_label)
import seed_mock_logs


def ev(ts, et="FOCUS_CHANGE", **kw):
    return {"timestamp": ts, "event_type": et, **kw}


def test_collapse_duplicate_focus():
    events = [
        ev(0, app_name="a.exe", window_title="A"),
        ev(30, app_name="a.exe", window_title="A"),       # duplicate focus -> dropped
        ev(60, app_name="b.exe", window_title="B"),
        ev(90, app_name="a.exe", window_title="A"),       # real switch back -> kept
        ev(91, "UI_CLICK", app_name="a.exe", element_name="Save"),
        ev(92, "UI_CLICK", app_name="a.exe", element_name="Save"),  # double click -> dropped
        ev(200, "UI_CLICK", app_name="a.exe", element_name="Save"),  # later -> kept
    ]
    out = collapse_duplicates(events)
    assert [e["timestamp"] for e in out] == [0, 60, 90, 91, 200]


def test_sessionize_splits_on_idle_and_tags_weeks():
    start = 1_000_000.0
    events = [ev(start + 60), ev(start + 120), ev(start + 120 + 11 * 60),  # gap > 10 min
              ev(start + 9 * 86400)]
    sessions = sessionize(events, window_start=start)
    assert len(sessions) == 3
    assert sessions[0].week == WEEK1 and sessions[0].day_index == 1
    assert sessions[2].week == WEEK2 and sessions[2].day_index == 10


def test_week_label_bounds():
    assert week_label(0, 0) == (WEEK1, 1)
    assert week_label(6.99 * 86400, 0) == (WEEK1, 7)
    assert week_label(7 * 86400, 0) == (WEEK2, 8)
    assert week_label(20 * 86400, 0) == (WEEK2, 14)


def test_short_url_normalizes_ids():
    assert short_url("https://www.linkedin.com/jobs/view/4012345678/?x=1") == "linkedin.com/jobs/view/{id}"


def test_digest_on_mock_data_is_cross_week_and_in_budget():
    now = datetime.now()
    events = seed_mock_logs.build(now)
    d = build_digest(events, now=now.timestamp())
    assert d.stats["week1_sessions"] > 5 and d.stats["week2_sessions"] > 5
    assert d.stats["collapsed_events"] < d.stats["raw_events"]
    assert WEEK1 in d.text and WEEK2 in d.text
    assert "coursera.org" in d.text and "linkedin.com/jobs/view/{id}" in d.text
    assert "file renamed" in d.text
    assert d.est_tokens <= 45_000
    # recurring chains appear with per-week counts
    assert "(W1 " in d.text and "W2 " in d.text


def test_digest_respects_tight_budget():
    now = datetime.now()
    d = build_digest(seed_mock_logs.build(now), now=now.timestamp(), max_tokens=3_000)
    assert d.est_tokens <= 3_000 + 20
