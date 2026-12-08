import asyncio
import json
import pytest
from execution.transcript_watcher import (
    TranscriptWatcher,
    extract_clean_user_content,
    format_tool_call,
    format_thinking,
)


def test_extract_clean_user_content():
    raw = "<USER_REQUEST>\nhello world\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\ntime=123\n</ADDITIONAL_METADATA>"
    assert extract_clean_user_content(raw) == "hello world"


def test_format_tool_call():
    tc_run = {
        "name": "run_command",
        "args": {"CommandLine": "python test.py", "toolSummary": "Run unit test"}
    }
    assert "● Ran: <code>Run unit test</code>" == format_tool_call(tc_run)

    # Test HTML escaping of <, >, and &
    tc_html = {
        "name": "run_command",
        "args": {"CommandLine": "cat < input.txt && echo > out.txt", "toolSummary": "Check <tag> & output"}
    }
    formatted = format_tool_call(tc_html)
    assert "&lt;tag&gt;" in formatted
    assert "&amp;" in formatted

    tc_edit = {"name": "edit_file", "args": {"Path": "E:/test/script.py"}}
    assert "● Edited: <code>script.py</code>" == format_tool_call(tc_edit)


def test_format_thinking():
    th = "Analyzing dependencies and file structure.\nDetails..."
    assert "○ Thought: <i>Analyzing dependencies and file structure.</i>" == format_thinking(th)

    # Test HTML escaping in thinking
    th_special = "Comparing if count < 10 && val > 0"
    formatted_th = format_thinking(th_special)
    assert "&lt;" in formatted_th
    assert "&gt;" in formatted_th
    assert "&amp;" in formatted_th


def test_transcript_watcher_detection(tmp_path):
    async def run_test():
        conv_id = "test-conv-123"
        logs_dir = tmp_path / conv_id / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True)
        transcript_file = logs_dir / "transcript.jsonl"

        user_turns = []
        model_turns = []
        activity_steps = []

        async def on_user(c_id, text):
            user_turns.append((c_id, text))

        async def on_model(c_id, content, bullets):
            model_turns.append((c_id, content, bullets))

        async def on_act(c_id, bullet):
            activity_steps.append((c_id, bullet))

        watcher = TranscriptWatcher(
            brain_dir=str(tmp_path),
            get_active_conv_id=lambda: conv_id,
            is_bot_running=lambda: False,
            on_user_turn=on_user,
            on_model_turn=on_model,
            on_activity_step=on_act,
        )
        watcher.start()
        await asyncio.sleep(0.3)

        # 1. Append user prompt
        with open(transcript_file, "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "content": "<USER_REQUEST>\nFix bug in script.py\n</USER_REQUEST>"
            }) + "\n")

        await asyncio.sleep(1.2)

        # 2. Append tool call step
        with open(transcript_file, "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "thinking": "Inspecting script.py line 42",
                "tool_calls": [{"name": "edit_file", "args": {"Path": "script.py"}}],
                "content": "Bug fixed."
            }) + "\n")

        await asyncio.sleep(1.2)
        watcher.stop()

        assert len(user_turns) == 1
        assert len(activity_steps) == 2  # 1 thought + 1 tool call
        assert len(model_turns) == 1
        assert model_turns[0][1] == "Bug fixed."
        assert len(model_turns[0][2]) == 2

    asyncio.run(run_test())


def test_transcript_watcher_pause_resume(tmp_path):
    async def run_test():
        conv_id = "test-conv-pause"
        logs_dir = tmp_path / conv_id / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True)
        transcript_file = logs_dir / "transcript.jsonl"

        received = []
        async def on_act(c_id, bullet):
            received.append(bullet)

        watcher = TranscriptWatcher(
            brain_dir=str(tmp_path),
            get_active_conv_id=lambda: conv_id,
            is_bot_running=lambda: False,
            on_user_turn=lambda c, t: None,
            on_model_turn=lambda c, co, b: None,
            on_activity_step=on_act,
        )
        assert watcher.is_enabled is True
        watcher.pause()
        assert watcher.is_enabled is False
        watcher.resume()
        assert watcher.is_enabled is True

    asyncio.run(run_test())


def test_transcript_watcher_partial_line_handling(tmp_path):
    async def run_test():
        conv_id = "test-conv-partial"
        logs_dir = tmp_path / conv_id / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True)
        transcript_file = logs_dir / "transcript.jsonl"

        user_turns = []
        async def on_user(c_id, text):
            user_turns.append((c_id, text))

        watcher = TranscriptWatcher(
            brain_dir=str(tmp_path),
            get_active_conv_id=lambda: conv_id,
            is_bot_running=lambda: False,
            on_user_turn=on_user,
            on_model_turn=lambda c, co, b: None,
        )
        watcher.start()
        await asyncio.sleep(0.3)

        # 1. Write an INCOMPLETE line (simulating write in progress without trailing \n)
        full_json = json.dumps({
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "content": "<USER_REQUEST>\nExecute build\n</USER_REQUEST>"
        })
        split_idx = len(full_json) // 2
        with open(transcript_file, "a", encoding="utf-8") as f:
            f.write(full_json[:split_idx])  # No newline

        await asyncio.sleep(1.2)
        # Should not have processed yet because line is incomplete
        assert len(user_turns) == 0

        # 2. Complete the line with newline
        with open(transcript_file, "a", encoding="utf-8") as f:
            f.write(full_json[split_idx:] + "\n")

        await asyncio.sleep(1.2)
        watcher.stop()

        # Now it must be successfully parsed without corruption or dropping!
        assert len(user_turns) == 1
        assert user_turns[0][1] == "Execute build"

    asyncio.run(run_test())


def test_transcript_watcher_multi_session_no_thrash_or_duplicate(tmp_path):
    async def run_test():
        conv_a = "conv-alpha-1111"
        conv_b = "conv-beta-2222"
        for cid in (conv_a, conv_b):
            logs = tmp_path / cid / ".system_generated" / "logs"
            logs.mkdir(parents=True)

        file_a = tmp_path / conv_a / ".system_generated" / "logs" / "transcript.jsonl"
        file_b = tmp_path / conv_b / ".system_generated" / "logs" / "transcript.jsonl"

        # Seed conv_a with an active uncompleted user turn
        file_a.write_text(
            json.dumps({
                "step_index": 10,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "content": "<USER_REQUEST>Task A</USER_REQUEST>",
            }) + "\n",
            encoding="utf-8",
        )
        file_b.write_text(
            json.dumps({
                "step_index": 5,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "content": "<USER_REQUEST>Task B</USER_REQUEST>",
            }) + "\n",
            encoding="utf-8",
        )

        active = [conv_a]
        user_turns = []

        async def on_user(c_id, text):
            user_turns.append((c_id, text))

        async def on_model(c_id, content, bullets):
            pass

        watcher = TranscriptWatcher(
            brain_dir=str(tmp_path),
            get_active_conv_id=lambda: active[0],
            is_bot_running=lambda: False,
            on_user_turn=on_user,
            on_model_turn=on_model,
        )
        watcher.start()
        await asyncio.sleep(1.2)

        # Flip to conv_b, then back to conv_a: Task A must NOT be replayed a second time
        active[0] = conv_b
        await asyncio.sleep(1.2)
        active[0] = conv_a
        await asyncio.sleep(1.2)
        watcher.stop()

        assert user_turns.count((conv_a, "Task A")) == 1
        assert user_turns.count((conv_b, "Task B")) == 1

    asyncio.run(run_test())


def test_transcript_watcher_mark_caught_up_and_resume(tmp_path):
    async def run_test():
        conv_id = "conv-catchup-3333"
        logs_dir = tmp_path / conv_id / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True)
        transcript_file = logs_dir / "transcript.jsonl"
        transcript_file.write_text(
            json.dumps({
                "step_index": 4,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "content": "Headless response already sent",
            }) + "\n",
            encoding="utf-8",
        )

        model_turns = []

        async def on_user(c_id, text):
            pass

        async def on_model(c_id, content, bullets):
            model_turns.append(content)

        watcher = TranscriptWatcher(
            brain_dir=str(tmp_path),
            get_active_conv_id=lambda: conv_id,
            is_bot_running=lambda: False,
            on_user_turn=on_user,
            on_model_turn=on_model,
        )
        await watcher.mark_conv_caught_up(conv_id)
        watcher.start()
        await asyncio.sleep(1.2)
        watcher.stop()
        assert model_turns == []

        watcher.pause()
        watcher.resume()
        assert watcher.is_enabled is True
        assert watcher._get_state(conv_id)["step_index"] == 4

    asyncio.run(run_test())


def test_watcher_read_new_lines_invalid_utf8_offset(tmp_path):
    transcript = tmp_path / "transcript.jsonl"
    # Invalid UTF-8 byte 0xFF followed by partial second line without newline
    transcript.write_bytes(b'{"step_index": 1, "raw": "\xff"}\n{"step_index": 2')

    lines1, offset1 = TranscriptWatcher._read_new_lines(str(transcript), 0)
    assert len(lines1) == 1
    assert offset1 == len(b'{"step_index": 1, "raw": "\xff"}\n')

    # Finish second line
    with open(transcript, "ab") as f:
        f.write(b', "ok": true}\n')

    lines2, offset2 = TranscriptWatcher._read_new_lines(str(transcript), offset1)
    assert len(lines2) == 1
    assert json.loads(lines2[0])["step_index"] == 2
    assert offset2 == transcript.stat().st_size


def test_watcher_suppressed_conv_prevents_duplicate(tmp_path):
    async def run_test():
        conv_id = "conv-suppressed-4444"
        logs_dir = tmp_path / conv_id / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True)
        transcript_file = logs_dir / "transcript.jsonl"
        transcript_file.write_text("", encoding="utf-8")

        model_turns = []

        async def on_user(c_id, text):
            pass

        async def on_model(c_id, content, bullets):
            model_turns.append(content)

        watcher = TranscriptWatcher(
            brain_dir=str(tmp_path),
            get_active_conv_id=lambda: conv_id,
            is_bot_running=lambda: False,
            on_user_turn=on_user,
            on_model_turn=on_model,
        )
        watcher.begin_bot_turn(conv_id)
        transcript_file.write_text(
            json.dumps({
                "step_index": 0,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "content": "Should not duplicate",
            }) + "\n",
            encoding="utf-8",
        )
        watcher.start()
        await asyncio.sleep(1.2)
        await watcher.mark_conv_caught_up(conv_id)
        await asyncio.sleep(1.2)
        watcher.stop()
        assert model_turns == []

    asyncio.run(run_test())
