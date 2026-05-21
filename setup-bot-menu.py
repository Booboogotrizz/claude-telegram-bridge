"""One-shot: register the bot's command menu, send a comprehensive command
reference message, and pin it in the chat. Re-run any time to refresh."""

import sys
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).parent))
from daemon import load_config, Telegram

cfg = load_config()
tg = Telegram(cfg["bot_token"])
chat = cfg["default_chat_id"]

# 1. Register the "/" menu
r = requests.post(
    f"{tg.base}/setMyCommands",
    json={
        "commands": [
            {"command": "sessions", "description": "List recent Claude sessions with titles"},
            {"command": "use",      "description": "Pin a session: /use <prefix> or /use latest"},
            {"command": "pinned",   "description": "Show currently pinned session"},
            {"command": "unpin",    "description": "Clear the pinned session"},
            {"command": "latest",   "description": "Show last Telegram-driven session + VS Code link"},
            {"command": "status",   "description": "Daemon health, pending count, idle time"},
            {"command": "history",  "description": "List active fork chains"},
            {"command": "help",     "description": "Full command reference"},
        ]
    },
    timeout=10,
)
print("setMyCommands:", r.status_code, r.json().get("ok"))

# 2. Send the comprehensive reference
ref = (
    "<b>Claude Code Telegram Bridge - Command Reference</b>\n"
    "\n"
    "<b>SESSION TARGETING</b>\n"
    "<code>/sessions</code> - list 10 most recent sessions with titles\n"
    "<code>/use &lt;prefix&gt;</code> - pin a session (prefix = first chars of ID)\n"
    "<code>/use latest</code> - pin your most recently active session\n"
    "<code>/pinned</code> - show what is currently pinned\n"
    "<code>/unpin</code> - clear the pin\n"
    "\n"
    "<b>SENDING MESSAGES</b>\n"
    "Plain text (no slash, no reply)\n"
    "  -> dispatched to your pinned session\n"
    "Reply to a notification\n"
    "  -> one-shot to that specific session (overrides pin)\n"
    "\n"
    "<b>STATUS &amp; INFO</b>\n"
    "<code>/latest</code> - last Telegram-driven session + VS Code link\n"
    "<code>/status</code> - daemon health, pending count, Windows idle\n"
    "<code>/history</code> - active fork chains across workspaces\n"
    "<code>/help</code> - short version of this list\n"
    "\n"
    "<b>HOW NOTIFICATIONS WORK</b>\n"
    "Bot pings you when Claude has been idle on a turn for the configured "
    "threshold (currently 2 min). Each notification is tagged with workspace + "
    "session ID prefix. Reply to it on Telegram to drive that session headless - "
    "result returns with a <code>vscode://...</code> link.\n"
    "\n"
    "<b>FILES &amp; CONFIG</b>\n"
    "Bridge: <code>(wherever you cloned this repo)</code>\n"
    "Config: <code>config.json</code> (hot-reloads every 30s)\n"
    "Logs: <code>daemon.log</code>, <code>hooks.log</code>"
)

result = tg.send_message(chat, ref)
msg_id = result.get("message_id") if result else None
print("sent message_id:", msg_id)

# 3. Pin
if msg_id:
    r = requests.post(
        f"{tg.base}/pinChatMessage",
        json={"chat_id": chat, "message_id": msg_id, "disable_notification": True},
        timeout=10,
    )
    print("pinChatMessage:", r.status_code, r.json())
