#!/usr/bin/env python3
"""oc-interim.py — ada CLI watcher for interim progress voice.

Reads the JSONL stream of `opencode run --format json` from stdin (piped
through `tee`, so the same stream also lands in the output file that the final
parse uses). For each tool the agent starts, speaks a very short progress note
("Running a command…") so the user hears the steps advancing — not only the
final answer. Gated by ADA_INTERIM_SPEAK in `ada`.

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
language come from scripts/interim-note.py (shared with the ada-voice plugin).

Usage:
  oc-interim.py --transcript TEXT [--backend auto] [--lang auto] [--interval 10]
"""
import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

ADA_HOME = Path(__file__).resolve().parent.parent
SPEAK_SH = ADA_HOME / "skill" / "tts-speak" / "scripts" / "speak.sh"
INTERIM_NOTE = ADA_HOME / "scripts" / "interim-note.py"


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
        self.lang = lang  # "auto" → detect from the transcript per note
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

    def maybe_speak(self, tool: str, cmd: str = "") -> None:
        if not self.enabled:
            return
        now = time.monotonic()
        if now - self.last_note < self.interval:
            return  # throttled
        # Build the note (language + phrase) with the shared generator. For
        # shell tools the command describes WHAT runs ("Checking the
        # repository…"); commands that make ada speak themselves yield an
        # empty note (say nothing).
        gen_args = [sys.executable, str(INTERIM_NOTE), "--tool", tool or "",
                    "--lang", self.lang, "--sample", self.transcript]
        if cmd:
            gen_args += ["--cmd", cmd]
        try:
            r = subprocess.run(gen_args, capture_output=True, text=True, timeout=10)
            data = json.loads(r.stdout)
            note = (data.get("note") or "").strip()
            lang = data.get("lang") or "es"
        except Exception:
            return  # never break the pipeline on a note failure
        if not note:
            return  # nothing to say (e.g. a speak.sh command): no throttle used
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
        _log(f"interim note ({tool or 'step'}): {note}")

    def shutdown(self) -> None:
        self.enabled = False
        self._cut_current()


def main() -> int:
    ap = argparse.ArgumentParser(description="ada interim progress voice watcher")
    ap.add_argument("--transcript", default="", help="user utterance (language sample)")
    ap.add_argument("--backend", default="auto", help="TTS backend (auto|edge|piper|espeak)")
    ap.add_argument("--lang", default="auto", help="note language (auto = detect from transcript)")
    ap.add_argument("--interval", type=float, default=10.0, help="min seconds between notes")
    args = ap.parse_args()

    speaker = InterimSpeaker(args.backend, args.lang, args.transcript, args.interval)

    def on_term(signum, frame):
        speaker.shutdown()
        os._exit(0)

    for s in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(s, on_term)
        except Exception:
            pass

    try:
        # Drain stdin fully (tee must not get SIGPIPE). Every line is
        # best-effort: a malformed event or a failing note is ignored.
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            if ev.get("type") != "tool_use":
                continue
            part = ev.get("part") or {}
            tool = part.get("tool") or ""
            # The command text arrives with the event (state.input.command);
            # it makes the note describe what actually runs.
            state = part.get("state") or {}
            inp = state.get("input") if isinstance(state.get("input"), dict) else {}
            cmd = inp.get("command") if isinstance(inp.get("command"), str) else ""
            try:
                speaker.maybe_speak(tool, cmd or "")
            except Exception:
                pass
    except Exception:
        pass
    finally:
        speaker.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())