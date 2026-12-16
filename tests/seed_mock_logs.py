"""Seed data/activity_logs.db with 14 days of realistic, multi-week patterns.

    python tests/seed_mock_logs.py            # append mock data
    python tests/seed_mock_logs.py --reset    # wipe the events table first

Patterns (recur in BOTH weeks so the analysis can tell habit from noise):
  1. Coursera transcript -> Gemini summary -> Notepad notes       (weekday evenings)
  2. LinkedIn job details -> Google Sheets job tracker            (~4x / week)
  3. Downloads invoice PDF -> rename -> move to Documents\\Invoices (~3x / week)
  4. Daily standup: Slack -> Jira board -> VS Code                 (weekday mornings)
Plus one-off noise and a few sensitive events that must be redacted.
"""
from __future__ import annotations

import argparse
import random
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from db import Database  # noqa: E402

COURSES = ["machine-learning", "python-data-analysis", "prompt-engineering", "cloud-computing"]
COMPANIES = ["Samsung SDS", "Naver", "Kakao", "Coupang", "Toss", "LG CNS", "Krafton", "Line Plus"]
ROLES = ["Data Analyst", "ML Engineer", "Automation Engineer", "Backend Developer", "BI Analyst"]
VENDORS = ["AWS", "Notion", "Adobe", "Figma", "GitHub", "Zoom"]

TRANSCRIPT = ("In this lecture we compare gradient descent variants. Batch gradient descent uses the "
              "full dataset per step, stochastic uses a single example, and mini-batch balances both. "
              "Learning-rate schedules such as cosine decay help convergence ...")


class Timeline:
    def __init__(self, start: datetime):
        self.t = start
        self.events: list[dict] = []

    def add(self, gap_s: float, **ev) -> None:
        self.t += timedelta(seconds=gap_s)
        ev["timestamp"] = self.t.timestamp()
        self.events.append(ev)

    def focus(self, gap, app, title):
        self.add(gap, source="os", event_type="FOCUS_CHANGE", app_name=app, window_title=title)

    def web(self, gap, url, title, kind="CHROME_NAVIGATE"):
        self.add(gap, source="chrome", event_type=kind, app_name="chrome.exe", url=url, window_title=title)

    def click(self, gap, url, label, role="button", title=""):
        self.add(gap, source="chrome", event_type="CHROME_CLICK", app_name="chrome.exe", url=url,
                 window_title=title, element_name=label, control_type=role)

    def copy(self, gap, text, app="chrome.exe", url=None, title=""):
        et = "CHROME_COPY" if app == "chrome.exe" and url else "CLIPBOARD_COPY"
        self.add(gap, source="chrome" if et == "CHROME_COPY" else "clipboard", event_type=et,
                 app_name=app, url=url, window_title=title, text=text)

    def ui(self, gap, app, title, ctl, name, et="UI_CLICK"):
        self.add(gap, source="uia", event_type=et, app_name=app, window_title=title,
                 control_type=ctl, element_name=name)

    def file(self, gap, et, name, text):
        self.add(gap, source="fs", event_type=et, app_name="explorer.exe", element_name=name, text=text)


def coursera_flow(tl: Timeline, rnd: random.Random) -> None:
    course = rnd.choice(COURSES)
    lec = rnd.randint(100000, 999999)
    url = f"https://www.coursera.org/learn/{course}/lecture/{lec}/gradient-descent"
    tl.focus(5, "chrome.exe", "Coursera | Online Courses - Google Chrome")
    tl.web(3, url, f"Gradient Descent | {course} | Coursera")
    tl.click(rnd.randint(300, 900), url, "Transcript", "tab")
    tl.copy(20, TRANSCRIPT + f" (lecture {lec})", url=url)
    tl.web(6, "https://gemini.google.com/app", "Gemini", "CHROME_TAB_ACTIVATED")
    tl.click(8, "https://gemini.google.com/app", "Send message")
    tl.copy(rnd.randint(25, 60), "Summary: 1) Batch GD = full data 2) SGD = one sample 3) Mini-batch = "
            "compromise. Key takeaway: use cosine LR decay.", url="https://gemini.google.com/app")
    tl.focus(4, "notepad.exe", f"{course}_notes.txt - Notepad")
    tl.ui(2, "notepad.exe", f"{course}_notes.txt - Notepad", "DocumentControl", "Text editor", "UI_FOCUS")
    tl.ui(30, "notepad.exe", f"{course}_notes.txt - Notepad", "MenuItemControl", "Save")


def linkedin_flow(tl: Timeline, rnd: random.Random) -> None:
    jid = rnd.randint(3_900_000_000, 4_100_000_000)
    company, role = rnd.choice(COMPANIES), rnd.choice(ROLES)
    url = f"https://www.linkedin.com/jobs/view/{jid}/"
    sheet = "https://docs.google.com/spreadsheets/d/1AbCdEfGhIjKlMnOp/edit#gid=0"
    tl.focus(5, "chrome.exe", "LinkedIn - Google Chrome")
    tl.web(3, url, f"{role} | {company} | LinkedIn")
    tl.click(rnd.randint(20, 90), url, "See more", "button")
    tl.copy(10, f"{role}", url=url)
    tl.web(4, sheet, "Job Tracker 2026 - Google Sheets", "CHROME_TAB_ACTIVATED")
    tl.click(3, sheet, "A42", "gridcell")
    tl.web(5, url, f"{role} | {company} | LinkedIn", "CHROME_TAB_ACTIVATED")
    tl.copy(6, company, url=url)
    tl.web(4, sheet, "Job Tracker 2026 - Google Sheets", "CHROME_TAB_ACTIVATED")
    tl.click(3, sheet, "B42", "gridcell")
    tl.web(5, url, f"{role} | {company} | LinkedIn", "CHROME_TAB_ACTIVATED")
    tl.copy(6, url, url=url)
    tl.web(4, sheet, "Job Tracker 2026 - Google Sheets", "CHROME_TAB_ACTIVATED")
    tl.click(3, sheet, "C42", "gridcell")


def invoice_flow(tl: Timeline, rnd: random.Random, docs: str, dl: str) -> None:
    vendor = rnd.choice(VENDORS)
    num = rnd.randint(10000, 99999)
    raw = f"Invoice_{num}.pdf"
    nice = f"{tl.t:%Y-%m}_{vendor}_Invoice_{num}.pdf"
    tl.web(5, f"https://billing.{vendor.lower()}.com/invoices", f"{vendor} Billing", "CHROME_NAVIGATE")
    tl.click(15, f"https://billing.{vendor.lower()}.com/invoices", "Download PDF", "a")
    tl.file(4, "FILE_CREATED", raw, f"{dl}\\{raw}")
    tl.focus(6, "explorer.exe", "Downloads - File Explorer")
    tl.ui(5, "explorer.exe", "Downloads - File Explorer", "MenuItemControl", "Rename")
    tl.file(25, "FILE_RENAMED", nice, f"{dl}\\{raw} -> {dl}\\{nice}")
    tl.file(10, "FILE_MOVED", nice, f"{dl}\\{nice} -> {docs}\\Invoices\\{nice}")


def standup_flow(tl: Timeline, rnd: random.Random) -> None:
    tl.focus(5, "slack.exe", "#team-standup - Slack")
    tl.ui(20, "slack.exe", "#team-standup - Slack", "EditControl", "Message #team-standup", "UI_FOCUS")
    tl.web(60, "https://acme.atlassian.net/jira/software/projects/FM/boards/1", "FM board - Jira")
    tl.click(15, "https://acme.atlassian.net/jira/software/projects/FM/boards/1", "In Progress", "button")
    tl.focus(30, "Code.exe", "daemon.py - FlowMiner - Visual Studio Code")
    tl.ui(rnd.randint(600, 1800), "Code.exe", "daemon.py - FlowMiner - Visual Studio Code", "ButtonControl", "Run Python File")


def noise(tl: Timeline, rnd: random.Random) -> None:
    choice = rnd.random()
    if choice < 0.3:
        tl.web(5, "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "Lo-fi beats - YouTube")
    elif choice < 0.5:
        tl.focus(5, "Spotify.exe", "Spotify Premium")
    elif choice < 0.7:
        tl.web(5, "https://news.ycombinator.com/", "Hacker News")
        tl.click(20, "https://news.ycombinator.com/", "comments", "a")
    else:
        tl.focus(5, "KakaoTalk.exe", "KakaoTalk")


def sensitive(tl: Timeline) -> None:
    """These must come out redacted in the DB."""
    tl.web(5, "https://www.kbstar.com/quics?page=login", "KB Bank Login")
    tl.copy(10, "Card 4111 1111 1111 1111 exp 12/29", url="https://www.kbstar.com/quics?page=login")
    tl.focus(5, "1Password.exe", "1Password - Personal Vault")
    tl.copy(4, "hunter2-super-secret", app="1Password.exe", title="1Password - Personal Vault")
    tl.copy(30, "export GEMINI_API_KEY=AIzaSyA1234567890abcdefghijklmnopqrstuv", app="WindowsTerminal.exe",
            title="PowerShell")


def build(now: datetime, seed: int = 42) -> list[dict]:
    rnd = random.Random(seed)
    home = Path.home()
    docs, dl = str(home / "Documents"), str(home / "Downloads")
    events: list[dict] = []
    start_day = (now - timedelta(days=13)).replace(hour=0, minute=0, second=0, microsecond=0)
    for d in range(14):
        day = start_day + timedelta(days=d)
        weekday = day.weekday() < 5
        blocks: list[tuple[datetime, callable]] = []
        if weekday:
            blocks.append((day.replace(hour=9, minute=rnd.randint(0, 20)), lambda tl: standup_flow(tl, rnd)))
            blocks.append((day.replace(hour=20, minute=rnd.randint(0, 40)), lambda tl: coursera_flow(tl, rnd)))
        if rnd.random() < 0.6:
            blocks.append((day.replace(hour=11, minute=rnd.randint(0, 50)), lambda tl: linkedin_flow(tl, rnd)))
            blocks.append((day.replace(hour=11, minute=rnd.randint(51, 59)), lambda tl: linkedin_flow(tl, rnd)))
        if rnd.random() < 0.45:
            blocks.append((day.replace(hour=14, minute=rnd.randint(0, 50)), lambda tl: invoice_flow(tl, rnd, docs, dl)))
        for h in (13, 16, 22):
            if rnd.random() < 0.5:
                blocks.append((day.replace(hour=h, minute=rnd.randint(0, 50)), lambda tl: noise(tl, rnd)))
        if d in (3, 10):
            blocks.append((day.replace(hour=18, minute=5), sensitive))
        for at, fn in sorted(blocks, key=lambda b: b[0]):
            tl = Timeline(at)
            fn(tl)
            events.extend(tl.events)
    cutoff = now.timestamp()
    return [e for e in events if e["timestamp"] <= cutoff]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--reset", action="store_true", help="delete existing events first")
    ap.add_argument("--db", help="database path (default data/activity_logs.db)")
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()
    with Database(args.db) as db:
        if args.reset:
            with db._lock:
                db.conn.execute("DELETE FROM events")
                db.conn.commit()
        n = db.insert_many(build(datetime.now(), args.seed))
        redacted = db.conn.execute("SELECT COUNT(*) FROM events WHERE redacted=1").fetchone()[0]
        print(f"Seeded {n} events into {db.path} ({redacted} redacted). Total now: {db.count()}")


if __name__ == "__main__":
    t0 = time.time()
    main()
    print(f"done in {time.time() - t0:.1f}s")
