// ada-voice (server part, GLOBAL) — automatic voice for OpenCode sessions
// from ANY project (plugin in ~/.config/opencode/plugins/).
//
// When a session finishes its turn (session.execution.succeeded event),
// it reads aloud a short SUMMARY of the agent's final reply (the full reply
// stays in the session) using the same channel as `ada`:
// <ADA_HOME>/scripts/spoken-summary.py (model summary, local fallback) →
// <ADA_HOME>/scripts/speakable.py (strips markdown and trims) →
// <ADA_HOME>/skill/tts-speak/scripts/speak.sh (edge-tts Ximena → piper → espeak).
//
// While the turn runs, it also speaks a BRIEF interim note per step: the
// agent's own narration text between tool calls (session.text.ended), cleaned
// and trimmed to a couple of sentences ("B2g running, hands off the bench" …
// "They finished, now I compare phases") — what the agent is answering at
// each iteration, NOT the raw commands. A pending note is spoken when the
// stream proves the turn continues (session.tool.called at execution start) or
// after INTERIM_DELAY_MS of quiet stream (a long tool is running); the last
// text is the final answer and is discarded (the summary read covers it).
// Throttled (ADA_INTERIM_INTERVAL). Disable with ADA_INTERIM_SPEAK=0. The
// note text comes from <ADA_HOME>/scripts/interim-note.py (shared with the
// `ada` CLI watcher).
//
// ADA_HOME is the Ada project (source of scripts, .env and log): resolved
// with ADA_VOICE_HOME if set; otherwise auto-detected via the plugin
// symlink (~/.config/opencode/plugins/ada-voice → <repo>/plugin/ada-voice).
//
// Skipped:
//   - the `ada` voice session (ADA_TITLE, default "Ada (voz)"): the ada
//     loop itself speaks those (avoids double voice);
//   - child sessions (subagents);
//   - sessions that are not active: the TUI part records the voice focus
//     in .ada/voice-focus.json (the session the user works in) and only
//     that one is read; with no focus recorded, all are read;
//   - when ADA_VOICE_AUTO_SPEAK=0 in ADA_HOME's .env.
//
// Deduplication: the service runs setup() once per active location (all in
// the same process), so there are several subscriptions to the same event.
// State is shared via globalThis and only the first read of each turn is
// played (key: session + message id).
//
// Configuration (file <ADA_HOME>/.env, same keys as `ada`):
//   ADA_VOICE_AUTO_SPEAK  1/0 (default 0; enabled automatically on the
//                         first voice use: /ada in the TUI or running ada)
//   ADA_TITLE             session title to exclude (default "Ada (voz)")
//   ADA_MAX_SPEAK         max characters read (default 1200)
//   ADA_SPEAK_SUMMARY     1 = summarize the reply with the model before
//                         reading it (default 1; 0 = read the full reply)
//   ADA_INTERIM_SPEAK     1 = brief spoken note per step with the agent's
//                         narration between tool calls (default 1;
//                         0 = only the final answer)
//   ADA_INTERIM_INTERVAL  min seconds between two interim notes (default 10)
//   ADA_INTERIM_MODEL_WAIT  seconds to wait for a note's model summary
//                         (spoken-summary.py --style interim) before the
//                         local trim fallback (default 10)
//   ADA_VOICE_LANG        force the spoken language (es|en|fr|de|it|pt|ca);
//                         empty (default) = detect from the text. Applied to
//                         interim notes, the final summary and speak.sh
//                         (which also reads it from .env for its own calls)
//   ADA_TTS_BACKEND       auto|edge|piper|espeak (default auto)
//   ADA_VOICE_DRY_RUN     1 = don't play; log what would be read
//
// The server's stdout goes to /dev/null, so diagnostics are written to
// .ada/plugin-ada-voice.log.
//
// Notes on the opencode v2.4.4 API (empirically verified):
//   - the event payload comes in event.data (NOT event.properties);
//   - ctx.session.context({sessionID}) returns messages with `type`
//     ("user"/"assistant"/"idle") and the parts in `content`
//     ([{type:"reasoning"|"text", text}]);
//   - ctx.session.get({sessionID}) returns the session with `title`.

import {
  appendFileSync,
  existsSync,
  readFileSync,
  realpathSync,
  rmSync,
  statSync,
  writeFileSync,
} from "node:fs"
import { spawn } from "node:child_process"
import { dirname, join } from "node:path"
import { fileURLToPath } from "node:url"
import { Plugin } from "@opencode/plugin"

// Ada project: scripts, .env and log. Resolution order:
//   1. ADA_VOICE_HOME (explicit);
//   2. auto-detection: this file lives in <repo>/plugin/ada-voice/ and the
//      plugin is installed as a symlink (~/.config/opencode/plugins/ada-voice
//      → <repo>/plugin/ada-voice), so we resolve the link and go up two
//      levels; validated with a characteristic repo file;
//   3. last resort: original development location.
function resolveAdaHome() {
  if (process.env.ADA_VOICE_HOME) return process.env.ADA_VOICE_HOME
  try {
    const self = realpathSync(fileURLToPath(import.meta.url))
    const candidate = join(dirname(self), "..", "..")
    if (existsSync(join(candidate, "scripts", "speakable.py"))) return candidate
  } catch {
    /* broken symlink or unexpected layout → fallback */
  }
  return "/home/raul/Nextcloud/gitlab/ada"
}

const ADA_HOME = resolveAdaHome()

let LOG_FILE = null // set in setup

function log(msg) {
  const line = `${new Date().toISOString()} ${msg}`
  console.log(`ada-voice: ${msg}`)
  if (LOG_FILE) {
    try {
      appendFileSync(LOG_FILE, line + "\n")
    } catch {
      /* never fail because of the log */
    }
  }
}

// ---------------------------------------------------------------------------
// Configuration: project .env (simple KEY=value; # comments)
// ---------------------------------------------------------------------------

function readEnvFile(path) {
  const env = {}
  let txt
  try {
    txt = readFileSync(path, "utf8")
  } catch {
    return env // no .env → defaults
  }
  for (const line of txt.split("\n")) {
    if (line.trim().startsWith("#")) continue
    const m = line.match(/^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)\s*$/)
    if (!m) continue
    let v = m[2]
    if ((v.startsWith('"') && v.endsWith('"')) || (v.startsWith("'") && v.endsWith("'"))) {
      v = v.slice(1, -1)
    } else {
      v = v.replace(/\s+#.*$/, "") // inline comment (unquoted)
    }
    env[m[1]] = v
  }
  return env
}

// Mirror of ada's resolve_model_ref(): full "provider/model" reference. With a
// custom provider (ADA_PROVIDER_URL set), a bare model id gets the provider
// name prefixed; otherwise the value is used as-is (opencode global config).
function resolveModelRef(env) {
  let m = env.ADA_MODEL ?? "strata-3060/qwen4-35b-a3b-q4_k_xl_kvq4-3060"
  if (env.ADA_PROVIDER_URL && !m.includes("/")) {
    m = `${env.ADA_PROVIDER_NAME ?? "ada"}/${m}`
  }
  return m
}

function buildCfg(env) {
  return {
    // Default 0: automatic reading is enabled on the first voice use
    // (/ada in the TUI, or running ada), which writes ADA_VOICE_AUTO_SPEAK=1.
    autoSpeak: (env.ADA_VOICE_AUTO_SPEAK ?? "0") !== "0",
    skipTitle: env.ADA_TITLE ?? "Ada (voz)",
    maxSpeak: Number.parseInt(env.ADA_MAX_SPEAK ?? "1200", 10) || 1200,
    summarize: (env.ADA_SPEAK_SUMMARY ?? "1") !== "0",
    modelRef: resolveModelRef(env),
    // Interim progress notes: a brief spoken line per step with the agent's
    // narration between tool calls, so the user hears the steps advancing
    // (not only the final answer). The note language is detected from the
    // narration text itself (like the final summary).
    interimSpeak: (env.ADA_INTERIM_SPEAK ?? "1") !== "0",
    interimIntervalMs: (Number.parseInt(env.ADA_INTERIM_INTERVAL ?? "10", 10) || 10) * 1000,
    // How long to wait for the model summary of an interim note before the
    // local fallback (the note is spoken while a tool runs, so a few seconds
    // of wait are fine — the model version sounds much better).
    interimModelWaitMs: (Number.parseInt(env.ADA_INTERIM_MODEL_WAIT ?? "10", 10) || 10) * 1000,
    // Forced spoken language (ADA_VOICE_LANG): "" = detect from the text.
    voiceLang: normalizeVoiceLang(env.ADA_VOICE_LANG),
    backend: env.ADA_TTS_BACKEND || "auto",
    dryRun: env.ADA_VOICE_DRY_RUN === "1",
  }
}

// ADA_VOICE_LANG → a supported code (es|en|fr|de|it|pt|ca) or "" (auto/detect).
function normalizeVoiceLang(v) {
  const l = String(v ?? "").trim().toLowerCase().split("-")[0].split("_")[0]
  return ["es", "en", "fr", "de", "it", "pt", "ca"].includes(l) ? l : ""
}

// ---------------------------------------------------------------------------
// Playback: spoken-summary.py (model summary) → speakable.py (strips markdown)
// → speak.sh (synthesizes and plays)
// ---------------------------------------------------------------------------

// State shared between plugin instances via globalThis: the OpenCode service
// runs setup() once per location/instance in the same process, so there are
// N subscriptions to the same event. Without this shared state, each
// subscription would read the same reply and it would be heard several times
// (also, killCurrent() could not cut another instance's playback).
const G = (globalThis.__adaVoiceState ??= {
  current: null,    // { py, sh } of the playback in progress
  summary: null,    // spoken-summary.py child in progress (cut on a new answer)
  interim: null,    // { sh } of an interim progress note in progress
  reads: new Map(), // turn key → timestamp of the last read
  interimNoted: new Map(), // session:textKey → timestamp (dedup across subscriptions)
  lastInterim: new Map(), // sessionID → timestamp of the last interim note (throttle)
  interimPending: new Map(), // sessionID → { text, key, timer, sum } of a queued narration note
  interimGen: 0,    // bumped per note attempt: an in-flight model wait aborts if stale
  speakToken: 0,    // token of the playback marked in voice-busy.json
})
// Repairs preexisting state: an earlier version of the plugin (without a
// token) could have created this object and, since the service is a daemon
// that survives TUI restarts and hot reloads, the old object persists.
// Without this repair, `speakToken += 1` on undefined would give NaN and
// the playback flag would never be cleared (NaN !== NaN).
if (typeof G.speakToken !== "number" || !Number.isFinite(G.speakToken)) {
  G.speakToken = 0
}
// Same repair for the interim state: a daemon that predates these fields has
// a stale object without them (undefined.has would throw).
if (!(G.interimNoted instanceof Map)) G.interimNoted = new Map()
if (!(G.lastInterim instanceof Map)) G.lastInterim = new Map()
if (!(G.interimPending instanceof Map)) G.interimPending = new Map()
if (typeof G.interimGen !== "number" || !Number.isFinite(G.interimGen)) G.interimGen = 0

const READ_DEDUP_MS = 10_000 // window: a repeated identical read → ignored
const INTERIM_DEDUP_MS = 60_000 // window: the same narration text → one interim note
const INTERIM_DELAY_MS = 4_000 // quiet stream this long → speak the pending note
const VERSION = "2026-12-13.2" // build stamp, logged on load (diagnose what runs)

// Playback flag: the TUI part (voice loop) uses it to know while it is
// speaking and not listen again until it finishes (prevents the microphone
// from capturing the very answer being read aloud). TWO writers share it:
// this plugin (final-answer reads; marks carry a small positive token and
// NO ttl) and speak.sh itself (the agent's own tts-speak calls, interim
// notes: marks carry src "tts", a negative token and a short ttl +
// heartbeat). Each removes only its own mark (token match).
const BUSY_FILE = join(ADA_HOME, ".ada", "voice-busy.json")

function markSpeaking() {
  G.speakToken += 1
  try {
    writeFileSync(BUSY_FILE, JSON.stringify({ ts: Date.now(), token: G.speakToken }) + "\n")
  } catch {
    /* not fatal */
  }
  return G.speakToken
}

function unmarkSpeaking(token) {
  // Only skipped if there is a NEWER and valid mark. NaN is never equal to
  // itself: with contaminated state (previous versions without a token) we
  // must always clear, never block forever.
  if (Number.isFinite(token) && Number.isFinite(G.speakToken) && token !== G.speakToken) return
  try {
    // Remove only OUR mark: speak.sh writes its own flag (src "tts", a
    // negative token) for the agent's voice / interim notes and releases it
    // when it ends; removing it here would unblock the microphone while ada
    // is still speaking. A flag without a numeric token is legacy: remove.
    const d = JSON.parse(readFileSync(BUSY_FILE, "utf8"))
    if (d && typeof d.token === "number" && d.token !== token) return
  } catch {
    /* no flag: nothing to remove */
  }
  try {
    rmSync(BUSY_FILE, { force: true })
  } catch {
    /* already gone */
  }
}

// Kills speak.sh and its ENTIRE process group. speak.sh runs the audio
// player (ffplay/aplay/paplay/pw-play) as its own child: killing only the
// bash would leave the player ORPHANED, still playing and overlapping the
// next answer (heard as "duplicate"). That is why speak.sh is spawned with
// detached:true (leader of its own group) and the whole group is killed here.
function killTree(child) {
  if (child.exitCode !== null || child.signalCode !== null) return // already dead
  try {
    process.kill(-child.pid, "SIGTERM") // whole group: bash + player
  } catch {
    try {
      child.kill()
    } catch {
      /* already dead */
    }
    return
  }
  // Escalation in case the group ignores SIGTERM: after 2 s, SIGKILL.
  const t = setTimeout(() => {
    try {
      process.kill(-child.pid, "SIGKILL")
    } catch {
      /* already dead */
    }
  }, 2000)
  t.unref?.()
}

// Cuts an interim progress note in progress (a new answer, a new note or the
// plugin unload supersedes it). Interim notes do NOT mark the busy flag (they
// happen mid-turn, while the TUI voice loop is not recording), so cutting them
// is just killing the speak.sh process group.
function cutInterim() {
  const h = G.interim
  if (!h) return
  G.interim = null
  h.killed = true // intentional cut: not a failure
  killTree(h.sh)
}

function killCurrent() {
  const h = G.current
  if (h) {
    G.current = null
    h.killed = true // intentional cut: must not be logged as a failure
    log("cut the previous playback (new answer or plugin unloaded)")
    try {
      h.py.kill()
    } catch {
      /* already dead */
    }
    killTree(h.sh)
  }
  const s = G.summary
  if (s) {
    G.summary = null
    try {
      s.kill() // cut an in-progress summary (a newer answer supersedes it)
    } catch {
      /* already dead */
    }
  }
  cutInterim() // the final answer takes over: cut any interim note
}

// true if this turn (session+message) was already read within READ_DEDUP_MS.
function alreadyRead(key) {
  const now = Date.now()
  for (const [k, t] of G.reads) {
    if (now - t > READ_DEDUP_MS) G.reads.delete(k)
  }
  if (G.reads.has(key)) return true
  G.reads.set(key, now)
  return false
}

// ---------------------------------------------------------------------------
// Voice focus: the TUI part records the user's active session in
// .ada/voice-focus.json (when using /ada and when switching tabs). Only that
// session is read aloud; with no focus recorded, all are read (default).
// ---------------------------------------------------------------------------

const FOCUS_FILE = join(ADA_HOME, ".ada", "voice-focus.json")
let focusCache = { mtimeMs: -1, data: null }

function focusedSessionID() {
  let st
  try {
    st = statSync(FOCUS_FILE)
  } catch {
    return null // no focus file
  }
  if (st.mtimeMs === focusCache.mtimeMs) {
    return typeof focusCache.data?.sessionID === "string" ? focusCache.data.sessionID : null
  }
  try {
    const data = JSON.parse(readFileSync(FOCUS_FILE, "utf8"))
    focusCache = { mtimeMs: st.mtimeMs, data }
    return typeof data?.sessionID === "string" ? data.sessionID : null
  } catch {
    return null
  }
}

// Summarizes the reply with the model (spoken-summary.py) before speaking it.
// Returns a Promise with the summary; on any failure (spawn error, non-zero
// exit, empty output) it resolves with the original text so the full reply is
// read instead of nothing. The child is tracked in G.summary so killCurrent()
// can cut it when a newer answer supersedes this one.
function summarizeForVoice(text, cfg) {
  return new Promise((resolve) => {
    const summaryPy = join(ADA_HOME, "scripts", "spoken-summary.py")
    const args = [summaryPy, "--model", cfg.modelRef, "--cwd", ADA_HOME]
    if (cfg.voiceLang) args.push("--lang", cfg.voiceLang)
    let child
    try {
      child = spawn("python3", args, {
        stdio: ["pipe", "pipe", "ignore"],
      })
    } catch (e) {
      resolve(text) // cannot spawn → read the full reply
      return
    }
    G.summary = child
    let out = ""
    let settled = false
    const done = (val) => {
      if (settled) return
      settled = true
      if (G.summary === child) G.summary = null
      resolve(val)
    }
    child.stdout.on("data", (d) => {
      out += d
    })
    child.on("error", () => done(text))
    child.on("close", (code) => {
      const s = out.trim()
      done(code === 0 && s ? s : text) // failure → read the full reply
    })
    child.stdin.on("error", () => {}) // the summarizer may exit early
    child.stdin.write(text)
    child.stdin.end()
  })
}

// Plays `text` through speakable.py → speak.sh. The busy flag was already
// marked by the caller (before summarizing) and its token is passed in; the
// flag is cleared when playback ends. killCurrent() is the caller's job.
function speak(text, cfg, token) {
  const speakablePy = join(ADA_HOME, "scripts", "speakable.py")
  const speakSh = join(ADA_HOME, "skill", "tts-speak", "scripts", "speak.sh")
  const py = spawn("python3", [speakablePy, "--max", String(cfg.maxSpeak)], {
    stdio: ["pipe", "pipe", "ignore"],
  })
  const sh = spawn(speakSh, ["--backend", cfg.backend], {
    stdio: ["pipe", "ignore", "ignore"],
    // Own process group: allows cutting speak.sh + the audio player (its
    // child) together, without leaving orphan audio playing.
    detached: true,
  })
  py.stdin.on("error", () => {}) // speak.sh may close early (empty text)
  py.stdout.pipe(sh.stdin)
  py.stdin.write(text)
  py.stdin.end()
  const handle = { py, sh }
  G.current = handle
  sh.on("exit", (code, signal) => {
    if (G.current === handle) G.current = null
    unmarkSpeaking(token)
    // An intentional cut (killCurrent when a new answer arrives, or
    // dispose) is not a failure: a null code was exactly that case.
    if (!handle.killed && code !== 0) {
      log(`playback failed (speak.sh code ${code}${signal ? `, signal ${signal}` : ""})`)
    }
  })
  py.on("error", (e) => {
    log(`cannot run speakable.py: ${e.message}`)
    unmarkSpeaking(token)
  })
  sh.on("error", (e) => {
    log(`cannot run speak.sh: ${e.message}`)
    unmarkSpeaking(token)
  })
}

// ---------------------------------------------------------------------------
// Interim progress notes: a brief spoken line per step with the agent's own
// narration between tool calls, so the user hears the steps advancing during a
// long turn (not only the final answer). These do NOT mark the busy flag: they
// happen mid-turn, while the TUI voice loop is in waitTurnComplete (not
// recording), so the microphone cannot capture them. A new note cuts the
// previous one; the final answer (handleTurn → killCurrent → cutInterim) takes
// over at turn end.
// ---------------------------------------------------------------------------

// true if this narration text (session+key) was already noted within INTERIM_DEDUP_MS
// (the service runs setup() once per location → N subscriptions to the same event).
function interimNoted(key) {
  const now = Date.now()
  for (const [k, t] of G.interimNoted) {
    if (now - t > INTERIM_DEDUP_MS) G.interimNoted.delete(k)
  }
  if (G.interimNoted.has(key)) return true
  G.interimNoted.set(key, now)
  return false
}

// Plays one interim note through speak.sh with an explicit --lang (a 2-3 word
// note has too few function words for speak.sh to detect the language itself).
function speakInterim(text, lang, cfg) {
  cutInterim() // a new note supersedes the previous one
  const speakSh = join(ADA_HOME, "skill", "tts-speak", "scripts", "speak.sh")
  // No explicit --lang for "auto": speak.sh then applies its own default
  // chain (TTS_LANG env → ADA_VOICE_LANG from .env → detection).
  const shArgs = ["--backend", cfg.backend]
  if (lang && lang !== "auto") shArgs.push("--lang", lang)
  let sh
  try {
    sh = spawn(speakSh, shArgs, {
      stdio: ["pipe", "ignore", "ignore"],
      detached: true, // own group: cutInterim() kills speak.sh + the player
    })
  } catch (e) {
    log(`cannot run speak.sh (interim): ${e.message}`)
    return
  }
  const handle = { sh }
  G.interim = handle
  sh.stdin.on("error", () => {}) // speak.sh may close early
  sh.stdin.write(text)
  sh.stdin.end()
  sh.on("exit", () => {
    if (G.interim === handle) G.interim = null
  })
  sh.on("error", () => {
    if (G.interim === handle) G.interim = null
  })
}

// Does this narration deserve a MODEL summary? Short clean texts are fine
// with the local trim (instant); long ones or texts with paths/code need the
// model (the voice would read "/tmp/x" letter by letter, and a run-on
// sentence needs real compression).
function needsModelSummary(t) {
  return (
    t.length > 160 ||
    t.includes("/") ||
    t.includes("\\") ||
    t.includes("`") ||
    /\.(py|sh|bash|js|jsx|ts|tsx|json|jsonl|md|txt|log|ya?ml|toml|onnx|csv|tmp)\b/i.test(t)
  )
}

// Asks the model (spoken-summary.py --style interim) for a one-sentence
// progress note of the narration, IN THE BACKGROUND while the turn runs.
// Returns a handle {child, out, done} (or null if it could not be spawned);
// waitInterimModel() collects it at flush time. cfg.voiceLang forces the
// language; otherwise the model keeps the language of the narration.
function spawnInterimModel(text, cfg) {
  const summaryPy = join(ADA_HOME, "scripts", "spoken-summary.py")
  const args = [summaryPy, "--style", "interim", "--model", cfg.modelRef,
                "--cwd", ADA_HOME, "--timeout", "30"]
  if (cfg.voiceLang) args.push("--lang", cfg.voiceLang)
  let child
  try {
    child = spawn("python3", args, { stdio: ["pipe", "pipe", "ignore"] })
  } catch {
    return null // cannot spawn → the local fallback will be used
  }
  const sum = { child, out: "", done: false }
  child.stdout.on("data", (d) => {
    sum.out += d
  })
  child.on("error", () => {
    sum.done = true
  })
  child.on("close", () => {
    sum.done = true
  })
  child.stdin.on("error", () => {}) // the summarizer may exit early
  child.stdin.write(text)
  child.stdin.end()
  return sum
}

// Waits up to waitMs for the model summary; "" when it is not ready in time
// (the child is killed so it does not waste the GPU for a note nobody hears).
function waitInterimModel(sum, waitMs) {
  return new Promise((resolve) => {
    const deadline = Date.now() + waitMs
    const tick = () => {
      if (sum.done) {
        resolve((sum.out || "").trim())
        return
      }
      if (Date.now() >= deadline) {
        try {
          sum.child.kill("SIGKILL")
        } catch {
          /* already dead */
        }
        resolve("")
        return
      }
      setTimeout(tick, 250)
    }
    tick()
  })
}

// Local fallback note: scripts/interim-note.py trims the narration to a couple
// of sentences (markdown AND paths stripped) and resolves the language.
// {note, lang} or null (never throws: the voice pipeline must not break).
function localInterimNote(text, cfg) {
  return new Promise((resolve) => {
    const notePy = join(ADA_HOME, "scripts", "interim-note.py")
    const args = [notePy, "--text", text, "--lang", cfg.voiceLang || "auto"]
    let child
    try {
      child = spawn("python3", args, { stdio: ["ignore", "pipe", "ignore"] })
    } catch {
      resolve(null)
      return
    }
    let out = ""
    child.stdout.on("data", (d) => {
      out += d
    })
    child.on("error", () => resolve(null))
    child.on("close", () => {
      try {
        const data = JSON.parse(out)
        resolve({ note: (data.note || "").trim(), lang: data.lang || "es" })
      } catch {
        resolve(null) // malformed → skip the note
      }
    })
  })
}

// Queues one step's narration text (session.text.ended) as a pending interim
// note. The stream alone cannot tell the final text from an intermediate one,
// so the note is only spoken when the turn is confirmed to continue:
// flushInterimPending() on session.tool.called (execution start), a NEW text
// part, or the INTERIM_DELAY_MS backstop timer (quiet stream = a long tool is
// running, exactly when the user wants to hear it). The last text is
// discarded at turn end (cancelInterimPending on session.execution.succeeded:
// the final summary read covers it).
function queueInterimText(sessionID, text, key, cfg) {
  if (!cfg.interimSpeak || !cfg.autoSpeak) return
  // Only the focused (active) session, and never on top of the final answer.
  const focused = focusedSessionID()
  if (!focused || focused !== sessionID) return
  if (G.current || G.summary) return
  const t = (text || "").trim()
  if (!t) return
  const prev = G.interimPending.get(sessionID)
  if (prev && prev.text === t) return // same narration already queued (N subscriptions)
  if (prev) {
    // A new narration confirms the previous pending note was intermediate:
    // speak it now, then queue this one.
    clearTimeout(prev.timer)
    G.interimPending.delete(sessionID)
    speakPendingEntry(sessionID, prev, cfg)
  }
  const entry = { text: t, key: key || "", timer: null, sum: null }
  // Kick off the model summary NOW (in the background, while the turn runs):
  // at flush time the note is spoken if it is ready in time, otherwise the
  // local trim is used. Only for texts that need it (long / paths / code).
  if (cfg.summarize && needsModelSummary(t)) {
    entry.sum = spawnInterimModel(t, cfg)
  }
  entry.timer = setTimeout(() => {
    // Backstop: the stream went quiet (long tool running) → speak the note.
    const p = G.interimPending.get(sessionID)
    if (p !== entry) return
    G.interimPending.delete(sessionID)
    speakPendingEntry(sessionID, p, cfg)
  }, INTERIM_DELAY_MS)
  G.interimPending.set(sessionID, entry)
}

// Speaks one pending narration note (gates + dedup + throttle, then the model
// summary if ready in time — otherwise the local trim). The caller takes the
// entry out of G.interimPending first (clearing its timer).
async function speakPendingEntry(sessionID, entry, cfg) {
  if (!entry) return
  if (!cfg.interimSpeak || !cfg.autoSpeak) return
  const focused = focusedSessionID()
  if (!focused || focused !== sessionID) return
  if (G.current || G.summary) return // the final answer takes over
  // One note per narration text (dedup across the N subscriptions).
  if (entry.key && interimNoted(`${sessionID}:${entry.key}`)) return
  // ... and at most one per interval per session (throttle). A throttled note
  // is dropped, never queued up.
  const now = Date.now()
  if (now - (G.lastInterim.get(sessionID) || 0) < cfg.interimIntervalMs) return
  G.lastInterim.set(sessionID, now)
  if (cfg.dryRun) {
    log(`[DRY-RUN] interim note for ${sessionID}`)
    return
  }
  // Generation: while we wait for the model (seconds), a NEWER note may
  // supersede this one → a stale wait must not speak an old note.
  const gen = ++G.interimGen
  log(`interim note for session ${sessionID}`)
  let note = entry.sum ? await waitInterimModel(entry.sum, cfg.interimModelWaitMs) : ""
  if (G.interimGen !== gen) return // superseded while waiting for the model
  let lang = cfg.voiceLang || "auto"
  if (!note) {
    // Model not ready (or not spawned): local trim of the narration.
    const local = await localInterimNote(entry.text, cfg)
    if (G.interimGen !== gen) return
    if (!local || !local.note) return
    note = local.note
    lang = local.lang
  }
  speakInterim(note, lang, cfg)
}

// Flush trigger of session.tool.called (execution start): the previous text
// was intermediate narration → take the pending note and speak it.
function flushInterimPending(sessionID, cfg) {
  const entry = G.interimPending.get(sessionID)
  if (!entry) return
  G.interimPending.delete(sessionID)
  clearTimeout(entry.timer)
  speakPendingEntry(sessionID, entry, cfg)
}

// Discards the pending note of a session (turn ended: the final answer takes
// over; or plugin unload). Kills its model summary if one is in flight.
function cancelInterimPending(sessionID) {
  const p = G.interimPending.get(sessionID)
  if (!p) return
  G.interimPending.delete(sessionID)
  clearTimeout(p.timer)
  if (p.sum) {
    p.sum.done = true
    try {
      p.sum.child.kill("SIGKILL") // nobody will hear it: free the GPU
    } catch {
      /* already dead */
    }
  }
}

// ---------------------------------------------------------------------------
// Defensive extraction of the last assistant text
// ---------------------------------------------------------------------------

function messageRole(m) {
  // context() returns messages with `type` ("user"/"assistant"/"idle");
  // role variants are accepted in case the shape changes in future versions.
  return m?.type ?? m?.role ?? m?.info?.role ?? m?.message?.role
}

function messageParts(m) {
  const parts = m?.content ?? m?.parts ?? m?.info?.parts ?? m?.message?.parts
  return Array.isArray(parts) ? parts : []
}

function extractFinalText(messages) {
  if (!Array.isArray(messages)) return ""
  // Only the LAST assistant message: if it has no text (e.g. only tool
  // calls), nothing old from previous turns is read.
  for (let i = messages.length - 1; i >= 0; i--) {
    if (messageRole(messages[i]) !== "assistant") continue
    const texts = []
    for (const p of messageParts(messages[i])) {
      if (typeof p === "string") texts.push(p)
      else if (p?.type === "text" && typeof p.text === "string") texts.push(p.text)
    }
    return texts.join("\n").trim()
  }
  return ""
}

// id of the last assistant message: unique key per turn for the
// deduplication between subscriptions.
function lastAssistantMessageId(messages) {
  if (!Array.isArray(messages)) return null
  for (let i = messages.length - 1; i >= 0; i--) {
    if (messageRole(messages[i]) !== "assistant") continue
    const m = messages[i]
    return m.id ?? m.messageID ?? m.info?.id ?? m.message?.id ?? null
  }
  return null
}

// ---------------------------------------------------------------------------
// Plugin
// ---------------------------------------------------------------------------

export default Plugin.define({
  id: "ada-voice",
  setup(ctx) {
    LOG_FILE = join(ADA_HOME, ".ada", "plugin-ada-voice.log")
    log(`loaded (v${VERSION}; global; ada: ${ADA_HOME})`)

    const controller = new AbortController()

    void (async () => {
      try {
        for await (const event of ctx.event.subscribe({
          types: [
            "session.execution.succeeded",
            "session.tool.called",
            "session.text.ended",
          ],
          signal: controller.signal,
        })) {
          // The payload comes in event.data in v2.4.4; other shapes are
          // accepted in case it changes in future versions.
          const d = event.data ?? event.properties ?? event.payload ?? {}
          const sessionID = d.sessionID ?? event.sessionID
          if (!sessionID) continue
          if (event.type === "session.text.ended") {
            // A step's narration text is complete (wire shape verified on
            // v2.4.4: {assistantMessageID, ordinal, sessionID, text}): queue
            // it as a pending interim note (gated + throttled inside).
            const key = `${d.assistantMessageID || ""}:${d.ordinal ?? ""}`
            try {
              queueInterimText(sessionID, d.text, key, buildCfg(readEnvFile(join(ADA_HOME, ".env"))))
            } catch (e) {
              log(`error queueing interim note: ${e?.message ?? e}`)
            }
          } else if (event.type === "session.tool.called") {
            // The tool is STARTING: any pending narration was intermediate →
            // speak the note now (gated + throttled inside; never breaks it).
            try {
              flushInterimPending(
                sessionID,
                buildCfg(readEnvFile(join(ADA_HOME, ".env"))),
              )
            } catch (e) {
              log(`error flushing interim note: ${e?.message ?? e}`)
            }
          } else {
            // Turn ended: the last text is the final answer (the summary read
            // covers it) → drop any pending note, and clear this session's
            // interim throttle so the next turn can speak its first note
            // immediately.
            cancelInterimPending(sessionID)
            G.lastInterim.delete(sessionID)
            handleTurn(ctx, sessionID).catch((e) =>
              log(`error processing the turn: ${e?.message ?? e}`),
            )
          }
        }
      } catch (e) {
        log(`event subscription error: ${e?.message ?? e}`)
      }
    })()

    return () => {
      controller.abort()
      killCurrent()
      // Drop any pending interim note (its timer must not fire after unload).
      for (const sid of [...G.interimPending.keys()]) cancelInterimPending(sid)
      // Invalidate any handleTurn in flight (e.g. awaiting a summary): its
      // token becomes stale and it will skip speaking. Clear the busy flag.
      G.speakToken += 1
      try {
        rmSync(BUSY_FILE, { force: true })
      } catch {
        /* already gone */
      }
    }
  },
})

async function handleTurn(ctx, sessionID) {
  const cfg = buildCfg(readEnvFile(join(ADA_HOME, ".env")))
  if (!cfg.autoSpeak) return

  // Only the user's active session (voice focus recorded by the TUI).
  const focused = focusedSessionID()
  if (focused && focused !== sessionID) {
    log(`not reading session ${sessionID} (not active; focus: ${focused})`)
    return
  }

  let session = null
  try {
    session = await ctx.session.get({ sessionID })
  } catch (e) {
    log(`ctx.session.get failed for ${sessionID}: ${e?.message ?? e}`)
    return
  }
  if (!session) {
    log(`session ${sessionID} not found`)
    return
  }
  const title = session.title ?? ""
  // Subagents and child sessions: don't read (noise).
  if (session.parentID || session.parent_id) return
  // The `ada` voice session: the ada loop already speaks it (avoids double voice).
  if (title === cfg.skipTitle) {
    log(`skipping voice session «${title}» (${sessionID})`)
    return
  }

  let messages = []
  try {
    messages = await ctx.session.context({ sessionID })
  } catch (e) {
    log(`ctx.session.context failed for ${sessionID}: ${e?.message ?? e}`)
    return
  }
  const text = extractFinalText(messages)
  if (!text) {
    log(`turn of ${sessionID} has no final text to read`)
    return
  }
  // Deduplication: the service runs setup() once per location and all of
  // them subscribe to the same event; only the first read of each turn speaks.
  const lastId = lastAssistantMessageId(messages)
  const key = lastId
    ? `${sessionID}:${lastId}`
    : `${sessionID}:${text.length}:${Math.floor(Date.now() / READ_DEDUP_MS)}`
  if (alreadyRead(key)) {
    log(`duplicate read ignored (${sessionID})`)
    return
  }
  if (cfg.dryRun) {
    log(`[DRY-RUN] session «${title}» (${sessionID}): would read ${text.length} chars`)
    return
  }
  // Cut any previous playback and mark busy BEFORE summarizing, so the TUI
  // does not resume listening while we prepare the spoken summary (the busy
  // flag is what tells the voice loop "I am still producing audio").
  killCurrent()
  const token = markSpeaking()
  let spoken = text
  if (cfg.summarize) {
    spoken = await summarizeForVoice(text, cfg)
    // If a newer answer arrived during summarization, this token is stale:
    // the newer handleTurn already re-marked; skip speaking this one.
    if (token !== G.speakToken) {
      unmarkSpeaking(token)
      log(`summary skipped, superseded by a newer answer (${sessionID})`)
      return
    }
  }
  log(`reading answer of session «${title}» (${sessionID}, ${spoken.length} chars)`)
  speak(spoken, cfg, token)
}
