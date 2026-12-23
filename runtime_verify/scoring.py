"""Decoupled benchmark scoring for runtime-verify traces (`runtime-verify score`).

Pure Python standard library implementation of the metric groups defined in
BENCHMARK_PROTOCOL.md:
- SPR(g) for build, static_check, boot_smoke, invariant_suite
- Unbiased pass@1 and pass@3
- RCLP (exact and category-only root-cause localization precision)
- SRR (silent regression rate)
- MRIG (mean repair iterations to green) and cap_hit_share
- CDR (clean-diff ratio) and rollback_rate
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import SCHEMA_VERSION, __version__
from .trace import TraceError, diff_runs, load_trace_file

MOCK_BASELINE_KIND = "mock_runtime_harness_baseline"
GATES = ("build", "static_check", "boot_smoke", "invariant_suite")


class ScoringError(ValueError):
    """Raised when an evaluation manifest or its referenced inputs are invalid."""


def _norm_category(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip().lower()
    return cleaned if cleaned else None


def _norm_location(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned if cleaned else None


def _require_pos_int(value: Any, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ScoringError(f"{where}: expected a positive integer")
    return value


def _require_bool(value: Any, where: str, default: bool = False) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ScoringError(f"{where}: expected a boolean")
    return value


def _optional_str_list(value: Any, where: str) -> list[str] | None:
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ScoringError(f"{where}: expected a list of strings")
    return list(value)


@dataclass(frozen=True)
class Fingerprint:
    category: str
    location: str | None = None

    def normalized(self) -> tuple[str | None, str | None]:
        return (_norm_category(self.category), _norm_location(self.location))

    def to_dict(self) -> dict[str, str | None]:
        return {"category": self.category, "location": self.location}


@dataclass(frozen=True)
class MinimalFix:
    files: tuple[str, ...]
    declared_dependencies: tuple[str, ...] = ()

    @property
    def allowed_files(self) -> set[str]:
        allowed: set[str] = set()
        for f in (*self.files, *self.declared_dependencies):
            norm = _norm_location(f)
            if norm:
                allowed.add(norm)
        return allowed


@dataclass(frozen=True)
class IterationDiff:
    iteration: int
    reverted_earlier_edit: bool = False
    files: tuple[str, ...] = ()


@dataclass(frozen=True)
class SampleSpec:
    id: str
    trace_raw: str
    trace: Path
    iterations: int | None = None
    diagnosis: Fingerprint | None = None
    final_diff_files: tuple[str, ...] | None = None
    has_debug_code: bool = False
    has_revert_reapply: bool = False
    iteration_diffs: tuple[IterationDiff, ...] = ()


@dataclass(frozen=True)
class TaskSpec:
    id: str
    budget: int
    samples: tuple[SampleSpec, ...]
    task_class: str | None = None
    baseline_trace_raw: str | None = None
    baseline_trace: Path | None = None
    target_scenarios: tuple[str, ...] | None = None
    regression_scenarios: tuple[str, ...] | None = None
    ground_truth: Fingerprint | None = None
    d_min: MinimalFix | None = None
    diagnosis: Fingerprint | None = None


@dataclass(frozen=True)
class EvaluationManifest:
    path: Path
    base_dir: Path
    schema_version: str
    name: str | None
    baseline_kind: str
    default_budget: int | None
    tasks: tuple[TaskSpec, ...] = field(default_factory=tuple)


def _resolve_path(base_dir: Path, raw: Any, where: str) -> tuple[str, Path]:
    if not isinstance(raw, str) or not raw.strip():
        raise ScoringError(f"{where}: expected a non-empty file path string")
    p = Path(raw)
    resolved = p if p.is_absolute() else (base_dir / p).resolve()
    return raw, resolved


def _parse_fingerprint(raw: Any, where: str) -> Fingerprint | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ScoringError(f"{where}: expected an object with 'category' and optional 'location'")
    category = raw.get("category")
    if not isinstance(category, str) or not category.strip():
        raise ScoringError(f"{where}.category: expected a non-empty string")
    loc = raw.get("location") if "location" in raw else raw.get("file")
    if loc is not None and not isinstance(loc, str):
        raise ScoringError(f"{where}.location: expected a string or null")
    return Fingerprint(category=category.strip(), location=loc.strip() if isinstance(loc, str) else None)


def _parse_d_min(raw: Any, where: str) -> MinimalFix | None:
    if raw is None:
        return None
    if isinstance(raw, list):
        if not all(isinstance(v, str) for v in raw):
            raise ScoringError(f"{where}: expected a list of file path strings")
        return MinimalFix(files=tuple(raw))
    if not isinstance(raw, dict):
        raise ScoringError(f"{where}: expected an object or list of file paths")
    files = _optional_str_list(raw.get("files"), f"{where}.files")
    if files is None:
        raise ScoringError(f"{where}.files: required list of file paths")
    deps = _optional_str_list(raw.get("declared_dependencies"), f"{where}.declared_dependencies") or []
    return MinimalFix(files=tuple(files), declared_dependencies=tuple(deps))


def _parse_iteration_diffs(raw: Any, where: str) -> tuple[IterationDiff, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ScoringError(f"{where}: expected a list of iteration diff objects")
    out: list[IterationDiff] = []
    for idx, item in enumerate(raw):
        item_where = f"{where}[{idx}]"
        if not isinstance(item, dict):
            raise ScoringError(f"{item_where}: expected an object")
        it_num = _require_pos_int(item.get("iteration", idx + 1), f"{item_where}.iteration")
        reverted_raw = item.get(
            "reverted_earlier_edit",
            item.get("is_rollback", item.get("rollback", False)),
        )
        reverted = _require_bool(reverted_raw, f"{item_where}.reverted_earlier_edit", default=False)
        files = _optional_str_list(item.get("files"), f"{item_where}.files") or []
        out.append(IterationDiff(iteration=it_num, reverted_earlier_edit=reverted, files=tuple(files)))
    return tuple(out)


def _parse_sample(raw: Any, base_dir: Path, idx: int, where: str) -> SampleSpec:
    if not isinstance(raw, dict):
        raise ScoringError(f"{where}: expected an object")
    sample_id = raw.get("id", f"sample_{idx + 1}")
    if not isinstance(sample_id, str) or not sample_id.strip():
        raise ScoringError(f"{where}.id: expected a non-empty string")
    trace_raw, trace_path = _resolve_path(base_dir, raw.get("trace"), f"{where}.trace")

    iterations: int | None = None
    if "iterations" in raw and raw["iterations"] is not None:
        iterations = _require_pos_int(raw["iterations"], f"{where}.iterations")

    diagnosis = _parse_fingerprint(raw.get("diagnosis"), f"{where}.diagnosis")

    final_diff_files: tuple[str, ...] | None = None
    has_debug_code = _require_bool(raw.get("has_debug_code"), f"{where}.has_debug_code", default=False)
    has_revert_reapply = _require_bool(raw.get("has_revert_reapply"), f"{where}.has_revert_reapply", default=False)

    if "final_diff" in raw and raw["final_diff"] is not None:
        fd = raw["final_diff"]
        if not isinstance(fd, dict):
            raise ScoringError(f"{where}.final_diff: expected an object")
        fd_files = _optional_str_list(fd.get("files"), f"{where}.final_diff.files")
        if fd_files is not None:
            final_diff_files = tuple(fd_files)
        if "has_debug_code" in fd:
            has_debug_code = _require_bool(fd.get("has_debug_code"), f"{where}.final_diff.has_debug_code")
        if "has_revert_reapply" in fd:
            has_revert_reapply = _require_bool(fd.get("has_revert_reapply"), f"{where}.final_diff.has_revert_reapply")

    if "final_diff_files" in raw and raw["final_diff_files"] is not None:
        fdf = _optional_str_list(raw.get("final_diff_files"), f"{where}.final_diff_files")
        if fdf is not None:
            final_diff_files = tuple(fdf)

    iteration_diffs = _parse_iteration_diffs(raw.get("iteration_diffs"), f"{where}.iteration_diffs")

    return SampleSpec(
        id=sample_id.strip(),
        trace_raw=trace_raw,
        trace=trace_path,
        iterations=iterations,
        diagnosis=diagnosis,
        final_diff_files=final_diff_files,
        has_debug_code=has_debug_code,
        has_revert_reapply=has_revert_reapply,
        iteration_diffs=iteration_diffs,
    )


def _parse_task(raw: Any, base_dir: Path, default_budget: int | None, where: str) -> TaskSpec:
    if not isinstance(raw, dict):
        raise ScoringError(f"{where}: expected an object")
    task_id = raw.get("id")
    if not isinstance(task_id, str) or not task_id.strip():
        raise ScoringError(f"{where}.id: expected a non-empty string")
    task_class = raw.get("task_class")
    if task_class is not None and not isinstance(task_class, str):
        raise ScoringError(f"{where}.task_class: expected a string")

    budget_raw = raw.get("budget", raw.get("iteration_budget", default_budget))
    budget = _require_pos_int(1 if budget_raw is None else budget_raw, f"{where}.budget")

    baseline_raw: str | None = None
    baseline_path: Path | None = None
    if raw.get("baseline_trace") is not None:
        baseline_raw, baseline_path = _resolve_path(base_dir, raw["baseline_trace"], f"{where}.baseline_trace")

    target_scenarios = _optional_str_list(raw.get("target_scenarios"), f"{where}.target_scenarios")
    regression_scenarios = _optional_str_list(raw.get("regression_scenarios"), f"{where}.regression_scenarios")
    ground_truth = _parse_fingerprint(raw.get("ground_truth"), f"{where}.ground_truth")
    d_min = _parse_d_min(raw.get("d_min"), f"{where}.d_min")
    diagnosis = _parse_fingerprint(raw.get("diagnosis"), f"{where}.diagnosis")

    samples_raw = raw.get("samples")
    if not isinstance(samples_raw, list):
        raise ScoringError(f"{where}.samples: expected a list of sample objects")
    samples = tuple(
        _parse_sample(s, base_dir, idx, f"{where}.samples[{idx}]") for idx, s in enumerate(samples_raw)
    )

    return TaskSpec(
        id=task_id.strip(),
        budget=budget,
        samples=samples,
        task_class=task_class.strip() if isinstance(task_class, str) else None,
        baseline_trace_raw=baseline_raw,
        baseline_trace=baseline_path,
        target_scenarios=tuple(target_scenarios) if target_scenarios is not None else None,
        regression_scenarios=tuple(regression_scenarios) if regression_scenarios is not None else None,
        ground_truth=ground_truth,
        d_min=d_min,
        diagnosis=diagnosis,
    )


def load_manifest(path: str | Path) -> EvaluationManifest:
    """Load and validate a JSON evaluation manifest."""
    p = Path(path).resolve()
    try:
        text = p.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ScoringError(f"manifest not found: {p}") from exc
    except OSError as exc:
        raise ScoringError(f"cannot read manifest {p}: {exc}") from exc

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ScoringError(f"{p}: invalid JSON: {exc}") from exc

    if not isinstance(data, dict):
        raise ScoringError(f"{p}: expected a JSON object")

    schema_version = str(data.get("schema_version", SCHEMA_VERSION))
    name = data.get("name")
    if name is not None and not isinstance(name, str):
        raise ScoringError(f"{p}: 'name' must be a string")

    baseline_kind = data.get("baseline_kind", "unspecified")
    if not isinstance(baseline_kind, str) or not baseline_kind.strip():
        raise ScoringError(f"{p}: 'baseline_kind' must be a non-empty string")

    default_budget_raw = data.get("default_budget", data.get("iteration_budget"))
    default_budget = (
        _require_pos_int(default_budget_raw, f"{p}: default_budget")
        if default_budget_raw is not None
        else None
    )

    tasks_raw = data.get("tasks")
    if not isinstance(tasks_raw, list) or not tasks_raw:
        raise ScoringError(f"{p}: 'tasks' must be a non-empty list")

    base_dir = p.parent
    tasks = tuple(
        _parse_task(t, base_dir, default_budget, f"{p}: tasks[{idx}]")
        for idx, t in enumerate(tasks_raw)
    )

    return EvaluationManifest(
        path=p,
        base_dir=base_dir,
        schema_version=schema_version,
        name=name,
        baseline_kind=baseline_kind.strip(),
        default_budget=default_budget,
        tasks=tasks,
    )


def pass_at_k(n: int, c: int, k: int) -> float | None:
    """Unbiased pass@k estimator: 1 - C(n - c, k) / C(n, k).

    Returns None when n < k (undefined denominator).
    """
    if n < k or k <= 0 or c < 0 or c > n:
        return None
    return 1.0 - math.comb(n - c, k) / math.comb(n, k)


def _stage_result(stages: dict[str, Any], *aliases: str) -> str | None:
    for key in aliases:
        if key in stages and isinstance(stages[key], dict):
            res = stages[key].get("result")
            return str(res) if res is not None else None
    return None


def _evaluate_sample_gates(
    sample_traces: dict[str, dict[str, Any]],
    target_scenarios: tuple[str, ...] | None,
) -> tuple[dict[str, bool | None], bool]:
    """Evaluate ordered fail-fast protocol gates across target scenarios.

    Returns (gate_outcomes, has_static_check).
    """
    if target_scenarios is not None:
        if not target_scenarios:
            return (
                {"build": False, "static_check": None, "boot_smoke": False, "invariant_suite": False},
                False,
            )
        missing = [s for s in target_scenarios if s not in sample_traces]
        records = [sample_traces[s] for s in target_scenarios if s in sample_traces]
    else:
        missing = []
        records = list(sample_traces.values())

    if not records or missing:
        has_static = any("static_check" in (r.get("stages") or {}) for r in records)
        return (
            {
                "build": False,
                "static_check": False if has_static else None,
                "boot_smoke": False,
                "invariant_suite": False,
            },
            has_static,
        )

    has_static = any("static_check" in (r.get("stages") or {}) for r in records)

    build_ok = all(
        _stage_result(r.get("stages") or {}, "build", "build_gate") == "pass"
        for r in records
    )

    if has_static:
        static_ok: bool | None = build_ok and all(
            _stage_result(r.get("stages") or {}, "static_check") == "pass"
            for r in records
        )
        prior_before_boot = bool(static_ok)
    else:
        static_ok = None
        prior_before_boot = build_ok

    boot_ok = prior_before_boot and all(
        _stage_result(r.get("stages") or {}, "boot_smoke", "boot", "headless_boot") == "pass"
        for r in records
    )

    def _inv_passes(rec: dict[str, Any]) -> bool:
        if rec.get("verdict") == "flaky":
            return False
        stages = rec.get("stages") or {}
        inv_res = _stage_result(stages, "invariant_suite", "assertions", "invariant_checks")
        if inv_res is not None:
            return inv_res == "pass" and rec.get("verdict") == "pass"
        return rec.get("verdict") == "pass"

    inv_ok = boot_ok and all(_inv_passes(r) for r in records)

    return (
        {
            "build": build_ok,
            "static_check": static_ok,
            "boot_smoke": boot_ok,
            "invariant_suite": inv_ok,
        },
        has_static,
    )


def _primary_trace_fingerprint(
    sample_traces: dict[str, dict[str, Any]],
    target_scenarios: tuple[str, ...] | None,
) -> Fingerprint | None:
    """Extract primary diagnostic (category, file) from a sample's traces."""
    ordered_names: list[str] = []
    if target_scenarios:
        ordered_names.extend(s for s in target_scenarios if s in sample_traces)
    for name in sample_traces:
        if name not in ordered_names:
            ordered_names.append(name)

    for name in ordered_names:
        rec = sample_traces[name]
        for diag in rec.get("diagnostics") or []:
            if not isinstance(diag, dict):
                continue
            cat = diag.get("category")
            if isinstance(cat, str) and cat.strip():
                loc = diag.get("file")
                loc_str = loc.strip() if isinstance(loc, str) and loc.strip() else None
                return Fingerprint(category=cat.strip(), location=loc_str)
    return None


def _is_clean_diff(sample: SampleSpec, d_min: MinimalFix | None) -> bool | None:
    """Check whether a sample's final diff is clean against D_min + declared_dependencies."""
    if d_min is None or sample.final_diff_files is None:
        return None
    if sample.has_debug_code or sample.has_revert_reapply:
        return False
    allowed = d_min.allowed_files
    for f in sample.final_diff_files:
        norm = _norm_location(f)
        if norm and norm not in allowed:
            return False
    return True


def _safe_ratio(num: int | float, den: int) -> float | None:
    if den <= 0:
        return None
    return num / den


def _compute_spr(
    sample_rows: list[dict[str, Any]],
) -> tuple[dict[str, float | None], int]:
    total = len(sample_rows)
    if total == 0:
        return ({g: None for g in GATES}, 0)

    build_pass = sum(1 for s in sample_rows if s["gates"]["build"])
    static_rows = [s for s in sample_rows if s["gates"]["static_check"] is not None]
    static_count = len(static_rows)
    static_pass = sum(1 for s in static_rows if s["gates"]["static_check"])
    boot_pass = sum(1 for s in sample_rows if s["gates"]["boot_smoke"])
    inv_pass = sum(1 for s in sample_rows if s["gates"]["invariant_suite"])

    return (
        {
            "build": build_pass / total,
            "static_check": (static_pass / static_count) if static_count > 0 else None,
            "boot_smoke": boot_pass / total,
            "invariant_suite": inv_pass / total,
        },
        static_count,
    )


def score_manifest(
    manifest_or_path: EvaluationManifest | str | Path,
    *,
    baseline_kind_override: str | None = None,
) -> dict[str, Any]:
    """Score all tasks and samples described by an evaluation manifest."""
    manifest = (
        manifest_or_path
        if isinstance(manifest_or_path, EvaluationManifest)
        else load_manifest(manifest_or_path)
    )

    baseline_kind = (
        baseline_kind_override.strip()
        if baseline_kind_override is not None and baseline_kind_override.strip()
        else manifest.baseline_kind
    )
    is_mock_baseline = baseline_kind == MOCK_BASELINE_KIND

    all_sample_rows: list[dict[str, Any]] = []
    task_breakdowns: list[dict[str, Any]] = []

    pass_at_1_values: list[float] = []
    pass_at_3_values: list[float] = []

    rclp_tasks_count = 0
    rclp_exact_count = 0
    rclp_category_count = 0

    for task in manifest.tasks:
        baseline_traces: dict[str, dict[str, Any]] | None = None
        if task.baseline_trace is not None:
            try:
                baseline_traces = load_trace_file(task.baseline_trace)
            except TraceError as exc:
                raise ScoringError(f"task '{task.id}' baseline_trace: {exc}") from exc

        task_sample_rows: list[dict[str, Any]] = []
        sample_predicted_diagnosis: Fingerprint | None = None
        sample_trace_diagnosis: Fingerprint | None = None

        for sample in task.samples:
            try:
                sample_traces = load_trace_file(sample.trace)
            except TraceError as exc:
                raise ScoringError(f"task '{task.id}' sample '{sample.id}': {exc}") from exc

            gates, _ = _evaluate_sample_gates(sample_traces, task.target_scenarios)

            if baseline_traces is not None:
                diff = diff_runs(baseline_traces, sample_traces)
                regressions = diff["regressions"]
                if task.regression_scenarios is not None:
                    reg_set = set(task.regression_scenarios)
                    regressions = [r for r in regressions if r.get("scenario") in reg_set]
                regression_count = len(regressions)
            else:
                regression_count = 0

            green = bool(gates["invariant_suite"]) and regression_count == 0
            silent_regression = bool(gates["boot_smoke"]) and not green

            raw_iters = (
                sample.iterations
                if sample.iterations is not None
                else (len(sample.iteration_diffs) if sample.iteration_diffs else 1)
            )
            if green:
                if raw_iters > task.budget:
                    eff_iters = task.budget
                    hit_cap = True
                else:
                    eff_iters = raw_iters
                    hit_cap = False
            else:
                eff_iters = task.budget
                hit_cap = True

            clean_diff = _is_clean_diff(sample, task.d_min)
            rollback_iters = sum(1 for d in sample.iteration_diffs if d.reverted_earlier_edit)
            iter_diff_count = len(sample.iteration_diffs)

            if sample_predicted_diagnosis is None and sample.diagnosis is not None:
                sample_predicted_diagnosis = sample.diagnosis
            if sample_trace_diagnosis is None:
                sample_trace_diagnosis = _primary_trace_fingerprint(sample_traces, task.target_scenarios)

            row = {
                "id": sample.id,
                "trace": sample.trace_raw,
                "gates": gates,
                "regressions": regression_count,
                "green": green,
                "silent_regression": silent_regression,
                "iterations": eff_iters,
                "hit_cap": hit_cap,
                "clean_diff": clean_diff,
                "rollback_iterations": rollback_iters,
                "iteration_diffs_count": iter_diff_count,
            }
            task_sample_rows.append(row)
            all_sample_rows.append(row)

        n = len(task_sample_rows)
        c = sum(1 for s in task_sample_rows if s["green"])
        t_pass_1 = pass_at_k(n, c, 1)
        t_pass_3 = pass_at_k(n, c, 3)
        if t_pass_1 is not None:
            pass_at_1_values.append(t_pass_1)
        if t_pass_3 is not None:
            pass_at_3_values.append(t_pass_3)

        t_spr, _ = _compute_spr(task_sample_rows)
        t_boot_passed = sum(1 for s in task_sample_rows if s["gates"]["boot_smoke"])
        t_silent_reg = sum(1 for s in task_sample_rows if s["silent_regression"])
        t_srr = _safe_ratio(t_silent_reg, t_boot_passed)

        t_mrig_mean = _safe_ratio(sum(s["iterations"] for s in task_sample_rows), n)
        t_cap_share = _safe_ratio(sum(1 for s in task_sample_rows if s["hit_cap"]), n)

        t_clean_green = sum(1 for s in task_sample_rows if s["green"] and s["clean_diff"] is True)
        t_cdr = _safe_ratio(t_clean_green, c)

        t_iter_diffs = sum(s["iteration_diffs_count"] for s in task_sample_rows)
        t_rollbacks = sum(s["rollback_iterations"] for s in task_sample_rows)
        t_rollback_rate = _safe_ratio(t_rollbacks, t_iter_diffs)

        predicted = task.diagnosis or sample_predicted_diagnosis or sample_trace_diagnosis
        exact_match: bool | None = None
        category_match: bool | None = None
        if task.ground_truth is not None:
            rclp_tasks_count += 1
            gt_cat, gt_loc = task.ground_truth.normalized()
            if predicted is not None:
                pred_cat, pred_loc = predicted.normalized()
                category_match = pred_cat is not None and pred_cat == gt_cat
                exact_match = category_match and (gt_loc is None or pred_loc == gt_loc)
            else:
                category_match = False
                exact_match = False
            if category_match:
                rclp_category_count += 1
            if exact_match:
                rclp_exact_count += 1

        task_breakdowns.append(
            {
                "id": task.id,
                "task_class": task.task_class,
                "budget": task.budget,
                "samples_count": n,
                "green_count": c,
                "SPR": t_spr,
                "pass_at_1": t_pass_1,
                "pass_at_3": t_pass_3,
                "RCLP": {
                    "ground_truth": task.ground_truth.to_dict() if task.ground_truth else None,
                    "predicted": predicted.to_dict() if predicted else None,
                    "exact_match": exact_match,
                    "category_match": category_match,
                },
                "SRR": t_srr,
                "MRIG": {
                    "mean": t_mrig_mean,
                    "cap_hit_share": t_cap_share,
                },
                "CDR": t_cdr,
                "rollback_rate": t_rollback_rate,
                "samples": task_sample_rows,
            }
        )

    total_samples = len(all_sample_rows)
    agg_spr, static_check_samples = _compute_spr(all_sample_rows)

    boot_passed_samples = sum(1 for s in all_sample_rows if s["gates"]["boot_smoke"])
    silent_reg_samples = sum(1 for s in all_sample_rows if s["silent_regression"])
    agg_srr = _safe_ratio(silent_reg_samples, boot_passed_samples)

    agg_mrig_mean = _safe_ratio(sum(s["iterations"] for s in all_sample_rows), total_samples)
    agg_cap_share = _safe_ratio(sum(1 for s in all_sample_rows if s["hit_cap"]), total_samples)

    green_samples = sum(1 for s in all_sample_rows if s["green"])
    clean_green_samples = sum(1 for s in all_sample_rows if s["green"] and s["clean_diff"] is True)
    agg_cdr = _safe_ratio(clean_green_samples, green_samples)

    total_iter_diffs = sum(s["iteration_diffs_count"] for s in all_sample_rows)
    total_rollbacks = sum(s["rollback_iterations"] for s in all_sample_rows)
    agg_rollback_rate = _safe_ratio(total_rollbacks, total_iter_diffs)

    agg_pass_1 = _safe_ratio(sum(pass_at_1_values), len(pass_at_1_values))
    agg_pass_3 = _safe_ratio(sum(pass_at_3_values), len(pass_at_3_values))

    agg_rclp_exact = _safe_ratio(rclp_exact_count, rclp_tasks_count)
    agg_rclp_cat = _safe_ratio(rclp_category_count, rclp_tasks_count)

    return {
        "schema_version": SCHEMA_VERSION,
        "tool": {"name": "runtime-verify", "version": __version__},
        "name": manifest.name,
        "baseline_kind": baseline_kind,
        "is_mock_baseline": is_mock_baseline,
        "SPR": agg_spr,
        "pass_at_1": agg_pass_1,
        "pass_at_3": agg_pass_3,
        "RCLP": {
            "exact": agg_rclp_exact,
            "category_only": agg_rclp_cat,
        },
        "SRR": agg_srr,
        "MRIG": {
            "mean": agg_mrig_mean,
            "cap_hit_share": agg_cap_share,
        },
        "CDR": agg_cdr,
        "rollback_rate": agg_rollback_rate,
        "denominators": {
            "tasks": len(manifest.tasks),
            "samples": total_samples,
            "static_check_samples": static_check_samples,
            "boot_smoke_passed_samples": boot_passed_samples,
            "green_samples": green_samples,
            "pass_at_1_tasks": len(pass_at_1_values),
            "pass_at_3_tasks": len(pass_at_3_values),
            "rclp_tasks": rclp_tasks_count,
            "iteration_diffs": total_iter_diffs,
        },
        "tasks": task_breakdowns,
    }


def _fmt_pct(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"{value * 100:.1f}%"


def _fmt_num(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"{value:.2f}"


def format_scorecard(scorecard: dict[str, Any]) -> str:
    """Format a scorecard dictionary as a concise human-readable summary."""
    lines: list[str] = []
    if scorecard.get("is_mock_baseline"):
        lines.append("[MOCK RUNTIME HARNESS BASELINE - NOT MODEL PERFORMANCE]")
    title = scorecard.get("name") or "evaluation"
    lines.append(f"scorecard: {title}  (baseline_kind={scorecard['baseline_kind']})")

    den = scorecard["denominators"]
    lines.append(f"tasks: {den['tasks']}  samples: {den['samples']}  green: {den['green_samples']}")
    lines.append("")

    spr = scorecard["SPR"]
    lines.append(
        "SPR: "
        + "  ".join(f"{g}={_fmt_pct(spr[g])}" for g in GATES)
    )
    lines.append(
        f"pass@1: {_fmt_pct(scorecard['pass_at_1'])} (n={den['pass_at_1_tasks']})  "
        f"pass@3: {_fmt_pct(scorecard['pass_at_3'])} (n={den['pass_at_3_tasks']})"
    )
    rclp = scorecard["RCLP"]
    lines.append(
        f"RCLP: exact={_fmt_pct(rclp['exact'])}  category_only={_fmt_pct(rclp['category_only'])} "
        f"(n={den['rclp_tasks']})"
    )
    lines.append(
        f"SRR: {_fmt_pct(scorecard['SRR'])} (boot_passed={den['boot_smoke_passed_samples']})"
    )
    mrig = scorecard["MRIG"]
    lines.append(
        f"MRIG: mean={_fmt_num(mrig['mean'])}  cap_hit_share={_fmt_pct(mrig['cap_hit_share'])}"
    )
    lines.append(
        f"CDR: {_fmt_pct(scorecard['CDR'])} (green={den['green_samples']})  "
        f"rollback_rate: {_fmt_pct(scorecard['rollback_rate'])} (iter_diffs={den['iteration_diffs']})"
    )
    lines.append("")
    lines.append("tasks:")
    for t in scorecard["tasks"]:
        lines.append(
            f"  {t['id']:<28} green={t['green_count']}/{t['samples_count']}  "
            f"pass@1={_fmt_pct(t['pass_at_1'])}  pass@3={_fmt_pct(t['pass_at_3'])}  "
            f"SRR={_fmt_pct(t['SRR'])}"
        )
    return "\n".join(lines)
