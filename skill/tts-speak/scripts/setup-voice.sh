#!/usr/bin/env bash
#
# setup-voice.sh — one-shot voice setup (tts-speak skill).
# Idempotent: can be re-run; skips everything already installed/downloaded.
#
# What it installs/checks:
#   1. pipx       (apt, if missing) + `pipx ensurepath`
#   2. edge-tts   (pipx; ONLINE MS neural voices — requires network)
#   3. piper-tts  (pipx; 100% local neural TTS, fork OHF-Voice/piper1-gpl)
#   4. Spanish voice model into ~/.local/share/piper-voices/
#      (default es_ES-sharvard-medium, ~63 MB, 2 speakers: 0=male,
#       1=female → speak.sh uses --speaker 1, female voice by default;
#       alternative es_ES-davefx-medium, 1 speaker).
#      Download via the fork's OFFICIAL helper (piper_tts.download_voices,
#      which fetches .onnx + .onnx.json and skips what already exists) with
#      a curl fallback (URLs verified with curl -sI → 200).
#   5. espeak-ng  (apt, last-resort backend; best-effort)
#   6. Smoke test: piper synthesis (local) and edge-tts (requires network).
#
# Usage:
#   bash setup-voice.sh [voice]
#     voice: piper model to download (default es_ES-sharvard-medium;
#            alternative es_ES-davefx-medium)
#
# Environment variables:
#   TTS_VOICE_DIR  models directory (default ~/.local/share/piper-voices)

set -euo pipefail

# HOME may be missing in minimal environments; derive it if needed.
if [ -z "${HOME:-}" ]; then
  HOME="$(getent passwd "$(id -u)" 2>/dev/null | cut -d: -f6 || true)"
fi
: "${HOME:=/tmp}"

VOICE="${1:-${TTS_VOICE:-es_ES-sharvard-medium}}"
VOICE_DIR="${TTS_VOICE_DIR:-$HOME/.local/share/piper-voices}"
HF_BASE="https://huggingface.co/rhasspy/piper-voices/resolve/main"

say() { printf '== %s\n' "$*"; }
err() { printf 'setup-voice: %s\n' "$*" >&2; }

# 0. python3 (required by pipx and piper-tts; requires_python >= 3.9).
if ! command -v python3 >/dev/null 2>&1; then
  err "python3 is missing (sudo apt install python3)"
  exit 1
fi

# 1. pipx
if ! command -v pipx >/dev/null 2>&1; then
  say "installing pipx (apt)"
  if command -v sudo >/dev/null 2>&1; then
    sudo apt-get update -qq
    sudo apt-get install -y pipx
  else
    apt-get update -qq
    apt-get install -y pipx
  fi
fi
if ! command -v pipx >/dev/null 2>&1; then
  err "could not install pipx"
  exit 1
fi
# Idempotent: adds ~/.local/bin to the shells' PATH if missing.
pipx ensurepath >/dev/null 2>&1 || true
export PATH="$HOME/.local/bin:$PATH"

# 2. edge-tts (preferred online backend)
if command -v edge-tts >/dev/null 2>&1; then
  say "edge-tts already installed ($(edge-tts --version 2>/dev/null || echo '?'))"
else
  say "installing edge-tts (pipx)"
  pipx install edge-tts
fi

# 3. piper-tts (local backend)
if command -v piper >/dev/null 2>&1 || [ -x "$HOME/.local/bin/piper" ]; then
  say "piper already installed"
else
  say "installing piper-tts (pipx; PyPI: piper-tts, fork OHF-Voice/piper1-gpl)"
  pipx install piper-tts
fi

# 4. Piper voice model (official helper → curl fallback)
onnx="$VOICE_DIR/$VOICE.onnx"
json="$VOICE_DIR/$VOICE.onnx.json"
if [ -s "$onnx" ] && [ -s "$json" ]; then
  say "voice $VOICE already present in $VOICE_DIR"
else
  mkdir -p "$VOICE_DIR"
  ok=0
  # 4a. Fork's official helper: the module lives in the pipx venv, not in the
  #     system python3 → it is invoked with the venv's python. Downloads
  #     .onnx + .onnx.json and skips files that already exist (idempotent).
  venvs="$(pipx environment --value PIPX_LOCAL_VENVS 2>/dev/null || true)"
  venvs="${venvs:-$HOME/.local/share/pipx/venvs}"
  vpy="$venvs/piper-tts/bin/python"
  if [ -x "$vpy" ]; then
    say "downloading $VOICE with the official helper (piper_tts.download_voices)"
    if "$vpy" -m piper_tts.download_voices "$VOICE" --download-dir "$VOICE_DIR"; then
      ok=1
    else
      err "the official helper failed; trying curl"
    fi
  fi
  # 4b. curl fallback — rhasspy/piper-voices repo structure verified with
  #     curl -sI (200 passing through the CDN redirect):
  #     .../resolve/main/es/es_ES/<name>/medium/es_ES-<name>-medium.onnx[.json]
  if [ "$ok" -eq 0 ] && [ ! -s "$onnx" ]; then
    say "downloading $VOICE with curl (fallback)"
    family="${VOICE%%_*}"        # es
    rest="${VOICE#*_}"           # ES-sharvard-medium
    region="${rest%%-*}"         # ES
    rest2="${rest#*-}"           # sharvard-medium
    vname="${rest2%%-*}"         # sharvard
    quality="${rest2#*-}"        # medium
    base="$HF_BASE/$family/${family}_$region/$vname/$quality/$VOICE"
    for ext in .onnx .onnx.json; do
      if [ ! -s "$VOICE_DIR/$VOICE$ext" ]; then
        curl -fL --retry 3 --connect-timeout 20 \
          -o "$VOICE_DIR/$VOICE$ext.part" "$base$ext?download=true"
        mv "$VOICE_DIR/$VOICE$ext.part" "$VOICE_DIR/$VOICE$ext"
      fi
    done
  fi
fi
if [ ! -s "$onnx" ] || [ ! -s "$json" ]; then
  err "could not download voice $VOICE into $VOICE_DIR"
  exit 1
fi
say "voice ready: $onnx"

# 5. espeak-ng (last resort)
if command -v espeak-ng >/dev/null 2>&1; then
  say "espeak-ng already installed"
else
  say "installing espeak-ng (apt; last-resort backend)"
  if command -v sudo >/dev/null 2>&1; then
    sudo apt-get install -y espeak-ng \
      || err "could not install espeak-ng (not critical if edge-tts/piper work)"
  else
    apt-get install -y espeak-ng \
      || err "could not install espeak-ng (not critical if edge-tts/piper work)"
  fi
fi

# 6. Smoke test (synthesis; playback is optional and non-fatal)
say "smoke test"
tmp_wav="$(mktemp --suffix=.wav)"
tmp_mp3="$(mktemp --suffix=.mp3)"
trap 'rm -f "$tmp_wav" "$tmp_mp3"' EXIT

piper_bin=""
if command -v piper >/dev/null 2>&1; then
  piper_bin="$(command -v piper)"
elif [ -x "$HOME/.local/bin/piper" ]; then
  piper_bin="$HOME/.local/bin/piper"
fi
if [ -n "$piper_bin" ]; then
  spk_args=()
  case "$VOICE" in
    *sharvard*) spk_args=(--speaker 1) ;;  # female (default voice)
  esac
  # Text via stdin (form verified in src/piper_tts/__main__.py: without
  # positional args, piper reads stdin line by line).
  if printf '%s\n' "Hola, prueba de voz local con piper." | \
       "$piper_bin" -m "$onnx" --data-dir "$VOICE_DIR" -f "$tmp_wav" "${spk_args[@]}"; then
    say "piper: synthesis OK ($(wc -c < "$tmp_wav") bytes, speaker ${spk_args[1]:-0})"
    if command -v aplay >/dev/null 2>&1; then
      aplay -q "$tmp_wav" || true
    fi
  else
    err "piper synthesis failed"
  fi
fi

if command -v edge-tts >/dev/null 2>&1; then
  say "edge-tts: synthesizing with es-ES-XimenaNeural (requires network)"
  if edge-tts --voice es-ES-XimenaNeural --no-progress \
       --text "Hola, prueba de voz neuronal en la nube." \
       --write-media "$tmp_mp3"; then
    say "edge-tts: synthesis OK ($(wc -c < "$tmp_mp3") bytes)"
    if command -v ffplay >/dev/null 2>&1; then
      ffplay -nodisp -autoexit -loglevel quiet "$tmp_mp3" || true
    fi
  else
    err "edge-tts synthesis failed (no network? piper works offline)"
  fi
fi

SELF_DIR="${0%/*}"
if [ "$SELF_DIR" = "$0" ]; then SELF_DIR="."; fi
say "all set. Try it with:"
say "  bash $SELF_DIR/speak.sh 'Hello, this is your assistant speaking.'"