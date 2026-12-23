"""Behavior-level tests for the T1-T4 declarative benchmark task bundles."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from helpers import ROOT
from test_schema import SCHEMA, validate

from runtime_verify.cli import EXIT_FAILED, EXIT_OK, main as cli_main
from runtime_verify.config import load_pipeline
from runtime_verify.diagnostics import CATEGORIES
from runtime_verify.runner import run_pipeline
from runtime_verify.trace import diff_runs

BENCHMARKS = ROOT / "benchmarks"
SUITE_PATH = BENCHMARKS / "suite.json"
EXPECTED_TASKS = (
    ("t1_mixin_ordering", "T1"),
    ("t2_tick_phase_drift", "T2"),
    ("t3_log_root_cause", "T3"),
    ("t4_multifile_refactor", "T4"),
)


def _by_scenario(run: dict) -> dict[str, dict]:
    return {rec["scenario"]: rec for rec in run["scenarios"]}


class BenchmarkSuiteMetadataTests(unittest.TestCase):
    def test_suite_index_declares_all_four_task_classes(self):
        self.assertTrue(SUITE_PATH.is_file(), "benchmarks/suite.json must exist")
        suite = json.loads(SUITE_PATH.read_text(encoding="utf-8"))
        self.assertEqual(suite["baseline_label"], "mock_runtime_harness_baseline")
        tasks = suite["tasks"]
        self.assertEqual([(t["task_id"], t["task_class"]) for t in tasks], list(EXPECTED_TASKS))
        for entry in tasks:
            task_dir = BENCHMARKS / entry["path"]
            self.assertTrue(task_dir.is_dir(), f"missing bundle dir: {task_dir}")
            self.assertTrue((BENCHMARKS / entry["task_manifest"]).is_file())
            self.assertTrue((BENCHMARKS / entry["pipeline"]).is_file())

    def test_every_task_bundle_has_required_manifest_lock_and_variants(self):
        for task_id, task_class in EXPECTED_TASKS:
            with self.subTest(task=task_id):
                task_dir = BENCHMARKS / "tasks" / task_id
                task = json.loads((task_dir / "task.json").read_text(encoding="utf-8"))
                self.assertEqual(task["task_id"], task_id)
                self.assertEqual(task["task_class"], task_class)
                self.assertEqual(task["baseline_label"], "mock_runtime_harness_baseline")

                lock_path = task_dir / task["versions_lock"]
                self.assertTrue(lock_path.is_file())
                self.assertIn("mock_runtime_harness_baseline", lock_path.read_text(encoding="utf-8"))

                self.assertTrue(task["failing_scenarios"])
                self.assertTrue(task["regression_scenarios"])

                gt = task["ground_truth"]
                self.assertIn(gt["category"], CATEGORIES)
                self.assertTrue(gt["location"])
                self.assertTrue(gt["minimal_diff_files"])

                # Verify all three reference candidate variants exist and are labeled.
                for variant in ("baseline", "regressing_candidate", "clean_fix_candidate"):
                    cand = task["candidates"][variant]
                    manifest_path = task_dir / cand["manifest"]
                    pipeline_path = task_dir / cand["pipeline"]
                    self.assertTrue(manifest_path.is_file(), f"missing {manifest_path}")
                    self.assertTrue(pipeline_path.is_file(), f"missing {pipeline_path}")
                    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                    self.assertEqual(manifest["baseline_label"], "mock_runtime_harness_baseline")
                    self.assertEqual(manifest["task_id"], task_id)
                    self.assertEqual(manifest["variant"], variant)

                # Clean-fix candidate must touch only minimal_diff_files (D_min).
                clean_files = set(task["candidates"]["clean_fix_candidate"]["modified_files"])
                d_min = set(gt["minimal_diff_files"])
                self.assertEqual(clean_files, d_min)


class BenchmarkBundleExecutionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.out_root = Path(cls._tmp.name)
        cls.runs: dict[str, dict[str, dict]] = {}
        for task_id, _ in EXPECTED_TASKS:
            task_dir = BENCHMARKS / "tasks" / task_id
            cls.runs[task_id] = {}
            for variant, cfg_name in (
                ("baseline", "pipeline.json"),
                ("regressing_candidate", "pipeline.regressing_candidate.json"),
                ("clean_fix_candidate", "pipeline.clean_fix_candidate.json"),
            ):
                out_dir = cls.out_root / task_id / variant
                run = run_pipeline(load_pipeline(task_dir / cfg_name), output_dir=out_dir)
                cls.runs[task_id][variant] = run

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_all_emitted_traces_match_schema_and_baseline_label(self):
        trace_files = sorted(self.out_root.glob("*/*/*/trace.json"))
        self.assertTrue(trace_files)
        for path in trace_files:
            with self.subTest(trace=str(path.relative_to(self.out_root))):
                trace = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(validate(trace, SCHEMA), [])
                self.assertEqual(trace["environment"]["baseline_label"], "mock_runtime_harness_baseline")

    def test_t1_mixin_ordering_fatal_and_silent_inversion(self):
        task = json.loads((BENCHMARKS / "tasks" / "t1_mixin_ordering" / "task.json").read_text(encoding="utf-8"))
        base = _by_scenario(self.runs["t1_mixin_ordering"]["baseline"])

        # Fatal renamed target descriptor variant
        fatal = base["mixin_target_renamed"]
        self.assertEqual(fatal["verdict"], "fail")
        self.assertEqual(fatal["failed_stage"], "boot")
        self.assertEqual(fatal["diagnostics"][0]["category"], task["ground_truth"]["category"])
        # Mixin injection errors are located at the mixin config entry (PR #2),
        # not at the Java stack frame that raised them.
        self.assertEqual(fatal["diagnostics"][0]["file"], "sync_patch.mixins.json:ServerTickMixin")
        self.assertIsNone(fatal["diagnostics"][0]["line"])

        # Silent priority inversion caught by log_order and state_equals
        silent = base["mixin_priority_inversion"]
        self.assertEqual(silent["verdict"], "fail")
        self.assertEqual(silent["stages"]["boot"]["result"], "pass")
        self.assertEqual(silent["failed_stage"], "assertions")
        failed_invs = {inv["name"]: inv["type"] for inv in silent["invariants"] if inv["result"] == "fail"}
        self.assertEqual(failed_invs.get("mixin_application_order"), "log_order")
        self.assertEqual(failed_invs.get("mixin_bonus_coins"), "state_equals")
        self.assertEqual(
            silent["first_divergence"],
            task["ground_truth"]["scenario_expectations"]["mixin_priority_inversion"]["first_divergence"],
        )

        # Regression scenario passes at baseline
        self.assertEqual(base["vanilla_tick_regression"]["verdict"], "pass")

    def test_t2_tick_phase_drift_and_late_lua_hook_binding(self):
        task = json.loads((BENCHMARKS / "tasks" / "t2_tick_phase_drift" / "task.json").read_text(encoding="utf-8"))
        base = _by_scenario(self.runs["t2_tick_phase_drift"]["baseline"])

        # PRE tick phase + LOW priority passes boot, fails state_sync at tick 180 and log_order
        pre = base["tick_phase_pre_drift"]
        self.assertEqual(pre["verdict"], "fail")
        self.assertEqual(pre["stages"]["boot"]["result"], "pass")
        self.assertEqual(pre["failed_stage"], "assertions")
        self.assertIn(task["ground_truth"]["category"], [d["category"] for d in pre["diagnostics"]])
        self.assertEqual(
            pre["first_divergence"],
            task["ground_truth"]["scenario_expectations"]["tick_phase_pre_drift"]["first_divergence"],
        )

        # Late Lua hook binding passes boot, fails state_sync at tick 120
        lua_late = base["late_lua_hook_binding"]
        self.assertEqual(lua_late["verdict"], "fail")
        self.assertEqual(lua_late["stages"]["boot"]["result"], "pass")
        self.assertEqual(lua_late["failed_stage"], "assertions")
        self.assertEqual(
            lua_late["first_divergence"],
            task["ground_truth"]["scenario_expectations"]["late_lua_hook_binding"]["first_divergence"],
        )

        # Regression scenario passes at baseline
        self.assertEqual(base["singleplayer_baseline_sync"]["verdict"], "pass")

    def test_t3_log_root_cause_downstream_symptom_and_upstream_hints(self):
        task = json.loads((BENCHMARKS / "tasks" / "t3_log_root_cause" / "task.json").read_text(encoding="utf-8"))
        base = _by_scenario(self.runs["t3_log_root_cause"]["baseline"])

        sym = base["downstream_lua_hook_symptom"]
        self.assertEqual(sym["verdict"], "fail")
        self.assertEqual(sym["failed_stage"], "boot")
        diag = sym["diagnostics"][0]
        self.assertEqual(diag["category"], task["ground_truth"]["category"])
        self.assertEqual(diag["file"], "scripts/core/hook_dispatcher.lua")
        self.assertEqual(diag["line"], 58)
        self.assertTrue(
            any("scripts/sync_patch/bootstrap_registry.lua:19" in frame for frame in diag["stack"]),
            f"expected upstream frame in stack: {diag['stack']}",
        )
        self.assertTrue(
            any("config/sync_patch_hooks.json" in line for line in diag["context"]),
            f"expected upstream config warning in context: {diag['context']}",
        )

        self.assertEqual(base["core_hook_dispatch_regression"]["verdict"], "pass")

    def test_t4_multifile_refactor_diff_regression_and_clean_fix(self):
        task = json.loads((BENCHMARKS / "tasks" / "t4_multifile_refactor" / "task.json").read_text(encoding="utf-8"))
        base = _by_scenario(self.runs["t4_multifile_refactor"]["baseline"])
        reg = _by_scenario(self.runs["t4_multifile_refactor"]["regressing_candidate"])
        clean = _by_scenario(self.runs["t4_multifile_refactor"]["clean_fix_candidate"])

        # Baseline: target fails with loader_api_mismatch, both regression scenarios pass
        target = base["inventory_channel_rename"]
        self.assertEqual(target["verdict"], "fail")
        self.assertEqual(target["failed_stage"], "boot")
        self.assertEqual(target["diagnostics"][0]["category"], task["ground_truth"]["category"])
        self.assertEqual(target["diagnostics"][0]["file"], "InventorySyncAdapter.java")
        self.assertEqual(target["diagnostics"][0]["line"], 51)
        self.assertEqual(base["world_save_sync_regression"]["verdict"], "pass")
        self.assertEqual(base["player_login_sync_regression"]["verdict"], "pass")

        # Diff baseline vs regressing_candidate: target fixed, regression scenario regressed
        reg_diff = diff_runs(base, reg)
        self.assertEqual(reg_diff["verdict"], "regressed")
        reg_by = {s["scenario"]: s for s in reg_diff["scenarios"]}
        self.assertEqual(reg_by["inventory_channel_rename"]["status"], "fixed")
        self.assertEqual(reg_by["world_save_sync_regression"]["status"], "regressed")
        self.assertEqual(reg_by["player_login_sync_regression"]["status"], "still_passing")

        # Diff baseline vs clean_fix_candidate: target fixed, zero regressions
        clean_diff = diff_runs(base, clean)
        self.assertEqual(clean_diff["verdict"], "improved")
        self.assertEqual(clean_diff["regressions"], [])
        clean_by = {s["scenario"]: s for s in clean_diff["scenarios"]}
        self.assertEqual(clean_by["inventory_channel_rename"]["status"], "fixed")
        self.assertEqual(clean_by["world_save_sync_regression"]["status"], "still_passing")
        self.assertEqual(clean_by["player_login_sync_regression"]["status"], "still_passing")

    def test_all_four_bundles_diff_semantics_via_cli(self):
        for task_id, _ in EXPECTED_TASKS:
            with self.subTest(task=task_id):
                base_run = self.out_root / task_id / "baseline" / "run.json"
                reg_run = self.out_root / task_id / "regressing_candidate" / "run.json"
                clean_run = self.out_root / task_id / "clean_fix_candidate" / "run.json"

                reg_diff_out = self.out_root / task_id / "reg_diff.json"
                rc_reg = cli_main(["diff", str(base_run), str(reg_run), "-o", str(reg_diff_out)])
                self.assertEqual(rc_reg, EXIT_FAILED)
                reg_diff = json.loads(reg_diff_out.read_text(encoding="utf-8"))
                self.assertEqual(reg_diff["verdict"], "regressed")
                self.assertTrue(
                    any(s["status"] == "regressed" for s in reg_diff["scenarios"]),
                    f"expected at least one regressed scenario for {task_id}",
                )

                clean_diff_out = self.out_root / task_id / "clean_diff.json"
                rc_clean = cli_main(["diff", str(base_run), str(clean_run), "-o", str(clean_diff_out)])
                self.assertEqual(rc_clean, EXIT_OK)
                clean_diff = json.loads(clean_diff_out.read_text(encoding="utf-8"))
                self.assertEqual(clean_diff["verdict"], "improved")
                self.assertEqual(clean_diff["regressions"], [])
                self.assertTrue(
                    any(s["status"] == "fixed" for s in clean_diff["scenarios"]),
                    f"expected at least one fixed scenario for {task_id}",
                )

    def test_baseline_runs_are_deterministic(self):
        with tempfile.TemporaryDirectory() as tmp:
            second = run_pipeline(
                load_pipeline(BENCHMARKS / "tasks" / "t2_tick_phase_drift" / "pipeline.json"),
                output_dir=Path(tmp),
            )
            first_by = _by_scenario(self.runs["t2_tick_phase_drift"]["baseline"])
            second_by = _by_scenario(second)
            for name in first_by:
                self.assertEqual(first_by[name]["verdict"], second_by[name]["verdict"])
                self.assertEqual(first_by[name]["failed_stage"], second_by[name]["failed_stage"])
                self.assertEqual(first_by[name]["first_divergence"], second_by[name]["first_divergence"])
                self.assertEqual(
                    [d["category"] for d in first_by[name]["diagnostics"]],
                    [d["category"] for d in second_by[name]["diagnostics"]],
                )


if __name__ == "__main__":
    unittest.main()
