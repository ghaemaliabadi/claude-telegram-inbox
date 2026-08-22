"""A very small Telegram Bot API client (standard library only)."""

from __future__ import annotations

import json
import logging
import mimetypes
import urllib.error
import urllib.request
import uuid
from pathlib import Path

LOG = logging.getLogger("telegram-inbox.api")
API_ROOT = "https://api.telegram.org"

# What the Bot API will hand back to us on download, and accept on upload.
DOWNLOAD_LIMIT = 20 * 1024 * 1024
UPLOAD_LIMIT = 50 * 1024 * 1024


class TelegramError(RuntimeError):
    def __init__(self, method: str, code: int | None, description: str):
        super().__init__(f"{method} failed ({code}): {description}")
        self.method = method
        self.code = code
        self.description = description


def encode_multipart(fields: dict, file_field: str, filename: str, blob: bytes):
    """Build a multipart/form-data body. Returns ``(body, content_type)``.

    Telegram needs multipart for uploads and the standard library has no
    encoder, so this writes the few parts we actually use by hand.
    """
    boundary = f"----ClaudeInbox{uuid.uuid4().hex}"
    marker = f"--{boundary}".encode()
    parts: list[bytes] = []

    for name, value in fields.items():
        if value is None:
            continue
        parts += [
            marker,
            f'Content-Disposition: form-data; name="{name}"'.encode(),
            b"",
            str(value).encode("utf-8"),
        ]

    mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    parts += [
        marker,
        f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"'.encode(),
        f"Content-Type: {mime}".encode(),
        b"",
        blob,
        f"--{boundary}--".encode(),
        b"",
    ]
    return b"\r\n".join(parts), f"multipart/form-data; boundary={boundary}"


class TelegramAPI:
    def __init__(self, token: str, root: str = API_ROOT):
        if not token:
            raise ValueError("A bot token is required")
        self.token = token
        self.root = root.rstrip("/")

    # ------------------------------------------------------------------ core
    def _url(self, method: str) -> str:
        return f"{self.root}/bot{self.token}/{method}"

    def _read(self, request: urllib.request.Request, method: str, timeout: int):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                parsed = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")
            try:
                description = json.loads(detail).get("description", detail)
            except json.JSONDecodeError:
                description = detail
            raise TelegramError(method, exc.code, description) from exc
        if not parsed.get("ok"):
            raise TelegramError(method, parsed.get("error_code"), parsed.get("description", ""))
        return parsed["result"]

    def _call(self, method: str, payload: dict | None = None, timeout: int = 30):
        request = urllib.request.Request(
            self._url(method),
            data=json.dumps(payload or {}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        return self._read(request, method, timeout)

    def _upload(self, method: str, fields: dict, file_field: str, path: Path, timeout: int):
        blob = path.read_bytes()
        if len(blob) > UPLOAD_LIMIT:
            raise TelegramError(method, None, f"{path.name} is larger than 50 MB")
        body, content_type = encode_multipart(fields, file_field, path.name, blob)
        request = urllib.request.Request(
            self._url(method), data=body, headers={"Content-Type": content_type}
        )
        return self._read(request, method, timeout)

    # -------------------------------------------------------------- inbound
    def get_updates(self, offset: int = 0, timeout: int = 45) -> list[dict]:
        return self._call(
            "getUpdates",
            {
                "offset": offset,
                "timeout": timeout,
                "allowed_updates": ["message", "edited_message", "callback_query"],
            },
            timeout=timeout + 20,
        )

    def get_me(self) -> dict:
        return self._call("getMe")

    def delete_webhook(self) -> dict:
        return self._call("deleteWebhook", {"drop_pending_updates": False})

    # ------------------------------------------------------------- outbound
    def send_message(self, chat_id, text, reply_to_message_id=None, reply_markup=None):
        payload = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
        if reply_to_message_id:
            payload["reply_to_message_id"] = reply_to_message_id
            payload["allow_sending_without_reply"] = True
        if reply_markup:
            payload["reply_markup"] = reply_markup
        return self._call("sendMessage", payload)

    def edit_message_text(self, chat_id, message_id, text, reply_markup=None):
        payload = {"chat_id": chat_id, "message_id": message_id, "text": text}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        return self._call("editMessageText", payload)

    def answer_callback_query(self, callback_query_id, text=""):
        return self._call(
            "answerCallbackQuery", {"callback_query_id": callback_query_id, "text": text}
        )

    def set_message_reaction(self, chat_id, message_id, emoji):
        return self._call(
            "setMessageReaction",
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "reaction": [{"type": "emoji", "emoji": emoji}],
            },
        )

    def set_my_commands(self, commands: list[dict]):
        return self._call("setMyCommands", {"commands": commands})

    # ------------------------------------------------------- sending files
    def send_document(self, chat_id, path, caption: str = "", timeout: int = 180):
        """Upload a file as-is. Telegram never re-encodes a document, so
        screenshots and charts stay readable at full resolution."""
        return self._upload(
            "sendDocument",
            {"chat_id": chat_id, "caption": caption or None},
            "document",
            Path(path),
            timeout,
        )

    def send_photo(self, chat_id, path, caption: str = "", timeout: int = 180):
        """Upload as a photo. Telegram compresses and downscales these."""
        return self._upload(
            "sendPhoto",
            {"chat_id": chat_id, "caption": caption or None},
            "photo",
            Path(path),
            timeout,
        )

    # ----------------------------------------------------------------- files
    def get_file(self, file_id: str) -> dict:
        return self._call("getFile", {"file_id": file_id})

    def download(self, file_path: str, timeout: int = 120) -> bytes:
        url = f"{self.root}/file/bot{self.token}/{file_path}"
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return response.read(DOWNLOAD_LIMIT + 1)
