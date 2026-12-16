"""Weekly trigger + Gemini reasoning with Google Search grounding.

* :func:`weekly_trigger_due` - the Monday 08:00 rule.
* :func:`select_model` - newest ``gemini-*-pro`` model from ``client.models.list()``.
* :func:`run_analysis` - compress 14 days, call Gemini once with the
  ``google_search`` tool, parse the JSON report and save it to
  ``data/reports/report_<ISO_WEEK>.json``.

CLI (dev):  ``python src/analyzer.py --dry-run``  prints the digest only.
            ``python src/analyzer.py``            runs the full analysis.
"""
from __future__ import annotations

import argparse
import json
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

import appconfig
from compressor import build_digest
from db import Database

# ------------------------------------------------------------ weekly trigger


def week_monday_8am(now: datetime) -> datetime:
    monday = now - timedelta(days=now.isoweekday() - 1)
    return monday.replace(hour=8, minute=0, second=0, microsecond=0)


def weekly_trigger_due(now: datetime, state: dict) -> bool:
    """True when Monday 08:00 of the current ISO week has passed AND this
    ISO week has not been analyzed yet (covers first boot on Tue/Wed/...)."""
    return now >= week_monday_8am(now) and state.get("last_weekly_analysis_week") != appconfig.iso_week_key(now)


def mark_weekly_done(now: datetime | None = None) -> str:
    key = appconfig.iso_week_key(now or datetime.now())
    appconfig.update_state(last_weekly_analysis_week=key, last_weekly_analysis_at=datetime.now().isoformat(timespec="seconds"))
    return key


# ----------------------------------------------------------- model selection
# Priority favours maximum reasoning over speed:
#   tier 3: gemini-4+ "carbon" (flagship reasoning, native Search grounding)
#   tier 2: gemini-4+ "neon"
#   tier 1: gemini-4+ "hydrogen" or any gemini-*-pro, newest version first
_MODEL_RE = re.compile(
    r"^gemini-(?P<ver>\d+(?:\.\d+)?)-(?P<family>carbon|neon|hydrogen|pro)(?P<suffix>(?:-[a-z0-9.]+)*)$"
)
FAMILY_TIER = {"carbon": 3, "neon": 2, "hydrogen": 1, "pro": 1}
MIN_NAMED_FAMILY_VERSION = (4, 0)  # carbon / neon / hydrogen count only from Gemini 4 on
_EXCLUDE = ("tts", "image", "vision", "embedding", "audio", "live", "computer-use", "customtools", "native")


def _model_rank(name: str) -> tuple | None:
    """Sort key for a model id, or None when it is not an eligible reasoning model."""
    short = name.split("/")[-1]
    m = _MODEL_RE.match(short)
    if not m or any(x in short for x in _EXCLUDE):
        return None
    ver = tuple(int(p) for p in m.group("ver").split("."))
    ver = ver + (0,) * (2 - len(ver))
    family = m.group("family")
    if family != "pro" and ver < MIN_NAMED_FAMILY_VERSION:
        return None
    suffix = m.group("suffix")
    stable = 0 if ("preview" in suffix or "exp" in suffix) else 1
    dated = re.findall(r"\d{2}-\d{2}|\d{3,}", suffix)
    return (FAMILY_TIER[family], ver, stable, dated[-1] if dated else "", short)


def uses_high_thinking(model: str) -> bool:
    """Carbon-family models run with thinking_level=high."""
    return "-carbon" in model.split("/")[-1]


def thinking_config(model: str):
    """ThinkingConfig(thinking_level='high') for carbon models, else None."""
    if not uses_high_thinking(model):
        return None
    from google.genai import types

    return types.ThinkingConfig(thinking_level="high")


def pick_best_model(names: list[str]) -> str | None:
    ranked = [(r, n.split("/")[-1]) for n in names if (r := _model_rank(n))]
    if not ranked:
        return None
    ranked.sort(reverse=True)
    return ranked[0][1]


pick_newest_pro = pick_best_model  # backwards-compatible name


def select_model(client: Any = None, override: str | None = None) -> str:
    """Resolve the model: Settings override > gemini-4 carbon > neon > hydrogen / newest Pro > fallback."""
    override = (override if override is not None else appconfig.load_config().get("model_override", "")).strip()
    if override:
        return override
    if client is None:
        return appconfig.DEFAULT_FALLBACK_MODEL
    try:
        names = []
        for m in client.models.list():
            actions = getattr(m, "supported_actions", None) or []
            if actions and "generateContent" not in actions:
                continue
            names.append(getattr(m, "name", "") or "")
        best = pick_best_model(names)
    except Exception:
        best = None
    return best or appconfig.DEFAULT_FALLBACK_MODEL


def make_client(api_key: str | None = None):
    from google import genai

    key = api_key or appconfig.get_api_key()
    if not key:
        raise RuntimeError("GEMINI_API_KEY is not set. Add it in Dashboard > Settings.")
    return genai.Client(api_key=key)


# -------------------------------------------------------------------- prompt
REPORT_FIELDS = (
    "priority_rank", "workflow_name", "observed_pattern", "frequency_14d",
    "weekly_time_saved_mins", "automation_level", "automation_rationale",
    "recommended_tools", "implementation_summary",
)

SYSTEM_PROMPT = """You are FlowMiner's workflow-automation analyst for a single Windows user.
You receive a 14-day digest of their OS, desktop-app and Chrome activity, split into
Week 1 (Days 1-7) and Week 2 (Days 8-14). Sensitive values are already redacted.

Your job:
1. Cross-compare Week 1 vs Week 2. Keep only workflows that recur (appear in BOTH weeks,
   or at least 3 times in total). Discard one-off noise.
2. For each recurring workflow write the exact step-by-step chain across OS / apps / URLs.
3. Estimate the weekly minutes an automation would save (be conservative and realistic).
4. Decide "Full Automation" or "Half Automation (Human-in-the-Loop)" and explain why
   (judgement calls, credentials, irreversible actions or fuzzy inputs -> Half).
5. Use Google Search to check reviews, benchmarks and releases from the PAST 30 DAYS
   (today is {today}) for tools/libraries that fit. Prefer FREE, LOCAL-FIRST tools that
   fit this user's Windows stack: Python, PowerShell, Chrome Extensions, Task Scheduler,
   Excel / Google Sheets (Apps Script), Microsoft Power Automate Desktop / Copilot Studio,
   AutoHotkey, local LLMs. Suggest paid SaaS only when nothing free fits, and say so.

Return ONLY one JSON object, no markdown fences, with this exact shape:
{{
  "summary": "2-3 sentence overview of the user's two weeks",
  "workflows": [
    {{
      "priority_rank": 1,
      "workflow_name": "short name",
      "observed_pattern": ["step 1", "step 2", "..."],
      "frequency_14d": "Total X times (Week 1: Y, Week 2: Z)",
      "weekly_time_saved_mins": 0,
      "automation_level": "Full Automation" | "Half Automation (Human-in-the-Loop)",
      "automation_rationale": "why this level fits",
      "recommended_tools": [
        {{"name": "...", "cost": "Free / Local" | "Freemium" | "Paid",
          "why": "fit for this workflow",
          "recent_review_insight": "what reviews/releases in the last 30 days say (with month)",
          "source_url": "https://..."}}
      ],
      "implementation_summary": "concrete build steps"
    }}
  ]
}}
Rank by weekly_time_saved_mins x confidence. Return 3-10 workflows."""


def build_prompt(digest_text: str, today: datetime | None = None) -> str:
    today = today or datetime.now()
    return SYSTEM_PROMPT.format(today=today.strftime("%Y-%m-%d")) + "\n\n=== DIGEST ===\n" + digest_text


# ------------------------------------------------------------------ parsing
def extract_json(text: str) -> dict:
    """Parse the model's JSON even if it wrapped it in fences or prose."""
    if not text:
        raise ValueError("Empty response from model")
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S)
    candidate = m.group(1) if m else text
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        start, end = candidate.find("{"), candidate.rfind("}")
        if start == -1 or end <= start:
            raise ValueError("No JSON object found in model response")
        return json.loads(candidate[start:end + 1])


def _as_int(v: Any) -> int:
    try:
        return int(round(float(re.sub(r"[^\d.]", "", str(v)) or 0)))
    except ValueError:
        return 0


def normalize_report(raw: dict) -> dict:
    wfs = raw.get("workflows") if isinstance(raw, dict) else raw
    if not isinstance(wfs, list):
        wfs = []
    out = []
    for i, w in enumerate(wfs, 1):
        if not isinstance(w, dict):
            continue
        pattern = w.get("observed_pattern") or []
        if isinstance(pattern, str):
            pattern = [p.strip() for p in re.split(r"\s*(?:->|→|\n)\s*", pattern) if p.strip()]
        tools = w.get("recommended_tools") or []
        if isinstance(tools, str):
            tools = [{"name": tools}]
        tools = [t if isinstance(t, dict) else {"name": str(t)} for t in tools]
        level = str(w.get("automation_level") or "")
        level = "Full Automation" if level.lower().startswith("full") else "Half Automation (Human-in-the-Loop)"
        out.append({
            "priority_rank": _as_int(w.get("priority_rank") or i) or i,
            "workflow_name": str(w.get("workflow_name") or f"Workflow {i}"),
            "observed_pattern": [str(p) for p in pattern],
            "frequency_14d": str(w.get("frequency_14d") or ""),
            "weekly_time_saved_mins": _as_int(w.get("weekly_time_saved_mins")),
            "automation_level": level,
            "automation_rationale": str(w.get("automation_rationale") or ""),
            "recommended_tools": tools,
            "implementation_summary": str(w.get("implementation_summary") or ""),
        })
    out.sort(key=lambda w: w["priority_rank"])
    return {"summary": str(raw.get("summary", "")) if isinstance(raw, dict) else "", "workflows": out}


def _grounding(response: Any) -> tuple[list[dict], list[str]]:
    sources, queries = [], []
    try:
        for cand in response.candidates or []:
            gm = getattr(cand, "grounding_metadata", None)
            if not gm:
                continue
            queries += list(getattr(gm, "web_search_queries", None) or [])
            for ch in getattr(gm, "grounding_chunks", None) or []:
                web = getattr(ch, "web", None)
                if web and getattr(web, "uri", None):
                    sources.append({"title": getattr(web, "title", "") or "", "uri": web.uri})
    except Exception:
        pass
    seen, uniq = set(), []
    for s in sources:
        if s["uri"] not in seen:
            seen.add(s["uri"])
            uniq.append(s)
    return uniq, queries


# ---------------------------------------------------------------- pipeline
def report_path_for(now: datetime) -> Path:
    return appconfig.reports_dir() / f"report_{appconfig.iso_week_key(now)}.json"


def latest_report_path() -> Path | None:
    files = sorted(appconfig.reports_dir().glob("report_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    return files[0] if files else None


def load_report(path: Path | None = None) -> dict | None:
    path = path or latest_report_path()
    if not path or not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def run_analysis(progress: Callable[[str], None] | None = None, model_override: str | None = None,
                 client: Any = None, db: Database | None = None, now: datetime | None = None) -> tuple[Path, dict]:
    say = progress or (lambda _m: None)
    now = now or datetime.now()
    own_db = db is None
    db = db or Database()
    try:
        say("Compressing the last 14 days of activity…")
        events = db.fetch_events(since=now.timestamp() - 14 * 86_400)
        digest = build_digest(events, now=now.timestamp())
    finally:
        if own_db:
            db.close()
    if not events:
        raise RuntimeError("No activity logged in the last 14 days yet.")
    say(f"Digest ready: {digest.stats['sessions']} sessions, ~{digest.est_tokens:,} tokens.")

    client = client or make_client()
    say("Selecting the highest-reasoning Gemini model…")
    model = select_model(client, model_override)
    thinking = thinking_config(model)
    say(f"Reasoning with {model}{' (thinking: high)' if thinking else ''} + Google Search grounding "
        "(this can take a few minutes)…")

    from google.genai import types

    config = types.GenerateContentConfig(
        tools=[types.Tool(google_search=types.GoogleSearch())],
        thinking_config=thinking,
        # Thinking models are tuned for their default temperature; only pin it for the others.
        temperature=None if thinking else 0.4,
    )
    t0 = time.time()
    response = client.models.generate_content(model=model, contents=build_prompt(digest.text, now), config=config)
    raw = extract_json(getattr(response, "text", "") or "")
    report = normalize_report(raw)
    sources, queries = _grounding(response)
    report.update({
        "iso_week": appconfig.iso_week_key(now),
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "model": model,
        "thinking_level": "high" if thinking else None,
        "elapsed_s": round(time.time() - t0, 1),
        "window_days": 14,
        "digest_stats": digest.stats,
        "digest_tokens_est": digest.est_tokens,
        "grounding_sources": sources,
        "search_queries": queries,
    })
    path = report_path_for(now)
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    say(f"Report saved: {path.name} ({len(report['workflows'])} workflows).")
    return path, report


def main() -> None:
    ap = argparse.ArgumentParser(description="FlowMiner analyzer")
    ap.add_argument("--dry-run", action="store_true", help="print the compressed digest and exit")
    ap.add_argument("--list-models", action="store_true", help="show the auto-selected Gemini Pro model")
    args = ap.parse_args()
    if args.dry_run:
        with Database() as db:
            d = build_digest(db.fetch_events(since=time.time() - 14 * 86_400))
        print(d.text)
        print(f"\n--- {d.stats} | ~{d.est_tokens:,} tokens ---")
        return
    if args.list_models:
        print(select_model(make_client(), override=""))
        return
    path, report = run_analysis(progress=print)
    print(path)


if __name__ == "__main__":
    main()
