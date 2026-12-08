"""Autonomous Antigravity Telegram Bot Remote Control.

Provides a full remote control center for Google Antigravity CLI:
1. CLI Connection: Live status monitoring (Desktop Terminal vs Headless).
2. Terminal Controls: Normal command input, instant keystroke injection.
3. Interactive Prompts: Inline keypad for Yes / No / Select (1, 2, 3), Arrows, and Ctrl+C.
4. Live Output: Hybrid streaming terminal view with ~1s updates and 4,096-char guards.
5. Session History & Logs: /history inspection and /logs export/download.
"""

import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import atexit
import asyncio
import ctypes
import hashlib
import html
import io
import json
import logging
import secrets
import string
import time
from logging.handlers import RotatingFileHandler
from typing import Any, Dict, List, Optional, Set, Tuple

import psutil
from dotenv import load_dotenv
from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import NetworkError, TimedOut
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telegram.request import HTTPXRequest

from execution.agy_runner import AntigravityRunner
from execution.autostart import disable_autostart, enable_autostart, is_autostart_enabled
from execution.console_injector import (
    find_interactive_agy_pid,
    get_agy_process_conv_id,
    get_conversation_workspace_map,
    get_workspace_for_conversation,
    inject_special_key,
    inject_text_to_agy,
    is_agy_process_busy,
    list_interactive_agy_processes,
)
from execution.formatter import markdown_to_telegram_html, sanitize_secrets
from execution.screenshot import get_screenshot
from execution.stream_manager import (
    SAFE_TELEGRAM_LIMIT,
    TerminalStreamManager,
    call_with_retry,
    collapse_consecutive_lines,
    html_to_plain_text,
)
from execution.transcript_watcher import TranscriptWatcher

# Environment and path configurations
DOTENV_PATH = os.path.join(BASE_DIR, ".env")
DEFAULT_PID_FILE = os.path.join(BASE_DIR, ".bot.pid")
PID_FILE = DEFAULT_PID_FILE
LOGS_DIR = os.path.join(BASE_DIR, "logs")
BOT_LOG_FILE = os.path.join(LOGS_DIR, "bot.log")
BOT_STATE_FILE = os.path.join(BASE_DIR, ".tmp", "bot_state.json")
PAIRING_CODE_FILE = os.path.join(BASE_DIR, ".tmp", "pairing_code.txt")

logger = logging.getLogger(__name__)
_logging_configured = False
_single_instance_mutex_handle: Optional[int] = None
_active_pairing_pin: Optional[str] = None
_desired_sync_enabled: bool = True
_claim_attempts: Dict[int, List[float]] = {}
_claim_lockout_until: Dict[int, float] = {}
_prompt_locks: Dict[int, asyncio.Lock] = {}
_last_network_warn_ts: float = 0.0
_suppressed_network_warns: int = 0


def _get_prompt_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    key = id(loop)
    lock = _prompt_locks.get(key)
    if lock is None:
        if len(_prompt_locks) > 16:
            _prompt_locks.clear()
        lock = asyncio.Lock()
        _prompt_locks[key] = lock
    return lock


class SecretRedactionFilter(logging.Filter):
    """Filters out any Telegram bot token or API keys from logging outputs."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = sanitize_secrets(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    k: sanitize_secrets(str(v)) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
            elif isinstance(record.args, tuple):
                record.args = tuple(
                    sanitize_secrets(str(a)) if isinstance(a, str) else a
                    for a in record.args
                )
        return True


def configure_logging() -> None:
    """Initializes rotating file and console logging cleanly (deferred from import time for test isolation)."""
    global _logging_configured
    if _logging_configured:
        return
    os.makedirs(LOGS_DIR, exist_ok=True)
    logging.raiseExceptions = False

    for _noisy_mod in ("httpx", "httpcore", "telegram", "telegram.ext", "apscheduler"):
        logging.getLogger(_noisy_mod).setLevel(logging.WARNING)

    log_formatter = logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
    redaction_filter = SecretRedactionFilter()

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)

    file_handler = RotatingFileHandler(BOT_LOG_FILE, maxBytes=10 * 1024 * 1024, backupCount=3, encoding="utf-8")
    file_handler.setFormatter(log_formatter)
    file_handler.addFilter(redaction_filter)
    root_logger.addHandler(file_handler)

    if sys.stderr is not None and hasattr(sys.stderr, "write"):
        stream_handler = logging.StreamHandler(sys.stderr)
        stream_handler.setFormatter(log_formatter)
        stream_handler.addFilter(redaction_filter)
        root_logger.addHandler(stream_handler)

    _logging_configured = True


load_dotenv(DOTENV_PATH)

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
DEFAULT_WORKSPACE = os.getenv("DEFAULT_WORKSPACE", os.getcwd())
AGY_PATH = os.getenv("AGY_PATH")

# Persistent Quick-Action Bottom Bar Keyboard
QUICK_ACTION_KEYBOARD = ReplyKeyboardMarkup(
    [
        [KeyboardButton("📊 Status"), KeyboardButton("📜 Sessions"), KeyboardButton("📸 Screenshot")],
        [KeyboardButton("📁 PWD"), KeyboardButton("🎮 Controls"), KeyboardButton("🛑 Stop Task")],
    ],
    resize_keyboard=True,
    is_persistent=True,
)


def get_interactive_controls_markup() -> InlineKeyboardMarkup:
    """Generates the interactive terminal keypad for Yes/No/Select/Navigation."""
    keyboard = [
        [
            InlineKeyboardButton("✅ Yes (Y)", callback_data="key:yes"),
            InlineKeyboardButton("❌ No (N)", callback_data="key:no"),
            InlineKeyboardButton("⏎ Enter", callback_data="key:enter"),
        ],
        [
            InlineKeyboardButton("⬆️ Up", callback_data="key:up"),
            InlineKeyboardButton("⬇️ Down", callback_data="key:down"),
            InlineKeyboardButton("␣ Space", callback_data="key:space"),
        ],
        [
            InlineKeyboardButton("1️⃣ Select 1", callback_data="key:1"),
            InlineKeyboardButton("2️⃣ Select 2", callback_data="key:2"),
            InlineKeyboardButton("3️⃣ Select 3", callback_data="key:3"),
        ],
        [
            InlineKeyboardButton("🛑 Ctrl+C", callback_data="key:ctrl_c"),
            InlineKeyboardButton("⌫ Backspace", callback_data="key:backspace"),
            InlineKeyboardButton("📸 Screenshot", callback_data="key:screenshot"),
        ],
    ]
    return InlineKeyboardMarkup(keyboard)


def parse_allowed_ids() -> Set[int]:
    raw = os.getenv("ALLOWED_TELEGRAM_USER_IDS", "").strip()
    if not raw:
        return set()
    ids = set()
    for part in raw.split(","):
        part = part.strip()
        if part.isdigit():
            ids.add(int(part))
    return ids


ALLOWED_USER_IDS = parse_allowed_ids()
runner = AntigravityRunner(agy_path=AGY_PATH, default_workspace=DEFAULT_WORKSPACE)
stream_manager: Optional[TerminalStreamManager] = None


def _short_token(value: str) -> str:
    return hashlib.sha1(value.encode("utf-8", errors="replace")).hexdigest()[:8]


def _paths_match(p1: str, p2: str) -> bool:
    if not p1 or not p2:
        return False
    try:
        return os.path.samefile(p1, p2)
    except Exception:
        return os.path.normcase(os.path.abspath(p1)) == os.path.normcase(os.path.abspath(p2))


def _preview_prompt(prompt: str, max_len: int = 220) -> str:
    clean = " ".join(prompt.split())
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 3] + "..."


def save_bot_state(sync_enabled: Optional[bool] = None) -> None:
    """Persists active workspace, conversation ID, and live sync toggle across restarts."""
    global _desired_sync_enabled
    if sync_enabled is not None:
        _desired_sync_enabled = bool(sync_enabled)
    state = {
        "workspace_dir": runner.workspace_dir,
        "conversation_id": runner.conversation_id,
        "sync_enabled": _desired_sync_enabled,
    }
    try:
        os.makedirs(os.path.dirname(BOT_STATE_FILE), exist_ok=True)
        tmp_path = f"{BOT_STATE_FILE}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
        os.replace(tmp_path, BOT_STATE_FILE)
    except Exception as e:
        logger.debug(f"Failed to persist bot state: {e}")


def restore_bot_state() -> None:
    """Restores previously persisted workspace, conversation ID, and sync state."""
    global _desired_sync_enabled
    if not os.path.isfile(BOT_STATE_FILE):
        return
    try:
        with open(BOT_STATE_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)
        if not isinstance(state, dict):
            return
        conv_id = state.get("conversation_id")
        ws = state.get("workspace_dir")
        if conv_id and isinstance(conv_id, str):
            runner.set_conversation(conv_id)
        if ws and isinstance(ws, str) and os.path.isdir(ws):
            # Preserve restored workspace without clearing conversation_id if already bound to same workspace
            runner.workspace_dir = os.path.abspath(ws)
            runner._record_workspace(runner.workspace_dir)
        if isinstance(state.get("sync_enabled"), bool):
            _desired_sync_enabled = state["sync_enabled"]
    except Exception as e:
        logger.debug(f"Failed to restore bot state: {e}")


def get_or_create_pairing_pin() -> str:
    """Returns configured PAIRING_PIN or generates a local 6-digit pairing PIN for unclaimed setup."""
    global _active_pairing_pin
    env_pin = os.getenv("PAIRING_PIN", "").strip()
    if env_pin:
        return env_pin
    if _active_pairing_pin:
        return _active_pairing_pin
    _active_pairing_pin = f"{secrets.randbelow(900000) + 100000}"
    try:
        os.makedirs(os.path.dirname(PAIRING_CODE_FILE), exist_ok=True)
        tmp_pin = f"{PAIRING_CODE_FILE}.tmp"
        with open(tmp_pin, "w", encoding="utf-8") as f:
            f.write(_active_pairing_pin + "\n")
        os.replace(tmp_pin, PAIRING_CODE_FILE)
    except Exception as e:
        logger.debug(f"Could not write pairing code file: {e}")
    return _active_pairing_pin


def clear_pairing_pin() -> None:
    global _active_pairing_pin
    _active_pairing_pin = None
    try:
        if os.path.isfile(PAIRING_CODE_FILE):
            os.remove(PAIRING_CODE_FILE)
    except Exception:
        pass


def save_claimed_user(user_id: int):
    global ALLOWED_USER_IDS
    ALLOWED_USER_IDS.add(user_id)
    lines = []
    found = False
    if os.path.exists(DOTENV_PATH):
        with open(DOTENV_PATH, "r", encoding="utf-8") as f:
            lines = f.readlines()

    new_lines = []
    for line in lines:
        if line.startswith("ALLOWED_TELEGRAM_USER_IDS="):
            new_lines.append(f"ALLOWED_TELEGRAM_USER_IDS={user_id}\n")
            found = True
        else:
            new_lines.append(line)

    if not found:
        new_lines.append(f"ALLOWED_TELEGRAM_USER_IDS={user_id}\n")

    tmp_env = f"{DOTENV_PATH}.tmp"
    with open(tmp_env, "w", encoding="utf-8") as f:
        f.writelines(new_lines)
    os.replace(tmp_env, DOTENV_PATH)
    clear_pairing_pin()
    logger.info(f"Saved ALLOWED_TELEGRAM_USER_IDS={user_id} to {DOTENV_PATH}")


def is_authorized(user_id: int) -> bool:
    if not ALLOWED_USER_IDS:
        return False
    return user_id in ALLOWED_USER_IDS


async def check_auth(update: Update) -> bool:
    user = update.effective_user
    msg = update.effective_message
    chat = getattr(update, "effective_chat", None)
    if not user:
        return False

    chat_type = getattr(chat, "type", "private")
    if chat_type and chat_type != "private":
        logger.warning(f"Ignored non-private chat interaction (type={chat_type}, user={user.id})")
        return False

    if not ALLOWED_USER_IDS:
        get_or_create_pairing_pin()
        if msg:
            await msg.reply_text(
                f"🔒 <b>Antigravity Controller (Setup Mode)</b>\n\n"
                f"Your Telegram User ID is: <code>{user.id}</code>\n\n"
                f"This bot is unclaimed. Check your local PC console, <code>logs/bot.log</code>, "
                f"or <code>.tmp/pairing_code.txt</code> for the 6-digit pairing PIN, then send:\n"
                f"<code>/claim &lt;PIN&gt;</code>",
                parse_mode=ParseMode.HTML,
            )
        return False

    if user.id not in ALLOWED_USER_IDS:
        if msg:
            await msg.reply_text(
                f"⛔ <b>Access Denied</b>\n"
                f"Your Telegram User ID (<code>{user.id}</code>) is not authorized to control this machine.",
                parse_mode=ParseMode.HTML,
            )
        logger.warning(f"Unauthorized access attempt by user {user.id} ({user.username})")
        return False

    return True


# Command Handlers
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user:
        return

    if not ALLOWED_USER_IDS or not is_authorized(user.id):
        await check_auth(update)
        return

    interactive_pid = await asyncio.to_thread(
        find_interactive_agy_pid,
        conv_id=runner.conversation_id,
        workspace=runner.workspace_dir,
    )
    screen_status = f"🟢 Connected (PID {interactive_pid})" if interactive_pid else "⚪ Headless Runner"
    conv_text = f"<code>{runner.conversation_id[:8]}...</code>" if runner.conversation_id else "Auto-Tracking"

    welcome_text = (
        f"⚡ <b>Antigravity Remote Control Online</b>\n\n"
        f"<b>CLI Connection:</b> {screen_status}\n"
        f"<b>Active Session:</b> {conv_text}\n"
        f"<b>Workspace:</b> <code>{html.escape(runner.workspace_dir)}</code>\n\n"
        f"<b>Terminal Controls:</b>\n"
        f"• Type any normal command to execute live\n"
        f"• 🎮 <b>/controls</b> - Interactive keypad for Yes/No/Select/Arrows\n"
        f"• 📜 <b>/sessions</b> - Switch sessions or export logs\n"
        f"• 📑 <b>/history</b> - View recent conversation turns\n"
        f"• 📄 <b>/logs</b> - Download complete session transcript\n"
        f"• 📸 <b>/screenshot</b> - Live desktop/terminal screen view\n"
        f"• 📁 <b>/pwd</b> &amp; <b>/cd &lt;path&gt;</b> - Workspace navigation\n"
        f"• 🛑 <b>/stop</b> - Kill active task immediately"
    )
    await update.effective_message.reply_text(
        welcome_text,
        parse_mode=ParseMode.HTML,
        reply_markup=QUICK_ACTION_KEYBOARD,
    )


async def cmd_claim(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global _active_pairing_pin
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg:
        return

    chat = getattr(update, "effective_chat", None)
    chat_type = getattr(chat, "type", "private")
    if chat_type and chat_type != "private":
        return

    if ALLOWED_USER_IDS:
        await msg.reply_text(
            "🔒 Bot is already claimed and locked down.",
            parse_mode=ParseMode.HTML,
            reply_markup=QUICK_ACTION_KEYBOARD,
        )
        return

    now = time.time()
    lockout_until = _claim_lockout_until.get(user.id, 0.0)
    if now < lockout_until:
        wait_sec = int(lockout_until - now) + 1
        await msg.reply_text(
            f"⏳ Too many failed pairing attempts. Try again in {wait_sec}s.",
            parse_mode=ParseMode.HTML,
        )
        return

    expected_pin = get_or_create_pairing_pin()
    args = [a.strip() for a in (context.args or []) if a.strip()]

    provided_pin = ""
    if len(args) == 1:
        provided_pin = args[0]
    elif len(args) >= 2 and args[0] == str(user.id):
        provided_pin = args[1]

    if not provided_pin or not secrets.compare_digest(provided_pin, expected_pin):
        attempts = [ts for ts in _claim_attempts.get(user.id, []) if now - ts < 300]
        attempts.append(now)
        _claim_attempts[user.id] = attempts
        if len(attempts) >= 5:
            _claim_lockout_until[user.id] = now + 60.0
            _claim_attempts[user.id] = []
            if not os.getenv("PAIRING_PIN", "").strip():
                _active_pairing_pin = None
                get_or_create_pairing_pin()
            logger.warning(f"Locked out /claim attempts for user {user.id} for 60s and rotated pairing PIN")
        else:
            logger.warning(f"Failed /claim attempt by user {user.id} ({user.username})")
        await msg.reply_text(
            f"🔐 <b>Pairing PIN Required</b>\n\n"
            f"Check your local PC console, <code>logs/bot.log</code>, or <code>.tmp/pairing_code.txt</code> "
            f"and send:\n<code>/claim &lt;PIN&gt;</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    _claim_attempts.pop(user.id, None)
    _claim_lockout_until.pop(user.id, None)
    save_claimed_user(user.id)
    await msg.reply_text(
        f"✅ <b>Successfully Paired!</b>\n"
        f"Bot is now strictly locked to your User ID (<code>{user.id}</code>).\n\n"
        f"You can now send any coding prompt or tap buttons on the quick bar below.",
        parse_mode=ParseMode.HTML,
        reply_markup=QUICK_ACTION_KEYBOARD,
    )


async def cmd_controls(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Displays the interactive terminal keypad for Yes/No/Select/Navigation."""
    if not await check_auth(update):
        return

    interactive_pid = await asyncio.to_thread(
        find_interactive_agy_pid,
        conv_id=runner.conversation_id,
        workspace=runner.workspace_dir,
    )
    status_text = f"🟢 Connected (PID {interactive_pid})" if interactive_pid else "⚪ Headless"

    msg = (
        f"🎮 <b>Antigravity Remote Keypad</b>\n\n"
        f"<b>CLI Connection:</b> {status_text}\n"
        f"<i>Tap any button below to inject actions directly into your active terminal:</i>"
    )
    await update.effective_message.reply_text(
        msg,
        parse_mode=ParseMode.HTML,
        reply_markup=get_interactive_controls_markup(),
    )


async def cmd_sessions(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update):
        return

    recents, active_procs, conv_ws_map = await asyncio.gather(
        asyncio.to_thread(runner.get_recent_conversations, 5),
        asyncio.to_thread(list_interactive_agy_processes),
        asyncio.to_thread(get_conversation_workspace_map),
    )
    if not recents:
        await update.effective_message.reply_text(
            "ℹ️ No previous conversation sessions found.",
            reply_markup=QUICK_ACTION_KEYBOARD,
        )
        return

    active_pids: Dict[str, int] = {}
    for ap in active_procs:
        if ap.get("conv_id"):
            active_pids[ap["conv_id"]] = ap["pid"]

    session_aliases = context.application.bot_data.setdefault("session_aliases", {})
    if len(session_aliases) > 200:
        session_aliases.clear()

    lines = ["📜 <b>Antigravity Session History:</b>\n"]
    keyboard = []

    for idx, s in enumerate(recents, 1):
        is_active = " <b>[ACTIVE]</b>" if runner.conversation_id == s.conv_id else ""
        live_pid = active_pids.get(s.conv_id)
        if not live_pid:
            ws = conv_ws_map.get(s.conv_id)
            if ws:
                for ap in active_procs:
                    ap_conv = ap.get("conv_id")
                    if ap_conv and ap_conv != s.conv_id:
                        continue
                    if _paths_match(ap.get("cwd", ""), ws):
                        live_pid = ap["pid"]
                        break
        live_badge = f" 🖥️ <i>(Live PID {live_pid})</i>" if live_pid else ""
        lines.append(
            f"<b>{idx}.</b> <code>{s.conv_id[:8]}...</code> ({s.updated_at}){is_active}{live_badge}\n"
            f"   <i>\"{html.escape(s.preview)}\"</i>\n"
        )
        attach_label = f"✅ Active #{idx}" if runner.conversation_id == s.conv_id else f"🔗 Attach #{idx}"

        # Telegram caps callback_data at 64 bytes
        if len(f"attach:{s.conv_id}".encode("utf-8")) <= 64:
            attach_cb = f"attach:{s.conv_id}"
            logs_cb = f"logs:{s.conv_id}"
        else:
            tok = _short_token(s.conv_id)
            session_aliases[tok] = s.conv_id
            attach_cb = f"attach_tok:{tok}"
            logs_cb = f"logs_tok:{tok}"

        keyboard.append([
            InlineKeyboardButton(attach_label, callback_data=attach_cb),
            InlineKeyboardButton(f"📄 Logs #{idx}", callback_data=logs_cb),
        ])

    lines.append("<i>Tap 'Attach' to continue session, or 'Logs' to inspect history:</i>")
    reply_markup = InlineKeyboardMarkup(keyboard)
    await update.effective_message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=reply_markup)


async def cmd_history(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Displays recent conversation turns for the active session."""
    if not await check_auth(update):
        return

    limit = 5
    if context.args and context.args[0].isdigit():
        limit = min(15, max(1, int(context.args[0])))

    turns = await asyncio.to_thread(runner.get_session_turns, None, limit)
    if not turns:
        await update.effective_message.reply_text(
            "ℹ️ No recorded conversation turns found for active session.",
            reply_markup=QUICK_ACTION_KEYBOARD,
        )
        return

    lines = [f"📜 <b>Session History (Last {len(turns)} Turns):</b>\n"]
    for i, t in enumerate(turns, 1):
        u_preview = t["user"].replace("\n", " ")
        if len(u_preview) > 90:
            u_preview = u_preview[:87] + "..."
        m_preview = t["model"].replace("\n", " ") if t["model"] else "(Turn in progress or tool actions only)"
        if len(m_preview) > 120:
            m_preview = m_preview[:117] + "..."

        lines.append(
            f"<b>Turn {i}</b> <i>[{html.escape(t['timestamp'])}]</i>\n"
            f"👤 <b>User:</b> {html.escape(u_preview)}\n"
            f"🤖 <b>Agent:</b> {html.escape(m_preview)} <i>(Tools: {t['tools_count']})</i>\n"
        )

    full_text = "\n".join(lines)
    if len(full_text) <= SAFE_TELEGRAM_LIMIT:
        await update.effective_message.reply_text(full_text, parse_mode=ParseMode.HTML, reply_markup=QUICK_ACTION_KEYBOARD)
    else:
        doc = io.BytesIO(html_to_plain_text(full_text).encode("utf-8"))
        doc.name = "session_history.txt"
        await update.effective_message.reply_document(document=doc, caption="📜 Session History", reply_markup=QUICK_ACTION_KEYBOARD)


async def cmd_logs(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Exports and sends session execution logs."""
    if not await check_auth(update):
        return

    msg = update.effective_message
    if not msg:
        return

    conv_id = context.args[0].strip() if context.args else None
    target_id = conv_id or runner.conversation_id or await asyncio.to_thread(runner._get_latest_conversation_id)

    if not target_id:
        await msg.reply_text("ℹ️ No active session to export logs from.", reply_markup=QUICK_ACTION_KEYBOARD)
        return

    log_content = await asyncio.to_thread(runner.get_session_log_export, target_id, 250)
    escaped_log = html.escape(log_content)

    if len(escaped_log) <= 3500:
        await msg.reply_text(
            f"📄 <b>Session Execution Log (<code>{html.escape(target_id[:8])}...</code>):</b>\n\n"
            f"<pre><code>{escaped_log}</code></pre>",
            parse_mode=ParseMode.HTML,
            reply_markup=QUICK_ACTION_KEYBOARD,
        )
    else:
        doc = io.BytesIO(log_content.encode("utf-8"))
        doc.name = f"session_{target_id[:8]}_log.txt"
        await msg.reply_document(
            document=doc,
            caption=f"📄 Full session execution log ({target_id[:8]}...)",
            reply_markup=QUICK_ACTION_KEYBOARD,
        )


async def handle_callback_query(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return

    user = update.effective_user
    if not user or not is_authorized(user.id):
        await query.answer("Unauthorized", show_alert=True)
        return

    data = query.data or ""

    # 1. Interactive Keypad Injections
    if data.startswith("key:"):
        key_name = data.split("key:", 1)[1]
        if key_name == "screenshot":
            await query.answer("Capturing screenshot...")
            await cmd_screenshot(update, context)
            return

        if key_name == "cancel_confirm":
            await query.answer("Canceled.")
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except Exception:
                pass
            return

        target_pid = await asyncio.to_thread(
            find_interactive_agy_pid,
            conv_id=runner.conversation_id,
            workspace=runner.workspace_dir,
        )

        if key_name == "ctrl_c":
            if target_pid and await asyncio.to_thread(is_agy_process_busy, target_pid):
                confirm_markup = InlineKeyboardMarkup([
                    [
                        InlineKeyboardButton("🛑 Confirm Stop (Ctrl+C)", callback_data="key:ctrl_c_confirmed"),
                        InlineKeyboardButton("❌ Cancel", callback_data="key:cancel_confirm"),
                    ]
                ])
                await query.answer("⚠️ Active task in progress!", show_alert=True)
                await query.message.reply_text(
                    f"⚠️ <b>Terminal (PID {target_pid}) is actively executing a task.</b>\n"
                    "Tap below to confirm interrupting it with Ctrl+C:",
                    parse_mode=ParseMode.HTML,
                    reply_markup=confirm_markup,
                )
                return

        if key_name == "ctrl_c_confirmed":
            key_name = "ctrl_c"
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except Exception:
                pass
            if stream_manager and update.effective_chat:
                session = stream_manager.get_session(update.effective_chat.id)
                if session and session.is_active:
                    await session.cancel()

        ok = await asyncio.to_thread(inject_special_key, key_name, pid=target_pid)
        if ok:
            await query.answer(f"Sent: {key_name.upper()}")
        else:
            await query.answer(f"Failed to send {key_name} (No active desktop terminal)", show_alert=True)
        return

    # 2. Attach Session
    elif data.startswith("attach:") or data.startswith("attach_tok:"):
        await query.answer()
        if data.startswith("attach_tok:"):
            tok = data.split("attach_tok:", 1)[1]
            conv_id = context.application.bot_data.get("session_aliases", {}).get(tok, "")
        else:
            conv_id = data.split("attach:", 1)[1]

        if conv_id and await asyncio.to_thread(runner.set_conversation, conv_id):
            await asyncio.to_thread(save_bot_state)
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except Exception:
                pass
            watcher = context.application.bot_data.get("watcher")
            if watcher and runner.conversation_id:
                await watcher.switch_to_conv(runner.conversation_id)
            target_pid = await asyncio.to_thread(
                find_interactive_agy_pid,
                conv_id=runner.conversation_id,
                workspace=runner.workspace_dir,
            )
            target_info = (
                f"🖥️ <b>Desktop Terminal:</b> Live PID {target_pid}\n"
                if target_pid
                else "⚪ <b>Mode:</b> Headless Autonomous Runner\n"
            )
            await query.message.reply_text(
                f"🔗 <b>Attached to Session:</b>\n<code>{html.escape(conv_id)}</code>\n\n"
                f"📁 <b>Workspace:</b> <code>{html.escape(runner.workspace_dir)}</code>\n"
                f"{target_info}\n"
                f"Your messages and controls are now directed exclusively to this session!",
                parse_mode=ParseMode.HTML,
                reply_markup=QUICK_ACTION_KEYBOARD,
            )
        else:
            await query.message.reply_text(
                f"❌ Failed to attach to session: <code>{html.escape(conv_id or '(expired)')}</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=QUICK_ACTION_KEYBOARD,
            )
        return

    # 3. Export Logs for Session
    elif data.startswith("logs:") or data.startswith("logs_tok:"):
        await query.answer("Fetching logs...")
        if data.startswith("logs_tok:"):
            tok = data.split("logs_tok:", 1)[1]
            conv_id = context.application.bot_data.get("session_aliases", {}).get(tok, "")
        else:
            conv_id = data.split("logs:", 1)[1]
        context.args = [conv_id] if conv_id else []
        await cmd_logs(update, context)
        return

    # 4. Workspace Navigation
    elif data.startswith("ws:"):
        ws_action = data.split("ws:", 1)[1]
        if ws_action == "up":
            parent = await asyncio.to_thread(runner.get_parent_workspace)
            if parent:
                await asyncio.to_thread(runner.set_workspace, parent)
                await asyncio.to_thread(save_bot_state)
                await query.answer(f"Switched to {os.path.basename(parent) or parent}")
                text, markup = await asyncio.to_thread(build_workspace_view, runner)
                await query.edit_message_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
            else:
                await query.answer("Already at drive root", show_alert=True)
            return

        elif ws_action.startswith("sub:"):
            token = ws_action.split("sub:", 1)[1]
            subdirs = await asyncio.to_thread(runner.get_workspace_subdirs, 24)
            chosen = None
            for folder in subdirs:
                if _short_token(folder) == token:
                    chosen = folder
                    break
            if not chosen and token.isdigit():
                idx = int(token)
                if 0 <= idx < len(subdirs):
                    chosen = subdirs[idx]

            if chosen and await asyncio.to_thread(runner.set_workspace, chosen):
                await asyncio.to_thread(save_bot_state)
                await query.answer(f"Switched to {chosen}")
            else:
                await query.answer("Folder list changed; refreshed view", show_alert=True)
            text, markup = await asyncio.to_thread(build_workspace_view, runner)
            await query.edit_message_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
            return

        elif ws_action.startswith("rec:"):
            token = ws_action.split("rec:", 1)[1]
            other_recents = [
                p for p in runner.recent_workspaces
                if not _paths_match(p, runner.workspace_dir)
            ]
            chosen = None
            for p in other_recents:
                if _short_token(os.path.abspath(p)) == token:
                    chosen = p
                    break
            if not chosen and token.isdigit():
                idx = int(token)
                if 0 <= idx < len(other_recents):
                    chosen = other_recents[idx]

            if chosen and await asyncio.to_thread(runner.set_workspace, chosen):
                await asyncio.to_thread(save_bot_state)
                await query.answer(f"Switched to {os.path.basename(chosen) or chosen}")
            else:
                await query.answer("Recent workspace unavailable; refreshed", show_alert=True)
            text, markup = await asyncio.to_thread(build_workspace_view, runner)
            await query.edit_message_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
            return

        elif ws_action == "drives":
            await query.answer()
            text, markup = await asyncio.to_thread(build_drives_view, runner)
            await query.edit_message_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
            return

        elif ws_action.startswith("drive:"):
            letter = ws_action.split("drive:", 1)[1]
            drive_path = f"{letter}:\\"
            if await asyncio.to_thread(runner.set_workspace, drive_path):
                await asyncio.to_thread(save_bot_state)
                await query.answer(f"Switched to {drive_path}")
                text, markup = await asyncio.to_thread(build_workspace_view, runner)
                await query.edit_message_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
            else:
                await query.answer(f"Drive {drive_path} not accessible", show_alert=True)
            return

        elif ws_action == "mkdir":
            pending = context.user_data.get("pending_mkdir")
            if pending and await asyncio.to_thread(runner.create_and_set_workspace, pending):
                context.user_data.pop("pending_mkdir", None)
                await asyncio.to_thread(save_bot_state)
                await query.answer("Directory created!")
                text, markup = await asyncio.to_thread(build_workspace_view, runner)
                await query.edit_message_text(
                    f"📁 <b>Created &amp; switched to workspace:</b>\n<code>{html.escape(runner.workspace_dir)}</code>\n\n{text}",
                    reply_markup=markup,
                    parse_mode=ParseMode.HTML,
                )
            else:
                await query.answer("Could not create directory", show_alert=True)
            return

        elif ws_action == "refresh":
            await query.answer("Refreshed")
            text, markup = await asyncio.to_thread(build_workspace_view, runner)
            await query.edit_message_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
            return

        elif ws_action == "close":
            await query.answer()
            await query.edit_message_reply_markup(reply_markup=None)
            return

    # 5. Live Sync Toggle
    elif data == "sync:toggle":
        watcher: Optional[TranscriptWatcher] = context.application.bot_data.get("watcher")
        if watcher:
            if watcher.is_enabled:
                watcher.pause()
            else:
                if hasattr(watcher, "resume_async"):
                    await watcher.resume_async()
                else:
                    watcher.resume()
            sync_enabled = watcher.is_enabled
            await asyncio.to_thread(save_bot_state, sync_enabled)
            status_text = (
                "🟢 <b>Live Sync: ENABLED</b>\n<i>PC terminal activity, thoughts, and output are mirrored live to Telegram.</i>"
                if sync_enabled
                else "⚪ <b>Live Sync: DISABLED (Silent Mode)</b>\n<i>PC activity is paused. The bot will only respond to messages sent directly in this Telegram chat.</i>"
            )
            toggle_btn = InlineKeyboardButton(
                "🔕 Mute Live Sync" if sync_enabled else "🔔 Enable Live Sync",
                callback_data="sync:toggle",
            )
            await query.answer("Live Sync Toggled")
            await query.edit_message_text(status_text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup([[toggle_btn]]))
        else:
            await query.answer("Live sync service not initialized", show_alert=True)
        return

    # 6. Auto-Start Toggle
    elif data == "autostart:toggle":
        is_on = await asyncio.to_thread(is_autostart_enabled)
        if is_on:
            await asyncio.to_thread(disable_autostart)
        else:
            await asyncio.to_thread(enable_autostart)
        new_state = await asyncio.to_thread(is_autostart_enabled)
        status_text = (
            "🚀 <b>Windows Auto-Start: ENABLED</b>\n<i>The Antigravity bot will launch silently in the background whenever you boot or log in to your laptop.</i>"
            if new_state
            else "⚪ <b>Windows Auto-Start: DISABLED</b>\n<i>The bot will no longer start automatically when Windows boots.</i>"
        )
        toggle_btn = InlineKeyboardButton(
            "🛑 Disable Auto-Start" if new_state else "🚀 Enable Auto-Start",
            callback_data="autostart:toggle",
        )
        await query.answer("Auto-Start Updated")
        await query.edit_message_text(status_text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup([[toggle_btn]]))
        return


async def cmd_attach(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update):
        return

    msg = update.effective_message
    if not context.args:
        await msg.reply_text(
            "Usage: <code>/attach &lt;number (1-5) or conversation ID&gt;</code>\n"
            "Run /sessions first to view available sessions.",
            parse_mode=ParseMode.HTML,
            reply_markup=QUICK_ACTION_KEYBOARD,
        )
        return

    target = context.args[0].strip()
    recents = await asyncio.to_thread(runner.get_recent_conversations, 10)

    chosen_id = None
    if target.isdigit():
        idx = int(target)
        if 1 <= idx <= len(recents):
            chosen_id = recents[idx - 1].conv_id
        else:
            await msg.reply_text(
                f"❌ Invalid session number. Choose between 1 and {len(recents)}.",
                reply_markup=QUICK_ACTION_KEYBOARD,
            )
            return
    else:
        chosen_id = target

    if await asyncio.to_thread(runner.set_conversation, chosen_id):
        await asyncio.to_thread(save_bot_state)
        watcher: Optional[TranscriptWatcher] = context.application.bot_data.get("watcher")
        if watcher and runner.conversation_id:
            await watcher.switch_to_conv(runner.conversation_id)
        await msg.reply_text(
            f"🔗 <b>Attached to Conversation Session:</b>\n"
            f"<code>{html.escape(runner.conversation_id)}</code>\n\n"
            f"All your future prompts and live PC terminal activity will now synchronize with this session!",
            parse_mode=ParseMode.HTML,
            reply_markup=QUICK_ACTION_KEYBOARD,
        )
    else:
        await msg.reply_text(
            f"❌ Could not find session: <code>{html.escape(chosen_id)}</code>\n"
            f"Run /sessions to view valid sessions.",
            parse_mode=ParseMode.HTML,
            reply_markup=QUICK_ACTION_KEYBOARD,
        )


async def cmd_sync(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Toggles or sets live PC sync mirror on/off."""
    if not await check_auth(update):
        return

    msg = update.effective_message
    if not msg:
        return

    watcher: Optional[TranscriptWatcher] = context.application.bot_data.get("watcher")
    if not watcher:
        await msg.reply_text("ℹ️ Live sync service is not active.")
        return

    arg = context.args[0].lower() if context.args else None
    if arg in ("off", "disable", "stop", "pause", "mute"):
        watcher.pause()
    elif arg in ("on", "enable", "start", "resume", "unmute"):
        if hasattr(watcher, "resume_async"):
            await watcher.resume_async()
        else:
            watcher.resume()
    else:
        if watcher.is_enabled:
            watcher.pause()
        else:
            if hasattr(watcher, "resume_async"):
                await watcher.resume_async()
            else:
                watcher.resume()

    sync_enabled = watcher.is_enabled
    await asyncio.to_thread(save_bot_state, sync_enabled)
    status_text = (
        "🟢 <b>Live Sync: ENABLED</b>\n<i>PC terminal activity, thoughts, and outputs are mirrored live to Telegram.</i>"
        if sync_enabled
        else "⚪ <b>Live Sync: DISABLED (Silent Mode)</b>\n<i>PC activity is paused. The bot will only respond to messages sent directly in this Telegram chat.</i>"
    )
    toggle_btn = InlineKeyboardButton(
        "🔕 Mute Live Sync" if sync_enabled else "🔔 Enable Live Sync",
        callback_data="sync:toggle",
    )
    await msg.reply_text(
        status_text,
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([[toggle_btn]]),
    )


async def cmd_autostart(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Enables, disables, or toggles auto-start on Windows boot."""
    if not await check_auth(update):
        return

    msg = update.effective_message
    if not msg:
        return

    arg = context.args[0].lower() if context.args else None
    if arg in ("on", "enable", "start", "yes", "1"):
        await asyncio.to_thread(enable_autostart)
    elif arg in ("off", "disable", "stop", "no", "0"):
        await asyncio.to_thread(disable_autostart)
    else:
        if await asyncio.to_thread(is_autostart_enabled):
            await asyncio.to_thread(disable_autostart)
        else:
            await asyncio.to_thread(enable_autostart)

    new_state = await asyncio.to_thread(is_autostart_enabled)
    status_text = (
        "🚀 <b>Windows Auto-Start: ENABLED</b>\n<i>The Antigravity bot will launch silently in the background whenever you boot or log in to your laptop.</i>"
        if new_state
        else "⚪ <b>Windows Auto-Start: DISABLED</b>\n<i>The bot will no longer start automatically when Windows boots.</i>"
    )
    toggle_btn = InlineKeyboardButton(
        "🛑 Disable Auto-Start" if new_state else "🚀 Enable Auto-Start",
        callback_data="autostart:toggle",
    )
    await msg.reply_text(
        status_text,
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([[toggle_btn]]),
    )


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update):
        return

    cpu_pct, interactive_pid, autostart_on = await asyncio.gather(
        asyncio.to_thread(psutil.cpu_percent, 0.1),
        asyncio.to_thread(
            find_interactive_agy_pid,
            conv_id=runner.conversation_id,
            workspace=runner.workspace_dir,
        ),
        asyncio.to_thread(is_autostart_enabled),
    )
    mem = psutil.virtual_memory()
    agent_state = "🟡 Running" if runner.is_running else "🟢 Idle"
    conv_text = f"<code>{runner.conversation_id}</code>" if runner.conversation_id else "Auto-Continuous"
    screen_status = f"🟢 Connected (PID {interactive_pid})" if interactive_pid else "⚪ Headless (No active terminal)"

    watcher: Optional[TranscriptWatcher] = context.application.bot_data.get("watcher")
    sync_enabled = watcher.is_enabled if watcher else False
    sync_desc = "🟢 Active (Live Mirror)" if sync_enabled else "⚪ Paused (Silent Mode)"
    auto_desc = "🟢 Enabled (Runs on Windows boot)" if autostart_on else "⚪ Disabled"
    cli_ok = await asyncio.to_thread(runner.check_agy_available)
    cli_desc = "🟢 Ready" if cli_ok else "⚠️ Binary not found (check AGY_PATH)"

    status_msg = (
        f"📊 <b>System &amp; Remote Control Status</b>\n\n"
        f"<b>CLI Connection:</b> {screen_status}\n"
        f"<b>CLI Binary:</b> {cli_desc}\n"
        f"<b>Agent Status:</b> {agent_state}\n"
        f"<b>Live PC Sync:</b> {sync_desc}\n"
        f"<b>Auto-Start:</b> {auto_desc}\n"
        f"<b>Workspace:</b> <code>{html.escape(runner.workspace_dir)}</code>\n"
        f"<b>Active Session:</b> {conv_text}\n"
        f"<b>Terminal Engine:</b> 🟢 Stream-JSON + Isolated Console Injector\n"
        f"<b>Host CPU:</b> {cpu_pct}%\n"
        f"<b>Host RAM:</b> {mem.percent}% ({mem.used // (1024**2)}MB / {mem.total // (1024**2)}MB)"
    )
    sync_btn = InlineKeyboardButton(
        "🔕 Mute Live Sync" if sync_enabled else "🔔 Enable Live Sync",
        callback_data="sync:toggle",
    )
    auto_btn = InlineKeyboardButton(
        "🛑 Disable Auto-Start" if autostart_on else "🚀 Enable Auto-Start",
        callback_data="autostart:toggle",
    )
    await update.effective_message.reply_text(
        status_msg,
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([[sync_btn, auto_btn]]),
    )


async def cmd_screenshot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update):
        return

    msg = update.effective_message
    if not msg:
        return

    chat_id = update.effective_chat.id
    active_terminal_text = None
    if stream_manager:
        session = stream_manager.get_session(chat_id)
        if session:
            active_terminal_text = session.get_full_buffer_text()

    status_msg = await msg.reply_text(
        "📸 <i>Capturing screen snapshot...</i>",
        parse_mode=ParseMode.HTML,
    )

    try:
        interactive_pid = await asyncio.to_thread(
            find_interactive_agy_pid,
            conv_id=runner.conversation_id,
            workspace=runner.workspace_dir,
        )
        title = f"Antigravity Terminal (PID {interactive_pid})" if interactive_pid else "Antigravity Console"
        img_bytes, caption = await asyncio.to_thread(
            get_screenshot,
            fallback_terminal_text=active_terminal_text,
            title=title,
        )

        photo_stream = io.BytesIO(img_bytes)
        photo_stream.name = "screenshot.jpg" if img_bytes.startswith(b"\xff\xd8") else "screenshot.png"

        await call_with_retry(
            lambda: msg.reply_photo(
                photo=photo_stream,
                caption=f"{caption}\n<i>Host: Windows | Screen Control: {'🟢 Connected' if interactive_pid else '⚪ Headless'}</i>",
                parse_mode=ParseMode.HTML,
                reply_markup=QUICK_ACTION_KEYBOARD,
                write_timeout=60,
                read_timeout=60,
            )
        )
        try:
            await status_msg.delete()
        except Exception:
            pass
    except Exception as e:
        logger.error(f"Failed to capture screenshot: {e}")
        await status_msg.edit_text(
            f"❌ <b>Screenshot Error:</b> {html.escape(str(e))}",
            parse_mode=ParseMode.HTML,
        )


def build_workspace_view(runner_instance: AntigravityRunner) -> Tuple[str, InlineKeyboardMarkup]:
    """Builds an interactive workspace navigation card with inline folder buttons."""
    current = runner_instance.workspace_dir
    parent = runner_instance.get_parent_workspace()
    subdirs = runner_instance.get_workspace_subdirs(limit=6)

    text = (
        f"📁 <b>Active Workspace:</b>\n"
        f"<code>{html.escape(current)}</code>\n\n"
        f"📂 <b>Folder Navigation:</b>\n"
        f"<i>Tap any folder to enter, or send <code>/cd &lt;path&gt;</code></i>"
    )

    keyboard: List[List[InlineKeyboardButton]] = []

    if parent:
        parent_name = os.path.basename(parent) or parent
        keyboard.append([InlineKeyboardButton(f"📂 ⬆️ Parent ({parent_name})", callback_data="ws:up")])

    row: List[InlineKeyboardButton] = []
    for folder in subdirs:
        display = folder if len(folder) <= 18 else folder[:16] + ".."
        row.append(InlineKeyboardButton(f"📁 {display}", callback_data=f"ws:sub:{_short_token(folder)}"))
        if len(row) == 2:
            keyboard.append(row)
            row = []
    if row:
        keyboard.append(row)

    other_recents = [
        p for p in runner_instance.recent_workspaces
        if not _paths_match(p, current)
    ][:2]
    for rpath in other_recents:
        rname = os.path.basename(rpath) or rpath
        keyboard.append([InlineKeyboardButton(f"🕒 Switch: {rname}", callback_data=f"ws:rec:{_short_token(os.path.abspath(rpath))}")])

    keyboard.append([
        InlineKeyboardButton("💾 Drives", callback_data="ws:drives"),
        InlineKeyboardButton("🔄 Refresh", callback_data="ws:refresh"),
        InlineKeyboardButton("❌ Close", callback_data="ws:close"),
    ])

    return text, InlineKeyboardMarkup(keyboard)


def build_drives_view(runner_instance: AntigravityRunner) -> Tuple[str, InlineKeyboardMarkup]:
    """Builds drive selection keyboard."""
    drives = runner_instance.get_available_drives()
    text = (
        f"💾 <b>Available System Drives:</b>\n"
        f"Current: <code>{html.escape(runner_instance.workspace_dir)}</code>\n\n"
        f"<i>Tap a drive to switch workspace:</i>"
    )

    keyboard: List[List[InlineKeyboardButton]] = []
    drive_row: List[InlineKeyboardButton] = []
    for drive in drives:
        letter = drive.replace(":\\", "").replace(":", "").replace("\\", "").strip()
        drive_row.append(InlineKeyboardButton(f"💾 {drive}", callback_data=f"ws:drive:{letter}"))
        if len(drive_row) == 3:
            keyboard.append(drive_row)
            drive_row = []
    if drive_row:
        keyboard.append(drive_row)

    keyboard.append([InlineKeyboardButton("🔙 Back to Workspace", callback_data="ws:refresh")])
    return text, InlineKeyboardMarkup(keyboard)


async def cmd_cd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update):
        return

    msg = update.effective_message
    if not msg:
        return

    if not context.args:
        text, markup = await asyncio.to_thread(build_workspace_view, runner)
        await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        return

    if runner.is_running:
        await msg.reply_text(
            "⚠️ An Antigravity task is currently executing. Use /stop first before changing workspace.",
            parse_mode=ParseMode.HTML,
            reply_markup=QUICK_ACTION_KEYBOARD,
        )
        return

    target_path = " ".join(context.args).strip('"').strip("'")
    if await asyncio.to_thread(runner.set_workspace, target_path):
        await asyncio.to_thread(save_bot_state)
        text, markup = await asyncio.to_thread(build_workspace_view, runner)
        header = (
            f"✅ <b>Workspace switched to:</b>\n"
            f"<code>{html.escape(runner.workspace_dir)}</code>\n\n"
            f"<i>Next prompts will execute in this directory with a clean session.</i>\n\n"
        )
        await msg.reply_text(f"{header}{text}", parse_mode=ParseMode.HTML, reply_markup=markup)
    else:
        resolved = runner.resolve_path(target_path)
        context.user_data["pending_mkdir"] = resolved
        mkdir_markup = InlineKeyboardMarkup([
            [InlineKeyboardButton("➕ Create & Switch Here", callback_data="ws:mkdir")],
            [InlineKeyboardButton("📁 View Current Workspace", callback_data="ws:refresh")],
        ])
        await msg.reply_text(
            f"❌ <b>Directory not found:</b>\n<code>{html.escape(resolved)}</code>\n\n"
            f"Would you like to create this directory and switch into it?",
            parse_mode=ParseMode.HTML,
            reply_markup=mkdir_markup,
        )


async def cmd_pwd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update):
        return

    msg = update.effective_message
    if msg:
        text, markup = await asyncio.to_thread(build_workspace_view, runner)
        await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)


async def cmd_mkdir(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update):
        return

    msg = update.effective_message
    if not msg:
        return

    if not context.args:
        await msg.reply_text(
            "Usage: <code>/mkdir &lt;folder_name or path&gt;</code>",
            parse_mode=ParseMode.HTML,
            reply_markup=QUICK_ACTION_KEYBOARD,
        )
        return

    target_path = " ".join(context.args).strip('"').strip("'")
    if await asyncio.to_thread(runner.create_and_set_workspace, target_path):
        await asyncio.to_thread(save_bot_state)
        text, markup = await asyncio.to_thread(build_workspace_view, runner)
        await msg.reply_text(
            f"📁 <b>Created &amp; switched to workspace:</b>\n<code>{html.escape(runner.workspace_dir)}</code>\n\n{text}",
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
        )
    else:
        await msg.reply_text(
            f"❌ Failed to create directory: <code>{html.escape(target_path)}</code>",
            parse_mode=ParseMode.HTML,
            reply_markup=QUICK_ACTION_KEYBOARD,
        )


async def cmd_new(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update):
        return

    runner.reset_conversation()
    await asyncio.to_thread(save_bot_state)
    await update.effective_message.reply_text(
        "🔄 <b>Conversation session reset.</b>\nNext prompt will start a clean turn.",
        parse_mode=ParseMode.HTML,
        reply_markup=QUICK_ACTION_KEYBOARD,
    )


async def cmd_stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update):
        return

    msg = update.effective_message
    chat_id = update.effective_chat.id

    interactive_pid = await asyncio.to_thread(
        find_interactive_agy_pid,
        conv_id=runner.conversation_id,
        workspace=runner.workspace_dir,
    )
    force_stop = bool(context.args and context.args[0].lower() in ("now", "confirm", "yes", "force"))

    # Prompt for confirmation BEFORE cancelling the active stream UI if terminal is busy
    if interactive_pid and not force_stop and await asyncio.to_thread(is_agy_process_busy, interactive_pid):
        confirm_markup = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("🛑 Yes, Send Ctrl+C", callback_data="key:ctrl_c_confirmed"),
                InlineKeyboardButton("❌ Cancel", callback_data="key:cancel_confirm"),
            ]
        ])
        await msg.reply_text(
            f"⚠️ <b>Terminal (PID {interactive_pid}) is actively executing a task.</b>\n\n"
            "Sending <code>Ctrl+C</code> will abort the current command.\n"
            "To confirm, tap below or send <code>/stop confirm</code>:",
            parse_mode=ParseMode.HTML,
            reply_markup=confirm_markup,
        )
        return

    if stream_manager:
        session = stream_manager.get_session(chat_id)
        if session and session.is_active:
            await session.cancel()

    injected_stop = False
    if interactive_pid:
        injected_stop = await asyncio.to_thread(inject_special_key, "ctrl_c", pid=interactive_pid)

    if not runner.is_running:
        if interactive_pid:
            status_desc = (
                f"🛑 <b>Stop signal (Ctrl+C) sent to desktop terminal (PID {interactive_pid}).</b>"
                if injected_stop
                else f"⚠️ Attempted Ctrl+C on PID {interactive_pid}, but terminal did not respond."
            )
        else:
            status_desc = "ℹ️ <b>No active Antigravity task is currently executing.</b>"
        await msg.reply_text(status_desc, parse_mode=ParseMode.HTML, reply_markup=QUICK_ACTION_KEYBOARD)
        return

    killed = await runner.cancel()
    if killed:
        await msg.reply_text(
            "🛑 <b>Active headless task killed successfully.</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=QUICK_ACTION_KEYBOARD,
        )
    else:
        await msg.reply_text(
            "⚠️ Could not kill process (it may have already completed).",
            reply_markup=QUICK_ACTION_KEYBOARD,
        )


async def _verify_injection_progress(
    session,
    pid: int,
    user_prompt: str,
    timeout_seconds: float = 15.0,
):
    """Monitors whether real tool/transcript output starts within timeout_seconds after injection."""
    await asyncio.sleep(timeout_seconds)
    if session and session.is_active and not session.has_real_output:
        logger.warning(f"Desktop terminal PID {pid} produced no output {int(timeout_seconds)}s after prompt injection.")
        preview = _preview_prompt(user_prompt, 220)
        session.set_header_info(
            f"<b>Injected to Desktop Terminal (PID {pid}):</b>\n"
            f"&gt; <i>{html.escape(preview)}</i>\n\n"
            f"⚠️ <i>No execution logs detected after {int(timeout_seconds)}s. The desktop terminal may be waiting for confirmation or input.</i>\n"
            f"💡 <i>Tap <b>/controls</b> or send <b>/screenshot</b> to view current terminal state.</i>"
        )


async def handle_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update):
        return

    msg = update.effective_message
    if not msg or not msg.text:
        return

    user_prompt = msg.text.strip()
    if not user_prompt:
        return

    chat_id = update.effective_chat.id

    # 1. Quick-Action Bottom Bar Keyboard Button & Clear Text Command Interception
    prompt_norm = user_prompt.strip()
    prompt_lower = prompt_norm.lower()
    if prompt_norm == "📊 Status" or prompt_lower == "status":
        await cmd_status(update, context)
        return
    elif prompt_norm == "📜 Sessions" or prompt_lower == "sessions":
        await cmd_sessions(update, context)
        return
    elif prompt_norm == "📸 Screenshot" or prompt_lower == "screenshot":
        await cmd_screenshot(update, context)
        return
    elif prompt_norm == "📁 PWD" or prompt_lower in ("pwd", "workspace", "/workspace"):
        await cmd_pwd(update, context)
        return
    elif prompt_lower.startswith("cd ") or prompt_lower == "cd":
        target = user_prompt[3:].strip() if prompt_lower.startswith("cd ") else ""
        context.args = target.split() if target else []
        await cmd_cd(update, context)
        return
    elif prompt_norm == "🎮 Controls" or prompt_lower in ("controls", "keypad"):
        await cmd_controls(update, context)
        return
    elif prompt_norm == "🛑 Stop Task" or prompt_lower in ("stop", "cancel"):
        await cmd_stop(update, context)
        return
    elif prompt_lower in ("history", "/history"):
        await cmd_history(update, context)
        return
    elif prompt_lower in ("logs", "/logs"):
        await cmd_logs(update, context)
        return
    elif prompt_lower in ("/sync", "/livesync", "/mute", "/unmute"):
        await cmd_sync(update, context)
        return
    elif prompt_lower in ("/autostart", "/startup"):
        await cmd_autostart(update, context)
        return

    # 2. Shortcut handling for 'attach'
    cleaned_input = prompt_lower.replace("...", "").strip()
    if cleaned_input.startswith("attach "):
        target_arg = user_prompt.split(" ", 1)[1].strip()
        context.args = [target_arg]
        await cmd_attach(update, context)
        return

    # Auto-attach only on valid UUID prefixes (at least 8 hex/hyphen chars)
    is_uuid_prefix = (
        len(cleaned_input) >= 8
        and " " not in cleaned_input
        and all(c in string.hexdigits or c == "-" for c in cleaned_input)
    )
    if is_uuid_prefix:
        recents = await asyncio.to_thread(runner.get_recent_conversations, 10)
        matched = [s for s in recents if s.conv_id.lower().startswith(cleaned_input)]
        if len(matched) == 1:
            conv_id = matched[0].conv_id
            if await asyncio.to_thread(runner.set_conversation, conv_id):
                await asyncio.to_thread(save_bot_state)
                watcher = context.application.bot_data.get("watcher")
                if watcher:
                    await watcher.switch_to_conv(conv_id)
                await msg.reply_text(
                    f"🔗 <b>Auto-Attached to Session:</b>\n<code>{html.escape(conv_id)}</code>\n\n"
                    f"<i>Topic: \"{html.escape(matched[0].preview)}\"</i>\n\n"
                    f"You are now continuing this conversation with full history!",
                    parse_mode=ParseMode.HTML,
                    reply_markup=QUICK_ACTION_KEYBOARD,
                )
                return

    prompt_lock = _get_prompt_lock()
    if prompt_lock.locked() or runner.is_running:
        await msg.reply_text(
            "⚠️ An Antigravity task is already executing. Send /stop to cancel it first.",
            parse_mode=ParseMode.HTML,
            reply_markup=QUICK_ACTION_KEYBOARD,
        )
        return

    async with prompt_lock:
        # 3. Check if an interactive terminal window is open on desktop for the target session or workspace
        interactive_pid = await asyncio.to_thread(
            find_interactive_agy_pid,
            conv_id=runner.conversation_id,
            workspace=runner.workspace_dir,
        )
        reused_session = None
        if interactive_pid and stream_manager:
            # Sync to interactive process's active session ID if unbound or updated
            try:
                proc_conv = await asyncio.to_thread(get_agy_process_conv_id, psutil.Process(interactive_pid))
                if proc_conv and (not runner.conversation_id):
                    await asyncio.to_thread(runner.set_conversation, proc_conv)
                    await asyncio.to_thread(save_bot_state)
            except Exception:
                pass

            session_title = f"Antigravity Live PC Screen (PID {interactive_pid})"
            session = await stream_manager.start_session(
                chat_id=chat_id,
                title=session_title,
                initial_status="Injecting Prompt...",
                initial_prompt=_preview_prompt(user_prompt, 120),
                edit_interval=1.5,
            )

            busy_note = ""
            if await asyncio.to_thread(is_agy_process_busy, interactive_pid):
                busy_note = "\n<i>Note: Terminal was busy with active subtasks; waited for idle before injecting.</i>"
                for _ in range(20):
                    await asyncio.sleep(0.5)
                    if not await asyncio.to_thread(is_agy_process_busy, interactive_pid):
                        break

            injected = await asyncio.to_thread(inject_text_to_agy, user_prompt, pid=interactive_pid)
            if injected:
                preview = _preview_prompt(user_prompt, 220)
                watcher: Optional[TranscriptWatcher] = context.application.bot_data.get("watcher")
                muted_note = ""
                if watcher:
                    if watcher.is_enabled and runner.conversation_id:
                        await watcher.switch_to_conv(runner.conversation_id)
                    elif not watcher.is_enabled:
                        muted_note = "\n<i>(Live PC sync is muted — send /sync to mirror desktop output)</i>"

                session.set_header_info(
                    f"<b>Injected to Desktop Terminal (PID {interactive_pid}):</b>\n"
                    f"&gt; <i>{html.escape(preview)}</i>{busy_note}{muted_note}"
                )

                bg_tasks = context.application.bot_data.setdefault("bg_tasks", set())
                verify_task = asyncio.create_task(
                    _verify_injection_progress(
                        session=session,
                        pid=interactive_pid,
                        user_prompt=user_prompt,
                        timeout_seconds=15.0,
                    )
                )
                bg_tasks.add(verify_task)
                verify_task.add_done_callback(bg_tasks.discard)
                return
            else:
                # Reuse the active message for headless fallback instead of spawning a second stream message
                reused_session = session
                reused_session.set_header_info(
                    f"⚠️ <b>Direct injection failed on PID {interactive_pid}.</b> Running in autonomous headless mode..."
                )

        # 4. Headless execution fallback
        if runner.is_running:
            await msg.reply_text(
                "⚠️ An Antigravity task is already executing. Send /stop to cancel it first.",
                parse_mode=ParseMode.HTML,
                reply_markup=QUICK_ACTION_KEYBOARD,
            )
            return

        assert stream_manager is not None
        session_title = f"Antigravity Session ({runner.conversation_id[:8]}...)" if runner.conversation_id else "Antigravity Session"

        session = reused_session or stream_manager.get_session(chat_id)
        if not session or not session.is_active:
            session = await stream_manager.start_session(
                chat_id=chat_id,
                title=session_title,
                initial_status="Started",
                initial_prompt=_preview_prompt(user_prompt, 120),
                edit_interval=1.5,
                buffer_debounce=0.5,
            )

        watcher = context.application.bot_data.get("watcher")
        if watcher and hasattr(watcher, "begin_bot_turn") and runner.conversation_id:
            watcher.begin_bot_turn(runner.conversation_id)

        result = await runner.execute_prompt(user_prompt, on_chunk=session.feed)

        # Advance watcher past this headless turn so TranscriptWatcher does not double-send the response
        if watcher and runner.conversation_id:
            await watcher.mark_conv_caught_up(runner.conversation_id)
        await asyncio.to_thread(save_bot_state)

        if result.is_cancelled:
            await session.cancel()
            return

        if result.error_message:
            await session.fail(result.error_message)
            return

        final_text = result.full_output.strip() or "(Task completed with empty output)"
        conv_footer = f"\n\n<i>Session: <code>{runner.conversation_id}</code></i>" if runner.conversation_id else ""
        formatted_html = markdown_to_telegram_html(final_text)

        event_notification = f"✅ <b>Task Completed:</b>\n\n{formatted_html}{conv_footer}"
        await session.complete(
            final_status="Completed",
            event_notification=event_notification,
            full_output=result.full_output,
        )


def check_single_instance() -> bool:
    """Enforces single-instance execution via Win32 named mutex (in production) and PID lock file."""
    global _single_instance_mutex_handle

    is_default_pid = os.path.abspath(PID_FILE) == os.path.abspath(DEFAULT_PID_FILE)
    if os.name == "nt" and is_default_pid:
        try:
            kernel32 = ctypes.windll.kernel32
            mutex_handle = kernel32.CreateMutexW(None, False, "Local\\AntigravityTelegramBotSingleInstance")
            last_err = kernel32.GetLastError()
            # ERROR_ALREADY_EXISTS = 183
            if last_err == 183:
                if mutex_handle:
                    kernel32.CloseHandle(mutex_handle)
                logger.warning("Another instance is already holding the single-instance mutex. Exiting.")
                return False
            _single_instance_mutex_handle = mutex_handle
        except Exception as e:
            logger.debug(f"Named mutex check fallback to PID file: {e}")

    if os.path.exists(PID_FILE):
        try:
            with open(PID_FILE, "r") as f:
                old_pid = int(f.read().strip())
            if old_pid != os.getpid() and psutil.pid_exists(old_pid):
                try:
                    proc = psutil.Process(old_pid)
                    pname = proc.name().lower()
                    cmdline = [arg.lower() for arg in (proc.cmdline() or [])]
                    is_bot_proc = (
                        "antigravity-bot" in pname
                        or any("telegram_bot" in arg or "antigravity-bot" in arg for arg in cmdline)
                    )
                    if is_bot_proc:
                        logger.warning(f"Another instance is already running with PID {old_pid}. Exiting.")
                        return False
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
        except Exception:
            pass

    current_pid = os.getpid()
    pid_dir = os.path.dirname(os.path.abspath(PID_FILE))
    if pid_dir:
        os.makedirs(pid_dir, exist_ok=True)
    with open(PID_FILE, "w") as f:
        f.write(str(current_pid))

    def cleanup():
        global _single_instance_mutex_handle
        try:
            if os.path.exists(PID_FILE):
                with open(PID_FILE, "r") as f:
                    content = f.read().strip()
                if content == str(os.getpid()):
                    os.remove(PID_FILE)
        except Exception:
            pass
        if _single_instance_mutex_handle and os.name == "nt":
            try:
                ctypes.windll.kernel32.CloseHandle(_single_instance_mutex_handle)
            except Exception:
                pass
            _single_instance_mutex_handle = None

    atexit.register(cleanup)
    return True


async def _send_pc_fallback_message(bot: Any, user_id: int, event_notification: str, content: str) -> None:
    """Delivers mirrored PC responses safely with length splitting, retries, and plain-text fallback."""
    plain_len = len(html_to_plain_text(event_notification))
    if len(event_notification) <= SAFE_TELEGRAM_LIMIT and plain_len <= SAFE_TELEGRAM_LIMIT:
        try:
            await call_with_retry(
                lambda: bot.send_message(
                    chat_id=user_id,
                    text=event_notification,
                    parse_mode=ParseMode.HTML,
                    reply_markup=get_interactive_controls_markup(),
                )
            )
            return
        except Exception as html_err:
            err_lower = str(html_err).lower()
            if "can't parse entities" in err_lower or "message is too long" in err_lower or "bad request" in err_lower:
                logger.warning(f"HTML send failed in on_pc_model(), falling back to plain text: {html_err}")
                plain_body = html_to_plain_text(event_notification)[:SAFE_TELEGRAM_LIMIT]
                await call_with_retry(
                    lambda: bot.send_message(
                        chat_id=user_id,
                        text=plain_body,
                        parse_mode=None,
                        reply_markup=get_interactive_controls_markup(),
                    )
                )
                return
            raise

    await call_with_retry(
        lambda: bot.send_message(
            chat_id=user_id,
            text="🤖 <b>[Antigravity Response]</b>\n<i>(Output attached below due to length)</i>",
            parse_mode=ParseMode.HTML,
            reply_markup=get_interactive_controls_markup(),
        )
    )
    raw_bytes = content.encode("utf-8")

    async def _send_doc():
        doc = io.BytesIO(raw_bytes)
        doc.name = "antigravity_pc_output.txt"
        return await bot.send_document(
            chat_id=user_id,
            document=doc,
            caption="📄 Antigravity Output",
        )

    await call_with_retry(_send_doc)


async def post_init(application: Application):
    """Initializes and starts the hybrid streaming engine and transcript mirror watcher."""
    global stream_manager
    loop = asyncio.get_running_loop()

    def _suppress_proactor_winerror(l: asyncio.AbstractEventLoop, ctx: dict):
        exc = ctx.get("exception")
        if isinstance(exc, ConnectionResetError) and getattr(exc, "winerror", None) == 10054:
            return
        l.default_exception_handler(ctx)

    loop.set_exception_handler(_suppress_proactor_winerror)

    stream_manager = TerminalStreamManager(bot=application.bot)
    application.bot_data["stream_manager"] = stream_manager

    async def on_pc_user(conv_id: str, prompt: str):
        short_prompt = _preview_prompt(prompt, 120)
        for user_id in ALLOWED_USER_IDS:
            try:
                session = stream_manager.get_session(user_id)
                if session and session.is_active:
                    session._status = "Working..."
                    session.progress.operation_title = short_prompt
                else:
                    await stream_manager.start_session(
                        chat_id=user_id,
                        title="Antigravity PC Screen Session",
                        initial_status="User Input Detected",
                        initial_prompt=short_prompt,
                    )
            except Exception as e:
                logger.warning(f"Failed to initialize PC stream session: {e}")

    async def on_pc_activity_step(conv_id: str, bullet: str):
        """Streams live tool execution and thoughts using Hybrid Message Editing."""
        for user_id in ALLOWED_USER_IDS:
            session = stream_manager.get_session(user_id)
            if not session or not session.is_active:
                session = await stream_manager.start_session(
                    chat_id=user_id,
                    title="Antigravity PC Screen Session",
                    initial_status="Working...",
                )
            session.feed(bullet + "\n")

    async def on_pc_model(conv_id: str, content: str, all_bullets: List[str]):
        """Step 5: Completes persistent session and delivers separate event notification."""
        formatted_html = markdown_to_telegram_html(content)
        steps_summary = ""
        if all_bullets:
            collapsed_bullets = collapse_consecutive_lines(all_bullets)
            steps_joined = "\n".join(collapsed_bullets[-8:])
            steps_summary = f"📋 <b>Execution Log:</b>\n<blockquote>{steps_joined}</blockquote>\n\n"

        event_notification = f"{steps_summary}🤖 <b>[Antigravity Response]</b>\n\n{formatted_html}"

        for user_id in ALLOWED_USER_IDS:
            session = stream_manager.get_session(user_id)
            if session and session.is_active:
                await session.complete(
                    final_status="Completed",
                    event_notification=event_notification,
                    full_output=content,
                )
            else:
                try:
                    await _send_pc_fallback_message(application.bot, user_id, event_notification, content)
                except Exception as e:
                    logger.warning(f"Failed to mirror PC response: {e}")

    def _resolve_watched_conv() -> Optional[str]:
        return runner.conversation_id or runner._get_latest_conversation_id()

    watcher = TranscriptWatcher(
        brain_dir=runner.brain_dir,
        get_active_conv_id=_resolve_watched_conv,
        is_bot_running=lambda: runner.is_running,
        on_user_turn=on_pc_user,
        on_model_turn=on_pc_model,
        on_activity_step=on_pc_activity_step,
    )
    if not _desired_sync_enabled:
        watcher.pause()
    watcher.start()
    application.bot_data["watcher"] = watcher

    try:
        await application.bot.set_my_commands([
            BotCommand("start", "Welcome & connection overview"),
            BotCommand("status", "System, CLI, and sync status"),
            BotCommand("sessions", "List & attach recent sessions"),
            BotCommand("controls", "Interactive terminal keypad"),
            BotCommand("screenshot", "Capture desktop or terminal screen"),
            BotCommand("history", "Recent conversation turns"),
            BotCommand("logs", "Export session transcript log"),
            BotCommand("cd", "Browse or switch workspace"),
            BotCommand("pwd", "Show current workspace"),
            BotCommand("new", "Start a fresh conversation"),
            BotCommand("sync", "Toggle live PC sync mirroring"),
            BotCommand("stop", "Stop active task"),
        ])
    except Exception as e:
        logger.debug(f"Could not register bot commands menu: {e}")

    if not await asyncio.to_thread(runner.check_agy_available):
        logger.warning(f"Antigravity CLI binary not found at: {runner.agy_path}")
    logger.info("Hybrid streaming manager and transcript mirror watcher active.")


async def post_shutdown(application: Application):
    cancelled_tasks = []
    for task in list(application.bot_data.get("bg_tasks", set())):
        if not task.done():
            task.cancel()
            cancelled_tasks.append(task)
    if cancelled_tasks:
        await asyncio.gather(*cancelled_tasks, return_exceptions=True)

    watcher = application.bot_data.get("watcher")
    if watcher:
        watcher.stop()

    if runner.is_running:
        try:
            await runner.cancel()
        except Exception as e:
            logger.debug(f"Error cancelling active runner on shutdown: {e}")

    mgr = application.bot_data.get("stream_manager") or stream_manager
    if mgr and hasattr(mgr, "close_all_sessions"):
        try:
            await mgr.close_all_sessions()
        except Exception as e:
            logger.debug(f"Error closing stream sessions on shutdown: {e}")


async def global_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Logs unexpected exceptions cleanly without noisy offline stack traces and alerts user on handler errors."""
    global _last_network_warn_ts, _suppressed_network_warns
    err = context.error
    if isinstance(err, (NetworkError, TimedOut)):
        now = time.time()
        if now - _last_network_warn_ts >= 60.0:
            suppressed_note = f" ({_suppressed_network_warns} repeated offline errors suppressed)" if _suppressed_network_warns else ""
            logger.warning(f"Transient Telegram network error: {err}{suppressed_note}")
            _last_network_warn_ts = now
            _suppressed_network_warns = 0
        else:
            _suppressed_network_warns += 1
        return

    logger.error("Unhandled exception occurred:", exc_info=err)
    if isinstance(update, Update) and update.effective_message and err is not None:
        try:
            safe_err = sanitize_secrets(str(err))[:300]
            await update.effective_message.reply_text(
                f"⚠️ <b>Internal Error:</b> <code>{html.escape(safe_err)}</code>",
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            pass


def run_bot():
    logger.info("Initializing Antigravity Remote Control with Interactive Controls & Session History...")
    if not ALLOWED_USER_IDS:
        pin = get_or_create_pairing_pin()
        msg = f"Bot unclaimed (Setup Mode). One-time pairing PIN: {pin} (send /claim {pin} in Telegram)"
        logger.info(msg)
        if sys.stdout is not None and hasattr(sys.stdout, "write"):
            try:
                print(f"\n[SETUP MODE] {msg}\n")
            except OSError:
                pass

    request_config = HTTPXRequest(
        connection_pool_size=16,
        read_timeout=35.0,
        write_timeout=35.0,
        connect_timeout=20.0,
        pool_timeout=20.0,
    )
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .request(request_config)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("claim", cmd_claim))
    app.add_handler(CommandHandler("sessions", cmd_sessions))
    app.add_handler(CommandHandler("attach", cmd_attach))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("autostart", cmd_autostart))
    app.add_handler(CommandHandler("startup", cmd_autostart))
    app.add_handler(CommandHandler("sync", cmd_sync))
    app.add_handler(CommandHandler("livesync", cmd_sync))
    app.add_handler(CommandHandler("mute", cmd_sync))
    app.add_handler(CommandHandler("unmute", cmd_sync))
    app.add_handler(CommandHandler("controls", cmd_controls))
    app.add_handler(CommandHandler("keys", cmd_controls))
    app.add_handler(CommandHandler("history", cmd_history))
    app.add_handler(CommandHandler("logs", cmd_logs))
    app.add_handler(CommandHandler("screenshot", cmd_screenshot))
    app.add_handler(CommandHandler("cd", cmd_cd))
    app.add_handler(CommandHandler("pwd", cmd_pwd))
    app.add_handler(CommandHandler("workspace", cmd_pwd))
    app.add_handler(CommandHandler("mkdir", cmd_mkdir))
    app.add_handler(CommandHandler("new", cmd_new))
    app.add_handler(CommandHandler("stop", cmd_stop))
    app.add_handler(CommandHandler("cancel", cmd_stop))
    app.add_handler(CommandHandler("help", cmd_start))
    app.add_handler(CallbackQueryHandler(handle_callback_query))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_prompt))
    app.add_error_handler(global_error_handler)

    logger.info("Antigravity Remote Control is polling with interactive terminal controls...")
    app.run_polling(
        poll_interval=0.5,
        timeout=20,
        bootstrap_retries=-1,
        drop_pending_updates=False,
    )


def main():
    configure_logging()

    if not check_single_instance():
        if sys.stdout is not None and hasattr(sys.stdout, "write"):
            try:
                print("\n====================================================")
                print("  [!] Antigravity Telegram Bot is already running.")
                print("====================================================")
            except OSError:
                pass
        sys.exit(2)

    if not BOT_TOKEN:
        logger.error("TELEGRAM_BOT_TOKEN is missing in .env")
        return

    restore_bot_state()

    consecutive_failures = 0
    while True:
        cycle_start = time.time()
        try:
            run_bot()
            logger.info("Antigravity Bot exited normally.")
            break
        except (KeyboardInterrupt, SystemExit):
            logger.info("Antigravity Bot terminated by user or system signal.")
            break
        except Exception as e:
            uptime = time.time() - cycle_start
            if uptime > 60:
                consecutive_failures = 0
            consecutive_failures += 1
            delay = min(60, 2 ** min(consecutive_failures, 5))
            logger.error(
                f"Antigravity Bot crashed unexpectedly: {e}. "
                f"Auto-restart attempt #{consecutive_failures} in {delay} seconds...",
                exc_info=True,
            )
            time.sleep(delay)


if __name__ == "__main__":
    main()
