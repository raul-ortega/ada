// ada-voice (TUI part, GLOBAL) — continuous voice mode in the active session.
//
//   /ada on   → enables voice mode in the current session of this TUI: Ada
//              handles every voice request you make in it.
//              The mode stays BOUND to that session: an /ada on in another
//              session re-binds it to that one. If there is no active
//              session (e.g. the home screen), it waits up to 30 s for you
//              to enter one and activates there.
//   /ada off  → stops handling them (the microphone is released; cancels
//              the session wait if any).
//   /ada      → if inactive, equivalent to "on"; if already active,
//              reminds how to stop it.
//
// With the mode active, the loop is:
//   1. records the microphone with <ADA_HOME>/scripts/vad.py (energy VAD:
//      starts when you talk and stops after N seconds of silence);
//   2. transcribes with <ADA_HOME>/scripts/stt.py (faster-whisper, same
//      venv as `ada`);
//   3. sends the text to the current session via client.session.prompt;
//   4. waits for the turn to finish and for the answer to be read aloud
//      (server part's .ada/voice-busy.json flag) so as not to capture
//      its own audio;
//   5. listens again: the next command can be given without typing
//      anything (until /ada off).
//
// Flag system against self-listening (.ada/voice-busy.json): whoever
// speaks writes a mark (ts + token; speak.sh marks add src "tts" and a
// short ttl + heartbeat) and removes it when done. The voice loop honours
// it in three places: it waits before opening the microphone, a watchdog
// CUTS the recording (and discards the audio) if ada starts speaking while
// the mic is open, and the turn-end fallback ignores mid-turn speech marks.
// This covers every sound source: the final-answer read, the interim
// progress notes and the agent's own tts-speak calls. As a second line of
// defence, an ECHO GUARD never sends the same transcript twice within 2
// minutes (an echo of her own voice would otherwise loop: capture → send →
// answer → read → capture …).
//
// The server part (index.js) reads the answer aloud when the turn ends
// (only the session with voice focus).
//
// ADA_HOME is the Ada project (scripts, venv, .env): ADA_VOICE_HOME if
// set; otherwise auto-detection via the plugin symlink (see index.js).
//
// Configuration (same keys as `ada` in <ADA_HOME>/.env):
//   ADA_ALSA_DEV, ADA_SILENCE, ADA_MAX_REC, ADA_VAD_FLOOR, ADA_VAD_THRESHOLD,
//   ADA_STT_MODEL, ADA_STT_LANG
//
// Voice focus: this part records in <ADA_HOME>/.ada/voice-focus.json the
// active session of this TUI (when using /ada and when switching tabs,
// polling router.current() every 3 s). The server part only reads aloud
// the answer of the session with focus.
//
// Diagnostics are written to <ADA_HOME>/.ada/plugin-ada-voice.log (prefix
// "tui"), because the TUI's stdout is not kept.

import {
  appendFileSync,
  existsSync,
  readFileSync,
  realpathSync,
  rmSync,
  writeFileSync,
} from "node:fs"
import { spawn } from "node:child_process"
import { tmpdir } from "node:os"
import { dirname, join } from "node:path"
import { fileURLToPath } from "node:url"
import { Plugin } from "@opencode/plugin/tui"

// See resolveAdaHome() in index.js: ADA_VOICE_HOME > auto-detection via the
// plugin symlink > development fallback.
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
const LOG_FILE = join(ADA_HOME, ".ada", "plugin-ada-voice.log")
// Voice focus: which session the user is using right now. The server part
// (index.js) only reads aloud the answer of THIS session.
const FOCUS_FILE = join(ADA_HOME, ".ada", "voice-focus.json")
// Playback flag: the server part writes it while it speaks; the voice loop
// waits for it to disappear before listening again.
const BUSY_FILE = join(ADA_HOME, ".ada", "voice-busy.json")
const POLL_MS = 3000 // polling of this TUI's active tab/session
const TURN_TIMEOUT_MS = 300_000 // max waiting for a turn's answer (5 min)
const SPEAK_TIMEOUT_MS = 180_000 // max waiting for the read to finish (3 min)
const VERSION = "2026-12-13.2" // build stamp, logged on load (diagnose what runs)

// Echo guard: the SAME transcript must never be sent twice within this
// window. If the microphone ever captures my own voice (a read in progress,
// speaker bleed), the transcription would be sent back and the agent would
// answer its own message — which is then read, captured, sent … in a loop.
// Short confirmations ("sí", "dale") are unaffected (< 15 chars).
const ECHO_GUARD_MS = 120_000
let lastSentNorm = ""
let lastSentAt = 0

let voiceMode = false // voice mode active in this TUI
let waitSession = false // waiting for the user to enter a session
let waitGen = 0 // generation of the current wait (cancelling it invalidates it)
let boundSessionID = null // session the voice mode is bound to
let currentChild = null // vad.py child in progress, to kill it when stopping

function log(msg) {
  const line = `${new Date().toISOString()} tui ${msg}`
  try {
    appendFileSync(LOG_FILE, line + "\n")
  } catch {
    /* never fail because of the log */
  }
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

// ---------------------------------------------------------------------------
// Configuration: Ada project .env (simple KEY=value; # comments)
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

function buildCfg(env) {
  return {
    alsaDev: env.ADA_ALSA_DEV ?? "plughw:0,6",
    silence: env.ADA_SILENCE ?? "3",
    maxRec: env.ADA_MAX_REC ?? "60",
    vadFloor: env.ADA_VAD_FLOOR ?? "150",
    vadThreshold: env.ADA_VAD_THRESHOLD ?? "",
    sttModel: env.ADA_STT_MODEL ?? "small",
    sttLang: env.ADA_STT_LANG ?? "es",
  }
}

// ---------------------------------------------------------------------------
// Auxiliary processes
// ---------------------------------------------------------------------------

function run(cmd, args, opts = {}, onChild) {
  return new Promise((resolve) => {
    let out = ""
    let err = ""
    let settled = false
    const done = (r) => {
      if (!settled) {
        settled = true
        resolve(r)
      }
    }
    let child
    try {
      child = spawn(cmd, args, { ...opts, stdio: ["ignore", "pipe", "pipe"] })
    } catch (e) {
      done({ code: -1, stdout: out, stderr: String(e?.message ?? e) })
      return
    }
    currentChild = child
    if (onChild) {
      try {
        onChild(child)
      } catch {
        /* the callback must never break the run */
      }
    }
    child.stdout.on("data", (d) => {
      out += d
    })
    child.stderr.on("data", (d) => {
      err += d
    })
    child.on("error", (e) => done({ code: -1, stdout: out, stderr: err + String(e?.message ?? e) }))
    child.on("close", (code) => done({ code: code ?? -1, stdout: out, stderr: err }))
  })
}

// ---------------------------------------------------------------------------
// Current session of the TUI (defensive: the route shape has changed between
// versions; the known variants are accepted)
// ---------------------------------------------------------------------------

function currentSessionID(context) {
  try {
    const r = context?.ui?.router?.current?.()
    if (!r || typeof r !== "object") return null
    if (typeof r.sessionID === "string") return r.sessionID
    if (typeof r.params?.sessionID === "string") return r.params.sessionID
  } catch {
    /* no route available */
  }
  return null
}

// Diagnostics: raw shape of the current route (logged when /ada on finds no
// active session, to debug unknown formats).
function describeRoute(context) {
  try {
    const r = context?.ui?.router?.current?.()
    const json = JSON.stringify(r ?? null)
    return typeof json === "string" ? json.slice(0, 200) : "null"
  } catch (e) {
    return `exception: ${String(e?.message ?? e).slice(0, 120)}`
  }
}

// ---------------------------------------------------------------------------
// Voice focus: the active session is recorded in .ada/voice-focus.json so
// the server part knows which session to read aloud. Updated when using
// /ada and when switching tabs/sessions (polling router.current()).
// ---------------------------------------------------------------------------

let lastRouteSession // undefined = not yet observed; null = on home

function writeFocus(sessionID, source) {
  if (!sessionID) return
  try {
    writeFileSync(FOCUS_FILE, JSON.stringify({ sessionID, source, ts: Date.now() }) + "\n")
    log(`voice focus → ${sessionID} (${source})`)
  } catch (e) {
    log(`cannot write voice focus: ${e?.message ?? e}`)
  }
}

function pollRoute(context) {
  const sid = currentSessionID(context)
  if (!sid || sid === lastRouteSession) return
  const first = lastRouteSession === undefined
  lastRouteSession = sid
  writeFocus(sid, first ? "open" : "switch")
}

// First voice use: enables ADA_VOICE_AUTO_SPEAK=1 in ADA_HOME's .env so the
// server part starts reading answers aloud.
// Idempotent: if it is already 1, does nothing (does not rewrite the .env).
function ensureAutoSpeak() {
  const envPath = join(ADA_HOME, ".env")
  try {
    let txt
    try {
      txt = readFileSync(envPath, "utf8")
    } catch {
      return // no .env, nothing to enable
    }
    const re = /^([ \t]*(?:export[ \t]+)?ADA_VOICE_AUTO_SPEAK[ \t]*=)([^\n]*)$/m
    const m = txt.match(re)
    const cur = m ? m[2].replace(/\s+#.*$/, "").trim() : null
    if (cur === "1") return
    if (m) {
      txt = txt.replace(re, (_all, pre) => pre + "1")
    } else {
      txt += "\n# Enabled automatically on first use of /ada\nADA_VOICE_AUTO_SPEAK=1\n"
    }
    writeFileSync(envPath, txt)
    log("ADA_VOICE_AUTO_SPEAK=1 enabled in .env (first use of /ada)")
  } catch (e) {
    log(`cannot enable ADA_VOICE_AUTO_SPEAK: ${e?.message ?? e}`)
  }
}

// ---------------------------------------------------------------------------
// Sending the text to the session (several possible shapes of the generated
// client; tried in cascade and, if all fail, `opencode api` is used)
// ---------------------------------------------------------------------------

async function sendPrompt(client, sessionID, text) {
  const body = { text }
  const errors = []
  if (typeof client?.session?.prompt === "function") {
    const shapes = [
      ["path.sessionID", () => client.session.prompt({ path: { sessionID }, body })],
      ["path.id", () => client.session.prompt({ path: { id: sessionID }, body })],
      ["fields", () => client.session.prompt({ sessionID, body })],
      ["dos-args", () => client.session.prompt({ sessionID }, { body })],
    ]
    for (const [name, fn] of shapes) {
      try {
        await fn()
        log(`prompt sent (${name}) to ${sessionID}`)
        return { ok: true }
      } catch (e) {
        const msg = String(e?.message ?? e)
        errors.push(`${name}: ${msg.slice(0, 160)}`)
        // A 404 (session not found) is not a shape error: don't continue.
        if (msg.includes("404")) break
      }
    }
  } else {
    errors.push("client.session.prompt not available")
  }
  // Last resort: opencode CLI (discovers the service and authenticates).
  try {
    const r = await run("opencode", [
      "api",
      "post",
      `/api/session/${sessionID}/prompt`,
      "--data",
      JSON.stringify(body),
    ])
    if (r.code === 0) {
      log(`prompt sent (opencode api) to ${sessionID}`)
      return { ok: true }
    }
    errors.push(`opencode api: code ${r.code} ${r.stderr.slice(0, 160)}`)
  } catch (e) {
    errors.push(`opencode api: ${e?.message ?? e}`)
  }
  return { ok: false, error: errors.join(" | ") }
}

// ---------------------------------------------------------------------------
// Voice loop waits
// ---------------------------------------------------------------------------

// Waits for the session's turn to finish. Signals (pattern verified with
// the orca plugin on opencode v2.4.4):
//   - ctx.data.listen event bus: "session.status" (status.type busy/retry
//     → idle), "session.idle" and also "session.execution.succeeded" (server
//     event used by index.js); the payload comes in details.data.
//   - fallback: polling ctx.data.session.status(id) if the context exposes it.
//   - last resort: if the read flag (voice-busy.json) appears, the turn has
//     already ended and the server is reading the answer.
//   - timeout TURN_TIMEOUT_MS (a turn can involve long work).
function waitTurnComplete(context, sessionID, isStopped) {
  return new Promise((resolve) => {
    let done = false
    let sawBusy = false
    let unsub = () => {}
    const started = Date.now()
    const finish = () => {
      if (done) return
      done = true
      clearTimeout(timer)
      clearInterval(poll)
      try {
        unsub()
      } catch {
        /* already released */
      }
      resolve()
    }
    // Idle without prior busy: accepted if it arrived >3 s after registration
    // (by then the turn should have started; we prefer resuming the listening
    // rather than hanging).
    const maybeIdle = () => {
      if (sawBusy || Date.now() - started > 3000) finish()
    }
    try {
      const r = context.data?.listen?.((details) => {
        try {
          if (!details || typeof details.type !== "string") return
          const p = details.data ?? details.properties ?? {}
          const sid = p.sessionID ?? p.info?.id
          if (sid && sid !== sessionID) return
          if (details.type === "session.status") {
            const st = p.status?.type
            if (st === "busy" || st === "retry") sawBusy = true
            else if (st === "idle") maybeIdle()
          } else if (details.type === "session.idle") {
            maybeIdle()
          } else if (details.type === "session.execution.succeeded") {
            finish()
          }
        } catch {
          /* malformed event */
        }
      })
      if (typeof r === "function") unsub = r
    } catch {
      /* no event bus: polling/timeout */
    }
    const timer = setTimeout(finish, TURN_TIMEOUT_MS)
    const poll = setInterval(() => {
      if (isStopped()) {
        finish()
        return
      }
      // Fallback 1: synchronous session status (if the context exposes it).
      try {
        const st = context.data?.session?.status?.(sessionID)?.type
        if (st === "busy" || st === "retry") sawBusy = true
        else if (st === "idle") maybeIdle()
      } catch {
        /* not available */
      }
      // Fallback 2: read flag — if it is marked around the start of the wait
      // (up to 5 s before, to avoid races), the turn ended (the server only
      // reads after the turn). A residual flag from an earlier read is
      // ignored. Flags with src "tts" (speak.sh: interim notes, the agent's
      // own voice) can appear MID-turn and are not a turn-end signal.
      try {
        const d = JSON.parse(readFileSync(BUSY_FILE, "utf8"))
        if (
          d?.src !== "tts" &&
          typeof d?.ts === "number" &&
          d.ts >= started - 5000 &&
          Date.now() - d.ts < SPEAK_TIMEOUT_MS
        ) {
          finish()
        }
      } catch {
        /* no flag */
      }
    }, 500)
  })
}

// Waits for the read-aloud to finish (server part's flag), so the
// microphone does not capture the very answer. Two phases:
//   1. Wait for the flag to APPEAR: the server writes it when it starts
//      reading (may take a while: event → messages → TTS process). If it
//      does not appear within the grace margin, there was no read (empty
//      answer…) and we continue.
//   2. Wait for it to DISAPPEAR (read finished), with SPEAK_TIMEOUT.
const SPEAK_APPEAR_GRACE_MS = 8_000

// Is there a read-aloud in progress right now? (fresh flag: the plugin's
// final-answer read, an interim note or ada's own speak.sh calls — flags
// with a ttl go stale quickly after a kill; marks without one use the long
// default window, as before)
function speakingNow() {
  try {
    const d = JSON.parse(readFileSync(BUSY_FILE, "utf8"))
    if (typeof d?.ts !== "number") return false
    const ttl = Number.isFinite(d.ttl) && d.ttl > 0 ? d.ttl : SPEAK_TIMEOUT_MS
    return Date.now() - d.ts <= ttl
  } catch {
    return false // no flag (or unreadable)
  }
}

async function waitSpeakingDone(isStopped) {
  const readFlag = () => {
    try {
      const d = JSON.parse(readFileSync(BUSY_FILE, "utf8"))
      if (typeof d?.ts !== "number") return null
      const ttl = Number.isFinite(d.ttl) && d.ttl > 0 ? d.ttl : SPEAK_TIMEOUT_MS
      if (Date.now() - d.ts <= ttl) return d
    } catch {
      /* no flag (or unreadable) */
    }
    return null
  }
  const appearDeadline = Date.now() + SPEAK_APPEAR_GRACE_MS
  while (Date.now() < appearDeadline) {
    if (isStopped()) return
    if (readFlag()) break
    await sleep(250)
  }
  const doneDeadline = Date.now() + SPEAK_TIMEOUT_MS
  while (Date.now() < doneDeadline) {
    if (isStopped()) return
    if (!readFlag()) return // disappeared (or went stale): read finished
    await sleep(500)
  }
}

// ---------------------------------------------------------------------------
// Continuous voice loop (mode enabled with /ada)
// ---------------------------------------------------------------------------

function stopVoice() {
  if (!voiceMode && !waitSession) return false
  const wasWaiting = waitSession
  voiceMode = false
  waitSession = false
  waitGen++ // invalidates the wait in progress (if any)
  if (currentChild) {
    try {
      currentChild.kill()
    } catch {
      /* already dead */
    }
  }
  log(wasWaiting ? "session wait cancelled by the user" : "voice mode disabled by the user")
  return true
}

async function voiceLoop(context) {
  const toast = (message, variant) => {
    try {
      context.ui.toast.show({ message, variant })
    } catch {
      /* the UI may not be available */
    }
  }

  // Target phase: the session where /ada on ran. If there is none (e.g. the
  // home screen), I wait up to 30 s for you to enter a session and activate
  // there. This phase does NOT touch voiceMode (there is no try/finally
  // yet): cancelling it exits without side effects.
  let sessionID = currentSessionID(context)
  log(`/ada on: current session=${sessionID ?? "none"}; route=${describeRoute(context)}`)
  if (!sessionID) {
    waitSession = true
    const gen = ++waitGen
    log("/ada on without an active session; waiting for you to enter one (30 s)")
    toast("ada: enter a session and I'll activate it… (/ada off cancels)", "info")
    const deadline = Date.now() + 30_000
    while (!sessionID && waitSession && waitGen === gen && Date.now() < deadline) {
      await sleep(500)
      sessionID = currentSessionID(context)
    }
    const cancelled = waitGen !== gen // /ada off or /ada on with a session invalidated it
    if (waitSession && waitGen === gen) waitSession = false
    if (cancelled) return // whoever cancelled already logged it / will inform
    if (!sessionID) {
      log(`/ada on: still no session after 30 s; current route=${describeRoute(context)}`)
      toast("ada: still no active session — enter a session and repeat /ada on", "warning")
      return
    }
    log(`session detected after the wait: ${sessionID}`)
  }

  const cfg = buildCfg(readEnvFile(join(ADA_HOME, ".env")))
  const py = join(ADA_HOME, ".venv-stt", "bin", "python")
  const env = { ...process.env, ADA_STT_MODEL: cfg.sttModel, ADA_STT_LANG: cfg.sttLang }
  const vadArgs = [
    join(ADA_HOME, "scripts", "vad.py"),
    "--out", "__RAW__",
    "--dev", cfg.alsaDev,
    "--silence", String(cfg.silence),
    "--max", String(cfg.maxRec),
    "--floor", String(cfg.vadFloor),
  ]
  if (cfg.vadThreshold) vadArgs.push("--threshold", cfg.vadThreshold)

  boundSessionID = sessionID
  writeFocus(sessionID, "ada")
  voiceMode = true
  log(`voice mode enabled and bound to ${sessionID}`)
  toast(`🎙 Voice mode active in this session — talk whenever you want (stop: /ada off)`, "info")

  // If there was a read in progress when enabling (e.g. /ada on during a
  // long answer), I wait for it to finish before the first listen: the
  // microphone must not capture my own voice being read aloud.
  if (speakingNow()) {
    toast("ada: I finish reading the current answer and listen again…", "info")
    log("read in progress when enabling; I wait for it to finish before the first listen")
    await waitSpeakingDone(() => !voiceMode)
    if (!voiceMode) return
  }

  try {
    while (voiceMode) {
      // Dynamic binding: an /ada on in another session re-binds
      // boundSessionID and the next command is sent there.
      sessionID = boundSessionID
      if (!sessionID) break
      // Flag system: never open the microphone while ada is making sound
      // (final answer read, interim notes, her own speak.sh calls) — the
      // mic would capture her voice and she would end up answering herself.
      if (speakingNow()) {
        log("ada is speaking; waiting for her to finish before listening")
        await waitSpeakingDone(() => !voiceMode)
        if (!voiceMode) break
      }
      const raw = join(tmpdir(), `ada-voice-${Date.now()}-${Math.random().toString(36).slice(2)}.raw`)
      const args = vadArgs.map((a) => (a === "__RAW__" ? raw : a))
      let capturedOwnVoice = false // watchdog: ada started speaking during the recording
      let vadKid = null
      try {
        // 1) Recording with VAD (stops on its own after cfg.silence s of silence)
        //    + busy-flag watchdog: if ada starts speaking while the mic is
        //    open, the recording is CUT (it would capture her voice), the
        //    audio discarded, and we listen again once she finishes.
        toast("🎙 Listening… talk", "info")
        log(`listening (session ${sessionID})…`)
        const watch = setInterval(() => {
          if (!voiceMode || !vadKid) return
          if (vadKid.exitCode !== null || vadKid.signalCode !== null) return // recorder gone
          if (speakingNow()) {
            capturedOwnVoice = true
            // Killing vad.py closes its pipe: its arecord child dies with
            // SIGPIPE, so the microphone is released too.
            try {
              vadKid.kill("SIGKILL")
            } catch {
              /* already dead */
            }
          }
        }, 300)
        let vad
        try {
          vad = await run(py, args, { env }, (c) => {
            vadKid = c
          })
        } finally {
          clearInterval(watch)
        }
        if (!voiceMode) break // stopped during the recording
        if (capturedOwnVoice) {
          log("recording cut: ada started speaking (audio discarded)")
          await waitSpeakingDone(() => !voiceMode)
          if (!voiceMode) break
          continue // listen again (the cut audio is never transcribed/sent)
        }
        if (vad.code !== 0) {
          const detail = vad.stderr.split("\n").filter(Boolean).slice(-1)[0] ?? ""
          const cause =
            vad.code === 2 ? "microphone error (check ADA_ALSA_DEV; arecord -l)"
            : vad.code === 3 ? "the microphone stopped delivering data"
            : vad.code === 130 ? "recording interrupted"
            : `vad.py exited with code ${vad.code}`
          toast(`ada: ${cause}${detail ? ` — ${detail.slice(0, 120)}` : ""}`, "error")
          log(`recording failed (code ${vad.code}): ${vad.stderr.slice(0, 200)}`)
          break
        }

        // 2) Local transcription (faster-whisper)
        const stt = await run(py, [join(ADA_HOME, "scripts", "stt.py"), raw], { env })
        if (stt.code !== 0) {
          toast(`ada: transcription failed (code ${stt.code})`, "error")
          log(`stt failed (code ${stt.code}): ${stt.stderr.slice(0, 200)}`)
          break
        }
        const text = (stt.stdout ?? "").trim()
        if (!text) {
          log("empty audio; still listening")
          continue // keep listening
        }
        // Echo guard: the same transcript twice in a short window means the
        // microphone captured my own voice being read aloud → do NOT send it
        // back (that would loop: capture → send → answer → read → capture…).
        const norm = text.toLowerCase().replace(/\s+/g, " ").trim()
        if (
          norm.length >= 15 &&
          norm === lastSentNorm &&
          Date.now() - lastSentAt < ECHO_GUARD_MS
        ) {
          log("duplicate transcript ignored (echo guard)")
          toast("ada: I think I just heard myself — listening again…", "info")
          continue
        }
        log(`transcribed ${text.length} chars for ${sessionID}`)

        // 3) Send to the current session; the server part will read the answer.
        const sent = await sendPrompt(context.client, sessionID, text)
        if (!sent.ok) {
          toast(`ada: could not send the message — ${sent.error.slice(0, 160)}`, "error")
          log(`send failed for ${sessionID}: ${sent.error}`)
          break
        }
        writeFocus(sessionID, "ada")
        ensureAutoSpeak()
        lastSentNorm = norm
        lastSentAt = Date.now()
        const preview = text.length > 80 ? `${text.slice(0, 80)}…` : text
        toast(`🎙 «${preview}»`, "success")

        // 4) Wait for the answer + read before listening again
        //    (avoid capturing myself).
        log(`command sent to ${sessionID}; waiting for turn end`)
        await waitTurnComplete(context, sessionID, () => !voiceMode)
        if (!voiceMode) break
        log("turn finished; waiting for the read-aloud to finish")
        await waitSpeakingDone(() => !voiceMode)
        log("read finished; listening again")
      } finally {
        try {
          rmSync(raw, { force: true })
        } catch {
          /* already gone */
        }
      }
    }
  } finally {
    voiceMode = false
    log("voice mode disabled")
  }
  toast("Voice disabled", "info")
}

// ---------------------------------------------------------------------------
// TUI plugin
// ---------------------------------------------------------------------------

export default Plugin.define({
  id: "ada-voice.tui",
  setup(context) {
    log(`loaded (v${VERSION}; ada: ${ADA_HOME})`)
    // Runtime API fingerprint (the local SDK differs from the runtime):
    // log the available shape to debug context usage.
    try {
      const keys = (o) => (o && typeof o === "object" ? `{${Object.keys(o).join(",")}}` : String(o))
      log(
        `api: context=${keys(context)} ui=${keys(context?.ui)} data=${keys(context?.data)} ` +
          `client=${keys(context?.client)} route=${typeof context?.route} state=${typeof context?.state} ` +
          `event=${typeof context?.event} keymap=${typeof context?.keymap} storage=${typeof context?.storage}`,
      )
    } catch (e) {
      log(`api fingerprint failed: ${e?.message ?? e}`)
    }

    // Polling of this TUI's active session (tab switch → voice focus)
    const pollTimer = setInterval(() => pollRoute(context), POLL_MS)
    pollRoute(context) // immediate initial observation

    context.keymap.layer(() => ({
      mode: "global",
      priority: 10,
      commands: [
        {
          id: "ada.voice",
          title: "Voice mode (continuous speech in the current session)",
          group: "Ada",
          palette: true,
          slash: { name: "ada", arguments: true },
          run: async (input) => {
            try {
              const toast = (message, variant) => {
                try {
                  context.ui.toast.show({ message, variant })
                } catch {
                  /* the UI may not be available */
                }
              }
              const arg = String(input ?? "").trim().toLowerCase()
              log(`command /ada ${arg || "(no argument)"}`)
              if (arg === "off" || arg === "stop" || arg === "apagar") {
                if (!stopVoice()) {
                  toast("ada: voice mode was not active", "info")
                }
                return // the loop exits and informs with its toast
              }
              if (arg === "on" || arg === "" || arg === "activar") {
                const target = currentSessionID(context)
                if (voiceMode) {
                  if (target && target !== boundSessionID) {
                    // /ada on in ANOTHER session: re-bind the voice mode to it
                    boundSessionID = target
                    writeFocus(target, "ada")
                    log(`voice mode re-bound to ${target} (/ada on)`)
                    toast("🎙 Voice mode moved to this session (stop: /ada off)", "info")
                  } else if (target === boundSessionID) {
                    toast("ada: voice mode is already active in this session (stop: /ada off)", "info")
                  } else {
                    toast("ada: voice mode is active in another session — enter the one you want and repeat /ada on", "info")
                  }
                  return
                }
                if (waitSession) {
                  if (target) {
                    // There is a session now: cancel the wait and activate now
                    waitSession = false
                    waitGen++
                    log(`/ada on during the wait with session ${target}; activating now`)
                  } else {
                    toast("ada: already waiting for a session — enter it, or repeat /ada on once you're inside", "warning")
                    return
                  }
                }
                await voiceLoop(context)
                return
              }
              toast("ada: usage — /ada on (enable) · /ada off (disable)", "warning")
            } catch (e) {
              log(`error in /ada: ${e?.message ?? e}`)
              try {
                context.ui.toast.show({
                  message: `ada: error (${e?.message ?? e})`,
                  variant: "error",
                })
              } catch {
                /* the UI may not be available */
              }
            }
          },
        },
      ],
    }))

    return () => {
      clearInterval(pollTimer)
      voiceMode = false
      waitSession = false
      waitGen++
      boundSessionID = null
      if (currentChild) {
        try {
          currentChild.kill()
        } catch {
          /* already dead */
        }
        currentChild = null
      }
    }
  },
})
