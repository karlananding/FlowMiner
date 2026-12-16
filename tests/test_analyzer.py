"""Weekly trigger, model selection, report parsing, and the analysis pipeline (mocked Gemini)."""
import json
from datetime import datetime
from types import SimpleNamespace

import pytest

import analyzer
import appconfig
import codegen
from game_guard import GameGuard, find_blacklisted
import seed_mock_logs


# ------------------------------------------------------------ trigger
@pytest.mark.parametrize("now,state,due", [
    (datetime(2026, 12, 14, 7, 59), {}, False),                                   # Mon before 8
    (datetime(2026, 12, 14, 8, 0), {}, True),                                     # Mon 8:00
    (datetime(2026, 12, 16, 10, 0), {}, True),                                    # first boot Wednesday
    (datetime(2026, 12, 16, 10, 0), {"last_weekly_analysis_week": "2026-W51"}, False),  # already done
    (datetime(2026, 12, 16, 10, 0), {"last_weekly_analysis_week": "2026-W50"}, True),   # last week only
    (datetime(2026, 12, 20, 23, 59), {"last_weekly_analysis_week": "2026-W51"}, False), # Sunday same week
    (datetime(2027, 1, 4, 9, 0), {"last_weekly_analysis_week": "2026-W53"}, True),      # ISO year rollover
])
def test_weekly_trigger(now, state, due):
    assert analyzer.weekly_trigger_due(now, state) is due


def test_mark_weekly_done_writes_state():
    key = analyzer.mark_weekly_done(datetime(2026, 12, 16, 9))
    assert key == "2026-W51"
    assert appconfig.load_state()["last_weekly_analysis_week"] == "2026-W51"
    assert not analyzer.weekly_trigger_due(datetime(2026, 12, 17, 9), appconfig.load_state())


# ------------------------------------------------------ model selection
def test_pick_newest_pro():
    names = ["models/gemini-2.5-pro", "models/gemini-2.5-flash", "models/gemini-3-pro-preview",
             "models/gemini-3.1-pro-preview", "models/gemini-3.1-pro-preview-customtools",
             "models/gemini-2.5-pro-preview-tts", "models/gemini-pro-latest", "models/text-embedding-004"]
    assert analyzer.pick_newest_pro(names) == "gemini-3.1-pro-preview"


FRONTIER = ["models/gemini-2.5-pro", "models/gemini-3.1-pro-preview", "models/gemini-4-argon",
            "models/gemini-4-hydrogen", "models/gemini-4-neon", "models/gemini-4-carbon"]


def test_carbon_is_top_priority():
    assert analyzer.pick_best_model(FRONTIER) == "gemini-4-carbon"
    assert analyzer.pick_best_model(FRONTIER + ["models/gemini-4.5-carbon-preview"]) == "gemini-4.5-carbon-preview"


def test_neon_beats_pro_when_carbon_missing():
    names = [n for n in FRONTIER if "carbon" not in n]
    assert analyzer.pick_best_model(names) == "gemini-4-neon"


def test_hydrogen_or_newest_pro_as_third_tier():
    assert analyzer.pick_best_model(["gemini-3.1-pro-preview", "gemini-4-hydrogen"]) == "gemini-4-hydrogen"
    assert analyzer.pick_best_model(["gemini-4-hydrogen", "gemini-4.5-pro"]) == "gemini-4.5-pro"
    assert analyzer.pick_best_model(["gemini-2.5-pro", "gemini-3.1-pro-preview"]) == "gemini-3.1-pro-preview"


def test_named_families_require_gemini_4():
    assert analyzer.pick_best_model(["gemini-3-carbon", "gemini-2.5-pro"]) == "gemini-2.5-pro"


def test_high_thinking_only_for_carbon():
    cfg = analyzer.thinking_config("gemini-4-carbon")
    assert cfg is not None and str(cfg.thinking_level).upper().endswith("HIGH")
    assert analyzer.thinking_config("models/gemini-4.5-carbon-preview") is not None
    assert analyzer.thinking_config("gemini-4-neon") is None
    assert analyzer.thinking_config("gemini-3.1-pro-preview") is None


def test_stable_beats_preview_of_same_version():
    assert analyzer.pick_newest_pro(["gemini-3.1-pro-preview", "gemini-3.1-pro"]) == "gemini-3.1-pro"
    assert analyzer.pick_newest_pro(["gemini-3.1-pro", "gemini-4-pro-preview"]) == "gemini-4-pro-preview"


def test_select_model_fallback_and_override():
    class Boom:
        class models:
            @staticmethod
            def list():
                raise RuntimeError("offline")
    assert analyzer.select_model(Boom(), override="") == appconfig.DEFAULT_FALLBACK_MODEL
    assert analyzer.select_model(Boom(), override="gemini-x-pro") == "gemini-x-pro"


def test_select_model_skips_non_generate_models():
    models = [SimpleNamespace(name="models/gemini-9-pro", supported_actions=["embedContent"]),
              SimpleNamespace(name="models/gemini-3.1-pro-preview", supported_actions=["generateContent"])]
    client = SimpleNamespace(models=SimpleNamespace(list=lambda: models))
    assert analyzer.select_model(client, override="") == "gemini-3.1-pro-preview"


# -------------------------------------------------------- parsing
SAMPLE = {
    "summary": "Two weeks of study and job search.",
    "workflows": [
        {"priority_rank": 2, "workflow_name": "Invoice filing", "observed_pattern": "Download -> Rename -> Move",
         "frequency_14d": "Total 6 times (Week 1: 3, Week 2: 3)", "weekly_time_saved_mins": "15 min",
         "automation_level": "full", "automation_rationale": "Deterministic.",
         "recommended_tools": ["watchdog"], "implementation_summary": "Python watcher."},
        {"priority_rank": 1, "workflow_name": "Job tracker", "observed_pattern": ["Copy", "Paste"],
         "frequency_14d": "Total 16 times (Week 1: 8, Week 2: 8)", "weekly_time_saved_mins": 40,
         "automation_level": "Half Automation (Human-in-the-Loop)", "automation_rationale": "Needs judgement.",
         "recommended_tools": [{"name": "Apps Script", "cost": "Free / Local"}],
         "implementation_summary": "Extension + Apps Script."},
    ],
}


def test_extract_json_handles_fences_and_prose():
    text = "Here you go:\n```json\n" + json.dumps(SAMPLE) + "\n```\nThanks"
    assert analyzer.extract_json(text)["summary"] == SAMPLE["summary"]
    assert analyzer.extract_json("blah " + json.dumps(SAMPLE) + " end")["workflows"]


def test_normalize_report():
    rep = analyzer.normalize_report(SAMPLE)
    assert [w["workflow_name"] for w in rep["workflows"]] == ["Job tracker", "Invoice filing"]
    inv = rep["workflows"][1]
    assert inv["observed_pattern"] == ["Download", "Rename", "Move"]
    assert inv["weekly_time_saved_mins"] == 15
    assert inv["automation_level"] == "Full Automation"
    assert inv["recommended_tools"] == [{"name": "watchdog"}]
    assert set(analyzer.REPORT_FIELDS) <= set(inv)


# ------------------------------------------------- pipeline (mocked)
class FakeModels:
    def __init__(self, names=("gemini-2.5-pro", "gemini-3.1-pro-preview")):
        self.calls = []
        self.names = names

    def list(self):
        return [SimpleNamespace(name=f"models/{n}", supported_actions=["generateContent"]) for n in self.names]

    def generate_content(self, model, contents, config=None):
        self.calls.append((model, contents, config))
        gm = SimpleNamespace(web_search_queries=["best free invoice OCR 2026"],
                             grounding_chunks=[SimpleNamespace(web=SimpleNamespace(uri="https://ex.com/r", title="Review"))])
        if config is None or not config.tools:  # codegen call (no search tool)
            return SimpleNamespace(text="```python\n# file: job_tracker.py\nprint('hi')\n```", candidates=[])
        return SimpleNamespace(text=json.dumps(SAMPLE), candidates=[SimpleNamespace(grounding_metadata=gm)])


def test_run_analysis_end_to_end(db):
    now = datetime.now()
    db.insert_many(seed_mock_logs.build(now))
    client = SimpleNamespace(models=FakeModels())
    path, report = analyzer.run_analysis(client=client, db=db, now=now, model_override="")
    model, prompt, config = client.models.calls[0]
    assert model == "gemini-3.1-pro-preview"
    assert config.tools[0].google_search is not None
    assert "Week 1 (Days 1-7)" in prompt and "past 30 days" in prompt.lower()
    assert path.name == f"report_{appconfig.iso_week_key(now)}.json" and path.exists()
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["model"] == model and len(saved["workflows"]) == 2
    assert saved["grounding_sources"][0]["uri"] == "https://ex.com/r"
    assert analyzer.load_report()["iso_week"] == report["iso_week"]


def test_run_analysis_prefers_carbon_with_high_thinking(db):
    now = datetime.now()
    db.insert_many(seed_mock_logs.build(now))
    client = SimpleNamespace(models=FakeModels(("gemini-3.1-pro-preview", "gemini-4-neon", "gemini-4-carbon")))
    _, report = analyzer.run_analysis(client=client, db=db, now=now, model_override="")
    model, _, config = client.models.calls[0]
    assert model == "gemini-4-carbon" and report["model"] == "gemini-4-carbon"
    assert str(config.thinking_config.thinking_level).upper().endswith("HIGH")
    assert config.tools[0].google_search is not None
    assert report["thinking_level"] == "high"


def test_codegen_uses_high_thinking_for_carbon():
    client = SimpleNamespace(models=FakeModels())
    codegen.generate_code(SAMPLE["workflows"][1], model="gemini-4-carbon", client=client)
    _, _, config = client.models.calls[0]
    assert str(config.thinking_config.thinking_level).upper().endswith("HIGH")


def test_codegen_parses_code_block():
    client = SimpleNamespace(models=FakeModels())
    gen = codegen.generate_code(SAMPLE["workflows"][1], model="gemini-3.1-pro-preview", client=client)
    assert gen.language == "python" and gen.filename == "job_tracker.py" and "print('hi')" in gen.code


def test_codegen_repairs_python_syntax_error():
    bad = '```python\n# file: inv.py\n"""Save to C:\\Users\\me\\x"""\nprint(1)\n```'
    good = '```python\n# file: inv.py\n"""Save to C:/Users/me/x"""\nprint(1)\n```'
    replies = iter([bad, good])
    calls = []

    def gen(model, contents, config=None):
        calls.append(contents)
        return SimpleNamespace(text=next(replies))

    client = SimpleNamespace(models=SimpleNamespace(generate_content=gen))
    g = codegen.generate_code({"workflow_name": "Invoices"}, model="gemini-4-neon", client=client)
    assert g.syntax_ok is True and g.repaired is True and "C:/Users" in g.code
    assert "SyntaxError" in calls[1]


def test_codegen_keeps_inner_fences():
    text = '```python\n# file: a.py\nDOC = """\n```json\n{}\n```\n"""\nprint(DOC)\n```'
    lang, name, code = codegen.parse_code_response(text)
    assert "print(DOC)" in code and codegen.python_syntax_error(code) is None


def test_codegen_filename_fallback():
    lang, name, code = codegen.parse_code_response("```powershell\nGet-Date\n```", "Invoice Filing!")
    assert lang == "powershell" and name == "invoice_filing.ps1"


# ------------------------------------------------------- game guard
def test_find_blacklisted_case_insensitive():
    assert find_blacklisted(["explorer.exe", "valorant-win64-shipping.exe"],
                            appconfig.DEFAULT_BLACKLIST) == "valorant-win64-shipping.exe"
    assert find_blacklisted(["explorer.exe"], appconfig.DEFAULT_BLACKLIST) is None


def test_game_guard_pauses_and_resumes():
    running = ["explorer.exe"]
    changes = []
    g = GameGuard(on_change=changes.append, blacklist_loader=lambda: ["LeagueClient.exe"],
                  process_lister=lambda: running)
    assert g.check_once() is None and not g.active
    running.append("LeagueClient.exe")
    assert g.check_once() == "LeagueClient.exe" and g.active
    running.remove("LeagueClient.exe")
    g.check_once()
    assert not g.active and changes == ["LeagueClient.exe", None]


def test_default_blacklist_file_created():
    assert appconfig.load_blacklist() == appconfig.DEFAULT_BLACKLIST
    assert appconfig.blacklist_path().exists()
    assert "vgtray.exe" not in [p.lower() for p in appconfig.load_blacklist()]


def test_vanguard_tray_does_not_pause_logging():
    """vgtray.exe runs permanently with Riot Vanguard; only the games themselves pause logging."""
    running = ["explorer.exe", "vgtray.exe", "chrome.exe"]
    g = GameGuard(process_lister=lambda: running)  # uses the real default blacklist file
    assert g.check_once() is None and not g.active
    running.append("VALORANT-Win64-Shipping.exe")
    assert g.check_once() == "VALORANT-Win64-Shipping.exe" and g.active
