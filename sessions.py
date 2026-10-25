"""Read-only view of Claude Code's own session state.

Claude Code publishes a descriptor per running session in
``~/.claude/sessions/<pid>.json`` and keeps every conversation as JSONL under
``~/.claude/projects/<encoded-cwd>/<session-id>.jsonl``. This module reads both
so the bot can list sessions, show the tail of one, and work out which session
a message should be delivered to.

Nothing here writes to Claude Code's directories, and every parse is defensive:
if the on-disk format changes, we return fewer sessions rather than crashing
the poller.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

LOG = logging.getLogger("telegram-inbox.sessions")
DEFAULT_CLAUDE_HOME = Path.home() / ".claude"

# "7:@7.%9" -> "%9"
_PANE = re.compile(r"(%\d+)\s*$")

# Only prompts the human actually sent carry a promptSource; everything else
# recorded as a "user" turn is tool output being fed back to the model.
_REAL_PROMPT_SOURCES = {"typed", "queued", "paste", "file"}


def process_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, ValueError, OverflowError):
        return False
    except PermissionError:
        return True
    return True


@dataclass
class Turn:
    role: str
    text: str
    at: datetime | None = None


@dataclass
class Session:
    session_id: str
    name: str
    cwd: Path | None
    status: str = "unknown"
    pid: int | None = None
    tmux_pane: str | None = None
    updated_at: float = 0.0
    live: bool = False
    project: str | None = None
    transcript: Path | None = None

    @property
    def short_id(self) -> str:
        return self.session_id[:8]

    @property
    def label(self) -> str:
        where = self.project or (self.cwd.name if self.cwd else "?")
        return f"{'●' if self.live else '○'} {self.name} · {where}"


def _text_of(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        return " ".join(
            block.get("text", "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        ).strip()
    return ""


def _timestamp(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def tmux_panes() -> dict[str, int] | None:
    """pane id -> shell pid on the default tmux server, None when tmux is unreachable."""
    import subprocess

    try:
        out = subprocess.run(["tmux", "list-panes", "-a", "-F", "#{pane_id} #{pane_pid}"],
                             capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    panes = {}
    for line in out.stdout.splitlines():
        pane, _, pid = line.partition(" ")
        if pid.isdigit():
            panes[pane] = int(pid)
    return panes


def _ancestors(pid: int, depth: int = 8) -> set[int]:
    seen = set()
    for _ in range(depth):
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
            pid = int(stat.rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            break
        if pid <= 1:
            break
        seen.add(pid)
    return seen


class SessionIndex:
    def __init__(
        self,
        store,
        claude_home: Path | str | None = None,
        alive: Callable[[int], bool] = process_alive,
        panes: Callable[[], dict[str, int] | None] | None = None,
    ):
        self.store = store
        self.home = Path(claude_home or os.environ.get("CLAUDE_HOME") or DEFAULT_CLAUDE_HOME)
        self.alive = alive
        # A descriptor's "%N" names a pane on *some* tmux server: a session on a
        # private socket (tmux -L) would otherwise alias pane %N of the default one.
        if panes is None and alive is process_alive:
            panes = tmux_panes
        self.panes = panes

    # ------------------------------------------------------------ discovery
    def live(self) -> list[Session]:
        """Sessions with a descriptor whose process is still running."""
        folder = self.home / "sessions"
        found: list[Session] = []
        if not folder.is_dir():
            return found
        panes = self.panes() if self.panes else None
        for path in folder.glob("*.json"):
            session = self._from_descriptor(path)
            if session:
                if session.tmux_pane and panes is not None:
                    shell = panes.get(session.tmux_pane)
                    if shell is None or shell not in _ancestors(session.pid or 0):
                        session.tmux_pane = None
                found.append(session)
        found.sort(key=lambda s: s.updated_at, reverse=True)
        return found

    def _from_descriptor(self, path: Path) -> Session | None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            LOG.debug("unreadable session descriptor %s", path)
            return None
        pid, session_id = data.get("pid"), data.get("sessionId")
        if not pid or not session_id or not self.alive(int(pid)):
            return None
        cwd = Path(data.get("cwd") or ".")
        pane = _PANE.search(str(data.get("tmux") or ""))
        return Session(
            session_id=session_id,
            name=data.get("name") or session_id[:8],
            cwd=cwd,
            status=data.get("status") or "unknown",
            pid=int(pid),
            tmux_pane=pane.group(1) if pane else None,
            updated_at=float(data.get("updatedAt") or 0),
            live=True,
            project=self.store.resolve_project_for(cwd),
            transcript=self._transcript_for(session_id),
        )

    def _transcript_dirs(self) -> Iterable[Path]:
        root = self.home / "projects"
        return sorted(root.iterdir()) if root.is_dir() else []

    def _transcript_for(self, session_id: str) -> Path | None:
        for folder in self._transcript_dirs():
            candidate = folder / f"{session_id}.jsonl"
            if candidate.is_file():
                return candidate
        return None

    def recent(self, limit: int = 10) -> list[Session]:
        """Live sessions first, then the most recently touched transcripts."""
        sessions = self.live()
        seen = {s.session_id for s in sessions}
        closed: list[Session] = []
        for folder in self._transcript_dirs():
            for path in folder.glob("*.jsonl"):
                session_id = path.stem
                if session_id in seen:
                    continue
                seen.add(session_id)
                closed.append(self._from_transcript(path))
        closed.sort(key=lambda s: s.updated_at, reverse=True)
        return (sessions + closed)[:limit]

    def _from_transcript(self, path: Path) -> Session:
        # No recorded cwd means we do not know where this ran. Leave it unset:
        # falling back to "." would let a headless resume fire in the wrong tree.
        cwd = None
        try:
            with path.open(encoding="utf-8") as handle:
                for line in handle:
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if record.get("cwd"):
                        cwd = Path(record["cwd"])
                        break
        except OSError:
            pass
        try:
            mtime = path.stat().st_mtime * 1000
        except OSError:
            mtime = 0.0
        return Session(
            session_id=path.stem,
            name=path.stem[:8],
            cwd=cwd,
            status="closed",
            updated_at=mtime,
            live=False,
            project=self.store.resolve_project_for(cwd) if cwd else None,
            transcript=path,
        )

    # -------------------------------------------------------------- lookup
    def find(self, reference: str) -> Session | None:
        if not reference:
            return None
        candidates = self.recent(limit=200)
        for session in candidates:
            if session.session_id == reference or session.name == reference:
                return session
        for session in candidates:
            if session.session_id.startswith(reference):
                return session
        return None

    def latest(self, project: str | None = None) -> Session | None:
        """The session a message should go to when none was picked by hand."""
        running = self.live()
        if project:
            for session in running:
                if session.project == project:
                    return session
        if running:
            return running[0]
        recent = self.recent(limit=1)
        return recent[0] if recent else None

    # ---------------------------------------------------------------- tail
    def tail(self, session: Session | None, count: int = 5) -> list[Turn]:
        """The last `count` real turns of a conversation, oldest first."""
        if not session:
            return []
        path = session.transcript or self._transcript_for(session.session_id)
        if not path or not path.is_file():
            return []
        turns: list[Turn] = []
        try:
            with path.open(encoding="utf-8") as handle:
                for line in handle:
                    record = self._turn(line)
                    if record:
                        turns.append(record)
        except OSError:
            return []
        return turns[-count:] if count > 0 else turns

    @staticmethod
    def _turn(line: str) -> Turn | None:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            return None
        kind = record.get("type")
        if kind not in ("user", "assistant") or record.get("isSidechain"):
            return None
        if kind == "user":
            # Older Claude Code marks real prompts with a promptSource; newer
            # versions with origin.kind ("human", or "channel" for ones the
            # inbox pushed). Everything else is tool output fed back.
            origin = (record.get("origin") or {}).get("kind")
            if record.get("toolUseResult") is not None:
                return None
            if origin not in ("human", "channel") and \
                    record.get("promptSource") not in _REAL_PROMPT_SOURCES:
                return None
        text = _text_of(record.get("message") or {})
        if kind == "user":
            from activity import clean_prompt
            text, _ = clean_prompt(text)
        if not text:
            return None
        return Turn(role=kind, text=text, at=_timestamp(record.get("timestamp")))
