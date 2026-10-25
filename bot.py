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
import threading
import time
from datetime import datetime, timezone

from deliver import deliver as deliver_prompt, run_headless
from sessions import SessionIndex
from store import HOLDING, InboxMessage, Store, safe_filename
from pathlib import Path

from telegram_api import DOWNLOAD_LIMIT, TelegramError

LOG = logging.getLogger("telegram-inbox.bot")

# Everything the bot says in Telegram is written in Persian on purpose; the
# terminal side (the `inbox` CLI) is English. To run the bot in another
# language, translate HELP, KIND_LABELS and the f-strings in this module.
SEEN_HISTORY = 1000
SAVED_REACTION = "👀"
DONE_REACTION = "✍"

HELP = (
    "پیام‌هایت را همین‌جا بفرست (متن، عکس، فایل)؛ ذخیره می‌شوند تا کلاد "
    "به‌ترتیب انجامشان دهد.\n\n"
    "/projects — انتخاب پروژه\n"
    "/project <name> — رفتن مستقیم به یک پروژه\n"
    "/status — چند پیام در صف است\n"
    "/queue — فهرست پیام‌های در صف (هرکدام ریپلای می‌شود تا بشود پرید سراغش)\n"
    "/clear — خالی کردن صف (با تأیید)\n"
    "/sessions — انتخاب سشن کلاد\n"
    "/last [n] — چند پیام آخر آن سشن\n"
    "/continue [توضیح] — «فایل‌ها را فرستادم، کارت را ادامه بده»\n"
    "/help — همین راهنما"
)

QUEUE_REPLY_CAP = 10
TAIL_CLIP = 320
TELEGRAM_LIMIT = 4000

# why the text could not simply be typed into the session's terminal
REFUSAL_REASONS = {
    "busy": "چیزی در کادر ورودی آن سشن تایپ شده و نمی‌خواهم رویش بنویسم.\n"
            "یا پاکش کن، یا /continue! بزن تا با اجبار بفرستم.",
    "unclear": "کادر ورودی آن سشن خالی به نظر نمی‌رسد — احتمالاً یک دیالوگ باز است "
               "(اجازه‌ی دسترسی، تأیید پوشه، انتخاب مدل …).\n"
               "اول جوابش را بده، یا اگر مطمئنی /continue! بزن.",
}

FALLBACK_REASONS = {
    "no_tmux": "این سشن باز است ولی داخل tmux نیست، پس نمی‌شود در ترمینالش تایپ کرد",
    "closed": "این سشن باز نیست",
    "pane_gone": "پنجره‌ی tmux این سشن دیگر وجود ندارد",
}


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


class InboxBot:
    def __init__(self, store: Store, api, now=time.time, album_debounce: float = 2.0,
                 sessions=None, deliver=deliver_prompt):
        self.store = store
        self.api = api
        self.now = now
        self.album_debounce = album_debounce
        self.sessions = sessions if sessions is not None else SessionIndex(store)
        self.deliver = deliver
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

        project = self.active_project()
        if project:
            self.store.save(project, message, media)
            self._extend_sticky(project)
            self._react(chat_id, first["message_id"], SAVED_REACTION)
            self._send_receipt(chat_id, first["message_id"], project, kinds, names,
                               bool(text), errors)
        else:
            self.store.save(HOLDING, message, media)
            self._ask_for_project(chat_id)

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
        self._safe(self.api.send_message, chat_id, "\n".join(lines),
                   reply_to_message_id=message_id)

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
            self._safe(self.api.send_message, chat_id, self._session_text())
        elif command == "/last":
            self._show_tail(chat_id, argument)
        elif command in ("/continue", "/continue!"):
            self._continue(chat_id, argument, force=command.endswith("!"))
        elif command == "/queue":
            self._show_queue(chat_id)
        elif command == "/clear":
            self._ask_to_clear(chat_id)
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
            self._safe(
                self.api.send_message, chat_id,
                f"{fa(index)}. #{message.message_id} · {icon_for(kinds)} "
                f"{describe(kinds, bool(message.text))}\n{body}",
                reply_to_message_id=message.message_id,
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
        found = self.sessions.recent(limit=12)
        if not found:
            self._safe(self.api.send_message, chat_id, "هیچ سشنی پیدا نشد.")
            return
        buttons = [[{"text": s.label, "callback_data": f"s:{s.session_id}"}] for s in found]
        self._safe(self.api.send_message, chat_id, "کدام سشن؟",
                   reply_markup={"inline_keyboard": buttons})

    def _choose_session(self, query, reference, chat_id, prompt_id) -> None:
        session = self.sessions.find(reference)
        if not session:
            self._safe(self.api.answer_callback_query, query["id"], "این سشن دیگر نیست")
            return
        self.store.set_state(selected_session=session.session_id)
        if session.project:
            self._extend_sticky(session.project)
        if chat_id and prompt_id:
            self._safe(self.api.edit_message_text, chat_id, prompt_id,
                       f"🧠 {session.label}")
        self._safe(self.api.answer_callback_query, query["id"], session.name)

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
        pending = self.store.list_pending(project) if project else []
        if not pending and not note.strip():
            self._safe(
                self.api.send_message, chat_id,
                f"صف {project or session.name} خالی است؛ چیزی برای تحویل نیست.\n"
                "یا اول فایل/پیام بفرست، یا بعد از /continue توضیح بنویس.",
            )
            return
        prompt = build_continue_prompt(pending, note)
        allow_headless = bool(self.store.config.get("headless", True))
        result = self.deliver(session, prompt, allow_headless=allow_headless, force=force)

        if not result.ok:
            # deliver() speaks English for the terminal; the chat gets Persian.
            why = REFUSAL_REASONS.get(result.reason) or result.detail
            self._safe(self.api.send_message, chat_id, f"⚠️ تحویل نشد.\n{why}")
            return
        if result.method == "headless":
            why = FALLBACK_REASONS.get(result.reason, "نشد در ترمینال سشن تایپ کرد")
            self._safe(self.api.send_message, chat_id,
                       f"⚙️ {why}؛ به‌جایش headless اجرا شد "
                       f"({len(pending)} پیام). نتیجه را همین‌جا می‌فرستم.")
            self.spawn_headless(result, chat_id)
            return
        note_mismatch = (
            f"\n⚠️ صف مال «{project}» است ولی این سشن در «{session.project}» کار می‌کند؛ "
            "مسیر فایل‌ها مطلق است پس مشکلی نیست، فقط حواست باشد."
            if project and session.project and project != session.project else ""
        )
        self._safe(self.api.send_message, chat_id,
                   f"▶️ به سشن {session.name} تحویل شد — {result.detail} "
                   f"({len(pending)} پیام از صف {project}){note_mismatch}")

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
