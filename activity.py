"""What a Claude session is doing right now, read from its transcript.

Claude Code appends every event of a conversation to a JSONL file. This module
folds those lines into an :class:`Activity` — the current turn's prompt, the
tools it has run, its todo list, the latest thing Claude said, token usage and
the files it touched — which the live dashboard, the "done" notification and
the mini app all render.

Reading is incremental: a :class:`TranscriptWatcher` remembers how far into
each file it got and only parses what was appended since, so polling a dozen
multi-megabyte transcripts every couple of seconds costs next to nothing.

Read-only, like ``sessions.py``, and every parse is defensive — an unknown
record type is skipped, never fatal.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

MAX_TOOLS = 40
# A first look at a transcript reads only its tail: some grow past a gigabyte,
# and everything the live views need is in the last few megabytes.
INITIAL_WINDOW = 8 * 1024 * 1024
MAX_TURNS = 60
_CHANNEL_WRAPPER = re.compile(r"\A<channel[^>]*>\n?(.*?)\n?</channel>\s*\Z", re.DOTALL)
_COMMAND_NAME = re.compile(r"<command-name>(.*?)</command-name>", re.DOTALL)
_COMMAND_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.DOTALL)
_REAL_PROMPT_SOURCES = {"typed", "queued", "paste", "file"}
_FILE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}


def _timestamp(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def _short(text: str, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _relative(path: str, cwd: str | None) -> str:
    if cwd and path.startswith(cwd.rstrip("/") + "/"):
        return path[len(cwd.rstrip("/")) + 1:]
    return path.replace(str(Path.home()), "~", 1)


def summarise_tool(name: str, data: dict, cwd: str | None = None) -> tuple[str, str]:
    """``(icon, one line)`` for a tool call, the way a human would describe it."""
    data = data if isinstance(data, dict) else {}
    path = data.get("file_path") or data.get("notebook_path") or data.get("path") or ""
    if name == "Bash":
        what = data.get("description") or data.get("command") or ""
        return "▶️", _short(what, 90)
    if name in ("Edit", "MultiEdit"):
        return "✏️", _relative(path, cwd)
    if name == "Write":
        return "📝", _relative(path, cwd)
    if name == "NotebookEdit":
        return "📓", _relative(path, cwd)
    if name == "Read":
        return "📖", _relative(path, cwd)
    if name in ("Grep", "Glob"):
        return "🔎", _short(data.get("pattern") or "", 70)
    if name in ("WebFetch", "WebSearch"):
        return "🌐", _short(data.get("url") or data.get("query") or "", 80)
    if name in ("Agent", "Task"):
        return "🤖", _short(data.get("description") or data.get("prompt") or "", 80)
    if name == "Skill":
        return "🧩", _short(data.get("skill") or "", 60)
    if name == "AskUserQuestion":
        questions = data.get("questions") or [{}]
        return "❓", _short(questions[0].get("question") or "", 90)
    if name in ("TodoWrite", "TaskCreate", "TaskUpdate"):
        return "☑️", "به‌روزرسانی فهرست کارها"
    if name == "ToolSearch":
        return "🧰", _short(data.get("query") or "", 60)
    if name.startswith("mcp__"):
        parts = name.split("__")
        return "🔌", _short(f"{parts[1] if len(parts) > 2 else ''} · {parts[-1]}", 70)
    return "🔧", _short(name, 60)


@dataclass
class ToolEvent:
    tool_id: str
    name: str
    icon: str
    summary: str
    at: datetime | None = None
    ok: bool | None = None  # None while it is still running

    def as_dict(self) -> dict:
        return {"id": self.tool_id, "name": self.name, "icon": self.icon,
                "summary": self.summary, "ok": self.ok,
                "at": self.at.isoformat() if self.at else None}


@dataclass
class Todo:
    content: str
    status: str  # pending | in_progress | completed
    active_form: str = ""

    def as_dict(self) -> dict:
        return {"content": self.content, "status": self.status, "active": self.active_form}


@dataclass
class ChatTurn:
    role: str  # user | assistant
    text: str
    at: datetime | None = None
    via: str = ""  # "" typed, "channel", "command"

    def as_dict(self) -> dict:
        return {"role": self.role, "text": self.text, "via": self.via,
                "at": self.at.isoformat() if self.at else None}


@dataclass
class Activity:
    """Everything worth showing about one session, as of the last read."""

    prompt: str = ""
    prompt_via: str = ""
    turn_started: datetime | None = None
    turn_ended: datetime | None = None
    turn_ms: int | None = None
    last_event: datetime | None = None
    tools: list[ToolEvent] = field(default_factory=list)
    todos: list[Todo] = field(default_factory=list)
    texts: list[str] = field(default_factory=list)  # Claude's words this turn
    last_text: str = ""
    files: list[str] = field(default_factory=list)
    model: str = ""
    context_tokens: int = 0
    output_tokens: int = 0  # this turn
    tool_count: int = 0  # this turn
    question: dict | None = None  # an AskUserQuestion still waiting
    recap: str = ""
    title: str = ""
    turns: list[ChatTurn] = field(default_factory=list)
    compactions: int = 0

    @property
    def working(self) -> bool:
        return self.turn_started is not None and self.turn_ended is None

    def as_dict(self) -> dict:
        return {
            "prompt": self.prompt, "prompt_via": self.prompt_via,
            "turn_started": self.turn_started.isoformat() if self.turn_started else None,
            "turn_ended": self.turn_ended.isoformat() if self.turn_ended else None,
            "turn_ms": self.turn_ms,
            "last_event": self.last_event.isoformat() if self.last_event else None,
            "tools": [t.as_dict() for t in self.tools[-15:]],
            "tool_count": self.tool_count,
            "todos": [t.as_dict() for t in self.todos],
            "last_text": self.last_text, "files": self.files[-30:],
            "model": self.model, "context_tokens": self.context_tokens,
            "output_tokens": self.output_tokens, "question": self.question,
            "recap": self.recap, "title": self.title, "working": self.working,
        }


def clean_prompt(content) -> tuple[str, str]:
    """A user prompt as it should be shown, and how it arrived."""
    if isinstance(content, list):
        content = " ".join(
            b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"
        )
    text = str(content or "").strip()
    match = _CHANNEL_WRAPPER.match(text)
    if match:
        return match.group(1).strip(), "channel"
    name = _COMMAND_NAME.search(text)
    if name:
        args = _COMMAND_ARGS.search(text)
        rest = args.group(1).strip() if args else ""
        return f"{name.group(1).strip()} {rest}".strip(), "command"
    return text, ""


class ActivityReducer:
    """Folds transcript records, one at a time, into an Activity."""

    def __init__(self, cwd: str | None = None):
        self.cwd = cwd
        self.activity = Activity()
        self._tools_by_id: dict[str, ToolEvent] = {}
        self._tasks: dict[str, Todo] = {}

    # a record is a real prompt from the user (typed, queued, or relayed)
    @staticmethod
    def _is_prompt(record: dict) -> bool:
        if record.get("toolUseResult") is not None:
            return False
        origin = (record.get("origin") or {}).get("kind")
        if origin in ("human", "channel"):
            return True
        return record.get("promptSource") in _REAL_PROMPT_SOURCES

    def feed(self, record: dict) -> None:
        kind = record.get("type")
        if record.get("isSidechain"):
            return
        at = _timestamp(record.get("timestamp"))
        act = self.activity
        if at:
            act.last_event = at
        if record.get("cwd") and not self.cwd:
            self.cwd = record["cwd"]

        if kind == "user":
            message = record.get("message") or {}
            content = message.get("content")
            if self._is_prompt(record):
                text, via = clean_prompt(content)
                if not text:
                    return
                self._start_turn(text, via, at)
                return
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        event = self._tools_by_id.get(block.get("tool_use_id"))
                        if event:
                            event.ok = not block.get("is_error")
                            if event.name == "AskUserQuestion":
                                act.question = None
        elif kind == "assistant":
            self._assistant(record.get("message") or {}, at)
        elif kind == "system":
            subtype = record.get("subtype")
            if subtype == "turn_duration":
                act.turn_ended = at or act.last_event
                act.turn_ms = record.get("durationMs")
                act.question = None
            elif subtype == "away_summary":
                act.recap = str(record.get("content") or "").split(" (disable recaps")[0]
            elif subtype == "compact_boundary":
                act.compactions += 1
        elif kind == "custom-title":
            act.title = record.get("customTitle") or act.title

    def _start_turn(self, text: str, via: str, at) -> None:
        act = self.activity
        act.prompt, act.prompt_via = text, via
        act.turn_started, act.turn_ended, act.turn_ms = at, None, None
        act.tools, act.texts, act.files = [], [], []
        act.output_tokens = act.tool_count = 0
        act.question = None
        self._tools_by_id = {}
        self._turn("user", text, at, via)

    def _turn(self, role, text, at, via=""):
        turns = self.activity.turns
        turns.append(ChatTurn(role, text, at, via))
        if len(turns) > MAX_TURNS:
            del turns[: len(turns) - MAX_TURNS]

    def _assistant(self, message: dict, at) -> None:
        act = self.activity
        if message.get("model") and not str(message["model"]).startswith("<"):
            act.model = message["model"]
        usage = message.get("usage") or {}
        if usage:
            act.context_tokens = (
                int(usage.get("input_tokens") or 0)
                + int(usage.get("cache_read_input_tokens") or 0)
                + int(usage.get("cache_creation_input_tokens") or 0)
            )
            act.output_tokens += int(usage.get("output_tokens") or 0)
        for block in message.get("content") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and block.get("text", "").strip():
                text = block["text"].strip()
                act.last_text = text
                act.texts.append(text)
                self._turn("assistant", text, at)
            elif block.get("type") == "tool_use":
                self._tool(block, at)

    def _tool(self, block: dict, at) -> None:
        act = self.activity
        name = block.get("name") or "?"
        data = block.get("input") or {}
        icon, summary = summarise_tool(name, data, self.cwd)
        event = ToolEvent(block.get("id") or "", name, icon, summary, at)
        self._tools_by_id[event.tool_id] = event
        act.tools.append(event)
        if len(act.tools) > MAX_TOOLS:
            del act.tools[: len(act.tools) - MAX_TOOLS]
        act.tool_count += 1
        if name in _FILE_TOOLS:
            path = data.get("file_path") or data.get("notebook_path")
            if path:
                rel = _relative(path, self.cwd)
                if rel in act.files:
                    act.files.remove(rel)
                act.files.append(rel)
        if name == "TodoWrite" and isinstance(data.get("todos"), list):
            act.todos = [
                Todo(str(t.get("content") or ""), str(t.get("status") or "pending"),
                     str(t.get("activeForm") or ""))
                for t in data["todos"] if isinstance(t, dict)
            ]
        elif name == "TaskCreate":
            key = str(len(self._tasks) + 1)
            self._tasks[key] = Todo(str(data.get("subject") or data.get("description") or ""),
                                    "pending", str(data.get("activeForm") or ""))
            act.todos = list(self._tasks.values())
        elif name == "TaskUpdate":
            key = str(data.get("taskId") or "")
            if key in self._tasks:
                status = data.get("status")
                if status == "deleted":
                    del self._tasks[key]
                elif status:
                    self._tasks[key].status = status
                act.todos = list(self._tasks.values())
        elif name == "AskUserQuestion":
            questions = data.get("questions") or []
            if questions and isinstance(questions[0], dict):
                first = questions[0]
                act.question = {
                    "question": first.get("question") or "",
                    "options": [str(o.get("label") or "") for o in first.get("options") or []
                                if isinstance(o, dict)],
                    "multi": bool(first.get("multiSelect")),
                    "tool_id": event.tool_id,
                }


class TranscriptWatcher:
    """Incrementally reads transcripts; one reducer per file."""

    def __init__(self):
        self._files: dict[str, dict] = {}

    def read(self, path: Path | str | None, cwd: str | None = None) -> Activity | None:
        if not path:
            return None
        path = Path(path)
        key = str(path)
        try:
            size = path.stat().st_size
        except OSError:
            return None
        entry = self._files.get(key)
        if entry is None or size < entry["offset"]:
            start = max(0, size - INITIAL_WINDOW)
            entry = {"offset": start, "reducer": ActivityReducer(cwd), "partial": b"",
                     "skip_first": start > 0}
            self._files[key] = entry
        if size > entry["offset"]:
            try:
                with path.open("rb") as handle:
                    handle.seek(entry["offset"])
                    chunk = handle.read(size - entry["offset"])
            except OSError:
                return entry["reducer"].activity
            entry["offset"] = size
            data = entry["partial"] + chunk
            if entry.pop("skip_first", False):
                # we started mid-line; drop the fragment
                data = data.split(b"\n", 1)[1] if b"\n" in data else b""
            lines = data.split(b"\n")
            entry["partial"] = lines.pop()  # an unfinished last line waits for the rest
            reducer = entry["reducer"]
            for raw in lines:
                # the big blob records are never interesting; skip before parsing
                if not raw or raw.startswith(b'{"type":"api-request') or b'"type":"api-request' in raw[:60]:
                    continue
                try:
                    record = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(record, dict):
                    reducer.feed(record)
        return entry["reducer"].activity

    def forget(self, path: Path | str) -> None:
        self._files.pop(str(path), None)


def git_summary(cwd: Path | str | None, run=None) -> dict:
    """Branch, dirty files and a diffstat, for the "done" card. Never raises."""
    import subprocess

    run = run or subprocess.run
    if not cwd or not Path(cwd).is_dir():
        return {}

    def git(*args, timeout=10):
        try:
            result = run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                         timeout=timeout)
        except Exception:
            return None
        return result.stdout if result.returncode == 0 else None

    branch = git("rev-parse", "--abbrev-ref", "HEAD")
    if branch is None:
        return {}
    status = git("status", "--porcelain") or ""
    stat = git("diff", "--shortstat", "HEAD") or ""
    ahead = git("rev-list", "--count", "@{u}..HEAD")
    files = insertions = deletions = 0
    for count, what in re.findall(r"(\d+) (file|insertion|deletion)", stat):
        if what == "file":
            files = int(count)
        elif what == "insertion":
            insertions = int(count)
        else:
            deletions = int(count)
    return {
        "branch": branch.strip(),
        "dirty": [line[3:] for line in status.splitlines() if line.strip()][:50],
        "files": files, "insertions": insertions, "deletions": deletions,
        "ahead": int(ahead.strip()) if ahead and ahead.strip().isdigit() else 0,
    }


def git_diff(cwd: Path | str, run=None, limit: int = 4_000_000) -> str:
    import subprocess

    run = run or subprocess.run
    try:
        tracked = run(["git", "-C", str(cwd), "diff", "HEAD"], capture_output=True,
                      text=True, timeout=20)
        untracked = run(["git", "-C", str(cwd), "ls-files", "--others", "--exclude-standard"],
                        capture_output=True, text=True, timeout=20)
    except Exception:
        return ""
    text = tracked.stdout if tracked.returncode == 0 else ""
    extra = [line for line in (untracked.stdout or "").splitlines() if line.strip()]
    if extra:
        text += "\n# untracked files:\n" + "\n".join(f"#   {name}" for name in extra[:200]) + "\n"
    return text[:limit]


def file_mtime(path: Path | str | None) -> float:
    try:
        return os.stat(path).st_mtime if path else 0.0
    except OSError:
        return 0.0
