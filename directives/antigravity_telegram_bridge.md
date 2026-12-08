# Directive: Antigravity Telegram Bridge

## Purpose
Provide a secure, reliable, autonomous Telegram bot interface to control the Google Antigravity CLI (`agy`) remotely from any Telegram client, with bidirectional real-time mirroring and direct console keystroke injection.

## Operating Architecture
- **Layer 1 (Directive)**: This SOP defines operational parameters, security constraints, and command expectations.
- **Layer 2 (Orchestration)**: `execution/telegram_bot.py` listens to incoming Telegram messages, enforces authentication, manages sessions, and routes prompts either to active console injection or headless execution.
- **Layer 3 (Execution)**:
  - `execution/console_injector.py`: Injects prompts directly into the running desktop terminal window via Win32 `AttachConsole` and `WriteConsoleInputW`.
  - `execution/transcript_watcher.py`: Tails the active conversation `transcript.jsonl` in real-time to mirror PC terminal prompts, thoughts, and tool execution logs to Telegram.
  - `execution/agy_runner.py`: Manages fallback headless subprocess execution of `agy.exe`, captures real-time outputs, handles cancellation/timeouts, and streams updates back.
  - `execution/formatter.py`: Sanitizes and converts markdown output to clean Telegram HTML.

## Commands Supported
- `/start` - Initial welcome, user ID verification, pairing status.
- `/claim <user_id>` - Auto-claims the bot during first-run setup.
- `/sessions` - Lists recent sessions with 1-click inline buttons.
- `/attach <1-5 or ID>` - Attaches to any existing conversation with full history.
- `/status` - Current workspace, conversation ID, active execution status, system CPU/RAM.
- `/cd <path>` - Changes current workspace directory.
- `/pwd` - Shows current working directory.
- `/new` - Resets conversation ID to start a fresh agent session.
- `/stop` or `/cancel` - Terminates the active running agent process.
- `<any prompt>` - Types into the active PC terminal screen (or runs headlessly if no terminal is open).

## Safety Rules
- Only authorized user IDs listed in `ALLOWED_TELEGRAM_USER_IDS` can execute commands or send prompts.
- Single-instance PID file lock prevents duplicate polling conflicts.
- Rate-limited message editing (min 1.5s interval) prevents Telegram HTTP 429 FloodWait errors.
- Unhandled exceptions are routed to `global_error_handler` without crashing the daemon.

## Learnings (2026-11-25)
- `TranscriptWatcher` maintains per-conversation offsets and step cursors (`_conv_states`) so concurrent desktop `agy` sessions do not cause cursor thrashing or turn rewinds.
- Win32 console injection (`AttachConsole` + `WriteConsoleInputW`) runs in an isolated worker subprocess (`python -m execution.console_injector --worker`) so the daemon never detaches its own console via `FreeConsole()` and `CTRL_C_EVENT` cannot terminate the bot.
- Headless execution uses `agy -p --output-format stream-json` for structured NDJSON progress/tool events and deterministic `conversation_id` capture, with process-tree cleanup on cancel/timeout.
- Unclaimed `/claim` setup requires a locally generated 6-digit pairing PIN (`PAIRING_PIN` or `.tmp/pairing_code.txt`) to prevent unauthorized pairing before the owner claims the bot.

## Learnings (2026-12-08)
- `asyncio.create_subprocess_exec` defaults to a 64 KiB `StreamReader` line limit, which fails on large `--output-format stream-json` payloads; pass `limit=10 * 1024 * 1024` and keep a local `proc` reference in `execute_prompt()` so concurrent `cancel()` calls never cause `NoneType` wait errors.
- `TranscriptWatcher._read_new_lines()` must track raw byte offsets in binary mode (`"rb"`) so UTF-8 replacement characters (`\ufffd`) cannot shift cursor positions, and `mark_conv_caught_up()` must synchronize with `_watch_loop` via `_state_lock` and `_suppressed_convs`.
- Unclaimed `/claim` needs brute-force lockout + PIN rotation after repeated failures, and non-private chats must be rejected in `check_auth()`.
