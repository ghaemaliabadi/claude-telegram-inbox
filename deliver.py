"""Hand a prompt to a Claude Code session.

Three routes, tried in this order:

* **channel** — when the session was started with the inbox channel loaded
  (``claude-inbox``), the prompt is pushed through ``channel_server.py`` as a
  channel event. The input box is never touched, so a half-written draft stays
  exactly where it was, and it works mid-task and with a dialog open.
* **tmux** — when the session is running in a pane, the text is typed into it
  with ``send-keys``, exactly as if you had typed it yourself. You see it land
  in your terminal, and Claude Code queues it if it is mid-task. A draft in
  the box is stashed first (Claude Code's Ctrl+S), so only the prompt is sent
  and the draft comes back by itself afterwards.
* **headless** — when nothing is running, ``claude -p --resume <id>
  --fork-session`` continues the conversation in a fresh session id, so it can
  never race a live session over the same transcript.

`deliver()` never starts the headless run itself; it returns the command for
the caller to run in the background and report on.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import socket
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

LOG = logging.getLogger("telegram-inbox.deliver")

# The Claude Code input box is the last line beginning with this marker.
PROMPT_MARKER = "❯"
# The TUI fences the input box with horizontal rules. Reading the region
# between the last two is steadier than guessing from the last line that
# happens to contain the marker, and it catches a draft that has wrapped.
_RULE_CHARS = "─━┄┈"
_MIN_RULE = 8
# Characters the TUI paints inside an otherwise empty box.
_BOX_FILLER = " \t\xa0  ​│┃"

TMUX_BIN = "tmux"
CHANNEL_NAME = "server:inbox"
CHANNELS_DIR = Path(
    os.environ.get("TELEGRAM_INBOX_HOME") or Path.home() / ".claude" / "telegram-inbox"
) / "channels"

# systemd hands a user service a bare PATH, and the Claude CLI normally lives in
# ~/.local/bin, so "claude" alone resolves in a shell but not in the daemon.
CLAUDE_CANDIDATES = (
    Path.home() / ".local/bin/claude",
    Path.home() / ".claude/local/claude",
    Path("/usr/local/bin/claude"),
    Path("/opt/homebrew/bin/claude"),
)


def resolve_claude(which=shutil.which, candidates=CLAUDE_CANDIDATES) -> str | None:
    """Absolute path to the Claude CLI, or None if it is not installed."""
    found = which("claude")
    if found:
        return found
    for candidate in candidates:
        path = Path(candidate)
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    return None


@dataclass
class Delivery:
    ok: bool
    method: str  # "channel" | "tmux" | "headless" | "none"
    detail: str = ""
    # why tmux was not used: "" | "no_tmux" | "closed" | "pane_gone"
    reason: str = ""
    command: list[str] = field(default_factory=list)
    cwd: Path | None = None


def flatten(text: str) -> str:
    """One line, because Enter submits: a newline mid-prompt would send half."""
    return " ".join(text.split())


def _is_rule(line: str) -> bool:
    """A box border, including the titled kind: "──── karno ────"."""
    solid = line.strip()
    if not solid:
        return False
    drawn = sum(1 for c in solid if c in _RULE_CHARS)
    visible = sum(1 for c in solid if not c.isspace())
    return drawn >= _MIN_RULE and drawn >= visible * 0.6


def input_box_state(pane_text: str) -> str:
    """What the session's prompt looks like: "empty", "draft" or "unknown".

    The input box is the region the TUI fences between two horizontal rules.
    When those rules are not there we are not looking at an input box at all —
    a modal is open (Claude Code also uses "❯" to mark the selected option in
    its dialogs), or the pane has not painted yet. That is "unknown" rather
    than "empty", because typing a prompt into a dialog answers the dialog.

    Best effort either way: it reads rendered output, so callers must be able
    to override it.
    """
    lines = pane_text.splitlines()
    rules = [i for i, line in enumerate(lines) if _is_rule(line)]
    if len(rules) < 2:
        return "unknown"
    region = lines[rules[-2] + 1:rules[-1]]
    content = " ".join(region)
    if PROMPT_MARKER not in content:
        return "unknown"
    typed = content.split(PROMPT_MARKER, 1)[1]
    return "draft" if typed.strip(_BOX_FILLER).strip() else "empty"


def input_box_busy(pane_text: str) -> bool:
    """True unless the prompt is provably an empty input box."""
    return input_box_state(pane_text) != "empty"


_SGR = re.compile(r"\x1b\[([0-9;:]*)m")
_OTHER_ESC = re.compile(r"\x1b(?:\[[0-9;?]*[A-Za-ln-z]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[()][A-Z0-9])")


def strip_dim(ansi: str) -> str:
    """Plain text of a coloured capture, minus everything drawn dim.

    An empty Claude Code prompt shows a dim placeholder ("Try \"fix lint
    errors\"") that reads exactly like a draft in plain text; the dim
    attribute (SGR 2) is the only thing that tells them apart.
    """
    out = []
    dim = False
    for line in ansi.split("\n"):
        line = _OTHER_ESC.sub("", line)
        position = 0
        kept = []
        for match in _SGR.finditer(line):
            if not dim:
                kept.append(line[position:match.start()])
            position = match.end()
            for code in (match.group(1) or "0").replace(":", ";").split(";"):
                if code in ("", "0", "22"):
                    dim = False
                elif code == "2":
                    dim = True
        if not dim:
            kept.append(line[position:])
        out.append("".join(kept))
    return "\n".join(out)


def _tmux(run, *args, timeout: int = 10):
    return run([TMUX_BIN, *args], capture_output=True, text=True, timeout=timeout)


def _pane_alive(run, pane: str) -> bool:
    try:
        result = _tmux(run, "display-message", "-p", "-t", pane, "#{pane_id}")
    except Exception as exc:
        LOG.info("tmux is not answering: %s", exc)
        return False
    return result.returncode == 0 and pane in (result.stdout or "")


def _pane_state(run, pane: str) -> str:
    try:
        result = _tmux(run, "capture-pane", "-e", "-p", "-t", pane)
    except Exception:
        return "unknown"
    return input_box_state(strip_dim(result.stdout or ""))


def _cmdline(pid: int) -> list[str]:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return []
    return [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]


def channel_enabled(pid: int | None, cmdline=_cmdline) -> bool:
    """Was this Claude process started listening to the inbox channel?

    Every session runs the channel server, but Claude Code only acts on its
    events when the channel was named on the command line.
    """
    if not pid:
        return False
    args = cmdline(int(pid))
    for index, arg in enumerate(args):
        name, _, inline = arg.partition("=")
        if name in ("--channels", "--dangerously-load-development-channels"):
            values = inline.split(",") if inline else []
            for following in args[index + 1:]:
                if following.startswith("-"):
                    break
                values.extend(following.split(","))
            if CHANNEL_NAME in (v.strip() for v in values):
                return True
    return False


def channel_socket(session, channels_dir: Path | None = None) -> Path | None:
    if not getattr(session, "live", False) or not getattr(session, "pid", None):
        return None
    path = (channels_dir or CHANNELS_DIR) / f"{session.pid}.sock"
    return path if path.exists() else None


def _channel_request(path: Path, payload: dict, timeout: float = 5.0) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(timeout)
        client.connect(str(path))
        client.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        data = b""
        while not data.endswith(b"\n"):
            chunk = client.recv(4096)
            if not chunk:
                break
            data += chunk
    return json.loads(data.decode("utf-8") or "{}")


def push_channel(session, text: str, meta: dict | None = None,
                 channels_dir: Path | None = None, enabled=channel_enabled) -> Delivery | None:
    """Deliver through the channel, or None when this session has no channel."""
    path = channel_socket(session, channels_dir)
    if not path or not enabled(session.pid):
        return None
    try:
        reply = _channel_request(path, {"content": text, "meta": meta or {}})
    except (OSError, ValueError) as exc:
        LOG.info("channel %s did not answer: %s", path, exc)
        return None
    if not reply.get("ok"):
        return None
    return Delivery(True, "channel", f"pushed through the inbox channel of pid {session.pid}",
                    cwd=Path(session.cwd) if session.cwd else None)


def stash_draft(run, pane: str, sleep=time.sleep) -> bool:
    """Park whatever is typed in the box with Claude Code's Ctrl+S stash.

    Claude Code puts a stashed prompt back into the box by itself as soon as
    the next one is submitted, so nothing the user was writing is lost.
    """
    try:
        _tmux(run, "send-keys", "-t", pane, "C-s")
    except Exception:
        return False
    for _ in range(6):
        sleep(0.25)
        if _pane_state(run, pane) == "empty":
            return True
    return False


def send_keys(session, *keys: str, run=subprocess.run) -> bool:
    """Press keys in a session's pane: "Escape", "C-c", "Enter"…"""
    pane = getattr(session, "tmux_pane", None)
    if not pane or not _pane_alive(run, pane):
        return False
    try:
        _tmux(run, "send-keys", "-t", pane, *keys)
    except Exception:
        return False
    return True


def type_line(session, text: str, run=subprocess.run, sleep=time.sleep) -> Delivery:
    """Type a slash command ("/compact", "/model opus") into a live pane.

    Slash commands only work as typed input — a channel event is a message,
    not a command — so this is tmux or nothing.
    """
    pane = getattr(session, "tmux_pane", None)
    if not getattr(session, "live", False) or not pane or not _pane_alive(run, pane):
        return Delivery(False, "none", "that session is not open in tmux", reason="no_tmux")
    state = _pane_state(run, pane)
    if state == "draft" and not stash_draft(run, pane, sleep):
        return Delivery(False, "none", "could not move the draft out of the way", reason="busy")
    if state == "unknown":
        return Delivery(False, "none", f"pane {pane} is not showing a prompt", reason="unclear")
    try:
        _tmux(run, "send-keys", "-t", pane, "-l", "--", flatten(text))
        sleep(0.15)
        _tmux(run, "send-keys", "-t", pane, "Enter")
    except Exception as exc:
        return Delivery(False, "none", f"tmux refused the keystrokes: {exc}")
    return Delivery(True, "tmux", f"typed into pane {pane}")


def capture(session, ansi: bool = False, run=subprocess.run, lines: int = 0) -> str:
    """What the session's pane shows right now (with colours when `ansi`)."""
    pane = getattr(session, "tmux_pane", None)
    if not pane:
        return ""
    args = ["capture-pane", "-p", "-t", pane]
    if ansi:
        args.insert(1, "-e")
    if lines:
        args += ["-S", f"-{lines}"]
    try:
        result = _tmux(run, *args)
    except Exception:
        return ""
    return result.stdout or "" if result.returncode == 0 else ""


def deliver(
    session,
    text: str,
    *,
    run=subprocess.run,
    allow_headless: bool = True,
    claude_bin: str | None = "",
    force: bool = False,
    meta: dict | None = None,
    channel=push_channel,
    sleep=time.sleep,
) -> Delivery:
    """Hand `text` to `session`. `claude_bin=""` means look it up.

    `force` types into the pane even when it does not look like an input box
    (a heuristic over rendered output, so it can be wrong). A draft in the box
    never blocks delivery any more: it is stashed and comes back afterwards.
    """
    if claude_bin == "":
        claude_bin = resolve_claude()
    if not " ".join(text.split()):
        return Delivery(False, "none", "nothing to deliver")

    cwd = Path(session.cwd) if session.cwd else None
    if not cwd or not cwd.is_dir():
        return Delivery(False, "none", f"the session's working directory is gone: {cwd}")

    if session.live and channel:
        pushed = channel(session, text.strip(), meta)
        if pushed:
            return pushed

    prompt = flatten(text)
    reason = "closed" if not session.live else "no_tmux"
    if session.live and session.tmux_pane:
        pane = session.tmux_pane
        reason = "pane_gone"
        if _pane_alive(run, pane):
            state = _pane_state(run, pane)
            stashed = False
            if state == "draft":
                stashed = stash_draft(run, pane, sleep)
                if not stashed:
                    return Delivery(
                        False, "none",
                        f"something is typed in pane {pane} and it would not stash",
                        reason="busy",
                    )
                state = "empty"
            if state == "unknown" and not force:
                return Delivery(
                    False, "none",
                    f"pane {pane} is not showing an empty prompt "
                    "(a dialog may be open); answer it or force",
                    reason="unclear",
                )
            try:
                _tmux(run, "send-keys", "-t", pane, "-l", "--", prompt)
                _tmux(run, "send-keys", "-t", pane, "Enter")
            except Exception as exc:
                return Delivery(False, "none", f"tmux refused the keystrokes: {exc}")
            detail = f"typed into pane {pane}"
            if stashed:
                detail += "; your draft was stashed and comes back by itself"
            return Delivery(True, "tmux", detail, reason="stashed" if stashed else "",
                            cwd=cwd)
        LOG.info("pane %s is gone; falling back to headless", pane)

    if not allow_headless:
        return Delivery(
            False, "none",
            "cannot type into that session and headless delivery is switched off",
            reason=reason,
        )
    if not claude_bin:
        return Delivery(
            False, "none",
            "the claude CLI was not found on PATH or in the usual places",
            reason=reason,
        )

    command = [
        claude_bin, "-p", "--resume", session.session_id, "--fork-session",
        "--output-format", "json", prompt,
    ]
    return Delivery(True, "headless", f"resuming {session.short_id} in a fork",
                    reason=reason, command=command, cwd=cwd)


def run_headless(delivery: Delivery, timeout: int = 1800) -> str:
    """Run a headless delivery to completion and return Claude's final text."""
    import json

    try:
        result = subprocess.run(
            delivery.command, cwd=str(delivery.cwd), capture_output=True,
            text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return f"headless run timed out after {timeout // 60} minutes"
    except OSError as exc:
        return f"could not start claude: {exc}"

    if result.returncode != 0:
        return (result.stderr or result.stdout or "claude exited non-zero").strip()[:1500]
    try:
        return str(json.loads(result.stdout).get("result", "")).strip()
    except (json.JSONDecodeError, AttributeError):
        return (result.stdout or "").strip()
