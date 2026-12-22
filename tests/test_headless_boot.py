import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from helpers import write_script

from runtime_verify.config import HeadlessBootConfig
from runtime_verify.runner import run_headless_boot

READY_SERVER = '''
import sys
print("[main/INFO]: Loading", flush=True)
print("[main/INFO]: Applying mixin configurations", flush=True)
print('[Server thread/INFO]: Done (1.2s)! For help, type "help"', flush=True)
for line in sys.stdin:
    if line.strip() == "stop":
        print("[Server thread/INFO]: Stopping server", flush=True)
        print("[Server thread/INFO]: Saving worlds", flush=True)
        break
'''

MIXIN_CRASH = '''
import time
print("[main/INFO]: Loading", flush=True)
print("[main/ERROR]: Mixin apply for mod patch failed patch.mixins.json:TickMixin", flush=True)
print("org.spongepowered.asm.mixin.injection.throwables.InvalidInjectionException: Critical injection failure", flush=True)
time.sleep(60)
'''

NO_READY_EXIT = '''
print("[main/INFO]: Loading", flush=True)
print("[main/INFO]: Exiting early", flush=True)
'''

HANG = '''
import time
print("[main/INFO]: Loading", flush=True)
time.sleep(60)
'''

IGNORES_STOP = '''
import signal, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
print("Done (1.0s)!", flush=True)
time.sleep(60)
'''


class HeadlessBootTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _boot(self, body: str, **kwargs):
        script = write_script(self.dir, "server.py", body)
        kwargs.setdefault("timeout_seconds", 15)
        kwargs.setdefault("shutdown_grace_seconds", 3)
        cfg = HeadlessBootConfig(command=[sys.executable, script], ready_patterns=[kwargs.pop("ready", None) or __import__("re").compile(r"Done \(.*\)!")], **kwargs)
        outcome, proc = run_headless_boot(cfg, cwd=self.dir, env=dict(os.environ))
        return outcome, proc

    def test_ready_marker_passes_and_stops_cleanly(self):
        outcome, proc = self._boot(READY_SERVER)
        self.assertEqual(outcome.result, "pass")
        self.assertEqual(outcome.details["shutdown"], "stop_input")
        self.assertEqual(proc.exit_code, 0)
        self.assertIn("[Server thread/INFO]: Saving worlds", proc.lines)
        self.assertEqual(outcome.details["ready_line"], 3)

    def test_fatal_mixin_pattern_aborts_early(self):
        started = time.monotonic()
        outcome, proc = self._boot(MIXIN_CRASH)
        elapsed = time.monotonic() - started
        self.assertEqual(outcome.result, "fail")
        self.assertEqual(outcome.reason, "fatal_pattern")
        self.assertLess(elapsed, 15, "fatal pattern should abort before the boot timeout")
        self.assertIn(outcome.details["shutdown"], ("sigterm", "sigkill", "natural_exit"))
        self.assertEqual(outcome.details["fatal_line"], 2)

    def test_exit_before_ready_fails(self):
        outcome, _ = self._boot(NO_READY_EXIT)
        self.assertEqual(outcome.result, "fail")
        self.assertEqual(outcome.reason, "exited_before_ready")

    def test_timeout_before_ready_fails(self):
        outcome, _ = self._boot(HANG, timeout_seconds=0.7)
        self.assertEqual(outcome.result, "fail")
        self.assertEqual(outcome.reason, "timeout_before_ready")

    def test_unresponsive_process_is_killed_after_grace(self):
        outcome, proc = self._boot(IGNORES_STOP, shutdown_grace_seconds=0.5)
        self.assertEqual(outcome.result, "fail")
        self.assertEqual(outcome.reason, "shutdown_incomplete")
        self.assertIn(outcome.details["shutdown"], ("sigterm", "sigkill"))
        self.assertIsNotNone(proc.exit_code)

    def test_ready_then_nonzero_exit_fails(self):
        outcome, _ = self._boot(
            "print('Done (1.0s)!', flush=True)\nraise SystemExit(7)",
            post_ready_seconds=1,
        )
        self.assertEqual(outcome.reason, "nonzero_exit_after_ready")

    def test_fatal_during_ready_window_overrides_ready(self):
        import re
        outcome, _ = self._boot(
            "print('Done (1.0s)!', flush=True)\nprint('fatal after ready', flush=True)",
            post_ready_seconds=1,
            fatal_patterns=[re.compile("fatal after ready")],
        )
        self.assertEqual(outcome.reason, "fatal_pattern")
        self.assertEqual(outcome.details["fatal_line"], 2)

    def test_fatal_during_shutdown_overrides_ready_even_with_exit_zero(self):
        import re
        outcome, proc = self._boot(
            "import sys\nprint('Done (1.0s)!', flush=True)\n"
            "sys.stdin.readline()\nprint('fatal during shutdown', flush=True)",
            fatal_patterns=[re.compile("fatal during shutdown")],
        )
        self.assertEqual(proc.exit_code, 0)
        self.assertEqual(outcome.reason, "fatal_pattern")

    def test_custom_fatal_pattern(self):
        import re

        body = "print('custom watchdog: deadlock detected', flush=True)\nimport time\ntime.sleep(30)\n"
        outcome, _ = self._boot(body, fatal_patterns=[re.compile("deadlock detected")])
        self.assertEqual(outcome.reason, "fatal_pattern")

    def test_no_leftover_child_processes(self):
        child = (
            "import subprocess, sys, time\n"
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "print('Done (0.1s)!', flush=True)\n"
            "time.sleep(60)\n"
        )
        outcome, proc = self._boot(child, stop_input=None)
        self.assertEqual(outcome.result, "pass")
        time.sleep(0.2)
        ps = subprocess.run(["ps", "-eo", "pid,args"], capture_output=True, text=True).stdout
        self.assertNotIn("time.sleep(60)')", ps)


if __name__ == "__main__":
    unittest.main()
