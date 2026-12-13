# Ada — talk to OpenCode by voice

> Voice assistant for the OpenCode agent: **you speak, Ada listens, Ada answers by voice** — and works on whatever you ask inside an OpenCode session that is always resumable by hand.

Named after Ada Lovelace, the first programmer in history.

## Features

- **Hands-free voice loop**: automatic voice activity detection (VAD) — talk naturally, press nothing; recording stops by itself after a few seconds of silence.
- **100% local speech-to-text**: faster-whisper on CPU; your audio never leaves the machine.
- **Multilingual text-to-speech**: answers are read aloud **in the language they are written in** (es/en/fr/de/it/pt/ca) with automatic language detection — or in a forced language (`ADA_VOICE_LANG`). TTS backends: edge-tts (neural, online), piper (100% local) and espeak-ng (last resort).
- **Spoken summaries**: the model compresses each answer into a short spoken reply instead of reading the whole result (the full answer stays in the session). Disable with `ADA_SPEAK_SUMMARY=0`.
- **Interim progress voice**: while the agent works, Ada speaks a brief note per step with **the agent's own narration** between tool calls — the model compresses it into one short spoken sentence (no paths, no code: "B2g running, hands off the bench" … "They finished, now I compare phases"), never the raw commands — so you hear the steps advancing, not only the final answer. Throttled (max one note every `ADA_INTERIM_INTERVAL` s). Disable with `ADA_INTERIM_SPEAK=0`.
- **Persistent, resumable sessions**: everything Ada does stays in an OpenCode session you can reopen by hand at any time.
- **Voice mode in any project**: a global OpenCode plugin (`/ada`) adds continuous voice to any TUI session.
- **Optional wake word**: forward only the utterances that contain it.
- **One command, no GUI**: a single `ada` CLI plus an idempotent installer.

## How it works

```
┌─────────────┐  arecord   ┌──────────────────┐   text     ┌─────────────────────────┐
│ Mic (DMIC)  │───────────▶│ faster-whisper   │───────────▶│ OpenCode session        │
│ plughw:0,6  │ auto VAD   │ (local STT, es,  │            │ opencode run --session  │
│             │ no keys    │ CPU int8)        │            │ (configurable model)    │
└─────────────┘            └──────────────────┘            └───────────┬─────────────┘
                                                                       │ answer
                                                                       ▼
┌─────────────┐   ffplay   ┌──────────────────┐            ┌────────────────────────┐
│ Speakers    │◀───────────│ tts-speak skill  │◀───────────│ markdown cleanup +     │
│             │            │ (Ximena/edge-tts)│  speakable │ char limit             │
└─────────────┘            └──────────────────┘  text      │ (scripts/speakable.py) │
                                                           └────────────────────────┘
```

1. **Input**: Ada listens continuously (energy VAD calibrated against ambient noise): when it detects your voice it records, and stops after a few seconds of silence → local transcription with faster-whisper (the audio never leaves the machine).
2. **Agent**: the text is sent to the persistent OpenCode session (`opencode run --session`). The agent can use tools and work on whatever you ask.
3. **Output**: while the agent works, a **brief progress note** is spoken per step with the agent's narration between tool calls (so you hear it advancing); then the final answer is **summarized by the model** into a short spoken reply (the full answer stays in the session), cleaned of markdown (code, tables, links…) and read aloud through the `tts-speak` skill. The voice follows the language of the text (or `ADA_VOICE_LANG` forces one). Set `ADA_SPEAK_SUMMARY=0` to read the full (truncated) answer, or `ADA_INTERIM_SPEAK=0` to skip the interim notes.

### Sessions: everything stays in OpenCode

Every `ada` run always talks to the same session (id stored in `.ada/session-id`). To resume the work by hand: open `opencode` in this directory and pick the session from the list. `ada new` starts a fresh session; the previous ones are not lost.

## Requirements

- Linux with ALSA (tested on Ubuntu 24.04, Wayland)
- A microphone and speakers
- Python 3 with venv support (for the local STT)
- [OpenCode](https://opencode.ai) v2.x
- A TTS backend — the installer sets one up for you: edge-tts (needs network), piper (offline) or espeak-ng

## Installation

```sh
git clone https://github.com/raul-ortega/ada.git
cd ada
bash install.sh
```

The installer is idempotent (safe to re-run) and leaves everything ready:

- system dependencies (alsa-utils, python3-venv)
- TTS backend (edge-tts + piper + Spanish voice, via `skill/tts-speak/scripts/setup-voice.sh`)
- STT (`.venv-stt` venv + faster-whisper + model, via `ada setup`)
- the `ada-voice` plugin linked into `~/.config/opencode/plugins/ada-voice`
- the `ada` command in `~/.local/bin/`

If you had opencode TUIs open, **restart them completely**: the server part of the plugin hot-reloads on file changes, but the TUI part only loads at startup (`/reload` is not enough for it). The log (`.ada/plugin-ada-voice.log`) shows a version stamp (`loaded (v…)`) so you can check which code each process runs.

## Usage

```sh
ada               # interactive voice loop (auto VAD: just talk)
ada ask "text"    # one-off command without microphone (also read aloud)
ada setup         # (re)install the STT environment + check dependencies
ada status        # session, provider, model, dependencies
ada mic-test      # measure mic levels (noise vs. your voice) for calibration
ada new           # start a new OpenCode session
ada help          # help
```

`ada` works in its own session; when it creates a new one it opens it automatically in a terminal tab (`ADA_OPEN_TUI=0` to disable). If your PATH does not include `~/.local/bin`, use `./ada` or add the link.

## Configuration (`.env`)

Source of truth for the configuration (see `.env.example`). `ada` reads it on every run and syncs provider/model into the local opencode config (`.opencode/opencode.json`, generated and gitignored — it contains the api key). `.env` takes precedence over shell environment variables.

```sh
cp .env.example .env   # and edit (install.sh already created it for you)
```

Main keys:

| Variable | Default | What it does |
|---|---|---|
| `ADA_PROVIDER_URL` | (empty) | URL of an **OpenAI-compatible** provider (e.g. `http://server:8082/v1`). If set, `ada` declares it as a local provider in `.opencode/opencode.json`. Empty → the one from the global config is used. |
| `ADA_PROVIDER_NAME` | `ada` | Name of the local provider. |
| `ADA_API_KEY` | (empty) | Optional api key (only if the server requires it). |
| `ADA_MODEL` | `strata-3060/qwen4-35b-a3b-q4_k_xl_kvq4-3060` | With your own provider: bare model id. Without it: full `provider/model` reference. |
| `ADA_ALSA_DEV` | `plughw:0,6` | Recording device (`arecord -l`). |
| `ADA_STT_MODEL` | `small` | faster-whisper model (`tiny`\|`base`\|`small`\|`medium`\|`large-v3`). |
| `ADA_STT_LANG` | `es` | STT language (`auto` = auto-detection). |
| `ADA_MAX_REC` | `60` | Max seconds per recording. |
| `ADA_VAD` | `1` | `1` = automatic voice detection (VAD); `0` = press-ENTER mode. |
| `ADA_SILENCE` | `3` | Seconds of silence that close your utterance (VAD). |
| `ADA_VAD_FLOOR` | `150` | Floor of the detection threshold (rms). Calibrate it with `ada mic-test`. |
| `ADA_VAD_THRESHOLD` | (empty) | Fixed RMS threshold (overrides auto-calibration). |
| `ADA_WAKE_WORD` | (empty) | If set (e.g. `ada` or `hey ada`), only utterances containing it are sent to the agent; the rest is ignored. |
| `ADA_SAVE_AUDIO` | `0` | `1` = save every capture in `.ada/capturas/` (STT debugging). |
| `ADA_VOICE_AUTO_SPEAK` | `0` | Automatic voice in the TUI (global `ada-voice` plugin): `1` reads aloud the answers of the active session. The first voice use turns it on automatically. |
| `ADA_VOICE_DRY_RUN` | `0` | `1` = the plugin does not play audio; it records in `.ada/plugin-ada-voice.log` what it would have read. |
| `ADA_MAX_SPEAK` | `1200` | Max characters read aloud. |
| `ADA_SPEAK_SUMMARY` | `1` | `1` = summarize the reply with the model before reading it; `0` = read the full (truncated) reply. |
| `ADA_INTERIM_SPEAK` | `1` | `1` = brief spoken note per step with the agent's narration between tool calls (the model compresses it into one short sentence without paths/code; local trim as fallback); `0` = only the final answer. |
| `ADA_INTERIM_INTERVAL` | `10` | Minimum seconds between two interim progress notes (throttle). |
| `ADA_INTERIM_MODEL_WAIT` | `10` | Seconds to wait for a note's model summary before the local fallback. |
| `ADA_VOICE_LANG` | (empty) | Force the spoken language (`es`\|`en`\|`fr`\|`de`\|`it`\|`pt`\|`ca`). Empty = detect from each text (can misdetect on short texts). Applied to interim notes, the final summary and `speak.sh` itself. |
| `ADA_TTS_BACKEND` | `auto` | `auto`\|`edge`\|`piper`\|`espeak`. |
| `ADA_AUTO` | `1` | `1` → `--auto` in `opencode run` (the agent runs tools without asking approval). |
| `ADA_TITLE` | `Ada (voz)` | Session title. |
| `ADA_OPEN_TUI` | `1` | `1` = when creating a new session, open it in a terminal tab (`opencode -s`). |

## Voice in the TUI (`ada-voice` plugin)

On top of `ada`'s voice loop, the project ships a global OpenCode plugin that loads in **every** opencode instance, in any project:

- **Voice mode (`/ada on` / `/ada off`; a bare `/ada` also turns it on)**: continuous voice in the active TUI session — you record via microphone (auto VAD), it is transcribed locally and sent to that session; then it listens again for the next command without typing anything. A **busy flag** (`.ada/voice-busy.json`) keeps Ada from listening to herself: every sound she makes (the answer being read aloud, interim progress notes, her own `tts-speak` calls) marks it, and the voice loop waits before recording and CUTS any recording that starts while she is speaking (the audio is discarded, never sent). As a second line of defence, an **echo guard** never sends the same transcript twice within 2 minutes.
- **Read-aloud (output)**: when the active session finishes its turn, a short **model summary** of the final answer is read through the same channel as `ada` (the full answer stays in the session); the voice follows the language of the text. `ADA_SPEAK_SUMMARY=0` reads the full answer instead.
- **Interim progress voice (output)**: while the turn runs, a brief note per step with the agent's narration between tool calls is spoken (the model compresses it into one short sentence — no paths, no code — with a local trim as fallback), throttled to one note every `ADA_INTERIM_INTERVAL` s and only for the focused session. `ADA_INTERIM_SPEAK=0` disables it.
- **Voice focus**: only the session you are working on is read aloud. Without a recorded focus, all are read.
- It skips `ada`'s own voice session (to avoid speaking twice) and child sessions (subagents). If a new answer arrives while one is being read, the previous one is cut.
- **Locating the ada project**: the plugin is installed as a symlink into the repo and finds it automatically (scripts, `.env`, log). If you move or copy the plugin elsewhere, set `ADA_VOICE_HOME=/path/to/ada`.
- Diagnostics in `.ada/plugin-ada-voice.log` (each part logs a version stamp on load); test without sound with `ADA_VOICE_DRY_RUN=1`.

## TTS (`tts-speak` skill)

Backends in quality order: **edge-tts** (online, neural), **piper** (100% local, neural), **espeak-ng** (last resort). The language of the text is detected automatically and the matching voice is chosen (es/en/fr/de/it/pt/ca). Full details in `skill/tts-speak/SKILL.md`. One-shot install: `bash skill/tts-speak/scripts/setup-voice.sh`.

## Project layout

```
ada/
├── ada                    ← single CLI (bash): talk/ask/setup/status/new
├── install.sh             ← one-shot idempotent install (deps+TTS+STT+plugin+links)
├── .env.example           ← config template (copy to .env)
├── LICENSE                ← MIT license
├── plugin/
│   └── ada-voice/         ← OpenCode plugin (global): /ada + read-aloud
│       ├── index.js       ← server part (events → TTS of the focused session)
│       └── tui.js         ← TUI part (/ada command: record+STT+send; voice focus)
├── scripts/
│   ├── stt.py             ← faster-whisper: raw 16 kHz PCM → text
│   ├── vad.py             ← energy VAD: detects voice, stops on silence
│   ├── wake.py            ← wake-word filter (ADA_WAKE_WORD)
│   ├── oc-parse.py        ← parses the JSONL of `opencode run` (last step)
│   ├── oc-interim.py      ← CLI watcher: speaks interim notes from the agent's narration (JSONL stream)
│   ├── speakable.py       ← markdown → speakable text + size limit
│   ├── spoken-summary.py  ← reply → short spoken summary (model, local fallback; final + interim styles)
│   └── interim-note.py    ← step narration + language → brief spoken note (shared by CLI + plugin)
├── skill/
│   └── tts-speak/         ← multilingual TTS: speak.sh (edge/piper/espeak) + setup-voice.sh
├── .opencode/             ← local config generated from .env (gitignored)
├── .ada/                  ← runtime state (session-id, voice focus; gitignored)
└── .venv-stt/             ← Python venv for STT (created by `ada setup`)
```

## Known limitations

- **Single microphone**: the ALSA DMIC allows only ONE capture process at a time. Do not run two `ada` (or a recorder) simultaneously: the second process would get no data. The VAD detects it, reports it and retries, but the solution is not to share the mic.

## Roadmap

- [x] TTS (`tts-speak` skill, 3 backends)
- [x] Local STT (faster-whisper, CPU int8)
- [x] Injection into an OpenCode session
- [x] Single CLI (`ada`) + `.env` configuration
- [x] Automatic VAD (no key presses)
- [x] Automatic voice on every TUI answer (`ada-voice` plugin)
- [x] Multilingual TTS (language detection + per-language voices)
- [x] Spoken summaries (the model compresses each answer before reading it)
- [x] Interim progress voice (model-summarized note of the agent's narration per step)
- [x] Wake word
- [ ] Long-running tasks asynchronously (Ada keeps working while you keep talking)
- [ ] Shortcuts/hotkeys under Wayland
- [ ] Desktop launcher app (deferred)

## Contributing

Bug reports, feature requests and pull requests are welcome:

1. Fork the repository and create a branch from `development`.
2. Make your changes — the code is plain bash, JavaScript and Python, with no build step.
3. Keep user-facing messages (logs, errors, toasts, help) in **English**; the spoken output keeps following the language of the text (unless `ADA_VOICE_LANG` forces one).
4. Open a pull request against `development`.

Quick sanity checks before submitting: `bash -n` on the shell scripts, `node --check` on the plugin files, and `ada status` running cleanly.

## License

MIT — see [LICENSE](LICENSE).