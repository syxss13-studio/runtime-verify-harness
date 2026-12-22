import tempfile
import unittest
from pathlib import Path

from helpers import write_script

from runtime_verify.config import BuildGateConfig
from runtime_verify.runner import run_build_gate


class BuildGateTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, body: str, **kwargs):
        script = write_script(self.dir, "build.py", body)
        cfg = BuildGateConfig(command=[sys.executable, script], **kwargs)
        return run_build_gate(cfg, cwd=self.dir, env=dict(os.environ))[0]

    def test_pass_captures_output_and_exit_code(self):
        outcome = self._run("print('BUILD SUCCESSFUL')\n")
        self.assertEqual(outcome.result, "pass")
        self.assertEqual(outcome.exit_code, 0)
        self.assertIsNone(outcome.reason)
        self.assertGreaterEqual(outcome.duration_seconds, 0.0)
        self.assertEqual(outcome.details["log_lines"], 1)

    def test_nonzero_exit_fails(self):
        outcome = self._run(
            "import sys\n"
            "print('src/Patch.java:12: error: cannot find symbol')\n"
            "sys.stderr.write('FAILURE: Build failed with an exception.\\n')\n"
            "sys.exit(3)\n"
        )
        self.assertEqual(outcome.result, "fail")
        self.assertEqual(outcome.reason, "nonzero_exit")
        self.assertEqual(outcome.exit_code, 3)
        self.assertEqual(outcome.details["log_lines"], 2)  # stderr merged into stdout

    def test_timeout_fails_and_terminates(self):
        started = time.monotonic()
        outcome = self._run("import time\nprint('starting', flush=True)\ntime.sleep(30)\n", timeout_seconds=0.5)
        elapsed = time.monotonic() - started
        self.assertEqual(outcome.result, "fail")
        self.assertEqual(outcome.reason, "timeout")
        self.assertLess(elapsed, 15)

    def test_failure_pattern_fails_even_with_zero_exit(self):
        outcome = self._run(
            "print('warning treated as failure: unchecked cast')\n",
            failure_patterns=[re.compile("unchecked cast")],
        )
        self.assertEqual(outcome.result, "fail")
        self.assertEqual(outcome.reason, "failure_pattern")

    def test_missing_executable_is_spawn_error(self):
        cfg = BuildGateConfig(command=[str(self.dir / "does-not-exist")])
        outcome = run_build_gate(cfg, cwd=self.dir, env=dict(os.environ))[0]
        self.assertEqual(outcome.result, "fail")
        self.assertEqual(outcome.reason, "spawn_error")


import os  # noqa: E402
import re  # noqa: E402
import sys  # noqa: E402
import time  # noqa: E402

if __name__ == "__main__":
    unittest.main()
