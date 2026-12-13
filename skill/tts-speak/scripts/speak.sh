#!/usr/bin/env bash
#
# speak.sh — local/online TTS for the ada project (tts-speak skill).
#
# Backends (preference order with --backend auto):
#   1. edge    Microsoft neural voices (ONLINE, requires network).
#              Best quality. Default voice: es-ES-XimenaNeural (female;
#              alternative es-ES-ElviraNeural).
#   2. piper   100% local neural TTS (PyPI piper-tts, fork OHF-Voice/piper1-gpl).
#              Default voice: es_ES-sharvard-medium (2 speakers:
#              0=male, 1=female → --speaker 1 by default, female voice).
#              Alternative: es_ES-davefx-medium (1 speaker, gender not stated
#              in its MODEL_CARD).
#   3. espeak  Formant synthesis, robotic, LAST RESORT (espeak-ng package).
#
#   >>> To prioritize OFFLINE (piper before edge), invert the order of the
#   >>> `try_backend edge` / `try_backend piper` lines in resolve_backend().
#
# SINGLE entry point of the voice backend: the automatic OpenCode voice plugin
# reuses this script (no TTS logic anywhere else).
#
# Language: with --lang auto (default) the text language is detected with a
# function-word heuristic (no external dependencies) and the voice of that
# language is chosen on each backend:
#   edge:   es→es-ES-XimenaNeural  en→en-US-JennyNeural     fr→fr-FR-YvetteNeural
#           de→de-DE-TanjaNeural   it→it-IT-ElsaNeural      pt→pt-BR-FranciscaNeural
#           ca→ca-ES-JoanaNeural   (all female voices)
#   espeak: homologous variant (es, en, fr, de, it, pt, ca)
#   piper:  local model of the language (ll_CC-*.onnx) if it exists; otherwise
#           the backend falls to the next one in the auto order (e.g. espeak)
# --lang forces a language (accepts es-ES, en-US, pt-BR...); an explicit
# --voice always wins over detection. Tie or text with no detectable words
# → Spanish (fallback).
#
# Usage:
#   speak.sh [options] [text...]         # text as arguments
#   echo "text" | speak.sh [options]     # text via stdin
#
# Options:
#   --backend auto|edge|piper|espeak       backend (default: auto)
#   --lang auto|es|en|fr|de|it|pt|ca       language (default: auto = detected
#                                          from the text)
#   --voice NAME                         voice (per backend; default: the one
#                                          of the detected language; without
#                                          detection: edge es-ES-XimenaNeural,
#                                          piper es_ES-sharvard-medium, espeak 'es')
#   --speaker N                            piper speaker (sharvard: 0=male,
#                                          1=female; default 1 for sharvard)
#   --speed N                              speed multiplier, decimal
#                                          (default 1.0; >1 = faster)
#   --list-voices                          list available voices/models and exit
#   -h, --help                             this help
#
# Environment variables:
#   TTS_LANG      default language (default: auto; overridden by --lang).
#                 When auto and unset, ADA_VOICE_LANG from <ADA_ROOT>/.env
#                 (the ada project) is used as the default language.
#   TTS_VOICE_DIR   piper .onnx models directory
#                   (default: ~/.local/share/piper-voices)
#   TTS_EDGE_VOICE  default edge voice (overridden by --voice)
#   TTS_PLAYER      force the player (e.g. ffplay); otherwise automatic
#                   detection: mp3→ffplay, wav→aplay/paplay/pw-play/ffplay
#   ADA_VOICE_BUSY_FILE  busy-flag path (default <ada>/.ada/voice-busy.json);
#                   while playing, speak.sh marks it (heartbeat + short ttl) so
#                   the ada voice loop does not LISTEN to its own voice. It
#                   never overwrites/removes the plugin's mark (token match).
#                   Set to an empty value to disable the flag entirely.
#   TTS_FLAG_TTL    busy-flag staleness in ms (default 15000)
#
# Exit codes: 0 ok | 1 usage error | 2 no backend/voice available |
#             3 synthesis or playback failure

set -euo pipefail

# HOME may be missing in minimal environments (env -i); derive it if needed.
if [ -z "${HOME:-}" ]; then
  HOME="$(getent passwd "$(id -u)" 2>/dev/null | cut -d: -f6 || true)"
fi
: "${HOME:=/tmp}"

# pipx puts 'edge-tts'/'piper' in ~/.local/bin, which may NOT be in the PATH
# of non-interactive shells (agents).
PATH="$HOME/.local/bin:$PATH"

SCRIPT_DIR="${BASH_SOURCE[0]%/*}"
if [ "$SCRIPT_DIR" = "${BASH_SOURCE[0]}" ]; then SCRIPT_DIR="."; fi
VOICE_DIR="${TTS_VOICE_DIR:-$HOME/.local/share/piper-voices}"
EDGE_VOICE_DEFAULT="${TTS_EDGE_VOICE:-es-ES-XimenaNeural}"

backend="auto"
lang="${TTS_LANG:-auto}"
voice=""
speaker=""
speed="1.0"
do_list=0

chosen=""
piper_bin=""
piper_model=""
tmp_in=""
tmp_out=""

err() { printf 'speak.sh: %s\n' "$*" >&2; }

# ---------------------------------------------------------------------------
# Busy flag (shared with the ada voice plugin, .ada/voice-busy.json): while
# ada makes sound the TUI voice loop must not LISTEN (it would capture her
# own voice and answer itself). The plugin marks the flag when it reads the
# final answer; speak.sh marks it for every OTHER speech (the agent's own
# tts-speak calls, interim progress notes, the `ada` CLI), so any sound ada
# makes blocks the microphone. Rules:
#   - marks only when no fresh flag exists (never overwrites the plugin's);
#   - heartbeats while playing, with a short ttl: a killed speak.sh leaves
#     the flag stale within seconds instead of blocking listening for minutes;
#   - releases only its OWN mark (token match): never removes the plugin's.
# ---------------------------------------------------------------------------
ADA_ROOT=""
if [ "$SCRIPT_DIR" != "." ]; then
  ADA_ROOT="$(cd "$SCRIPT_DIR/../../.." 2>/dev/null && pwd || true)"
fi
# Explicit ADA_VOICE_BUSY_FILE wins (an empty value disables the flag);
# otherwise derive it from the repo location (skill/tts-speak/scripts → ada).
if [ -n "${ADA_VOICE_BUSY_FILE+set}" ]; then
  FLAG_FILE="$ADA_VOICE_BUSY_FILE"
elif [ -n "$ADA_ROOT" ]; then
  FLAG_FILE="$ADA_ROOT/.ada/voice-busy.json"
else
  FLAG_FILE=""
fi
FLAG_TOKEN=""          # our mark (negative PID: never equals the plugin counter)
FLAG_TTL_MS="${TTS_FLAG_TTL:-15000}"   # stale after this long without heartbeat

# Default language when neither --lang nor TTS_LANG is given: ADA_VOICE_LANG
# from <ADA_ROOT>/.env — ada's configured voice language (e.g. to avoid
# misdetecting Portuguese on short Spanish notes). An explicit --lang (or the
# TTS_LANG env var) still wins.
if [ "$lang" = "auto" ] && [ -n "$ADA_ROOT" ] && [ -f "$ADA_ROOT/.env" ]; then
  _vl="$(sed -n 's/^[[:space:]]*ADA_VOICE_LANG=//p' "$ADA_ROOT/.env" | tail -1)"
  _vl="$(printf '%s' "$_vl" | tr -d "\"'" | tr '[:upper:]' '[:lower:]')"
  _vl="${_vl%%[!a-z]*}"          # keep only the leading letters (es-ES → es)
  case "$_vl" in
    es|en|fr|de|it|pt|ca) lang="$_vl" ;;
  esac
fi

flag_now_ms() {
  local ns
  ns="$(date +%s%3N 2>/dev/null || true)"
  case "$ns" in
    *[!0-9]*) ns="$(( $(date +%s 2>/dev/null || echo 0) * 1000 ))" ;;
  esac
  printf '%s' "$ns"
}

flag_is_fresh() {
  # true if a fresh flag exists (someone is speaking): plugin marks carry no
  # ttl (3-minute window, the TUI's default); ours carry the short ttl.
  if [ -z "$FLAG_FILE" ] || [ ! -f "$FLAG_FILE" ]; then
    return 1
  fi
  awk -v now="$(flag_now_ms)" '
    {
      ts = 0; ttl = 0
      if (match($0, /"ts":[0-9]+/)) ts = substr($0, RSTART + 5, RLENGTH - 5) + 0
      if (match($0, /"ttl":[0-9]+/)) ttl = substr($0, RSTART + 6, RLENGTH - 6) + 0
      if (ts <= 0) exit 1
      if (ttl <= 0) ttl = 180000
      exit (now - ts <= ttl) ? 0 : 1
    }' "$FLAG_FILE" 2>/dev/null
}

flag_write() {
  if [ -z "$FLAG_FILE" ]; then
    return 0
  fi
  mkdir -p "$(dirname "$FLAG_FILE")" 2>/dev/null || true
  local tmpf="$FLAG_FILE.tmp.$$"
  if printf '{"ts":%s,"token":%s,"src":"tts","ttl":%s}\n' \
      "$(flag_now_ms)" "$FLAG_TOKEN" "$FLAG_TTL_MS" > "$tmpf" 2>/dev/null; then
    mv -f "$tmpf" "$FLAG_FILE" 2>/dev/null || rm -f "$tmpf" 2>/dev/null || true
  else
    rm -f "$tmpf" 2>/dev/null || true
  fi
  return 0
}

flag_mark() {
  if [ -z "$FLAG_FILE" ]; then
    return 0
  fi
  if flag_is_fresh; then
    return 0 # someone else's fresh mark (the plugin's): do not touch it
  fi
  FLAG_TOKEN="-$$" # negative: never equal to the plugin's positive counter
  flag_write
  return 0
}

flag_write_own() {
  # heartbeat: refresh ts only while OUR mark is still the one in the file
  if [ -z "$FLAG_TOKEN" ]; then
    return 0
  fi
  if grep -q "\"token\":$FLAG_TOKEN[,}]" "$FLAG_FILE" 2>/dev/null; then
    flag_write
  fi
  return 0
}

flag_release() {
  # remove the flag ONLY if it is ours (token match): the plugin's mark is
  # removed by the plugin itself when its read ends.
  if [ -z "$FLAG_TOKEN" ]; then
    return 0
  fi
  if grep -q "\"token\":$FLAG_TOKEN[,}]" "$FLAG_FILE" 2>/dev/null; then
    rm -f "$FLAG_FILE" 2>/dev/null || true
  fi
  return 0
}

usage() {
  cat <<'EOF'
Usage: speak.sh [options] [text...]   (or text via stdin)

Options:
  --backend auto|edge|piper|espeak   backend (default: auto = edge→piper→espeak)
  --lang auto|es|en|fr|de|it|pt|ca   text language (default: auto = detected
                                     from the text; accepts es-ES, en-US,
                                     pt-BR...). An explicit --voice wins.
  --voice NAME                       voice per backend (default: the one for
                                     the detected language):
                                        edge:   es-ES-XimenaNeural, en-US-JennyNeural,
                                                fr-FR-YvetteNeural, de-DE-TanjaNeural,
                                                it-IT-ElsaNeural, pt-BR-FranciscaNeural,
                                                ca-ES-JoanaNeural, ...
                                        piper:  local model of that language (ll_CC-*.onnx)
                                        espeak: es, en, fr, de, it, pt, ca, ...
  --speaker N                        piper speaker (sharvard: 0=male, 1=female)
  --speed N                          speed multiplier (default 1.0)
  --list-voices                      list available voices/models and exit
  -h, --help                         this help

Examples:
  speak.sh 'Backup completed.'
  speak.sh --lang en 'The backup finished successfully.'
  echo "long text" | speak.sh --speed 1.2
  speak.sh --backend piper --voice es_ES-davefx-medium 'Local only, no network.'
  speak.sh --list-voices
EOF
}

# ---------------------------------------------------------------------------
# Voice/backend detection (builtins + command -v + globs only: the
# "no backend" error branch works even with an empty PATH).
# ---------------------------------------------------------------------------

voice_kind() {  # echoes: edge | piper | espeak | '' (no explicit voice)
  # Careful: MS voices end in "Neural" WITHOUT a hyphen (es-ES-XimenaNeural).
  case "$1" in
    '')       printf '' ;;
    *Neural)  printf 'edge' ;;
    *_*-*-*)  printf 'piper' ;;
    *)        printf 'espeak' ;;
  esac
}

# ---------------------------------------------------------------------------
# Text language: heuristic detection + per-language voices
# ---------------------------------------------------------------------------

# Function words per language, in two lists:
#   S (strong): distinctive of that language → count ×2
#   W (weak):   shared with other languages → count ×1
# (lowercase and accent-free: the text is normalized first). The language
# with more points wins; tie or text with no detectable words → Spanish.
detect_lang() {  # $1: text → language code (es|en|fr|de|it|pt|ca)
  printf '%s\n' "$1" \
    | LC_ALL=C.UTF-8 tr '[:upper:]' '[:lower:]' \
    | LC_ALL=C.UTF-8 sed -e 's/[áàâä]/a/g; s/[éèêë]/e/g; s/[íìîï]/i/g; s/[óòôö]/o/g; s/[úùûü]/u/g; s/ñ/n/g; s/ç/c/g; s/ø/o/g; s/å/a/g; s/ÿ/y/g' \
    | LC_ALL=C.UTF-8 awk '
      function add(map, str,   n, i, a) {
        n = split(str, a, " ")
        for (i = 1; i <= n; i++) map[a[i]] = 1
      }
      BEGIN {
        add(ES_S, "los las muy pero porque esto ese esa eso cada tambien ahora gracias buenas dias")
        add(ES_W, "de la el un una por para con sin sobre entre cuando donde ser son esta estamos estan yo tu su mis tus mas hay fue todo todos hola")
        add(EN,   "the of and to in that have it for not on with he you do at this but his by from they we her she or an will my one all would there their what so up out if about who get which go me when make can like time just him know take people into year your good some could them see other than then now look only come over think also back after use two how our work first well way even new want because any these give day most us is are was were been being has had did does am hello thanks thank please sorry i")
        add(FR_S, "est sont ne pas plus pour avec dans sur sous vers chez bonjour merci oui non comme tout tous toute toutes etre avoir fait je tu elle nous vous ils elles du au aux")
        add(FR_W, "le la les un une")
        add(DE,   "der die das den dem des und ist sind war waren ich du er sie es wir ihr nicht ein eine einer auch mit auf fur zum zur im am um hallo danke bitte")
        add(IT_S, "dello della delle dei degli sono questo questa quello quella molto anche chi dove quando perche vorrei volevo posso puoi deve bisogna credo penso ancora gia piu quindi abbiamo stato stata nei negli sulle sopra dentro fuori non")
        add(IT_W, "il lo gli le i un uno una ma per e che")
        add(PT_S, "nao voce isso essa esse muito tambem obrigado um uma os as do da dos das")
        add(PT_W, "de que com por para ele ela eles nos o")
        add(CA_S, "els seu seva dels nosaltres vostre adeu gracies quatre cinc sis vuit dotze amb")
        add(CA_W, "el la un una que per com hola")
      }
      {
        for (i = 1; i <= NF; i++) {
          w = $i
          if (w in ES_S) s_es += 2; else if (w in ES_W) s_es++
          if (w in EN)   s_en++
          if (w in FR_S) s_fr += 2; else if (w in FR_W) s_fr++
          if (w in DE)   s_de++
          if (w in IT_S) s_it += 2; else if (w in IT_W) s_it++
          if (w in PT_S) s_pt += 2; else if (w in PT_W) s_pt++
          if (w in CA_S) s_ca += 2; else if (w in CA_W) s_ca++
        }
      }
      END {
        lang[1] = "es"; sc[1] = s_es + 0
        lang[2] = "ca"; sc[2] = s_ca + 0
        lang[3] = "pt"; sc[3] = s_pt + 0
        lang[4] = "fr"; sc[4] = s_fr + 0
        lang[5] = "it"; sc[5] = s_it + 0
        lang[6] = "de"; sc[6] = s_de + 0
        lang[7] = "en"; sc[7] = s_en + 0
        best = lang[1]; bv = sc[1]
        for (i = 2; i <= 7; i++)
          if (sc[i] > bv) { bv = sc[i]; best = lang[i] }
        if (bv == 0) best = "es"   # text with no detectable words → fallback
        print best
      }'
}

edge_voice_for_lang() {  # $1: language → Microsoft Neural voice (female)
  case "$1" in
    es) printf 'es-ES-XimenaNeural\n' ;;
    en) printf 'en-US-JennyNeural\n' ;;
    fr) printf 'fr-FR-YvetteNeural\n' ;;
    de) printf 'de-DE-TanjaNeural\n' ;;
    it) printf 'it-IT-ElsaNeural\n' ;;
    pt) printf 'pt-BR-FranciscaNeural\n' ;;
    ca) printf 'ca-ES-JoanaNeural\n' ;;
    *)  printf '%s\n' "$EDGE_VOICE_DEFAULT" ;;
  esac
}

espeak_variant_for_lang() {  # $1: language → espeak-ng variant
  case "$1" in
    es) printf 'es\n' ;;
    en) printf 'en\n' ;;
    fr) printf 'fr\n' ;;
    de) printf 'de\n' ;;
    it) printf 'it\n' ;;
    pt) printf 'pt\n' ;;
    ca) printf 'ca\n' ;;
    *)  printf 'es\n' ;;
  esac
}

find_edge() {
  command -v edge-tts >/dev/null 2>&1
}

find_piper_bin() {
  local c
  for c in piper piper-tts; do
    if command -v "$c" >/dev/null 2>&1; then
      command -v "$c"
      return 0
    fi
  done
  if [ -x "$HOME/.local/bin/piper" ]; then
    printf '%s\n' "$HOME/.local/bin/piper"
    return 0
  fi
  return 1
}

resolve_piper_model() {  # $1: piper voice name or path (may be empty)
  local name="$1" c v
  if [ -n "$name" ]; then
    if [ -f "$name" ]; then
      printf '%s\n' "$name"
      return 0
    fi
    c="$VOICE_DIR/$name.onnx"
    if [ -f "$c" ]; then
      printf '%s\n' "$c"
      return 0
    fi
    return 1
  fi
  # No explicit voice and a known language other than Spanish: require a
  # local model of THAT language (piper naming ll_CC-name-quality.onnx).
  # If it does not exist, piper is not available for this text → auto mode
  # moves to the next backend (e.g. espeak, which does have the language).
  if [ -n "$lang" ] && [ "$lang" != auto ] && [ "$lang" != es ]; then
    shopt -s nullglob
    local models=("$VOICE_DIR/${lang}_"*.onnx)
    shopt -u nullglob
    if [ "${#models[@]}" -gt 0 ]; then
      printf '%s\n' "${models[0]}"
      return 0
    fi
    return 1
  fi
  # Fallback (Spanish or unresolved language): sharvard (2 speakers, female =
  # speaker 1) → davefx → any model in the directory.
  for v in es_ES-sharvard-medium es_ES-davefx-medium; do
    if [ -f "$VOICE_DIR/$v.onnx" ]; then
      printf '%s\n' "$VOICE_DIR/$v.onnx"
      return 0
    fi
  done
  shopt -s nullglob
  local models=("$VOICE_DIR"/*.onnx)
  shopt -u nullglob
  if [ "${#models[@]}" -gt 0 ]; then
    printf '%s\n' "${models[0]}"
    return 0
  fi
  return 1
}

piper_speaker() {
  if [ -n "$speaker" ]; then
    printf '%s\n' "$speaker"
    return 0
  fi
  case "$piper_model" in
    *sharvard*) printf '1\n' ;;  # 0=male, 1=female (MODEL_CARD); female by default
    *)          printf '0\n' ;;
  esac
}

# ---------------------------------------------------------------------------
# Backend selection
# ---------------------------------------------------------------------------

try_backend() {  # $1: edge|piper|espeak — sets 'chosen' (+ piper vars) or returns 1
  case "$1" in
    edge)
      find_edge || return 1
      chosen=edge
      if [ -n "$voice" ] && [ "$(voice_kind "$voice")" != edge ]; then
        err "voice '$voice' is not an edge-tts voice; using '$(edge_voice_for_lang "$lang")'"
        voice="$(edge_voice_for_lang "$lang")"
      fi
      voice="${voice:-$(edge_voice_for_lang "$lang")}"
      ;;
    piper)
      piper_bin="$(find_piper_bin || true)"
      [ -n "$piper_bin" ] || return 1
      piper_model="$(resolve_piper_model "$voice" || true)"
      [ -n "$piper_model" ] || return 1
      chosen=piper
      ;;
    espeak)
      command -v espeak-ng >/dev/null 2>&1 || return 1
      chosen=espeak
      if [ -n "$voice" ] && [ "$(voice_kind "$voice")" != espeak ]; then
        err "voice '$voice' is not an espeak-ng voice; using the '$lang' language variant"
        voice=""
      fi
      voice="${voice:-$(espeak_variant_for_lang "$lang")}"
      ;;
  esac
}

die_no_backend() {
  err "no TTS backend available."
  err "  one-shot install (idempotent):  bash $SCRIPT_DIR/setup-voice.sh"
  err "  or manually:  sudo apt install -y pipx espeak-ng"
  err "               pipx install edge-tts && pipx install piper-tts"
  exit 2
}

resolve_backend() {
  local kind
  kind="$(voice_kind "$voice")"

  if [ "$backend" != auto ]; then
    case "$backend" in
      edge|piper|espeak) ;;
      *) err "invalid --backend: '$backend' (auto|edge|piper|espeak)"; exit 1 ;;
    esac
    if ! try_backend "$backend"; then
      # Explicit backend: no silent fallback, clear error.
      case "$backend" in
        edge)   err "edge-tts is not installed (pipx install edge-tts; requires network)" ;;
        piper)
          if [ -n "$(find_piper_bin || true)" ]; then
            if [ -n "$lang" ] && [ "$lang" != auto ] && [ "$lang" != es ]; then
              err "piper has no '$lang' language model in $VOICE_DIR"
              err "download one (e.g. en_US-lessac-medium: bash $SCRIPT_DIR/setup-voice.sh en_US-lessac-medium) or use --backend edge/espeak"
            else
              err "piper is installed but there is no voice model in $VOICE_DIR"
              err "download one: bash $SCRIPT_DIR/setup-voice.sh es_ES-sharvard-medium"
            fi
          else
            err "piper is not installed (bash $SCRIPT_DIR/setup-voice.sh)"
          fi
          ;;
        espeak) err "espeak-ng is not installed (sudo apt install espeak-ng)" ;;
      esac
      exit 2
    fi
    return 0
  fi

  # --backend auto
  # 1) If --voice implies a kind, try that backend first.
  if [ -n "$kind" ]; then
    if try_backend "$kind"; then
      return 0
    fi
    err "voice '$voice' looks like a $kind voice but the $kind backend is not available; trying others"
  fi
  # 2) Default order: edge (quality, online) → piper (local) → espeak (last resort).
  #    >>> To prioritize offline, swap the next two lines: <<<
  try_backend edge  && return 0
  try_backend piper && return 0
  try_backend espeak && return 0

  die_no_backend
}

# ---------------------------------------------------------------------------
# Voice listing
# ---------------------------------------------------------------------------

list_voices() {
  echo "== local piper models ($VOICE_DIR) =="
  if [ -d "$VOICE_DIR" ]; then
    local found=0
    local f
    shopt -s nullglob
    for f in "$VOICE_DIR"/*.onnx; do
      echo "  ${f##*/}"
      found=1
    done
    shopt -u nullglob
    if [ "$found" -eq 0 ]; then
      echo "  (empty — run scripts/setup-voice.sh)"
    fi
  else
    echo "  (directory does not exist — run scripts/setup-voice.sh)"
  fi
  echo
  echo "== edge-tts voices in the supported languages (requires network) =="
  if command -v edge-tts >/dev/null 2>&1; then
    edge-tts --list-voices 2>/dev/null \
      | grep -E '^(es-|en-US-|fr-FR-|de-DE-|it-IT-|pt-BR-|pt-PT-|ca-ES-)' \
      || echo "  (not available right now — no network?)"
  else
    echo "  edge-tts not installed (pipx install edge-tts)"
  fi
  echo
  echo "== piper: full downloadable list (official helper, requires network) =="
  echo "  <venv-pipx>/piper-tts/bin/python -m piper_tts.download_voices"
  echo "  e.g.: ... download_voices es_ES-sharvard-medium --download-dir $VOICE_DIR"
  echo
  if command -v espeak-ng >/dev/null 2>&1; then
    echo "== espeak-ng voices (Spanish; full list: espeak-ng --voices) =="
    espeak-ng --voices=es 2>/dev/null || echo "  (error listing)"
  else
    echo "  espeak-ng not installed"
  fi
}

# ---------------------------------------------------------------------------
# Synthesis and playback
# ---------------------------------------------------------------------------

edge_rate() {  # speed multiplier → --rate '+N%' / '-N%' (%+.0f rounds to the nearest integer)
  awk -v s="$speed" 'BEGIN { printf "%+.0f%%", (s-1)*100 }'
}

synthesize() {
  case "$chosen" in
    edge)
      printf '%s\n' "$text" > "$tmp_in"
      local args=( --voice "$voice" --file "$tmp_in" --write-media "$tmp_out" --no-progress )
      if [ "$speed" != "1.0" ]; then
        args+=( --rate "$(edge_rate)" )
      fi
      edge-tts "${args[@]}" \
        || { err "edge-tts synthesis failed (requires network; offline: --backend piper)"; exit 3; }
      ;;
    piper)
      local args=( -m "$piper_model" --data-dir "$VOICE_DIR" -f "$tmp_out" \
                   --speaker "$(piper_speaker)" )
      if [ "$speed" != "1.0" ]; then
        args+=( --length-scale "$(awk -v s="$speed" 'BEGIN { printf "%.4f", 1/s }')" )
      fi
      # Verified (src/piper_tts/__main__.py): without positional args, piper
      # reads the text from stdin, line by line.
      printf '%s\n' "$text" | "$piper_bin" "${args[@]}" \
        || { err "piper synthesis failed"; exit 3; }
      ;;
    espeak)
      local wpm
      wpm="$(awk -v s="$speed" 'BEGIN { w=175*s; if (w<80) w=80; if (w>450) w=450; printf "%d", w }')"
      espeak-ng -v "$voice" -s "$wpm" -w "$tmp_out" -- "$text" \
        || { err "espeak-ng synthesis failed"; exit 3; }
      ;;
  esac
}

play_output() {
  local player="" p
  local ext="${tmp_out##*.}"
  if [ -n "${TTS_PLAYER:-}" ]; then
    command -v "$TTS_PLAYER" >/dev/null 2>&1 \
      || { err "TTS_PLAYER not found: $TTS_PLAYER"; exit 3; }
    player="$TTS_PLAYER"
  elif [ "$ext" = "mp3" ]; then
    # aplay does NOT support mp3; ffplay does (wav too).
    command -v ffplay >/dev/null 2>&1 \
      || { err "no MP3 player available (ffplay missing; aplay does not support mp3)"; exit 3; }
    player=ffplay
  else
    for p in aplay paplay pw-play ffplay; do
      if command -v "$p" >/dev/null 2>&1; then
        player="$p"
        break
      fi
    done
    [ -n "$player" ] || { err "no audio player available (aplay/paplay/pw-play/ffplay)"; exit 3; }
  fi
  # Run the player in the background so the busy flag can be heartbeated
  # while it lives: a killed speak.sh must not leave the flag blocking the
  # microphone for long (the ttl goes stale seconds after the last beat).
  local -a play_cmd
  case "$player" in
    *ffplay)        play_cmd=(ffplay -nodisp -autoexit -loglevel quiet "$tmp_out") ;;
    *aplay|*paplay) play_cmd=("$player" -q "$tmp_out") ;;
    *)              play_cmd=("$player" "$tmp_out") ;;
  esac
  flag_mark
  "${play_cmd[@]}" &
  local player_pid=$!
  local prc=0
  # heartbeat every 5 s (in 1 s steps: short utterances add no visible delay)
  local beats=0
  while kill -0 "$player_pid" 2>/dev/null; do
    sleep 1
    beats=$((beats + 1))
    if [ $((beats % 5)) -eq 0 ]; then
      kill -0 "$player_pid" 2>/dev/null || break
      flag_write_own
    fi
  done
  wait "$player_pid" || prc=$?
  flag_release
  return "$prc"
}

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

main() {
  # Option parsing (shift consumes options; the rest stays as text).
  while [ $# -gt 0 ]; do
    case "$1" in
      --backend)
        [ $# -ge 2 ] || { err "--backend requires a value"; exit 1; }
        backend="$2"; shift 2 ;;
      --lang)
        [ $# -ge 2 ] || { err "--lang requires a value"; exit 1; }
        lang="$2"; shift 2 ;;
      --voice)
        [ $# -ge 2 ] || { err "--voice requires a value"; exit 1; }
        voice="$2"; shift 2 ;;
      --speaker)
        [ $# -ge 2 ] || { err "--speaker requires a value"; exit 1; }
        speaker="$2"; shift 2 ;;
      --speed)
        [ $# -ge 2 ] || { err "--speed requires a value"; exit 1; }
        speed="$2"; shift 2 ;;
      --list-voices) do_list=1; shift ;;
      -h|--help) usage; exit 0 ;;
      --) shift; break ;;
      -*) err "unknown option: $1"; exit 1 ;;
      *) break ;;
    esac
  done

  if [ "$do_list" -eq 1 ]; then
    list_voices
    exit 0
  fi

  # Text: arguments or stdin (global: used by synthesize()).
  if [ "$#" -gt 0 ]; then
    text="$*"
  elif [ ! -t 0 ]; then
    text="$(cat)"
  else
    text=""
  fi
  if [ -z "${text//[[:space:]]/}" ]; then
    err "missing text (as arguments or via stdin)"
    usage >&2
    exit 1
  fi

  # Language: normalize --lang/TTS_LANG (lowercase, no region: es-ES→es);
  # auto → detect from the text with the function-word heuristic.
  lang="$(printf '%s' "$lang" | LC_ALL=C.UTF-8 tr '[:upper:]' '[:lower:]')"
  lang="${lang%%-*}"
  case "$lang" in
    ''|auto) lang="auto" ;;
    es|en|fr|de|it|pt|ca) ;;
    *) err "invalid --lang: '$lang' (use auto|es|en|fr|de|it|pt|ca)"; exit 1 ;;
  esac
  if [ "$lang" = auto ]; then
    lang="$(detect_lang "$text")"
  fi

  # --speed syntax (full awk check further down, after the backend).
  case "$speed" in
    ''|*[!0-9.]*|*.*.*)
      err "--speed must be a decimal number, e.g. 1.0 (received: '$speed')"
      exit 1
      ;;
  esac

  resolve_backend

  if [ -n "$speaker" ] && [ "$chosen" != piper ]; then
    err "--speaker only applies to piper; ignored"
  fi

  # Positive speed (real number).
  if ! awk -v s="$speed" 'BEGIN { exit (s+0 > 0) ? 0 : 1 }' 2>/dev/null; then
    err "--speed must be a positive number (received: '$speed')"
    exit 1
  fi

  # Temp files (cleaned with trap).
  if [ "$chosen" = edge ]; then
    tmp_out="$(mktemp --suffix=.mp3)"
  else
    tmp_out="$(mktemp --suffix=.wav)"
  fi
  tmp_in="$(mktemp --suffix=.txt)"
  trap 'rm -f "$tmp_out" "$tmp_in"; flag_release' EXIT
  # Termination signals (the plugin cuts speech, the user interrupts the
  # turn): release our busy mark so the microphone unblocks right away.
  trap 'flag_release; exit 143' TERM
  trap 'flag_release; exit 130' INT

  if ! synthesize; then
    exit 3
  fi
  if ! play_output; then
    exit 3
  fi
}

main "$@"
