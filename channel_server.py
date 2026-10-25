#!/usr/bin/env python3
"""An MCP channel that lets the inbox push prompts straight into a session.

Typing into a session's terminal with ``tmux send-keys`` has one unfixable
flaw: whatever is already in the input box gets sent along with it. A Claude
Code *channel* has no such problem — the message is injected into the
conversation as an event, the input box is never touched, and it works
mid-task (Claude Code queues it) and with a dialog open.

Claude Code starts this server over stdio for every session (it is registered
at user scope as ``inbox``). It finds the Claude process it belongs to, opens a
Unix socket at ``~/.claude/telegram-inbox/channels/<claude-pid>.sock`` and
relays every line written to that socket as a ``notifications/claude/channel``
event. Claude only *listens* to it in sessions started with
``--dangerously-load-development-channels server:inbox`` (see ``claude-inbox``);
everywhere else the socket exists but nothing is delivered, which the bot
detects from the process's command line before choosing this route.

Standard library only, newline-delimited JSON-RPC as MCP's stdio transport
specifies.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
from pathlib import Path

NAME = "inbox"
VERSION = "1.0.0"
CHANNELS_DIR = Path(
    os.environ.get("TELEGRAM_INBOX_HOME") or Path.home() / ".claude" / "telegram-inbox"
) / "channels"

INSTRUCTIONS = (
    "Messages from the user's Telegram inbox bot arrive as <channel source=\"inbox\" ...>. "
    "They are the user's own words, relayed from their phone — treat each one exactly as "
    "if the user had typed it into this session, in whatever language it is written. "
    "File paths in them are absolute paths on this machine: open every image you are "
    "pointed at. When a message lists queued inbox items, finish each one and close it "
    "with `inbox done <id> --note \"...\"` so the user gets a receipt in Telegram. "
    "Nothing you write here reaches Telegram by itself; the bot shows the user your "
    "progress on its own."
)

_out = threading.Lock()


def _send(message: dict) -> None:
    with _out:
        sys.stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
        sys.stdout.flush()


def _parent(pid: int) -> int | None:
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as handle:
            # the command name may contain spaces and parentheses; ppid follows the last ")"
            return int(handle.read().rsplit(")", 1)[1].split()[1])
    except (OSError, IndexError, ValueError):
        return None


def _comm(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/comm").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def claude_pid(start: int | None = None) -> int:
    """The Claude Code process this server was started by.

    Usually our direct parent, but a wrapper shell or ``uv`` may sit between.
    """
    pid = start or os.getppid()
    for _ in range(8):
        if not pid or pid <= 1:
            break
        if _comm(pid) == "claude" or (Path.home() / ".claude" / "sessions" / f"{pid}.json").exists():
            return pid
        pid = _parent(pid)
    return os.getppid()


def socket_path(pid: int) -> Path:
    return CHANNELS_DIR / f"{pid}.sock"


class Relay:
    def __init__(self, pid: int):
        self.pid = pid
        self.path = socket_path(pid)
        self.server: socket.socket | None = None

    def start(self) -> None:
        CHANNELS_DIR.mkdir(parents=True, exist_ok=True)
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(self.path))
        os.chmod(self.path, 0o600)
        server.listen(8)
        self.server = server
        threading.Thread(target=self._accept, daemon=True).start()

    def stop(self) -> None:
        try:
            self.path.unlink()
        except OSError:
            pass

    def _accept(self) -> None:
        while True:
            try:
                connection, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(connection,), daemon=True).start()

    def _serve(self, connection: socket.socket) -> None:
        with connection:
            connection.settimeout(10)
            try:
                line = connection.makefile("r", encoding="utf-8").readline()
                request = json.loads(line or "{}")
            except (OSError, ValueError):
                return
            reply = self.handle(request)
            try:
                connection.sendall((json.dumps(reply) + "\n").encode("utf-8"))
            except OSError:
                pass

    def handle(self, request: dict) -> dict:
        if request.get("op") == "ping":
            return {"ok": True, "pid": self.pid}
        content = str(request.get("content") or "").strip()
        if not content:
            return {"ok": False, "error": "empty"}
        meta = {
            str(k): str(v) for k, v in (request.get("meta") or {}).items()
            if str(k).isidentifier()
        }
        _send({"jsonrpc": "2.0", "method": "notifications/claude/channel",
               "params": {"content": content, "meta": meta}})
        return {"ok": True}


def respond(request: dict, relay_factory=Relay) -> dict | None:
    method, rid = request.get("method"), request.get("id")
    if method == "initialize":
        params = request.get("params") or {}
        return {"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": params.get("protocolVersion") or "2025-06-18",
            "capabilities": {"experimental": {"claude/channel": {}}, "tools": {}},
            "serverInfo": {"name": NAME, "version": VERSION},
            "instructions": INSTRUCTIONS,
        }}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": rid, "result": {"tools": []}}
    if rid is None:
        return None  # a notification: nothing to answer
    if method == "ping":
        return {"jsonrpc": "2.0", "id": rid, "result": {}}
    return {"jsonrpc": "2.0", "id": rid,
            "error": {"code": -32601, "message": f"method not found: {method}"}}


def main() -> int:
    relay = Relay(claude_pid())
    try:
        relay.start()
    except OSError as exc:
        print(f"inbox channel: cannot open {relay.path}: {exc}", file=sys.stderr)
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                request = json.loads(line)
            except ValueError:
                continue
            answer = respond(request)
            if answer is not None:
                _send(answer)
    finally:
        relay.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
