import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Every test gets its own FLOWMINER_HOME so real data is never touched."""
    monkeypatch.setenv("FLOWMINER_HOME", str(tmp_path))
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    return tmp_path


@pytest.fixture
def db(tmp_path):
    from db import Database

    d = Database(tmp_path / "data" / "activity_logs.db")
    yield d
    d.close()
