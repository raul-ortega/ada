#!/usr/bin/env python3
"""interim-note.py — short spoken progress note for ada.

Given the tool the agent is using, the command it runs (when available) and
the conversation language, produces a very short note that ada speaks WHILE it
works, so the user hears that the steps are progressing (not only the final
answer). For shell commands the note describes WHAT is being done in a few
words ("Checking the repository…", "Compiling the project…") WITHOUT naming
files; unknown commands fall back to a generic note. Shared by the two voice
entry points: the `ada` CLI (scripts/oc-interim.py watcher) and the ada-voice
plugin (plugin/ada-voice/index.js).

Usage:
  interim-note.py --tool NAME [--cmd TEXT] [--lang auto|es|en|...] [--sample TEXT]

  --tool    tool name from the event (shell, read, edit, …); an unknown tool
            falls back to a generic "still working" note.
  --cmd     command text of shell tools (used to describe what runs). Without
            it, shell tools get the generic note.
  --lang    note language. "auto" (default) detects it from --sample with the
            same function-word heuristic as speak.sh; with no/undetectable
            sample it resolves to Spanish.
  --sample  text used for language detection when --lang auto (the user's last
            message / utterance). Optional.

Output (stdout): a single JSON object {"lang": "<resolved>", "note": "<phrase>"}.
The note is EMPTY ("") when ada is already speaking through the command itself
(e.g. the tts-speak skill): the caller must then say nothing. The caller speaks
<note> with `speak.sh --lang <lang>` so the short note is not re-detected (a
2-5 word note has too few function words to detect reliably).

Always exits 0 and always prints valid JSON: a missing note must never break
the voice pipeline.
"""
import argparse
import json
import os
import re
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


# category → {lang: phrase}. Kept very short (a few words).
_PHRASES = {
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

# ---------------------------------------------------------------------------
# Shell commands: rule-based description in a few words, never naming files.
# key → {lang: phrase}. The generic fallback reuses the old shell phrase.
# ---------------------------------------------------------------------------

_CMD_PHRASES = {
    "shell": {  # generic fallback (unknown command)
        "es": "Ejecutando un comando…", "en": "Running a command…",
        "fr": "J'exécute une commande…", "de": "Ich führe einen Befehl aus…",
        "it": "Eseguo un comando…", "pt": "Executando um comando…",
        "ca": "Executant una ordre…",
    },
    "git_check": {
        "es": "Revisando el repositorio…", "en": "Checking the repository…",
        "fr": "Je vérifie le dépôt…", "de": "Ich prüfe das Repository…",
        "it": "Controllo il repository…", "pt": "Verificando o repositório…",
        "ca": "Revisant el repositori…",
    },
    "git_save": {
        "es": "Guardando cambios en git…", "en": "Saving changes to git…",
        "fr": "J'enregistre les changements…", "de": "Ich speichere Änderungen…",
        "it": "Salvo le modifiche…", "pt": "Salvando alterações no git…",
        "ca": "Desant canvis a git…",
    },
    "git_sync": {
        "es": "Sincronizando el repositorio…", "en": "Syncing the repository…",
        "fr": "Je synchronise le dépôt…", "de": "Ich synchronisiere das Repository…",
        "it": "Sincronizzo il repository…", "pt": "Sincronizando o repositório…",
        "ca": "Sincronitzant el repositori…",
    },
    "git_other": {
        "es": "Trabajando con git…", "en": "Working with git…",
        "fr": "Je travaille avec git…", "de": "Ich arbeite mit git…",
        "it": "Lavoro con git…", "pt": "Trabalhando com o git…",
        "ca": "Treballant amb git…",
    },
    "list": {
        "es": "Revisando el directorio…", "en": "Listing the directory…",
        "fr": "Je liste le répertoire…", "de": "Ich liste das Verzeichnis…",
        "it": "Listo la directory…", "pt": "Listando o diretório…",
        "ca": "Llistant el directori…",
    },
    "read_file": {
        "es": "Leyendo un archivo…", "en": "Reading a file…",
        "fr": "Je lis un fichier…", "de": "Ich lese eine Datei…",
        "it": "Leggo un file…", "pt": "Lendo um arquivo…",
        "ca": "Llegint un fitxer…",
    },
    "search": {
        "es": "Buscando en el proyecto…", "en": "Searching the project…",
        "fr": "Je cherche dans le projet…", "de": "Ich durchsuche das Projekt…",
        "it": "Cerco nel progetto…", "pt": "Procurando no projeto…",
        "ca": "Cercant al projecte…",
    },
    "build": {
        "es": "Compilando el proyecto…", "en": "Building the project…",
        "fr": "Je compile le projet…", "de": "Ich baue das Projekt…",
        "it": "Compilo il progetto…", "pt": "Compilando o projeto…",
        "ca": "Compilant el projecte…",
    },
    "test": {
        "es": "Ejecutando las pruebas…", "en": "Running the tests…",
        "fr": "J'exécute les tests…", "de": "Ich führe die Tests aus…",
        "it": "Eseguo i test…", "pt": "Executando os testes…",
        "ca": "Executant les proves…",
    },
    "run_app": {
        "es": "Ejecutando la aplicación…", "en": "Running the application…",
        "fr": "J'exécute l'application…", "de": "Ich starte die Anwendung…",
        "it": "Eseguo l'applicazione…", "pt": "Executando a aplicação…",
        "ca": "Executant l'aplicació…",
    },
    "install": {
        "es": "Instalando dependencias…", "en": "Installing dependencies…",
        "fr": "J'installe des dépendances…", "de": "Ich installiere Abhängigkeiten…",
        "it": "Installo dipendenze…", "pt": "Instalando dependências…",
        "ca": "Instalant dependències…",
    },
    "download": {
        "es": "Descargando de la red…", "en": "Downloading from the web…",
        "fr": "Je télécharge sur le réseau…", "de": "Ich lade aus dem Netz…",
        "it": "Scarico dalla rete…", "pt": "Baixando da rede…",
        "ca": "Descarregant de la xarxa…",
    },
    "script": {
        "es": "Ejecutando un script…", "en": "Running a script…",
        "fr": "J'exécute un script…", "de": "Ich führe ein Skript aus…",
        "it": "Eseguo uno script…", "pt": "Executando um script…",
        "ca": "Executant un script…",
    },
    "process": {
        "es": "Revisando procesos…", "en": "Checking processes…",
        "fr": "Je vérifie les processus…", "de": "Ich prüfe die Prozesse…",
        "it": "Controllo i processi…", "pt": "Verificando processos…",
        "ca": "Revisant processos…",
    },
    "remove": {
        "es": "Eliminando archivos…", "en": "Removing files…",
        "fr": "Je supprime des fichiers…", "de": "Ich lösche Dateien…",
        "it": "Elimino i file…", "pt": "Removendo arquivos…",
        "ca": "Eliminant fitxers…",
    },
    "move": {
        "es": "Modificando archivos…", "en": "Updating files…",
        "fr": "Je modifie des fichiers…", "de": "Ich ändere Dateien…",
        "it": "Modifico i file…", "pt": "Modificando arquivos…",
        "ca": "Modificant fitxers…",
    },
    "system": {
        "es": "Comprobando el sistema…", "en": "Checking the system…",
        "fr": "Je vérifie le système…", "de": "Ich prüfe das System…",
        "it": "Controllo il sistema…", "pt": "Verificando o sistema…",
        "ca": "Comprovant el sistema…",
    },
    "container": {
        "es": "Gestionando contenedores…", "en": "Managing containers…",
        "fr": "Je gère des conteneurs…", "de": "Ich verwalte Container…",
        "it": "Gestisco i container…", "pt": "Gerenciando contêineres…",
        "ca": "Gestionant contenidors…",
    },
    "network": {
        "es": "Trabajando con la red…", "en": "Working over the network…",
        "fr": "Je travaille sur le réseau…", "de": "Ich arbeite im Netzwerk…",
        "it": "Lavoro sulla rete…", "pt": "Trabalhando na rede…",
        "ca": "Treballant amb la xarxa…",
    },
    "sleep": {
        "es": "Esperando un momento…", "en": "Waiting a moment…",
        "fr": "J'attends un instant…", "de": "Ich warte einen Moment…",
        "it": "Aspetto un momento…", "pt": "Aguardando um momento…",
        "ca": "Esperant un moment…",
    },
    "media": {
        "es": "Procesando un multimedia…", "en": "Processing media…",
        "fr": "Je traite un média…", "de": "Ich verarbeite Medien…",
        "it": "Elaboro un multimedia…", "pt": "Processando uma mídia…",
        "ca": "Processant un multimedia…",
    },
}

# base command → key (first match wins; see _cmd_key for the special cases)
_BASE_MAP = {
    "ls": "list", "dir": "list", "vdir": "list", "tree": "list",
    "cat": "read_file", "head": "read_file", "tail": "read_file",
    "less": "read_file", "more": "read_file", "bat": "read_file", "zcat": "read_file",
    "grep": "search", "egrep": "search", "fgrep": "search", "rg": "search",
    "ag": "search", "find": "search", "locate": "search", "ack": "search",
    "make": "build", "cmake": "build", "ninja": "build", "gcc": "build",
    "g++": "build", "clang": "build", "cc": "build", "tsc": "build",
    "webpack": "build", "vite": "build", "gradle": "build", "mvn": "build",
    "dotnet": "build", "xcodebuild": "build", "platformio": "build", "pio": "build",
    "pytest": "test", "jest": "test", "vitest": "test", "mocha": "test",
    "rspec": "test", "phpunit": "test", "nose": "test",
    "curl": "download", "wget": "download",
    "python": "script", "python3": "script", "node": "script", "deno": "script",
    "perl": "script", "ruby": "script", "php": "script", "lua": "script",
    "ps": "process", "pgrep": "process", "pkill": "process", "kill": "process",
    "top": "process", "htop": "process", "jobs": "process", "lsof": "process",
    "fuser": "process",
    "rm": "remove", "shred": "remove",
    "cp": "move", "mv": "move", "mkdir": "move", "rmdir": "move", "touch": "move",
    "ln": "move", "chmod": "move", "chown": "move", "tar": "move", "zip": "move",
    "unzip": "move", "gzip": "move",
    "systemctl": "system", "service": "system", "journalctl": "system",
    "df": "system", "du": "system", "free": "system", "uptime": "system",
    "uname": "system", "hostname": "system", "date": "system",
    "timedatectl": "system", "dmesg": "system", "whoami": "system",
    "pwd": "system", "id": "system",
    "docker": "container", "podman": "container", "kubectl": "container",
    "helm": "container",
    "ssh": "network", "scp": "network", "sftp": "network", "rsync": "network",
    "ping": "network", "nc": "network", "netstat": "network", "ss": "network",
    "ip": "network", "ifconfig": "network", "dig": "network",
    "nslookup": "network", "traceroute": "network",
    "sleep": "sleep",
    "ffmpeg": "media", "ffprobe": "media", "convert": "media",
    "magick": "media", "sox": "media",
}

# wrappers/env-prefixes stripped from the head of a command
_WRAPPERS = {"timeout", "sudo", "nohup", "time", "env", "builtin", "command", "xtrace"}
# segments that only set the scene (dropped when picking the main segment)
_SKIP_SEGS = {"cd", "export", "source", "set", "alias", "ulimit", "pushd", "popd", "eval"}

_GIT_CHECK = {"status", "diff", "log", "branch", "show", "tag", "blame", "remote", "config", "rev-parse", "describe"}
_GIT_SAVE = {"add", "commit", "stash"}
_GIT_SYNC = {"push", "pull", "fetch", "merge", "rebase", "clone"}

_SCRIPT_EXTS = (".sh", ".bash", ".zsh", ".py", ".js", ".mjs", ".cjs", ".ts", ".pl", ".rb")


def _cmd_segments(cmd: str):
    """Split a command line into candidate segments (&&/||/;/newline), dropping
    the ones that only set the scene (cd, export, …). Returns [] if none."""
    segs = re.split(r"&&|\|\||;|\n", cmd or "")
    out = []
    for s in segs:
        s = s.strip()
        if not s:
            continue
        toks = s.split()
        first = toks[0].lower() if toks else ""
        if first in _SKIP_SEGS:
            continue
        out.append(s)
    return out


def _cmd_tokens(seg: str):
    """Tokens of one segment, with wrappers/env-assignments stripped. Pipes are
    cut first (the left side carries the action)."""
    seg = seg.split("|")[0].strip()
    try:
        import shlex
        toks = shlex.split(seg, posix=True)
    except Exception:
        toks = seg.split()
    out = []
    skip_next = False
    for t in toks:
        if skip_next:
            skip_next = False
            continue
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t):
            continue  # ENV=value prefix
        low = t.lower()
        if low in _WRAPPERS:
            if low == "timeout":
                skip_next = True  # the duration argument
            continue
        out.append(t)
    return out


def _npm_style_key(toks):
    """npm/pnpm/yarn/bun: the subcommand after an optional 'run' decides."""
    rest = [t.lower() for t in toks[1:] if not t.startswith("-")]
    if "run" in rest:
        rest = rest[rest.index("run") + 1:]
    if not rest:
        return ""
    sub = rest[0]
    if sub in ("test", "vitest", "jest"):
        return "test"
    if sub in ("build", "compile", "pack"):
        return "build"
    if sub in ("install", "i", "add", "ci"):
        return "install"
    if sub in ("start", "serve", "dev", "preview", "watch"):
        return "run_app"
    return ""


def _cmd_key(tool: str, cmd: str) -> str:
    """Rule-based key for the note phrase. "" → generic shell note."""
    cat = _cat(tool)
    if cat != "shell":
        return ""  # non-shell tools use the category phrase
    cmd = (cmd or "").strip()
    if not cmd:
        return ""
    segs = _cmd_segments(cmd)
    if not segs:
        return ""
    toks = _cmd_tokens(segs[0])
    if not toks:
        return ""
    base = os.path.basename(toks[0]).lower()
    if not base or base in (".", "..", "/"):
        return ""
    # script files: ./run_tests.sh → test, ./build.sh → build, other → script
    if base.endswith(_SCRIPT_EXTS):
        if "test" in base:
            return "test"
        if "build" in base:
            return "build"
        return "script"
    if base == "git":
        sub = ""
        for t in toks[1:]:
            if t.startswith("-"):
                continue
            sub = t.lower()
            break
        if sub in _GIT_CHECK:
            return "git_check"
        if sub in _GIT_SAVE:
            return "git_save"
        if sub in _GIT_SYNC:
            return "git_sync"
        return "git_other"
    if base in ("npm", "pnpm", "yarn", "bun"):
        return _npm_style_key(toks)
    if base == "go":
        sub = toks[1].lower() if len(toks) > 1 and not toks[1].startswith("-") else ""
        return {"build": "build", "install": "build", "test": "test", "run": "run_app"}.get(sub, "")
    if base == "cargo":
        sub = toks[1].lower() if len(toks) > 1 and not toks[1].startswith("-") else ""
        return {"build": "build", "check": "build", "test": "test", "run": "run_app", "install": "install"}.get(sub, "")
    if base == "make":
        sub = toks[1].lower() if len(toks) > 1 and not toks[1].startswith("-") else ""
        return "test" if "test" in sub or "check" in sub else "build"
    if base in ("pip", "pip3", "apt", "apt-get", "dnf", "yum", "pacman", "zypper", "apk"):
        flat = " ".join(t.lower() for t in toks[1:4])
        if "install" in flat or "upgrade" in flat or "remove" in flat:
            return "install"
        return ""
    if base == "python" or base == "python3":
        # python -m pytest / unittest → test
        for i, t in enumerate(toks[1:], 1):
            if t == "-m" and i + 1 < len(toks):
                mod = toks[i + 1].lower()
                if mod in ("pytest", "unittest", "nose"):
                    return "test"
                break
        return "script"
    return _BASE_MAP.get(base, "")


def note_for(tool: str, lang: str, cmd: str = "") -> str:
    """Phrase for a tool call. Empty string = say nothing (e.g. commands that
    make ada speak themselves: the tts-speak skill)."""
    if _cat(tool) == "shell" and "speak.sh" in (cmd or ""):
        return ""  # ada is already talking through this command
    key = _cmd_key(tool, cmd)
    if key:
        table = _CMD_PHRASES.get(key)
        if table:
            return table.get(lang) or table["en"]
    cat = _cat(tool)
    if cat == "shell":
        table = _CMD_PHRASES["shell"]
        return table.get(lang) or table["en"]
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
    ap.add_argument("--cmd", default="", help="command text (shell tools)")
    ap.add_argument("--lang", default="auto", help="note language (auto = detect from --sample)")
    ap.add_argument("--sample", default="", help="text for language detection when --lang auto")
    args = ap.parse_args()

    lang = resolve_lang(args.lang, args.sample)
    note = note_for(args.tool, lang, args.cmd)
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