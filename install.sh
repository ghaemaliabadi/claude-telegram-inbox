#!/usr/bin/env bash
# Idempotent installer.
#   TELEGRAM_INBOX_BOT_TOKEN=<token> bash install.sh [telegram-user-id]
#
# The token is written only to ~/.claude/telegram-inbox/.env (mode 0600) and to
# the env block of ~/.claude/settings.json. It never lands in this repository.
set -euo pipefail

TOOL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CLAUDE_DIR="$HOME/.claude"
DATA_DIR="$CLAUDE_DIR/telegram-inbox"
ENV_FILE="$DATA_DIR/.env"
UNIT_DIR="$HOME/.config/systemd/user"
UNIT="$UNIT_DIR/telegram-inbox.service"
SETTINGS="$CLAUDE_DIR/settings.json"
BIN="$HOME/.local/bin/inbox"
USER_ID="${1:-}"

mkdir -p "$DATA_DIR/projects" "$UNIT_DIR" "$(dirname "$BIN")" \
         "$CLAUDE_DIR/skills" "$CLAUDE_DIR/commands"
chmod 700 "$DATA_DIR"

# --- who is allowed to talk to the bot --------------------------------------
if [ -z "$USER_ID" ] && [ -f "$DATA_DIR/config.json" ]; then
  USER_ID="$(python3 -c "
import json,sys
ids = json.load(open('$DATA_DIR/config.json')).get('allowed_user_ids') or []
print(ids[0] if ids else '')" )"
fi
if [ -z "$USER_ID" ]; then
  echo "usage: TELEGRAM_INBOX_BOT_TOKEN=<token> bash install.sh <your-telegram-user-id>" >&2
  echo "  (ask @userinfobot for your numeric id)" >&2
  exit 1
fi

# --- token -------------------------------------------------------------------
if [ -z "${TELEGRAM_INBOX_BOT_TOKEN:-}" ] && [ -f "$ENV_FILE" ]; then
  TELEGRAM_INBOX_BOT_TOKEN="$(sed -n 's/^TELEGRAM_INBOX_BOT_TOKEN=//p' "$ENV_FILE" | tr -d '"'"'"'')"
fi
if [ -z "${TELEGRAM_INBOX_BOT_TOKEN:-}" ]; then
  echo "TELEGRAM_INBOX_BOT_TOKEN is not set and $ENV_FILE has none" >&2
  exit 1
fi
umask 077
# keep every other setting already in the file (TELEGRAM_API_ROOT, …)
{ grep -v '^TELEGRAM_INBOX_BOT_TOKEN=' "$ENV_FILE" 2>/dev/null || true
  printf 'TELEGRAM_INBOX_BOT_TOKEN=%s\n' "$TELEGRAM_INBOX_BOT_TOKEN"; } > "$ENV_FILE.tmp"
mv "$ENV_FILE.tmp" "$ENV_FILE"
chmod 600 "$ENV_FILE"
umask 022
echo "token stored in $ENV_FILE (0600)"

# --- config -------------------------------------------------------------------
python3 - "$DATA_DIR" "$USER_ID" <<'PYEOF'
import json, sys
from pathlib import Path
data_dir, user_id = Path(sys.argv[1]), int(sys.argv[2])
path = data_dir / "config.json"
config = json.loads(path.read_text()) if path.exists() else {}
config.setdefault("projects", {})
config.setdefault("workspace_roots", ["/workspace", str(Path.home() / "projects")])
config.setdefault("sticky_seconds", 600)
config["allowed_user_ids"] = sorted(set(config.get("allowed_user_ids") or []) | {user_id})
path.write_text(json.dumps(config, indent=2, ensure_ascii=False) + "\n")
print(f"config: allowed={config['allowed_user_ids']} roots={config['workspace_roots']}")
PYEOF

# --- let Claude sessions see the token ---------------------------------------
python3 - "$SETTINGS" "$TELEGRAM_INBOX_BOT_TOKEN" <<'PYEOF'
import json, sys
from pathlib import Path
path, token = Path(sys.argv[1]), sys.argv[2]
settings = json.loads(path.read_text()) if path.exists() else {}
env = settings.setdefault("env", {})
if env.get("TELEGRAM_INBOX_BOT_TOKEN") != token:
    env["TELEGRAM_INBOX_BOT_TOKEN"] = token
    path.write_text(json.dumps(settings, indent=2) + "\n")
    print("token added to settings.json env")
else:
    print("settings.json already carries the token")
PYEOF

# --- the skill and the /inbox command ----------------------------------------
mkdir -p "$CLAUDE_DIR/skills/telegram-inbox"
cp -r "$TOOL_DIR/claude/skills/telegram-inbox/." "$CLAUDE_DIR/skills/telegram-inbox/"
cp "$TOOL_DIR/claude/commands/inbox.md" "$CLAUDE_DIR/commands/inbox.md"
echo "installed the telegram-inbox skill and the /inbox command"

# --- `inbox` on PATH -----------------------------------------------------------
cat > "$BIN" <<WRAPEOF
#!/usr/bin/env bash
exec python3 "$TOOL_DIR/inbox.py" "\$@"
WRAPEOF
chmod +x "$BIN"
echo "installed $BIN"

# --- claude-inbox: Claude Code with the inbox channel ----------------------------
ln -sf "$TOOL_DIR/bin/claude-inbox" "$(dirname "$BIN")/claude-inbox"
echo "installed $(dirname "$BIN")/claude-inbox (start sessions with it to get channel delivery)"

# --- cloudflared, for the mini app's HTTPS address --------------------------------
# Skipped when config.json sets webapp.public_url (a reverse proxy you run).
CLOUDFLARED="$DATA_DIR/bin/cloudflared"
if [ ! -x "$CLOUDFLARED" ]; then
  mkdir -p "$DATA_DIR/bin"
  case "$(uname -m)" in
    x86_64) ARCH=amd64 ;; aarch64|arm64) ARCH=arm64 ;; *) ARCH="" ;;
  esac
  if [ -n "$ARCH" ] && curl -fsSL -o "$CLOUDFLARED.tmp" \
      "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-$ARCH"; then
    chmod +x "$CLOUDFLARED.tmp" && mv "$CLOUDFLARED.tmp" "$CLOUDFLARED"
    echo "installed cloudflared for the mini app tunnel"
  else
    echo "could not fetch cloudflared; set webapp.public_url in config.json instead" >&2
  fi
fi

# --- the poller ----------------------------------------------------------------
cat > "$UNIT" <<UNITEOF
[Unit]
Description=Telegram inbox poller for Claude Code
After=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
EnvironmentFile=%h/.claude/telegram-inbox/.env
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=/usr/bin/python3 $TOOL_DIR/service.py
Restart=always
RestartSec=5
WorkingDirectory=$TOOL_DIR

[Install]
WantedBy=default.target
UNITEOF

export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
if systemctl --user daemon-reload 2>/dev/null; then
  systemctl --user enable telegram-inbox.service >/dev/null 2>&1 || true
  systemctl --user restart telegram-inbox.service
  echo "systemd user service enabled and started"
  # keep it alive even if systemd gives up or the box reboots without lingering
  WATCH="*/5 * * * * XDG_RUNTIME_DIR=/run/user/$(id -u) /usr/bin/systemctl --user is-active --quiet telegram-inbox.service || XDG_RUNTIME_DIR=/run/user/$(id -u) /usr/bin/systemctl --user restart telegram-inbox.service"
  { crontab -l 2>/dev/null | grep -v 'telegram-inbox.service' || true; echo "$WATCH"; } | crontab -
  echo "cron watchdog every 5 minutes"
  echo
  echo "run 'loginctl enable-linger $USER' once if you want it to survive a reboot"
else
  echo "no systemd user session here — start the poller yourself:" >&2
  echo "  nohup python3 $TOOL_DIR/service.py >> $DATA_DIR/bot.log 2>&1 &" >&2
fi

echo
"$BIN" doctor
