"""The polling bot: turns Telegram messages into files Claude can work through.

Routing rules
-------------
* Only senders listed in ``config.json`` are heard at all.
* If the sticky window (default 10 minutes, rolling) is still open, a message
  goes straight into that project.
* Otherwise it is parked in ``_holding`` and the bot asks which project, with
  one button per project.  Everything parked moves across on the first tap.

Durability
----------
An update's id is only confirmed to Telegram once its message is safely on
disk, so a crash mid-download costs a redelivery, never a message.
"""

from __future__ import annotations

import logging
import re
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from control import MODELS, Hub, build_continue_prompt  # noqa: F401 (re-exported)
from deliver import deliver as deliver_prompt, run_headless
from fmt import clip, esc, local_time, md, one_line
from sessions import SessionIndex
from store import HOLDING, InboxMessage, Store, safe_filename
from telegram_api import DOWNLOAD_LIMIT, TelegramError

LOG = logging.getLogger("telegram-inbox.bot")

# Everything the bot says in Telegram is written in Persian on purpose; the
# terminal side (the `inbox` CLI) is English. To run the bot in another
# language, translate HELP, KIND_LABELS and the f-strings in this module.
SEEN_HISTORY = 1000
SAVED_REACTION = "👀"
DONE_REACTION = "✍"

HELP = (
    "پیام‌هایت را همین‌جا بفرست (متن، عکس، فایل، ویس)؛ ذخیره می‌شوند تا کلاد "
    "به‌ترتیب انجامشان دهد. ویس خودش متن می‌شود.\n\n"
    "📁 صف\n"
    "/projects — انتخاب پروژه\n"
    "/project <name> — رفتن مستقیم به یک پروژه\n"
    "/status — چند پیام در صف است\n"
    "/queue — فهرست صف، هرکدام با دکمه‌ی ارسال/حذف/جابه‌جایی\n"
    "/clear — خالی کردن صف (با تأیید)\n\n"
    "🧠 سشن‌ها\n"
    "/sessions — همه‌ی سشن‌ها با وضعیت زنده\n"
    "/session — کارت سشن انتخاب‌شده با همه‌ی دکمه‌ها\n"
    "/new [پروژه] — سشن تازه در tmux\n"
    "/continue [توضیح] — صف را به سشن بده (فقط چیزهایی که هنوز نگرفته)\n"
    "/continue! [توضیح] — همه‌ی صف را دوباره بده\n"
    "/last [n] — چند پیام آخر سشن\n"
    "/stop — توقف کار فعلی (Esc)\n"
    "/shot — اسکرین‌شات ترمینال\n"
    "/diff — فایل diff تغییرات\n"
    "/model opus|sonnet|haiku — عوض کردن مدل\n"
    "/compact — فشرده کردن کانتکست (اول تأیید می‌گیرد)\n"
    "/watch — داشبورد زنده و اعلان پایان کار برای این سشن (روشن/خاموش)\n"
    "/autopilot — هر وقت سشن بیکار شد، پیام بعدی صف را خودش بدهد\n"
    "/later 21:30 متن  یا  /later 2h متن — ارسال زمان‌دار\n"
    "/panel — باز کردن Panel (مینی‌اپ)\n\n"
    "💡 روی داشبورد یا کارت «تمام شد» هر سشن ریپلای کنی، مستقیم به همان سشن می‌رود.\n"
    "/help — همین راهنما"
)

QUEUE_REPLY_CAP = 10
TAIL_CLIP = 320
TELEGRAM_LIMIT = 4000

# why the text could not simply be typed into the session's terminal
REFUSAL_REASONS = {
    "busy": "چیزی در کادر ورودی آن سشن تایپ شده و نشد کنارش بگذارم (Ctrl+S).\n"
            "از پنل ترمینالش را ببین، یا سشن را با کانال inbox باز کن تا دیگر تایپی لازم نباشد.",
    "unclear": "کادر ورودی آن سشن خالی به نظر نمی‌رسد — احتمالاً یک دیالوگ باز است "
               "(اجازه‌ی دسترسی، تأیید پوشه، انتخاب مدل …).\n"
               "اول جوابش را بده (از پنل → ترمینال)، یا اگر مطمئنی /continue! بزن.",
}

FALLBACK_REASONS = {
    "no_tmux": "این سشن باز است ولی داخل tmux نیست، پس نمی‌شود در ترمینالش تایپ کرد",
    "closed": "این سشن باز نیست",
    "pane_gone": "پنجره‌ی tmux این سشن دیگر وجود ندارد",
}


_FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")

KIND_LABELS = {
    "photo": "عکس",
    "document": "فایل",
    "video": "ویدیو",
    "animation": "گیف",
    "audio": "صدا",
    "voice": "ویس",
    "video_note": "ویدیو پیام",
    "sticker": "استیکر",
}


def fa(number) -> str:
    """Telegram-facing numbers read better in Persian digits."""
    return str(number).translate(_FA_DIGITS)


def describe(kinds: dict[str, int], has_text: bool) -> str:
    """A short summary of what arrived, e.g. "2 photos + caption"."""
    parts = [
        f"{fa(count)} {KIND_LABELS.get(kind, kind)}" if count > 1
        else KIND_LABELS.get(kind, kind)
        for kind, count in kinds.items()
    ]
    if has_text:
        parts.append("کپشن" if parts else "متن")
    return " + ".join(parts) or "پیام خالی"


def icon_for(kinds: dict[str, int]) -> str:
    if "photo" in kinds:
        return "🖼"
    return "📎" if kinds else "📝"


# kind -> default extension when Telegram gives us no filename
_MEDIA_KINDS = {
    "photo": ".jpg",
    "document": "",
    "video": ".mp4",
    "animation": ".mp4",
    "audio": ".mp3",
    "voice": ".ogg",
    "video_note": ".mp4",
    "sticker": ".webp",
}


def _attachments(message: dict) -> list[tuple[str, str, str | None, int]]:
    """Return ``(kind, file_id, preferred_name, size)`` for each attachment."""
    found = []
    photo = message.get("photo")
    if photo:
        largest = max(photo, key=lambda size: size.get("file_size") or 0)
        found.append(("photo", largest["file_id"], None, largest.get("file_size") or 0))
    for kind in ("document", "video", "animation", "audio", "voice", "video_note", "sticker"):
        item = message.get(kind)
        if item:
            found.append(
                (kind, item["file_id"], item.get("file_name"), item.get("file_size") or 0)
            )
    return found


TRANSCRIBE_SCRIPT = Path.home() / ".claude" / "skills" / "telegram-inbox" / "transcribe.sh"


def transcribe_voice(path: Path) -> str:
    """Voice to Persian text with the skill's own script (Groq whisper)."""
    if not TRANSCRIBE_SCRIPT.exists():
        return ""
    try:
        result = subprocess.run(["bash", str(TRANSCRIBE_SCRIPT), str(path)],
                                capture_output=True, text=True, timeout=600)
    except Exception as exc:
        LOG.info("transcription failed: %s", exc)
        return ""
    if result.returncode != 0:
        LOG.info("transcription failed: %s", (result.stderr or "")[-300:])
        return ""
    return result.stdout.strip()


_LATER = re.compile(r"^(?:(\d{1,2}):(\d{2})|(\d+)\s*(m|min|h|d))\s+(.+)$", re.S | re.I)


def parse_later(argument: str, now: float, tz_name: str = "Asia/Tehran"):
    """"21:30 text" or "45m text" / "2h text" -> (epoch, text), else None."""
    match = _LATER.match(argument.strip())
    if not match:
        return None
    hour, minute, amount, unit, text = match.groups()
    if amount:
        seconds = int(amount) * {"m": 60, "min": 60, "h": 3600, "d": 86400}[unit.lower()]
        return now + seconds, text.strip()
    try:
        from zoneinfo import ZoneInfo
        zone = ZoneInfo(tz_name)
    except Exception:
        zone = timezone.utc
    local = datetime.fromtimestamp(now, zone)
    target = local.replace(hour=int(hour) % 24, minute=int(minute), second=0, microsecond=0)
    if target.timestamp() <= now:
        target += timedelta(days=1)
    return target.timestamp(), text.strip()


class InboxBot:
    def __init__(self, store: Store, api, now=time.time, album_debounce: float = 2.0,
                 sessions=None, deliver=deliver_prompt, hub=None, webapp_url=lambda: None,
                 transcriber=None):
        self.store = store
        self.api = api
        self.now = now
        self.album_debounce = album_debounce
        self.sessions = sessions if sessions is not None else SessionIndex(store)
        self.deliver = deliver
        self.hub = hub or Hub(store, sessions=self.sessions, deliver=deliver, now=now)
        self.monitor = None  # set by the service once the live monitor runs
        self.webapp_url = webapp_url
        self.transcriber = transcriber if transcriber is not None else transcribe_voice
        self._albums: dict[str, dict] = {}
        self._durable: list[int] = []

    # ------------------------------------------------------------ main loop
    def poll_once(self, timeout: int = 0) -> int:
        state = self.store.state
        offset = int(state.get("offset") or 0)
        try:
            updates = self.api.get_updates(offset=offset, timeout=timeout)
        except TelegramError as exc:
            LOG.error("getUpdates: %s", exc)
            return 0
        except Exception as exc:  # network hiccup
            LOG.warning("getUpdates unavailable: %s", exc)
            return 0

        seen = set(state.get("seen_update_ids") or [])
        buffered = self._buffered_ids()
        self._durable = []
        highest = offset - 1

        for update in updates:
            update_id = update.get("update_id")
            if update_id is None:
                continue
            highest = max(highest, update_id)
            if update_id in seen or update_id in buffered:
                continue
            try:
                self._handle(update, update_id)
            except Exception:
                LOG.exception("update %s failed; it will be retried", update_id)

        self._flush_albums()

        held = min((album["ids"][0] for album in self._albums.values()), default=None)
        seen.update(self._durable)
        new_offset = held if held is not None else highest + 1
        self.store.set_state(
            offset=max(new_offset, 0),
            seen_update_ids=sorted(seen)[-SEEN_HISTORY:],
        )
        return len(self._durable)

    def run_forever(self, idle_timeout: int = 45) -> None:
        backoff = 1
        while True:
            timeout = 1 if self._albums else idle_timeout
            try:
                self.poll_once(timeout=timeout)
                backoff = 1
            except Exception:
                LOG.exception("poll loop error; backing off %ss", backoff)
                time.sleep(backoff)
                backoff = min(backoff * 2, 60)

    # ------------------------------------------------------------- dispatch
    def _handle(self, update: dict, update_id: int) -> None:
        if "callback_query" in update:
            self._on_callback(update["callback_query"])
            self._durable.append(update_id)
            return

        message = update.get("message") or update.get("edited_message")
        if not message:
            self._durable.append(update_id)
            return

        sender = (message.get("from") or {}).get("id")
        if not self._allowed(sender):
            LOG.warning("ignoring message from unauthorised sender %s", sender)
            self._durable.append(update_id)
            return

        text = message.get("text") or ""
        if text.startswith("/"):
            self._on_command(message, text)
            self._durable.append(update_id)
            return

        group = message.get("media_group_id")
        if group:
            album = self._albums.setdefault(group, {"parts": [], "ids": []})
            album["parts"].append(message)
            album["ids"].append(update_id)
            album["last_seen"] = self.now()
            return  # confirmed only once the whole album is written

        self._persist([message])
        self._durable.append(update_id)

    def _buffered_ids(self) -> set[int]:
        return {i for album in self._albums.values() for i in album["ids"]}

    def _flush_albums(self) -> None:
        for group in list(self._albums):
            album = self._albums[group]
            if self.now() - album["last_seen"] < self.album_debounce:
                continue
            parts = sorted(album["parts"], key=lambda p: p["message_id"])
            self._persist(parts)
            self._durable.extend(album["ids"])
            del self._albums[group]

    # -------------------------------------------------------------- storing
    def _persist(self, parts: list[dict]) -> None:
        first = parts[0]
        chat_id = first["chat"]["id"]
        pieces = [(p.get("text") or p.get("caption") or "").strip() for p in parts]
        text = "\n\n".join(p for p in pieces if p)

        media, errors, kinds, names = self._collect_media(parts)
        meta: dict = {}
        if kinds:
            meta["kinds"] = kinds
        if errors:
            meta["media_errors"] = errors
        origin = self._describe_origin(first)
        if origin:
            meta["forwarded_from"] = origin
        quoted = (first.get("reply_to_message") or {}).get("text")
        if quoted:
            meta["in_reply_to"] = quoted[:300]

        message = InboxMessage(
            message_id=first["message_id"],
            chat_id=chat_id,
            date=datetime.fromtimestamp(first["date"], timezone.utc),
            text=text,
            media_group_id=first.get("media_group_id"),
            sender=(first.get("from") or {}).get("id"),
            meta=meta,
        )

        target = self._routed_session(first)
        project = (target.project if target and target.project else None) or self.active_project()
        if project:
            path = self.store.save(project, message, media)
            self._extend_sticky(project)
            self._react(chat_id, first["message_id"], SAVED_REACTION)
            if target:
                self._send_direct(chat_id, self.store.load(path), target, kinds)
            else:
                receipt = self._send_receipt(chat_id, first["message_id"], project, kinds, names,
                                             bool(text), errors)
                self._maybe_transcribe(path, kinds, chat_id, receipt)
        else:
            path = self.store.save(HOLDING, message, media)
            self._ask_for_project(chat_id)
            self._maybe_transcribe(path, kinds, chat_id, None)

    def _routed_session(self, message: dict):
        """A reply to a session's message, or a message in its topic, goes to it."""
        replied = (message.get("reply_to_message") or {}).get("message_id")
        state = self.store.state
        reference = None
        if replied:
            reference = (state.get("session_messages") or {}).get(str(replied))
        thread = message.get("message_thread_id")
        if not reference and thread and message.get("is_topic_message"):
            for session_id, topic in (state.get("topics") or {}).items():
                if topic == thread:
                    reference = session_id
                    break
        return self.hub.find(reference) if reference else None

    def _send_direct(self, chat_id, stored: InboxMessage, session, kinds) -> None:
        """Hand one message straight to the session it was addressed to."""
        if kinds and any(k in kinds for k in ("voice", "audio", "video_note")):
            self._transcribe_now(stored)
            stored = self.store.load(stored.path)
        result = self.hub.send_item(stored, session, spawn=False)
        if not result.ok:
            why = REFUSAL_REASONS.get(result.reason) or result.detail
            self._safe(self.api.send_message, chat_id,
                       f"⚠️ به {session.name} نرسید؛ در صف {stored.project} ماند.\n{why}",
                       reply_to_message_id=stored.message_id)
            return
        self._react(chat_id, stored.message_id, "⚡")
        if result.method == "headless":
            self.spawn_headless(result, chat_id)
        if self.monitor:
            self.monitor.remember_message(stored.message_id, session.session_id)

    def _receipt_keyboard(self, message_id) -> dict:
        return {"inline_keyboard": [[
            {"text": "▶️ همین الان بفرست", "callback_data": f"i:send:{message_id}",
             "style": "primary"},
            {"text": "📁", "callback_data": f"i:mv:{message_id}"},
            {"text": "🗑", "callback_data": f"i:del:{message_id}"},
        ]]}

    def _send_receipt(self, chat_id, message_id, project, kinds, names, has_text, errors):
        """Tell the user exactly what was understood and filed."""
        queued = len(self.store.list_pending(project))
        lines = [
            f"📥 ذخیره شد ← {project}",
            f"{icon_for(kinds)} {describe(kinds, has_text)}  ·  {fa(queued)}مین پیام در صف",
        ]
        if names:
            lines.append("📎 " + "، ".join(names))
        if errors:
            lines.append("⚠ " + "؛ ".join(errors))
        return self._safe(self.api.send_message, chat_id, "\n".join(lines),
                          reply_to_message_id=message_id,
                          reply_markup=self._receipt_keyboard(message_id))

    # --------------------------------------------------------------- voice
    def _voice_path(self, message: InboxMessage):
        for path in message.media_paths():
            if path.suffix.lower() in (".ogg", ".oga", ".mp3", ".m4a", ".wav", ".mp4", ".opus"):
                return path
        return None

    def _transcribe_now(self, message: InboxMessage) -> str:
        audio = self._voice_path(message)
        if not audio or not self.transcriber or message.meta.get("transcribed"):
            return ""
        text = (self.transcriber(audio) or "").strip()
        if text and message.path and message.path.exists():
            body = (message.text + "\n\n" if message.text else "") + f"🎙 متن ویس:\n{text}"
            fresh = self.store.load(message.path)
            fresh.text = body
            fresh.meta["transcribed"] = True
            from store import _render, _atomic_write_text
            _atomic_write_text(message.path, _render(fresh))
        return text

    def _maybe_transcribe(self, path, kinds, chat_id, receipt) -> None:
        if not kinds or not any(k in kinds for k in ("voice", "audio", "video_note")):
            return
        if not self.transcriber:
            return

        def worker():
            try:
                message = self.store.load(path)
            except OSError:
                return  # moved already; the skill can still transcribe it
            text = self._transcribe_now(message)
            if text and receipt:
                self._safe(self.api.send_message, chat_id,
                           f"🎙 <b>متن ویس</b>\n<blockquote expandable>{esc(clip(text, 3500))}"
                           "</blockquote>", reply_to_message_id=message.message_id,
                           parse_mode="HTML")

        threading.Thread(target=worker, daemon=True).start()

    def _collect_media(self, parts: list[dict]):
        """Download everything attached; report what was seen, saved and lost.

        An item is either the bytes of a small file or a path to one a local
        Bot API server already wrote — a gigabyte video never enters memory.
        """
        media: list[tuple[str, bytes | Path]] = []
        errors: list[str] = []
        counters: dict[str, int] = {}
        kinds: dict[str, int] = {}
        names: list[str] = []
        used: set[str] = set()

        for part in parts:
            for kind, file_id, preferred, size in _attachments(part):
                counters[kind] = counters.get(kind, 0) + 1
                kinds[kind] = kinds.get(kind, 0) + 1
                if preferred:
                    name = safe_filename(preferred, f"{kind}-{counters[kind]}")
                else:
                    name = f"{kind.replace('_', '-')}-{counters[kind]}{_MEDIA_KINDS[kind]}"
                name = self._unique(name, used)
                if preferred:
                    names.append(name)
                if size and size > DOWNLOAD_LIMIT:
                    cap = DOWNLOAD_LIMIT // (1024 * 1024)
                    errors.append(f"{name}: بزرگ‌تر از {cap} مگابایت، دانلود نشد")
                    continue
                blob = self._download(file_id)
                if blob is None:
                    errors.append(f"{name}: دانلود نشد")
                    continue
                media.append((name, blob))
                used.add(name)
        return media, errors, kinds, names

    @staticmethod
    def _unique(name: str, used: set[str]) -> str:
        if name not in used:
            return name
        stem, dot, ext = name.rpartition(".")
        stem = stem or name
        for index in range(2, 100):
            candidate = f"{stem}-{index}{dot}{ext}" if dot else f"{name}-{index}"
            if candidate not in used:
                return candidate
        return f"{name}-{len(used)}"

    def _download(self, file_id: str) -> bytes | Path | None:
        try:
            info = self.api.get_file(file_id)
            return self.api.download(info["file_path"])
        except Exception as exc:
            LOG.warning("could not download %s: %s", file_id, exc)
            return None

    @staticmethod
    def _describe_origin(message: dict) -> str | None:
        origin = message.get("forward_origin") or {}
        chat = origin.get("chat") or origin.get("sender_chat") or {}
        user = origin.get("sender_user") or {}
        return (
            chat.get("title")
            or origin.get("sender_user_name")
            or (user.get("first_name") if user else None)
        )

    # ---------------------------------------------------------- project flow
    def active_project(self) -> str | None:
        state = self.store.state
        name = state.get("sticky_project")
        if not name:
            return None
        if self.now() >= float(state.get("sticky_until") or 0):
            return None
        return name if name in self.store.projects() else None

    def _extend_sticky(self, project: str) -> None:
        window = float(self.store.config.get("sticky_seconds") or 600)
        self.store.set_state(sticky_project=project, sticky_until=self.now() + window)

    def _project_keyboard(self) -> dict:
        names = sorted(self.store.projects())
        buttons = [{"text": name, "callback_data": f"p:{name}"} for name in names]
        rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        return {"inline_keyboard": rows or [[]]}

    @staticmethod
    def _summarise(message) -> str:
        kinds = message.meta.get("kinds") or {}
        return f"{icon_for(kinds)} {describe(kinds, bool(message.text))}"

    def _ask_for_project(self, chat_id) -> None:
        waiting = self.store.list_pending(HOLDING)
        lines = [f"📥 {fa(len(waiting))} پیام در انتظار:"]
        if len(waiting) > 5:
            lines.append("…")
        lines.extend(f"• {self._summarise(m)}" for m in waiting[-5:])
        lines.append("\nمال کدام پروژه است؟")
        text = "\n".join(lines)
        state = self.store.state
        prompt_id = state.get("prompt_message_id")
        if prompt_id:
            try:
                self.api.edit_message_text(chat_id, prompt_id, text, self._project_keyboard())
                return
            except Exception as exc:
                LOG.info("could not edit the project prompt (%s); sending a new one", exc)
        try:
            sent = self.api.send_message(chat_id, text, reply_markup=self._project_keyboard())
        except Exception:
            LOG.exception("could not ask which project this belongs to")
            return
        self.store.set_state(prompt_message_id=sent["message_id"], prompt_chat_id=chat_id)

    def _on_callback(self, query: dict) -> None:
        if not self._allowed((query.get("from") or {}).get("id")):
            return
        data = query.get("data") or ""
        origin = query.get("message") or {}
        chat_id = (origin.get("chat") or {}).get("id")
        prompt_id = origin.get("message_id")

        if data.startswith("s:"):
            self._choose_session(query, data[2:], chat_id, prompt_id)
            return

        handlers = {"x:": self._on_session_action, "q:": self._on_answer,
                    "i:": self._on_item_action, "n:": self._on_new_session,
                    "m:": self._on_model_choice}
        for prefix, handler in handlers.items():
            if data.startswith(prefix):
                try:
                    handler(query, data[len(prefix):], chat_id, prompt_id)
                except Exception:
                    LOG.exception("callback %s failed", data)
                    self._safe(self.api.answer_callback_query, query["id"], "خطا شد")
                return

        if data.startswith("clear:"):
            self._do_clear(query, data[6:], chat_id, prompt_id)
            return

        if not data.startswith("p:"):
            self._safe(self.api.answer_callback_query, query["id"], "")
            return

        name = data[2:]
        if name not in self.store.projects():
            self._safe(self.api.answer_callback_query, query["id"], "چنین پروژه‌ای نیست")
            return

        moved = self.store.flush_holding(name)
        self._extend_sticky(name)
        self.store.set_state(prompt_message_id=None)
        if chat_id and prompt_id:
            self._safe(
                self.api.edit_message_text,
                chat_id,
                prompt_id,
                f"📁 {name} — {len(moved)} پیام ذخیره شد",
            )
        self._safe(self.api.answer_callback_query, query["id"], f"📁 {name}")

    # -------------------------------------------------------------- commands
    def _on_command(self, message: dict, text: str) -> None:
        chat_id = message["chat"]["id"]
        head, _, tail = text.partition(" ")
        command = head.split("@")[0].lower()
        argument = tail.strip()

        if command in ("/start", "/help"):
            self._safe(self.api.send_message, chat_id, HELP)
        elif command == "/projects":
            self._safe(
                self.api.send_message,
                chat_id,
                "کدام پروژه؟",
                reply_markup=self._project_keyboard(),
            )
        elif command == "/project":
            if argument in self.store.projects():
                moved = self.store.flush_holding(argument)
                self._extend_sticky(argument)
                self.store.set_state(prompt_message_id=None)
                suffix = f" — {len(moved)} پیام منتقل شد" if moved else ""
                self._safe(self.api.send_message, chat_id, f"📁 {argument}{suffix}")
            else:
                self._safe(
                    self.api.send_message,
                    chat_id,
                    "این پروژه را نمی‌شناسم. یکی را انتخاب کن:",
                    reply_markup=self._project_keyboard(),
                )
        elif command == "/status":
            self._safe(self.api.send_message, chat_id, self._status_text())
        elif command == "/sessions":
            self._offer_sessions(chat_id)
        elif command == "/session":
            session = self.selected_session()
            if session:
                self._send_card(chat_id, session)
            else:
                self._safe(self.api.send_message, chat_id, self._session_text())
        elif command == "/last":
            self._show_tail(chat_id, argument)
        elif command in ("/continue", "/continue!"):
            self._continue(chat_id, argument, force=command.endswith("!"))
        elif command == "/queue":
            self._show_queue(chat_id)
        elif command == "/clear":
            self._ask_to_clear(chat_id)
        elif command in ("/stop", "/shot", "/diff", "/compact", "/watch", "/autopilot",
                         "/close", "/channel"):
            session = self.selected_session()
            if not session:
                self._safe(self.api.send_message, chat_id, "هیچ سشنی پیدا نشد. /sessions")
                return
            action = {"/shot": "shot", "/diff": "diff", "/stop": "stop", "/compact": "compact",
                      "/watch": "watch", "/autopilot": "pilot", "/close": "close",
                      "/channel": "chan"}[command]
            self._session_action(action, session, chat_id, None)
        elif command == "/model":
            session = self.selected_session()
            if session and argument in MODELS:
                result = self.hub.set_model(session, argument)
                self._safe(self.api.send_message, chat_id,
                           f"🧠 مدل {session.name} ← {argument}" if result.ok
                           else f"⚠️ نشد: {result.detail}")
            elif session:
                self._safe(self.api.send_message, chat_id, f"مدل {session.name}؟",
                           reply_markup=self._model_keyboard(session))
        elif command == "/new":
            self._offer_new_session(chat_id, argument)
        elif command == "/later":
            self._schedule(chat_id, argument)
        elif command in ("/panel", "/app"):
            self._offer_panel(chat_id)
        else:
            self._safe(self.api.send_message, chat_id, HELP)

    def _status_text(self) -> str:
        counts = self.store.counts()
        current = self.active_project()
        lines = [f"📁 پروژه فعلی: {current}" if current else "📁 پروژه فعلی: انتخاب نشده"]
        if counts:
            lines.append("")
            lines.extend(f"• {name}: {fa(count)} پیام در صف" for name, count in counts.items())
        else:
            lines.append("\n✅ صف خالی است.")
        return "\n".join(lines)

    # ---------------------------------------------------------------- queue
    def _show_queue(self, chat_id) -> None:
        """List the queue by replying to each message, so each is tappable.

        Telegram has no shareable link to a message in a private chat, so a
        reply is the only thing that gives you a "jump to it" affordance.
        """
        project = self.active_project()
        pending = self.store.list_pending(project) if project else []
        if not pending:
            self._safe(self.api.send_message, chat_id,
                       f"صف {project or '—'} خالی است.")
            return

        shown = pending[:QUEUE_REPLY_CAP]
        extra = len(pending) - len(shown)
        header = f"📋 {fa(len(pending))} پیام در صف {project}"
        if extra:
            header += f" — {fa(extra)} تای اول اینجا نیست، فقط {fa(len(shown))} تای آخر ریپلای می‌شود"
        self._safe(self.api.send_message, chat_id, header)

        for index, message in enumerate(shown, 1):
            kinds = message.meta.get("kinds") or {}
            body = " ".join(message.text.split())[:120] or "(بدون متن)"
            flags = ""
            if message.meta.get("priority"):
                flags += " 📌"
            if message.meta.get("delivered_at"):
                flags += " 📤 تحویل‌شده"
            keyboard = self._receipt_keyboard(message.message_id)
            keyboard["inline_keyboard"][0].insert(1, {"text": "⬆️",
                                                      "callback_data": f"i:up:{message.message_id}"})
            self._safe(
                self.api.send_message, chat_id,
                f"{fa(index)}. #{message.message_id} · {icon_for(kinds)} "
                f"{describe(kinds, bool(message.text))}{flags}\n{body}",
                reply_to_message_id=message.message_id,
                reply_markup=keyboard,
            )

    def _ask_to_clear(self, chat_id) -> None:
        project = self.active_project()
        pending = self.store.list_pending(project) if project else []
        if not pending:
            self._safe(self.api.send_message, chat_id, f"صف {project or '—'} از قبل خالی است.")
            return
        self._safe(
            self.api.send_message, chat_id,
            f"🧹 {fa(len(pending))} پیام صف «{project}» پاک شود؟\n"
            "(حذف نمی‌شوند؛ به پوشه‌ی انجام‌شده‌ها منتقل می‌شوند.)",
            reply_markup={"inline_keyboard": [[
                {"text": "بله، پاک کن", "callback_data": f"clear:{project}"},
                {"text": "نه", "callback_data": "clear:"},
            ]]},
        )

    def _do_clear(self, query, project, chat_id, prompt_id) -> None:
        if not project:
            self._safe(self.api.edit_message_text, chat_id, prompt_id, "باشد، دست نخورد.")
            self._safe(self.api.answer_callback_query, query["id"], "")
            return
        cleared = self.store.clear_pending(project)
        self._safe(self.api.edit_message_text, chat_id, prompt_id,
                   f"🧹 {fa(len(cleared))} پیام از صف «{project}» پاک شد.")
        self._safe(self.api.answer_callback_query, query["id"], f"{len(cleared)} پیام")

    # ------------------------------------------------------------- sessions
    def selected_session(self):
        """The session the user picked, else the best guess for this project."""
        reference = self.store.state.get("selected_session")
        chosen = self.sessions.find(reference) if reference else None
        return chosen or self.sessions.latest(self.active_project())

    def _offer_sessions(self, chat_id) -> None:
        found = self.hub.recent(limit=14)
        if not found:
            self._safe(self.api.send_message, chat_id, "هیچ سشنی پیدا نشد.")
            return
        chosen = self.store.state.get("selected_session")
        lines = ["🧠 <b>سشن‌ها</b>"]
        buttons = []
        for session in found:
            info = self.hub.describe(session)
            act = info.get("activity") or {}
            icon = {"busy": "🟢", "idle": "⚪️", "asking": "❓", "closed": "⚫️"}.get(
                info["status"], "🔵" if session.live else "⚫️")
            mark = " ✦" if session.session_id == chosen else ""
            extra = []
            if info["queue"]:
                extra.append(f"📥{fa(info['queue'])}")
            if info["channel"]:
                extra.append("🔌")
            if info["watched"]:
                extra.append("👁")
            tail = f" {' '.join(extra)}" if extra else ""
            if session.live:
                doing = ""
                if info["status"] == "busy" and act.get("tools"):
                    tool = act["tools"][-1]
                    doing = f"\n   {tool['icon']} <code>{esc(one_line(tool['summary'], 48))}</code>"
                lines.append(f"{icon} <b>{esc(info['name'])}</b> · {esc(session.project or '')}"
                             f"{tail}{mark}{doing}")
            label = f"{icon} {info['name']} · {session.project or (session.cwd.name if session.cwd else '?')}"
            buttons.append([{"text": clip(label, 60), "callback_data": f"s:{session.session_id}"}])
        closed = sum(1 for s in found if not s.live)
        if closed:
            lines.append(f"<i>+ {fa(closed)} سشن بسته (دکمه‌ها)</i>")
        url = self.webapp_url()
        if url:
            buttons.append([{"text": "📱 Panel", "web_app": {"url": url}}])
        self._safe(self.api.send_message, chat_id, "\n".join(lines),
                   reply_markup={"inline_keyboard": buttons}, parse_mode="HTML")

    def _choose_session(self, query, reference, chat_id, prompt_id) -> None:
        session = self.hub.find(reference)
        if not session:
            self._safe(self.api.answer_callback_query, query["id"], "این سشن دیگر نیست")
            return
        self.store.set_state(selected_session=session.session_id)
        if session.project:
            self._extend_sticky(session.project)
        self._safe(self.api.answer_callback_query, query["id"], session.name)
        self._send_card(chat_id, session)

    # ----------------------------------------------------------- session card
    def card_text(self, session) -> str:
        info = self.hub.describe(session)
        act = info.get("activity") or {}
        state = {"busy": "🟢 در حال کار", "idle": "⚪️ بیکار", "asking": "❓ منتظر جواب",
                 "closed": "⚫️ بسته"}.get(info["status"], info["status"])
        route = "🔌 کانال (بدون تایپ)" if info["channel"] else (
            "⌨️ tmux" if info["tmux"] else "⚙️ headless")
        lines = [f"🧠 <b>{esc(info['name'])}</b> · {esc(session.project or '')}",
                 f"{state} · {route}"]
        if act.get("model"):
            from fmt import model_label, tokens
            lines.append(f"🧠 {esc(model_label(act['model']))} · 📦 {tokens(act.get('context_tokens'))}")
        if info["queue"]:
            lines.append(f"📥 {fa(info['queue'])} پیام در صف {esc(session.project)}")
        if act.get("prompt"):
            lines.append(f"<blockquote>👤 {esc(one_line(act['prompt'], 200))}</blockquote>")
        if act.get("last_text"):
            lines.append(f"<blockquote expandable>🤖 {md(clip(act['last_text'], 1200))}</blockquote>")
        if act.get("recap"):
            lines.append(f"📝 <i>{esc(one_line(act['recap'], 300))}</i>")
        return "\n".join(lines)

    def card_keyboard(self, session, more: bool = False) -> dict:
        """A short keyboard by default; ⋯ opens the rest in place."""
        ref = session.session_id[:8]
        url = self.webapp_url()
        panel = ({"text": "📱 Panel", "web_app": {"url": f"{url}/?s={session.session_id}"}}
                 if url else None)
        if not session.live:
            rows = [[{"text": "▶️ باز کردن زنده در tmux", "callback_data": f"x:resume:{ref}",
                      "style": "primary"},
                     {"text": "📜 تاریخچه", "callback_data": f"x:last:{ref}"}]]
            if panel:
                rows.append([panel])
            return {"inline_keyboard": rows}

        queued = len(self.store.list_pending(session.project)) if session.project else 0
        rows = []
        if queued:
            rows.append([{"text": f"▶️ {fa(queued)} پیام صف را بده", "callback_data": f"x:cont:{ref}",
                          "style": "primary"}])
        if not more:
            rows.append([{"text": "⏸ توقف", "callback_data": f"x:stop:{ref}"},
                         {"text": "📸 ترمینال", "callback_data": f"x:shot:{ref}"}])
            rows.append(([panel] if panel else [])
                        + [{"text": "⋯ بیشتر", "callback_data": f"x:more:{ref}"}])
            return {"inline_keyboard": rows}

        watched = session.session_id in (self.store.state.get("watched") or [])
        pilot = (self.store.state.get("autopilot") or {}).get(session.project or "") == \
            session.session_id
        rows.append([{"text": "⏸ توقف", "callback_data": f"x:stop:{ref}"},
                     {"text": "📸 ترمینال", "callback_data": f"x:shot:{ref}"},
                     {"text": "📜 تاریخچه", "callback_data": f"x:last:{ref}"}])
        rows.append([{"text": "📄 diff", "callback_data": f"x:diff:{ref}"},
                     {"text": "🚀 کامیت", "callback_data": f"x:commit:{ref}"},
                     {"text": "🧠 مدل", "callback_data": f"x:model:{ref}"}])
        rows.append([{"text": "👁 " + ("دنبال: روشن" if watched else "دنبال: خاموش"),
                      "callback_data": f"x:watch:{ref}"},
                     {"text": "🤖 " + ("خلبان: روشن" if pilot else "خلبان: خاموش"),
                      "callback_data": f"x:pilot:{ref}"}])
        rows.append([{"text": "🗜 compact", "callback_data": f"x:compact:{ref}"}]
                    + ([{"text": "🔌 کانال", "callback_data": f"x:chan:{ref}"}]
                       if not self.hub.has_channel(session) and session.tmux_pane else [])
                    + [{"text": "⏹ بستن", "callback_data": f"x:close:{ref}", "style": "danger"}])
        rows.append(([panel] if panel else [])
                    + [{"text": "‹ کمتر", "callback_data": f"x:less:{ref}"}])
        return {"inline_keyboard": rows}

    def _send_card(self, chat_id, session, edit_id=None, more=False) -> None:
        text, markup = self.card_text(session), self.card_keyboard(session, more)
        if edit_id:
            try:
                self.api.edit_message_text(chat_id, edit_id, text, reply_markup=markup,
                                           parse_mode="HTML")
                return
            except Exception as exc:
                if isinstance(exc, TelegramError) and exc.not_modified:
                    return
        sent = self._safe(self.api.send_message, chat_id, text, reply_markup=markup,
                          parse_mode="HTML")
        if sent and self.monitor:
            self.monitor.remember_message(sent.get("message_id"), session.session_id)

    def _model_keyboard(self, session) -> dict:
        ref = session.session_id[:8]
        return {"inline_keyboard": [[{"text": m.capitalize(), "callback_data": f"m:{ref}:{m}"}
                                     for m in MODELS]]}

    def _on_model_choice(self, query, data, chat_id, prompt_id) -> None:
        ref, _, model = data.partition(":")
        session = self.hub.find(ref)
        if not session:
            self._safe(self.api.answer_callback_query, query["id"], "سشن پیدا نشد")
            return
        result = self.hub.set_model(session, model)
        self._safe(self.api.answer_callback_query, query["id"],
                   f"مدل ← {model}" if result.ok else "نشد: " + result.detail[:150],
                   show_alert=not result.ok)
        if result.ok and prompt_id:
            self._safe(self.api.edit_message_text, chat_id, prompt_id,
                       f"🧠 مدل {session.name} ← {model}")

    def _on_session_action(self, query, data, chat_id, prompt_id) -> None:
        action, _, ref = data.partition(":")
        session = self.hub.find(ref)
        if not session:
            self._safe(self.api.answer_callback_query, query["id"], "این سشن دیگر نیست")
            return
        self._session_action(action, session, chat_id, query, prompt_id)

    def _session_action(self, action, session, chat_id, query, prompt_id=None) -> None:
        def answer(text="", alert=False):
            if query:
                self._safe(self.api.answer_callback_query, query["id"], text[:190],
                           show_alert=alert)
            elif text:
                self._safe(self.api.send_message, chat_id, text)

        if action == "stop":
            answer("⏸ Esc زده شد" if self.hub.interrupt(session) else "در tmux نیست؛ نشد",
                   alert=not session.tmux_pane)
        elif action == "shot":
            answer("📸 دارم می‌گیرم…")
            path = self.hub.screenshot(session)
            if not path:
                self._safe(self.api.send_message, chat_id, "این سشن ترمینالی ندارد که ببینم.")
                return
            self._safe(self.api.send_document, chat_id, path,
                       caption=f"📸 {session.name} · {local_time(pattern='%H:%M:%S')}")
        elif action == "diff":
            path = self.hub.diff_file(session)
            if not path:
                answer("تغییری نیست ✨", alert=True)
                return
            answer("📄")
            from activity import git_summary
            git = git_summary(session.cwd)
            caption = (f"📄 {session.project} · {git.get('branch', '')} · "
                       f"+{git.get('insertions', 0)} −{git.get('deletions', 0)}")
            self._safe(self.api.send_document, chat_id, path, caption=caption)
        elif action == "commit":
            result = self.hub.deliver(
                session,
                "تغییرات فعلی را طبق قوانین همین پروژه کامیت و پوش کن (پیام کامیت انگلیسی). "
                "اگر چیزی نباید کامیت شود یا تستی شکسته است، اول بگو.",
                meta={"kind": "commit"}, spawn=False)
            if result.ok and result.method == "headless":
                self.spawn_headless(result, chat_id)
            answer("🚀 به سشن گفتم کامیت و پوش کند" if result.ok else "نشد: " + result.detail,
                   alert=not result.ok)
        elif action == "last":
            answer()
            self.store.set_state(selected_session=session.session_id)
            self._show_tail(chat_id, "6")
        elif action == "refresh":
            if self.monitor:
                self.monitor.refresh(session)
            answer("🔄")
        elif action == "watch":
            on = session.session_id not in (self.store.state.get("watched") or [])
            self.hub.watch(session.session_id, on)
            answer("👁 داشبورد زنده و اعلان پایان روشن شد" if on else "👁 دیگر دنبالش نمی‌کنم")
            if prompt_id and query:
                self._send_card(chat_id, session, edit_id=prompt_id, more=True)
        elif action == "pilot":
            if not session.project:
                answer("این سشن پروژه‌ی مشخصی ندارد", alert=True)
                return
            on = (self.store.state.get("autopilot") or {}).get(session.project) != session.session_id
            self.hub.set_autopilot(session.project, session.session_id if on else None)
            if on:
                self.hub.watch(session.session_id, True)
            answer(f"🤖 خلبان خودکار {'روشن' if on else 'خاموش'} شد — صف {session.project}"
                   + (" هر بار که بیکار شد، پیام بعدی را می‌گیرد" if on else ""), alert=on)
            if prompt_id and query:
                self._send_card(chat_id, session, edit_id=prompt_id, more=True)
        elif action == "model":
            answer()
            self._safe(self.api.send_message, chat_id, f"🧠 مدل {session.name}؟",
                       reply_markup=self._model_keyboard(session))
        elif action in ("more", "less"):
            answer()
            if prompt_id and query:
                self._safe(self.api.edit_message_reply_markup, chat_id, prompt_id,
                           self.card_keyboard(session, more=action == "more"))
        elif action == "compact":
            # compacting throws away the detail of the conversation: always ask first
            answer()
            ref = session.session_id[:8]
            self._safe(self.api.send_message, chat_id,
                       f"🗜 کانتکست <b>{esc(session.name)}</b> فشرده شود؟\n"
                       "<i>جزئیات گفتگو به یک خلاصه تبدیل می‌شود و برنمی‌گردد.</i>",
                       parse_mode="HTML",
                       reply_markup={"inline_keyboard": [[
                           {"text": "🗜 بله، compact کن", "callback_data": f"x:compactok:{ref}",
                            "style": "danger"},
                           {"text": "نه", "callback_data": f"x:compactno:{ref}"}]]})
        elif action == "compactok":
            result = self.hub.slash(session, "/compact")
            answer("🗜 compact شروع شد" if result.ok else "نشد: " + result.detail,
                   alert=not result.ok)
            if prompt_id and query:
                self._safe(self.api.edit_message_text, chat_id, prompt_id,
                           f"🗜 compact {session.name} شروع شد." if result.ok
                           else f"⚠️ compact نشد: {result.detail}")
        elif action == "compactno":
            answer("باشد")
            if prompt_id and query:
                self._safe(self.api.edit_message_text, chat_id, prompt_id,
                           "🗜 compact لغو شد؛ کانتکست دست نخورد.")
        elif action == "cont":
            answer()
            self.store.set_state(selected_session=session.session_id)
            self._continue(chat_id, "")
        elif action == "close":
            ok = self.hub.close(session)
            answer("⏹ بسته شد" if ok else "نشد ببندمش", alert=not ok)
        elif action == "resume":
            ok, detail = self.hub.resume_live(session)
            answer(("▶️ در tmux باز شد: " + detail) if ok else "نشد: " + detail, alert=True)
        elif action == "chan":
            answer("🔌 دارم سشن را با کانال دوباره باز می‌کنم…")

            def worker():
                ok, detail = self.hub.restart_with_channel(session)
                text = ("🔌 " + session.name + " با کانال inbox دوباره باز شد؛ از این به بعد "
                        "پیام‌ها بدون تایپ و بدون دست زدن به پیش‌نویس می‌رسند.") if ok else \
                    f"⚠️ کانال روشن نشد: {detail}"
                self._safe(self.api.send_message, chat_id, text)
            threading.Thread(target=worker, daemon=True).start()
        else:
            answer()

    def _on_answer(self, query, data, chat_id, prompt_id) -> None:
        """A tap on one of the options of a question Claude asked."""
        ref, _, number = data.partition(":")
        session = self.hub.find(ref)
        if not session or not number.isdigit():
            self._safe(self.api.answer_callback_query, query["id"], "دیگر معتبر نیست")
            return
        ok = self.hub.press(session, [number])
        self._safe(self.api.answer_callback_query, query["id"],
                   f"گزینه‌ی {fa(number)} زده شد" if ok else "نشد؛ از پنل → ترمینال جواب بده",
                   show_alert=not ok)
        if ok and prompt_id:
            self._safe(self.api.edit_message_reply_markup, chat_id, prompt_id, None)

    # ------------------------------------------------------------ queue items
    def _on_item_action(self, query, data, chat_id, prompt_id) -> None:
        parts = data.split(":")
        action, message_id = parts[0], parts[1] if len(parts) > 1 else ""
        if action == "unsched":
            self.hub.unschedule(message_id)
            self._safe(self.api.answer_callback_query, query["id"], "لغو شد")
            if prompt_id:
                self._safe(self.api.edit_message_text, chat_id, prompt_id, "⏰ لغو شد.")
            return
        message = self.hub.find_item(int(message_id)) if message_id.isdigit() else None
        if not message:
            self._safe(self.api.answer_callback_query, query["id"], "این پیام دیگر در صف نیست")
            if prompt_id:
                self._safe(self.api.edit_message_reply_markup, chat_id, prompt_id, None)
            return
        if action == "send":
            session = self.hub.session_for_project(message.project) or self.selected_session()
            if not session:
                self._safe(self.api.answer_callback_query, query["id"],
                           "سشن بازی برای این پروژه نیست. /new", show_alert=True)
                return
            result = self.hub.send_item(message, session, spawn=False)
            if result.ok and result.method == "headless":
                self.spawn_headless(result, chat_id)
            how = {"channel": "🔌 از کانال", "tmux": "⌨️ تایپ شد", "headless": "⚙️ headless"}
            self._safe(self.api.answer_callback_query, query["id"],
                       f"▶️ به {session.name} رسید ({how.get(result.method, '')})" if result.ok
                       else "⚠️ " + (REFUSAL_REASONS.get(result.reason) or result.detail)[:180],
                       show_alert=not result.ok)
            if result.ok and prompt_id:
                self._safe(self.api.edit_message_reply_markup, chat_id, prompt_id, None)
                self._react(chat_id, message.message_id, "⚡")
        elif action == "del":
            self.hub.drop(message)
            self._safe(self.api.answer_callback_query, query["id"], "🗑 از صف برداشته شد")
            if prompt_id:
                self._safe(self.api.edit_message_text, chat_id, prompt_id,
                           f"🗑 پیام #{fa(message.message_id)} از صف {message.project} برداشته شد.")
        elif action == "up":
            self.hub.bump(message, True)
            self._safe(self.api.answer_callback_query, query["id"], "⬆️ رفت بالای صف")
        elif action == "mv":
            names = sorted(self.store.projects())
            buttons = [{"text": n, "callback_data": f"i:to:{message.message_id}:{i}"}
                       for i, n in enumerate(names) if n != message.project]
            rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
            self._safe(self.api.answer_callback_query, query["id"], "")
            self._safe(self.api.send_message, chat_id, "📁 به کدام پروژه برود؟",
                       reply_markup={"inline_keyboard": rows},
                       reply_to_message_id=message.message_id)
        elif action == "to" and len(parts) > 2 and parts[2].isdigit():
            names = sorted(self.store.projects())
            index = int(parts[2])
            if index >= len(names):
                self._safe(self.api.answer_callback_query, query["id"], "پروژه پیدا نشد")
                return
            self.hub.move(message, names[index])
            self._safe(self.api.answer_callback_query, query["id"], f"📁 {names[index]}")
            if prompt_id:
                self._safe(self.api.edit_message_text, chat_id, prompt_id,
                           f"📁 پیام #{fa(message.message_id)} رفت به صف {names[index]}")
        else:
            self._safe(self.api.answer_callback_query, query["id"], "")

    # ------------------------------------------------------------ new session
    def _offer_new_session(self, chat_id, argument: str) -> None:
        names = sorted(self.store.projects())
        if argument and argument.split()[0] in names:
            project = argument.split()[0]
            ok, detail = self.hub.new_session(project)
            self._safe(self.api.send_message, chat_id,
                       f"🆕 سشن تازه در {project} باز شد (tmux: {detail}). چند ثانیه بعد در /sessions هست."
                       if ok else f"⚠️ نشد: {detail}")
            return
        buttons = [{"text": n, "callback_data": f"n:{i}"} for i, n in enumerate(names)]
        rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        self._safe(self.api.send_message, chat_id, "🆕 سشن تازه در کدام پروژه؟",
                   reply_markup={"inline_keyboard": rows})

    def _on_new_session(self, query, data, chat_id, prompt_id) -> None:
        names = sorted(self.store.projects())
        if not data.isdigit() or int(data) >= len(names):
            self._safe(self.api.answer_callback_query, query["id"], "پروژه پیدا نشد")
            return
        project = names[int(data)]
        ok, detail = self.hub.new_session(project)
        self._safe(self.api.answer_callback_query, query["id"], "🆕" if ok else "نشد")
        if prompt_id:
            self._safe(self.api.edit_message_text, chat_id, prompt_id,
                       f"🆕 سشن تازه در {project} باز شد (tmux: {detail}).\n"
                       "با کانال inbox بالا می‌آید، پس پیام‌ها مستقیم می‌رسند." if ok
                       else f"⚠️ نشد: {detail}")
        if ok:
            self._extend_sticky(project)

    # ---------------------------------------------------------------- later
    def _schedule(self, chat_id, argument: str) -> None:
        parsed = parse_later(argument, self.now(), self.store.config.get("timezone") or "Asia/Tehran")
        if not parsed:
            self._safe(self.api.send_message, chat_id,
                       "مثال:\n/later 21:30 تست‌ها را اجرا کن\n/later 2h گزارش امروز را بده")
            return
        at, text = parsed
        session = self.selected_session()
        project = self.active_project() or (session.project if session else None)
        entry = self.hub.schedule(at, text, session.session_id if session else None, project)
        where = session.name if session else (project or "—")
        self._safe(self.api.send_message, chat_id,
                   f"⏰ ساعت {local_time(at)} به {where} می‌دهم:\n«{clip(text, 300)}»",
                   reply_markup={"inline_keyboard": [[
                       {"text": "لغو", "callback_data": f"i:unsched:{entry['id']}"}]]})

    def _offer_panel(self, chat_id) -> None:
        url = self.webapp_url()
        if not url:
            self._safe(self.api.send_message, chat_id,
                       "پنل هنوز آدرس عمومی ندارد (تونل بالا نیامده). چند ثانیه بعد دوباره بزن.")
            return
        self._safe(self.api.send_message, chat_id, "📱 پنل سشن‌ها:",
                   reply_markup={"inline_keyboard": [[{"text": "📱 Panel",
                                                       "web_app": {"url": url}}]]})

    def _session_text(self) -> str:
        session = self.selected_session()
        if not session:
            return "هیچ سشنی پیدا نشد. /sessions"
        state = "در حال اجرا" if session.live else "بسته"
        pane = f" · {session.tmux_pane}" if session.tmux_pane else ""
        return f"🧠 {session.name}\n{session.project or session.cwd} · {state}{pane}"

    def _show_tail(self, chat_id, argument) -> None:
        session = self.selected_session()
        if not session:
            self._safe(self.api.send_message, chat_id, "هیچ سشنی پیدا نشد. /sessions")
            return
        count = int(argument) if argument.strip().isdigit() else 5
        turns = self.sessions.tail(session, count)
        if not turns:
            self._safe(self.api.send_message, chat_id,
                       f"🧠 {session.name}\nهنوز پیامی در این سشن نیست.")
            return
        lines = [f"🧠 {session.label}", "—" * 12]
        for turn in turns:
            who = "👤" if turn.role == "user" else "🤖"
            stamp = turn.at.strftime("%H:%M") if turn.at else ""
            body = " ".join(turn.text.split())
            if len(body) > TAIL_CLIP:
                body = body[:TAIL_CLIP] + "…"
            lines.append(f"{who} {stamp} {body}".strip())
        text = "\n\n".join(lines)
        if len(text) > TELEGRAM_LIMIT:
            text = text[:TELEGRAM_LIMIT] + "…"
        self._safe(self.api.send_message, chat_id, text)

    def _continue(self, chat_id, note, force: bool = False) -> None:
        session = self.selected_session()
        if not session:
            self._safe(self.api.send_message, chat_id,
                       "اول با /sessions یک سشن انتخاب کن.")
            return

        # The queue belongs to the project you are sending to, which is not
        # necessarily the project the target session happens to run in.
        project = self.active_project() or session.project
        result, handed = self.hub.continue_queue(session, project, note, resend=force,
                                                 spawn=False)
        if result is None:
            pending = self.store.list_pending(project) if project else []
            if pending:
                self._safe(
                    self.api.send_message, chat_id,
                    f"همه‌ی {fa(len(pending))} پیام صف {project} قبلاً به سشن داده شده‌اند.\n"
                    "برای دوباره فرستادنشان /continue! بزن، یا بعد از /continue توضیح بنویس.",
                )
                return
            self._safe(
                self.api.send_message, chat_id,
                f"صف {project or session.name} خالی است؛ چیزی برای تحویل نیست.\n"
                "یا اول فایل/پیام بفرست، یا بعد از /continue توضیح بنویس.",
            )
            return

        if not result.ok:
            # deliver() speaks English for the terminal; the chat gets Persian.
            why = REFUSAL_REASONS.get(result.reason) or result.detail
            self._safe(self.api.send_message, chat_id, f"⚠️ تحویل نشد.\n{why}")
            return
        if result.method == "headless":
            why = FALLBACK_REASONS.get(result.reason, "نشد در ترمینال سشن تایپ کرد")
            self._safe(self.api.send_message, chat_id,
                       f"⚙️ {why}؛ به‌جایش headless اجرا شد "
                       f"({len(handed)} پیام). نتیجه را همین‌جا می‌فرستم.")
            self.spawn_headless(result, chat_id)
            return
        note_mismatch = (
            f"\n⚠️ صف مال «{project}» است ولی این سشن در «{session.project}» کار می‌کند؛ "
            "مسیر فایل‌ها مطلق است پس مشکلی نیست، فقط حواست باشد."
            if project and session.project and project != session.project else ""
        )
        how = {
            "channel": "🔌 از کانال inbox رسید — کادر ورودی دست نخورد",
            "tmux": "⌨️ " + ("پیش‌نویست کنار گذاشته شد و بعدش برمی‌گردد"
                            if result.reason == "stashed" else "در ترمینالش تایپ شد"),
        }.get(result.method, result.detail)
        sent = self._safe(self.api.send_message, chat_id,
                          f"▶️ به سشن {session.name} تحویل شد — {how} "
                          f"({len(handed)} پیام از صف {project}){note_mismatch}")
        if sent and self.monitor:
            self.monitor.remember_message(sent.get("message_id"), session.session_id)

    def spawn_headless(self, delivery, chat_id) -> None:
        """Run a headless continuation off-thread and post the result back."""
        def worker():
            output = run_headless(delivery)
            body = output.strip() or "(بدون خروجی)"
            self._safe(self.api.send_message, chat_id, f"⚙️ نتیجه:\n{body[:TELEGRAM_LIMIT]}")

        threading.Thread(target=worker, daemon=True).start()

    # ---------------------------------------------------------------- utils
    def _allowed(self, user_id) -> bool:
        return user_id in (self.store.config.get("allowed_user_ids") or [])

    def _react(self, chat_id, message_id, emoji) -> None:
        self._safe(self.api.set_message_reaction, chat_id, message_id, emoji)

    @staticmethod
    def _safe(function, *args, **kwargs):
        try:
            return function(*args, **kwargs)
        except Exception as exc:
            LOG.info("telegram call %s failed: %s", getattr(function, "__name__", "?"), exc)
            return None
