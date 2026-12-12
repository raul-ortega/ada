#!/usr/bin/env bash
#
# install.sh — Ada voice assistant: single-step installation.
#
# Idempotent: can be re-run as many times as needed; skips everything
# already installed and leaves the system in the correct state.
#
# What it does:
#   1. System dependencies (alsa-utils: arecord/aplay; python3-venv).
#   2. Creates .env from .env.example if missing (ADA_VOICE_AUTO_SPEAK=0 by
#      default; the first voice use turns it on to 1 automatically).
#   3. TTS backend (tts-speak skill): edge-tts, piper + Spanish voice and
#      espeak-ng as last resort (via setup-voice.sh, idempotent).
#   4. STT: .venv-stt venv + faster-whisper + whisper model (via `ada setup`).
#   5. ada-voice plugin: links plugin/ada-voice/ into
#      ~/.config/opencode/plugins/ada-voice (symlink) → voice works in any
#      OpenCode session of any project (/ada in the TUI).
#   6. Links the `ada` command in ~/.local/bin/.
#
# Usage: bash install.sh
set -euo pipefail

ADA_HOME="$(cd -- "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")" && pwd)"
cd "$ADA_HOME"

log() { printf '%s\n' "$*"; }
err() { printf 'install: %s\n' "$*" >&2; }
have() { command -v "$1" >/dev/null 2>&1; }

apt_install() {  # best effort: apt-get with sudo if it exists
  have apt-get || return 1
  if have sudo; then
    sudo apt-get update -qq && sudo apt-get install -y "$@"
  else
    apt-get update -qq && apt-get install -y "$@"
  fi
}

tts_ok=1
stt_ok=1

log "=== Ada — installation ==="

# ---------------------------------------------------------------------------
# 0) opencode (the base of everything; not auto-installed)
# ---------------------------------------------------------------------------
if ! have opencode; then
  err "opencode is missing: install it first (see https://opencode.ai/docs) and retry"
  exit 1
fi
log "  ✓ opencode ($(opencode --version 2>/dev/null || echo '?'))"

# ---------------------------------------------------------------------------
# 1) System dependencies
# ---------------------------------------------------------------------------
need_alsa=0
have arecord || need_alsa=1
have aplay || need_alsa=1
if [ "$need_alsa" = 1 ]; then
  log "  ⋯ installing alsa-utils (arecord/aplay)…"
  apt_install alsa-utils || err "could not install alsa-utils; install it manually"
fi
have arecord && log "  ✓ arecord"
have aplay && log "  ✓ aplay"

if ! python3 -m venv --help >/dev/null 2>&1; then
  log "  ⋯ installing python3-venv…"
  apt_install python3-venv python3-full || err "could not install python3-venv"
fi
have python3 && log "  ✓ python3"

# Audio player (best-effort: speak.sh looks for ffplay/paplay/pw-play)
if ! have ffplay && ! have paplay && ! have pw-play; then
  err "  ✗ no audio player (ffplay/paplay/pw-play) — install one"
fi

# ---------------------------------------------------------------------------
# 2) .env (user configuration; never overwritten if it already exists)
# ---------------------------------------------------------------------------
if [ ! -f "$ADA_HOME/.env" ]; then
  cp "$ADA_HOME/.env.example" "$ADA_HOME/.env"
  log "  ✓ .env created from .env.example (ADA_VOICE_AUTO_SPEAK=0 by default)"
else
  log "  ✓ .env already exists (left untouched)"
fi

# ---------------------------------------------------------------------------
# 3) TTS backend (tts-speak skill)
# ---------------------------------------------------------------------------
log "  ⋯ TTS backend (setup-voice.sh; idempotent, may take a while the first time)…"
if bash "$ADA_HOME/skill/tts-speak/scripts/setup-voice.sh"; then
  log "  ✓ TTS ready"
else
  err "  ✗ TTS installation failed (retry: bash skill/tts-speak/scripts/setup-voice.sh)"
  tts_ok=0
fi

# ---------------------------------------------------------------------------
# 4) STT (venv + faster-whisper + model) — reuses `ada setup`
# ---------------------------------------------------------------------------
log "  ⋯ STT (venv .venv-stt + faster-whisper + model; idempotent)…"
if "$ADA_HOME/ada" setup; then
  log "  ✓ STT ready"
else
  err "  ✗ STT installation failed (retry: ./ada setup)"
  stt_ok=0
fi

# ---------------------------------------------------------------------------
# 5) ada-voice plugin → ~/.config/opencode/plugins/ (symlink to the repo)
# ---------------------------------------------------------------------------
PLUGINS_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/opencode/plugins"
mkdir -p "$PLUGINS_DIR"
target="$PLUGINS_DIR/ada-voice"
src="$ADA_HOME/plugin/ada-voice"
[ -f "$src/index.js" ] && [ -f "$src/tui.js" ] || { err "$src/{index,tui}.js missing"; exit 1; }

if [ -L "$target" ]; then
  ln -sfn "$src" "$target"
  log "  ✓ ada-voice plugin re-linked → $target"
elif [ -e "$target" ]; then
  # The previous copy is stored OUTSIDE the plugins directory: if it stays
  # inside, opencode loads it as a duplicate plugin.
  bakdir="$HOME/.local/share/ada-voice/backups"
  mkdir -p "$bakdir"
  bak="$bakdir/ada-voice.bak-$(date +%Y%m%d-%H%M%S)"
  mv "$target" "$bak"
  ln -s "$src" "$target"
  log "  ✓ ada-voice plugin installed → $target (previous copy moved to $bak)"
else
  ln -s "$src" "$target"
  log "  ✓ ada-voice plugin installed → $target (symlink to the repo)"
fi

# ---------------------------------------------------------------------------
# 6) `ada` command in ~/.local/bin/
# ---------------------------------------------------------------------------
mkdir -p "$HOME/.local/bin"
ln -sfn "$ADA_HOME/ada" "$HOME/.local/bin/ada"
log "  ✓ ada command → $HOME/.local/bin/ada"
case ":$PATH:" in
  *":$HOME/.local/bin:"*) ;;
  *) err "  note: $HOME/.local/bin is not in this shell's PATH" ;;
esac

# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------
log ""
log "=== installation complete ==="
[ "$tts_ok" = 1 ] && [ "$stt_ok" = 1 ] || err "some steps failed; review the messages above"
log "Usage:"
log "  - In ANY opencode session (TUI): /ada on → continuous voice mode"
log "    (you talk without typing; stop it with /ada off). Only the active"
log "    (focused) session is read aloud."
log "  - In a terminal: ada → voice loop with its own session (it opens"
log "    automatically in a new tab when created)."
log "  - ADA_VOICE_AUTO_SPEAK defaults to 0; the first voice use"
log "    (/ada or ada) turns it on to 1 in .env."
log "  - If you had opencode TUIs open during the installation, restart them"
log "    (or use /reload) so they load the plugin."
