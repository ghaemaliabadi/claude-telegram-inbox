# Product: Claude Telegram Inbox

<!-- Assumptions inferred from the owner's brief (no interview was run); revise freely. -->

**What it is.** A personal remote control for the Claude Code sessions running on one server:
a Telegram bot that queues tasks, and a Telegram Mini App that shows every session live and
drives it.

**Who.** One person — the owner — who runs a dozen long-lived Claude Code sessions in tmux, one
per project, and is usually away from the terminal: on a phone, often at night, between other
things. Fluent Persian speaker; the UI speaks Persian (RTL), code and terminals stay LTR.

**Jobs.**
1. Glance: which sessions are working, which are waiting on me, which are done.
2. Follow one session live: what it is doing right now, its todo list, what it said.
3. Steer: send a message, hand it the queue, stop it, switch model, compact, commit.
4. Manage the queue: send now, reorder, move between projects, delete, schedule.
5. Start or reopen sessions without opening a terminal.

**Surface mode.** Operate. Scanability, density and native Telegram feel beat expression; the
brand lives in precise details (status language, motion of a working session, typography).

**Constraints.** Runs inside Telegram's webview on phones (iOS + Android): theme follows
Telegram, safe areas, keyboard resizing, no hover. Must never feel broken on mobile. Persian
digits in prose, Latin in code. The owner always runs in bypass-permissions mode, so there are
no permission prompts to relay.

**Anti-goals.** A marketing look; dashboards made of identical cards; emoji as icons; anything
that types into a terminal behind the owner's back.
