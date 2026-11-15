#!/usr/bin/env bash
# transcribe.sh <audio-file> [extra-hint] [lang]
#
# صوت به متن. متن روی stdout.
#
# اول OpenRouter با مدل qwen/qwen3.8-omni-flash (مدل چندوجهی که صدا را مستقیم
# می‌گیرد و متن محاوره‌ای فارسی می‌نویسد). اگر کلید نبود یا درخواست شکست خورد،
# Groq whisper-large-v3 بدون پرامپت.
#
# بنچمارک (۶ ویس فارسی، ۴٫۷ دقیقه، آبان ۱۴۰۵؛ خطای کلمه نسبت به متن voice_cbot):
#   qwen3.8-omni-flash (OpenRouter)  ۲۲٪   ≈ ۰٫۰۵ دلار برای هر ساعت صدا، ≈ ۱۸ ثانیه برای هر ویس
#   gemini-3.5-flash  (OpenRouter)   ۱۸٪   ≈ ۰٫۴۱ دلار در ساعت، ≈ ۴ ثانیه
#   whisper-large-v3 بدون پرامپت     ۴۰٪
#   whisper-large-v3 با پرامپت فارسی ۵۶٪   ← پرامپت متن را رسمی و خراب می‌کرد؛ برداشته شد.
#
# آرگومان دوم: اصطلاحات و اسم‌های خاص موضوع (اختیاری). به مدل چندوجهی به‌عنوان
# راهنما داده می‌شود؛ به whisper نه، چون پرامپت آنجا بدترش می‌کند.
#
# کلیدها: OPENROUTER_API_KEY و GROQ_API_KEY از محیط؛ اگر نبودند از
# ~/.claude/telegram-inbox/.env و بلوک env در ~/.claude/settings.json.
# مدل: STT_MODEL (پیش‌فرض qwen/qwen3.8-omni-flash).
#
# نیاز: curl، python3، ffmpeg.
set -euo pipefail

AUDIO="${1:?usage: transcribe.sh <audio-file> [extra-hint] [lang]}"
EXTRA="${2:-}"
LANG_CODE="${3:-fa}"
OR_MODEL="${STT_MODEL:-qwen/qwen3.8-omni-flash}"
GROQ_MODEL="${GROQ_STT_MODEL:-whisper-large-v3}"

readkey() {  # readkey NAME → value from env file or settings.json
  python3 - "$1" <<'PY' 2>/dev/null || true
import json, os, sys
name = sys.argv[1]
envf = os.path.expanduser('~/.claude/telegram-inbox/.env')
try:
    for line in open(envf):
        k, _, v = line.strip().partition('=')
        if k == name and v:
            print(v.strip().strip('"').strip("'")); sys.exit()
except OSError:
    pass
try:
    print((json.load(open(os.path.expanduser('~/.claude/settings.json'))).get('env') or {}).get(name, ''))
except Exception:
    pass
PY
}
[ -z "${OPENROUTER_API_KEY:-}" ] && OPENROUTER_API_KEY="$(readkey OPENROUTER_API_KEY)"
[ -z "${GROQ_API_KEY:-}" ] && GROQ_API_KEY="$(readkey GROQ_API_KEY)"

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT

openrouter() {
  [ -n "${OPENROUTER_API_KEY:-}" ] || return 1
  # ۱۶k مونو mp3: هر قالبی که تلگرام بدهد (ogg/opus، m4a، wav) یک‌دست می‌شود.
  ffmpeg -nostdin -v error -y -i "$AUDIO" -ar 16000 -ac 1 -b:a 48k "$TMP/a.mp3" || return 1
  python3 - "$TMP/a.mp3" "$OR_MODEL" "$LANG_CODE" "$EXTRA" > "$TMP/body.json" <<'PY' || return 1
import base64, json, sys
path, model, lang, extra = sys.argv[1:5]
if lang == 'fa':
    prompt = ("این فایل صوتی یک پیام صوتی محاوره‌ای فارسی است. متن دقیق آنچه گفته می‌شود را کلمه‌به‌کلمه بنویس، "
              "با همان لحن محاوره‌ای (مثلاً «می‌خوام»، «نمی‌دونم»، «اینو»)، با نیم‌فاصله و نقطه‌گذاری درست. "
              "چیزی خلاصه، ترجمه یا اضافه نکن. فقط متن را برگردان.")
    if extra:
        prompt += " موضوع و اسم‌های خاصی که ممکن است گفته شوند: " + extra
else:
    prompt = ("Transcribe this audio verbatim in its original language (%s). Do not summarise, translate or add anything. "
              "Return only the transcript." % lang)
    if extra:
        prompt += " Topic and names that may come up: " + extra
data = base64.b64encode(open(path, 'rb').read()).decode()
print(json.dumps({"model": model, "temperature": 0, "max_tokens": 16000,
                  "messages": [{"role": "user", "content": [
                      {"type": "text", "text": prompt},
                      {"type": "input_audio", "input_audio": {"data": data, "format": "mp3"}}]}]}))
PY
  curl -sS --fail-with-body --max-time 540 https://openrouter.ai/api/v1/chat/completions \
    -H "Authorization: Bearer $OPENROUTER_API_KEY" -H "Content-Type: application/json" \
    --data-binary @"$TMP/body.json" > "$TMP/out.json" || { echo "openrouter: $(head -c 300 "$TMP/out.json")" >&2; return 1; }
  python3 -c 'import json,sys; t=(json.load(open(sys.argv[1]))["choices"][0]["message"].get("content") or "").strip(); print(t) if t else sys.exit(1)' "$TMP/out.json"
}

groq() {
  : "${GROQ_API_KEY:?no OPENROUTER_API_KEY or GROQ_API_KEY available}"
  local send="$AUDIO"
  if [ "$(stat -c%s "$AUDIO")" -gt $((25 * 1000 * 1000)) ]; then
    ffmpeg -nostdin -v error -y -i "$AUDIO" -ar 16000 -ac 1 -c:a libopus -b:a 16k "$TMP/g.ogg"
    send="$TMP/g.ogg"
  fi
  local args=(-F "file=@$send" -F "model=$GROQ_MODEL" -F "temperature=0" -F "response_format=json")
  [ -n "$LANG_CODE" ] && args+=(-F "language=$LANG_CODE")
  curl -sS --fail-with-body --max-time 300 \
    https://api.groq.com/openai/v1/audio/transcriptions \
    -H "Authorization: Bearer $GROQ_API_KEY" "${args[@]}" \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["text"].strip())'
}

if out="$(openrouter)"; then
  printf '%s\n' "$out"
else
  echo "transcribe.sh: OpenRouter failed, falling back to Groq whisper" >&2
  groq
fi
