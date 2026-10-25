"""On-disk store for Telegram inbox messages.

Layout under ``root`` (default ``~/.claude/telegram-inbox``)::

    config.json                 registry of projects + allowed senders
    state.json                  getUpdates offset and sticky-project window
    projects/<name>/pending/    messages waiting for Claude
    projects/<name>/done/       messages Claude has handled
    projects/_holding/pending/  messages whose project is not chosen yet

A message is one Markdown file with a YAML frontmatter header.  Attachments
live in a sidecar directory that shares the message file's stem.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Sequence

import yaml

HOLDING = "_holding"
DEFAULT_ROOT = Path.home() / ".claude" / "telegram-inbox"
DEFAULT_WORKSPACE_ROOTS = ["/workspace"]
DEFAULT_STICKY_SECONDS = 600
LINK_NAME = "userMessages"

# The poller, the live monitor and the mini app's web server all touch
# state.json from their own threads; read-modify-write must not interleave.
_LOCK = threading.RLock()

_FRONTMATTER = re.compile(r"\A---\n(.*?)\n---\n?", re.DOTALL)
_UNSAFE = re.compile(r"[^\w .()\[\]-]+", re.UNICODE)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def safe_filename(name: str, fallback: str = "file") -> str:
    """Reduce an arbitrary Telegram filename to something safe to write."""
    cleaned = _UNSAFE.sub("_", (name or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ._-")
    return cleaned[:80].strip(" ._-") or fallback


@dataclass
class InboxMessage:
    message_id: int
    chat_id: int
    date: datetime
    text: str = ""
    media: list[str] = field(default_factory=list)
    media_group_id: str | None = None
    project: str | None = None
    sender: int | None = None
    meta: dict = field(default_factory=dict)
    path: Path | None = None

    @property
    def stem(self) -> str:
        stamp = self.date.astimezone(timezone.utc).strftime("%Y-%m-%dT%H-%M-%SZ")
        return f"{stamp}--{self.message_id}"

    @property
    def media_dir(self) -> Path | None:
        return self.path.with_suffix("") if self.path else None

    def media_paths(self) -> list[Path]:
        base = self.media_dir
        return [base / name for name in self.media] if base else []


def _atomic_write_text(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _atomic_write_json(path: Path, data: dict) -> None:
    _atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def _render(message: InboxMessage) -> str:
    meta = dict(message.meta)
    meta.update(
        {
            "id": message.message_id,
            "chat_id": message.chat_id,
            "date": message.date.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "project": message.project,
            "media": list(message.media),
        }
    )
    if message.media_group_id:
        meta["media_group_id"] = message.media_group_id
    if message.sender is not None:
        meta["sender"] = message.sender
    header = yaml.safe_dump(meta, allow_unicode=True, sort_keys=True).strip()
    return f"---\n{header}\n---\n\n{message.text.strip()}\n"


def _parse(path: Path) -> InboxMessage:
    raw = path.read_text(encoding="utf-8")
    match = _FRONTMATTER.match(raw)
    meta = yaml.safe_load(match.group(1)) if match else {}
    meta = meta if isinstance(meta, dict) else {}
    body = raw[match.end():] if match else raw
    date = meta.get("date")
    if isinstance(date, str):
        date = datetime.strptime(date, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    elif isinstance(date, datetime):
        date = date.replace(tzinfo=date.tzinfo or timezone.utc)
    else:
        date = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
    return InboxMessage(
        message_id=int(meta.get("id", 0)),
        chat_id=int(meta.get("chat_id", 0)),
        date=date,
        text=body.strip(),
        media=list(meta.get("media") or []),
        media_group_id=meta.get("media_group_id"),
        project=meta.get("project"),
        sender=meta.get("sender"),
        meta=meta,
        path=path,
    )


class Store:
    def __init__(self, root: Path | str | None = None, workspace_roots: Sequence | None = None):
        self.root = Path(root or os.environ.get("TELEGRAM_INBOX_HOME") or DEFAULT_ROOT)
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "projects").mkdir(exist_ok=True)
        self.config_path = self.root / "config.json"
        self.state_path = self.root / "state.json"
        if workspace_roots is not None:
            self.config  # materialise defaults first
            self.set_config(workspace_roots=[str(p) for p in workspace_roots])

    # ---------------------------------------------------------------- config

    @property
    def config(self) -> dict:
        defaults = {
            "allowed_user_ids": [],
            "projects": {},
            "workspace_roots": list(DEFAULT_WORKSPACE_ROOTS),
            "sticky_seconds": DEFAULT_STICKY_SECONDS,
        }
        if self.config_path.exists():
            defaults.update(json.loads(self.config_path.read_text(encoding="utf-8")))
        else:
            _atomic_write_json(self.config_path, defaults)
        return defaults

    def set_config(self, **changes) -> dict:
        with _LOCK:
            return self._set_config(**changes)

    def _set_config(self, **changes) -> dict:
        merged = self.config
        merged.update(changes)
        _atomic_write_json(self.config_path, merged)
        return merged

    def projects(self) -> dict[str, str]:
        config = self.config
        found: dict[str, str] = {}
        for workspace in config.get("workspace_roots", []):
            base = Path(workspace)
            if not base.is_dir():
                continue
            for child in sorted(base.iterdir()):
                if child.is_dir() and not child.name.startswith((".", "_")):
                    found[child.name] = str(child)
        found.update({k: str(v) for k, v in config.get("projects", {}).items()})
        found.pop(HOLDING, None)
        return found

    def projects_by_age(self) -> list[str]:
        """Project names, least recently modified folder first, ties by name."""
        def key(item):
            try:
                mtime = Path(item[1]).stat().st_mtime
            except OSError:
                mtime = 0.0
            return mtime, item[0].lower()
        return [name for name, _ in sorted(self.projects().items(), key=key)]

    def add_project(self, name: str, path: Path | str) -> None:
        registry = dict(self.config.get("projects", {}))
        registry[name] = str(Path(path).resolve())
        self.set_config(projects=registry)

    def project_path(self, name: str) -> Path | None:
        location = self.projects().get(name)
        return Path(location) if location else None

    def resolve_project_for(self, cwd: Path | str) -> str | None:
        """Which registered project contains ``cwd`` (deepest match wins)?"""
        target = Path(cwd).resolve()
        best: tuple[int, str] | None = None
        for name, location in self.projects().items():
            base = Path(location).resolve()
            if target == base or base in target.parents:
                depth = len(base.parts)
                if best is None or depth > best[0]:
                    best = (depth, name)
        return best[1] if best else None

    # ----------------------------------------------------------------- paths

    def project_dir(self, name: str) -> Path:
        return self.root / "projects" / name

    def pending_dir(self, name: str) -> Path:
        return self.project_dir(name) / "pending"

    def done_dir(self, name: str) -> Path:
        return self.project_dir(name) / "done"

    def _ensure_dirs(self, name: str) -> None:
        self.pending_dir(name).mkdir(parents=True, exist_ok=True)
        self.done_dir(name).mkdir(parents=True, exist_ok=True)

    def ensure_project_link(self, name: str) -> Path | None:
        """Expose the central folder as ``<project>/userMessages``."""
        if name == HOLDING:
            return None
        location = self.project_path(name)
        if not location or not location.is_dir():
            return None
        link = location / LINK_NAME
        target = self.project_dir(name)
        try:
            if link.is_symlink():
                if link.resolve() != target.resolve():
                    link.unlink()
                    link.symlink_to(target, target_is_directory=True)
            elif link.exists():
                return None  # a real folder is already there; never clobber it
            else:
                link.symlink_to(target, target_is_directory=True)
        except OSError:
            return None
        self._ignore_link_in_git(location)
        return link

    def link_hint(self, name: str) -> str:
        """Why `<project>/userMessages` is missing — empty once the link is there."""
        location = self.project_path(name)
        if not location or not location.is_dir():
            return "project folder not found"
        link = location / LINK_NAME
        if link.is_symlink():
            return "" if self.ensure_project_link(name) else "the link points somewhere else"
        if link.exists():
            return f"a real '{LINK_NAME}' folder is already there; left untouched"
        if self.ensure_project_link(name):
            return ""
        return "this filesystem refuses symlinks (sshfs, some network mounts)"

    @staticmethod
    def _ignore_link_in_git(location: Path) -> None:
        if not (location / ".git").exists():
            return
        gitignore = location / ".gitignore"
        entry = f"/{LINK_NAME}"
        try:
            current = gitignore.read_text(encoding="utf-8") if gitignore.exists() else ""
            if entry not in current.split():
                prefix = "" if current.endswith("\n") or not current else "\n"
                gitignore.write_text(f"{current}{prefix}{entry}\n", encoding="utf-8")
        except OSError:
            pass

    # ------------------------------------------------------------- messages

    def save(
        self,
        project: str,
        message: InboxMessage,
        media: Iterable[tuple[str, bytes | Path]] = (),
    ) -> Path:
        self._ensure_dirs(project)
        message.project = project
        path = self.pending_dir(project) / f"{message.stem}.md"

        media = list(media)
        if media:
            staging = path.with_name(f".{path.stem}.media.tmp")
            shutil.rmtree(staging, ignore_errors=True)
            staging.mkdir(parents=True)
            names = []
            for name, payload in media:
                target = staging / name
                if isinstance(payload, Path):
                    # A local Bot API server already has the file on disk and
                    # expects us to take it away; moving keeps one copy instead
                    # of three (its disk, our memory, our disk) and keeps its
                    # working directory from growing without bound.
                    try:
                        os.replace(payload, target)
                    except OSError:
                        shutil.move(str(payload), target)
                else:
                    target.write_bytes(payload)
                names.append(name)
            final = path.with_suffix("")
            shutil.rmtree(final, ignore_errors=True)
            os.replace(staging, final)
            message.media = names

        _atomic_write_text(path, _render(message))
        message.path = path
        self.ensure_project_link(project)
        return path

    def load(self, path: Path | str) -> InboxMessage:
        return _parse(Path(path))

    def list_pending(self, project: str | None = None) -> list[InboxMessage]:
        names = [project] if project else sorted(self.projects()) + [HOLDING]
        found: list[InboxMessage] = []
        for name in names:
            folder = self.pending_dir(name)
            if folder.is_dir():
                found.extend(_parse(p) for p in folder.glob("*.md"))
        # Pinned-to-the-top items first (higher priority wins), then oldest first.
        found.sort(key=lambda m: (-int(m.meta.get("priority") or 0), m.date, m.message_id))
        return found

    def find_pending(self, message_id: int, project: str | None = None) -> InboxMessage | None:
        for message in self.list_pending(project):
            if message.message_id == int(message_id):
                return message
        return None

    def update_meta(self, path: Path | str, **changes) -> InboxMessage:
        """Rewrite a message's header in place (priority, schedule, …)."""
        with _LOCK:
            message = _parse(Path(path))
            for key, value in changes.items():
                if value is None:
                    message.meta.pop(key, None)
                else:
                    message.meta[key] = value
            _atomic_write_text(Path(path), _render(message))
            return _parse(Path(path))

    def move_pending(self, path: Path | str, project: str) -> Path:
        """Send a queued message to another project's queue, photos and all."""
        self._ensure_dirs(project)
        target = self._relocate(Path(path), self.pending_dir(project), {"project": project})
        self.ensure_project_link(project)
        return target

    def list_done(self, project: str | None = None, limit: int = 20) -> list[InboxMessage]:
        names = [project] if project else sorted(self.projects()) + [HOLDING]
        found: list[InboxMessage] = []
        for name in names:
            folder = self.done_dir(name)
            if folder.is_dir():
                found.extend(_parse(p) for p in folder.glob("*.md"))
        found.sort(key=lambda m: (m.date, m.message_id), reverse=True)
        return found[:limit]

    def counts(self) -> dict[str, int]:
        tally = {}
        for name in list(self.projects()) + [HOLDING]:
            folder = self.pending_dir(name)
            count = len(list(folder.glob("*.md"))) if folder.is_dir() else 0
            if count:
                tally[name] = count
        return tally

    def _relocate(self, path: Path, destination: Path, meta_updates: dict | None = None) -> Path:
        destination.mkdir(parents=True, exist_ok=True)
        message = _parse(path)
        if meta_updates:
            message.meta.update(meta_updates)
            if "project" in meta_updates:
                message.project = meta_updates["project"]
        target = destination / path.name
        sidecar = path.with_suffix("")
        if sidecar.is_dir():
            new_sidecar = target.with_suffix("")
            shutil.rmtree(new_sidecar, ignore_errors=True)
            os.replace(sidecar, new_sidecar)
        _atomic_write_text(target, _render(message))
        path.unlink()
        message.path = target
        return target

    def mark_done(self, path: Path | str, note: str = "") -> Path:
        path = Path(path)
        project = path.parent.parent.name
        self._ensure_dirs(project)
        return self._relocate(
            path,
            self.done_dir(project),
            {"done_at": utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"), "done_note": note},
        )

    def clear_pending(self, project: str) -> list[Path]:
        """Empty a queue without losing anything: everything moves to done/."""
        return [
            self.mark_done(message.path, note="cleared from Telegram")
            for message in self.list_pending(project)
        ]

    def flush_holding(self, project: str) -> list[Path]:
        self._ensure_dirs(project)
        moved = []
        for message in self.list_pending(HOLDING):
            moved.append(
                self._relocate(message.path, self.pending_dir(project), {"project": project})
            )
        if moved:
            self.ensure_project_link(project)
        return moved

    # ----------------------------------------------------------------- daemon

    @property
    def pid_path(self) -> Path:
        return self.root / "daemon.pid"

    def daemon_pid(self) -> int | None:
        """The pid of a live poller, or None if nothing is running."""
        try:
            pid = int(self.pid_path.read_text(encoding="utf-8").strip())
            os.kill(pid, 0)
            return pid
        except (FileNotFoundError, ValueError, ProcessLookupError, PermissionError, OSError):
            return None

    # ------------------------------------------------------------------ state

    @property
    def state(self) -> dict:
        defaults = {
            "offset": 0,
            "sticky_project": None,
            "sticky_until": 0.0,
            "seen_update_ids": [],
            "prompt_message_id": None,
            "selected_session": None,
        }
        if self.state_path.exists():
            try:
                defaults.update(json.loads(self.state_path.read_text(encoding="utf-8")))
            except json.JSONDecodeError:
                pass
        return defaults

    def set_state(self, **changes) -> dict:
        with _LOCK:
            return self._set_state(**changes)

    def update_state(self, key: str, change) -> dict:
        """Apply `change(value) -> value` to one state key, atomically."""
        with _LOCK:
            current = self.state.get(key)
            return self._set_state(**{key: change(current)})

    def _set_state(self, **changes) -> dict:
        merged = self.state
        merged.update(changes)
        _atomic_write_json(self.state_path, merged)
        return merged
