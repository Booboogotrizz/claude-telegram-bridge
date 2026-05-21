# Claude Code Telegram Bridge

A daemon that bridges [Claude Code](https://claude.com/claude-code) sessions and Telegram, so you can answer Claude from your phone when you walk away from your desk.

## What it does

1. **Outbound** — when Claude Code fires a `Stop` or `Notification` hook AND your Windows machine has been idle long enough, it pushes the last assistant message to your Telegram bot as a notification.
2. **Inbound** — long-polls Telegram for replies. When you reply to a notification message OR send a plain message to a *pinned* session, it runs `claude --resume <session-id> -p "<your reply>"` headless and posts the result back as a reply.

A single chat thread on Telegram acts as the remote control surface for every Claude Code session on the machine.

## Features

- Per-session idle threshold (default 120s)
- Quiet hours (no pings between 23:00–07:00 by default)
- Multi-workspace aware — each notification is tagged with the workspace label
- **Two ways to dispatch a message:**
  - **Reply to a notification** → one-shot to that specific session (works even if nothing is pinned)
  - **Plain text message** → dispatched to your *pinned* session (`/use <prefix>` or `/use latest`)
- **Session discovery** — `/sessions` lists your 10 most recent Claude Code sessions across every workspace, with titles parsed from the first user prompt
- VS Code deep-link in the result message so one tap takes you back to the conversation
- HTML-formatted Telegram messages with automatic plain-text fallback on parse errors
- UTF-8 BOM-safe (PowerShell-written JSON files don't break the daemon)
- Hot config reload (edit `config.json` while running; no restart needed)

## Requirements

- Windows 10/11 (uses `GetLastInputInfo` for idle detection)
- Python 3.10+
- `claude` CLI on `PATH`
- A Telegram bot (talk to [@BotFather](https://t.me/BotFather))
- Your numeric Telegram chat ID (talk to [@userinfobot](https://t.me/userinfobot))

## Install

```powershell
git clone https://github.com/Booboogotrizz/claude-telegram-bridge
cd claude-telegram-bridge
pip install requests

# Configure
copy config.example.json config.json
notepad config.json   # fill in bot_token and chat IDs
```

## Wire up Claude Code hooks

Add to your Claude Code `settings.json`:

```json
{
  "hooks": {
    "Stop": [
      {
        "matcher": ".*",
        "hooks": [{
          "type": "command",
          "command": "powershell.exe -NoProfile -ExecutionPolicy Bypass -File C:\\path\\to\\claude-telegram-bridge\\hooks\\handle-hook.ps1 -Event Stop"
        }]
      }
    ],
    "Notification": [
      {
        "matcher": ".*",
        "hooks": [{
          "type": "command",
          "command": "powershell.exe -NoProfile -ExecutionPolicy Bypass -File C:\\path\\to\\claude-telegram-bridge\\hooks\\handle-hook.ps1 -Event Notification"
        }]
      }
    ],
    "UserPromptSubmit": [
      {
        "matcher": ".*",
        "hooks": [{
          "type": "command",
          "command": "powershell.exe -NoProfile -ExecutionPolicy Bypass -File C:\\path\\to\\claude-telegram-bridge\\hooks\\handle-hook.ps1 -Event UserPromptSubmit"
        }]
      }
    ]
  }
}
```

The `UserPromptSubmit` hook cancels a pending notification if you returned to the desk and answered Claude directly before the idle threshold elapsed.

## Run the daemon

Foreground (for testing):
```powershell
python daemon.py
```

Background-on-logon via Task Scheduler (silent, no console window):
1. Edit the paths inside `run-daemon.vbs` to match your clone location.
2. Create a scheduled task with trigger **At log on**, action **Start a program** pointing at `wscript.exe` with argument `C:\path\to\run-daemon.vbs`.
3. Set **Run only when user is logged on** and check **Hidden**.

## Telegram commands

### Session targeting

| Command | What it does |
|---|---|
| `/sessions` | List your 10 most recent Claude Code sessions (across all workspaces) with title, workspace, and age |
| `/use <prefix>` | Pin a session as the dispatch target for plain-text messages. Prefix = first few characters of the session ID (must be unique). |
| `/use latest` | Pin your most recently active session |
| `/pinned` | Show what's currently pinned |
| `/unpin` | Clear the pin |

### Sending messages

| Pattern | Behavior |
|---|---|
| **Plain text** (no slash, no reply) | Dispatched to your pinned session |
| **Reply to a notification** | One-shot to that specific session (overrides pin) |

### Status & info

| Command | What it does |
|---|---|
| `/help` | Short command reference |
| `/latest` | Show the most recent session driven from Telegram, with a VS Code deep-link |
| `/status` | Daemon health: Windows idle, quiet-hours state, pending count, threshold |
| `/history` | Active fork chains across workspaces |

### One-time setup helper

Run `python setup-bot-menu.py` once after first launch. It:
- Registers the command menu (so the `/` button in Telegram shows the right options)
- Sends a comprehensive command-reference message to the chat
- Pins that message so it's always at the top

## Configuration reference

See `config.example.json`. Key knobs:

| Key | Default | Notes |
|---|---|---|
| `idle_threshold_seconds` | 120 | Both record age AND OS idle must exceed this to ping |
| `poll_interval_seconds` | 30 | How often the outbound watcher checks for pending |
| `require_windows_idle` | true | Set false on a headless box |
| `quiet_hours_start` / `quiet_hours_end` | `"23:00"` / `"07:00"` | 24-hour, local time |
| `allowed_chat_ids` | `[]` | Replies from any other chat are silently dropped |
| `vscode_uri_template` | `vscode://anthropic.claude-code/open?session={session_id}` | Customize if you use a different IDE |

## How it actually works

```
┌─────────────────────────────────────────────────────────────┐
│  Claude Code (any session, any workspace)                   │
│      │                                                       │
│      ▼  fires Stop / Notification hook                      │
│  handle-hook.ps1 ── writes ──▶ pending/<session>.json       │
└─────────────────────────────────────────────────────────────┘
                       │
                       ▼
┌─────────────────────────────────────────────────────────────┐
│  daemon.py — two threads                                    │
│                                                              │
│  thread 1: pending watcher                                  │
│     - read pending/*.json                                   │
│     - if age >= threshold AND OS idle >= threshold:         │
│         POST sendMessage → Telegram                         │
│         move pending → sent/                                │
│                                                              │
│  thread 2: long-poll inbound                                │
│     - getUpdates(offset=...)                                │
│     - if user replied to a notification message:            │
│         look up original session_id                         │
│         run `claude --resume <id> -p "<reply>"`            │
│         POST result back to Telegram                        │
└─────────────────────────────────────────────────────────────┘
```

## Files

| File | Purpose |
|---|---|
| `daemon.py` | The bridge itself (Windows idle detection, long-polling, reply routing, session discovery, command handlers) |
| `hooks/handle-hook.ps1` | Called by Claude Code on every hook event |
| `config.example.json` | Template — copy to `config.json` |
| `setup-bot-menu.py` | Run once after first launch — registers the `/` command menu in Telegram and pins a comprehensive command reference message |
| `resume-latest.ps1` | Bind to a hotkey to open the most recent Telegram-driven session in VS Code |
| `run-daemon.vbs` | Launches the daemon hidden (for Scheduled Task autostart) |

### Runtime files (gitignored, created automatically)

| File | Purpose |
|---|---|
| `pending/` | Queue of notifications waiting to fire (one JSON per pending session) |
| `sent/` | Archive of fired notifications |
| `session-map.json` | Maps Telegram message IDs → Claude session IDs (used for reply routing) |
| `active-forks.json` | Tracks fork chains across multi-turn sessions |
| `pinned-target.json` | Currently pinned session for plain-text dispatch |
| `latest-session.txt` | Most recent session ID driven from Telegram |
| `telegram-offset.txt` | Telegram long-poll cursor |
| `daemon.log` / `hooks.log` | Operational logs |

## Security notes

- `config.json` contains your bot token — **never commit it**. The shipped `.gitignore` excludes it.
- The `allowed_chat_ids` whitelist means only YOUR chat can drive Claude. Anyone else who finds the bot is ignored.
- The bridge runs `claude --resume <id> -p "<text>"` with `shell=False` and the reply text as a single argv element — no shell-injection surface.
- Logs and the pending/sent directories may capture portions of your assistant messages. Treat the bridge directory as private.

## License

MIT
