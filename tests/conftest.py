"""Pytest isolation fixtures to keep host .tmp/, .bot.pid, and auth globals untouched."""

import pytest

from execution import telegram_bot
from execution.agy_runner import AntigravityRunner


@pytest.fixture(autouse=True)
def isolate_runtime_files(monkeypatch, tmp_path):
    """Redirects state/recent workspace files to tmp_path so tests never pollute project .tmp/."""
    recent_file = str(tmp_path / "recent_workspaces.json")
    monkeypatch.setattr(AntigravityRunner, "_recent_workspaces_file", lambda self: recent_file)
    monkeypatch.setattr(telegram_bot, "BOT_STATE_FILE", str(tmp_path / "bot_state.json"))
    monkeypatch.setattr(telegram_bot, "PAIRING_CODE_FILE", str(tmp_path / "pairing_code.txt"))
    monkeypatch.setattr(telegram_bot, "PID_FILE", str(tmp_path / ".bot.pid"))
    telegram_bot._claim_attempts.clear()
    telegram_bot._claim_lockout_until.clear()
