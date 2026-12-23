import json
import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path

from helpers import ROOT, write_config, write_script

from runtime_verify.config import ConfigError, StaticCheckConfig, load_pipeline
from runtime_verify.runner import run_pipeline, run_static_check
from runtime_verify.trace import diff_runs


class StaticCheckStageTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, body: str, **kwargs):
        script = write_script(self.dir, "check.py", body)
        cfg = StaticCheckConfig(command=[sys.executable, script], **kwargs)
        return run_static_check(cfg, cwd=self.dir, env=dict(os.environ))[0]

    def test_pass_captures_output_and_exit_code(self):
        outcome = self._run("print('STATIC CHECK PASSED')\n")
        self.assertEqual(outcome.name, "static_check")
        self.assertEqual(outcome.result, "pass")
        self.assertEqual(outcome.exit_code, 0)
        self.assertIsNone(outcome.reason)
        self.assertGreaterEqual(outcome.duration_seconds, 0.0)
        self.assertEqual(outcome.details["log_lines"], 1)

    def test_nonzero_exit_fails(self):
        outcome = self._run(
            "import sys\n"
            "print('ERROR: invalid refmap')\n"
            "sys.stderr.write('STATIC CHECK FAILED\\n')\n"
            "sys.exit(2)\n"
        )
        self.assertEqual(outcome.result, "fail")
        self.assertEqual(outcome.reason, "nonzero_exit")
        self.assertEqual(outcome.exit_code, 2)
        self.assertEqual(outcome.details["log_lines"], 2)

    def test_timeout_fails_and_terminates(self):
        started = time.monotonic()
        outcome = self._run("import time\nprint('checking', flush=True)\ntime.sleep(30)\n", timeout_seconds=0.5)
        elapsed = time.monotonic() - started
        self.assertEqual(outcome.result, "fail")
        self.assertEqual(outcome.reason, "timeout")
        self.assertLess(elapsed, 15)

    def test_failure_pattern_fails_even_with_zero_exit(self):
        outcome = self._run(
            "print('WARNING: unresolved mixin target')\n",
            failure_patterns=[re.compile("unresolved mixin target")],
        )
        self.assertEqual(outcome.result, "fail")
        self.assertEqual(outcome.reason, "failure_pattern")
        self.assertEqual(outcome.details["matched_pattern"], "unresolved mixin target")
        self.assertIn("unresolved mixin target", outcome.details["matched_line"])

    def test_missing_executable_is_spawn_error(self):
        cfg = StaticCheckConfig(command=[str(self.dir / "does-not-exist")])
        outcome = run_static_check(cfg, cwd=self.dir, env=dict(os.environ))[0]
        self.assertEqual(outcome.result, "fail")
        self.assertEqual(outcome.reason, "spawn_error")


class StaticCheckConfigAndRunnerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_load_pipeline_parses_static_check_defaults(self):
        cfg_path = write_config(
            self.dir,
            {
                "stages": {
                    "static_check": {
                        "command": ["{python}", "-c", "print('ok')"],
                    }
                }
            },
        )
        pipeline = load_pipeline(cfg_path)
        sc = pipeline.scenarios[0].stages["static_check"]
        self.assertIsInstance(sc, StaticCheckConfig)
        self.assertEqual(sc.timeout_seconds, 120.0)
        self.assertEqual(sc.env, {})
        self.assertEqual(sc.failure_patterns, [])

    def test_load_pipeline_rejects_missing_or_empty_command(self):
        for bad_stage in ({}, {"command": ""}, {"command": "   "}, {"command": []}):
            with self.subTest(bad_stage=bad_stage):
                cfg_path = write_config(self.dir, {"stages": {"static_check": bad_stage}})
                with self.assertRaises(ConfigError):
                    load_pipeline(cfg_path)

    def test_three_stage_pipeline_remains_valid_without_static_check(self):
        cfg_path = write_config(
            self.dir,
            {
                "stages": {
                    "build_gate": {"command": ["{python}", "-c", "print('build ok')"]},
                    "headless_boot": {
                        "command": ["{python}", "-c", "print('READY')"],
                        "ready_patterns": ["READY"],
                        "stop_input": None,
                    },
                    "invariant_checks": {
                        "invariants": [{"name": "ok", "type": "log_contains", "pattern": "READY"}]
                    },
                }
            },
        )
        run = run_pipeline(load_pipeline(cfg_path), output_dir=self.dir / "out")
        rec = run["scenarios"][0]
        self.assertEqual(rec["verdict"], "pass")
        self.assertEqual(list(rec["stages"]), ["build", "boot", "assertions"])

    def test_four_gate_order_env_and_fail_fast(self):
        order_file = self.dir / "order.txt"
        build_script = write_script(
            self.dir,
            "build.py",
            f"import os\nopen({str(order_file)!r}, 'a').write('build:' + os.environ.get('RV_STAGE', '') + '\\n')\nprint('build ok')\n",
        )
        check_script = write_script(
            self.dir,
            "static.py",
            f"import os, sys\nopen({str(order_file)!r}, 'a').write('static:' + os.environ.get('RV_STAGE', '') + '\\n')\n"
            "print('custom static failure line')\n"
            "if os.environ.get('FAIL_STATIC') == '1':\n"
            "    sys.exit(1)\n",
        )
        boot_script = write_script(
            self.dir,
            "boot.py",
            f"import os\nopen({str(order_file)!r}, 'a').write('boot:' + os.environ.get('RV_STAGE', '') + '\\n')\nprint('READY')\n",
        )
        cfg_path = write_config(
            self.dir,
            {
                "stages": {
                    "build_gate": {"command": ["{python}", build_script]},
                    "static_check": {"command": ["{python}", check_script]},
                    "headless_boot": {
                        "command": ["{python}", boot_script],
                        "ready_patterns": ["READY"],
                        "stop_input": None,
                    },
                    "invariant_checks": {
                        "invariants": [
                            {"name": "static_exit", "type": "exit_code", "stage": "static_check", "equals": 0},
                            {"name": "static_log", "type": "log_contains", "pattern": "custom static failure line"},
                        ]
                    },
                },
                "scenarios": [
                    {"name": "pass_all", "env": {"FAIL_STATIC": "0"}},
                    {"name": "fail_static", "env": {"FAIL_STATIC": "1"}},
                ],
            },
        )
        run = run_pipeline(load_pipeline(cfg_path), output_dir=self.dir / "out")
        by_name = {r["scenario"]: r for r in run["scenarios"]}

        # Passing scenario runs all four stages in exact order with RV_STAGE set.
        passed = by_name["pass_all"]
        self.assertEqual(passed["verdict"], "pass")
        self.assertEqual(list(passed["stages"]), ["build", "static_check", "boot", "assertions"])
        self.assertTrue((self.dir / "out" / "pass_all" / "static_check.log").is_file())

        # Failing static_check stops before headless_boot and skips boot & assertions.
        failed = by_name["fail_static"]
        self.assertEqual(failed["verdict"], "fail")
        self.assertEqual(failed["failed_stage"], "static_check")
        self.assertEqual(failed["stages"]["build"]["result"], "pass")
        self.assertEqual(failed["stages"]["static_check"]["result"], "fail")
        self.assertEqual(failed["stages"]["boot"], {"result": "skipped", "reason": "previous_stage_failed"})
        self.assertEqual(failed["stages"]["assertions"], {"result": "skipped", "reason": "previous_stage_failed"})
        self.assertEqual(failed["diagnostics"][0]["category"], "static_check_error")
        self.assertEqual(failed["diagnostics"][0]["source"], "static_check")
        self.assertEqual(failed["diagnostic_summary"], {"static_check_error": 1})
        self.assertIn("custom static failure line", failed["evidence"]["log_excerpt"])

        # Verify actual execution order and RV_STAGE values (boot did not run for fail_static).
        executed = order_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            executed,
            [
                "build:build",
                "static:static_check",
                "boot:boot",
                "build:build",
                "static:static_check",
            ],
        )

    def test_static_check_classifies_known_diagnostic_patterns(self):
        script = write_script(
            self.dir,
            "lua_check.py",
            "import sys\nprint('scripts/mod/init.lua:12: attempt to index a nil value (global \"Foo\")')\nsys.exit(1)\n",
        )
        cfg_path = write_config(
            self.dir,
            {"stages": {"static_check": {"command": ["{python}", script]}}},
        )
        run = run_pipeline(load_pipeline(cfg_path), output_dir=self.dir / "out")
        rec = run["scenarios"][0]
        self.assertEqual(rec["failed_stage"], "static_check")
        self.assertEqual(rec["diagnostics"][0]["category"], "lua_runtime_error")
        self.assertEqual(rec["diagnostics"][0]["source"], "static_check")
        self.assertEqual(rec["diagnostic_summary"], {"lua_runtime_error": 1})

    def test_diff_reports_static_check_regression_and_fix(self):
        def _trace(scenario, verdict, stages):
            return {
                "scenario": scenario,
                "verdict": verdict,
                "failed_stage": next((k for k, v in stages.items() if v == "fail"), None),
                "stages": {k: {"result": v} for k, v in stages.items()},
                "invariants": [],
                "diagnostics": [],
            }

        base = {
            "reg": _trace("reg", "pass", {"build": "pass", "static_check": "pass", "boot": "pass", "assertions": "pass"}),
            "fix": _trace("fix", "fail", {"build": "pass", "static_check": "fail", "boot": "skipped", "assertions": "skipped"}),
        }
        cand = {
            "reg": _trace("reg", "fail", {"build": "pass", "static_check": "fail", "boot": "skipped", "assertions": "skipped"}),
            "fix": _trace("fix", "pass", {"build": "pass", "static_check": "pass", "boot": "pass", "assertions": "pass"}),
        }
        d = diff_runs(base, cand)
        self.assertEqual(d["verdict"], "regressed")
        self.assertIn(
            {"scenario": "reg", "kind": "stage", "stage": "static_check", "baseline": "pass", "candidate": "fail"},
            d["regressions"],
        )
        self.assertIn(
            {"scenario": "fix", "kind": "stage", "stage": "static_check", "baseline": "fail", "candidate": "pass"},
            d["fixes"],
        )

        # Also verify CLI diff output with JSON traces on disk.
        import subprocess

        b_path = self.dir / "base.json"
        c_path = self.dir / "cand.json"
        b_path.write_text(json.dumps({"scenarios": list(base.values())}), encoding="utf-8")
        c_path.write_text(json.dumps({"scenarios": list(cand.values())}), encoding="utf-8")
        env = dict(os.environ, PYTHONPATH=str(ROOT))
        res = subprocess.run(
            [sys.executable, "-m", "runtime_verify", "diff", str(b_path), str(c_path)],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(res.returncode, 1)
        self.assertIn("stage static_check: pass -> fail", res.stdout)
        self.assertIn("stage static_check: fail -> pass", res.stdout)
        self.assertIn("reg / static_check: pass -> fail", res.stdout)
        self.assertIn("fix / static_check: fail -> pass", res.stdout)


if __name__ == "__main__":
    unittest.main()
