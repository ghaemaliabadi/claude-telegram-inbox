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
  <img src="docs/telegram-start.jpg" width="330" alt="The bot's welcome message">
  &nbsp;&nbsp;
  <img src="docs/telegram-done-replies.jpg" width="330" alt="Claude replying under each message with what it did">
</p>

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
saying "go handle my telegram messages") and drives a tiny CLI:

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

## Install

Get a token from [@BotFather](https://t.me/botfather) and your numeric user id
from [@userinfobot](https://t.me/userinfobot), then:

```bash
git clone git@github.com:<you>/claude-telegram-inbox.git ~/.claude/tools/telegram-inbox
cd ~/.claude/tools/telegram-inbox
TELEGRAM_INBOX_BOT_TOKEN=<token> bash install.sh <your-user-id>
```

That writes the token to `~/.claude/telegram-inbox/.env` (mode 600) and to the
`env` block of `~/.claude/settings.json`, installs the skill and the `/inbox`
command into `~/.claude`, puts `inbox` on your `PATH`, and starts the poller.
The token never touches this repo.

Point it at wherever your code lives by editing `workspace_roots` in
`~/.claude/telegram-inbox/config.json` — every directory under those roots
becomes a button in the bot.

Check it with `inbox doctor`.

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

`/projects` pick a project · `/project <name>` jump straight to one ·
`/status` how many are queued · `/help`

The bot speaks Persian. Everything on the terminal side is English. To change
that, translate `HELP`, `KIND_LABELS` and the f-strings in `bot.py`.

## Layout

| | |
|---|---|
| `store.py` | messages, projects and state on disk |
| `telegram_api.py` | ~200 lines of Bot API, standard library only |
| `bot.py` | who's allowed, which project, album merging, receipts |
| `service.py` | the systemd daemon, single-instance pidfile |
| `inbox.py` | the `inbox` CLI |
| `claude/` | the skill and the `/inbox` command, copied out by the installer |
| `tests/` | 116 tests, no network |

No dependencies beyond Python 3.10+ and PyYAML.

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
