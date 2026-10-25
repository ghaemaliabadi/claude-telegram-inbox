"""A stand-in for the Telegram Bot API, so tests never touch the network."""
from __future__ import annotations


class FakeClock:
    def __init__(self, start: float = 1_000_000.0):
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class FakeTelegram:
    def __init__(self):
        self.updates: list[dict] = []
        self.sent: list[dict] = []
        self.edited: list[dict] = []
        self.answers: list[dict] = []
        self.reactions: list[dict] = []
        self.uploads: list[dict] = []
        self.files: dict[str, bytes] = {}
        self.get_updates_calls: list[int] = []
        self._outgoing_id = 5000

    # --- inbound -----------------------------------------------------------
    def push(self, update: dict) -> dict:
        self.updates.append(update)
        return update

    def get_updates(self, offset: int = 0, timeout: int = 0) -> list[dict]:
        self.get_updates_calls.append(offset)
        return [u for u in self.updates if u["update_id"] >= offset]

    # --- outbound ----------------------------------------------------------
    def send_message(self, chat_id, text, reply_to_message_id=None, reply_markup=None,
                     **extra):
        self._outgoing_id += 1
        record = {
            "message_id": self._outgoing_id,
            "chat_id": chat_id,
            "text": text,
            "reply_to_message_id": reply_to_message_id,
            "reply_markup": reply_markup,
            **extra,
        }
        self.sent.append(record)
        return record

    def edit_message_text(self, chat_id, message_id, text, reply_markup=None, **extra):
        self.edited.append(
            {"chat_id": chat_id, "message_id": message_id, "text": text,
             "reply_markup": reply_markup, **extra}
        )
        return {"message_id": message_id}

    def edit_message_reply_markup(self, chat_id, message_id, reply_markup=None):
        self.edited.append({"chat_id": chat_id, "message_id": message_id,
                            "reply_markup": reply_markup})
        return {"message_id": message_id}

    def answer_callback_query(self, callback_query_id, text="", show_alert=False):
        self.answers.append({"id": callback_query_id, "text": text, "alert": show_alert})

    def send_message_draft(self, chat_id, draft_id, text, **extra):
        self.drafts = getattr(self, "drafts", [])
        self.drafts.append({"chat_id": chat_id, "draft_id": draft_id, "text": text})
        return True

    def pin_chat_message(self, chat_id, message_id):
        return True

    def create_forum_topic(self, chat_id, name, icon_color=None):
        self._outgoing_id += 1
        return {"message_thread_id": self._outgoing_id, "name": name}

    def set_message_reaction(self, chat_id, message_id, emoji):
        self.reactions.append({"chat_id": chat_id, "message_id": message_id, "emoji": emoji})

    def send_document(self, chat_id, path, caption="", **extra):
        record = {"chat_id": chat_id, "path": str(path), "caption": caption, "kind": "document"}
        self.uploads.append(record)
        return record

    def send_photo(self, chat_id, path, caption=""):
        record = {"chat_id": chat_id, "path": str(path), "caption": caption, "kind": "photo"}
        self.uploads.append(record)
        return record

    def get_me(self):
        return {"id": 123456789, "username": "example_inbox_bot"}

    def get_file(self, file_id):
        return {"file_path": f"remote/{file_id}"}

    def download(self, file_path):
        return self.files[file_path]

    # --- helpers for building updates --------------------------------------
    def register_file(self, file_id: str, blob: bytes) -> str:
        self.files[f"remote/{file_id}"] = blob
        return file_id


# dummy ids — the real allowlist lives in config.json, never in the repo
ALLOWED = 1000001
CHAT = 1000001


def text_update(update_id, text, message_id=None, sender=ALLOWED, date=1_700_000_000):
    return {
        "update_id": update_id,
        "message": {
            "message_id": message_id if message_id is not None else update_id,
            "from": {"id": sender},
            "chat": {"id": CHAT},
            "date": date,
            "text": text,
        },
    }


def photo_update(
    update_id, file_id, caption="", message_id=None, media_group_id=None,
    sender=ALLOWED, date=1_700_000_000,
):
    message = {
        "message_id": message_id if message_id is not None else update_id,
        "from": {"id": sender},
        "chat": {"id": CHAT},
        "date": date,
        "photo": [
            {"file_id": f"{file_id}_small", "file_size": 100},
            {"file_id": file_id, "file_size": 9000},
        ],
    }
    if caption:
        message["caption"] = caption
    if media_group_id:
        message["media_group_id"] = media_group_id
    return {"update_id": update_id, "message": message}


def document_update(update_id, file_id, file_name, caption="", sender=ALLOWED,
                    date=1_700_000_000):
    message = {
        "message_id": update_id,
        "from": {"id": sender},
        "chat": {"id": CHAT},
        "date": date,
        "document": {"file_id": file_id, "file_name": file_name, "file_size": 500},
    }
    if caption:
        message["caption"] = caption
    return {"update_id": update_id, "message": message}


def callback_update(update_id, data, prompt_message_id, sender=ALLOWED):
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"cb{update_id}",
            "from": {"id": sender},
            "data": data,
            "message": {"message_id": prompt_message_id, "chat": {"id": CHAT}},
        },
    }


class FakeSessions:
    """Stands in for SessionIndex."""

    def __init__(self, sessions=(), turns=()):
        self.sessions = list(sessions)
        self.turns = list(turns)

    def live(self):
        return [s for s in self.sessions if s.live]

    def recent(self, limit=10):
        return self.sessions[:limit]

    def find(self, reference):
        for s in self.sessions:
            if reference and (s.session_id == reference or s.name == reference
                              or s.session_id.startswith(reference)):
                return s
        return None

    def latest(self, project=None):
        if project:
            for s in self.sessions:
                if s.project == project and s.live:
                    return s
        live = self.live()
        return live[0] if live else (self.sessions[0] if self.sessions else None)

    def tail(self, session, count=5):
        return self.turns[-count:]


class FakeDeliver:
    """Records deliver() calls and returns a scripted result."""

    def __init__(self, result=None):
        from deliver import Delivery
        self.result = result or Delivery(True, "tmux", "typed into pane %7")
        self.calls = []

    def __call__(self, session, text, **kwargs):
        self.calls.append({"session": session, "text": text, **kwargs})
        return self.result
