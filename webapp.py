"""The mini app: a small JSON API plus the static single-page app.

Served from inside the poller process (``webapp.host``/``webapp.port`` in
config.json, 127.0.0.1:8790 by default) and reached from Telegram over HTTPS,
which is the only way Telegram opens mini apps. With ``webapp.public_url`` set,
a reverse proxy is expected to give the port that domain; until the domain
answers with this process's own /healthz, a Cloudflare quick tunnel stands in
and the bot's menu button follows whichever URL works.

Authentication is Telegram's own: the app sends the ``initData`` Telegram
signed for it, we check the HMAC with the bot token and the user against the
allowlist, and hand back a short-lived bearer token for the rest of the
session. Nothing is reachable without it.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import mimetypes
import re
import secrets
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlparse

LOG = logging.getLogger("telegram-inbox.webapp")
STATIC = Path(__file__).resolve().parent / "webapp"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8790
TOKEN_TTL = 12 * 3600
INIT_DATA_MAX_AGE = 86400
LOGIN_FAILURES_PER_MINUTE = 10
# Only Telegram may frame the panel (web clients); the mobile and desktop apps
# open it in their own webview. Everything the page loads is served from here.
CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data: blob:; font-src 'self'; connect-src 'self'; "
       "object-src 'none'; base-uri 'none'; form-action 'none'; "
       "frame-ancestors https://web.telegram.org https://*.telegram.org")
CLOUDFLARED = Path.home() / ".claude" / "telegram-inbox" / "bin" / "cloudflared"


def check_init_data(init_data: str, bot_token: str, now: float | None = None,
                    max_age: int = INIT_DATA_MAX_AGE) -> dict | None:
    """The user Telegram vouches for, or None if the signature does not hold."""
    if not init_data or not bot_token:
        return None
    fields = dict(parse_qsl(init_data, keep_blank_values=True))
    received = fields.pop("hash", "")
    if not received:
        return None
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received):
        return None
    try:
        auth_date = int(fields.get("auth_date") or 0)
    except ValueError:
        return None
    if (now or time.time()) - auth_date > max_age:
        return None
    try:
        return json.loads(fields.get("user") or "{}")
    except ValueError:
        return None


def sign_init_data(user: dict, bot_token: str, auth_date: int | None = None) -> str:
    """Build initData the way Telegram does — for tests and local previews."""
    from urllib.parse import urlencode

    fields = {"auth_date": str(auth_date or int(time.time())),
              "query_id": "AAEtest", "user": json.dumps(user, separators=(",", ":"))}
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class WebApp:
    def __init__(self, store, hub, api=None, bot_token: str = "", monitor=None,
                 port: int | None = None):
        self.store = store
        self.hub = hub
        self.api = api
        self.bot_token = bot_token
        self.monitor = monitor
        settings = store.config.get("webapp") or {}
        self.host = str(settings.get("host") or DEFAULT_HOST)
        self.port = int(port or settings.get("port") or DEFAULT_PORT)
        self.tokens: dict[str, tuple[int, float]] = {}
        self.instance = secrets.token_hex(8)
        self.domain_ok = False
        self._failures: list[float] = []
        self.server: ThreadingHTTPServer | None = None
        self.tunnel: Tunnel | None = None

    # ------------------------------------------------------------- serving
    def start(self) -> None:
        app = self

        class Handler(RequestHandler):
            webapp = app

        self.server = ThreadingHTTPServer((self.host, self.port), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, name="webapp", daemon=True).start()
        LOG.info("mini app listening on %s:%s", self.host, self.port)

    def configured_url(self) -> str | None:
        configured = (self.store.config.get("webapp") or {}).get("public_url")
        return configured.rstrip("/") if configured else None

    def public_url(self) -> str | None:
        configured = self.configured_url()
        if configured and (self.domain_ok or not self.tunnel):
            return configured
        return (self.tunnel.url if self.tunnel else None) or configured

    def domain_answers(self, timeout: float = 8) -> bool:
        """True when the configured domain reaches *this* process."""
        url = self.configured_url()
        if not url:
            return False
        try:
            from urllib.request import Request, urlopen
            request = Request(f"{url}/healthz", headers={"User-Agent": "telegram-inbox"})
            with urlopen(request, timeout=timeout) as response:
                return json.loads(response.read().decode()).get("instance") == self.instance
        except Exception:
            return False

    def watch_domain(self, on_ready, interval: float = 60) -> None:
        """Poll the domain until it answers, then hand over to it for good."""
        def run():
            while not self.domain_answers():
                time.sleep(interval)
            self.domain_ok = True
            LOG.info("mini app domain %s is live", self.configured_url())
            try:
                on_ready(self.configured_url())
            except Exception:
                LOG.exception("switching to the domain failed")
            if self.tunnel:
                self.tunnel.stop()
        threading.Thread(target=run, name="domain-watch", daemon=True).start()

    # ---------------------------------------------------------------- auth
    def allowed(self, user_id) -> bool:
        return user_id in (self.store.config.get("allowed_user_ids") or [])

    def login(self, init_data: str) -> dict:
        now = time.time()
        self._failures = [t for t in self._failures if now - t < 60]
        if len(self._failures) >= LOGIN_FAILURES_PER_MINUTE:
            raise ApiError(429, "too many attempts")
        user = check_init_data(init_data, self.bot_token)
        if not user or not self.allowed(user.get("id")):
            self._failures.append(now)
            LOG.warning("mini app login refused (user %s)", (user or {}).get("id"))
            raise ApiError(403, "not allowed")
        token = secrets.token_urlsafe(24)
        now = time.time()
        self.tokens = {k: v for k, v in self.tokens.items() if v[1] > now}
        self.tokens[token] = (user["id"], now + TOKEN_TTL)
        return {"token": token, "user": {"id": user["id"], "name": user.get("first_name", ""),
                                         "photo": user.get("photo_url")}}

    def authorised(self, token: str | None) -> bool:
        entry = self.tokens.get(token or "")
        return bool(entry and entry[1] > time.time() and self.allowed(entry[0]))

    # ------------------------------------------------------------- helpers
    def _session(self, body: dict):
        session = self.hub.find(str(body.get("id") or ""))
        if not session:
            raise ApiError(404, "session not found")
        return session

    def _item(self, body: dict):
        message = self.hub.find_item(int(body.get("item") or 0))
        if not message:
            raise ApiError(404, "not in the queue any more")
        return message

    @staticmethod
    def _delivery(result) -> dict:
        return {"ok": result.ok, "method": result.method, "detail": result.detail,
                "reason": result.reason}

    def chat_id(self):
        ids = self.store.config.get("allowed_user_ids") or []
        return ids[0] if ids else None

    def _notify_headless(self, session):
        def callback(output):
            if self.api and self.chat_id():
                body = (output or "").strip() or "(بدون خروجی)"
                try:
                    self.api.send_message(self.chat_id(), f"⚙️ نتیجه‌ی {session.name}:\n{body[:3900]}")
                except Exception:
                    pass
        return callback

    # ----------------------------------------------------------------- GET
    def get(self, path: str, query: dict) -> dict:
        hub = self.hub
        if path == "/api/overview":
            hub.invalidate()
            sessions = [hub.describe(s) for s in hub.recent(limit=30)]
            state = self.store.state
            live = {"dashboards": True, "notify_done": True, "stream": True, "questions": True,
                    "watch_all": False}
            live.update(self.store.config.get("live") or {})
            return {
                "sessions": sessions,
                "projects": hub.projects(),
                "sticky": state.get("sticky_project") if (state.get("sticky_until") or 0) >
                time.time() else None,
                "selected": state.get("selected_session"),
                "scheduled": state.get("scheduled") or [],
                "live": live,
                "now": time.time(),
            }
        if path == "/api/session":
            session = self._session(query)
            data = hub.describe(session, detail=True)
            data["queue_items"] = [hub.item_dict(m) for m in hub.queue(session.project)] \
                if session.project else []
            return data
        if path == "/api/terminal":
            session = self._session(query)
            return {"text": hub.terminal(session, ansi=True), "at": time.time()}
        if path == "/api/diff":
            session = self._session(query)
            from activity import git_diff, git_summary
            return {"text": git_diff(session.cwd) if session.cwd else "",
                    "git": git_summary(session.cwd) if session.cwd else {}}
        if path == "/api/queue":
            project = query.get("project") or None
            items = hub.queue(project)
            return {"items": [hub.item_dict(m) for m in items]}
        raise ApiError(404, "no such endpoint")

    # ---------------------------------------------------------------- POST
    def post(self, path: str, body: dict) -> dict:
        hub = self.hub
        if path == "/api/send":
            session = self._session(body)
            text = str(body.get("text") or "").strip()
            if not text:
                raise ApiError(400, "empty")
            result = hub.deliver(session, text, meta={"kind": "miniapp"},
                                 on_result=self._notify_headless(session))
            return self._delivery(result)
        if path == "/api/continue":
            session = self._session(body)
            project = body.get("project") or session.project
            result, handed = hub.continue_queue(session, project, str(body.get("note") or ""),
                                                resend=bool(body.get("resend")),
                                                on_result=self._notify_headless(session))
            if result is None:
                return {"ok": False, "reason": "empty", "detail": "nothing new in the queue"}
            data = self._delivery(result)
            data["items"] = len(handed)
            return data
        if path == "/api/action":
            return self._action(self._session(body), str(body.get("action") or ""),
                                body.get("value"))
        if path == "/api/new":
            ok, detail = hub.new_session(str(body.get("project") or ""),
                                         str(body.get("name") or ""),
                                         str(body.get("prompt") or ""))
            return {"ok": ok, "detail": detail}
        if path == "/api/queue/add":
            project = str(body.get("project") or "")
            if project not in self.store.projects():
                raise ApiError(400, "unknown project")
            text = str(body.get("text") or "").strip()
            if not text:
                raise ApiError(400, "empty")
            message = hub.add_text(project, text, self.chat_id() or 0)
            return {"ok": True, "item": hub.item_dict(message)}
        if path == "/api/queue/item":
            return self._item_action(self._item(body), str(body.get("action") or ""), body)
        if path == "/api/schedule":
            at = float(body.get("at") or 0)
            text = str(body.get("text") or "").strip()
            if at <= time.time() or not text:
                raise ApiError(400, "time must be in the future and text non-empty")
            entry = hub.schedule(at, text, body.get("id") or None, body.get("project") or None)
            return {"ok": True, "entry": entry}
        if path == "/api/unschedule":
            hub.unschedule(str(body.get("entry") or ""))
            return {"ok": True}
        if path == "/api/settings":
            live = dict(self.store.config.get("live") or {})
            for key in ("dashboards", "notify_done", "stream", "questions", "watch_all"):
                if key in (body.get("live") or {}):
                    live[key] = bool(body["live"][key])
            self.store.set_config(live=live)
            return {"ok": True, "live": live}
        if path == "/api/sticky":
            project = body.get("project")
            if project and project in self.store.projects():
                window = float(self.store.config.get("sticky_seconds") or 600)
                self.store.flush_holding(project)
                self.store.set_state(sticky_project=project, sticky_until=time.time() + window,
                                     prompt_message_id=None)
            return {"ok": True}
        raise ApiError(404, "no such endpoint")

    def _action(self, session, action: str, value) -> dict:
        hub = self.hub
        if action == "stop":
            return {"ok": hub.interrupt(session)}
        if action == "keys":
            keys = value if isinstance(value, list) else [value]
            return {"ok": hub.press(session, [str(k) for k in keys])}
        if action == "compact":
            # the panel confirms first; a bare call is refused so nothing compacts by accident
            if value != "confirmed":
                raise ApiError(400, "compact needs confirmation")
            return self._delivery(hub.slash(session, "/compact"))
        if action == "clear":
            return self._delivery(hub.slash(session, "/clear"))
        if action == "model":
            return self._delivery(hub.set_model(session, str(value or "")))
        if action == "effort":
            return self._delivery(hub.set_effort(session, str(value or "")))
        if action == "rename":
            return self._delivery(hub.rename(session, str(value or "")))
        if action == "close":
            return {"ok": hub.close(session)}
        if action == "resume":
            ok, detail = hub.resume_live(session)
            return {"ok": ok, "detail": detail}
        if action == "channel":
            ok, detail = hub.restart_with_channel(session)
            return {"ok": ok, "detail": detail}
        if action == "watch":
            hub.watch(session.session_id, bool(value))
            return {"ok": True}
        if action == "pilot":
            if not session.project:
                raise ApiError(400, "no project")
            hub.set_autopilot(session.project, session.session_id if value else None)
            if value:
                hub.watch(session.session_id, True)
            return {"ok": True}
        if action == "select":
            self.store.set_state(selected_session=session.session_id)
            return {"ok": True}
        if action == "commit":
            result = hub.deliver(
                session,
                "تغییرات فعلی را طبق قوانین همین پروژه کامیت و پوش کن (پیام کامیت انگلیسی). "
                "اگر چیزی نباید کامیت شود یا تستی شکسته است، اول بگو.",
                meta={"kind": "commit"}, on_result=self._notify_headless(session))
            return self._delivery(result)
        if action in ("shot", "difffile"):
            if not self.api or not self.chat_id():
                raise ApiError(400, "no chat")
            path = hub.screenshot(session) if action == "shot" else hub.diff_file(session)
            if not path:
                return {"ok": False, "detail": "nothing to send"}
            self.api.send_document(self.chat_id(), path, caption=f"{session.name}")
            return {"ok": True}
        raise ApiError(400, f"unknown action {action}")

    def _item_action(self, message, action: str, body: dict) -> dict:
        hub = self.hub
        if action == "send":
            session = hub.find(str(body.get("id") or "")) or hub.session_for_project(message.project)
            if not session:
                raise ApiError(409, "no open session for this project")
            return self._delivery(hub.send_item(message, session,
                                                on_result=self._notify_headless(session)))
        if action == "delete":
            hub.drop(message)
            return {"ok": True}
        if action in ("up", "down"):
            hub.bump(message, action == "up")
            return {"ok": True}
        if action == "move":
            project = str(body.get("project") or "")
            if project not in self.store.projects():
                raise ApiError(400, "unknown project")
            hub.move(message, project)
            return {"ok": True}
        raise ApiError(400, f"unknown action {action}")

    def media(self, query: dict) -> Path:
        message = self.hub.find_item(int(query.get("m") or 0))
        if not message:
            raise ApiError(404, "gone")
        name = Path(str(query.get("f") or "")).name
        if name not in message.media:
            raise ApiError(404, "no such file")
        path = message.media_dir / name
        root = self.store.root.resolve()
        if root not in path.resolve().parents or not path.is_file():
            raise ApiError(404, "no such file")
        return path


class RequestHandler(BaseHTTPRequestHandler):
    webapp: WebApp = None  # set on the subclass
    server_version = "inbox"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # keep the journal quiet
        LOG.debug("%s " + fmt, self.address_string(), *args)

    def _send(self, status: int, body: bytes, content_type: str, extra: dict | None = None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CSP)
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, data) -> None:
        self._send(status, json.dumps(data, ensure_ascii=False, default=str).encode("utf-8"),
                   "application/json; charset=utf-8", {"Cache-Control": "no-store"})

    def _token(self, query: dict) -> str | None:
        header = self.headers.get("Authorization") or ""
        if header.startswith("Bearer "):
            return header[7:].strip()
        return query.get("t")

    def _static(self, path: str) -> None:
        if path in ("", "/"):
            path = "/index.html"
        target = (STATIC / path.lstrip("/")).resolve()
        if STATIC.resolve() not in target.parents or not target.is_file():
            target = STATIC / "index.html"  # the app routes with #, but be forgiving
        content_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        if content_type.startswith("text/") or content_type in ("application/javascript",):
            content_type += "; charset=utf-8"
        cache = "no-cache" if target.name == "index.html" else "public, max-age=31536000, immutable"
        if target.suffix in (".js", ".css") and "?v=" not in (self.path or ""):
            cache = "no-cache"
        self._send(200, target.read_bytes(), content_type, {"Cache-Control": cache})

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        url = urlparse(self.path)
        query = dict(parse_qsl(url.query))
        app = self.webapp
        try:
            if url.path == "/healthz":
                return self._json(200, {"ok": True, "instance": app.instance})
            if url.path == "/media":
                if not app.authorised(self._token(query)):
                    raise ApiError(401, "login first")
                path = app.media(query)
                kind = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
                return self._send(200, path.read_bytes(), kind, {"Cache-Control": "private, max-age=3600"})
            if url.path.startswith("/api/"):
                if not app.authorised(self._token(query)):
                    raise ApiError(401, "login first")
                return self._json(200, app.get(url.path, query))
            return self._static(url.path)
        except ApiError as exc:
            return self._json(exc.status, {"error": exc.message})
        except Exception:
            LOG.exception("GET %s failed", url.path)
            return self._json(500, {"error": "internal error"})

    def do_POST(self):
        url = urlparse(self.path)
        app = self.webapp
        try:
            length = min(int(self.headers.get("Content-Length") or 0), 1_000_000)
            raw = self.rfile.read(length) if length else b"{}"
            body = json.loads(raw.decode("utf-8") or "{}")
            if not isinstance(body, dict):
                raise ApiError(400, "bad body")
            if url.path == "/api/login":
                return self._json(200, app.login(str(body.get("init_data") or "")))
            if not app.authorised(self._token({})):
                raise ApiError(401, "login first")
            return self._json(200, app.post(url.path, body))
        except ApiError as exc:
            return self._json(exc.status, {"error": exc.message})
        except ValueError:
            return self._json(400, {"error": "bad json"})
        except Exception:
            LOG.exception("POST %s failed", url.path)
            return self._json(500, {"error": "internal error"})


class Tunnel:
    """A Cloudflare quick tunnel to the local port, restarted if it dies.

    Quick tunnels need no account but get a new random hostname each start;
    `on_url` is called every time it changes so the menu button can follow.
    """

    URL = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")

    def __init__(self, port: int, on_url=None, binary: Path = CLOUDFLARED):
        self.port = port
        self.on_url = on_url
        self.binary = binary
        self.url: str | None = None
        self.process: subprocess.Popen | None = None
        self._stop = threading.Event()

    def start(self) -> None:
        if not self.binary.exists():
            LOG.warning("cloudflared not found at %s; the mini app has no public URL", self.binary)
            return
        threading.Thread(target=self._run, name="tunnel", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        if self.process and self.process.poll() is None:
            self.process.terminate()

    def _run(self) -> None:
        backoff = 5
        while not self._stop.is_set():
            started = time.time()
            try:
                self.process = subprocess.Popen(
                    [str(self.binary), "tunnel", "--no-autoupdate", "--url",
                     f"http://127.0.0.1:{self.port}"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            except OSError as exc:
                LOG.error("cannot start cloudflared: %s", exc)
                return
            for line in self.process.stderr:
                match = self.URL.search(line)
                if match and match.group(0) != self.url:
                    self.url = match.group(0)
                    LOG.info("mini app is public at %s", self.url)
                    if self.on_url:
                        try:
                            self.on_url(self.url)
                        except Exception:
                            LOG.exception("on_url failed")
            self.process.wait()
            if self._stop.is_set():
                return
            LOG.warning("cloudflared exited (%s); restarting", self.process.returncode)
            backoff = 5 if time.time() - started > 300 else min(backoff * 2, 300)
            self._stop.wait(backoff)
