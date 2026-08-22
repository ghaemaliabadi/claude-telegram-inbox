#!/usr/bin/env python3
"""`inbox` — the command line Claude uses to work through Telegram messages.

    inbox list [--all] [--project X] [--json]   what is waiting
    inbox show <id>                             one message in full
    inbox done <id> --note "..."                archive it and reply
    inbox ask  <id> "question"                  ask something back
    inbox send <file...> [--caption "..."]      hand a file to the user
    inbox sessions [--json]                     Claude Code sessions on this box
    inbox tail <session> [-n 5]                 the tail of a conversation
    inbox deliver <session> "text"              type a prompt into a session
    inbox clear [--project X] --yes             archive the whole queue
    inbox fetch                                 one-shot poll (daemon down)
    inbox projects | status | link | doctor     housekeeping

`<id>` may be the Telegram message id, the file stem, or the file path.

Terminal output is English; everything the bot says in Telegram stays in the
language configured for the chat (Persian by default).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from bot import build_continue_prompt, describe, icon_for  # noqa: E402
from deliver import deliver as deliver_prompt  # noqa: E402
from sessions import SessionIndex  # noqa: E402
from store import HOLDING, Store  # noqa: E402
from telegram_api import TelegramAPI  # noqa: E402

TOKEN_ENV = "TELEGRAM_INBOX_BOT_TOKEN"
DONE_REACTION = "👍"


def _fail(message: str) -> int:
    print(f"✗ {message}", file=sys.stderr)
    return 1


def _build_api():
    """The token comes from the environment, or from the data directory's .env
    so a cron job or a bare shell can use the CLI too."""
    token = os.environ.get(TOKEN_ENV)
    if not token:
        env_file = Path(Store().root) / ".env"
        if env_file.exists():
            for line in env_file.read_text(encoding="utf-8").splitlines():
                key, _, value = line.partition("=")
                if key.strip() == TOKEN_ENV:
                    token = value.strip().strip('"').strip("'")
    return TelegramAPI(token) if token else None


def _resolve(store: Store, identifier: str, project: str | None):
    for message in store.list_pending(project):
        if identifier in (message.path.stem, message.path.name, str(message.path)):
            return message
    matches = [m for m in store.list_pending(project) if str(m.message_id) == identifier]
    if len(matches) > 1:
        raise LookupError(f"'{identifier}' matches {len(matches)} messages; use the file stem")
    return matches[0] if matches else None


def _scope(store: Store, args, cwd: Path) -> str | None:
    if getattr(args, "all", False):
        return None
    if getattr(args, "project", None):
        return args.project
    return store.resolve_project_for(cwd)


def _default_chat(store: Store):
    allowed = store.config.get("allowed_user_ids") or []
    return allowed[0] if allowed else None


def _as_dict(message) -> dict:
    return {
        "id": message.path.stem,
        "message_id": message.message_id,
        "chat_id": message.chat_id,
        "project": message.project,
        "date": message.date.strftime("%Y-%m-%d %H:%M UTC"),
        "text": message.text,
        "media": [str(p) for p in message.media_paths()],
        "path": str(message.path),
        "meta": {k: v for k, v in message.meta.items()
                 if k in ("media_errors", "forwarded_from", "in_reply_to", "kinds")},
    }


# ------------------------------------------------------------------ commands

def cmd_list(store, api, args, cwd) -> int:
    project = _scope(store, args, cwd)
    messages = store.list_pending(project)
    if args.json:
        print(json.dumps([_as_dict(m) for m in messages], ensure_ascii=False, indent=2))
        return 0
    print(f"{len(messages)} queued  ({project or 'all projects'})")
    for index, message in enumerate(messages, 1):
        clip = " ".join(message.text.split())[:70] or "(no text)"
        badge = f"  [{len(message.media)} file(s)]" if message.media else ""
        print(f"\n[{index}] #{message.message_id}  {message.project}  "
              f"{message.date:%Y-%m-%d %H:%M}{badge}\n    {clip}")
    return 0


def cmd_show(store, api, args, cwd) -> int:
    try:
        message = _resolve(store, args.id, None)
    except LookupError as exc:
        return _fail(str(exc))
    if not message:
        return _fail(f"no queued message with id '{args.id}'")
    print(f"# {message.project}  #{message.message_id}  {message.date:%Y-%m-%d %H:%M UTC}")
    print(f"file: {message.path}")
    for attachment in message.media_paths():
        print(f"media: {attachment}")
    for key in ("forwarded_from", "in_reply_to", "media_errors"):
        if message.meta.get(key):
            print(f"{key}: {message.meta[key]}")
    print()
    print(message.text or "(no text)")
    return 0


def cmd_done(store, api, args, cwd) -> int:
    try:
        message = _resolve(store, args.id, None)
    except LookupError as exc:
        return _fail(str(exc))
    if not message:
        return _fail(f"no queued message with id '{args.id}'")

    chat_id, message_id = message.chat_id, message.message_id
    archived = store.mark_done(message.path, note=args.note)

    if api and not args.quiet:
        kinds = message.meta.get("kinds") or {}
        attached = (
            f"\n{icon_for(kinds)} {describe(kinds, has_text=False)} ضمیمه بود" if kinds else ""
        )
        body = f"✅ انجام شد{attached}\n{args.note}".strip()
        try:
            api.send_message(chat_id, body, reply_to_message_id=message_id)
            api.set_message_reaction(chat_id, message_id, DONE_REACTION)
        except Exception as exc:
            print(f"! archived, but Telegram did not accept the reply: {exc}", file=sys.stderr)
    print(f"done: {archived.name}")
    return 0


def cmd_ask(store, api, args, cwd) -> int:
    try:
        message = _resolve(store, args.id, None)
    except LookupError as exc:
        return _fail(str(exc))
    if not message:
        return _fail(f"no queued message with id '{args.id}'")
    if not api:
        return _fail(f"no bot token ({TOKEN_ENV})")
    api.send_message(message.chat_id, f"❓ {args.question}",
                     reply_to_message_id=message.message_id)
    print("question sent")
    return 0


def cmd_send(store, api, args, cwd) -> int:
    """Hand files back through the same bot that receives the messages."""
    if not api:
        return _fail(f"no bot token ({TOKEN_ENV})")
    chat_id = args.chat or _default_chat(store)
    if not chat_id:
        return _fail("no chat to send to; set allowed_user_ids in config.json or pass --chat")

    paths = [Path(p) for p in args.files]
    missing = [p for p in paths if not p.is_file()]
    if missing:
        return _fail("file not found: " + ", ".join(str(p) for p in missing))

    upload = api.send_photo if args.photo else api.send_document
    for path in paths:
        try:
            upload(chat_id, path, caption=args.caption)
        except Exception as exc:
            return _fail(f"could not send {path.name}: {exc}")
        print(f"sent: {path.name}")
    return 0


def cmd_clear(store, api, args, cwd) -> int:
    project = _scope(store, args, cwd)
    if not project:
        return _fail("say which project with --project")
    pending = store.list_pending(project)
    if not pending:
        print(f"{project}: already empty")
        return 0
    if not args.yes:
        return _fail(f"{len(pending)} queued in {project}; pass --yes to archive them all")
    cleared = store.clear_pending(project)
    print(f"{project}: {len(cleared)} message(s) moved to done/")
    return 0


def cmd_sessions(store, api, args, cwd) -> int:
    found = args.sessions.recent(limit=args.limit)
    if args.json:
        print(json.dumps([{
            "id": s.session_id, "name": s.name, "cwd": str(s.cwd), "project": s.project,
            "live": s.live, "status": s.status, "tmux_pane": s.tmux_pane,
        } for s in found], ensure_ascii=False, indent=2))
        return 0
    if not found:
        print("no sessions found")
        return 0
    for session in found:
        mark = "running" if session.live else "closed "
        pane = f"  {session.tmux_pane}" if session.tmux_pane else ""
        print(f"{mark}  {session.short_id}  {session.name}  "
              f"{session.project or session.cwd or '(unknown dir)'}{pane}")
    return 0


def cmd_tail(store, api, args, cwd) -> int:
    session = args.sessions.find(args.session)
    if not session:
        return _fail(f"no session matching '{args.session}'")
    turns = args.sessions.tail(session, args.n)
    if not turns:
        print(f"{session.name}: nothing recorded yet")
        return 0
    print(f"# {session.name}  {session.project or session.cwd or '(unknown dir)'}")
    for turn in turns:
        stamp = turn.at.strftime("%H:%M") if turn.at else "     "
        who = "user     " if turn.role == "user" else "assistant"
        print(f"\n{who} {stamp}\n  " + " ".join(turn.text.split())[:600])
    return 0


def cmd_deliver(store, api, args, cwd) -> int:
    session = args.sessions.find(args.session)
    if not session:
        return _fail(f"no session matching '{args.session}'")
    result = args.deliver(session, args.text,
                          allow_headless=bool(store.config.get("headless", True)))
    if not result.ok:
        return _fail(result.detail)
    if result.method == "headless":
        print(f"headless: {' '.join(result.command[:6])} … (in {result.cwd})")
        return 0
    print(f"delivered to {session.name} — {result.detail}")
    return 0


def cmd_fetch(store, api, args, cwd) -> int:
    if not api:
        return _fail(f"no bot token ({TOKEN_ENV})")
    if store.daemon_pid() and not args.force:
        print("the poller is running and already collects messages (use --force to override)")
        return 0
    from bot import InboxBot

    handled = InboxBot(store, api).poll_once(timeout=args.timeout)
    print(f"{handled} update(s) processed")
    return 0


def cmd_projects(store, api, args, cwd) -> int:
    current = store.state.get("sticky_project")
    for name, location in sorted(store.projects().items()):
        marker = "*" if name == current else " "
        print(f"{marker} {name}  ->  {location}")
    return 0


def cmd_status(store, api, args, cwd) -> int:
    counts = store.counts()
    print(f"project: {store.state.get('sticky_project') or '-'}")
    print(f"poller:  {'running' if store.daemon_pid() else 'stopped'}")
    if not counts:
        print("queue:   empty")
        return 0
    for name, count in sorted(counts.items()):
        label = "unrouted" if name == HOLDING else name
        print(f"  {label}: {count}")
    return 0


def cmd_link(store, api, args, cwd) -> int:
    for name in sorted(store.projects()):
        link = store.ensure_project_link(name)
        if link:
            print(f"ok   {name}  ->  {link}")
        else:
            print(f"--   {name}: {store.link_hint(name)}")
    print(f"\nmessages live in {store.root / 'projects'}")
    return 0


def cmd_doctor(store, api, args, cwd) -> int:
    print(f"root:     {store.root}")
    print(f"projects: {len(store.projects())}")
    print(f"allowed:  {store.config.get('allowed_user_ids')}")
    print(f"poller:   {store.daemon_pid() or 'not running'}")
    hints = {n: h for n in sorted(store.projects()) if (h := store.link_hint(n))}
    if hints:
        print(f"links:    {len(hints)}/{len(store.projects())} without userMessages "
              f"— {next(iter(hints.values()))}")
    else:
        print("links:    every project has a userMessages folder")
    if not api:
        print(f"bot:      {TOKEN_ENV} is not set")
        return 1
    try:
        me = api.get_me()
        print(f"bot:      @{me['username']} ({me['id']})")
    except Exception as exc:
        print(f"bot:      {exc}")
        return 1
    return 0


COMMANDS = {
    "list": cmd_list, "show": cmd_show, "done": cmd_done, "ask": cmd_ask,
    "send": cmd_send, "fetch": cmd_fetch, "projects": cmd_projects,
    "sessions": cmd_sessions, "tail": cmd_tail, "deliver": cmd_deliver,
    "clear": cmd_clear,
    "status": cmd_status, "link": cmd_link, "doctor": cmd_doctor,
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="inbox", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    subparsers = parser.add_subparsers(dest="command", required=True)

    listing = subparsers.add_parser("list", help="show the queue")
    listing.add_argument("--json", action="store_true")
    listing.add_argument("--all", action="store_true", help="every project, not just this one")
    listing.add_argument("--project")

    show = subparsers.add_parser("show", help="print one message in full")
    show.add_argument("id")

    done = subparsers.add_parser("done", help="archive a message and reply to it")
    done.add_argument("id")
    done.add_argument("--note", default="", help="one line describing what was done")
    done.add_argument("--quiet", action="store_true", help="skip the Telegram reply")

    ask = subparsers.add_parser("ask", help="ask the sender a question about a message")
    ask.add_argument("id")
    ask.add_argument("question")

    send = subparsers.add_parser("send", help="send files to the user through the bot")
    send.add_argument("files", nargs="+")
    send.add_argument("--caption", default="")
    send.add_argument("--photo", action="store_true",
                      help="send as a compressed photo instead of a full-quality document")
    send.add_argument("--chat", type=int, help="override the destination chat id")

    clearing = subparsers.add_parser("clear", help="archive every queued message")
    clearing.add_argument("--project")
    clearing.add_argument("--yes", action="store_true", help="required; this is not undone for you")

    listing_sessions = subparsers.add_parser("sessions", help="Claude Code sessions on this box")
    listing_sessions.add_argument("--json", action="store_true")
    listing_sessions.add_argument("--limit", type=int, default=12)

    tail = subparsers.add_parser("tail", help="print the tail of a session")
    tail.add_argument("session", help="session id, id prefix, or name")
    tail.add_argument("-n", type=int, default=5)

    delivery = subparsers.add_parser("deliver", help="type a prompt into a session")
    delivery.add_argument("session")
    delivery.add_argument("text")

    fetch = subparsers.add_parser("fetch", help="poll once, for when the poller is stopped")
    fetch.add_argument("--timeout", type=int, default=0)
    fetch.add_argument("--force", action="store_true")

    for name, blurb in (
        ("projects", "list known projects"),
        ("status", "queue size, active project, poller state"),
        ("link", "create the userMessages links"),
        ("doctor", "diagnose token and service problems"),
    ):
        subparsers.add_parser(name, help=blurb)
    return parser


def main(argv=None, store=None, api=None, cwd=None, sessions=None, deliver=None) -> int:
    args = build_parser().parse_args(argv if argv is not None else sys.argv[1:])
    store = store or Store()
    api = api if api is not None else _build_api()
    cwd = Path(cwd or os.getcwd())
    args.sessions = sessions if sessions is not None else SessionIndex(store)
    args.deliver = deliver if deliver is not None else deliver_prompt
    return COMMANDS[args.command](store, api, args, cwd)


if __name__ == "__main__":
    sys.exit(main())
