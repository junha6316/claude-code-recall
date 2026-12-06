#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Codex hook entrypoint (installed into $CODEX_HOME/hooks.json by codex-setup.py).

  codex-hook.py prompt   UserPromptSubmit: on a recall-style question, inject the
                         same reading list recall-gate.py gives Claude Code.
  codex-hook.py stop     Stop: mirror the session and feed the timeline.
  codex-hook.py start    SessionStart: same, so work done elsewhere shows up.

`stop` and `start` return at once; the work runs in a detached process.
Everything fails open: a broken hook must never block a Codex turn.
"""
import os
import sys
import json
import subprocess
import importlib.util

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
HOME = os.path.expanduser("~")
CONFIG_DIR = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(HOME, ".claude")
LOG_FILE = os.path.join(CONFIG_DIR, "scripts", "codex-hook.log")
INCLUDE_EXEC = os.environ.get("CCRECALL_CODEX_INCLUDE_EXEC") == "1"


def _first(*cands):
    for p in cands:
        if os.path.exists(p):
            return p
    return None


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def person_started(transcript_path):
    """False for `codex exec` runs, reviews and spawned sub-agents: nobody is
    asking those a recall question, and each lookup would cost them a search."""
    if not transcript_path:
        return True
    try:
        with open(transcript_path, "rb") as f:
            meta = json.loads(f.readline()).get("payload") or {}
    except (OSError, ValueError, AttributeError):
        return True
    source = meta.get("source")
    if isinstance(source, dict) or meta.get("thread_source") not in (None, "user"):
        return False
    if not INCLUDE_EXEC and (source == "exec" or meta.get("originator") == "codex_exec"):
        return False
    return True


def cmd_prompt(payload):
    if os.environ.get("CCRECALL_INTERNAL") or not person_started(payload.get("transcript_path")):
        return
    gate = _load(os.path.join(HERE, "recall-gate.py"), "ccrecall_gate")
    out = gate.run(payload)
    if out:
        print(out)


def cmd_background(mode):
    """Runs detached. Mirror first, then the same step the Claude Code hooks run."""
    os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
    log = open(LOG_FILE, "a", encoding="utf-8")
    run = lambda argv: subprocess.run([sys.executable] + argv, stdin=subprocess.DEVNULL,
                                      stdout=log, stderr=log)
    mirror = _first(os.path.join(ROOT, "client", "codex-mirror.py"),
                    os.path.join(HERE, "codex-mirror.py"))
    if mirror:
        run([mirror, "--quiet"])
    sync = os.path.join(ROOT, "client", "recall-sync.py")
    remote = (os.environ.get("RECALL_SERVER_URL") and os.environ.get("RECALL_TOKEN")) \
        or os.path.exists(os.path.join(CONFIG_DIR, "recall-remote.json"))
    if remote and os.path.exists(sync):
        run([sync, "--stop" if mode == "stop" else "--pull", "--log"])
    else:
        run([os.path.join(HERE, "work-timeline.py"), "--hook"])


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode == "background":
        cmd_background(sys.argv[2] if len(sys.argv) > 2 else "stop")
        return
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    if mode == "prompt":
        cmd_prompt(payload)
    elif mode in ("stop", "start"):
        if os.environ.get("CCRECALL_INTERNAL"):
            return
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "background", mode],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
