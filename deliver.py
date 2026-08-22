"""Hand a prompt to a Claude Code session.

Two routes, both public interfaces rather than Claude Code internals:

* **tmux** — when the session is running in a pane, the text is typed into it
  with ``send-keys``, exactly as if you had typed it yourself. You see it land
  in your terminal, and Claude Code queues it if it is mid-task.
* **headless** — when nothing is running, ``claude -p --resume <id>
  --fork-session`` continues the conversation in a fresh session id, so it can
  never race a live session over the same transcript.

`deliver()` never starts the headless run itself; it returns the command for
the caller to run in the background and report on.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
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
    method: str  # "tmux" | "headless" | "none"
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
        result = _tmux(run, "capture-pane", "-p", "-t", pane)
    except Exception:
        return "unknown"
    return input_box_state(result.stdout or "")


def deliver(
    session,
    text: str,
    *,
    run=subprocess.run,
    allow_headless: bool = True,
    claude_bin: str | None = "",
    force: bool = False,
) -> Delivery:
    """Hand `text` to `session`. `claude_bin=""` means look it up.

    `force` skips the "is something already typed there" guard, which is a
    heuristic over rendered output and can be wrong in both directions.
    """
    if claude_bin == "":
        claude_bin = resolve_claude()
    prompt = flatten(text)
    if not prompt:
        return Delivery(False, "none", "nothing to deliver")

    cwd = Path(session.cwd) if session.cwd else None
    if not cwd or not cwd.is_dir():
        return Delivery(False, "none", f"the session's working directory is gone: {cwd}")

    reason = "closed" if not session.live else "no_tmux"
    if session.live and session.tmux_pane:
        pane = session.tmux_pane
        reason = "pane_gone"
        if _pane_alive(run, pane):
            state = "empty" if force else _pane_state(run, pane)
            if state == "draft":
                return Delivery(
                    False, "none",
                    f"something is already typed in pane {pane}; clear it or force",
                    reason="busy",
                )
            if state == "unknown":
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
            return Delivery(True, "tmux", f"typed into pane {pane}", cwd=cwd)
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
