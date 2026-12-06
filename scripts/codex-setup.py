#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Make recall usable from Codex (stdlib only).

  codex-setup.py install     link the plugin, write the recall skill, merge hooks
  codex-setup.py uninstall   remove all three (other hooks and skills untouched)
  codex-setup.py refresh     after a plugin update: repoint an existing install
                             (does nothing when Codex support was never installed)

What `install` puts under $CODEX_HOME (default ~/.codex):

  recall                  symlink to this plugin's directory. Hooks and the skill
                          go through it, so a plugin update only moves the link.
  skills/recall/SKILL.md  the recall skill, with Codex-side paths.
  hooks.json              UserPromptSubmit / Stop / SessionStart entries that run
                          scripts/codex-hook.py. Existing entries are kept, and
                          the file is backed up before the first change.

Recording Codex sessions into the timeline does not need this: the Claude Code
hooks already mirror them (client/codex-mirror.py). This adds searching from
inside Codex, and keeps the timeline fed on days spent only in Codex.
"""
import os
import re
import json
import time
import shutil
import argparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOME = os.path.expanduser("~")
CODEX_HOME = os.environ.get("CODEX_HOME") or os.path.join(HOME, ".codex")
LINK = os.path.join(CODEX_HOME, "recall")
SKILL_DIR = os.path.join(CODEX_HOME, "skills", "recall")
HOOKS_FILE = os.path.join(CODEX_HOME, "hooks.json")
SKILL_SRC = os.path.join(ROOT, "skills", "recall", "SKILL.md")
# Identifies our hook commands: the script reached through the `recall` link.
MARK = os.path.join(os.sep + "recall", "scripts", "codex-hook.py")
OWNED = "<!-- installed by claude-code-recall (codex-setup.py); edits are overwritten -->"

SKILL_HEAD = """---
name: recall
description: "Search past Claude Code and Codex work to recall when something was done. Use for recall-style questions: when did I do X, remember when we did X, what was that error, how did I handle X last time, check the Claude sessions. Search the curated daily timeline first; drill into raw conversations only for an exact phrase, code snippet or error message."
---
"""


def hook_command(mode):
    # "|| true": a missing script (plugin removed, link left behind) must not
    # make python3 exit non-zero and fail the turn.
    return 'python3 "%s" %s 2>/dev/null || true' % (
        os.path.join(LINK, "scripts", "codex-hook.py"), mode)


def our_hooks():
    return {
        "UserPromptSubmit": {"type": "command", "command": hook_command("prompt"),
                             "timeout": 25, "statusMessage": "recall: checking past work...",
                             # The reading list is capped by recall-gate itself; Codex would
                             # otherwise move anything over ~2,500 tokens to a file.
                             "additionalContextLimit": 0},
        "Stop": {"type": "command", "command": hook_command("stop"), "timeout": 10},
        "SessionStart": {"type": "command", "command": hook_command("start"), "timeout": 10},
    }


def skill_text():
    """The Claude Code SKILL.md body with the script path spelled out: Codex does
    not tell a skill where it is installed."""
    with open(SKILL_SRC, "r", encoding="utf-8") as f:
        text = f.read()
    body = re.sub(r"\A---\n.*?\n---\n", "", text, count=1, flags=re.S)
    body = "\n\n".join(p for p in body.split("\n\n") if not p.startswith("`<skill dir>` below"))
    body = body.replace("<skill dir>", os.path.join(LINK, "skills", "recall"))
    body = body.replace(" (AskUserQuestion, candidates as options)", "")
    note = ("Sessions marked `Codex` in the results were held in Codex; the others in "
            "Claude Code. Their raw transcripts are under `$CONFIG/recall-codex/projects` "
            "and `$CONFIG/projects`.\n")
    return SKILL_HEAD + "\n" + OWNED + "\n" + body.rstrip("\n") + "\n\n" + note


def write_atomic(path, text):
    path = os.path.realpath(path)     # a symlinked file (dotfiles) stays a link
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def point_link():
    """Point $CODEX_HOME/recall at this plugin. Returns True when it changed."""
    if os.path.islink(LINK):
        if os.path.realpath(LINK) == os.path.realpath(ROOT):
            return False
        os.unlink(LINK)
    elif os.path.lexists(LINK):
        raise SystemExit("%s exists and is not a symlink; move it away first." % LINK)
    os.makedirs(CODEX_HOME, exist_ok=True)
    os.symlink(ROOT, LINK)
    return True


def write_skill():
    path = os.path.join(SKILL_DIR, "SKILL.md")
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            if OWNED not in f.read():
                raise SystemExit("%s was not written by this installer; move it away first." % path)
    write_atomic(path, skill_text())


def strip_ours(hooks):
    """Remove our commands from a hooks mapping in place. Returns how many."""
    removed = 0
    for event in list(hooks):
        groups = hooks[event]
        if not isinstance(groups, list):
            continue
        kept_groups = []
        for group in groups:
            handlers = group.get("hooks") if isinstance(group, dict) else None
            if not isinstance(handlers, list):
                kept_groups.append(group)
                continue
            kept = [h for h in handlers
                    if not (isinstance(h, dict) and MARK in str(h.get("command", "")))]
            removed += len(handlers) - len(kept)
            if kept:
                group["hooks"] = kept
                kept_groups.append(group)
            elif len(handlers) == 0:
                kept_groups.append(group)
        if kept_groups:
            hooks[event] = kept_groups
        elif groups:
            del hooks[event]
    return removed


def read_hooks():
    """hooks.json as a dict with a "hooks" object. A broken file is the user's to
    fix: stop rather than overwrite it."""
    data = {}
    if os.path.exists(HOOKS_FILE):
        with open(HOOKS_FILE, "r", encoding="utf-8") as f:
            try:
                data = json.load(f)
            except ValueError as e:
                raise SystemExit("%s is not valid JSON (%s); fix it first." % (HOOKS_FILE, e))
        if not isinstance(data, dict):
            raise SystemExit("%s is not a JSON object." % HOOKS_FILE)
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise SystemExit('%s: "hooks" is not an object.' % HOOKS_FILE)
    for event in our_hooks():
        if not isinstance(hooks.get(event, []), list):
            raise SystemExit('%s: "hooks.%s" is not a list.' % (HOOKS_FILE, event))
    return data


def merge_hooks(add):
    """Rewrite hooks.json with our entries added (add=True) or removed."""
    data = read_hooks()
    hooks = data["hooks"]
    before = json.dumps(data, sort_keys=True)
    strip_ours(hooks)
    if add:
        for event, handler in our_hooks().items():
            hooks.setdefault(event, []).append({"hooks": [handler]})
    if json.dumps(data, sort_keys=True) == before:
        return False
    if os.path.exists(HOOKS_FILE):
        shutil.copy2(HOOKS_FILE, "%s.bak-recall-%s" % (HOOKS_FILE, time.strftime("%Y%m%d-%H%M%S")))
    write_atomic(HOOKS_FILE, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    return True


def installed():
    return os.path.islink(LINK)


def cmd_install():
    if not os.path.isdir(CODEX_HOME):
        raise SystemExit("%s not found. Run Codex once, or set CODEX_HOME." % CODEX_HOME)
    read_hooks()                      # fail before changing anything
    point_link()
    write_skill()
    changed = merge_hooks(add=True)
    print("recall is set up for Codex:")
    print("  link   %s -> %s" % (LINK, ROOT))
    print("  skill  %s" % os.path.join(SKILL_DIR, "SKILL.md"))
    print("  hooks  %s (%s)" % (HOOKS_FILE, "updated" if changed else "already current"))
    print("Codex runs a new hook only after you have reviewed it: start Codex and approve")
    print("the three recall hooks. Until then the skill works, the hooks do not.")


def cmd_uninstall():
    path = os.path.join(SKILL_DIR, "SKILL.md")
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            ours = OWNED in f.read()
        if ours:
            os.unlink(path)
            try:
                os.rmdir(SKILL_DIR)
            except OSError:
                pass
    if os.path.islink(LINK):
        os.unlink(LINK)
    merge_hooks(add=False)            # last: a broken hooks.json stops only this step
    print("recall removed from Codex (%s)." % CODEX_HOME)


def cmd_refresh():
    if not installed():
        return
    if point_link():
        write_skill()
        merge_hooks(add=True)


def main():
    ap = argparse.ArgumentParser(description="Set up recall for Codex.")
    ap.add_argument("command", choices=("install", "uninstall", "refresh"))
    args = ap.parse_args()
    {"install": cmd_install, "uninstall": cmd_uninstall, "refresh": cmd_refresh}[args.command]()


if __name__ == "__main__":
    main()
