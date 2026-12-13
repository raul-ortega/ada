#!/usr/bin/env python3
"""oc-interim.py — ada CLI watcher for interim progress voice.

Reads the JSONL stream of `opencode run --format json` from stdin (piped
through `tee`, so the same stream also lands in the output file that the final
parse uses). Whenever the agent WRITES narration text in a step (its text
parts between tool calls), that text is queued as a short spoken note — a
couple of cleaned sentences about what the agent is answering/doing at this
iteration, NOT the raw commands — so the user follows the steps advancing
("B2g running, hands off the bench" … "They finished, now I compare phases")
and not only the final answer. Gated by ADA_INTERIM_SPEAK in `ada`.

Note content: the model compresses the narration into ONE short spoken
sentence (spoken-summary.py --style interim: no paths, no code) when the text
needs it (long / paths / code); the local trim of scripts/interim-note.py is
the instant fallback (markdown AND paths stripped). ADA_VOICE_LANG forces the
spoken language; otherwise it is detected from the text.

Timing (the stream alone cannot tell the final text from an intermediate one):
  - a `text` event queues the note and (re)starts a delay timer;
  - any continuation event (`tool_use`, `step_start`, a NEW `text` part)
    confirms the previous text was intermediate → the pending note is spoken
    right away;
  - if the stream goes quiet for --delay seconds (a long tool is running),
    the pending note is spoken anyway (that is exactly when the user wants
    to hear it);
  - on EOF the pending note is DISCARDED: the last text is the final answer,
    which the normal pipeline reads aloud (spoken-summary.py → speak.sh).

This is the LAST stage of the pipeline  opencode | tee file | oc-interim.py, so
it must be very defensive:
  - it NEVER writes to stdout (the final reply is parsed from the file and must
    stay clean); diagnostics go to stderr;
  - it always drains stdin to EOF, so `tee` never gets SIGPIPE and the file is
    always complete;
  - on EOF or on SIGTERM/SIGINT it cuts any note still playing (the final
    answer takes over) and exits.

Notes are throttled: at most one every --interval seconds (default 10), and a
new note cuts the previous one if it is still playing.

Usage:
  oc-interim.py --transcript TEXT [--backend auto] [--lang auto]
                [--interval 10] [--delay 4] [--model REF]
                [--voice-lang CODE] [--model-wait 10]
"""
import argparse
import json
import os
import re
import select
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ADA_HOME = Path(__file__).resolve().parent.parent
SPEAK_SH = ADA_HOME / "skill" / "tts-speak" / "scripts" / "speak.sh"
INTERIM_NOTE = ADA_HOME / "scripts" / "interim-note.py"
SPOKEN_SUMMARY = ADA_HOME / "scripts" / "spoken-summary.py"

# Events that prove the turn continues after a text part → the pending note
# was intermediate narration and can be spoken. `step_finish` is NOT one of
# them (it also ends the final step) and EOF cancels the pending note.
_FLUSH_EVENTS = {"tool_use", "step_start"}

# Same heuristic as the plugin: short clean texts don't need the model.
_MODEL_RE = re.compile(
    r"\.(py|sh|bash|js|jsx|ts|tsx|json|jsonl|md|txt|log|ya?ml|toml|onnx|csv|tmp)\b",
    re.I,
)


def needs_model(t: str) -> bool:
    return (
        len(t) > 160
        or "/" in t
        or "\\" in t
        or "`" in t
        or bool(_MODEL_RE.search(t))
    )


def _log(msg: str) -> None:
    # Diagnostics only to stderr: stdout is the (unused) reply channel.
    try:
        sys.stderr.write("oc-interim: " + msg + "\n")
        sys.stderr.flush()
    except Exception:
        pass


class InterimSpeaker:
    def __init__(self, backend: str, lang: str, transcript: str, interval: float):
        self.backend = backend
        self.lang = lang  # "auto" → detect from the text per note
        self.transcript = transcript
        self.interval = interval
        self.last_note = 0.0  # monotonic ts of the last note spoken
        self.proc = None  # current speak.sh child (leader of its own group)
        self.enabled = True

    def _cut_current(self) -> None:
        """Cut the note still playing (speak.sh + its audio player) and reap it.

        speak.sh runs the audio player as its own child in the same process
        group (start_new_session), so the whole group is killed — killing only
        the bash would leave the player orphaned, still talking over the next
        note or the final answer.
        """
        p, self.proc = self.proc, None
        if p is None:
            return
        try:
            if p.poll() is None:  # still running
                try:
                    os.killpg(os.getpgid(p.pid), signal.SIGTERM)
                except Exception:
                    try:
                        p.kill()
                    except Exception:
                        pass
        except Exception:
            pass
        try:
            p.wait(timeout=2)
        except Exception:
            pass

    def throttled(self) -> bool:
        return time.monotonic() - self.last_note < self.interval

    def speak_note(self, note: str, lang: str) -> None:
        """Play one resolved note through speak.sh. No explicit --lang for
        "auto": speak.sh then applies its own default chain (TTS_LANG env →
        ADA_VOICE_LANG from .env → detection)."""
        if not self.enabled or not note:
            return
        self._cut_current()
        sh_args = [str(SPEAK_SH), "--backend", self.backend]
        if lang and lang != "auto":
            sh_args += ["--lang", lang]
        try:
            self.proc = subprocess.Popen(
                sh_args,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            self.proc.stdin.write(note.encode("utf-8"))
            self.proc.stdin.close()
        except Exception as e:
            _log(f"cannot speak note: {e}")
            self.proc = None
            return
        self.last_note = time.monotonic()
        _log(f"interim note: {note}")

    def shutdown(self) -> None:
        self.enabled = False
        self._cut_current()


def main() -> int:
    ap = argparse.ArgumentParser(description="ada interim progress voice watcher")
    ap.add_argument("--transcript", default="", help="user utterance (language sample)")
    ap.add_argument("--backend", default="auto", help="TTS backend (auto|edge|piper|espeak)")
    ap.add_argument("--lang", default="auto", help="note language (auto = detect from the text)")
    ap.add_argument("--interval", type=float, default=10.0, help="min seconds between notes")
    ap.add_argument("--delay", type=float, default=4.0,
                    help="speak a pending note after this many quiet seconds")
    ap.add_argument("--model", default="", help="model ref for the note summary")
    ap.add_argument("--voice-lang", default=os.environ.get("ADA_VOICE_LANG", ""),
                    help="force the spoken language (es|en|…; empty = detect)")
    ap.add_argument("--model-wait", type=float,
                    default=float(os.environ.get("ADA_INTERIM_MODEL_WAIT", "10")),
                    help="seconds to wait for the model summary before the local fallback")
    args = ap.parse_args()

    speaker = InterimSpeaker(args.backend, args.lang, args.transcript, args.interval)
    delay = max(0.5, args.delay)
    voice_lang = (args.voice_lang or "").strip().lower()[:2]
    # Shared with the signal handler: kill a pending model summary on exit.
    state = {"pending": None}

    def _kill_sum(p) -> None:
        if p is None or p.get("sum") is None:
            return
        proc, path = p["sum"]
        p["sum"] = None
        try:
            proc.kill()
        except Exception:
            pass
        try:
            os.unlink(path)
        except Exception:
            pass

    def _spawn_model(text: str):
        """Background model summary of the narration (or None → local only)."""
        if os.environ.get("ADA_SPEAK_SUMMARY", "1") == "0" or not needs_model(text):
            return None
        cmd = [sys.executable, str(SPOKEN_SUMMARY), "--style", "interim",
               "--cwd", str(ADA_HOME), "--timeout", "30"]
        if args.model:
            cmd += ["--model", args.model]
        if voice_lang:
            cmd += ["--lang", voice_lang]
        try:
            f = tempfile.NamedTemporaryFile("w", suffix=".note", delete=False)
            path = f.name
            f.close()
            with open(path, "w") as out:
                proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                        stdout=out, stderr=subprocess.DEVNULL)
            proc.stdin.write(text.encode("utf-8"))
            proc.stdin.close()
            return (proc, path)
        except Exception:
            return None  # never break the pipeline: the local fallback covers it

    def _resolve_note(p):
        """(note, lang): the model summary if ready in time, else the local trim."""
        if p.get("sum") is not None:
            proc, path = p["sum"]
            try:
                deadline = time.monotonic() + max(0.0, args.model_wait)
                while proc.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.25)
                if proc.poll() is not None:  # finished in time → use it
                    note = Path(path).read_text(encoding="utf-8", errors="replace").strip()
                    if note:
                        return note, voice_lang or "auto"
            except Exception:
                pass
            _kill_sum(p)  # slow/failed: nobody will hear it, free the GPU
        try:
            gen = [sys.executable, str(INTERIM_NOTE), "--text", p["text"],
                   "--lang", voice_lang or args.lang, "--sample", speaker.transcript]
            r = subprocess.run(gen, capture_output=True, text=True, timeout=10)
            d = json.loads(r.stdout)
            note = (d.get("note") or "").strip()
            if note:
                return note, d.get("lang") or "es"
        except Exception:
            pass
        return "", "es"

    def flush() -> None:
        p = state["pending"]
        if p is None:
            return
        state["pending"] = None
        try:
            if speaker.throttled():
                _kill_sum(p)  # a throttled note is dropped, never queued up
                return
            note, lang = _resolve_note(p)
            if note:
                speaker.speak_note(note, lang)
            _kill_sum(p)  # remove the temp file in every path
        except Exception:
            pass

    def on_term(signum, frame):
        _kill_sum(state["pending"])
        speaker.shutdown()
        os._exit(0)

    for s in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(s, on_term)
        except Exception:
            pass

    def handle_line(line: str) -> None:
        etype = None
        try:
            ev = json.loads(line)
            etype = ev.get("type")
        except Exception:
            return
        if etype == "text":
            part = ev.get("part") or {}
            if part.get("type") != "text":
                return
            text = part.get("text") or ""
            if not text.strip():
                return
            # A new narration confirms the previous pending note was
            # intermediate → speak it, then queue this one.
            flush()
            state["pending"] = {
                "text": text,
                "due": time.monotonic() + delay,
                "sum": _spawn_model(text),
            }
        elif etype in _FLUSH_EVENTS:
            flush()  # the turn continues: any pending text was intermediate

    try:
        # Drain stdin fully (tee must not get SIGPIPE). Every line is
        # best-effort: a malformed event or a failing note is ignored.
        buf = b""
        while True:
            p = state["pending"]
            if p is not None and time.monotonic() >= p["due"]:
                flush()  # quiet stream (long tool running): speak the note
            timeout = None
            if p is not None and state["pending"] is p:
                timeout = max(0.0, p["due"] - time.monotonic())
            try:
                r, _, _ = select.select([0], [], [], timeout)
            except (OSError, ValueError):
                break
            if not r:
                continue  # timer expired → handled at the top of the loop
            try:
                chunk = os.read(0, 65536)
            except OSError:
                break
            if not chunk:
                break  # EOF: the final answer takes over, pending is dropped
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                try:
                    handle_line(line.decode("utf-8", "replace"))
                except Exception:
                    pass
        if buf.strip():  # last line without trailing newline
            try:
                handle_line(buf.decode("utf-8", "replace"))
            except Exception:
                pass
    except Exception:
        pass
    finally:
        # EOF / stream end: the last text is the FINAL answer (spoken by the
        # normal pipeline), so any pending note is discarded here.
        _kill_sum(state["pending"])
        speaker.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
