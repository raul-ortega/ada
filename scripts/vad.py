#!/usr/bin/env python3
"""vad.py — voice-activity recording for ada (energy VAD).

Opens the microphone, waits for the user to speak and stops automatically
after N seconds of silence. Writes the captured audio (PCM S16LE,
16 kHz, mono) to --out and exits 0.

Detection:
- Calibrates the ambient noise during the first ~0.6 s (RMS median) and
  prints the chosen threshold to stderr (visibility for tuning
  ADA_VAD_THRESHOLD).
- Starts recording after ~190 ms of sustained energy (includes ~0.4 s of
  pre-roll so the first syllable is not cut).
- Ends the utterance after `--silence` continuous seconds below the
  threshold, or when reaching `--max` seconds.

Robustness:
- If the microphone stops delivering data (stall >10 s) or arecord dies,
  it exits with an error code and the real ALSA message → ada retries it.

Exit codes: 0 = utterance captured · 2 = usage error (argparse), microphone
or arecord error · 3 = stall (no data) · 130 = interrupted (Ctrl+C).
"""
import argparse
import os
import select
import subprocess
import sys
import tempfile
import time
from collections import deque

FRAME = 1024            # samples per frame (~64 ms at 16 kHz)
FRAMES_PER_SEC = 16000 / FRAME
NEED_START = 3          # sustained voice frames to start (~190 ms)
PREROLL = 6             # pre-roll frames (~0.4 s)
MIN_SPEECH_FRAMES = 5   # ~0.3 s minimum to consider an utterance
CALIB_FRAMES = 9        # ~0.6 s of calibration
STALL_SECONDS = 10.0    # no mic data → considered broken and retried


def frame_rms(frame):
    import numpy as np
    return float(np.sqrt(np.mean(np.square(frame))))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, help="raw output file (S16LE 16k mono)")
    ap.add_argument("--dev", default=os.environ.get("ADA_ALSA_DEV", "plughw:0,6"))
    ap.add_argument("--silence", type=float,
                    default=float(os.environ.get("ADA_SILENCE", "3")),
                    help="seconds of silence that end the utterance")
    ap.add_argument("--max", type=float,
                    default=float(os.environ.get("ADA_MAX_REC", "60")))
    ap.add_argument("--threshold", type=float, default=0.0,
                    help="fixed RMS threshold (0 = auto-calibrated)")
    ap.add_argument("--floor", type=float,
                    default=float(os.environ.get("ADA_VAD_FLOOR", "150")),
                    help="floor of the auto-calibrated threshold (RMS)")
    args = ap.parse_args()

    import numpy as np

    frame_bytes = FRAME * 2
    err_path = None
    rec = None
    try:
        # arecord stderr to a file: if opening fails, we show its real
        # message (e.g. "Device or resource busy" from another process).
        fd, err_path = tempfile.mkstemp(prefix="vad-arecord-", suffix=".log")
        os.close(fd)
        with open(err_path, "wb") as err_fh:
            try:
                rec = subprocess.Popen(
                    ["arecord", "-q", "-D", args.dev, "-f", "S16_LE", "-r",
                     "16000", "-c", "1", "-t", "raw", "-"],
                    stdout=subprocess.PIPE, stderr=err_fh, bufsize=0)
            except OSError as exc:
                print(f"vad: cannot run arecord ({exc})", file=sys.stderr)
                return 2

        def arecord_error_tail() -> str:
            try:
                with open(err_path, encoding="utf-8", errors="replace") as fh:
                    lines = [l for l in fh.read().splitlines() if l.strip()]
                return lines[-1] if lines else "(arecord left no details)"
            except OSError:
                return "(arecord left no details)"

        byte_buf = bytearray()

        def read_frame(timeout: float = 1.0):
            """Reads up to FRAME samples.

            → np.float32[FRAME] · None = timeout with no data ·
            raises EOFError if arecord closes the channel.
            """
            nonlocal byte_buf
            deadline = time.monotonic() + timeout
            while len(byte_buf) < frame_bytes:
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                r, _, _ = select.select([rec.stdout], [], [], left)
                if not r:
                    return None
                chunk = rec.stdout.read(frame_bytes - len(byte_buf))
                if not chunk:
                    raise EOFError("arecord closed the audio channel")
                byte_buf += chunk
            frame = bytes(byte_buf[:frame_bytes])
            del byte_buf[:frame_bytes]
            return np.frombuffer(frame, dtype=np.int16).astype(np.float32)

        def wait_frame():
            """read_frame with stall and EOF watch.

            → frame | None (one-off timeout) · raises SystemExit(2/3) if the
            microphone is dead or stalled.
            """
            nonlocal last_data
            try:
                f = read_frame()
            except EOFError:
                print(f"vad: microphone '{args.dev}' closed the channel: "
                      f"{arecord_error_tail()}", file=sys.stderr)
                raise SystemExit(2)
            if f is None:
                if rec.poll() is not None:
                    print(f"vad: arecord exited: {arecord_error_tail()}",
                          file=sys.stderr)
                    raise SystemExit(2)
                if time.monotonic() - last_data > STALL_SECONDS:
                    print(f"vad: microphone '{args.dev}' stopped delivering "
                          f"data {STALL_SECONDS:.0f} s ago — is another process "
                          f"using it? (arecord -l / another 'ada')", file=sys.stderr)
                    raise SystemExit(3)
                return None  # keep waiting
            last_data = time.monotonic()
            return f

        # --- ambient noise calibration (~0.6 s) ---
        calib = []
        last_data = time.monotonic()
        while len(calib) < CALIB_FRAMES:
            f = wait_frame()
            if f is not None:
                calib.append(frame_rms(f))
        if not calib:
            print(f"vad: microphone '{args.dev}' returned no "
                  f"calibration data", file=sys.stderr)
            return 2
        noise = float(np.median(calib))
        # Threshold = max(6 × ambient noise, floor). The floor covers very
        # quiet environments (noise≈8 measured), where 6×noise would be
        # absurdly low; tune it with `ada mic-test` + ADA_VAD_FLOOR.
        thr = args.threshold if args.threshold > 0 else max(6.0 * noise, args.floor)
        print(f"(noise≈{noise:.0f}, threshold={thr:.0f})", file=sys.stderr, flush=True)

        # --- active listening ---
        preroll = deque(maxlen=PREROLL)
        frames = []
        speaking = False
        hot = 0        # consecutive frames above the threshold
        silent = 0     # consecutive frames below the threshold
        silence_limit = max(1, int(args.silence * FRAMES_PER_SEC))
        max_frames = max(NEED_START + 1, int(args.max * FRAMES_PER_SEC))

        while True:
            f = wait_frame()
            if f is None:
                continue
            e = frame_rms(f)
            if not speaking:
                preroll.append(f)
                if e >= thr:
                    hot += 1
                    if hot >= NEED_START:
                        speaking = True
                        frames = list(preroll) + [f]
                        print("🎙️  recording…", flush=True)
                else:
                    hot = 0
            else:
                frames.append(f)
                if e < thr:
                    silent += 1
                    if silent >= silence_limit:
                        break
                else:
                    silent = 0
                if len(frames) >= max_frames:
                    break

        if not speaking or len(frames) < MIN_SPEECH_FRAMES:
            return 2  # no real utterance (brief false positive)

        np.concatenate(frames).astype(np.int16).tofile(args.out)
        return 0

    except KeyboardInterrupt:
        return 130
    finally:
        if rec is not None:
            rec.kill()
            rec.wait()
        if err_path:
            try:
                os.unlink(err_path)
            except OSError:
                pass


if __name__ == "__main__":
    sys.exit(main())
