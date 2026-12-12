---
name: tts-speak
description: "Speak by voice with TTS in the language of the text (automatic detection): Microsoft online neural voices (edge-tts; es-ES-XimenaNeural by default, equivalent female voice for en/fr/de/it/pt/ca), 100% local neural piper (es_ES-sharvard-medium, speaker 1 = female) and espeak-ng as a last resort. Use it when the user explicitly asks for speech/vocal output; NEVER speak unless asked (automatic read-aloud of session answers is handled by the ada-voice plugin)."
---

# Speak by voice (TTS)

The agent can read text aloud on the user's machine. Default voice: a pleasant
**female** voice → `es-ES-XimenaNeural` (edge-tts). espeak-ng (robotic) is only
a last resort.

**Language:** text is read **in the language it is written in**. With
`--lang auto` (default), `speak.sh` detects the language of the text and picks
the matching voice on each backend (see §"Text language").

## When to use it

- The user **explicitly** asks for speech / vocal output
  ("read it aloud", "say it out loud", "vocal output").
- The automatic OpenCode voice plugin (`ada-voice`) reuses `scripts/speak.sh`
  (single backend entry point; see §Design).

**Do NOT speak unless asked.** Automatic read-aloud of final session answers
is handled by the `ada-voice` plugin; everything else is on demand.

## Backends and voices

| Backend | Quality | Offline | Default voice | Notes |
|---|---|---|---|---|
| `edge` | Best (MS neural) | **No** (requires network) | the one for the detected language (§Language table); Spanish: `es-ES-XimenaNeural` (female) | Documented alternative: `es-ES-ElviraNeural`. Listing: `edge-tts --list-voices` |
| `piper` | Good (neural) | **Yes, 100%** | local model of the detected language (`ll_CC-*.onnx`); Spanish: `es_ES-sharvard-medium` speaker **1** (female; 0=male) | If there is no model for the language, piper is skipped (auto falls through to espeak). Spanish alternative: `es_ES-davefx-medium` |
| `espeak` | Robotic | Yes | variant of the detected language (`es`, `en`, `fr`…) | Last resort; list with `espeak-ng --voices` |

Detection order with `--backend auto`: **edge → piper → espeak** (quality
first; edge requires network at synthesis time). To prefer **offline**
(piper first), see §"Change the default order".

## Text language (automatic detection)

Text is read **in the language it is written in**. With `--lang auto`
(default), `speak.sh` detects the language with a function-word heuristic
(distinctive words ×2, shared words ×1; no external dependencies) and picks
the voice:

| Language | edge (Neural, female) | espeak | piper (local model) |
|---|---|---|---|
| Spanish (es) | `es-ES-XimenaNeural` | `es` | `es_ES-*` (sharvard, speaker 1) |
| English (en) | `en-US-JennyNeural` | `en` | `en_US-*` / `en_GB-*` if present |
| French (fr) | `fr-FR-YvetteNeural` | `fr` | `fr_FR-*` if present |
| German (de) | `de-DE-TanjaNeural` | `de` | `de_DE-*` if present |
| Italian (it) | `it-IT-ElsaNeural` | `it` | `it_IT-*` if present |
| Portuguese (pt) | `pt-BR-FranciscaNeural` | `pt` | `pt_BR-*` / `pt_PT-*` if present |
| Catalan (ca) | `ca-ES-JoanaNeural` | `ca` | `ca_*` if present |

Details:

- Tie or text with no detectable words → **Spanish** (fallback). Mixed text →
  the language with more function words wins.
- `--lang es|en|fr|de|it|pt|ca` forces a language (also accepts `es-ES`,
  `en-US`, `pt-BR`…; the base code is taken). `--lang auto` = detect.
- **An explicit `--voice` always wins** over detection.
- Only the Spanish piper model is installed by default; for other languages
  download the model (e.g. `bash setup-voice.sh en_US-lessac-medium`) or let
  auto use edge/espeak.
- Environment variable `TTS_LANG`: default language (equivalent to `--lang`).

## How to invoke it

Script path (relative to the repo root; the skill may be outside the cwd):

```sh
skill/tts-speak/scripts/speak.sh
```

```sh
# Short / conversational text (foreground; voice comes out immediately):
speak.sh 'The backup finished. Should I check the open issues?'

# Via stdin (comfortable for text with quotes / line breaks):
echo "long text here" | speak.sh

# LONG texts → in background (do not block the session waiting for it):
#   with the OpenCode shell tool: background=true, or
nohup speak.sh "$(cat report.txt)" >/dev/null 2>&1 &

# Voices, speed and language:
speak.sh --voice es-ES-ElviraNeural 'Voice comparison.'
speak.sh --voice es_ES-davefx-medium 'Local only, no network.'   # piper
speak.sh --speed 1.2 'A bit faster.'
speak.sh --lang en 'The backup finished. Shall I check the logs?'  # forced language
# (without --lang, the language is detected from the text and the matching
#  voice is chosen)

# List available voices (local piper + edge/espeak):
speak.sh --list-voices
```

### `speak.sh` options

| Option | Values | Default |
|---|---|---|
| `--backend` | `auto\|edge\|piper\|espeak` | `auto` |
| `--lang` | `auto\|es\|en\|fr\|de\|it\|pt\|ca` (accepts `es-ES`, `en-US`…) | `auto` (detected from the text) |
| `--voice` | per backend (table above) | the one for the detected language (§Language) |
| `--speaker` | integer (piper only; sharvard: 0=male, 1=female) | `1` for sharvard models |
| `--speed` | decimal multiplier (>1 = faster) | `1.0` |
| `--list-voices` | — | — |

Environment variables: `TTS_LANG` (default language, default `auto`),
`TTS_VOICE_DIR` (piper models dir, default `~/.local/share/piper-voices`),
`TTS_EDGE_VOICE` (default edge voice), `TTS_PLAYER` (force player).

Playback: mp3 (edge) → `ffplay -nodisp -autoexit` (aplay does not support
mp3); wav (piper/espeak) → `aplay` (fallback paplay/pw-play/ffplay).

### Exit codes

`0` ok · `1` usage error · `2` no backend/voice available (prints install
commands) · `3` synthesis or playback failure.

## Setup (one time, idempotent)

```sh
bash skill/tts-speak/scripts/setup-voice.sh
```

The script installs (skipping whatever already exists): `pipx` +
`pipx ensurepath`, `edge-tts` and `piper-tts` (both via pipx), the
`es_ES-sharvard-medium` model (~63 MB) in `~/.local/share/piper-voices/`
through the **fork's official helper** (`piper_tts.download_voices`, downloads
`.onnx` + `.onnx.json`; curl fallback with verified URLs), `espeak-ng` (apt)
and a smoke test that synthesizes and plays a short phrase with piper and
edge-tts.

Manual alternative (without the script):

```sh
sudo apt install -y pipx espeak-ng        # if missing
pipx install edge-tts
pipx install piper-tts
pipx runapp piper-tts 2>/dev/null || true # the helper goes with the venv's python:
~/.local/share/pipx/venvs/piper-tts/bin/python -m piper_tts.download_voices \
  es_ES-sharvard-medium --download-dir ~/.local/share/piper-voices
```

To download the alternative voice: `bash setup-voice.sh es_ES-davefx-medium`.

## Compare voices (demos)

```sh
edge-tts --list-voices | grep '^es-'      # MS Spanish voices (requires network)
speak.sh --voice es-ES-ElviraNeural 'Hola, soy Elvira.'
speak.sh --voice es-ES-XimenaNeural 'Hola, soy Ximena.'
speak.sh --backend piper --speaker 0 'Male speaker (sharvard).'
speak.sh --backend piper --speaker 1 'Female speaker (sharvard).'
```

## Change the default order (piper-first, offline)

In `scripts/speak.sh`, function `resolve_backend()`, the block marked with
`>>>`: swap the `try_backend edge` / `try_backend piper` lines to try piper
before edge. It can also be set per run with `--backend piper` (no script
changes).

## Design: speak.sh is the single backend

`scripts/speak.sh` concentrates ALL voice logic (backend detection, voices,
synthesis, playback, temp files). The automatic OpenCode voice plugin
(`ada-voice`) reuses this script: it only builds the text and calls
`speak.sh` — no TTS logic inside the plugin.

## Technical notes (verified)

- **PyPI**: package `piper-tts` 1.9.1, `requires_python >= 3.9`; manylinux
  x86_64 wheel (~35 MB) that includes onnxruntime and the embedded espeak-ng
  phonemizer (piper does NOT need the system espeak-ng); console scripts
  `piper` and `piper-tts` (fork's setup.py).
- **piper CLI** (fork's `src/piper_tts/__main__.py`): `-m` model (path or
  name, resolved with `--data-dir`), `-f out.wav` (`-` = stdout; the
  maintained fork DOES support stdout), text via **stdin** when there are no
  positional args, `--length-scale` (speed; there is no `--speed`),
  `--speaker`, `--volume`, `--sentence-silence`, `-i/--input-file`.
- **Official voices helper**: `python -m piper_tts.download_voices <voice>
  --download-dir <dir>` — downloads `.onnx` + `.onnx.json`, skips files that
  already exist (idempotent), `--force-redownload`; source URLs:
  `rhasspy/piper-voices` `resolve/main`.
- **HF URLs verified with `curl -sI`** (200 after the CDN 302/307 redirect;
  also valid with the `v1.0.0` tag):
  `.../resolve/main/es/es_ES/davefx/medium/es_ES-davefx-medium.onnx[.json]`
  and `.../es/es_ES/sharvard/medium/es_ES-sharvard-medium.onnx[.json]`.
- **sharvard-medium**: 2 speakers, 0=male, 1=female (rhasspy/piper-voices
  MODEL_CARD); default voice is female → speaker 1.
- **edge-tts** (installed via pipx in `~/.local/bin`): flags verified with
  `--help`: `--voice`, `--text`/`--file`, `--write-media` (MP3),
  `--rate '+N%'`, `--pitch`, `--volume`, `--list-voices`, `--no-progress`.
- **espeak-ng** 1.51: `espeak-ng -v es -s <wpm 80-450, default 175> -w
  out.wav -- "text"`; `--voices=es` lists voices.
- **Language detection**: function-word heuristic in `detect_lang()` (strong
  list ×2 / weak list ×1; normalizes case and accents). Verified with 13
  phrases (es/en/fr/de/it/pt/ca + mixed + no words → es fallback). The edge
  voices in the §Language table and the espeak variants (`es en fr de it pt
  ca`) were tested one by one. Piper only has the Spanish model installed:
  with another language, `--backend piper` gives a clear error (rc=2) and
  auto mode falls to espeak.