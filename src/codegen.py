"""On-demand starter-script generator for one recommended workflow."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

import analyzer

LANG_EXT = {
    "python": ".py", "py": ".py", "powershell": ".ps1", "ps1": ".ps1", "pwsh": ".ps1",
    "javascript": ".js", "js": ".js", "json": ".json", "autohotkey": ".ahk", "ahk": ".ahk",
    "bat": ".bat", "batch": ".bat", "vba": ".bas", "gs": ".gs", "apps-script": ".gs",
}

PROMPT = """You are a senior Windows automation engineer.
Write ONE complete, working, ready-to-run starter script that automates the workflow below
on the user's Windows 11 PC. Pick the best fit: a Python 3.12 script, a PowerShell 7 script,
or a Chrome Extension (MV3) snippet / Google Apps Script when the work lives in the browser.

Rules:
- Free, local-first libraries only, unless the workflow cannot be done without a paid service.
- If the automation level is "Half Automation (Human-in-the-Loop)", add an explicit
  confirmation step (prompt / dialog) before any irreversible action.
- Never hard-code secrets; read them from environment variables.
- Put setup steps (pip install ..., how to run, how to schedule) in a comment header.
- Handle errors and log what the script does.

Reply with a single fenced code block whose info string is the language
(```python, ```powershell, ```javascript, ...). First line inside the block must be a
comment with a suggested file name, e.g. `# file: rename_invoices.py`.

WORKFLOW:
{workflow}
"""


@dataclass
class GeneratedCode:
    language: str
    filename: str
    code: str
    model: str


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:48] or "flowminer_script"


def parse_code_response(text: str, workflow_name: str = "") -> tuple[str, str, str]:
    m = re.search(r"```([\w+-]*)\s*\n(.*?)```", text or "", re.S)
    if m:
        lang, code = (m.group(1) or "python").lower(), m.group(2).rstrip() + "\n"
    else:
        lang, code = "python", (text or "").strip() + "\n"
    fm = re.search(r"file:\s*([\w.\-]+\.\w+)", code[:300])
    ext = LANG_EXT.get(lang, ".txt")
    filename = fm.group(1) if fm else _slug(workflow_name) + ext
    return lang, filename, code


def generate_code(workflow: dict, model: str | None = None, client: Any = None) -> GeneratedCode:
    client = client or analyzer.make_client()
    model = model or analyzer.select_model(client)
    prompt = PROMPT.format(workflow=json.dumps(workflow, indent=2, ensure_ascii=False))
    thinking = analyzer.thinking_config(model)
    if thinking is not None:
        from google.genai import types

        resp = client.models.generate_content(
            model=model, contents=prompt, config=types.GenerateContentConfig(thinking_config=thinking))
    else:
        resp = client.models.generate_content(model=model, contents=prompt)
    lang, filename, code = parse_code_response(getattr(resp, "text", "") or "", workflow.get("workflow_name", ""))
    return GeneratedCode(language=lang, filename=filename, code=code, model=model)
