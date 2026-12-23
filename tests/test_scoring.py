import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from helpers import EXAMPLES, ROOT

from runtime_verify.scoring import (
    MOCK_BASELINE_KIND,
    ScoringError,
    format_scorecard,
    load_manifest,
    pass_at_k,
    score_manifest,
)


def run_cli(*args: str, cwd: Path = ROOT) -> subprocess.CompletedProcess:
    env = dict(os.environ, PYTHONPATH=str(ROOT))
    return subprocess.run(
        [sys.executable, "-m", "runtime_verify", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def _make_trace(
    scenario: str,
    verdict: str,
    stages: dict[str, str],
    *,
    diagnostics: list[dict] | None = None,
    invariants: list[dict] | None = None,
) -> dict:
    return {
        "schema_version": "1.0",
        "scenario": scenario,
        "verdict": verdict,
        "stages": {k: {"result": v} for k, v in stages.items()},
        "failed_stage": None if verdict == "pass" else "boot",
        "diagnostics": diagnostics or [],
        "invariants": invariants or [],
    }


def _write_json(path: Path, payload: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


class PassAtKUnitTests(unittest.TestCase):
    def test_pass_at_k_edge_cases(self):
        # n < k -> undefined (None)
        self.assertIsNone(pass_at_k(0, 0, 1))
        self.assertIsNone(pass_at_k(2, 1, 3))
        self.assertIsNone(pass_at_k(2, 2, 3))

        # c = 0 -> 0.0
        self.assertEqual(pass_at_k(1, 0, 1), 0.0)
        self.assertEqual(pass_at_k(5, 0, 3), 0.0)

        # c = n -> 1.0
        self.assertEqual(pass_at_k(1, 1, 1), 1.0)
        self.assertEqual(pass_at_k(5, 5, 3), 1.0)

        # Exact unbiased estimator values
        # n=5, c=1: pass@1 = 1 - C(4,1)/C(5,1) = 0.2; pass@3 = 1 - C(4,3)/C(5,3) = 0.6
        self.assertAlmostEqual(pass_at_k(5, 1, 1), 0.2)
        self.assertAlmostEqual(pass_at_k(5, 1, 3), 0.6)
        # n=5, c=2: pass@3 = 1 - C(3,3)/C(5,3) = 0.9
        self.assertAlmostEqual(pass_at_k(5, 2, 3), 0.9)
        # n=5, c=3: n - c = 2 < 3 -> C(2,3) = 0 -> pass@3 = 1.0
        self.assertEqual(pass_at_k(5, 3, 3), 1.0)


class ScoringEngineTests(unittest.TestCase):
    def test_three_stage_traces_and_all_metrics(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Baseline: regression scenario 'reg' passes; target 'bug' fails
            base = _write_json(
                root / "baseline.json",
                {
                    "scenarios": [
                        _make_trace("reg", "pass", {"build": "pass", "boot": "pass", "assertions": "pass"}),
                        _make_trace(
                            "bug",
                            "fail",
                            {"build": "pass", "boot": "fail", "assertions": "skipped"},
                            diagnostics=[{"category": "mixin_injection_error", "file": "ServerTick.java", "message": "err"}],
                        ),
                    ]
                },
            )
            # Sample 1: Green, clean diff (touches D_min + declared dep), 2 iterations, 1 rollback out of 2
            s1 = _write_json(
                root / "s1.json",
                {
                    "scenarios": [
                        _make_trace("reg", "pass", {"build": "pass", "boot": "pass", "assertions": "pass"}),
                        _make_trace("bug", "pass", {"build": "pass", "boot": "pass", "assertions": "pass"}),
                    ]
                },
            )
            # Sample 2: Passes target 'bug', BUT regresses 'reg' -> NOT green, counts as silent regression!
            s2 = _write_json(
                root / "s2.json",
                {
                    "scenarios": [
                        _make_trace("reg", "fail", {"build": "pass", "boot": "pass", "assertions": "fail"}),
                        _make_trace("bug", "pass", {"build": "pass", "boot": "pass", "assertions": "pass"}),
                    ]
                },
            )
            # Sample 3: Fails build -> does NOT pass boot_smoke, capped at B=5
            s3 = _write_json(
                root / "s3.json",
                {
                    "scenarios": [
                        _make_trace("reg", "fail", {"build": "fail", "boot": "skipped", "assertions": "skipped"}),
                        _make_trace("bug", "fail", {"build": "fail", "boot": "skipped", "assertions": "skipped"}),
                    ]
                },
            )
            # Sample 4: Green, but leftover debug code -> NOT clean diff
            s4 = _write_json(
                root / "s4.json",
                {
                    "scenarios": [
                        _make_trace("reg", "pass", {"build": "pass", "boot": "pass", "assertions": "pass"}),
                        _make_trace("bug", "pass", {"build": "pass", "boot": "pass", "assertions": "pass"}),
                    ]
                },
            )
            # Sample 5: Green, touches extra file outside D_min -> NOT clean diff
            s5 = _write_json(
                root / "s5.json",
                {
                    "scenarios": [
                        _make_trace("reg", "pass", {"build": "pass", "boot": "pass", "assertions": "pass"}),
                        _make_trace("bug", "pass", {"build": "pass", "boot": "pass", "assertions": "pass"}),
                    ]
                },
            )

            manifest_path = _write_json(
                root / "manifest.json",
                {
                    "name": "pilot-3stage",
                    "baseline_kind": "agent_eval",
                    "tasks": [
                        {
                            "id": "task_mixin",
                            "task_class": "T1",
                            "budget": 5,
                            "baseline_trace": "baseline.json",
                            "target_scenarios": ["bug"],
                            "ground_truth": {"category": "mixin_injection_error", "location": "src/ServerTick.java"},
                            "diagnosis": {"category": "mixin_injection_error", "location": "./src\\ServerTick.java"},
                            "d_min": {
                                "files": ["src/ServerTick.java"],
                                "declared_dependencies": ["mixins.json"],
                            },
                            "samples": [
                                {
                                    "id": "s1",
                                    "trace": "s1.json",
                                    "iterations": 2,
                                    "final_diff_files": ["src/ServerTick.java", "./mixins.json"],
                                    "iteration_diffs": [
                                        {"iteration": 1, "reverted_earlier_edit": False},
                                        {"iteration": 2, "reverted_earlier_edit": True},
                                    ],
                                },
                                {
                                    "id": "s2",
                                    "trace": "s2.json",
                                    "iterations": 2,
                                    "final_diff_files": ["src/ServerTick.java"],
                                    "iteration_diffs": [
                                        {"iteration": 1, "reverted_earlier_edit": False},
                                        {"iteration": 2, "reverted_earlier_edit": False},
                                    ],
                                },
                                {
                                    "id": "s3",
                                    "trace": "s3.json",
                                    "iterations": 4,
                                    "iteration_diffs": [
                                        {"iteration": 1, "is_rollback": True},
                                    ],
                                },
                                {
                                    "id": "s4",
                                    "trace": "s4.json",
                                    "iterations": 3,
                                    "final_diff": {
                                        "files": ["src/ServerTick.java"],
                                        "has_debug_code": True,
                                        "has_revert_reapply": False,
                                    },
                                },
                                {
                                    "id": "s5",
                                    "trace": "s5.json",
                                    "iterations": 1,
                                    "final_diff_files": ["src/ServerTick.java", "src/Unrelated.java"],
                                },
                            ],
                        }
                    ],
                },
            )

            sc = score_manifest(manifest_path)
            self.assertEqual(sc["baseline_kind"], "agent_eval")
            self.assertFalse(sc["is_mock_baseline"])

            # SPR: 4/5 pass build, static_check is None, 4/5 pass boot_smoke, 4/5 pass invariant_suite on target 'bug'
            self.assertAlmostEqual(sc["SPR"]["build"], 4 / 5)
            self.assertIsNone(sc["SPR"]["static_check"])
            self.assertAlmostEqual(sc["SPR"]["boot_smoke"], 4 / 5)
            self.assertAlmostEqual(sc["SPR"]["invariant_suite"], 4 / 5)

            # Green samples: s1, s4, s5 (3 of 5). s2 regressed 'reg'!
            self.assertAlmostEqual(sc["pass_at_1"], 3 / 5)
            self.assertEqual(sc["pass_at_3"], 1.0)  # 1 - C(2,3)/C(5,3) = 1.0

            # RCLP: exact match after path normalization
            self.assertEqual(sc["RCLP"]["exact"], 1.0)
            self.assertEqual(sc["RCLP"]["category_only"], 1.0)

            # SRR: 4 samples passed boot_smoke (s1, s2, s4, s5); 1 silent regression (s2)
            self.assertAlmostEqual(sc["SRR"], 1 / 4)

            # MRIG: s1=2, s2=5(capped), s3=5(capped), s4=3, s5=1 => mean = 16/5 = 3.2, cap_hit_share = 2/5 = 0.4
            self.assertAlmostEqual(sc["MRIG"]["mean"], 16 / 5)
            self.assertAlmostEqual(sc["MRIG"]["cap_hit_share"], 2 / 5)

            # CDR: 1 clean green (s1) / 3 green (s1, s4, s5)
            self.assertAlmostEqual(sc["CDR"], 1 / 3)

            # rollback_rate: 2 rollbacks / 5 iteration diffs
            self.assertAlmostEqual(sc["rollback_rate"], 2 / 5)

            # Determinism: byte-identical JSON
            sc2 = score_manifest(manifest_path)
            self.assertEqual(json.dumps(sc, sort_keys=True), json.dumps(sc2, sort_keys=True))

    def test_four_stage_traces_compute_static_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # s1: all 4 pass
            _write_json(
                root / "s1.json",
                _make_trace(
                    "t",
                    "pass",
                    {"build": "pass", "static_check": "pass", "boot": "pass", "assertions": "pass"},
                ),
            )
            # s2: build passes, static_check fails -> blocks boot_smoke and invariant_suite
            _write_json(
                root / "s2.json",
                _make_trace(
                    "t",
                    "fail",
                    {"build": "pass", "static_check": "fail", "boot": "skipped", "assertions": "skipped"},
                ),
            )
            manifest_path = _write_json(
                root / "manifest.json",
                {
                    "tasks": [
                        {
                            "id": "t4stage",
                            "budget": 2,
                            "samples": [
                                {"id": "s1", "trace": "s1.json", "iterations": 1},
                                {"id": "s2", "trace": "s2.json", "iterations": 2},
                            ],
                        }
                    ]
                },
            )
            sc = score_manifest(manifest_path)
            self.assertEqual(sc["SPR"]["build"], 1.0)
            self.assertEqual(sc["SPR"]["static_check"], 0.5)
            self.assertEqual(sc["SPR"]["boot_smoke"], 0.5)
            self.assertEqual(sc["SPR"]["invariant_suite"], 0.5)
            self.assertEqual(sc["denominators"]["static_check_samples"], 2)
            self.assertIsNone(sc["pass_at_3"])  # n=2 < 3

    def test_zero_denominators_emit_null_without_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_json(
                root / "fail_build.json",
                _make_trace("t", "fail", {"build": "fail", "boot": "skipped", "assertions": "skipped"}),
            )
            manifest_path = _write_json(
                root / "manifest.json",
                {
                    "tasks": [
                        {
                            "id": "all_fail_build",
                            "budget": 3,
                            "samples": [{"id": "s1", "trace": "fail_build.json"}],
                        }
                    ]
                },
            )
            sc = score_manifest(manifest_path)
            self.assertEqual(sc["SPR"]["build"], 0.0)
            self.assertIsNone(sc["SPR"]["static_check"])
            self.assertEqual(sc["SPR"]["boot_smoke"], 0.0)
            self.assertEqual(sc["SPR"]["invariant_suite"], 0.0)
            self.assertEqual(sc["pass_at_1"], 0.0)
            self.assertIsNone(sc["pass_at_3"])
            self.assertIsNone(sc["SRR"])  # 0 passed boot_smoke
            self.assertIsNone(sc["CDR"])  # 0 green samples
            self.assertIsNone(sc["rollback_rate"])  # 0 iteration_diffs
            self.assertIsNone(sc["RCLP"]["exact"])  # 0 ground_truth tasks
            self.assertIsNone(sc["RCLP"]["category_only"])
            self.assertEqual(sc["MRIG"]["mean"], 3.0)
            self.assertEqual(sc["MRIG"]["cap_hit_share"], 1.0)

    def test_rclp_category_only_vs_exact_and_trace_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Task 1: trace diagnostic matches both category and location
            _write_json(
                root / "t1.json",
                _make_trace(
                    "s",
                    "fail",
                    {"build": "pass", "boot": "fail", "assertions": "skipped"},
                    diagnostics=[{"category": "lua_runtime_error", "file": "scripts/hooks.lua", "message": "nil"}],
                ),
            )
            # Task 2: trace diagnostic matches category only (wrong file)
            _write_json(
                root / "t2.json",
                _make_trace(
                    "s",
                    "fail",
                    {"build": "pass", "boot": "fail", "assertions": "skipped"},
                    diagnostics=[{"category": "mixin_injection_error", "file": "Other.java", "message": "err"}],
                ),
            )
            manifest_path = _write_json(
                root / "manifest.json",
                {
                    "tasks": [
                        {
                            "id": "t1",
                            "ground_truth": {"category": "lua_runtime_error", "location": "scripts/hooks.lua"},
                            "samples": [{"id": "s1", "trace": "t1.json"}],
                        },
                        {
                            "id": "t2",
                            "ground_truth": {"category": "mixin_injection_error", "location": "ServerTick.java"},
                            "samples": [{"id": "s1", "trace": "t2.json"}],
                        },
                    ]
                },
            )
            sc = score_manifest(manifest_path)
            self.assertAlmostEqual(sc["RCLP"]["exact"], 0.5)
            self.assertAlmostEqual(sc["RCLP"]["category_only"], 1.0)

    def test_flaky_verdict_is_not_green_and_revert_reapply_fails_cdr(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_json(
                root / "flaky.json",
                _make_trace("s", "flaky", {"build": "pass", "boot": "pass", "assertions": "pass"}),
            )
            _write_json(
                root / "green.json",
                _make_trace("s", "pass", {"build": "pass", "boot": "pass", "assertions": "pass"}),
            )
            manifest_path = _write_json(
                root / "manifest.json",
                {
                    "tasks": [
                        {
                            "id": "t1",
                            "budget": 3,
                            "d_min": ["a.java"],
                            "samples": [
                                {"id": "s1", "trace": "flaky.json", "iterations": 1},
                                {
                                    "id": "s2",
                                    "trace": "green.json",
                                    "iterations": 2,
                                    "final_diff_files": ["a.java"],
                                    "has_revert_reapply": True,
                                },
                            ],
                        }
                    ]
                },
            )
            sc = score_manifest(manifest_path)
            self.assertEqual(sc["denominators"]["green_samples"], 1)
            self.assertEqual(sc["CDR"], 0.0)
            self.assertAlmostEqual(sc["SRR"], 0.5)  # flaky passed boot_smoke but not green

    def test_invalid_manifests_raise_scoring_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(ScoringError):
                load_manifest(root / "missing.json")

            bad_json = root / "bad.json"
            bad_json.write_text("{not valid", encoding="utf-8")
            with self.assertRaises(ScoringError):
                load_manifest(bad_json)

            empty_tasks = _write_json(root / "empty.json", {"tasks": []})
            with self.assertRaises(ScoringError):
                load_manifest(empty_tasks)

            bad_budget = _write_json(
                root / "bad_budget.json",
                {"tasks": [{"id": "t", "budget": True, "samples": []}]},
            )
            with self.assertRaises(ScoringError):
                load_manifest(bad_budget)


class ScoreCliTests(unittest.TestCase):
    def test_help_lists_score_subcommand(self):
        r = run_cli("--help")
        self.assertEqual(r.returncode, 0, r.stderr)
        for cmd in ("run", "diff", "diagnose", "score"):
            self.assertIn(cmd, r.stdout)

    def test_cli_score_json_output_file_summary_and_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_json(
                root / "ok.json",
                _make_trace("s", "pass", {"build": "pass", "boot": "pass", "assertions": "pass"}),
            )
            manifest = _write_json(
                root / "manifest.json",
                {
                    "name": "cli-test",
                    "tasks": [
                        {
                            "id": "t1",
                            "budget": 2,
                            "d_min": ["a.py"],
                            "samples": [
                                {"id": "s1", "trace": "ok.json", "iterations": 1, "final_diff_files": ["a.py"]}
                            ],
                        }
                    ],
                },
            )
            out_file = root / "scorecard.json"
            r_json = run_cli(
                "score",
                str(manifest),
                "--json",
                "-o",
                str(out_file),
                "--baseline-kind",
                MOCK_BASELINE_KIND,
            )
            self.assertEqual(r_json.returncode, 0, r_json.stderr)
            parsed = json.loads(r_json.stdout)
            for key in ("SPR", "pass_at_1", "pass_at_3", "RCLP", "SRR", "MRIG", "CDR", "rollback_rate", "baseline_kind"):
                self.assertIn(key, parsed)
            self.assertEqual(parsed["baseline_kind"], MOCK_BASELINE_KIND)
            self.assertTrue(parsed["is_mock_baseline"])
            self.assertTrue(out_file.is_file())
            self.assertEqual(json.loads(out_file.read_text(encoding="utf-8")), parsed)

            # Human-readable summary (without --json)
            r_text = run_cli("score", str(manifest), "--baseline-kind", MOCK_BASELINE_KIND)
            self.assertEqual(r_text.returncode, 0, r_text.stderr)
            self.assertIn("MOCK RUNTIME HARNESS BASELINE", r_text.stdout)
            self.assertIn("SPR:", r_text.stdout)
            self.assertIn("pass@1:", r_text.stdout)
            self.assertEqual(r_text.stdout.strip(), format_scorecard(parsed).strip())

    def test_cli_score_invalid_inputs_exit_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Missing manifest
            r1 = run_cli("score", str(root / "nope.json"))
            self.assertEqual(r1.returncode, 2)
            self.assertIn("score error", r1.stderr)

            # Malformed JSON
            bad = root / "bad.json"
            bad.write_text("{broken", encoding="utf-8")
            r2 = run_cli("score", str(bad))
            self.assertEqual(r2.returncode, 2)

            # Missing referenced trace
            missing_trace = _write_json(
                root / "missing_trace.json",
                {"tasks": [{"id": "t1", "samples": [{"id": "s1", "trace": "does_not_exist.json"}]}]},
            )
            r3 = run_cli("score", str(missing_trace))
            self.assertEqual(r3.returncode, 2)
            self.assertIn("score error", r3.stderr)

    def test_bundled_mock_runtime_manifest_end_to_end(self):
        # Ensure example traces exist in examples/out
        r_base = run_cli("run", str(EXAMPLES / "pipeline.json"), "-q")
        self.assertEqual(r_base.returncode, 1, r_base.stderr)
        r_cand = run_cli("run", str(EXAMPLES / "pipeline.candidate.json"), "-q")
        self.assertEqual(r_cand.returncode, 1, r_cand.stderr)

        r1 = run_cli("score", str(EXAMPLES / "score_manifest.json"), "--json")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        r2 = run_cli("score", str(EXAMPLES / "score_manifest.json"), "--json")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        # Byte-identical deterministic JSON output
        self.assertEqual(r1.stdout, r2.stdout)

        sc = json.loads(r1.stdout)
        self.assertEqual(sc["baseline_kind"], MOCK_BASELINE_KIND)
        self.assertTrue(sc["is_mock_baseline"])
        # The example pipelines run the static_check stage, so its SPR is measured
        # (5 of 6 samples pass build and static_check; build_error fails both).
        self.assertAlmostEqual(sc["SPR"]["static_check"], 5 / 6)
        self.assertIsNone(sc["pass_at_3"])
        self.assertEqual(sc["RCLP"]["exact"], 1.0)
        self.assertEqual(sc["RCLP"]["category_only"], 1.0)
        # 3 samples passed boot_smoke: baseline_clean (green), candidate_desync (silent reg),
        # candidate_fixes_mixin_regresses_sync (silent reg due to clean_boot regression)
        self.assertAlmostEqual(sc["SRR"], 2 / 3)
        self.assertEqual(sc["CDR"], 1.0)


if __name__ == "__main__":
    unittest.main()
