"""The live side of the bot: dashboards that edit themselves, and alerts.

A background thread wakes every couple of seconds and, for every session you
are *watching* (any session you handed work to, or toggled with 👁):

* while Claude works, keeps one dashboard message per session up to date —
  state, timer, todo list, the last tools it ran, what it last said — by
  editing it in place (edits never ping your phone);
* when the turn ends, streams Claude's final answer as a draft bubble and then
  sends a "done" card that *does* ping: duration, files changed, git diffstat,
  the answer in an expandable quote, and buttons for diff / commit / terminal;
* when Claude asks a multiple-choice question, sends it with one button per
  option;
* runs the autopilot (feed the next queued item to an idle session) and fires
  scheduled messages.

With threaded mode on (BotFather → Bot Settings → Threaded Mode), every session
gets its own topic in the bot chat, its dashboard pinned at the top.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from datetime import datetime, timezone

from fmt import clip, clock, duration, esc, fa, local_time, md, model_label, one_line, tokens
from telegram_api import TelegramError

LOG = logging.getLogger("telegram-inbox.live")

STATUS_ICON = {"busy": "🟢", "idle": "⚪️", "asking": "❓", "closed": "⚫️"}
TODO_ICON = {"completed": "✅", "in_progress": "⏳", "pending": "⬜️"}
DONE_EFFECT = "5046509860389126442"  # 🎉
TOPIC_COLORS = (7322096, 16766590, 13338331, 9367192, 16749490, 16478047)
TELEGRAM_LIMIT = 4000


def short_ref(session_id: str) -> str:
    return session_id[:8]


class Monitor:
    def __init__(self, store, api, hub, now=time.time, interval: float = 2.0,
                 webapp_url=lambda: None):
        self.store = store
        self.api = api
        self.hub = hub
        self.now = now
        self.interval = interval
        self.webapp_url = webapp_url
        self._previous: dict[str, str] = {}      # session -> last status seen
        self._turn_seen: dict[str, str] = {}     # session -> turn key announced
        self._last_edit: dict[str, float] = {}
        self._hashes: dict[str, str] = {}
        self._asked: set[str] = set()
        self._next_send = 0.0
        self._topics_enabled: bool | None = None
        self._stop = threading.Event()

    # ---------------------------------------------------------------- setup
    @property
    def chat_id(self):
        ids = self.store.config.get("allowed_user_ids") or []
        return ids[0] if ids else None

    def settings(self) -> dict:
        defaults = {"dashboards": True, "notify_done": True, "stream": True,
                    "questions": True, "watch_all": False, "min_turn_seconds": 0}
        defaults.update(self.store.config.get("live") or {})
        return defaults

    def topics_enabled(self) -> bool:
        if self._topics_enabled is None:
            try:
                self._topics_enabled = bool(self.api.get_me().get("has_topics_enabled"))
            except Exception:
                self._topics_enabled = False
        return self._topics_enabled

    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self.run_forever, name="live-monitor", daemon=True)
        thread.start()
        return thread

    def stop(self) -> None:
        self._stop.set()

    def run_forever(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:
                LOG.exception("monitor tick failed")
            self._stop.wait(self.interval)

    # ----------------------------------------------------------------- tick
    def watched(self, session) -> bool:
        if self.settings()["watch_all"]:
            return True
        return session.session_id in (self.store.state.get("watched") or [])

    def tick(self) -> None:
        if not self.chat_id:
            return
        self.hub.invalidate()
        sessions = [s for s in self.hub.recent(limit=40) if s.live]
        for session in sessions:
            try:
                self._observe(session)
            except Exception:
                LOG.exception("observing %s failed", session.session_id)
        self._fire_scheduled()

    def _observe(self, session) -> None:
        sid = session.session_id
        act = self.hub.activity(session)
        status = session.status
        if act and act.question:
            status = "asking"
        previous = self._previous.get(sid)
        self._previous[sid] = status
        if previous is None:
            # first sight (e.g. after a restart): remember the turn, announce nothing
            if act and act.turn_started:
                self._turn_seen.setdefault(sid, act.turn_started.isoformat())
            if status not in ("busy", "asking"):
                return

        watched = self.watched(session)
        settings = self.settings()
        turn_key = act.turn_started.isoformat() if act and act.turn_started else ""

        if status in ("busy", "asking") and watched and settings["dashboards"] and act:
            self._update_dashboard(session, act, status, turn_key)

        if status == "asking" and watched and settings["questions"] and act and act.question:
            key = f"{sid}:{act.question.get('tool_id')}"
            if key not in self._asked:
                self._asked.add(key)
                self._send_question(session, act)

        if previous in ("busy", "asking") and status == "idle":
            if watched and act and turn_key and self._turn_seen.get(f"done:{sid}") != turn_key:
                self._turn_seen[f"done:{sid}"] = turn_key
                self._finish(session, act, settings)
            self._autopilot(session)
        elif status == "idle" and previous == "idle":
            self._autopilot(session, quiet_for=20)

    # ------------------------------------------------------------ dashboard
    def _thread_for(self, session) -> int | None:
        if not self.topics_enabled():
            return None
        topics = self.store.state.get("topics") or {}
        if session.session_id in topics:
            return topics[session.session_id]
        name = f"{session.name} · {session.project or ''}".strip(" ·")
        try:
            colour = TOPIC_COLORS[sum(map(ord, session.session_id)) % len(TOPIC_COLORS)]
            topic = self.api.create_forum_topic(self.chat_id, f"🧠 {name}", colour)
        except Exception as exc:
            LOG.info("could not create a topic: %s", exc)
            return None
        thread = topic.get("message_thread_id")
        self.store.update_state("topics", lambda cur: {**(cur or {}), session.session_id: thread})
        return thread

    def _dash_state(self, sid: str) -> dict:
        return (self.store.state.get("dashboards") or {}).get(sid) or {}

    def _save_dash(self, sid: str, **values) -> None:
        def change(current):
            current = dict(current or {})
            entry = dict(current.get(sid) or {})
            entry.update(values)
            current[sid] = entry
            # keep the map small: only sessions seen recently
            if len(current) > 40:
                for key in list(current)[:-40]:
                    current.pop(key, None)
            return current
        self.store.update_state("dashboards", change)

    def remember_message(self, message_id, session_id) -> None:
        """So a reply to this message can be routed to its session."""
        if not message_id:
            return
        self.store.update_state(
            "session_messages",
            lambda cur: dict(list({**(cur or {}), str(message_id): session_id}.items())[-400:]))

    def _keyboard(self, session, done: bool = False) -> dict:
        ref = short_ref(session.session_id)
        rows = []
        if done:
            rows.append([
                {"text": "📄 diff", "callback_data": f"x:diff:{ref}"},
                {"text": "🚀 کامیت و پوش", "callback_data": f"x:commit:{ref}", "style": "success"},
            ])
            rows.append([
                {"text": "📸 ترمینال", "callback_data": f"x:shot:{ref}"},
                {"text": "📜 تاریخچه", "callback_data": f"x:last:{ref}"},
            ])
        else:
            rows.append([
                {"text": "⏸ توقف", "callback_data": f"x:stop:{ref}", "style": "danger"},
                {"text": "📸 ترمینال", "callback_data": f"x:shot:{ref}"},
                {"text": "🔄", "callback_data": f"x:refresh:{ref}"},
            ])
        url = self.webapp_url()
        if url:
            rows.append([{"text": "📱 باز کردن در پنل",
                          "web_app": {"url": f"{url}/?s={session.session_id}"}}])
        return {"inline_keyboard": rows}

    def render_dashboard(self, session, act, status: str) -> str:
        icon = STATUS_ICON.get(status, "🟢")
        started = act.turn_started.timestamp() if act.turn_started else self.now()
        state_word = {"busy": "در حال کار", "asking": "منتظر جواب تو"}.get(status, status)
        lines = [
            f"{icon} <b>{esc(session.name)}</b>" + (f" · {esc(session.project)}" if session.project else ""),
            f"<i>{state_word}</i> · ⏱ {clock(self.now() - started)} · 🔧 {fa(act.tool_count)}"
            f" · 🧠 {esc(model_label(act.model))} · 📦 {tokens(act.context_tokens)}",
        ]
        if act.prompt:
            via = "📲 " if act.prompt_via == "channel" else "👤 "
            lines.append(f"<blockquote>{via}{esc(one_line(act.prompt, 220))}</blockquote>")
        if act.todos:
            done = sum(1 for t in act.todos if t.status == "completed")
            lines.append(f"☑️ <b>کارها</b> {fa(done)}/{fa(len(act.todos))}")
            for todo in act.todos[:10]:
                text = todo.active_form if todo.status == "in_progress" and todo.active_form \
                    else todo.content
                text = esc(one_line(text, 70))
                if todo.status == "in_progress":
                    text = f"<b>{text}</b>"
                elif todo.status == "completed":
                    text = f"<s>{text}</s>"
                lines.append(f"{TODO_ICON.get(todo.status, '⬜️')} {text}")
        if act.tools:
            lines.append("🔧 <b>آخرین کارها</b>")
            for tool in act.tools[-6:]:
                mark = "" if tool.ok is None else (" ✓" if tool.ok else " ✗")
                if tool.ok is None and tool is act.tools[-1]:
                    mark = " …"
                lines.append(f"{tool.icon} <code>{esc(one_line(tool.summary, 64))}</code>{mark}")
        if act.texts:
            lines.append(f"<blockquote expandable>💬 {md(clip(act.texts[-1], 900))}</blockquote>")
        if act.question:
            lines.append(f"❓ <b>{esc(one_line(act.question.get('question'), 200))}</b>")
        lines.append(f"<i>به‌روز {local_time(pattern='%H:%M:%S')}</i>")
        return "\n".join(lines)[:TELEGRAM_LIMIT]

    def _throttled(self, key: str, every: float) -> bool:
        now = self.now()
        if now < self._next_send or now - self._last_edit.get(key, 0) < every:
            return True
        return False

    def _mark_sent(self, key: str) -> None:
        now = self.now()
        self._last_edit[key] = now
        self._next_send = now + 1.0  # stay well inside the per-chat rate limit

    def _backoff(self, exc: Exception) -> None:
        if isinstance(exc, TelegramError) and exc.retry_after:
            self._next_send = self.now() + float(exc.retry_after) + 1

    def _update_dashboard(self, session, act, status, turn_key, force: bool = False) -> None:
        sid = session.session_id
        if not force and self._throttled(sid, 3.0):
            return
        text = self.render_dashboard(session, act, status)
        # the timer line changes every second; hash without it so idle
        # stretches do not burn edits — a forced refresh still updates it
        digest = hashlib.sha1("\n".join(
            l for l in text.split("\n") if "⏱" not in l and "به‌روز" not in l
        ).encode()).hexdigest()
        entry = self._dash_state(sid)
        thread = self._thread_for(session)
        markup = self._keyboard(session)
        same_turn = entry.get("turn") == turn_key and entry.get("msg")
        try:
            if same_turn:
                if not force and self._hashes.get(sid) == digest and \
                        self.now() - self._last_edit.get(sid, 0) < 15:
                    return
                self.api.edit_message_text(self.chat_id, entry["msg"], text,
                                           reply_markup=markup, parse_mode="HTML")
            else:
                sent = self.api.send_message(self.chat_id, text, reply_markup=markup,
                                             parse_mode="HTML", message_thread_id=thread,
                                             disable_notification=True)
                self._save_dash(sid, msg=sent["message_id"], turn=turn_key, thread=thread)
                self.remember_message(sent["message_id"], sid)
                if thread:
                    try:
                        self.api.pin_chat_message(self.chat_id, sent["message_id"])
                    except Exception:
                        pass
            self._hashes[sid] = digest
            self._mark_sent(sid)
        except TelegramError as exc:
            if exc.not_modified:
                self._mark_sent(sid)
                return
            self._backoff(exc)
            if "message to edit not found" in (exc.description or ""):
                self._save_dash(sid, msg=None, turn=None)
            LOG.info("dashboard update failed: %s", exc)
        except Exception as exc:
            LOG.info("dashboard update failed: %s", exc)

    def refresh(self, session) -> None:
        act = self.hub.activity(session)
        if act:
            status = "asking" if act.question else session.status
            turn_key = act.turn_started.isoformat() if act.turn_started else ""
            self._update_dashboard(session, act, status, turn_key, force=True)

    # ----------------------------------------------------------------- done
    def render_done(self, session, act, git: dict) -> str:
        took = (act.turn_ms / 1000) if act.turn_ms else (
            (act.turn_ended - act.turn_started).total_seconds()
            if act.turn_ended and act.turn_started else None)
        lines = [f"✅ <b>{esc(session.name)}</b> تمام شد · {duration(took)}"]
        if act.prompt:
            lines.append(f"<blockquote>👤 {esc(one_line(act.prompt, 200))}</blockquote>")
        stats = [f"🔧 {fa(act.tool_count)} ابزار"]
        if act.files:
            stats.append(f"✏️ {fa(len(act.files))} فایل")
        elif git.get("dirty"):
            stats.append(f"✏️ {fa(len(git['dirty']))} فایل تغییرکرده")
        if git.get("branch"):
            change = ""
            if git.get("insertions") or git.get("deletions"):
                change = f" <code>+{git.get('insertions', 0)} −{git.get('deletions', 0)}</code>"
            stats.append(f"🌿 {esc(git['branch'])}{change}")
            if git.get("ahead"):
                stats.append(f"⬆️ {fa(git['ahead'])} کامیت پوش‌نشده")
        lines.append(" · ".join(stats))
        if act.files:
            shown = ", ".join(f"<code>{esc(f)}</code>" for f in act.files[-6:])
            more = f" و {fa(len(act.files) - 6)} تای دیگر" if len(act.files) > 6 else ""
            lines.append(f"📝 {shown}{more}")
        if act.todos:
            done = sum(1 for t in act.todos if t.status == "completed")
            lines.append(f"☑️ {fa(done)} از {fa(len(act.todos))} کار انجام شد")
        if act.last_text:
            budget = TELEGRAM_LIMIT - len("\n".join(lines)) - 80
            lines.append(f"<blockquote expandable>🤖 {md(clip(act.last_text, max(200, budget)))}"
                         "</blockquote>")
        return "\n".join(lines)[:TELEGRAM_LIMIT]

    def _stream_draft(self, text: str, thread) -> None:
        """Animate Claude's answer in as a draft bubble before the real card."""
        plain = clip(text, 1500)
        if len(plain) < 40:
            return
        draft_id = int(self.now() * 1000) % 2_000_000_000 or 1
        steps = 6
        try:
            for index in range(1, steps + 1):
                part = plain[: max(1, len(plain) * index // steps)]
                self.api.send_message_draft(self.chat_id, draft_id, "🤖 " + part,
                                            message_thread_id=thread)
                time.sleep(0.35)
        except Exception as exc:
            LOG.info("draft streaming unavailable: %s", exc)

    def _finish(self, session, act, settings) -> None:
        sid = session.session_id
        entry = self._dash_state(sid)
        thread = entry.get("thread") or self._thread_for(session)
        took = (act.turn_ms or 0) / 1000
        # the dashboard keeps its final state, quietly
        if entry.get("msg") and settings["dashboards"]:
            try:
                final = self.render_dashboard(session, act, "idle").replace(
                    "⚪️", "✅", 1)
                self.api.edit_message_text(self.chat_id, entry["msg"], final,
                                           reply_markup={"inline_keyboard": []},
                                           parse_mode="HTML")
            except Exception:
                pass
        if not settings["notify_done"] or took < float(settings["min_turn_seconds"] or 0):
            return
        from activity import git_summary
        git = git_summary(session.cwd) if session.cwd else {}
        if settings["stream"] and act.last_text:
            self._stream_draft(act.last_text, thread)
        text = self.render_done(session, act, git)
        try:
            sent = self.api.send_message(self.chat_id, text, reply_markup=self._keyboard(session, True),
                                         parse_mode="HTML", message_thread_id=thread,
                                         effect_id=None if thread else DONE_EFFECT)
        except TelegramError as exc:
            # effects are private-chat only and occasionally refused; retry plain
            LOG.info("done card failed (%s); retrying without extras", exc)
            try:
                sent = self.api.send_message(self.chat_id, text,
                                             reply_markup=self._keyboard(session, True),
                                             parse_mode="HTML", message_thread_id=thread)
            except Exception:
                LOG.exception("could not send the done card")
                return
        self.remember_message(sent.get("message_id"), sid)
        self._mark_sent(sid)

    # ------------------------------------------------------------- question
    def _send_question(self, session, act) -> None:
        question = act.question or {}
        options = question.get("options") or []
        ref = short_ref(session.session_id)
        rows = [[{"text": f"{fa(i + 1)}. {clip(label, 40)}", "callback_data": f"q:{ref}:{i + 1}"}]
                for i, label in enumerate(options[:8])]
        rows.append([{"text": "📸 ترمینال", "callback_data": f"x:shot:{ref}"}])
        text = (f"❓ <b>{esc(session.name)}</b> سؤال دارد:\n"
                f"<blockquote>{esc(clip(question.get('question'), 800))}</blockquote>")
        if question.get("multi"):
            text += "\n<i>چندگزینه‌ای است؛ هر گزینه را بزنی تیک می‌خورد، آخرش از پنل یا ترمینال تأیید کن.</i>"
        thread = self._dash_state(session.session_id).get("thread")
        try:
            sent = self.api.send_message(self.chat_id, text, reply_markup={"inline_keyboard": rows},
                                         parse_mode="HTML", message_thread_id=thread)
            self.remember_message(sent.get("message_id"), session.session_id)
        except Exception as exc:
            LOG.info("could not send the question: %s", exc)

    # ------------------------------------------------------------ autopilot
    def _autopilot(self, session, quiet_for: float = 0) -> None:
        pilots = self.store.state.get("autopilot") or {}
        project = session.project
        if not project or pilots.get(project) != session.session_id:
            return
        if quiet_for and self.now() - (session.updated_at or 0) / 1000 < quiet_for:
            return
        pending = [m for m in self.hub.queue(project) if not m.meta.get("delivered_at")]
        if not pending:
            return
        item = pending[0]
        result = self.hub.send_item(item, session)
        if result.ok:
            self._safe_send(f"🤖 <b>خلبان خودکار</b> · پیام #{fa(item.message_id)} را به "
                            f"{esc(session.name)} دادم ({fa(len(pending) - 1)} تای دیگر در صف).",
                            reply_to=item.message_id)
        else:
            LOG.info("autopilot could not deliver: %s", result.detail)

    # ------------------------------------------------------------ schedule
    def _fire_scheduled(self) -> None:
        for entry in self.hub.due():
            self.hub.unschedule(entry["id"])
            session = self.hub.find(entry.get("session")) or \
                self.hub.session_for_project(entry.get("project"))
            if not session:
                self._safe_send(f"⏰ پیام زمان‌بندی‌شده جایی برای رفتن نداشت:\n"
                                f"<blockquote>{esc(clip(entry.get('text'), 500))}</blockquote>")
                continue
            result = self.hub.deliver(session, entry.get("text") or "",
                                      meta={"kind": "scheduled"})
            word = "تحویل شد" if result.ok else f"تحویل نشد: {esc(result.detail)}"
            self._safe_send(f"⏰ پیام زمان‌بندی‌شده به <b>{esc(session.name)}</b> {word}\n"
                            f"<blockquote>{esc(clip(entry.get('text'), 300))}</blockquote>")

    def _safe_send(self, text: str, reply_to=None) -> None:
        try:
            self.api.send_message(self.chat_id, text, parse_mode="HTML",
                                  reply_to_message_id=reply_to)
        except Exception as exc:
            LOG.info("send failed: %s", exc)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)
