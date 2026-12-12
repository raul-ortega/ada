#!/usr/bin/env python3
"""oc-parse.py — parses the JSONL of `opencode run --format json` for ada.

Usage: oc-parse.py <output.jsonl> <session-file>

- Prints to stdout the FINAL REPLY (the text parts of the last step;
  intermediate tool steps are dropped — if the last step has no text,
  nothing is printed).
- Saves the sessionID to <session-file> (to reuse the session).
- Exit 0 if the reply is ok; exit 1 if there were error events.
"""
import json
import sys


def main() -> int:
    if len(sys.argv) != 3:
        print("usage: oc-parse.py <output.jsonl> <session-file>", file=sys.stderr)
        return 1
    path, sess_file = sys.argv[1], sys.argv[2]

    sid = ""
    errors: list[str] = []
    last_step_texts: list[str] = []  # texts of the last step_start

    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not sid and ev.get("sessionID"):
                sid = ev["sessionID"]
            etype = ev.get("type")
            if etype == "step_start":
                last_step_texts = []
            elif etype == "text":
                part = ev.get("part") or {}
                if part.get("type") == "text" and part.get("text"):
                    last_step_texts.append(part["text"])
            elif etype == "error":
                msg = (ev.get("error") or {}).get("message") or "unknown error"
                errors.append(msg)

    if sid:
        with open(sess_file, "w", encoding="utf-8") as fh:
            fh.write(sid + "\n")

    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1

    sys.stdout.write("".join(last_step_texts))
    return 0


if __name__ == "__main__":
    sys.exit(main())
