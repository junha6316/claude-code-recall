# -*- coding: utf-8 -*-
"""Remote mode turns the local build off: work-timeline.py --hook and
daily-synthesis.sh exit before touching their state or stamp files.

Every run uses a temp CLAUDE_CONFIG_DIR (and HOME), never the real ~/.claude.

Run: python3 -m unittest discover -s tests -v
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REMOTE_ENV = {"RECALL_SERVER_URL": "http://127.0.0.1:9", "RECALL_TOKEN": "t"}


def temp_config(case):
    """<tmp>/config, removed after the test. HOME becomes <tmp>/home: the macOS
    CLT python caches bytecode under ~/Library, which must not land in config."""
    tmp = tempfile.mkdtemp()
    case.addCleanup(shutil.rmtree, tmp, True)
    config = os.path.join(tmp, "config")
    os.makedirs(config)
    return config


def clean_env(config, **extra):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("RECALL_") and k != "CCRECALL_INTERNAL"}
    env.update(CLAUDE_CONFIG_DIR=config, HOME=os.path.join(os.path.dirname(config), "home"))
    env.update(extra)
    return env


def snapshot(root):
    """{relpath: (bytes, mtime_ns)} of every file under root."""
    out = {}
    for d, _, names in os.walk(root):
        for n in names:
            p = os.path.join(d, n)
            with open(p, "rb") as f:
                out[os.path.relpath(p, root)] = (f.read(), os.stat(p).st_mtime_ns)
    return out


def write_remote_json(config):
    with open(os.path.join(config, "recall-remote.json"), "w", encoding="utf-8") as f:
        json.dump({"url": "http://127.0.0.1:9", "token": "t"}, f)


class CmdHookTest(unittest.TestCase):
    def setUp(self):
        self.config = temp_config(self)
        env = mock.patch.dict(os.environ, clean_env(self.config), clear=True)
        env.start()
        self.addCleanup(env.stop)
        spec = importlib.util.spec_from_file_location(
            "work_timeline_remote", os.path.join(ROOT, "scripts", "work-timeline.py"))
        self.wt = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.wt)
        popen = mock.patch.object(self.wt.subprocess, "Popen")
        self.popen = popen.start()
        self.addCleanup(popen.stop)

    def write_state(self):
        os.makedirs(os.path.dirname(self.wt.STATE_FILE))
        with open(self.wt.STATE_FILE, "w", encoding="utf-8") as f:
            json.dump({"last_processed_epoch": 1, "last_tick_epoch": 2}, f)

    def test_recall_remote_json_skips_without_touching_state(self):
        write_remote_json(self.config)
        self.write_state()
        before = snapshot(self.config)
        self.wt.cmd_hook()
        self.popen.assert_not_called()
        self.assertEqual(snapshot(self.config), before)

    def test_remote_env_skips_without_creating_anything(self):
        os.environ.update(REMOTE_ENV)
        self.wt.cmd_hook()
        self.popen.assert_not_called()
        self.assertEqual(os.listdir(self.config), [])

    def test_local_mode_keeps_the_debounced_worker_spawn(self):
        self.write_state()
        self.wt.cmd_hook()
        self.popen.assert_called_once()
        self.assertEqual(self.popen.call_args[0][0][-1], "--hook-run")
        self.assertGreater(self.wt.load_state()["last_tick_epoch"], 2)
        self.assertEqual(self.wt.load_state()["last_processed_epoch"], 1)

    def test_one_env_var_alone_is_not_remote_mode(self):
        os.environ["RECALL_SERVER_URL"] = "http://127.0.0.1:9"
        self.wt.cmd_hook()
        self.popen.assert_called_once()


class HookCliTest(unittest.TestCase):
    def test_hook_cli_in_remote_mode_creates_nothing(self):
        config = temp_config(self)
        write_remote_json(config)
        r = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "work-timeline.py"), "--hook"],
                           env=clean_env(config), capture_output=True, text=True, timeout=60)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
        self.assertEqual(os.listdir(config), ["recall-remote.json"])


class DailySynthesisTest(unittest.TestCase):
    """Runs a copy of the real daily-synthesis.sh next to stub rollup/threads/
    consolidate scripts that only record that they ran."""

    STUB = ("import os, sys\n"
            "with open(os.path.join(os.environ['CLAUDE_CONFIG_DIR'], 'ran.txt'), 'a') as f:\n"
            "    f.write(os.path.basename(sys.argv[0]) + '\\n')\n")
    STAGES = ["work-timeline-rollup.py", "work-timeline-threads.py", "work-timeline-consolidate.py"]

    def setUp(self):
        self.config = temp_config(self)
        scripts = os.path.join(os.path.dirname(self.config), "plugin", "scripts")
        os.makedirs(scripts)
        self.script = os.path.join(scripts, "daily-synthesis.sh")
        shutil.copy(os.path.join(ROOT, "scripts", "daily-synthesis.sh"), self.script)
        for name in self.STAGES:
            with open(os.path.join(scripts, name), "w", encoding="utf-8") as f:
                f.write(self.STUB)
        self.stamp = os.path.join(self.config, "scripts", ".ccrecall-daily-stamp")

    def run_synthesis(self, **extra):
        return subprocess.run(["bash", self.script], env=clean_env(self.config, **extra),
                              capture_output=True, text=True, timeout=60)

    def ran(self):
        try:
            with open(os.path.join(self.config, "ran.txt"), encoding="utf-8") as f:
                return f.read().split()
        except FileNotFoundError:
            return []

    def test_recall_remote_json_exits_without_touching_the_stamp(self):
        write_remote_json(self.config)
        os.makedirs(os.path.dirname(self.stamp))
        with open(self.stamp, "w", encoding="utf-8") as f:
            f.write("2000-01-01\n")
        before = snapshot(self.config)
        r = self.run_synthesis()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(snapshot(self.config), before)
        self.assertEqual(self.ran(), [])

    def test_remote_env_exits_without_creating_anything(self):
        r = self.run_synthesis(**REMOTE_ENV)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(os.listdir(self.config), [])

    def test_local_mode_runs_the_three_stages_once_per_day(self):
        r = self.run_synthesis()
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(self.stamp, encoding="utf-8") as f:
            self.assertEqual(f.read().strip(), datetime.now().strftime("%Y-%m-%d"))
        self.assertEqual(self.ran(), self.STAGES)
        self.run_synthesis()
        self.assertEqual(self.ran(), self.STAGES)   # the stamp holds the second run


if __name__ == "__main__":
    unittest.main()
