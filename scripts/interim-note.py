#!/usr/bin/env python3
"""interim-note.py — short spoken progress note for ada.

Given the text the agent writes in a step (its narration between tool
calls), produces a very short note — the first sentence(s), cleaned of
markdown — that ada speaks WHILE it works, so the user follows what the
agent is answering at each iteration (not only the final answer, and not
the raw commands). Shared by the two voice entry points: the `ada` CLI
(scripts/oc-interim.py watcher) and the ada-voice plugin
(plugin/ada-voice/index.js).

Usage:
  interim-note.py --text NARRATION [--max-chars 160] [--lang auto] [--sample TEXT]

  --text      the assistant text of the step (the full text part).
  --max-chars soft cap for the note; longer notes are trimmed at a
              sentence boundary (default 160 ≈ a few seconds of speech).
  --lang      note language. "auto" (default): detected from --text itself
              (the voice follows the text's language, like the final
              summary); if the text has no detectable function words it
              falls back to --sample and then to Spanish. An explicit
              code (es|en|fr|de|it|pt|ca) always wins.
  --sample    fallback text for language detection (the user's last
              message / utterance). Optional.

Output (stdout): a single JSON object {"lang": "<resolved>", "note": "<phrase>"}.
The note is EMPTY ("") when there is nothing worth speaking (no/empty
text): the caller must then say nothing. The caller speaks <note> with
`speak.sh --lang <lang>` so the short note is not re-detected (a few-word
note has too few function words to detect reliably).

Always exits 0 and always prints valid JSON: a missing note must never
break the voice pipeline.
"""
import argparse
import json
import re
import sys

# ---------------------------------------------------------------------------
# Language detection: function words per language (ported from speak.sh's
# detect_lang). Strong words (distinctive of the language) count x2, weak
# words (shared with neighbours) count x1. Text is lowercased and de-accented
# first. Highest score wins; ties resolve in a fixed order.
# ---------------------------------------------------------------------------

ES_S = "los las muy pero porque esto ese esa eso cada tambien ahora gracias buenas dias".split()
ES_W = "de la el un una por para con sin sobre entre cuando donde ser son esta estamos estan yo tu su mis tus mas hay fue todo todos hola".split()
EN = "the of and to in that have it for not on with he you do at this but his by from they we her she or an will my one all would there their what so up out if about who get which go me when make can like time just him know take people into year your good some could them see other than then now look only come over think also back after use two how our work first well way even new want because any these give day most us is are was were been being has had did does am hello thanks thank please sorry i".split()
FR_S = "est sont ne pas plus pour avec dans sur sous vers chez bonjour merci oui non comme tout tous toute toutes etre avoir fait je tu elle nous vous ils elles du au aux".split()
FR_W = "le la les un une".split()
DE = "der die das den dem des und ist sind war waren ich du er sie es wir ihr nicht ein eine einer auch mit auf fur zum zur im am um hallo danke bitte".split()
IT_S = "dello della delle dei degli sono questo questa quello quella molto anche chi dove quando perche vorrei volevo posso puoi deve bisogna credo penso ancora gia piu quindi abbiamo stato stata nei negli sulle sopra dentro fuori non".split()
IT_W = "il lo gli le i un uno una ma per e che".split()
PT_S = "nao voce isso essa esse muito tambem obrigado um uma os as do da dos das".split()
PT_W = "de que com por para ele ela eles nos o".split()
CA_S = "els seu seva dels nosaltres vostre adeu gracies quatre cinc sis vuit dotze amb".split()
CA_W = "el la un una que per com hola".split()

_STRONG = {"es": set(ES_S), "fr": set(FR_S), "it": set(IT_S), "pt": set(PT_S), "ca": set(CA_S)}
_WEAK = {"es": set(ES_W), "fr": set(FR_W), "it": set(IT_W), "pt": set(PT_W), "ca": set(CA_W)}
_FLAT = {"en": set(EN), "de": set(DE)}

# De-accent map (same as speak.sh's sed). Applied after lowercasing.
_ACC = {
    "á": "a", "à": "a", "â": "a", "ä": "a",
    "é": "e", "è": "e", "ê": "e", "ë": "e",
    "í": "i", "ì": "i", "î": "i", "ï": "i",
    "ó": "o", "ò": "o", "ô": "o", "ö": "o",
    "ú": "u", "ù": "u", "û": "u", "ü": "u",
    "ñ": "n", "ç": "c", "ø": "o", "å": "a", "ÿ": "y",
}


def _normalize(text: str) -> str:
    return "".join(_ACC.get(ch, ch) for ch in text.lower())


def _lang_scores(text: str) -> dict:
    """Function-word scores per language (0 for every language = no signal)."""
    toks = re.findall(r"[a-z]+", _normalize(text or ""))
    score = {"es": 0, "ca": 0, "pt": 0, "fr": 0, "it": 0, "de": 0, "en": 0}
    for w in toks:
        if w in _STRONG["es"]:
            score["es"] += 2
        elif w in _WEAK["es"]:
            score["es"] += 1
        if w in _FLAT["en"]:
            score["en"] += 1
        if w in _STRONG["fr"]:
            score["fr"] += 2
        elif w in _WEAK["fr"]:
            score["fr"] += 1
        if w in _FLAT["de"]:
            score["de"] += 1
        if w in _STRONG["it"]:
            score["it"] += 2
        elif w in _WEAK["it"]:
            score["it"] += 1
        if w in _STRONG["pt"]:
            score["pt"] += 2
        elif w in _WEAK["pt"]:
            score["pt"] += 1
        if w in _STRONG["ca"]:
            score["ca"] += 2
        elif w in _WEAK["ca"]:
            score["ca"] += 1
    return score


def detect_lang_maybe(text: str):
    """Best language or None when there is no signal at all."""
    score = _lang_scores(text)
    # Order matters for ties: earliest wins (same order as speak.sh).
    best, bv = "es", score["es"]
    for lang in ("ca", "pt", "fr", "it", "de", "en"):
        if score[lang] > bv:
            bv, best = score[lang], lang
    return best if bv > 0 else None


def detect_lang(text: str) -> str:
    """Function-word heuristic → language code (es|en|fr|de|it|pt|ca)."""
    return detect_lang_maybe(text) or "es"


# ---------------------------------------------------------------------------
# Markdown stripping + sentence-aware trimming (same spirit as
# spoken-summary.py's local fallback: the note is a few spoken sentences).
# ---------------------------------------------------------------------------

def _strip_markdown(t: str) -> str:
    """Remove markdown syntax + unspeakable tokens (paths, URLs, file names).

    The voice would read "/tmp/opencode/injection" letter by letter ("slash
    tmp opencode …"), so path-like tokens and files with an extension are
    dropped: what remains is plain speakable prose.
    """
    t = re.sub(r"```.*?```", " ", t, flags=re.S)        # fenced code blocks
    t = re.sub(r"`([^`]*)`", r"\1", t)                   # inline code
    t = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", t)      # images → alt text
    t = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", t)       # links → text
    t = re.sub(r"^\s{0,3}#{1,6}\s*", "", t, flags=re.M)  # headings
    t = re.sub(r"^\s{0,3}>\s?", "", t, flags=re.M)       # blockquotes
    t = re.sub(r"^\s{0,3}[-*+]\s+", "", t, flags=re.M)   # bullet markers
    t = re.sub(r"^\s{0,3}\d+[.)]\s+", "", t, flags=re.M) # numbered lists
    t = re.sub(r"^\s{0,3}(-{3,}|\*{3,})\s*$", " ", t, flags=re.M)  # rules
    t = re.sub(r"\*\*|__|~~|\*", "", t)                  # bold / strike
    # URLs and path-like tokens (both sides ≥ 2 chars so "y/o" or "1/2" survive).
    t = re.sub(r"(?:https?|ftp)://\S+", " ", t)
    t = re.sub(r"(?:[A-Za-z]:[\\/]\S+|(?:~/|\./|/|\.\./)?[\w.\-+]{2,}/[\w.\-+/]*)", " ", t)
    t = re.sub(r"(?<![\w])(?:[\w.\-+/]{1,60})?\.(?:py|sh|bash|zsh|js|jsx|ts|tsx|json|jsonl|md|txt|log|ya?ml|toml|ini|cfg|conf|onnx|wav|mp3|raw|err|out|csv|tmp)\b", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    if len(t) >= 2 and t[0] == t[-1] and t[0] in "\"'“”‘’":
        t = t[1:-1].strip()
    return t


def _sentences(t: str) -> list:
    # Split on . ! ? (also es “…» etc.) followed by whitespace.
    return [s for s in re.split(r"(?<=[.!?…])\s+", t) if s.strip()]


def trim_sentences(t: str, max_chars: int) -> str:
    """First sentence(s) up to max_chars (sentence-boundary trimmed)."""
    t = _strip_markdown(t)
    if not t:
        return ""
    parts = _sentences(t) or [t]
    out = parts[0]
    for p in parts[1:]:
        if len(out) + len(p) + 1 <= max_chars:
            out = out + " " + p
        else:
            break
    out = re.sub(r"\s+", " ", out).strip()
    if len(out) > max_chars:  # first sentence alone is too long → word-cut
        out = out[:max_chars].rsplit(" ", 1)[0].rstrip(" ,;:")
    return out


def note_for_text(text: str, max_chars: int = 120) -> str:
    """The spoken note for a step's narration ("" = say nothing)."""
    return trim_sentences(text or "", max_chars)


def resolve_lang(lang: str, text: str, sample: str) -> str:
    """Explicit code wins; "auto" detects from the text, then the sample."""
    lang = (lang or "auto").strip().lower()
    if lang and lang != "auto":
        # Accept es-ES / es_ES style too; keep the base code.
        return lang.split("-")[0].split("_")[0]
    return detect_lang_maybe(text) or detect_lang_maybe(sample) or "es"


def main() -> int:
    ap = argparse.ArgumentParser(description="short spoken progress note for ada")
    ap.add_argument("--text", default="", help="assistant text of the step")
    ap.add_argument("--max-chars", type=int, default=160, help="note soft cap")
    ap.add_argument("--lang", default="auto", help="note language (auto = detect from --text)")
    ap.add_argument("--sample", default="", help="fallback text for language detection")
    args = ap.parse_args()

    note = note_for_text(args.text, max(40, args.max_chars))
    lang = resolve_lang(args.lang, note or args.text, args.sample)
    # Always valid JSON; never raise (the voice pipeline must not break).
    sys.stdout.write(json.dumps({"lang": lang, "note": note}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        # Last-resort fallback: an empty note so the caller stays silent.
        sys.stdout.write(json.dumps({"lang": "es", "note": ""}))
        sys.exit(0)