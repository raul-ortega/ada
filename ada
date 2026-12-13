#!/usr/bin/env bash
#
# ada — voice assistant for OpenCode. Single CLI, no GUI.
#
# Full loop:
#   microphone → recording (arecord) → local STT (faster-whisper)
#   → persistent OpenCode session (opencode run --session)
#   → answer → TTS (tts-speak skill, Ximena voice) → speakers
#
# The OpenCode session is ALWAYS the same one (stored in .ada/session-id):
# everything said stays there and can be resumed by hand from the TUI
# (open `opencode` in this directory and pick the "Ada (voz)" session).
#
# Usage:
#   ada                  interactive voice loop. Default is AUTOMATIC mode:
#                        it listens continuously, detects when you talk and
#                        stops after ADA_SILENCE s of silence (press nothing).
#                        ADA_VAD=0 → press-ENTER mode (record/stop).
#   ada talk             same (explicit form)
#   ada ask "text"       command without microphone (it replies aloud too)
#   ada setup            one-shot STT installation + environment checks
#   ada status           session and dependency status
#   ada new              start a new OpenCode session
#   ada mic-test         measure mic levels (noise vs. your voice) to
#                        calibrate ADA_VAD_FLOOR
#   ada help             this help
#
# Configuration: project .env file (see .env.example): OpenAI-compatible
# provider (URL + optional api key), model, microphone, STT and TTS.
# On every run ada syncs that configuration into the local opencode config
# (.opencode/opencode.json). .env takes precedence over the shell.

set -euo pipefail

# readlink -f: resolve the symlink when run as ~/.local/bin/ada
# (BASH_SOURCE[0] would be the link's path, not the real project's).
ADA_HOME="$(cd -- "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")" && pwd)"
ADA_STATE="$ADA_HOME/.ada"
VENV="$ADA_HOME/.venv-stt"
SESSION_FILE="$ADA_STATE/session-id"
SPEAK_SH="$ADA_HOME/skill/tts-speak/scripts/speak.sh"

mkdir -p "$ADA_STATE"
# Project configuration (source of truth; see .env.example).
if [ -f "$ADA_HOME/.env" ]; then
  # shellcheck disable=SC1091
  . "$ADA_HOME/.env"
fi

: "${ADA_MODEL:=strata-3060/qwen4-35b-a3b-q4_k_xl_kvq4-3060}"
: "${ADA_ALSA_DEV:=plughw:0,6}"        # laptop DMIC
: "${ADA_STT_MODEL:=small}"            # faster-whisper: tiny|base|small|medium|large-v3
: "${ADA_STT_LANG:=es}"                # "auto" = language auto-detection
: "${ADA_MAX_REC:=60}"                 # max seconds per recording
: "${ADA_VAD:=1}"                      # 1 = automatic voice detection; 0 = press ENTER
: "${ADA_SILENCE:=3}"                  # seconds of silence that close the utterance (VAD)
: "${ADA_VAD_FLOOR:=150}"              # floor of the detection threshold (tune it with: ada mic-test)
: "${ADA_WAKE_WORD:=}"                 # if not empty, only what contains it is sent to the agent
: "${ADA_SAVE_AUDIO:=0}"               # 1 = saves every capture in .ada/capturas/ (STT debugging)
: "${ADA_MAX_SPEAK:=1200}"             # max characters read aloud
: "${ADA_SPEAK_SUMMARY:=1}"            # 1 = summarize the reply with the model before reading it aloud
: "${ADA_INTERIM_SPEAK:=1}"            # 1 = voice feedback per step with the agent's narration (not only the final reply)
: "${ADA_INTERIM_INTERVAL:=10}"        # min seconds between two interim notes (throttle)
: "${ADA_INTERIM_MODEL_WAIT:=10}"      # seconds to wait for a note's model summary before the local fallback
: "${ADA_VOICE_LANG:=}"                # force the spoken language (es|en|fr|de|it|pt|ca); empty = detect from the text
: "${ADA_TTS_BACKEND:=auto}"           # auto|edge|piper|espeak (tts-speak skill)
: "${ADA_AUTO:=1}"                     # 1 → opencode run --auto (approves tools without asking)
: "${ADA_TITLE:=Ada (voz)}"            # title of the created session
: "${ADA_OPEN_TUI:=1}"                 # 1 → when CREATING a new session, open it in a terminal/tab (opencode -s)
: "${ADA_PROJECT_DIR:=$ADA_HOME}"      # project directory where the session lives

export ADA_STT_MODEL ADA_STT_LANG ADA_VOICE_LANG ADA_INTERIM_MODEL_WAIT

SPEAK_PID=""

log() { printf '%s\n' "$*"; }
err() { printf 'ada: %s\n' "$*" >&2; }

usage() {
  # Dump of the header comment block (lines 2..first non-comment).
  sed -n '2,/^[^#]/p' "${BASH_SOURCE[0]}" | head -n -1 | sed 's/^# \{0,1\}//'
}

# ---------------------------------------------------------------------------
# Local OpenCode configuration — .opencode/opencode.json generated from .env
# ---------------------------------------------------------------------------

resolve_model_ref() {  # → full "provider/model" reference on stdout
  local m="${ADA_MODEL}"
  if [ -n "${ADA_PROVIDER_URL:-}" ]; then
    case "$m" in
      */*) : ;;                                  # already provider/model
      *)   m="${ADA_PROVIDER_NAME:-ada}/$m" ;;  # bare id → prepend provider
    esac
  fi
  printf '%s\n' "$m"
}

sync_opencode_config() {
  local dir file
  dir="$ADA_HOME/.opencode"
  file="$dir/opencode.json"
  mkdir -p "$dir"
  ADA_SYNC_OUT="$file" \
  ADA_SYNC_STATE="$ADA_STATE/sync-provider" \
  ADA_SYNC_MODEL="$(resolve_model_ref)" \
  ADA_SYNC_URL="${ADA_PROVIDER_URL:-}" \
  ADA_SYNC_NAME="${ADA_PROVIDER_NAME:-ada}" \
  ADA_SYNC_KEY="${ADA_API_KEY:-}" \
  python3 - <<'EOF'
import json
import os
import sys

out = os.environ["ADA_SYNC_OUT"]
model = os.environ["ADA_SYNC_MODEL"]
base_url = os.environ["ADA_SYNC_URL"]
pname = os.environ["ADA_SYNC_NAME"]
api_key = os.environ["ADA_SYNC_KEY"]

# Keep whatever is in the file (other providers, agents, etc.) and manage
# only ours: the "model" key and the local provider entry.
try:
    with open(out, encoding="utf-8") as fh:
        cfg = json.load(fh)
    if not isinstance(cfg, dict):
        raise ValueError
except (OSError, ValueError):
    cfg = {}

cfg.setdefault("$schema", "https://opencode.ai/config.json")
cfg["model"] = model

providers = cfg.get("providers") or {}

# Provider name we synced last time (to remove it if the name changes or a
# custom provider is no longer configured).
old_pname = ""
try:
    with open(os.environ["ADA_SYNC_STATE"], encoding="utf-8") as fh:
        old_pname = fh.read().strip()
except OSError:
    pass

if base_url:
    model_id = model.split("/", 1)[1] if "/" in model else model
    settings = {"baseURL": base_url}
    if api_key:
        settings["apiKey"] = api_key
    providers[pname] = {
        "name": f"Ada ({pname})",
        "package": "@opencode/ai/providers/openai-compatible",
        "settings": settings,
        "models": {
            model_id: {
                "name": model_id,
                "capabilities": {"tools": True, "input": ["text"], "output": ["text"]},
                "limit": {"context": 131072, "output": 32768},
            }
        },
    }
    if old_pname and old_pname != pname:
        providers.pop(old_pname, None)
    with open(os.environ["ADA_SYNC_STATE"], "w", encoding="utf-8") as fh:
        fh.write(pname + "\n")
else:
    providers.pop(pname, None)
    if old_pname:
        providers.pop(old_pname, None)
    try:
        os.remove(os.environ["ADA_SYNC_STATE"])
    except OSError:
        pass
if providers:
    cfg["providers"] = providers
else:
    cfg.pop("providers", None)

new = json.dumps(cfg, indent=2, ensure_ascii=False) + "\n"
try:
    with open(out, encoding="utf-8") as fh:
        old = fh.read()
except OSError:
    old = None
if old != new:
    tmp = out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(new)
    os.replace(tmp, out)
    print(f"ada: local config updated → {out}")
EOF
}

# ---------------------------------------------------------------------------
# Audio utilities
# ---------------------------------------------------------------------------

have() { command -v "$1" >/dev/null 2>&1; }

beep() {  # $1: frequency Hz — short courtesy beep; never fatal
  have aplay || return 0
  local f="$ADA_STATE/.beep.wav"
  python3 -c '
import math, struct, sys, wave
freq, sr, ms = int(sys.argv[1]), 8000, 120
n = int(sr * ms / 1000)
w = wave.open(sys.argv[2], "w")
w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr)
w.writeframes(b"".join(struct.pack("<h", int(9000 * math.sin(2 * math.pi * freq * i / sr))) for i in range(n)))
w.close()
' "$1" "$f" 2>/dev/null && aplay -q "$f" 2>/dev/null
  rm -f "$f"
  return 0
}

record_until_enter() {  # $1: output raw file (S16LE 16 kHz mono)
  local out="$1" pid
  have arecord || { err "arecord not available (alsa-utils)"; return 1; }
  # 2>/dev/null: arecord's "read error: Interrupted system call" when
  # stopped with kill is expected; not an error for the user.
  arecord -q -D "$ADA_ALSA_DEV" -f S16_LE -r 16000 -c 1 -t raw -d "$ADA_MAX_REC" "$out" 2>/dev/null &
  pid=$!
  beep 880
  printf '  ▶ RECORDING — press ENTER to stop (max %ss)... ' "$ADA_MAX_REC"
  IFS= read -r _ || true
  beep 440
  kill "$pid" 2>/dev/null || true
  wait "$pid" 2>/dev/null || true
  [ -s "$out" ] || { err "nothing recorded (wrong device '$ADA_ALSA_DEV'? check: arecord -l)"; return 1; }
}

stt_transcribe() {  # $1: raw file → transcription on stdout
  "$VENV/bin/python" "$ADA_HOME/scripts/stt.py" "$1"
}

# ---------------------------------------------------------------------------
# OpenCode: sending to the persistent session and parsing the reply
# ---------------------------------------------------------------------------

current_session() {
  [ -f "$SESSION_FILE" ] && tr -d '[:space:]' < "$SESSION_FILE" || true
}

open_session_tui() {  # $1: session id → opens the TUI in a new terminal/tab
  local sid="$1" cmd="opencode -s $sid"
  if [ "$ADA_OPEN_TUI" != "1" ]; then
    log "  (ADA_OPEN_TUI=0; open the session manually with: $cmd)"
    return 0
  fi
  if command -v terminator >/dev/null 2>&1; then
    terminator --new-tab -x bash -lc "$cmd; exec bash" >/dev/null 2>&1 &
  elif [ -n "${TERMINAL:-}" ] && command -v "$TERMINAL" >/dev/null 2>&1; then
    "$TERMINAL" bash -lc "$cmd; exec bash" >/dev/null 2>&1 &
  elif command -v gnome-terminal >/dev/null 2>&1; then
    gnome-terminal -- bash -lc "$cmd; exec bash" >/dev/null 2>&1 &
  else
    log "  (no terminal available; open the session with: $cmd)"
    return 0
  fi
  log "  opening session in a new tab: $cmd"
}

oc_reply() {  # $1: text → agent reply on stdout; exit 1 on error
  local text="$1" out errf rc sid model_ref was_new=0
  model_ref="$(resolve_model_ref)"
  sid="$(current_session)"
  [ -z "$sid" ] && was_new=1
  out="$(mktemp "$ADA_STATE/run-XXXXXX.jsonl")"
  errf="$(mktemp "$ADA_STATE/run-XXXXXX.err")"
  local args=( --format json --title "$ADA_TITLE" -m "$model_ref" )
  [ "$ADA_AUTO" = "1" ] && args+=( --auto )
  [ -n "$sid" ] && args+=( -s "$sid" )

  rc=0
  if [ "$ADA_INTERIM_SPEAK" = "1" ]; then
    # Stream the JSONL live: tee copies it to the file (for the final parse)
    # and the interim watcher speaks a brief note per step with the agent's
    # own narration between tool calls (ADA_INTERIM_SPEAK) — what it is
    # answering at each iteration, not the raw commands. The watcher never
    # writes to stdout (the reply stays clean) and always drains stdin (so the
    # file is always complete). The mic is idle during a turn in voice mode,
    # so the notes are not captured.
    # errexit/pipefail are lifted to read opencode's rc from PIPESTATUS.
    set +e
    set +o pipefail
    ( cd "$ADA_PROJECT_DIR" && opencode run "${args[@]}" "$text" ) 2>"$errf" |
      tee "$out" |
      python3 "$ADA_HOME/scripts/oc-interim.py" \
        --transcript "$text" --backend "$ADA_TTS_BACKEND" --interval "$ADA_INTERIM_INTERVAL" \
        --model "$(resolve_model_ref)" --voice-lang "$ADA_VOICE_LANG" \
        --model-wait "$ADA_INTERIM_MODEL_WAIT"
    rc=${PIPESTATUS[0]}
    set -o pipefail
    set -e
  else
    ( cd "$ADA_PROJECT_DIR" && opencode run "${args[@]}" "$text" ) >"$out" 2>"$errf" || rc=$?
  fi

  if python3 "$ADA_HOME/scripts/oc-parse.py" "$out" "$SESSION_FILE"; then
    rm -f "$out" "$errf"
    if [ "$was_new" = "1" ]; then
      open_session_tui "$(current_session)"
    fi
    return 0
  fi
  err "opencode run did not finish successfully (rc=$rc):"
  sed 's/^/    /' "$errf" >&2 || true
  rm -f "$out" "$errf"
  return 1
}

speak_reply() {  # $1: reply → (optional) model summary → speakable text → speak.sh
  local raw="$1" t summary sargs spk_args
  if [ "$ADA_SPEAK_SUMMARY" = "1" ]; then
    # Summarize with the model (opencode run --archived → does not clutter the
    # session list). spoken-summary.py has a local fallback; if it fails or is
    # disabled we fall back to the raw reply.
    sargs=( --model "$(resolve_model_ref)" --cwd "$ADA_HOME" )
    [ -n "$ADA_VOICE_LANG" ] && sargs+=( --lang "$ADA_VOICE_LANG" )
    summary="$(printf '%s' "$raw" | python3 "$ADA_HOME/scripts/spoken-summary.py" "${sargs[@]}" 2>/dev/null || true)"
    [ -n "${summary//[[:space:]]/}" ] || summary="$raw"
    t="$(printf '%s' "$summary" | python3 "$ADA_HOME/scripts/speakable.py" --max "$ADA_MAX_SPEAK")"
  else
    t="$(printf '%s' "$raw" | python3 "$ADA_HOME/scripts/speakable.py" --max "$ADA_MAX_SPEAK")"
  fi
  [ -n "$t" ] || return 0
  spk_args=( --backend "$ADA_TTS_BACKEND" )
  [ -n "$ADA_VOICE_LANG" ] && spk_args+=( --lang "$ADA_VOICE_LANG" )
  "$SPEAK_SH" "${spk_args[@]}" "$t"
}

_on_int() {
  if [ -n "$SPEAK_PID" ] && kill -0 "$SPEAK_PID" 2>/dev/null; then
    kill "$SPEAK_PID" 2>/dev/null || true
    printf '\n(voice interrupted)\n'
  else
    printf '\n'
    exit 130
  fi
}

# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

require_stt() {
  [ -x "$VENV/bin/python" ] || {
    err "STT environment missing. One-shot install:  ada setup"
    exit 1
  }
}

require_opencode() {
  have opencode || { err "opencode is not in PATH"; exit 1; }
}

process_utterance() {  # $1: raw file → transcribe, ask, speak; removes the file
  local tmp="$1" transcript reply

  # STT debugging: keep the original capture (.ada/capturas/).
  if [ "$ADA_SAVE_AUDIO" = "1" ]; then
    local capdir="$ADA_STATE/capturas"
    mkdir -p "$capdir"
    cp "$tmp" "$capdir/$(date +%Y%m%d-%H%M%S)-$$.raw"
  fi

  log "⋯ transcribing…"
  if ! transcript="$(stt_transcribe "$tmp")"; then
    err "transcription failed"
    rm -f "$tmp"
    return 1
  fi
  rm -f "$tmp"

  # Empty check on a COPY: the original text must keep its spaces (a
  # destructive ${var//[[:space:]]/} removed them and everything was sent
  # glued together to the agent).
  if [ -z "${transcript//[[:space:]]/}" ]; then
    log "(nothing understood — try again)"
    return 1
  fi
  log "→ You: $transcript"

  # Optional wake word: if ADA_WAKE_WORD is defined, only what contains it
  # is sent to the agent (the rest is ignored, but shown).
  if [ -n "$ADA_WAKE_WORD" ]; then
    if ! printf '%s' "$transcript" | python3 "$ADA_HOME/scripts/wake.py"; then
      log "   (ignored: did not include the wake word \"$ADA_WAKE_WORD\")"
      return 1
    fi
  fi

  if reply="$(oc_reply "$transcript")"; then
    log "→ Ada: $reply"
    speak_reply "$reply" &
    SPEAK_PID=$!
    wait "$SPEAK_PID" || true
    SPEAK_PID=""
  else
    err "the session did not reply — see the details above; you can resume manually with: opencode"
    return 1
  fi
}

vad_loop() {
  log "automatic mode (VAD): talk whenever you want — I stop after ${ADA_SILENCE}s of silence"
  log "(Ctrl+C to quit · ADA_VAD=0 in .env → press-ENTER mode)"
  local tmp rc fails=0
  while :; do
    printf '👂 listening… '
    tmp="$(mktemp "$ADA_STATE/rec-XXXXXX.raw")"
    local vargs=( --out "$tmp" --dev "$ADA_ALSA_DEV" --silence "$ADA_SILENCE" --max "$ADA_MAX_REC" --floor "$ADA_VAD_FLOOR" )
    if [ -n "${ADA_VAD_THRESHOLD:-}" ]; then
      vargs+=( --threshold "$ADA_VAD_THRESHOLD" )
    fi
    if "$VENV/bin/python" "$ADA_HOME/scripts/vad.py" "${vargs[@]}"; then
      fails=0
      printf '\n'
      process_utterance "$tmp" || true
    else
      rc=$?
      rm -f "$tmp"
      if [ "$rc" = 130 ]; then
        exit 130
      elif [ "$rc" = 2 ] || [ "$rc" = 3 ]; then
        fails=$((fails + 1))
        if [ "$fails" -ge 8 ]; then
          err "the microphone is still not responding after 8 retries."
          err "possible causes: another process is using it (another 'ada', arecord, a recorder)"
          err "or the wrong device — check ADA_ALSA_DEV with: arecord -l"
          exit 1
        fi
        sleep 2
      fi
    fi
  done
}

ptt_loop() {
  local tmp cmd
  while :; do
    printf '\n[ENTER] talk · [q] quit · [n] new session · [s] status: '
    IFS= read -r cmd || break
    case "$cmd" in
      q|Q|salir|exit) break ;;
      n) cmd_new; continue ;;
      s) cmd_status; continue ;;
      '') : ;;  # ENTER → start recording (falls through to the recording below)
      *)  log "(press ENTER to talk · q quit · n new session · s status)"
          continue ;;
    esac

    tmp="$(mktemp "$ADA_STATE/rec-XXXXXX.raw")"
    if ! record_until_enter "$tmp"; then rm -f "$tmp"; continue; fi

    local bytes
    bytes="$(stat -c%s "$tmp")"
    if [ "$bytes" -lt 9600 ]; then  # < 0.3 s at 16 kHz
      err "almost empty recording (${bytes} B) — right microphone? test: arecord -D $ADA_ALSA_DEV -d 3 /tmp/test.wav"
      rm -f "$tmp"; continue
    fi

    process_utterance "$tmp" || true
  done
  log "Goodbye!"
}

ensure_auto_speak() {  # first voice use: ADA_VOICE_AUTO_SPEAK=1 in .env
  local env="$ADA_HOME/.env" cur
  [ -f "$env" ] || return 0
  cur="$(sed -nE 's/^[[:space:]]*(export[[:space:]]+)?ADA_VOICE_AUTO_SPEAK[[:space:]]*=[[:space:]]*//p' "$env" | tail -1)"
  cur="${cur%%[[:space:]]*}"
  [ "$cur" = "1" ] && return 0
  if grep -qE '^[[:space:]]*(export[[:space:]]+)?ADA_VOICE_AUTO_SPEAK[[:space:]]*=' "$env"; then
    sed -i -E 's/^([[:space:]]*(export[[:space:]]+)?ADA_VOICE_AUTO_SPEAK[[:space:]]*)[[:space:]]*=.*$/\1=1/' "$env"
  else
    printf '\n# Enabled automatically on first voice use (ada)\nADA_VOICE_AUTO_SPEAK=1\n' >> "$env"
  fi
  log "ADA_VOICE_AUTO_SPEAK=1 enabled in .env (first voice use)"
}

cmd_talk() {
  require_stt
  require_opencode
  [ -x "$SPEAK_SH" ] || { err "TTS skill missing: $SPEAK_SH"; exit 1; }
  sync_opencode_config
  ensure_auto_speak

  local sid modo
  sid="$(current_session)"
  modo="press-ENTER"
  [ "$ADA_VAD" = "1" ] && modo="automatic VAD (${ADA_SILENCE}s silence)"
  log "=== Ada — voice loop ==="
  log "session: ${sid:-(will be created on first message)}   model: $(resolve_model_ref)"
  log "mic:     $ADA_ALSA_DEV   stt: $ADA_STT_MODEL ($ADA_STT_LANG)   mode: $modo"
  trap _on_int INT

  if [ "$ADA_VAD" = "1" ]; then
    vad_loop
  else
    ptt_loop
  fi
}

cmd_ask() {
  require_opencode
  [ -x "$SPEAK_SH" ] || { err "TTS skill missing: $SPEAK_SH"; exit 1; }
  sync_opencode_config
  ensure_auto_speak
  local text="$*"
  [ -n "${text//[[:space:]]/}" ] || { err "usage: ada ask \"text\""; exit 1; }

  local reply
  if reply="$(oc_reply "$text")"; then
    log "→ Ada: $reply"
    speak_reply "$reply"
  else
    exit 1
  fi
}

cmd_setup() {
  log "=== ada setup — installation and checks ==="
  local ok=0

  # 1) System dependencies
  for c in python3 arecord aplay opencode; do
    if have "$c"; then log "  ✓ $c"; else log "  ✗ $c  ← MISSING"; ok=1; fi
  done
  if have ffplay || have paplay || have pw-play; then
    log "  ✓ audio player (ffplay/paplay/pw-play)"
  else
    log "  ✗ no audio player (ffplay/paplay) ← MISSING"; ok=1
  fi
  [ "$ok" = 0 ] || { err "system dependencies missing; install them and retry"; return 1; }

  # 2) TTS (tts-speak skill): at least one backend
  local tts_found=0 b
  for b in edge-tts piper espeak-ng; do
    have "$b" && { log "  ✓ TTS backend: $b"; tts_found=1; }
  done
  [ "$tts_found" = 1 ] || err "  ✗ no TTS backend — bash skill/tts-speak/scripts/setup-voice.sh"

  # 3) Python STT environment (project venv + faster-whisper)
  if [ ! -x "$VENV/bin/python" ]; then
    log "  ⋯ creating venv in .venv-stt…"
    python3 -m venv "$VENV"
  fi
  log "  ⋯ installing faster-whisper (first time only)…"
  "$VENV/bin/pip" install --quiet --upgrade pip faster-whisper \
    || { err "failed installing faster-whisper"; return 1; }
  log "  ✓ faster-whisper $("$VENV/bin/python" -c 'import faster_whisper; print(faster_whisper.__version__)')"

  # 4) STT model (downloads to ~/.cache/huggingface if missing)
  log "  ⋯ downloading/validating whisper model '$ADA_STT_MODEL'…"
  "$VENV/bin/python" - "$ADA_STT_MODEL" <<'EOF' || { err "failed preparing the STT model"; return 1; }
import sys
from faster_whisper import WhisperModel
WhisperModel(sys.argv[1], device="cpu", compute_type="int8")
print("  ✓ STT model ready")
EOF

  # 5) Microphone: test recording + level (with retry: the device may be
  #    busy with another recording in progress → transient error)
  log "  ⋯ microphone test (2 s) on $ADA_ALSA_DEV…"
  local f="$ADA_STATE/mic-test.raw" peak intento
  local mic_ok=0
  for intento in 1 2 3; do
    if arecord -q -D "$ADA_ALSA_DEV" -f S16_LE -r 16000 -c 1 -t raw -d 2 "$f" 2>/dev/null; then
      mic_ok=1
      break
    fi
    [ "$intento" -lt 3 ] && { log "  ⋯ arecord failed; retrying in 2 s…"; sleep 2; }
  done
  if [ "$mic_ok" = 1 ]; then
    peak="$(python3 -c '
import sys
data = open(sys.argv[1], "rb").read()
import array
a = array.array("h"); a.frombytes(data[: len(data) // 2 * 2])
print(max((abs(x) for x in a), default=0))
' "$f")"
    if [ "$peak" -gt 50 ]; then
      log "  ✓ microphone picks up signal (peak=$peak)"
    else
      log "  ⚠ peak=$peak — signal too low: try another device (arecord -l) via ADA_ALSA_DEV in .env"
    fi
    rm -f "$f"
  else
    err "  ✗ arecord failed with '$ADA_ALSA_DEV' — list devices: arecord -l"
    ok=1
  fi

  # 6) OpenCode: service
  if opencode --version >/dev/null 2>&1; then
    log "  ✓ opencode $(opencode --version 2>/dev/null)"
  else
    log "  ✗ opencode does not work"; ok=1
  fi

  if [ "$ok" = 0 ]; then
    log ""
    log "=== All set. Run:  ada   (or: ada ask \"hello\") ==="
  else
    return 1
  fi
}

cmd_status() {
  sync_opencode_config
  log "=== ada status ==="
  log "project:     $ADA_HOME"
  if [ -n "${ADA_PROVIDER_URL:-}" ]; then
    local key_note="(no api key)"
    [ -n "${ADA_API_KEY:-}" ] && key_note="(with api key)"
    log "provider:     ${ADA_PROVIDER_NAME:-ada} → $ADA_PROVIDER_URL $key_note"
  else
    log "provider:     (the one from opencode's global config)"
  fi
  log "model:       $(resolve_model_ref)"
  log "config:      .opencode/opencode.json (generated from .env on every run)"
  local sid
  sid="$(current_session)"
  if [ -n "$sid" ]; then
    log "session:      $sid"
    log "              resume manually: open 'opencode' in $ADA_HOME and pick \"$ADA_TITLE\""
  else
    log "session:      (none — will be created with the first message)"
  fi
  if [ -x "$VENV/bin/python" ]; then
    log "stt:         .venv-stt ✓ (model: $ADA_STT_MODEL, language: $ADA_STT_LANG)"
  else
    log "stt:         ✗ not installed — run: ada setup"
  fi
  log "mic:         $ADA_ALSA_DEV"
  log "tts:         backend=$ADA_TTS_BACKEND  (tts-speak skill)"
  log "auto-approve: $ADA_AUTO (1 = --auto in opencode run)"
}

cmd_new() {
  rm -f "$SESSION_FILE"
  log "New session: it will be created with the next message."
  log "Previous sessions remain in this directory's history (opencode TUI)."
}

cmd_mic_test() {
  have arecord || { err "arecord not available (alsa-utils)"; return 1; }
  local f
  f="$(mktemp "$ADA_STATE/mictest-XXXXXX.raw")"
  log "Recording 6 s on $ADA_ALSA_DEV…"
  log "After the beep, say something at normal volume (like in a conversation)."
  beep 880
  if ! arecord -q -D "$ADA_ALSA_DEV" -f S16_LE -r 16000 -c 1 -t raw -d 6 "$f" 2>/dev/null; then
    err "arecord failed with '$ADA_ALSA_DEV' — list devices: arecord -l"
    rm -f "$f"
    return 1
  fi
  python3 - "$f" <<'EOF'
import array
import sys

data = open(sys.argv[1], "rb").read()
a = array.array("h")
a.frombytes(data[: len(data) // 2 * 2])
hop = 8000  # 0.5 s at 16 kHz
print(f"{'window':>12} {'rms':>7} {'peak':>7}")
for i in range(0, len(a) - hop + 1, hop):
    chunk = a[i:i + hop]
    rms = (sum(x * x for x in chunk) / len(chunk)) ** 0.5
    print(f"{i/16000:5.1f}-{(i+hop)/16000:4.1f}s {rms:7.0f} {max(abs(x) for x in chunk):7d}")
EOF
  rm -f "$f"
  cat <<'EOF'

How to read this:
- The first windows (silence) ≈ ambient noise.
- The windows where you speak show the rms of your voice.
- Detection threshold = max(6 × noise, ADA_VAD_FLOOR): it must stay ABOVE the
  noise and BELOW the rms of your softest voice.
- Not detecting your voice? Lower ADA_VAD_FLOOR in .env.
- False positives (noises triggering the recording)? Raise it.
EOF
}

main() {
  local cmd="${1:-talk}"
  [ $# -gt 0 ] && shift || true
  case "$cmd" in
    talk)            cmd_talk "$@" ;;
    ask)             cmd_ask "$@" ;;
    setup)           cmd_setup "$@" ;;
    status)          cmd_status "$@" ;;
    new)             cmd_new "$@" ;;
    mic-test)        cmd_mic_test "$@" ;;
    help|-h|--help)  usage ;;
    *)               err "unknown command: $cmd"; usage >&2; exit 1 ;;
  esac
}

main "$@"
