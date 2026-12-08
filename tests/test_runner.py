import os
import pytest
from execution.agy_runner import AntigravityRunner


def test_runner_initialization():
    runner = AntigravityRunner(default_workspace=os.getcwd())
    assert runner.workspace_dir == os.path.abspath(os.getcwd())
    assert runner.is_running is False
    assert runner.conversation_id is None
    assert runner.workspace_dir in runner.recent_workspaces


def test_runner_set_workspace(tmp_path):
    runner = AntigravityRunner(default_workspace=str(tmp_path))
    assert runner.workspace_dir == str(tmp_path)

    new_dir = tmp_path / "subproject"
    new_dir.mkdir()
    # Test absolute path
    assert runner.set_workspace(str(new_dir)) is True
    assert runner.workspace_dir == str(new_dir)

    # Test relative path '..'
    assert runner.set_workspace("..") is True
    assert runner.workspace_dir == str(tmp_path)

    # Test relative subfolder
    assert runner.set_workspace("subproject") is True
    assert runner.workspace_dir == str(new_dir)

    assert runner.set_workspace(str(tmp_path / "non_existent")) is False


def test_runner_create_and_set_workspace(tmp_path):
    runner = AntigravityRunner(default_workspace=str(tmp_path))
    created = runner.create_and_set_workspace("brand_new_dir")
    assert created is True
    assert os.path.isdir(str(tmp_path / "brand_new_dir"))
    assert runner.workspace_dir == str(tmp_path / "brand_new_dir")


def test_runner_workspace_subdirs_and_parent(tmp_path):
    runner = AntigravityRunner(default_workspace=str(tmp_path))
    (tmp_path / "alpha").mkdir()
    (tmp_path / "beta").mkdir()
    (tmp_path / ".hidden").mkdir()

    subdirs = runner.get_workspace_subdirs()
    assert "alpha" in subdirs
    assert "beta" in subdirs
    assert ".hidden" not in subdirs

    parent = runner.get_parent_workspace()
    assert parent == str(tmp_path.parent)

    drives = runner.get_available_drives()
    assert isinstance(drives, list)
    assert len(drives) > 0


def test_runner_reset_conversation():
    runner = AntigravityRunner()
    runner.conversation_id = "test-session-123"
    runner.reset_conversation()
    assert runner.conversation_id is None


def test_runner_get_recent_conversations():
    runner = AntigravityRunner()
    recents = runner.get_recent_conversations(limit=3)
    assert isinstance(recents, list)
    if recents:
        assert hasattr(recents[0], "conv_id")
        assert hasattr(recents[0], "preview")
        assert hasattr(recents[0], "updated_at")


def test_runner_get_session_turns_and_logs(tmp_path):
    runner = AntigravityRunner()
    # Test on non-existent session
    turns = runner.get_session_turns("fake-uuid-not-exist")
    assert turns == []

    logs = runner.get_session_log_export("fake-uuid-not-exist")
    assert "not found" in logs.lower()


def test_runner_conversation_mtime_prioritizes_transcript(tmp_path):
    brain = tmp_path / "brain"
    brain.mkdir()

    # Old folder with brand new transcript
    conv1 = brain / "conv-older-folder"
    conv1.mkdir()
    t1_dir = conv1 / ".system_generated" / "logs"
    t1_dir.mkdir(parents=True)
    t1_file = t1_dir / "transcript.jsonl"
    t1_file.write_text('{"step_index": 0}\n', encoding="utf-8")

    # Newer folder with older transcript
    conv2 = brain / "conv-newer-folder"
    conv2.mkdir()
    t2_dir = conv2 / ".system_generated" / "logs"
    t2_dir.mkdir(parents=True)
    t2_file = t2_dir / "transcript.jsonl"
    t2_file.write_text('{"step_index": 0}\n', encoding="utf-8")

    # Set explicit timestamps: conv1 transcript is newest (t=2000), conv2 folder is newer (t=1500)
    os.utime(t2_file, (1000, 1000))
    os.utime(conv2, (1500, 1500))
    os.utime(conv1, (500, 500))
    os.utime(t1_file, (2000, 2000))

    runner = AntigravityRunner()
    runner.brain_dir = str(brain)

    latest = runner._get_latest_conversation_id()
    assert latest == "conv-older-folder"

    recents = runner.get_recent_conversations(limit=2)
    assert len(recents) == 2
    assert recents[0].conv_id == "conv-older-folder"
    assert recents[1].conv_id == "conv-newer-folder"


def test_runner_path_traversal_prevention(tmp_path):
    runner = AntigravityRunner()
    runner.brain_dir = str(tmp_path)

    # Malicious path traversal attempts
    assert runner.set_conversation("../../../system32") is False
    assert runner.set_conversation("..\\..\\windows") is False
    assert runner.set_conversation("conv/with/slashes") is False
    assert runner.set_conversation("conv;rm -rf") is False

    logs_traversal = runner.get_session_log_export("../../../windows/system.ini")
    assert "No active or recorded session" in logs_traversal

    turns_traversal = runner.get_session_turns("../../../windows/system.ini")
    assert turns_traversal == []


def test_runner_log_export_sanitizes_secrets(tmp_path):
    brain = tmp_path / "brain"
    brain.mkdir()
    conv = brain / "sec-session-123"
    conv.mkdir()
    log_dir = conv / ".system_generated" / "logs"
    log_dir.mkdir(parents=True)
    transcript = log_dir / "transcript.jsonl"

    import json
    # Write record containing Telegram token
    record = {
        "step_index": 0,
        "source": "USER_EXPLICIT",
        "type": "USER_INPUT",
        "content": "<USER_REQUEST>Connect to https://api.telegram.org/bot9876543210:ABCdefGhIJKlmNoPQRsTUVwxyZ12345678/getMe</USER_REQUEST>",
        "created_at": "2026-11-15T12:00:00"
    }
    transcript.write_text(json.dumps(record) + "\n", encoding="utf-8")

    runner = AntigravityRunner()
    runner.brain_dir = str(brain)

    exported = runner.get_session_log_export("sec-session-123")
    assert "9876543210:ABCdefGhIJKlmNoPQRsTUVwxyZ12345678" not in exported
    assert "[REDACTED_TELEGRAM_TOKEN]" in exported


def test_runner_execute_prompt_stream_json(monkeypatch, tmp_path):
    import asyncio
    import json

    class FakeStream:
        def __init__(self, lines):
            self._lines = [l.encode("utf-8") for l in lines]

        async def readline(self):
            if self._lines:
                return self._lines.pop(0)
            return b""

    class FakeProc:
        def __init__(self, stdout_lines, stderr_lines=None, rc=0):
            self.pid = 424242
            self.stdout = FakeStream(stdout_lines)
            self.stderr = FakeStream(stderr_lines or [])
            self.returncode = None
            self._rc = rc

        async def wait(self):
            self.returncode = self._rc
            return self._rc

        def kill(self):
            self._rc = -9

    ndjson_lines = [
        json.dumps({"event": "init", "conversation_id": "new-conv-uuid-1234", "init": {"cwd": str(tmp_path)}}) + "\n",
        json.dumps({
            "event": "step_update",
            "step_update": {
                "conversation_id": "new-conv-uuid-1234",
                "step_index": 1,
                "state": "DONE",
                "step_type": "tool",
                "tool_name": "run_command",
                "tool_info": {"name": "run_command", "parameters": {"toolSummary": "Run tests"}},
            },
        }) + "\n",
        json.dumps({
            "event": "step_update",
            "step_update": {
                "conversation_id": "new-conv-uuid-1234",
                "step_index": 2,
                "state": "DONE",
                "step_type": "agent_response",
                "text_delta": "All green.\n",
            },
        }) + "\n",
        json.dumps({
            "event": "result",
            "result": {
                "conversation_id": "new-conv-uuid-1234",
                "status": "SUCCESS",
                "response": "All green.\n",
            },
        }) + "\n",
    ]

    captured_cmd = []

    async def fake_exec(*cmd, **kwargs):
        captured_cmd.extend(cmd)
        return FakeProc(ndjson_lines)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    runner = AntigravityRunner(agy_path="agy.exe", default_workspace=str(tmp_path))
    chunks = []
    res = asyncio.run(runner.execute_prompt("run tests", on_chunk=lambda c: chunks.append(c)))

    assert "--output-format" in captured_cmd
    assert "stream-json" in captured_cmd
    assert "--continue" not in captured_cmd
    assert res.returncode == 0
    assert res.conversation_id == "new-conv-uuid-1234"
    assert runner.conversation_id == "new-conv-uuid-1234"
    assert res.full_output.strip() == "All green."
    assert any("Run tests" in c for c in chunks)


def test_runner_execute_prompt_handles_error_status(monkeypatch, tmp_path):
    import asyncio
    import json

    class FakeStream:
        def __init__(self, lines):
            self._lines = [l.encode("utf-8") for l in lines]

        async def readline(self):
            return self._lines.pop(0) if self._lines else b""

    class FakeProc:
        def __init__(self):
            self.pid = 111
            self.stdout = FakeStream([
                json.dumps({
                    "event": "result",
                    "result": {
                        "conversation_id": "err-conv",
                        "status": "ERROR",
                        "response": "",
                        "error": "invalid model selection",
                    },
                }) + "\n"
            ])
            self.stderr = FakeStream([])
            self.returncode = None

        async def wait(self):
            self.returncode = 1
            return 1

        def kill(self):
            pass

    async def fake_exec(*cmd, **kwargs):
        return FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    runner = AntigravityRunner(agy_path="agy.exe", default_workspace=str(tmp_path))
    res = asyncio.run(runner.execute_prompt("hi"))
    assert res.error_message == "invalid model selection"
    assert res.returncode == 1


def test_runner_handles_large_ndjson_line_over_64kb(monkeypatch, tmp_path):
    import asyncio
    import json
    from execution.agy_runner import DEFAULT_STREAM_LIMIT

    huge_payload = "X" * 120_000

    class FakeStream:
        def __init__(self, lines):
            self._lines = [l.encode("utf-8") for l in lines]

        async def readline(self):
            return self._lines.pop(0) if self._lines else b""

    class FakeProc:
        def __init__(self):
            self.pid = 222
            self.stdout = FakeStream([
                json.dumps({
                    "event": "result",
                    "result": {
                        "conversation_id": "big-line-conv",
                        "status": "SUCCESS",
                        "response": huge_payload,
                    },
                }) + "\n"
            ])
            self.stderr = FakeStream([])
            self.returncode = None

        async def wait(self):
            self.returncode = 0
            return 0

        def kill(self):
            pass

    seen_limit = []

    async def fake_exec(*cmd, **kwargs):
        seen_limit.append(kwargs.get("limit"))
        return FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    runner = AntigravityRunner(agy_path="agy.exe", default_workspace=str(tmp_path))
    res = asyncio.run(runner.execute_prompt("big"))
    assert seen_limit == [DEFAULT_STREAM_LIMIT]
    assert len(res.full_output) == 120_000
    assert res.error_message is None


def test_runner_cancel_race_preserves_cancelled_state(monkeypatch, tmp_path):
    import asyncio

    class BlockingStream:
        async def readline(self):
            await asyncio.sleep(0.1)
            return b""

    class FakeProc:
        def __init__(self):
            self.pid = 333
            self.stdout = BlockingStream()
            self.stderr = BlockingStream()
            self.returncode = None

        async def wait(self):
            self.returncode = -9
            return -9

        def kill(self):
            self.returncode = -9

    async def fake_exec(*cmd, **kwargs):
        return FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    runner = AntigravityRunner(agy_path="agy.exe", default_workspace=str(tmp_path))

    async def _run():
        task = asyncio.create_task(runner.execute_prompt("long task"))
        await asyncio.sleep(0.02)
        cancelled = await runner.cancel()
        assert cancelled is True
        res = await task
        assert res.is_cancelled is True
        assert res.error_message is None

    asyncio.run(_run())


def test_runner_windows_prompt_length_guard(monkeypatch, tmp_path):
    import asyncio
    monkeypatch.setattr("execution.agy_runner.os.name", "nt")
    runner = AntigravityRunner(agy_path="agy.cmd", default_workspace=str(tmp_path))
    res = asyncio.run(runner.execute_prompt("A" * 8000))
    assert res.returncode == -1
    assert "too long" in (res.error_message or "").lower()
