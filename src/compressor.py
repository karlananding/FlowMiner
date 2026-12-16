"""Sessionizer and cross-week compressor.

Turns up to 14 days of raw events into a compact, chronological digest that
fits in one Gemini call (target 15k-45k tokens, hard cap ``max_tokens``):

1. collapse consecutive duplicate events (repeated focus on the same window,
   same tab re-activated, double clicks on the same element);
2. split the stream into sessions at idle gaps;
3. tag every session ``Week 1 (Days 1-7)`` or ``Week 2 (Days 8-14)``;
4. render each session as a numbered step chain with short text previews;
5. add cross-week aggregates (top apps, domains, app transitions and
   recurring 3-step chains with per-week counts) so the model can separate
   real habits from one-off noise;
6. shrink previews / steps until the digest is under budget.
"""
from __future__ import annotations

import re
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import urlsplit

DAY = 86_400
WEEK1 = "Week 1 (Days 1-7)"
WEEK2 = "Week 2 (Days 8-14)"
CHARS_PER_TOKEN = 4


@dataclass
class Session:
    start: float
    end: float
    week: str
    day_index: int  # 1..14
    events: list[dict] = field(default_factory=list)

    @property
    def minutes(self) -> float:
        return max(0.0, (self.end - self.start) / 60)

    @property
    def apps(self) -> list[str]:
        seen: list[str] = []
        for e in self.events:
            a = e.get("app_name") or ""
            if a and a not in seen:
                seen.append(a)
        return seen


@dataclass
class Digest:
    text: str
    est_tokens: int
    sessions: list[Session]
    stats: dict


# ------------------------------------------------------------------ helpers
def short_url(url: str | None) -> str:
    """host + path with numeric/hex ids normalized, e.g. linkedin.com/jobs/view/{id}."""
    if not url:
        return ""
    try:
        p = urlsplit(url)
    except ValueError:
        return url[:80]
    host = (p.hostname or "").removeprefix("www.")
    path = re.sub(r"/[0-9a-f]{8,}|/\d+", "/{id}", p.path or "")
    path = path.rstrip("/")
    return (host + path)[:90] if host else url[:90]


def week_label(ts: float, window_start: float) -> tuple[str, int]:
    day_index = int((ts - window_start) // DAY) + 1
    day_index = min(max(day_index, 1), 14)
    return (WEEK1 if day_index <= 7 else WEEK2), day_index


def _key(e: dict) -> tuple:
    return (e.get("event_type"), e.get("app_name"), e.get("window_title"),
            e.get("url"), e.get("element_name"), (e.get("text") or "")[:64])


def collapse_duplicates(events: list[dict], window_s: float = 5.0) -> list[dict]:
    """Drop consecutive duplicate events.

    * focus/tab events are dropped if identical to the previous focus/tab event
      (no matter how much time passed - nothing changed);
    * any other identical event within ``window_s`` seconds is dropped.
    """
    out: list[dict] = []
    last_focus: tuple | None = None
    focus_types = {"FOCUS_CHANGE", "CHROME_TAB_ACTIVATED", "CHROME_NAVIGATE"}
    for e in events:
        et = e.get("event_type")
        if et in focus_types:
            k = (e.get("app_name"), e.get("window_title"), short_url(e.get("url")))
            if k == last_focus:
                continue
            last_focus = k
        elif out and _key(out[-1]) == _key(e) and e["timestamp"] - out[-1]["timestamp"] <= window_s:
            continue
        out.append(e)
    return out


def sessionize(events: list[dict], window_start: float, idle_gap_min: float = 10) -> list[Session]:
    sessions: list[Session] = []
    cur: Session | None = None
    for e in events:
        ts = e["timestamp"]
        if cur is None or ts - cur.end > idle_gap_min * 60:
            wk, di = week_label(ts, window_start)
            cur = Session(start=ts, end=ts, week=wk, day_index=di)
            sessions.append(cur)
        cur.events.append(e)
        cur.end = ts
    return sessions


def _preview(text: str | None, n: int) -> str:
    if not text:
        return ""
    t = re.sub(r"\s+", " ", text).strip()
    return t if len(t) <= n else t[: n - 1] + "…"


def describe_step(e: dict, preview_chars: int = 120) -> str:
    et = e.get("event_type", "")
    app = (e.get("app_name") or "").removesuffix(".exe")
    title = _preview(e.get("window_title"), 70)
    url = short_url(e.get("url"))
    el = _preview(e.get("element_name"), 60)
    ctl = e.get("control_type") or ""
    text = e.get("text") or ""
    where = url or title
    if et == "FOCUS_CHANGE":
        return f"focus {app} — \"{title}\""
    if et in ("CHROME_TAB_ACTIVATED", "CHROME_NAVIGATE"):
        verb = "open" if et == "CHROME_NAVIGATE" else "tab"
        return f"Chrome {verb} {url} — \"{title}\""
    if et in ("UI_CLICK", "CHROME_CLICK"):
        return f"{app or 'Chrome'} click {ctl} '{el}' @ {where}"
    if et == "UI_FOCUS":
        return f"{app} focus {ctl} '{el}'"
    if et in ("CLIPBOARD_COPY", "CHROME_COPY"):
        src = url or app
        return f"copy {len(text)} chars from {src}: \"{_preview(text, preview_chars)}\""
    if et == "CHROME_FORM_SUBMIT":
        return f"Chrome submit form @ {url} fields={_preview(text, 80)}"
    if et.startswith("FILE_"):
        return f"{et.lower().replace('_', ' ')} {_preview(text or e.get('element_name'), 120)}"
    return f"{et} {app} {where} {_preview(text, 60)}".strip()


def step_signature(e: dict) -> str:
    """Coarse signature used to find repeating chains across weeks."""
    et = e.get("event_type", "")
    app = (e.get("app_name") or "").removesuffix(".exe").lower()
    url = short_url(e.get("url"))
    host = url.split("/")[0] if url else ""
    if et.startswith("CHROME") or host:
        return f"{et.replace('CHROME_', 'web:').lower()}@{host}"
    if et.startswith("FILE_"):
        return et.lower()
    return f"{et.lower()}@{app}"


# --------------------------------------------------------------- aggregates
def aggregates(sessions: list[Session]) -> dict:
    app_minutes: Counter = Counter()
    domains: Counter = Counter()
    transitions: dict[str, Counter] = {WEEK1: Counter(), WEEK2: Counter()}
    chains: dict[str, Counter] = {WEEK1: Counter(), WEEK2: Counter()}
    event_types: Counter = Counter()
    for s in sessions:
        evs = s.events
        for a, b in zip(evs, evs[1:]):
            gap = min(b["timestamp"] - a["timestamp"], 300)
            if a.get("app_name"):
                app_minutes[a["app_name"]] += gap / 60
        for e in evs:
            event_types[e.get("event_type")] += 1
            u = short_url(e.get("url"))
            if u:
                domains[u.split("/")[0]] += 1
        apps = [e.get("app_name") for e in evs if e.get("event_type") == "FOCUS_CHANGE" and e.get("app_name")]
        for a, b in zip(apps, apps[1:]):
            if a != b:
                transitions[s.week][f"{a} -> {b}"] += 1
        sigs = [step_signature(e) for e in evs]
        dedup = [x for i, x in enumerate(sigs) if i == 0 or x != sigs[i - 1]]
        for i in range(len(dedup) - 2):
            chains[s.week][" > ".join(dedup[i:i + 3])] += 1
    return {
        "app_minutes": app_minutes,
        "domains": domains,
        "transitions": transitions,
        "chains": chains,
        "event_types": event_types,
    }


def _cross_week_table(counters: dict[str, Counter], top: int) -> list[str]:
    total = counters[WEEK1] + counters[WEEK2]
    lines = []
    for k, n in total.most_common(top):
        lines.append(f"- {k} | total {n} (W1 {counters[WEEK1][k]}, W2 {counters[WEEK2][k]})")
    return lines


# ------------------------------------------------------------------ render
def render(sessions: list[Session], agg: dict, window_start: float, now: float,
           preview_chars: int, max_steps: int, top: int) -> str:
    fmt = "%Y-%m-%d %a %H:%M"
    out = [
        "# FlowMiner 14-day activity digest",
        f"Window: {datetime.fromtimestamp(window_start).strftime(fmt)} -> {datetime.fromtimestamp(now).strftime(fmt)}",
        f"{WEEK1} = oldest 7 days, {WEEK2} = most recent 7 days.",
        f"Sessions: {len(sessions)} (W1 {sum(s.week == WEEK1 for s in sessions)}, "
        f"W2 {sum(s.week == WEEK2 for s in sessions)}). Sensitive data is already redacted as [REDACTED_SENSITIVE].",
        "",
        "## Time by app (minutes, 14d)",
    ]
    out += [f"- {a}: {m:.0f}" for a, m in agg["app_minutes"].most_common(top)]
    out += ["", "## Top web locations (events)"]
    out += [f"- {d}: {n}" for d, n in agg["domains"].most_common(top)]
    out += ["", "## App switches across weeks"]
    out += _cross_week_table(agg["transitions"], top)
    out += ["", "## Recurring 3-step chains across weeks"]
    out += _cross_week_table(agg["chains"], top)
    out += ["", "## Chronological sessions"]
    for week in (WEEK1, WEEK2):
        out.append(f"### {week}")
        for s in (x for x in sessions if x.week == week):
            head = (f"[Day {s.day_index} {datetime.fromtimestamp(s.start).strftime(fmt)} "
                    f"{s.minutes:.0f}min] apps: {', '.join(a.removesuffix('.exe') for a in s.apps[:6])}")
            out.append(head)
            steps = s.events if len(s.events) <= max_steps else s.events[:max_steps]
            for i, e in enumerate(steps, 1):
                out.append(f"  {i}. {describe_step(e, preview_chars)}")
            if len(s.events) > max_steps:
                out.append(f"  … +{len(s.events) - max_steps} more steps")
    return "\n".join(out)


def build_digest(events: list[dict], now: float | None = None, days: int = 14,
                 max_tokens: int = 45_000) -> Digest:
    now = now or time.time()
    window_start = now - days * DAY
    events = sorted((e for e in events if e["timestamp"] >= window_start), key=lambda e: e["timestamp"])
    raw_count = len(events)
    events = collapse_duplicates(events)
    sessions = sessionize(events, window_start)
    agg = aggregates(sessions)

    # progressively tighter rendering until under budget
    budgets = [(240, 60, 25), (160, 40, 20), (100, 25, 15), (60, 15, 12), (40, 10, 10), (20, 6, 8)]
    text = ""
    for preview, steps, top in budgets:
        text = render(sessions, agg, window_start, now, preview, steps, top)
        if len(text) / CHARS_PER_TOKEN <= max_tokens:
            break
    if len(text) / CHARS_PER_TOKEN > max_tokens:
        text = text[: max_tokens * CHARS_PER_TOKEN] + "\n…[digest truncated to budget]"

    stats = {
        "raw_events": raw_count,
        "collapsed_events": len(events),
        "sessions": len(sessions),
        "week1_sessions": sum(s.week == WEEK1 for s in sessions),
        "week2_sessions": sum(s.week == WEEK2 for s in sessions),
        "apps": len(agg["app_minutes"]),
        "event_types": dict(agg["event_types"]),
    }
    return Digest(text=text, est_tokens=len(text) // CHARS_PER_TOKEN, sessions=sessions, stats=stats)
