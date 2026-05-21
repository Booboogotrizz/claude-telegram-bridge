"""
Claude Code Telegram Bridge daemon.

Two responsibilities:
  1. Outbound: watch pending/ for hook-written notification records, fire
     Telegram messages when (record age >= idle_threshold) AND (Windows
     has been idle >= idle_threshold).
  2. Inbound: long-poll Telegram for replies. When the user replies to a
     notification message, resolve to the corresponding session ID and
     run `claude --resume <id> -p "<reply>"` headless.

Run via:
    python daemon.py            (foreground)
    python daemon.py --once     (process one poll cycle and exit, for testing)
"""

from __future__ import annotations

import argparse
import ctypes
import html
import json
import logging
import os
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from datetime import datetime, time as dtime
from pathlib import Path
from typing import Any

import requests

BRIDGE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BRIDGE_DIR / "config.json"
PENDING_DIR = BRIDGE_DIR / "pending"
SENT_DIR = BRIDGE_DIR / "sent"
LOG_PATH = BRIDGE_DIR / "daemon.log"
SESSION_MAP_PATH = BRIDGE_DIR / "session-map.json"
ACTIVE_FORKS_PATH = BRIDGE_DIR / "active-forks.json"
LATEST_SESSION_PATH = BRIDGE_DIR / "latest-session.txt"
OFFSET_PATH = BRIDGE_DIR / "telegram-offset.txt"
PINNED_TARGET_PATH = BRIDGE_DIR / "pinned-target.json"
CLAUDE_PROJECTS_DIR = Path.home() / ".claude" / "projects"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.FileHandler(LOG_PATH, encoding="utf-8"), logging.StreamHandler()],
)
log = logging.getLogger("bridge")


# ---------- Windows idle time ----------

class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


def windows_idle_seconds() -> int:
    info = LASTINPUTINFO()
    info.cbSize = ctypes.sizeof(LASTINPUTINFO)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
        return 0
    millis = ctypes.windll.kernel32.GetTickCount() - info.dwTime
    return max(0, millis // 1000)


# ---------- Config / state ----------

def load_config() -> dict[str, Any]:
    with CONFIG_PATH.open(encoding="utf-8") as f:
        return json.load(f)


def load_json(path: Path, default):
    if not path.exists():
        return default
    try:
        # utf-8-sig strips a leading BOM if present (PowerShell writes them by default)
        with path.open(encoding="utf-8-sig") as f:
            return json.load(f)
    except json.JSONDecodeError as e:
        log.error(f"malformed JSON in {path.name}: {e}")
        return default
    except Exception as e:
        log.error(f"failed to read {path.name}: {e}")
        return default


def save_json(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    tmp.replace(path)


def in_quiet_hours(cfg: dict[str, Any]) -> bool:
    start = cfg.get("quiet_hours_start")
    end = cfg.get("quiet_hours_end")
    if not start or not end:
        return False
    now = datetime.now().time()
    s = dtime.fromisoformat(start)
    e = dtime.fromisoformat(end)
    if s <= e:
        return s <= now <= e
    return now >= s or now <= e


# ---------- Telegram API ----------

class Telegram:
    def __init__(self, token: str):
        self.base = f"https://api.telegram.org/bot{token}"
        self.session = requests.Session()

    def send_message(self, chat_id: int, text: str, reply_to: int | None = None, parse_mode: str | None = "HTML") -> dict | None:
        data = {
            "chat_id": chat_id,
            "text": text,
            "disable_web_page_preview": True,
            **({"reply_to_message_id": reply_to} if reply_to else {}),
        }
        if parse_mode:
            data["parse_mode"] = parse_mode
        try:
            r = self.session.post(f"{self.base}/sendMessage", data=data, timeout=15)
            r.raise_for_status()
            return r.json().get("result")
        except requests.HTTPError as e:
            # If formatting failed, retry once as plain text (no parse_mode) so message gets through.
            status = e.response.status_code if e.response is not None else None
            if status == 400 and parse_mode is not None:
                log.warning(f"send_message {parse_mode} failed (400), retrying plain")
                plain = self._strip_html(text)
                return self.send_message(chat_id, plain, reply_to=reply_to, parse_mode=None)
            log.error(f"send_message failed: {e}")
            return None
        except Exception as e:
            log.error(f"send_message failed: {e}")
            return None

    @staticmethod
    def _strip_html(text: str) -> str:
        import re
        text = re.sub(r"<[^>]+>", "", text)
        return html.unescape(text)

    def get_updates(self, offset: int, timeout: int = 25) -> list[dict]:
        try:
            r = self.session.get(
                f"{self.base}/getUpdates",
                params={"offset": offset, "timeout": timeout, "allowed_updates": json.dumps(["message"])},
                timeout=timeout + 10,
            )
            r.raise_for_status()
            return r.json().get("result", [])
        except Exception as e:
            log.error(f"get_updates failed: {e}")
            return []


# ---------- Session discovery ----------

def decode_workspace_dir(encoded: str) -> str:
    """Reverse the Claude Code project-dir encoding. 'C--Users-yourname' -> 'C:\\Users\\yourname'.
    The encoding replaces ':' and path separators with '-'."""
    if not encoded:
        return ""
    parts = encoded.split("-")
    # First part is drive letter (uppercased to look canonical)
    if parts and len(parts[0]) == 1:
        parts[0] = parts[0].upper() + ":"
    # Empty strings between dashes happen when path had '\' after drive — skip them
    cleaned = [p for p in parts if p]
    return "\\".join(cleaned)


def extract_session_meta(jsonl_path: Path) -> tuple[str, str]:
    """Read a session JSONL, return (title, cwd) from the first user message.
    Title is the first ~80 chars of the user's first prompt. Empty if not found."""
    title = ""
    cwd = ""
    try:
        with jsonl_path.open(encoding="utf-8-sig", errors="replace") as f:
            for i, line in enumerate(f):
                if i > 50:  # stop scanning past first 50 entries
                    break
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if obj.get("type") == "summary" and obj.get("summary"):
                    title = str(obj["summary"]).strip()
                    if cwd:
                        break
                if obj.get("type") == "user":
                    if not cwd:
                        cwd = str(obj.get("cwd") or "")
                    if not title:
                        msg = obj.get("message", {})
                        content = msg.get("content") if isinstance(msg, dict) else None
                        text = ""
                        if isinstance(content, str):
                            text = content
                        elif isinstance(content, list):
                            for b in content:
                                if isinstance(b, dict) and b.get("type") == "text":
                                    text = b.get("text", "")
                                    break
                        text = text.strip().replace("\n", " ").replace("\r", " ")
                        # skip command/system-generated user messages
                        if text and not text.startswith("<") and not text.startswith("[Request"):
                            title = text
                    if title and cwd:
                        break
    except Exception:
        pass
    if len(title) > 80:
        title = title[:77].rstrip() + "…"
    return title or "(no title)", cwd


def list_recent_sessions(limit: int = 10) -> list[dict]:
    """Enumerate session JSONLs across all workspaces, sorted by mtime descending."""
    if not CLAUDE_PROJECTS_DIR.exists():
        return []
    out = []
    for ws_dir in CLAUDE_PROJECTS_DIR.iterdir():
        if not ws_dir.is_dir():
            continue
        for f in ws_dir.glob("*.jsonl"):
            try:
                st = f.stat()
            except OSError:
                continue
            out.append({
                "session_id": f.stem,
                "_path": f,
                "workspace_label": ws_dir.name.split("-")[-1] or ws_dir.name,
                "project_dir_guess": decode_workspace_dir(ws_dir.name),
                "mtime": st.st_mtime,
                "size": st.st_size,
            })
    out.sort(key=lambda x: x["mtime"], reverse=True)
    out = out[:limit]
    # Enrich top N with title + real cwd
    for s in out:
        title, cwd = extract_session_meta(s["_path"])
        s["title"] = title
        s["project_dir"] = cwd or s["project_dir_guess"]
        if cwd:
            # Refine workspace label to dir leaf
            s["workspace_label"] = Path(cwd).name or s["workspace_label"]
        del s["_path"]
    return out


def find_session_by_prefix(prefix: str) -> dict | None:
    """Find a session whose ID starts with the given prefix. Prefix must be unique."""
    prefix = prefix.strip().lower()
    if prefix == "latest":
        recent = list_recent_sessions(limit=1)
        return recent[0] if recent else None
    matches = [s for s in list_recent_sessions(limit=100) if s["session_id"].lower().startswith(prefix)]
    if len(matches) == 1:
        return matches[0]
    return None  # ambiguous or no match


# ---------- Outbound: pending watcher ----------

def format_notification(record: dict) -> str:
    workspace = html.escape(str(record.get("workspace_label", "claude")))
    hook = html.escape(str(record.get("hook", "stop")))
    message = html.escape(str(record.get("message", "(no message captured)"))[:1200])
    session_id = html.escape(str(record.get("session_id", "?"))[:8])
    ts = html.escape(str(record.get("timestamp", "")))
    icon = "🔔" if hook == "notification" else "⏸"
    return (
        f"{icon} <b>[{workspace}]</b> idle\n\n"
        f"<i>{hook}</i> · <code>{session_id}</code> · {ts}\n\n"
        f"{message}\n\n"
        f"↩ Reply to this message to respond"
    )


def process_pending(cfg: dict, tg: Telegram) -> None:
    if in_quiet_hours(cfg):
        return

    threshold = cfg.get("idle_threshold_seconds", 240)
    require_idle = cfg.get("require_windows_idle", True)
    default_chat = cfg.get("default_chat_id")
    if not default_chat:
        log.error("no default_chat_id configured")
        return

    now = time.time()
    idle_secs = windows_idle_seconds()

    for path in sorted(PENDING_DIR.glob("*.json")):
        try:
            record = load_json(path, None)
            if not record:
                continue

            written_at = record.get("written_at", now)
            age = now - written_at
            if age < threshold:
                continue
            if require_idle and idle_secs < threshold:
                continue

            session_id = record["session_id"]
            active_forks = load_json(ACTIVE_FORKS_PATH, {})
            existing = active_forks.get(session_id)

            text = format_notification(record)
            reply_to = existing.get("last_telegram_message_id") if existing else None
            sent = tg.send_message(default_chat, text, reply_to=reply_to)
            if not sent:
                continue

            telegram_msg_id = sent["message_id"]
            session_map = load_json(SESSION_MAP_PATH, {})
            session_map[str(telegram_msg_id)] = {
                "original_session": session_id,
                "active_session": (existing or {}).get("active_session", session_id),
                "workspace": record.get("workspace_label", ""),
                "project_dir": record.get("project_dir", ""),
                "sent_at": now,
            }
            save_json(SESSION_MAP_PATH, session_map)

            active_forks.setdefault(session_id, {
                "active_session": session_id,
                "project_dir": record.get("project_dir", ""),
                "workspace_label": record.get("workspace_label", ""),
            })
            active_forks[session_id]["last_telegram_message_id"] = telegram_msg_id
            save_json(ACTIVE_FORKS_PATH, active_forks)

            stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
            SENT_DIR.mkdir(parents=True, exist_ok=True)
            path.rename(SENT_DIR / f"{stamp}-{path.name}")
            log.info(f"fired notification for session {session_id[:8]} ({record.get('workspace_label')})")
        except Exception as e:
            log.exception(f"failed to process {path.name}: {e}")


# ---------- Inbound: reply handler ----------

def run_claude_headless(project_dir: str, session_id: str, reply: str) -> tuple[bool, str]:
    """Run `claude --resume <id> -p <reply>` in project_dir. Returns (ok, output_tail)."""
    cmd = ["claude", "--resume", session_id, "-p", reply]
    try:
        proc = subprocess.run(
            cmd,
            cwd=project_dir if project_dir and Path(project_dir).exists() else None,
            capture_output=True,
            text=True,
            timeout=60 * 30,
            shell=False,
        )
        ok = proc.returncode == 0
        out = (proc.stdout or "") + ("\n[stderr]\n" + proc.stderr if proc.stderr else "")
        return ok, out[-3000:]
    except subprocess.TimeoutExpired:
        return False, "Claude run exceeded 30 min timeout."
    except FileNotFoundError:
        return False, "`claude` CLI not found in PATH."
    except Exception as e:
        return False, f"exception: {e}"


def handle_reply(cfg: dict, tg: Telegram, msg: dict) -> None:
    chat_id = msg["chat"]["id"]
    allowed = set(cfg.get("allowed_chat_ids", []))
    if allowed and chat_id not in allowed:
        log.warning(f"ignored message from unauthorized chat {chat_id}")
        return

    text = (msg.get("text") or "").strip()
    if not text:
        return

    if text.startswith("/"):
        handle_command(cfg, tg, chat_id, text)
        return

    reply_to = msg.get("reply_to_message")
    target_session: str
    project_dir: str
    label: str

    if reply_to:
        # Reply-to-notification path: route to that specific session
        session_map = load_json(SESSION_MAP_PATH, {})
        parent_id = str(reply_to["message_id"])
        entry = session_map.get(parent_id)
        if not entry:
            tg.send_message(chat_id, f"No session found for replied message <code>{parent_id}</code>. It may have expired.")
            return
        target_session = entry["active_session"]
        project_dir = entry.get("project_dir") or os.path.expanduser("~")
        label = entry.get("workspace", "claude")
    else:
        # Plain-text path: dispatch to pinned target
        pinned = load_json(PINNED_TARGET_PATH, None)
        if not pinned:
            tg.send_message(chat_id, (
                "No session pinned. Use <code>/sessions</code> to list, then "
                "<code>/use &lt;prefix&gt;</code> to pin a target. "
                "Or <code>/use latest</code> to pin your most recent session."
            ))
            return
        target_session = pinned["session_id"]
        project_dir = pinned.get("project_dir") or os.path.expanduser("~")
        label = pinned.get("workspace_label", "claude")

    label_esc = html.escape(label)
    tg.send_message(chat_id, f"▶ <b>[{label_esc}]</b> dispatching to <code>{html.escape(target_session[:8])}</code>…", reply_to=msg["message_id"])
    ok, tail = run_claude_headless(project_dir, target_session, text)

    LATEST_SESSION_PATH.write_text(target_session, encoding="utf-8")

    uri = cfg.get("vscode_uri_template", "vscode://anthropic.claude-code/open?session={session_id}").format(session_id=target_session)
    status = "✅" if ok else "❌"
    body = tail.strip() or "(no output)"
    if len(body) > 1500:
        body = body[:1500] + "\n…(truncated)"
    reply_text = (
        f"{status} <b>[{label_esc}]</b> finished\n\n"
        f"<pre>{html.escape(body)}</pre>\n\n"
        f"▶ Open in VS Code: {html.escape(uri)}"
    )
    tg.send_message(chat_id, reply_text, reply_to=msg["message_id"])


def handle_command(cfg: dict, tg: Telegram, chat_id: int, text: str) -> None:
    cmd = text.split()[0].lower()
    if cmd in {"/start", "/help"}:
        tg.send_message(chat_id, (
            "<b>Claude Code Telegram Bridge</b>\n\n"
            "I notify you when a Claude Code session goes idle, and forward your replies back to the session. "
            "You can also send a plain message any time and it'll be dispatched to your <b>pinned</b> session.\n\n"
            "<b>Commands:</b>\n"
            "<code>/sessions</code> — list recent sessions across all workspaces\n"
            "<code>/use &lt;prefix&gt;</code> — pin a session as the plain-text target\n"
            "<code>/use latest</code> — pin your most recent session\n"
            "<code>/pinned</code> — show what's pinned\n"
            "<code>/unpin</code> — clear the pin\n"
            "<code>/latest</code> — last Telegram-driven session (with VS Code link)\n"
            "<code>/status</code> — daemon + Windows idle status\n"
            "<code>/history</code> — active fork chains"
        ))
    elif cmd == "/sessions":
        sessions = list_recent_sessions(limit=10)
        if not sessions:
            tg.send_message(chat_id, "No sessions found.")
            return
        now = time.time()
        lines = ["<b>Recent sessions</b> (newest first):"]
        for s in sessions:
            age = int(now - s["mtime"])
            if age < 60:
                age_s = f"{age}s ago"
            elif age < 3600:
                age_s = f"{age // 60}m ago"
            elif age < 86400:
                age_s = f"{age // 3600}h ago"
            else:
                age_s = f"{age // 86400}d ago"
            sid = html.escape(s["session_id"][:8])
            ws = html.escape(s["workspace_label"])
            title = html.escape(s.get("title", "(no title)"))
            lines.append(f"• <code>{sid}</code> · {ws} · {age_s}\n   <i>{title}</i>")
        lines.append("\nPin one with <code>/use &lt;prefix&gt;</code>.")
        tg.send_message(chat_id, "\n".join(lines))
    elif cmd == "/use":
        parts = text.split(maxsplit=1)
        if len(parts) < 2:
            tg.send_message(chat_id, "Usage: <code>/use &lt;prefix&gt;</code> or <code>/use latest</code>")
            return
        found = find_session_by_prefix(parts[1])
        if not found:
            tg.send_message(chat_id, f"No unique session matched <code>{html.escape(parts[1])}</code>. Try <code>/sessions</code> to see options.")
            return
        save_json(PINNED_TARGET_PATH, found)
        title = html.escape(found.get("title", ""))
        tg.send_message(chat_id, (
            f"📌 Pinned <code>{html.escape(found['session_id'][:8])}</code> "
            f"({html.escape(found['workspace_label'])})\n"
            f"<i>{title}</i>\n\n"
            f"Send any plain message and it'll be dispatched here."
        ))
    elif cmd == "/pinned":
        pinned = load_json(PINNED_TARGET_PATH, None)
        if not pinned:
            tg.send_message(chat_id, "Nothing pinned. Use <code>/use &lt;prefix&gt;</code> or <code>/use latest</code>.")
        else:
            tg.send_message(chat_id, (
                f"📌 Pinned: <code>{html.escape(pinned['session_id'])}</code>\n"
                f"Workspace: {html.escape(pinned.get('workspace_label', '?'))}\n"
                f"Dir: <code>{html.escape(pinned.get('project_dir', '?'))}</code>"
            ))
    elif cmd == "/unpin":
        if PINNED_TARGET_PATH.exists():
            PINNED_TARGET_PATH.unlink()
            tg.send_message(chat_id, "Pin cleared.")
        else:
            tg.send_message(chat_id, "Nothing was pinned.")
    elif cmd == "/latest":
        latest = LATEST_SESSION_PATH.read_text(encoding="utf-8").strip() if LATEST_SESSION_PATH.exists() else None
        if latest:
            uri = cfg["vscode_uri_template"].format(session_id=latest)
            tg.send_message(chat_id, f"Latest session: <code>{html.escape(latest)}</code>\n▶ {html.escape(uri)}")
        else:
            tg.send_message(chat_id, "No sessions driven yet.")
    elif cmd == "/status":
        idle = windows_idle_seconds()
        quiet = "yes" if in_quiet_hours(cfg) else "no"
        pending = len(list(PENDING_DIR.glob("*.json")))
        tg.send_message(chat_id, (
            f"<b>Bridge status</b>\n"
            f"Windows idle: {idle}s\n"
            f"Quiet hours: {quiet}\n"
            f"Pending notifications: {pending}\n"
            f"Threshold: {cfg.get('idle_threshold_seconds', 240)}s"
        ))
    elif cmd == "/history":
        active = load_json(ACTIVE_FORKS_PATH, {})
        if not active:
            tg.send_message(chat_id, "No active sessions.")
            return
        lines = ["<b>Active sessions:</b>"]
        for orig, info in list(active.items())[-10:]:
            sid = html.escape(info.get('active_session', orig)[:8])
            ws = html.escape(info.get('workspace_label', '?'))
            lines.append(f"• <code>{sid}</code> — {ws}")
        tg.send_message(chat_id, "\n".join(lines))
    else:
        tg.send_message(chat_id, f"Unknown command <code>{html.escape(cmd)}</code>. Try /help.")


# ---------- Main loops ----------

def long_poll_loop(cfg: dict, tg: Telegram) -> None:
    offset = 0
    if OFFSET_PATH.exists():
        try:
            offset = int(OFFSET_PATH.read_text().strip()) + 1
        except ValueError:
            pass
    log.info(f"long-poll starting from offset {offset}")
    while True:
        updates = tg.get_updates(offset=offset, timeout=25)
        for upd in updates:
            offset = upd["update_id"] + 1
            OFFSET_PATH.write_text(str(upd["update_id"]), encoding="utf-8")
            msg = upd.get("message")
            if msg:
                try:
                    handle_reply(cfg, tg, msg)
                except Exception as e:
                    log.exception(f"reply handler crashed: {e}")


def pending_loop(initial_cfg: dict, tg: Telegram) -> None:
    interval = initial_cfg.get("poll_interval_seconds", 30)
    log.info(f"pending-watch starting (interval {interval}s)")
    last_health = 0.0
    while True:
        try:
            cfg = load_config()  # hot-reload each cycle so config edits apply without restart
            process_pending(cfg, tg)
            now = time.time()
            if now - last_health > 300:  # health log every 5 min
                pend_count = len(list(PENDING_DIR.glob("*.json")))
                log.info(f"health: pending={pend_count} idle={windows_idle_seconds()}s threshold={cfg.get('idle_threshold_seconds')}s require_idle={cfg.get('require_windows_idle')}")
                last_health = now
        except Exception as e:
            log.exception(f"pending loop error: {e}")
        time.sleep(interval)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="process pending once then exit (testing)")
    args = parser.parse_args()

    PENDING_DIR.mkdir(parents=True, exist_ok=True)
    SENT_DIR.mkdir(parents=True, exist_ok=True)
    cfg = load_config()
    tg = Telegram(cfg["bot_token"])

    if args.once:
        process_pending(cfg, tg)
        return

    log.info("Claude Code Telegram Bridge starting")
    t = threading.Thread(target=pending_loop, args=(cfg, tg), daemon=True)
    t.start()
    long_poll_loop(cfg, tg)


if __name__ == "__main__":
    sys.exit(main() or 0)
