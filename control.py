"""Everything you can do to a session or a queue, in one place.

The Telegram bot, the live monitor and the mini app's web server all act
through a :class:`Hub`, so a button in a chat message and a button in the mini
app do exactly the same thing — and are tested once.

Sessions are only ever driven through public interfaces: the inbox channel,
tmux keystrokes, and the ``claude`` CLI. New sessions are started the same way
``tmux-restore`` starts them — a shell in a tmux pane, with the command typed
into it — so they survive a reboot like every other session.
"""

from __future__ import annotations

import logging
import os
import re
import shlex
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from activity import TranscriptWatcher, git_diff, git_summary
from deliver import (Delivery, capture, channel_enabled, deliver as deliver_prompt,
                     run_headless, send_keys, type_line)
from sessions import Session, SessionIndex
from store import HOLDING, InboxMessage, Store

LOG = logging.getLogger("telegram-inbox.control")

HERE = Path(__file__).resolve().parent
LAUNCHER = HERE / "bin" / "claude-inbox"
MODELS = ("opus", "sonnet", "haiku", "fable")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
# keys the mini app's terminal pad may press — nothing that could type text
SAFE_KEYS = {"Up", "Down", "Left", "Right", "Enter", "Escape", "Tab", "BTab", "Space",
             "BSpace", "C-c", "C-s", "C-o", "C-r", "C-t", "PPage", "NPage",
             "1", "2", "3", "4", "5", "6", "7", "8", "9", "y", "n"}
_NAME_OK = re.compile(r"[^\w.\- ]+", re.UNICODE)


def build_continue_prompt(messages, note: str = "") -> str:
    """The text handed to a Claude session by /continue.

    Written in Persian because it is the user speaking to their own session.
    """
    lines = []
    if messages:
        lines.append("چند فایل/پیام در تلگرام برایت فرستادم؛ روی همین سیستم ذخیره شده‌اند:")
        for message in messages:
            head = " ".join((message.text or "(بدون متن)").split())[:200]
            lines.append(f"• #{message.message_id} — «{head}»")
            for attachment in message.media_paths():
                lines.append(f"    {attachment}")
        lines.append(
            "کارت را بر همین اساس ادامه بده. عکس‌ها را هم حتماً باز کن و ببین. "
            "بعد از انجام هرکدام، inbox done <id> --note \"...\" بزن."
        )
    if note:
        lines.append(note)
    if not lines:
        lines.append("کارت را ادامه بده.")
    return "\n".join(lines)


def build_item_prompt(message: InboxMessage) -> str:
    """One queued message, handed over on its own (autopilot, "send now")."""
    lines = [f"پیام #{message.message_id} از صف تلگرام:", (message.text or "(بدون متن)").strip()]
    paths = message.media_paths()
    if paths:
        lines.append("پیوست‌ها (حتماً بازشان کن):")
        lines.extend(f"    {p}" for p in paths)
    lines.append(f"بعد از انجامش inbox done {message.message_id} --note \"...\" بزن.")
    return "\n".join(lines)


def _tmux(*args, run=subprocess.run, timeout=10):
    return run(["tmux", *args], capture_output=True, text=True, timeout=timeout)


class Hub:
    def __init__(self, store: Store, sessions=None, deliver=deliver_prompt,
                 run=subprocess.run, now=time.time):
        self.store = store
        self.sessions = sessions if sessions is not None else SessionIndex(store)
        self.deliver_fn = deliver
        self.run = run
        self.now = now
        self.watcher = TranscriptWatcher()
        self._recent_cache: tuple[float, list[Session]] = (0.0, [])
        self._lock = threading.RLock()
        # set by the service: called with (chat_text) when a headless run finishes
        self.on_headless_result = None

    # ------------------------------------------------------------ sessions
    def recent(self, limit: int = 40, max_age: float = 3.0) -> list[Session]:
        """Recent sessions, cached for a moment — several views ask at once."""
        with self._lock:
            stamp, cached = self._recent_cache
            if stamp and time.monotonic() - stamp < max_age:
                return cached[:limit]
            found = self.sessions.recent(limit=max(limit, 40))
            self._recent_cache = (time.monotonic(), found)
            return found[:limit]

    def find(self, reference: str | None) -> Session | None:
        if not reference:
            return None
        for session in self.recent():
            if session.session_id == reference or session.name == reference:
                return session
        return self.sessions.find(reference)

    def invalidate(self) -> None:
        with self._lock:
            self._recent_cache = (0.0, [])

    def activity(self, session: Session | None):
        if not session or not session.transcript:
            return None
        return self.watcher.read(session.transcript, str(session.cwd) if session.cwd else None)

    def has_channel(self, session: Session) -> bool:
        return bool(session.live and session.pid and channel_enabled(session.pid))

    def describe(self, session: Session, detail: bool = False) -> dict:
        """A session as the mini app and the dashboards see it."""
        act = self.activity(session)
        status = session.status if session.live else "closed"
        if session.live and act and act.question:
            status = "asking"
        data = {
            "id": session.session_id, "short": session.short_id, "name": session.name,
            "project": session.project, "cwd": str(session.cwd) if session.cwd else None,
            "live": session.live, "status": status, "pid": session.pid,
            "tmux": bool(session.tmux_pane), "updated_at": session.updated_at,
            "channel": self.has_channel(session),
            "queue": len(self.store.list_pending(session.project)) if session.project else 0,
            "watched": session.session_id in (self.store.state.get("watched") or []),
            "autopilot": (self.store.state.get("autopilot") or {}).get(session.project or "")
            == session.session_id,
        }
        if act:
            summary = act.as_dict()
            if not detail:
                summary.pop("files", None)
                summary["tools"] = summary["tools"][-1:]
                summary["todos"] = summary["todos"]
            data["activity"] = summary
            if act.title and data["name"] == session.short_id:
                data["name"] = act.title
        if detail:
            data["turns"] = [t.as_dict() for t in (act.turns[-40:] if act else [])]
            data["git"] = git_summary(session.cwd, run=self.run) if session.cwd else {}
        return data

    # ------------------------------------------------------------- deliver
    def deliver(self, session: Session, text: str, *, force: bool = False,
                meta: dict | None = None, on_result=None, spawn: bool = True) -> Delivery:
        """Deliver, and start the background run if it had to go headless
        (unless `spawn` is off and the caller wants to start it itself)."""
        allow_headless = bool(self.store.config.get("headless", True))
        result = self.deliver_fn(session, text, allow_headless=allow_headless, force=force,
                                 meta=meta or {})
        if result.ok and result.method == "headless" and spawn:
            self.spawn_headless(result, on_result)
        if result.ok:
            self.watch(session.session_id, True)
        return result

    def spawn_headless(self, delivery: Delivery, on_result=None) -> None:
        callback = on_result or self.on_headless_result

        def worker():
            output = run_headless(delivery)
            if callback:
                try:
                    callback(output)
                except Exception:
                    LOG.exception("headless result callback failed")

        threading.Thread(target=worker, daemon=True).start()

    def continue_queue(self, session: Session, project: str | None, note: str = "",
                       resend: bool = False, on_result=None,
                       spawn: bool = True) -> tuple[Delivery | None, list]:
        """Hand the session everything queued for `project` that it has not had yet.

        Items are stamped ``delivered_at`` once handed over, so a second
        /continue does not send the same work twice; `resend` overrides that.
        """
        pending = self.store.list_pending(project) if project else []
        fresh = pending if resend else [m for m in pending if not m.meta.get("delivered_at")]
        if not fresh and not note.strip():
            return None, pending
        prompt = build_continue_prompt(fresh, note)
        result = self.deliver(session, prompt, force=resend,
                              meta={"kind": "continue", "items": str(len(fresh))},
                              on_result=on_result, spawn=spawn)
        if result.ok:
            self.mark_delivered(fresh, session)
        return result, fresh

    def send_item(self, message: InboxMessage, session: Session, on_result=None,
                  spawn: bool = True) -> Delivery:
        result = self.deliver(session, build_item_prompt(message),
                              meta={"kind": "item", "msg_id": str(message.message_id)},
                              on_result=on_result, spawn=spawn)
        if result.ok:
            self.mark_delivered([message], session)
        return result

    def mark_delivered(self, messages, session: Session) -> None:
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        for message in messages:
            if message.path and message.path.exists():
                self.store.update_meta(message.path, delivered_at=stamp,
                                       delivered_to=session.session_id)

    # ------------------------------------------------------------- control
    def interrupt(self, session: Session) -> bool:
        return send_keys(session, "Escape", run=self.run)

    def press(self, session: Session, keys: list[str]) -> bool:
        keys = [k for k in keys if k in SAFE_KEYS]
        return bool(keys) and send_keys(session, *keys, run=self.run)

    def slash(self, session: Session, command: str) -> Delivery:
        return type_line(session, command, run=self.run)

    def set_model(self, session: Session, model: str) -> Delivery:
        if model not in MODELS:
            return Delivery(False, "none", f"unknown model {model}")
        return self.slash(session, f"/model {model}")

    def set_effort(self, session: Session, effort: str) -> Delivery:
        if effort not in EFFORTS:
            return Delivery(False, "none", f"unknown effort {effort}")
        return self.slash(session, f"/effort {effort}")

    def rename(self, session: Session, name: str) -> Delivery:
        name = _NAME_OK.sub("", name).strip()[:40]
        if not name:
            return Delivery(False, "none", "empty name")
        result = self.slash(session, f"/rename {name}")
        self.invalidate()
        return result

    def terminal(self, session: Session, ansi: bool = True) -> str:
        return capture(session, ansi=ansi, run=self.run)

    def watch(self, session_id: str, on: bool = True) -> None:
        def change(current):
            current = list(current or [])
            if on and session_id not in current:
                current.append(session_id)
            if not on and session_id in current:
                current.remove(session_id)
            return current[-30:]
        self.store.update_state("watched", change)

    def set_autopilot(self, project: str, session_id: str | None) -> None:
        def change(current):
            current = dict(current or {})
            if session_id:
                current[project] = session_id
            else:
                current.pop(project, None)
            return current
        self.store.update_state("autopilot", change)

    def diff_file(self, session: Session) -> Path | None:
        if not session.cwd:
            return None
        text = git_diff(session.cwd, run=self.run)
        if not text.strip():
            return None
        folder = Path(tempfile.mkdtemp(prefix="inbox-diff-"))
        name = f"{(session.project or session.name or 'diff')}-{time.strftime('%m%d-%H%M')}.diff"
        target = folder / name
        target.write_text(text, encoding="utf-8")
        return target

    def screenshot(self, session: Session) -> Path | None:
        from terminal_image import render_ansi

        text = self.terminal(session, ansi=True)
        if not text.strip():
            return None
        folder = Path(tempfile.mkdtemp(prefix="inbox-shot-"))
        target = folder / f"{session.project or session.name}-{time.strftime('%H%M%S')}.png"
        render_ansi(text, target)
        return target

    # ----------------------------------------------------------- lifecycle
    def _launcher(self) -> str:
        return str(LAUNCHER) if LAUNCHER.exists() else "claude"

    def _tmux_name(self, base: str) -> str:
        base = re.sub(r"[^A-Za-z0-9_-]+", "-", base).strip("-") or "claude"
        try:
            existing = set((_tmux("list-sessions", "-F", "#{session_name}", run=self.run).stdout
                            or "").split())
        except Exception:
            existing = set()
        name, index = base, 2
        while name in existing:
            name, index = f"{base}-{index}", index + 1
        return name

    def _spawn_in_tmux(self, cwd: Path, command: str, label: str) -> tuple[bool, str]:
        name = self._tmux_name(label)
        try:
            made = _tmux("new-session", "-d", "-s", name, "-n", label[:20] or "claude",
                         "-x", "200", "-y", "50", "-c", str(cwd), run=self.run)
            if made.returncode != 0:
                return False, (made.stderr or "tmux refused").strip()
            # typed into a shell, exactly like tmux-restore does, so the
            # snapshot sees a shell with claude as its child
            _tmux("send-keys", "-t", f"={name}:", command, "Enter", run=self.run)
        except Exception as exc:
            return False, str(exc)
        self.invalidate()
        return True, name

    def new_session(self, project: str, name: str = "", prompt: str = "") -> tuple[bool, str]:
        path = self.store.project_path(project)
        if not path or not path.is_dir():
            return False, f"no such project: {project}"
        name = _NAME_OK.sub("", name or project).strip()[:40] or project
        command = f"{shlex.quote(self._launcher())} -n {shlex.quote(name)}"
        if prompt.strip():
            command += " " + shlex.quote(prompt.strip())
        return self._spawn_in_tmux(path, command, name)

    def resume_live(self, session: Session) -> tuple[bool, str]:
        """Reopen a closed session in its own tmux window, under the same id."""
        if session.live:
            return False, "already running"
        if not session.cwd or not Path(session.cwd).is_dir():
            return False, "its working directory is gone"
        command = f"{shlex.quote(self._launcher())} --resume {shlex.quote(session.session_id)}"
        return self._spawn_in_tmux(Path(session.cwd), command,
                                   session.project or session.name or session.short_id)

    def close(self, session: Session) -> bool:
        """Leave Claude Code the way a person would: /exit at an empty prompt."""
        if not session.live:
            return False
        if session.tmux_pane:
            send_keys(session, "Escape", run=self.run)
            time.sleep(0.3)
            result = type_line(session, "/exit", run=self.run)
            if result.ok:
                self.invalidate()
                return True
        if session.pid:
            try:
                os.kill(session.pid, 15)
                self.invalidate()
                return True
            except OSError:
                return False
        return False

    def restart_with_channel(self, session: Session, timeout: float = 25.0) -> tuple[bool, str]:
        """Exit an idle session and resume it in the same pane with the channel on."""
        if not session.live or not session.tmux_pane:
            return False, "not running in tmux"
        if self.has_channel(session):
            return True, "already on"
        if session.status not in ("idle", "unknown"):
            return False, "busy — try again once it is idle"
        pane, pid = session.tmux_pane, session.pid
        if not self.close(session):
            return False, "could not exit it"
        deadline = time.time() + timeout
        while pid and time.time() < deadline:
            try:
                os.kill(pid, 0)
            except OSError:
                break
            time.sleep(0.5)
        else:
            if pid:
                return False, "it did not exit in time"
        command = f"{shlex.quote(self._launcher())} --resume {shlex.quote(session.session_id)}"
        try:
            _tmux("send-keys", "-t", pane, command, "Enter", run=self.run)
        except Exception as exc:
            return False, str(exc)
        self.invalidate()
        return True, "restarting"

    # ---------------------------------------------------------------- queue
    def queue(self, project: str | None) -> list[InboxMessage]:
        return self.store.list_pending(project)

    def find_item(self, message_id: int) -> InboxMessage | None:
        return self.store.find_pending(message_id)

    def item_dict(self, message: InboxMessage) -> dict:
        return {
            "id": message.message_id, "project": message.project,
            "date": message.date.isoformat(), "text": message.text,
            "media": message.media, "kinds": message.meta.get("kinds") or {},
            "priority": int(message.meta.get("priority") or 0),
            "delivered_at": message.meta.get("delivered_at"),
            "scheduled_for": message.meta.get("scheduled_for"),
            "forwarded_from": message.meta.get("forwarded_from"),
            "transcript": bool(message.meta.get("transcribed")),
        }

    def bump(self, message: InboxMessage, up: bool = True) -> InboxMessage:
        current = int(message.meta.get("priority") or 0)
        return self.store.update_meta(message.path, priority=(current + 1 if up else
                                                             max(current - 1, 0)) or None)

    def drop(self, message: InboxMessage, note: str = "removed from the queue") -> Path:
        return self.store.mark_done(message.path, note=note)

    def move(self, message: InboxMessage, project: str) -> Path:
        return self.store.move_pending(message.path, project)

    def add_text(self, project: str, text: str, chat_id: int = 0) -> InboxMessage:
        message = InboxMessage(
            message_id=int(self.now() * 1000) % 2_000_000_000,
            chat_id=chat_id, date=datetime.now(timezone.utc), text=text.strip(),
            meta={"via": "miniapp"},
        )
        path = self.store.save(project, message, ())
        return self.store.load(path)

    def session_for_project(self, project: str | None) -> Session | None:
        if not project:
            return None
        for session in self.recent():
            if session.live and session.project == project:
                return session
        return None

    # ------------------------------------------------------------- schedule
    def schedule(self, at: float, text: str, session_id: str | None, project: str | None) -> dict:
        entry = {"id": f"s{int(self.now() * 1000)}", "at": at, "text": text,
                 "session": session_id, "project": project}
        self.store.update_state("scheduled", lambda cur: (list(cur or []) + [entry])[-50:])
        return entry

    def unschedule(self, entry_id: str) -> None:
        self.store.update_state(
            "scheduled", lambda cur: [e for e in (cur or []) if e.get("id") != entry_id])

    def due(self) -> list[dict]:
        now = self.now()
        return [e for e in (self.store.state.get("scheduled") or []) if e.get("at", 0) <= now]

    def projects(self) -> list[dict]:
        counts = self.store.counts()
        live: dict[str, int] = {}
        for session in self.recent():
            if session.live and session.project:
                live[session.project] = live.get(session.project, 0) + 1
        return [
            {"name": name, "path": path, "queue": counts.get(name, 0),
             "live": live.get(name, 0)}
            for name, path in sorted(self.store.projects().items(), key=lambda kv: kv[0].lower())
        ] + ([{"name": HOLDING, "path": "", "queue": counts[HOLDING], "live": 0}]
             if counts.get(HOLDING) else [])
