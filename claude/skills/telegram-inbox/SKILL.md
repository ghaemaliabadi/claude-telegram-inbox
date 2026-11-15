---
name: telegram-inbox
description: Use when the user asks to handle, process or check the messages they sent to their Telegram bot - "به پیام‌های رباتم رسیدگی کن", "پیام‌های تلگرام رو انجام بده", "check my telegram inbox", "process my bot messages", /inbox. Works through the queued messages oldest-first - including photos, and voice notes, which it transcribes - then archives each and replies in Telegram.
---

# Telegram inbox

The user sends tasks to a Telegram bot. A background poller files each message
under `~/.claude/telegram-inbox/projects/<project>/pending/`, with any photos,
voice notes or documents in a sidecar folder beside it. Where the filesystem supports symlinks,
the same folder is also reachable from inside the project as `./userMessages`;
on network mounts such as sshfs it is not, so use the absolute paths that
`inbox list --json` prints.

## Workflow

Create a todo per queued message, then work them **oldest first, one at a time**.

1. **Read the queue** — `inbox list --json`. It is scoped to the project
   containing the current directory; add `--all` when the user asks about every
   project. Empty queue → say so and stop.
   If `inbox status` shows a count under `unrouted`, tell the user to tap a
   project button in Telegram; those messages cannot be routed yet.

2. **For each message**
   - Read `text`, then read **every path in `media`** with the Read tool.
     Screenshots usually carry the real request — never skip them.
   - Audio in `media` (`.ogg`/`.oga`/`.mp3`/`.m4a`/`.wav`, or `kinds.voice` /
     `kinds.audio` in the message meta) cannot be opened with the Read tool —
     transcribe it first, see **Voice messages** below. The transcript *is* the
     request; work from it exactly as you would from `text`.
   - Do the task properly: the usual skills apply (brainstorming for new
     features, TDD for code, verification before claiming done).
   - Genuinely ambiguous and you cannot proceed? `inbox ask <id> "<question>"`,
     then leave it pending and move on.

3. **Close it out** — only once the work is actually finished:

   ```
   inbox done <id> --note "<one line: what was done>"
   ```

   That replies under the original Telegram message and moves the file to
   `done/`. Never mark done something you did not finish.

   **The note is the user's only evidence that you actually understood the
   message.** When it carried a screenshot or a file, say what you saw in it —
   "the signup button had slipped under the footer; fixed the CSS" — not a
   generic "done". The reply already lists what was attached; the note has to
   prove it was read. Write the note in the language the user writes in.

4. **Summarise** — what got done, what is still pending and why.

## Voice messages

The poller already downloads voice notes; they land in the sidecar folder as
`voice-N.ogg`, and it transcribes them on arrival with the same script.
To (re)transcribe by hand:

```
~/.claude/skills/telegram-inbox/transcribe.sh <file> [extra-hint]
```

The script sends the audio to **OpenRouter, model `qwen/qwen3.8-omni-flash`**
(a multimodal model that hears the audio directly and writes colloquial
Persian with real half-spaces). If OpenRouter has no key or the call fails, it
falls back to Groq `whisper-large-v3` **without** a prompt. `STT_MODEL`
overrides the OpenRouter model (e.g. `google/gemini-3.5-flash`, more accurate,
about 8x the price).

**The audio is always Persian.** The script defaults to `fa`; a third argument
overrides the language if a non-Persian note ever turns up.

Keys: `OPENROUTER_API_KEY` and `GROQ_API_KEY` from the environment, else from
`~/.claude/telegram-inbox/.env`, else from the `env` block of the global
Claude settings file.

`extra-hint` (optional): product names, jargon, people's names, comma
separated. It is passed to the OpenRouter model as context. Only rerun with a
hint when a first pass got proper nouns wrong.

What the benchmark settled (6 Persian voice notes, 4.7 min, Nov 2026; word
error rate against a strong reference transcript):

| model | WER | cost per hour of audio | time per note |
|---|---|---|---|
| `qwen/qwen3.8-omni-flash` (OpenRouter), **default** | 22% | about $0.05 | ~18 s |
| `google/gemini-3.5-flash` (OpenRouter) | 18% | about $0.41 | ~4 s |
| `google/gemini-3.1-pro-preview` (OpenRouter) | 18% | about $11 | ~96 s |
| `openai/gpt-audio` / `gpt-audio-mini` | 26% / 31% | $1.34 / $0.07 | ~3 s |
| `mistralai/voxtral-small` | 43% | $0.38 | ~3 s |
| Groq `whisper-large-v3`, no prompt (fallback) | 40% | free tier | ~2 s |
| Groq `whisper-large-v3` with a Persian prompt (old default) | 56% | free tier | ~2 s |

A Persian "write it properly" prompt made Whisper formalise and invent words,
so the fallback sends none. Post-correcting Whisper output with an LLM did not
help. Whisper also tends to hallucinate a few words at the very end; ignore a
trailing fragment that does not fit.

When the request is buried in a rambling voice note, give the user back a
tidied version — the raw transcript, then a cleaned-up rewrite in numbered
points, marking any word you had to guess. Keep the raw text too; it is the
evidence for the cleanup.

## Sending something back

`inbox send <file...>` uploads through the same bot, as a **document** by
default so screenshots and charts keep full resolution (Telegram re-encodes and
downscales anything sent as a photo). Use it whenever the user would want to
look at a file you produced — a rendered chart, a screenshot of the change, a
generated PDF.

```
inbox send out/chart.png --caption "revenue, last 12 months"
inbox send a.png b.png                # several at once
inbox send shot.png --photo           # compressed, only if size matters
```

## Sessions on this machine

The bot can also look at the other Claude Code sessions running here, so the
user may ask things like "what was I doing in the karno session".

```
inbox sessions              # what is running (●) and what is merely recent (○)
inbox tail karno -n 5       # the last turns of that conversation
inbox deliver karno "..."   # type a prompt into it
```

`inbox deliver` types into a live session's tmux pane, or resumes a closed one
headlessly. It refuses when that pane is not showing an empty prompt — a draft
half-typed, or a dialog open — because Claude Code marks modal options with the
same `❯` the input box uses. Only use it when the user actually asks you to hand work to another
session — never to talk to yourself.

If a message arrived through `/continue`, the user has already told a session
"the files are at these paths, carry on". Treat those paths as the subject of
the request and still `inbox done` each queued message when the work is
finished.

## Commands

| command | purpose |
|---|---|
| `inbox list [--all] [--project X] [--json]` | the queue, oldest first |
| `inbox show <id>` | one message in full, with media paths |
| `inbox done <id> --note "..."` | archive + reply in Telegram |
| `inbox ask <id> "..."` | ask the user a question about it |
| `inbox send <file...> [--caption ...]` | upload files to the user |
| `inbox sessions [--json]` | Claude Code sessions on this machine |
| `inbox tail <session> [-n 5]` | the tail of a conversation |
| `inbox deliver <session> "..."` | type a prompt into a session |
| `inbox status` | queue sizes, active project, poller state |
| `inbox projects` | known projects and their paths |
| `inbox fetch` | one-shot poll, for when the poller is down |
| `inbox doctor` | diagnose token / service problems |

`<id>` is the Telegram message id (shown as `#42` by `inbox list`) or the file
stem. Add `--quiet` to `done` to skip the Telegram reply.

## Nothing arriving?

```
inbox doctor
systemctl --user status telegram-inbox
tail -30 ~/.claude/telegram-inbox/bot.log
```

The poller owns the Telegram update offset — never run a second `getUpdates`
reader alongside it; `inbox fetch` refuses unless the service is stopped.
