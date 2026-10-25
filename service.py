#!/usr/bin/env python3
"""Long-running poller. Started by `systemd --user start telegram-inbox`."""

from __future__ import annotations

import argparse
import contextlib
import logging
import os
import signal
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import InboxBot  # noqa: E402
from control import Hub  # noqa: E402
from live import Monitor  # noqa: E402
from store import Store  # noqa: E402
from telegram_api import TelegramAPI  # noqa: E402
from webapp import Tunnel, WebApp  # noqa: E402

TOKEN_ENV = "TELEGRAM_INBOX_BOT_TOKEN"
LOG = logging.getLogger("telegram-inbox.service")

BOT_COMMANDS = [
    {"command": "panel", "description": "📱 Panel — مینی‌اپ سشن‌ها"},
    {"command": "sessions", "description": "همه‌ی سشن‌ها با وضعیت زنده"},
    {"command": "session", "description": "کارت سشن انتخاب‌شده"},
    {"command": "continue", "description": "صف را به سشن بده"},
    {"command": "queue", "description": "فهرست صف با دکمه‌ها"},
    {"command": "projects", "description": "انتخاب پروژه"},
    {"command": "new", "description": "سشن تازه در tmux"},
    {"command": "stop", "description": "توقف کار فعلی سشن"},
    {"command": "shot", "description": "اسکرین‌شات ترمینال"},
    {"command": "diff", "description": "فایل diff تغییرات"},
    {"command": "watch", "description": "داشبورد زنده روشن/خاموش"},
    {"command": "autopilot", "description": "خلبان خودکار صف"},
    {"command": "later", "description": "ارسال زمان‌دار"},
    {"command": "last", "description": "چند پیام آخر سشن"},
    {"command": "status", "description": "چند پیام در صف است"},
    {"command": "clear", "description": "خالی کردن صف"},
    {"command": "help", "description": "راهنما"},
]


def point_menu_button(api, store, url: str) -> None:
    """The ☰ button next to the text box opens the panel."""
    button = {"type": "web_app", "text": "Panel", "web_app": {"url": url}}
    api.set_chat_menu_button(menu_button=button)
    for chat_id in store.config.get("allowed_user_ids") or []:
        try:
            api.set_chat_menu_button(chat_id=chat_id, menu_button=button)
        except Exception as exc:
            LOG.info("menu button for %s: %s", chat_id, exc)
    store.set_state(webapp_url=url)


class AlreadyRunning(RuntimeError):
    pass


@contextlib.contextmanager
def pidfile(store: Store):
    """Guarantee a single poller: two getUpdates readers would fight (HTTP 409)."""
    running = store.daemon_pid()
    if running:
        raise AlreadyRunning(f"already polling as pid {running}")
    store.pid_path.write_text(f"{os.getpid()}\n", encoding="utf-8")
    try:
        yield store.pid_path
    finally:
        with contextlib.suppress(FileNotFoundError):
            store.pid_path.unlink()


def read_token(store: Store) -> str | None:
    token = os.environ.get(TOKEN_ENV)
    if token:
        return token.strip()
    env_file = store.root / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition("=")
            if key.strip() == TOKEN_ENV:
                return value.strip().strip('"').strip("'")
    return None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="telegram-inbox-service")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)

    store = Store()
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(store.root / "bot.log", encoding="utf-8"),
        ],
    )

    token = read_token(store)
    if not token:
        LOG.error("%s is not set — nothing to poll with", TOKEN_ENV)
        return 2

    api = TelegramAPI(token)
    try:
        with pidfile(store):
            identity = api.get_me()
            LOG.info("polling as @%s for users %s",
                     identity.get("username"), store.config.get("allowed_user_ids"))
            for call in (api.delete_webhook, lambda: api.set_my_commands(BOT_COMMANDS)):
                try:
                    call()
                except Exception as exc:
                    LOG.warning("startup call failed: %s", exc)

            hub = Hub(store)
            webapp = WebApp(store, hub, api=api, bot_token=token)
            monitor = Monitor(store, api, hub, webapp_url=webapp.public_url)
            webapp.monitor = monitor
            bot = InboxBot(store, api, hub=hub, webapp_url=webapp.public_url)
            bot.monitor = monitor
            hub.on_headless_result = None
            if (store.config.get("webapp") or {}).get("enabled", True):
                try:
                    webapp.start()
                    configured = webapp.configured_url()
                    if configured and webapp.domain_answers():
                        webapp.domain_ok = True
                        point_menu_button(api, store, configured)
                    else:
                        # The tunnel covers the gap until the domain is wired up.
                        webapp.tunnel = Tunnel(
                            webapp.port, on_url=lambda url: webapp.domain_ok
                            or point_menu_button(api, store, url))
                        webapp.tunnel.start()
                        if configured:
                            webapp.watch_domain(lambda url: point_menu_button(api, store, url))
                except OSError as exc:
                    LOG.error("mini app could not start: %s", exc)
            monitor.start()
            stopping = {"now": False}

            def stop(signum, _frame):
                LOG.info("signal %s — shutting down", signum)
                stopping["now"] = True
                raise KeyboardInterrupt

            signal.signal(signal.SIGTERM, stop)
            signal.signal(signal.SIGINT, stop)
            try:
                bot.run_forever()
            except KeyboardInterrupt:
                if not stopping["now"]:
                    LOG.info("interrupted")
    except AlreadyRunning as exc:
        LOG.error("%s", exc)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
