import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from helpers import EXAMPLES, ROOT, write_config

from runtime_verify.config import ConfigError, load_pipeline
from runtime_verify.runner import run_pipeline
from runtime_verify.trace import TraceError, diff_runs, load_trace_file


def run_cli(*args: str, cwd: Path = ROOT) -> subprocess.CompletedProcess:
    env = dict(os.environ, PYTHONPATH=str(ROOT))
    return subprocess.run(
        [sys.executable, "-m", "runtime_verify", *args], cwd=str(cwd), env=env, capture_output=True, text=True, timeout=120
    )


class ExamplePipelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.out = Path(cls._tmp.name)
        cls.baseline = run_pipeline(load_pipeline(EXAMPLES / "pipeline.json"), output_dir=cls.out / "baseline")
        cls.candidate = run_pipeline(load_pipeline(EXAMPLES / "pipeline.candidate.json"), output_dir=cls.out / "candidate")
        cls.by_name = {r["scenario"]: r for r in cls.baseline["scenarios"]}

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_clean_scenario_passes_all_stages(self):
        rec = self.by_name["clean_boot"]
        self.assertEqual(rec["verdict"], "pass")
        self.assertEqual(
            {k: v["result"] for k, v in rec["stages"].items()},
            {"build": "pass", "static_check": "pass", "boot": "pass", "assertions": "pass"},
        )
        self.assertEqual(rec["stages"]["boot"]["shutdown"], "stop_input")
        self.assertEqual(rec["diagnostics"], [])

    def test_build_failure_skips_later_stages(self):
        rec = self.by_name["build_error"]
        self.assertEqual(rec["failed_stage"], "build")
        self.assertEqual(rec["stages"]["static_check"]["result"], "skipped")
        self.assertEqual(rec["stages"]["boot"]["result"], "skipped")
        self.assertEqual(rec["stages"]["assertions"]["result"], "skipped")
        self.assertIn("build_error", rec["diagnostic_summary"])
        self.assertTrue(any(d["file"] and d["file"].endswith("StateSyncHandler.java") for d in rec["diagnostics"]))

    def test_static_check_failure_skips_boot_and_assertions(self):
        rec = self.by_name["static_check_error"]
        self.assertEqual(rec["failed_stage"], "static_check")
        self.assertEqual(rec["stages"]["build"]["result"], "pass")
        self.assertEqual(rec["stages"]["static_check"]["result"], "fail")
        self.assertEqual(rec["stages"]["boot"]["result"], "skipped")
        self.assertEqual(rec["stages"]["boot"]["reason"], "previous_stage_failed")
        self.assertEqual(rec["stages"]["assertions"]["result"], "skipped")
        self.assertEqual(rec["stages"]["assertions"]["reason"], "previous_stage_failed")
        self.assertIn("static_check_error", rec["diagnostic_summary"])
        self.assertTrue(rec["evidence"]["log_excerpt"])

    def test_mixin_failure_is_classified(self):
        rec = self.by_name["mixin_injection_failure"]
        self.assertEqual(rec["failed_stage"], "boot")
        self.assertEqual(rec["stages"]["boot"]["reason"], "fatal_pattern")
        self.assertEqual(rec["diagnostics"][0]["category"], "mixin_injection_error")

    def test_loader_api_mismatch_is_classified(self):
        rec = self.by_name["loader_api_mismatch"]
        self.assertIn("loader_api_mismatch", rec["diagnostic_summary"])

    def test_lua_failure_is_classified(self):
        rec = self.by_name["lua_hook_error"]
        d = rec["diagnostics"][0]
        self.assertEqual(d["category"], "lua_runtime_error")
        self.assertEqual((d["file"], d["line"]), ("scripts/sync_patch/hooks.lua", 27))

    def test_desync_reports_first_divergent_tick(self):
        rec = self.by_name["state_desync"]
        self.assertEqual(rec["failed_stage"], "assertions")
        self.assertEqual(rec["stages"]["boot"]["result"], "pass")
        self.assertEqual(rec["first_divergence"]["tick"], 240)
        self.assertEqual(rec["first_divergence"]["invariant"], "client_server_state_equal")
        self.assertTrue(rec["evidence"]["state_diff"])

    def test_hang_times_out(self):
        rec = self.by_name["boot_hang"]
        self.assertEqual(rec["stages"]["boot"]["reason"], "timeout_before_ready")

    def test_trace_schema_fields(self):
        required = {"schema_version", "patch", "commit", "environment", "stages", "first_divergence", "evidence", "regressions", "verdict"}
        for rec in self.baseline["scenarios"]:
            self.assertTrue(required <= set(rec), required - set(rec))
            self.assertEqual(rec["schema_version"], "1.0")
            self.assertIn(rec["verdict"], ("pass", "fail", "flaky"))
            for stage in rec["stages"].values():
                self.assertIn(stage["result"], ("pass", "fail", "skipped"))
        self.assertEqual(self.baseline["environment"] if "environment" in self.baseline else self.by_name["clean_boot"]["environment"]["side"], "dedicated_server")

    def test_trace_files_written(self):
        self.assertTrue((self.out / "baseline" / "run.json").is_file())
        self.assertTrue((self.out / "baseline" / "clean_boot" / "trace.json").is_file())
        self.assertTrue((self.out / "baseline" / "clean_boot" / "static_check.log").is_file())
        self.assertTrue((self.out / "baseline" / "clean_boot" / "boot.log").is_file())

    def test_verdicts_are_repeatable(self):
        again = run_pipeline(load_pipeline(EXAMPLES / "pipeline.json"), output_dir=self.out / "baseline2")

        def strip(run):
            run = copy.deepcopy(run)
            for rec in run["scenarios"]:
                for stage in rec["stages"].values():
                    stage.pop("duration_seconds", None)
            return run

        self.assertEqual(strip(again), strip(self.baseline))

    def test_diff_detects_regression_and_fix(self):
        diff = diff_runs(
            load_trace_file(self.out / "baseline" / "run.json"),
            load_trace_file(self.out / "candidate" / "run.json"),
        )
        self.assertEqual(diff["verdict"], "regressed")
        regressed = {(r["scenario"], r["kind"]) for r in diff["regressions"]}
        self.assertIn(("clean_boot", "scenario"), regressed)
        self.assertIn(("clean_boot", "invariant"), regressed)
        fixed = {(f["scenario"], f["kind"]) for f in diff["fixes"]}
        self.assertIn(("mixin_injection_failure", "scenario"), fixed)
        statuses = {s["scenario"]: s["status"] for s in diff["scenarios"]}
        self.assertEqual(statuses["clean_boot"], "regressed")
        self.assertEqual(statuses["mixin_injection_failure"], "fixed")
        self.assertEqual(statuses["build_error"], "still_failing")
        self.assertEqual(statuses["sync_regression"], "added")


class DiffUnitTests(unittest.TestCase):
    def _trace(self, verdict, stages, invariants):
        return {
            "scenario": "s",
            "verdict": verdict,
            "stages": {k: {"result": v} for k, v in stages.items()},
            "invariants": [{"name": k, "result": v} for k, v in invariants.items()],
        }

    def test_identical_runs_unchanged(self):
        t = self._trace("pass", {"build": "pass"}, {"a": "pass"})
        d = diff_runs({"s": t}, {"s": copy.deepcopy(t)})
        self.assertEqual(d["verdict"], "unchanged")
        self.assertEqual(d["regressions"], [])

    def test_fix_only_is_improved(self):
        b = self._trace("fail", {"build": "fail"}, {})
        c = self._trace("pass", {"build": "pass"}, {"a": "pass"})
        d = diff_runs({"s": b}, {"s": c})
        self.assertEqual(d["verdict"], "improved")
        self.assertEqual(len(d["fixes"]), 2)

    def test_internal_regression_in_still_failing_scenario(self):
        b = self._trace("fail", {"build": "pass", "boot": "pass", "assertions": "fail"}, {"a": "pass", "b": "fail"})
        c = self._trace("fail", {"build": "pass", "boot": "fail", "assertions": "skipped"}, {})
        d = diff_runs({"s": b}, {"s": c})
        self.assertEqual(d["verdict"], "regressed")
        kinds = {(r["kind"], r.get("stage") or r.get("invariant")) for r in d["regressions"]}
        self.assertIn(("stage", "boot"), kinds)
        self.assertIn(("invariant", "a"), kinds)
        self.assertEqual(d["scenarios"][0]["status"], "still_failing_with_regressions")

    def test_removed_passing_scenario_is_regression(self):
        b = self._trace("pass", {}, {})
        d = diff_runs({"s": b}, {})
        self.assertEqual(d["regressions"][0]["kind"], "scenario_removed")

    def test_single_scenario_trace_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "trace.json"
            t = self._trace("pass", {}, {})
            p.write_text(json.dumps(t))
            self.assertEqual(list(load_trace_file(p)), ["s"])
            bad = Path(tmp) / "bad.json"
            bad.write_text("{}")
            with self.assertRaises(TraceError):
                load_trace_file(bad)


class ConfigAndCliTests(unittest.TestCase):
    def test_example_config_loads(self):
        cfg = load_pipeline(EXAMPLES / "pipeline.json")
        self.assertEqual(len(cfg.scenarios), 8)
        self.assertEqual(cfg.scenarios[0].name, "clean_boot")

    def test_boot_requires_ready_pattern(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = write_config(Path(tmp), {"stages": {"headless_boot": {"command": ["true"]}}})
            with self.assertRaises(ConfigError):
                load_pipeline(p)

    def test_toml_config(self):
        if sys.version_info < (3, 11):
            self.skipTest("TOML requires Python 3.11+")
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "pipeline.toml"
            p.write_text(
                'name = "t"\n[stages.build_gate]\ncommand = ["true"]\n'
                '[stages.headless_boot]\ncommand = ["sh", "-c", "echo READY"]\nready_patterns = ["READY"]\nstop_input = ""\n',
                encoding="utf-8",
            )
            cfg = load_pipeline(p)
            run = run_pipeline(cfg, output_dir=Path(tmp) / "out")
            self.assertEqual(run["verdict"], "pass")

    def test_cli_exit_codes_and_diff(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            base = run_cli("run", str(EXAMPLES / "pipeline.json"), "-o", str(out / "b"), "-q")
            self.assertEqual(base.returncode, 1, base.stderr)
            clean = run_cli("run", str(EXAMPLES / "pipeline.json"), "-o", str(out / "c"), "-s", "clean_boot", "-q")
            self.assertEqual(clean.returncode, 0, clean.stderr)
            same = run_cli("diff", str(out / "c" / "clean_boot" / "trace.json"), str(out / "c" / "clean_boot" / "trace.json"))
            self.assertEqual(same.returncode, 0, same.stderr)
            self.assertIn("diff verdict: unchanged", same.stdout)
            cand = run_cli("run", str(EXAMPLES / "pipeline.candidate.json"), "-o", str(out / "d"), "-q")
            self.assertEqual(cand.returncode, 1)
            d = run_cli("diff", str(out / "b" / "run.json"), str(out / "d" / "run.json"), "--json")
            self.assertEqual(d.returncode, 1)
            self.assertEqual(json.loads(d.stdout)["verdict"], "regressed")

    def test_cli_config_error_exit_code(self):
        r = run_cli("run", str(EXAMPLES / "does-not-exist.json"))
        self.assertEqual(r.returncode, 2)
        self.assertIn("config error", r.stderr)

    def test_cli_diagnose(self):
        r = run_cli("diagnose", str(EXAMPLES / "out" / "baseline" / "lua_hook_error" / "boot.log"))
        if r.returncode != 0 or "lua_runtime_error" not in r.stdout:
            # The examples/out directory is generated on demand.
            run_cli("run", str(EXAMPLES / "pipeline.json"), "-s", "lua_hook_error", "-q")
            r = run_cli("diagnose", str(EXAMPLES / "out" / "baseline" / "lua_hook_error" / "boot.log"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("lua_runtime_error", r.stdout)

    def test_flaky_detection_with_repeats(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            shutil.copy(EXAMPLES / "mock_runtime.py", d / "mock_runtime.py")
            shutil.copy(EXAMPLES / "patch_manifest.json", d / "patch_manifest.json")
            cfg = json.loads((EXAMPLES / "pipeline.json").read_text())
            cfg["scenarios"] = [{"name": "flaky", "repeat": 2, "clean_paths": [], "env": {"MOCK_INJECT": "nondeterministic"}}]
            cfg["output_dir"] = "out"
            p = write_config(d, cfg)
            run = run_pipeline(load_pipeline(p))
            rec = run["scenarios"][0]
            self.assertEqual(rec["repeats"]["verdicts"], ["pass", "fail"])
            self.assertEqual(rec["verdict"], "flaky")
            self.assertEqual(run["verdict"], "flaky")


if __name__ == "__main__":
    unittest.main()
