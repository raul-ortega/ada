#!/usr/bin/env python3
"""interim-note.py — short spoken progress note for ada.

Given the tool the agent is using and the conversation language, produces a
very short note ("Running a command…") that ada speaks WHILE it works, so the
user hears that the steps are progressing (not only the final answer). Shared
by the two voice entry points: the `ada` CLI (scripts/oc-interim.py watcher)
and the ada-voice plugin (plugin/ada-voice/index.js).

Usage:
  interim-note.py --tool NAME [--lang auto|es|en|fr|de|it|pt|ca] [--sample TEXT]

  --tool    tool name from the event (shell, read, edit, …); an unknown tool
            falls back to a generic "still working" note.
  --lang    note language. "auto" (default) detects it from --sample with the
            same function-word heuristic as speak.sh; with no/undetectable
            sample it resolves to Spanish.
  --sample  text used for language detection when --lang auto (the user's last
            message / utterance). Optional.

Output (stdout): a single JSON object {"lang": "<resolved>", "note": "<phrase>"}.
The caller speaks <note> with `speak.sh --lang <lang>` so the short note is not
re-detected (a 2-3 word note has too few function words to detect reliably).

Always exits 0 and always prints valid JSON: a missing note must never break
the voice pipeline.
"""
import argparse
import json
import sys

# ---------------------------------------------------------------------------
# Language detection: function words per language (ported from speak.sh's
# detect_lang). Strong words (distinctive of the language) count x2, weak
# words (shared with neighbours) count x1. Text is lowercased and de-accented
# first. Highest score wins; ties and empty text resolve to Spanish (the
# fallback used by speak.sh too).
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


def detect_lang(text: str) -> str:
    """Function-word heuristic → language code (es|en|fr|de|it|pt|ca)."""
    import re

    toks = re.findall(r"[a-z]+", _normalize(text or ""))
    if not toks:
        return "es"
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
    # Order matters for ties: earliest wins (same order as speak.sh).
    best, bv = "es", score["es"]
    for lang in ("ca", "pt", "fr", "it", "de", "en"):
        if score[lang] > bv:
            bv, best = score[lang], lang
    return best if bv > 0 else "es"


# ---------------------------------------------------------------------------
# Tool name → category, and category → short phrase per language.
# ---------------------------------------------------------------------------

def _cat(tool: str) -> str:
    t = (tool or "").strip().lower()
    if t in ("shell", "bash", "sh", "execute"):
        return "shell"
    if t in ("read", "open", "view"):
        return "read"
    if t in ("edit", "write", "patch", "multiedit", "writefile", "create"):
        return "edit"
    if t in ("glob", "list", "ls", "find", "dir"):
        return "glob"
    if t in ("grep", "search", "ripgrep", "code_search"):
        return "grep"
    if t in ("websearch", "webfetch", "web", "search_internet", "browser"):
        return "web"
    if t in ("task", "subagent", "agent", "delegate"):
        return "task"
    return "default"


# category → {lang: phrase}. Kept very short ("en pocas palabras").
_PHRASES = {
    "shell": {
        "es": "Ejecutando un comando…", "en": "Running a command…",
        "fr": "J'exécute une commande…", "de": "Ich führe einen Befehl aus…",
        "it": "Eseguo un comando…", "pt": "Executando um comando…",
        "ca": "Executant una ordre…",
    },
    "read": {
        "es": "Revisando archivos…", "en": "Reading files…",
        "fr": "Je lis des fichiers…", "de": "Ich lese Dateien…",
        "it": "Leggo i file…", "pt": "Lendo arquivos…",
        "ca": "Revisant fitxers…",
    },
    "edit": {
        "es": "Modificando archivos…", "en": "Editing files…",
        "fr": "Je modifie des fichiers…", "de": "Ich ändere Dateien…",
        "it": "Modifico i file…", "pt": "Editando arquivos…",
        "ca": "Modificant fitxers…",
    },
    "glob": {
        "es": "Buscando archivos…", "en": "Looking for files…",
        "fr": "Je cherche des fichiers…", "de": "Ich suche Dateien…",
        "it": "Cerco file…", "pt": "Procurando arquivos…",
        "ca": "Cercant fitxers…",
    },
    "grep": {
        "es": "Buscando en el código…", "en": "Searching the code…",
        "fr": "Je cherche dans le code…", "de": "Ich durchsuche den Code…",
        "it": "Cerco nel codice…", "pt": "Procurando no código…",
        "ca": "Cercant al codi…",
    },
    "web": {
        "es": "Buscando en la web…", "en": "Searching the web…",
        "fr": "Je cherche sur le web…", "de": "Ich suche im Web…",
        "it": "Cerco sul web…", "pt": "Procurando na web…",
        "ca": "Cercant al web…",
    },
    "task": {
        "es": "Delegando en un subagente…", "en": "Delegating to a subagent…",
        "fr": "Je délègue à un sous-agent…", "de": "Ich delegiere an einen Subagenten…",
        "it": "Delego a un subagente…", "pt": "Delegando a um subagente…",
        "ca": "Delegant a un subagent…",
    },
    "default": {
        "es": "Sigo trabajando…", "en": "Still working…",
        "fr": "Je continue…", "de": "Ich arbeite weiter…",
        "it": "Continuo a lavorare…", "pt": "Continuo trabalhando…",
        "ca": "Continuo treballant…",
    },
}


def note_for(tool: str, lang: str) -> str:
    cat = _cat(tool)
    table = _PHRASES.get(cat, _PHRASES["default"])
    return table.get(lang) or table["en"]


def resolve_lang(lang: str, sample: str) -> str:
    lang = (lang or "auto").strip().lower()
    if lang and lang != "auto":
        # Accept es-ES / es_ES style too; keep the base code.
        return lang.split("-")[0].split("_")[0]
    return detect_lang(sample or "")


def main() -> int:
    ap = argparse.ArgumentParser(description="short spoken progress note for ada")
    ap.add_argument("--tool", default="", help="tool name from the event")
    ap.add_argument("--lang", default="auto", help="note language (auto = detect from --sample)")
    ap.add_argument("--sample", default="", help="text for language detection when --lang auto")
    args = ap.parse_args()

    lang = resolve_lang(args.lang, args.sample)
    note = note_for(args.tool, lang)
    # Always valid JSON; never raise (the voice pipeline must not break).
    sys.stdout.write(json.dumps({"lang": lang, "note": note}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        # Last-resort fallback: a generic English note so the caller has something.
        sys.stdout.write(json.dumps({"lang": "en", "note": "Still working…"}))
        sys.exit(0)