#!/usr/bin/env python3
"""speakable.py — converts an OpenCode reply into speakable text.

stdin → stdout. Strips markdown (code, links, tables, emphasis…), emojis and
limits the length for read-aloud.

Options:
  --max N   max characters (0 = no limit; default 0). When cutting, prefers
            to end at a sentence and warns that the rest is in the session.
"""
import argparse
import re
import sys

# Castilian function words to decide the language of the truncation notice
# (the voice speaks it, so it must follow the language of the text, like
# the TTS does).
_ES_FUNCTION_WORDS = {
    "el", "la", "los", "las", "un", "una", "uns", "unas", "de", "del", "en",
    "que", "por", "para", "con", "sin", "se", "su", "sus", "te", "ti", "mi",
    "tu", "es", "son", "está", "están", "estoy", "hay", "ser", "estar",
    "como", "pero", "si", "sí", "no", "también", "muy", "más", "ya", "todo",
    "todos", "esta", "este", "eso", "ese", "esto", "ha", "han", "fue", "era",
    "puede", "pueden", "qué", "cuál", "cuando", "donde", "porque",
}


def _looks_spanish(t: str) -> bool:
    """Cheap heuristic: proportion of Castilian function words."""
    words = re.findall(r"[a-záéíóúñü]+", t.lower())
    if len(words) < 4:
        return False
    hits = sum(1 for w in words if w in _ES_FUNCTION_WORDS)
    return hits / len(words) >= 0.15


def to_speakable(t: str) -> str:
    t = re.sub(r"```.*?```", " [código] ", t, flags=re.S)   # code blocks
    t = re.sub(r"~~~.*?~~~", " [código] ", t, flags=re.S)
    t = re.sub(r"`([^`]*)`", r"\1", t)                       # inline code
    t = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", t)          # images
    t = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", t)           # links
    t = re.sub(r"(?m)^\s{0,3}#{1,6}\s*", "", t)              # headings
    t = re.sub(r"(?m)^\s{0,3}>\s?", "", t)                   # quotes
    t = re.sub(r"(?m)^\s{0,3}([-*+]|\d+\.)\s+", "", t)       # bullets/lists
    t = re.sub(r"[*_~]+", "", t)                             # emphasis
    t = re.sub(r"(?m)^\s*\|.*\|\s*$", " ", t)                # table rows
    # Emojis and graphic symbols (the voice would read them or skip them):
    # pictograms/faces/symbols (1F000-1FAFF), misc (2600-27BF),
    # decorative arrows (2B00-2BFF), variation selector and ZWJ.
    t = re.sub(r"[\U0001F000-\U0001FAFF\u2600-\u26FF\u2700-\u27BF\u2B00-\u2BFF\uFE0F\u200D]", "", t)
    t = re.sub(r"\s+", " ", t)
    return t.strip()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--max", type=int, default=0)
    args = ap.parse_args()

    t = to_speakable(sys.stdin.read())
    if args.max and len(t) > args.max:
        cut = t[: args.max]
        # Prefer cutting at the last sentence if it is past the halfway point.
        m = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "), cut.rfind(".\n"))
        if m > args.max // 2:
            cut = cut[: m + 1]
        # The notice follows the language of the text (the voice speaks it
        # just like the TTS does).
        aviso = ("El resto está en la sesión." if _looks_spanish(cut)
                 else "The rest is in the session.")
        t = cut.rstrip(" .,;") + "… " + aviso
    if t:
        sys.stdout.write(t + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
