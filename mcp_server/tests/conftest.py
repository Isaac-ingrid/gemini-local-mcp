"""Keep integration fixtures independent of the owner's real MCP configuration."""
import pytest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture(autouse=True)
def isolate_owner_environment(monkeypatch):
    for key in ("GEMINI_TASK_REPO_ROOT", "GEMINI_TASK_WORKSPACE_ROOT", "GEMINI_TASK_DATA_DIR",
                "GEMINI_TASK_ALLOWED_ROOTS", "GEMINI_TASK_SKILL_SOURCES", "GEMINI_TASK_EXEC_PROFILE",
                "GEMINI_TASK_REMOTE_SLIM_TOOLS"):
        monkeypatch.delenv(key, raising=False)
