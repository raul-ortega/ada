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
new note cuts the previous one if it is still playing. The note text and its
language come from scripts/interim-note.py (shared with the ada-voice plugin):
the language is detected from the narration itself.

Usage:
  oc-interim.py --transcript TEXT [--backend auto] [--lang auto]
                [--interval 10] [--delay 4]
"""
import argparse
import json
import os
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

ADA_HOME = Path(__file__).resolve().parent.parent
SPEAK_SH = ADA_HOME / "skill" / "tts-speak" / "scripts" / "speak.sh"
INTERIM_NOTE = ADA_HOME / "scripts" / "interim-note.py"

# Events that prove the turn continues after a text part → the pending note
# was intermediate narration and can be spoken. `step_finish` is NOT one of
# them (it also ends the final step) and EOF cancels the pending note.
_FLUSH_EVENTS = {"tool_use", "step_start"}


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
        self.lang = lang  # "auto" → detect from the narration per note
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

    def speak_text(self, text: str) -> None:
        """Speak one queued narration text as a short note (throttled).

        The note (first sentences, markdown stripped) and its language (detected
        from the narration, --transcript as fallback) come from the shared
        generator. A throttled note is simply dropped (never queued up).
        """
        if not self.enabled:
            return
        now = time.monotonic()
        if now - self.last_note < self.interval:
            return  # throttled
        gen_args = [sys.executable, str(INTERIM_NOTE), "--text", text,
                    "--lang", self.lang, "--sample", self.transcript]
        try:
            r = subprocess.run(gen_args, capture_output=True, text=True, timeout=10)
            data = json.loads(r.stdout)
            note = (data.get("note") or "").strip()
            lang = data.get("lang") or "es"
        except Exception:
            return  # never break the pipeline on a note failure
        if not note:
            return  # nothing worth speaking: no throttle used
        self._cut_current()
        try:
            self.proc = subprocess.Popen(
                [str(SPEAK_SH), "--backend", self.backend, "--lang", lang],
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
        self.last_note = now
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
    args = ap.parse_args()

    speaker = InterimSpeaker(args.backend, args.lang, args.transcript, args.interval)
    delay = max(0.5, args.delay)
    pending = None  # {"text": str, "due": float} — queued narration, not spoken yet

    def flush() -> None:
        nonlocal pending
        if pending is not None:
            text = pending["text"]
            pending = None
            try:
                speaker.speak_text(text)
            except Exception:
                pass

    def on_term(signum, frame):
        speaker.shutdown()
        os._exit(0)

    for s in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(s, on_term)
        except Exception:
            pass

    def handle_line(line: str) -> None:
        nonlocal pending
        try:
            ev = json.loads(line)
        except Exception:
            return
        etype = ev.get("type")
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
            pending = {"text": text, "due": time.monotonic() + delay}
        elif etype in _FLUSH_EVENTS:
            flush()  # the turn continues: any pending text was intermediate

    try:
        # Drain stdin fully (tee must not get SIGPIPE). Every line is
        # best-effort: a malformed event or a failing note is ignored.
        buf = b""
        while True:
            if pending is not None and time.monotonic() >= pending["due"]:
                flush()  # quiet stream (long tool running): speak the note
            timeout = None
            if pending is not None:
                timeout = max(0.0, pending["due"] - time.monotonic())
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
        speaker.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
