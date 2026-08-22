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
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

LOG = logging.getLogger("telegram-inbox.deliver")

# The Claude Code input box is the last line beginning with this marker.
PROMPT_MARKER = "❯"
# Characters the TUI paints inside an otherwise empty box.
_BOX_FILLER = " \t\xa0  ​│┃"

CLAUDE_BIN = "claude"
TMUX_BIN = "tmux"


@dataclass
class Delivery:
    ok: bool
    method: str  # "tmux" | "headless" | "none"
    detail: str = ""
    command: list[str] = field(default_factory=list)
    cwd: Path | None = None


def flatten(text: str) -> str:
    """One line, because Enter submits: a newline mid-prompt would send half."""
    return " ".join(text.split())


def input_box_busy(pane_text: str) -> bool:
    """True when something is already typed at the session's prompt.

    Best effort only: it reads the rendered pane, so an unusual theme or a
    resized window can fool it. It is here to avoid concatenating our text onto
    a half-written thought, not as a guarantee.
    """
    for line in reversed(pane_text.splitlines()):
        if PROMPT_MARKER in line:
            typed = line.split(PROMPT_MARKER, 1)[1]
            return bool(typed.strip(_BOX_FILLER).strip())
    return False


def _tmux(run, *args, timeout: int = 10):
    return run([TMUX_BIN, *args], capture_output=True, text=True, timeout=timeout)


def _pane_alive(run, pane: str) -> bool:
    try:
        result = _tmux(run, "display-message", "-p", "-t", pane, "#{pane_id}")
    except Exception as exc:
        LOG.info("tmux is not answering: %s", exc)
        return False
    return result.returncode == 0 and pane in (result.stdout or "")


def _pane_is_busy(run, pane: str) -> bool:
    try:
        result = _tmux(run, "capture-pane", "-p", "-t", pane)
    except Exception:
        return False
    return input_box_busy(result.stdout or "")


def deliver(
    session,
    text: str,
    *,
    run=subprocess.run,
    allow_headless: bool = True,
    claude_bin: str = CLAUDE_BIN,
) -> Delivery:
    prompt = flatten(text)
    if not prompt:
        return Delivery(False, "none", "nothing to deliver")

    cwd = Path(session.cwd) if session.cwd else None
    if not cwd or not cwd.is_dir():
        return Delivery(False, "none", f"the session's working directory is gone: {cwd}")

    if session.live and session.tmux_pane:
        pane = session.tmux_pane
        if _pane_alive(run, pane):
            if _pane_is_busy(run, pane):
                return Delivery(
                    False, "none",
                    f"something is already typed in pane {pane}; clear it and try again",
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
            "the session is not running and headless delivery is switched off",
        )

    command = [
        claude_bin, "-p", "--resume", session.session_id, "--fork-session",
        "--output-format", "json", prompt,
    ]
    return Delivery(True, "headless", f"resuming {session.short_id} in a fork",
                    command=command, cwd=cwd)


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
