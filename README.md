# Claude Telegram Inbox

You're on your phone. You spot five things wrong with the site you're building.
You don't want a whole Hermes-style always-on agent picking them up and running
off on its own — you just want somewhere to *put* them, so that later, at your
desk, you can say **"do it"** and Claude actually does all five.

That's this. A Telegram bot that is a queue, not an agent.

Text it. Screenshot it. Forward it. It sits there. Then you open Claude Code and
type `/inbox`, and Claude reads every message oldest-first, does the work, and
replies ✅ under each one in Telegram with what it actually did.

<p align="center">
  <img src="docs/telegram-help.jpg" width="330" alt="The bot's command list">
  &nbsp;&nbsp;
  <img src="docs/telegram-done-replies.jpg" width="330" alt="Claude replying under each message with what it did">
</p>

And when you don't want to wait until you're back at the desk, `/continue`
hands the queue straight to a Claude session that's already open — more on that
below.

Run it on your server or your own machine. Nothing leaves your box except the
Telegram API calls.

## How it works

A small `systemd` service long-polls `getUpdates` and writes each message to
disk as one Markdown file, with any photos in a folder next to it:

```
~/.claude/telegram-inbox/projects/MySite/pending/2026-08-22T14-23-22Z--42.md
~/.claude/telegram-inbox/projects/MySite/pending/2026-08-22T14-23-22Z--42/photo-1.jpg
```

**Which project?** The first time you message it after a quiet spell, the bot
asks with one button per project — it finds them by listing your workspace
directories. Tap one, and for the next 10 minutes everything you send goes there
without asking. Every new message rolls that window forward, so a burst of
twenty messages costs you exactly one tap.

**Then, in Claude Code**, the shipped skill fires on `/inbox` (or on you just
saying "go handle my telegram messages") and drives a small CLI:

```
inbox list --json              # the queue for this project, oldest first
inbox show 42                  # one message, with absolute paths to its photos
inbox done 42 --note "..."     # reply ✅ under it in Telegram, move it to done/
inbox ask  42 "which page?"    # ask you something, leave it pending
inbox send chart.png           # hand a file back to you, full quality
```

Claude reads the screenshots too — that's usually where the real request is.

**Nothing gets lost.** An update id is only confirmed to Telegram *after* the
message is safely on disk, so a crash mid-download costs a redelivery, never a
message. Photo albums are held until every part arrives and stored as one
message. Files are written to a temp name and renamed into place, so Claude
never reads a half-written message. Only one poller may run at a time — two
`getUpdates` readers would fight over the offset.

**Only you can talk to it.** Every update from a user id that isn't on the
allowlist is dropped without a reply.

## Driving a session from your phone

The bot can also see the Claude Code sessions running on the machine, because
Claude Code publishes one descriptor per session under `~/.claude/sessions/` and
keeps every conversation as JSONL under `~/.claude/projects/`. This project only
ever **reads** those.

```
/queue             list what is waiting — replies, so each is tappable
/clear             archive the lot, after confirming
/sessions          pick one — ● running, ○ closed
/session           which one is currently selected
/last 5            the last five messages of that conversation
/continue [note]   "I sent you files, they're at …, carry on"
/continue! [note]  same, ignoring the "is the box free?" check
```

Picking a session also picks its project, since a session knows its own working
directory. If you never pick one, `/continue` uses the newest running session
for the project you're currently sending to.

`/continue` collects everything still queued for the project **you are sending
to** — not necessarily the one the session runs in; it says so when they differ —
and hands the
session a prompt with each message and the absolute path of every attachment,
ending with an instruction to `inbox done` each one. The queue is left alone —
Claude closes the messages out itself, so you still get the ✅ per message.

How it arrives — the first route that applies wins:

- **the session has the inbox channel** (started with `claude-inbox`, see below) →
  the prompt is pushed in as a channel event by `channel_server.py`, a tiny MCP
  server. Nothing is typed: whatever draft you left in the input box stays
  exactly where it was, and it works mid-task and with a dialog open.
- **the session is open in tmux** → the text is typed into its pane with
  `send-keys`. If you left a draft in the box it is first parked with Claude
  Code's own prompt stash (Ctrl+S) and comes back by itself after the send, so
  only the queue is ever submitted.
- **anything else** — closed, or running outside tmux where there's no terminal
  to type into → `claude -p --resume <id> --fork-session` continues it in the
  background and the answer comes back to Telegram. `--fork-session` is
  deliberate: a fresh session id can never race a live one over the same
  transcript.

Every item handed over is stamped `delivered_at`, so a second `/continue` only
sends what is new; `/continue!` sends the whole queue again.

### The inbox channel: `claude-inbox`

```bash
claude-inbox                   # instead of `claude`
claude-inbox --resume <id>     # any claude flag works
```

It is `claude --dangerously-load-development-channels server:inbox` with the
channel server attached through `--mcp-config` — nothing is added to sessions
started the normal way. Claude Code asks once whether you mean to load a
development channel; inside tmux the launcher answers that one prompt and
nothing else. A session already running without it can be switched over from
the bot or the panel ("🔌 turn the channel on"): when it is idle it is exited
with `/exit` and resumed in the same pane under the same id.

To have sessions come back with the channel after a reboot, point
`tmux-restore` at it: `TMUX_RESTORE_RESUME_CMD="claude-inbox --resume"`.

### Before you turn this on

Queueing is inert; `/continue` is not. It can start work in a session running
with whatever permissions you gave it, triggered from your phone. That's the
point of it, and the allowlist means only you can pull the trigger — but it is
a real step up from "a bot that writes files".

Three things keep it honest: headless runs are announced in Telegram before
they start and logged with their full prompt, `"headless": false` in
`config.json` disables them entirely, and delivery refuses outright if the
session's working directory has moved or was never recorded.

The tmux route still reads rendered text to decide whether the box is an
empty prompt, a draft, or something else (a dialog). Placeholder and suggestion
text is drawn dim and is ignored, so an empty prompt is recognised as empty.
`/continue!` types even when the pane does not look like a prompt.

## Live: dashboards, done cards, questions

A monitor thread follows every session you are *watching* — any session you
handed work to, or toggled with 👁 / `/watch` (or all of them, from the panel's
settings):

- **dashboard** — one message per turn, edited in place every few seconds (edits
  never ping): state, timer, todo list, the last tools with ✓/✗, what Claude last
  said in an expandable quote, and buttons to stop, screenshot or open the panel;
- **done card** — when the turn ends, Claude's answer is streamed in as a draft
  bubble (`sendMessageDraft`), then a card that does ping, with a 🎉 effect:
  duration, files changed, git diffstat and unpushed commits, the answer, and
  buttons for diff, terminal and history (sessions commit and push on their own);
- **questions** — an `AskUserQuestion` arrives with one button per option, and
  tapping one answers it in the session;
- **autopilot** — per project: whenever its session goes idle, the next queued
  item is handed over on its own;
- **scheduled** — `/later 21:30 run the report` or `/later 2h …`.

Reply to any dashboard or card and the reply goes straight to that session. With
threaded mode on (@BotFather → Bot Settings → Threaded Mode) every session gets
its own topic, and writing in a topic talks to that session.

Voice notes are transcribed on arrival (OpenRouter `qwen/qwen3.8-omni-flash`,
falling back to Groq Whisper, through the skill's `transcribe.sh`), and the text
is added to the queued message. Put `OPENROUTER_API_KEY=...` in
`~/.claude/telegram-inbox/.env`.

## The panel (Telegram Mini App)

The ☰ button next to the text box opens a full panel: every session with live
status, and for each one its activity (todos, tools, Claude's words), the
conversation, a **live terminal** with a key pad (Esc, arrows, Enter, Tab,
digits, ^C) for answering dialogs from the phone, the git diff (also sent to
Telegram as a file), and a composer. Plus the queue (send now, pin to the top, move, delete,
add), projects (new session, make it the bot's destination), scheduled sends
and the live settings.

It is served by the poller itself on `webapp.host`:`webapp.port`
(`127.0.0.1:8790` by default) and authenticated with Telegram's signed
`initData` against the same allowlist; outside Telegram there is nothing to
log in with. Every asset, `telegram-web-app.js` and the fonts included, is
served from here, and the Content-Security-Policy only lets Telegram frame it.

Telegram only opens mini apps over HTTPS. For a stable address, put the port
behind your own reverse proxy and set, for example:

```json
"webapp": {"host": "0.0.0.0", "port": 8790, "public_url": "https://inbox.example.com"}
```

Until that domain answers `/healthz` with this process's id, a Cloudflare
quick tunnel stands in (its address changes on every restart); the menu button
moves to the domain within a minute of it going live, and the tunnel stops.

Same three things from the terminal, if you'd rather:

```bash
inbox sessions              # what's running, and what's merely recent
inbox tail karno -n 5       # the tail of that conversation
inbox deliver karno "..."   # type a prompt into it
```

### Before you turn this on

Queueing is inert; `/continue` is not. It can start work in a session running
with whatever permissions you gave it, triggered from your phone. That's the
point of it, and the allowlist means only you can pull the trigger — but it is
a real step up from "a bot that writes files".

Three things keep it honest: headless runs are announced in Telegram before
they start and logged with their full prompt, `"headless": false` in
`config.json` disables them entirely (leaving only "type into a session I can
already see"), and delivery refuses outright if the session's working directory
has moved or was never recorded.

One honest limitation: `send-keys` appends to whatever is already in the pane's
input box, so before typing it reads the box and classifies it as **empty**,
**draft** (you're mid-sentence) or **unknown** — the last one meaning it isn't
looking at an input box at all, usually because a dialog is open. Claude Code
uses `❯` to mark the selected option in its modals too, so "unknown" is
genuinely "don't type here". It only proceeds on *empty*.

That's still a heuristic over rendered text, so it can be wrong in both
directions — which is why it is never a dead end. `/continue!` (with the bang)
skips the check and types anyway.

## Install

Get a token from [@BotFather](https://t.me/botfather) and your numeric user id
from [@userinfobot](https://t.me/userinfobot), then:

```bash
git clone git@github.com:ghaemaliabadi/claude-telegram-inbox.git ~/.claude/tools/telegram-inbox
cd ~/.claude/tools/telegram-inbox
TELEGRAM_INBOX_BOT_TOKEN=<token> bash install.sh <your-telegram-user-id>
```

That writes the token to `~/.claude/telegram-inbox/.env` (mode 600) and to the
`env` block of `~/.claude/settings.json`, installs the skill and the `/inbox`
command into `~/.claude`, puts `inbox` on your `PATH`, and starts the poller.
The token never touches this repo.

Point it at wherever your code lives by editing `workspace_roots` in
`~/.claude/telegram-inbox/config.json` — every directory under those roots
becomes a button in the bot.

Check it with `inbox doctor`.

Everything works without tmux except typing into a live session; without it,
`/continue` falls back to the headless route.

## Sending files back

`inbox send` uploads through the same bot, as a **document** by default, because
Telegram re-encodes and downscales anything sent as a photo and screenshots of
UI need to stay readable:

```bash
inbox send out/chart.png --caption "revenue, last 12 months"
inbox send before.png after.png
inbox send shot.png --photo      # compressed, if you'd rather have the preview
```

Tell Claude to use it whenever it makes something you'd want to look at.

## In Telegram

| | |
|---|---|
| `/projects`, `/project <name>` | choose where messages land |
| `/status` | how many are queued |
| `/queue` | list the queue — each item is replied to, so tapping it jumps there |
| `/clear` | archive the whole queue, after a confirmation |
| `/panel` | open the mini app |
| `/sessions` | every session with live status; tap one for its card |
| `/session` | the selected session's card — stop, terminal and Panel up front, every other action behind ⋯ |
| `/new [project]` | a fresh session in tmux, with the channel |
| `/last [n]` | recent messages from it |
| `/continue [note]` | hand it what is new in the queue |
| `/continue! [note]` | hand it the whole queue again, typing even into an unclear pane |
| `/stop`, `/shot`, `/diff` | Esc, a terminal screenshot, the diff as a file |
| `/model`, `/compact` | switch model, compact the context (compact always asks for a yes first) |
| `/watch`, `/autopilot` | live dashboard on/off, autopilot on/off |
| `/later <time> <text>` | send it later (`21:30` or `45m`/`2h`) |
| `/help` | all of the above |

The bot speaks Persian. Everything on the terminal side is English. To change
that, translate `HELP`, `KIND_LABELS` and the f-strings in `bot.py`.

## Layout

| | |
|---|---|
| `store.py` | messages, projects and state on disk, written atomically |
| `telegram_api.py` | the Bot API in ~190 lines, standard library only |
| `bot.py` | allowlist, project routing, album merging, receipts, commands |
| `sessions.py` | read-only view of Claude Code's sessions and transcripts |
| `deliver.py` | handing a prompt to a session: channel, tmux (with stash) or `--resume` |
| `channel_server.py` | the MCP channel that pushes prompts into a session |
| `activity.py` | incremental transcript reader: tools, todos, tokens, questions |
| `control.py` | every session and queue action, shared by bot, monitor and panel |
| `live.py` | dashboards, done cards, questions, autopilot, schedules |
| `webapp.py`, `webapp/` | the mini app: JSON API, Telegram auth, tunnel, the SPA |
| `terminal_image.py` | renders a tmux pane to PNG |
| `bin/claude-inbox` | Claude Code with the inbox channel |
| `service.py` | the systemd daemon, single-instance pidfile |
| `inbox.py` | the `inbox` CLI |
| `claude/` | the skill and the `/inbox` command, copied out by the installer |
| `tests/` | 290 tests, no network, no real tmux, no real `claude` |

Python 3.9+ (developed on 3.12) and PyYAML; Pillow for terminal screenshots.

```bash
python3 -m unittest discover -s tests
```

## Operating

```bash
systemctl --user status telegram-inbox
journalctl --user -u telegram-inbox -f
tail -f ~/.claude/telegram-inbox/bot.log
```

A cron entry restarts the service if it ever dies; `loginctl enable-linger
$USER` brings it back after a reboot.

Rotating the token: `/revoke` in BotFather, then re-run `install.sh` with the
new one.

## License

MIT
