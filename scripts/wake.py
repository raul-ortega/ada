#!/usr/bin/env python3
"""wake.py — wake-word filter for ada.

Input: the transcription on stdin.
Config:  ADA_WAKE_WORD (empty → always exit 0, no filter).

Exits 0 if the text contains the wake-word (or none is configured);
1 if it does not. The comparison is case-, accent- and punctuation-
insensitive and requires a word boundary ("ada" matches "Oye, ADA!" but
NOT "nada" or "cada").
"""
import os
import re
import sys
import unicodedata


def norm(s: str) -> str:
    """lowercase, no accents, no punctuation, collapsed whitespace."""
    s = s.lower()
    s = unicodedata.normalize("NFD", s)
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def main() -> int:
    wake = norm(os.environ.get("ADA_WAKE_WORD", ""))
    if not wake:
        return 0
    text = norm(sys.stdin.read())
    pattern = r"(?<![a-z0-9])" + re.escape(wake) + r"(?![a-z0-9])"
    return 0 if re.search(pattern, text) else 1


if __name__ == "__main__":
    sys.exit(main())
