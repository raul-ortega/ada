#!/usr/bin/env python3
"""stt.py — local transcription (faster-whisper) for ada.

Usage: stt.py audio.raw   (PCM S16LE, 16 kHz, mono — output of arecord -t raw)
Prints the transcription to stdout.

Environment variables:
  ADA_STT_MODEL  whisper model (default: small; tiny|base|small|medium|large-v3)
  ADA_STT_LANG   language (default: es; "auto" = auto-detection)
"""
import os
import sys


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: stt.py audio.raw", file=sys.stderr)
        return 1

    import numpy as np
    from faster_whisper import WhisperModel

    raw = np.fromfile(sys.argv[1], dtype=np.int16)
    if raw.size == 0:
        return 0
    audio = raw.astype(np.float32) / 32768.0

    model_name = os.environ.get("ADA_STT_MODEL", "small")
    lang = os.environ.get("ADA_STT_LANG", "es")
    model = WhisperModel(model_name, device="cpu", compute_type="int8")

    kwargs = dict(beam_size=5)
    if lang and lang != "auto":
        kwargs["language"] = lang
    try:
        segments, _info = model.transcribe(audio, vad_filter=True, **kwargs)
    except Exception:
        # VAD needs onnxruntime; if it fails, retry without VAD.
        segments, _info = model.transcribe(audio, **kwargs)

    text = "".join(s.text for s in segments).strip()
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
