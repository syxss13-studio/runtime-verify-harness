"""Staged verification runner: build gate -> static check -> headless boot -> invariant checks."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import SCHEMA_VERSION, __version__
from .config import (
    STAGE_ORDER,
    TRACE_STAGE_NAMES,
    BuildGateConfig,
    HeadlessBootConfig,
    Invariant,
    PipelineConfig,
    ScenarioConfig,
    StaticCheckConfig,
)
from .diagnostics import DEFAULT_FATAL_PATTERNS, Diagnostic, classify_lines, summarize
from .invariants import InvariantResult, evaluate
from .process import ProcessResult, run_streamed

MAX_EXCERPT_LINES = 40


@dataclass
class StageOutcome:
    name: str
    result: str  # pass | fail | skipped
    duration_seconds: float = 0.0
    exit_code: int | None = None
    reason: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"result": self.result}
        if self.result != "skipped":
            out["duration_seconds"] = self.duration_seconds
            out["exit_code"] = self.exit_code
        if self.reason:
            out["reason"] = self.reason
        out.update(self.details)
        return out


def _display_command(cmd: list[str] | str) -> str:
    if isinstance(cmd, str):
        return cmd
    return " ".join(cmd)


def _tail(lines: list[str], n: int = MAX_EXCERPT_LINES) -> list[str]:
    return lines[-n:]


def _excerpt_around(lines: list[str], index: int | None, before: int = 5, after: int = 15) -> list[str]:
    if index is None:
        return _tail(lines)
    return lines[max(0, index - before) : index + after + 1]


def _base_env(extra: dict[str, str], scenario_env: dict[str, str], stage_env: dict[str, str]) -> dict[str, str]:
    env = dict(os.environ)
    # Encourage deterministic child behaviour without requiring it.
    env.setdefault("PYTHONHASHSEED", "0")
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    env.update(extra)
    env.update(scenario_env)
    env.update(stage_env)
    return env


def clean_paths(workdir: Path, paths: list[str]) -> list[str]:
    """Remove listed paths inside the workdir so each run starts from clean state."""
    removed = []
    root = workdir.resolve()
    for rel in paths:
        target = (workdir / rel).resolve()
        if root not in target.parents:
            raise ValueError(f"clean_paths entry {rel!r} escapes the workdir")
        if target.is_dir():
            shutil.rmtree(target)
            removed.append(rel)
        elif target.exists():
            target.unlink()
            removed.append(rel)
    return removed


def _run_command_stage(
    stage_name: str,
    cfg: BuildGateConfig | StaticCheckConfig,
    *,
    cwd: Path,
    env: dict[str, str],
) -> tuple[StageOutcome, ProcessResult]:
    resolved_cmd = resolve_command(cfg.command, cwd)
    proc = run_streamed(
        resolved_cmd,
        cwd=cwd,
        env=env,
        timeout_seconds=cfg.timeout_seconds,
        grace_seconds=5.0,
    )
    outcome = StageOutcome(stage_name, "pass", proc.duration_seconds, proc.exit_code)
    outcome.details["command"] = _display_command(resolved_cmd)
    if proc.outcome == "spawn_error":
        outcome.result = "fail"
        outcome.reason = "spawn_error"
        outcome.details["error"] = proc.error
    elif proc.outcome == "timeout":
        outcome.result = "fail"
        outcome.reason = "timeout"
        outcome.details["timeout_seconds"] = cfg.timeout_seconds
    elif proc.exit_code != 0:
        outcome.result = "fail"
        outcome.reason = "nonzero_exit"
    else:
        for pat in cfg.failure_patterns:
            hit = next((ln for ln in proc.lines if pat.search(ln)), None)
            if hit is not None:
                outcome.result = "fail"
                outcome.reason = "failure_pattern"
                outcome.details["matched_pattern"] = pat.pattern
                outcome.details["matched_line"] = hit.strip()
                break
    outcome.details["log_lines"] = len(proc.lines)
    return outcome, proc


def run_build_gate(
    cfg: BuildGateConfig, *, cwd: Path, env: dict[str, str]
) -> tuple[StageOutcome, ProcessResult]:
    return _run_command_stage("build_gate", cfg, cwd=cwd, env=env)


def run_static_check(
    cfg: StaticCheckConfig, *, cwd: Path, env: dict[str, str]
) -> tuple[StageOutcome, ProcessResult]:
    return _run_command_stage("static_check", cfg, cwd=cwd, env=env)


def run_headless_boot(
    cfg: HeadlessBootConfig, *, cwd: Path, env: dict[str, str]
) -> tuple[StageOutcome, ProcessResult]:
    fatal_patterns = list(cfg.fatal_patterns)
    if cfg.use_default_fatal_patterns:
        fatal_patterns += DEFAULT_FATAL_PATTERNS

    def on_line(index: int, line: str) -> str | None:
        for pat in fatal_patterns:
            if pat.search(line):
                return "fatal"
        for pat in cfg.ready_patterns:
            if pat.search(line):
                return "ready"
        return None

    proc = run_streamed(
        resolve_command(cfg.command, cwd),
        cwd=cwd,
        env=env,
        timeout_seconds=cfg.timeout_seconds,
        on_line=on_line,
        stdin_stop=cfg.stop_input,
        stop_on_trigger=True,
        grace_seconds=cfg.shutdown_grace_seconds,
        post_trigger_seconds=cfg.post_ready_seconds,
    )
    outcome = StageOutcome("headless_boot", "fail", proc.duration_seconds, proc.exit_code)
    outcome.details["command"] = _display_command(resolve_command(cfg.command, cwd))
    outcome.details["shutdown"] = proc.shutdown
    if proc.outcome == "spawn_error":
        outcome.reason = "spawn_error"
        outcome.details["error"] = proc.error
    elif proc.outcome == "fatal":
        outcome.reason = "fatal_pattern"
        outcome.details["fatal_line"] = (proc.fatal_line or 0) + 1
        outcome.details["fatal_text"] = proc.lines[proc.fatal_line].strip() if proc.fatal_line is not None else None
    elif proc.outcome == "timeout":
        outcome.reason = "timeout_before_ready"
        outcome.details["timeout_seconds"] = cfg.timeout_seconds
    elif proc.outcome == "ready":
        outcome.details["ready_line"] = (proc.ready_line or 0) + 1
        outcome.details["ready_text"] = proc.lines[proc.ready_line].strip() if proc.ready_line is not None else None
        if proc.shutdown == "sigkill" or (cfg.stop_input is not None and proc.shutdown == "sigterm"):
            outcome.reason = "shutdown_incomplete"
        elif proc.exit_code != 0 and not (cfg.stop_input is None and proc.shutdown == "sigterm"):
            outcome.reason = "nonzero_exit_after_ready"
        else:
            outcome.result = "pass"
    else:
        # Process ended on its own without a ready marker and without a fatal pattern.
        outcome.reason = "exited_before_ready"
    outcome.details["log_lines"] = len(proc.lines)
    return outcome, proc


def run_scenario(
    pipeline: PipelineConfig,
    scenario: ScenarioConfig,
    *,
    workdir: Path,
    output_dir: Path,
    patch_override: str | None = None,
    commit_override: str | None = None,
    log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Run one scenario through its stages and return the trace record."""
    say = log or (lambda _msg: None)
    removed = clean_paths(workdir, scenario.clean_paths)
    stages: dict[str, StageOutcome] = {}
    logs: dict[str, list[str]] = {}
    exit_codes: dict[str, int | None] = {}
    diagnostics: list[Diagnostic] = []
    invariant_results: list[InvariantResult] = []
    failed = False
    scenario_dir = output_dir / scenario.name
    scenario_dir.mkdir(parents=True, exist_ok=True)

    for stage_name in STAGE_ORDER:
        trace_name = TRACE_STAGE_NAMES[stage_name]
        if stage_name not in scenario.stages:
            continue
        if failed:
            stages[trace_name] = StageOutcome(stage_name, "skipped", reason="previous_stage_failed")
            continue
        cfg = scenario.stages[stage_name]
        if stage_name == "build_gate":
            env = _base_env({"RV_STAGE": "build"}, scenario.env, cfg.env)
            outcome, proc = run_build_gate(cfg, cwd=workdir, env=env)
            logs["build"] = proc.lines
            exit_codes["build"] = proc.exit_code
            (scenario_dir / "build.log").write_text("\n".join(proc.lines) + "\n", encoding="utf-8")
            diags = classify_lines(proc.lines, "build")
            if outcome.result == "fail" and not diags:
                diags = [
                    Diagnostic(
                        category="build_error",
                        severity="error",
                        message=f"build gate failed: {outcome.reason}",
                        line_number=len(proc.lines),
                        source="build",
                        context=_tail(proc.lines, 15),
                    )
                ]
            if outcome.result == "fail":
                diagnostics += diags
        elif stage_name == "static_check":
            env = _base_env({"RV_STAGE": "static_check"}, scenario.env, cfg.env)
            outcome, proc = run_static_check(cfg, cwd=workdir, env=env)
            logs["static_check"] = proc.lines
            exit_codes["static_check"] = proc.exit_code
            (scenario_dir / "static_check.log").write_text("\n".join(proc.lines) + "\n", encoding="utf-8")
            diags = classify_lines(proc.lines, "static_check")
            if outcome.result == "fail" and not diags:
                diags = [
                    Diagnostic(
                        category="static_check_error",
                        severity="error",
                        message=f"static check failed: {outcome.reason}",
                        line_number=len(proc.lines),
                        source="static_check",
                        context=_tail(proc.lines, 15),
                    )
                ]
            if outcome.result == "fail":
                diagnostics += diags
        elif stage_name == "headless_boot":
            env = _base_env({"RV_STAGE": "boot"}, scenario.env, cfg.env)
            outcome, proc = run_headless_boot(cfg, cwd=workdir, env=env)
            logs["boot"] = proc.lines
            exit_codes["boot"] = proc.exit_code
            (scenario_dir / "boot.log").write_text("\n".join(proc.lines) + "\n", encoding="utf-8")
            if outcome.result == "fail":
                diags = classify_lines(proc.lines, "boot")
                if not diags:
                    anchor = proc.fatal_line
                    diags = [
                        Diagnostic(
                            category="boot_failure",
                            severity="error",
                            message=f"headless boot failed: {outcome.reason}",
                            line_number=(anchor + 1) if anchor is not None else len(proc.lines),
                            source="boot",
                            context=_excerpt_around(proc.lines, anchor),
                        )
                    ]
                diagnostics += diags
        else:
            import time

            started = time.monotonic()
            checks: list[Invariant] = cfg
            invariant_results = evaluate(checks, logs=logs, exit_codes=exit_codes, base_dir=workdir)
            n_fail = sum(1 for r in invariant_results if r.result == "fail")
            outcome = StageOutcome(
                stage_name,
                "fail" if n_fail else "pass",
                round(time.monotonic() - started, 3),
                None,
                reason="invariant_failed" if n_fail else None,
            )
            outcome.details["passed"] = len(invariant_results) - n_fail
            outcome.details["failed"] = n_fail
            outcome.details["total"] = len(invariant_results)
            if n_fail:
                for r in invariant_results:
                    if r.result == "fail":
                        diagnostics.append(
                            Diagnostic(
                                category="state_desync" if r.type == "state_sync" else "invariant_violation",
                                severity="error",
                                message=f"invariant {r.name!r} ({r.type}) failed: {r.detail}",
                                line_number=0,
                                source="assertions",
                            )
                        )
        stages[trace_name] = outcome
        say(f"  [{scenario.name}] {trace_name}: {outcome.result}" + (f" ({outcome.reason})" if outcome.reason else ""))
        if outcome.result == "fail":
            failed = True

    verdict = "fail" if failed or any(s.result == "fail" for s in stages.values()) else "pass"
    failed_stage = next((name for name, s in stages.items() if s.result == "fail"), None)

    first_divergence = None
    for r in invariant_results:
        if r.result == "fail" and r.first_divergence:
            first_divergence = r.first_divergence
            break
    if first_divergence is None:
        for r in invariant_results:
            if r.result == "fail":
                first_divergence = {"invariant": r.name}
                break

    state_diffs = []
    for r in invariant_results:
        if r.diffs:
            state_diffs.append({"invariant": r.name, "diffs": r.diffs})

    evidence: dict[str, Any] = {}
    if verdict == "fail":
        if failed_stage == "build":
            evidence["log_excerpt"] = _tail(logs.get("build", []), 30)
        elif failed_stage == "static_check":
            evidence["log_excerpt"] = _tail(logs.get("static_check", []), 30)
        elif failed_stage == "boot":
            boot_outcome = stages["boot"]
            fatal_line = boot_outcome.details.get("fatal_line")
            evidence["log_excerpt"] = _excerpt_around(
                logs.get("boot", []), (fatal_line - 1) if fatal_line else None
            )
        else:
            evidence["log_excerpt"] = _tail(
                logs.get("boot", logs.get("static_check", logs.get("build", []))), 20
            )
        if diagnostics and diagnostics[0].stack:
            evidence["stack"] = diagnostics[0].stack
        if state_diffs:
            evidence["state_diff"] = state_diffs

    patch = patch_override or scenario.patch or pipeline.patch
    commit = commit_override or detect_commit(workdir)

    trace: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "tool": {"name": "runtime-verify-harness", "version": __version__},
        "pipeline": pipeline.name,
        "scenario": scenario.name,
        "patch": patch,
        "commit": commit,
        "environment": {
            **pipeline.environment,
            "python": platform.python_version(),
            "platform": platform.system().lower(),
        },
        "clean_state_removed": removed,
        "stages": {name: s.to_dict() for name, s in stages.items()},
        "failed_stage": failed_stage,
        "first_divergence": first_divergence,
        "diagnostics": [d.to_dict() for d in diagnostics],
        "diagnostic_summary": summarize(diagnostics) if diagnostics else {},
        "invariants": [r.to_dict() for r in invariant_results],
        "evidence": evidence,
        # Filled in by diff comparisons; a single run has no baseline.
        "regressions": [],
        "verdict": verdict,
    }
    # boot_failure / invariant_violation are runner categories; include them in the summary too.
    extra: dict[str, int] = {}
    for d in diagnostics:
        if d.category in ("boot_failure", "invariant_violation"):
            extra[d.category] = extra.get(d.category, 0) + 1
    trace["diagnostic_summary"] = {**trace["diagnostic_summary"], **extra}
    return trace


def detect_commit(path: Path) -> str | None:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(path),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    return out.stdout.strip() or None


def run_pipeline(
    pipeline: PipelineConfig,
    *,
    output_dir: Path | None = None,
    only: list[str] | None = None,
    patch_override: str | None = None,
    commit_override: str | None = None,
    log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Run all selected scenarios (with repeats) and return a run record."""
    workdir = (pipeline.base_dir / pipeline.workdir).resolve()
    out = (output_dir or (pipeline.base_dir / pipeline.output_dir)).resolve()
    out.mkdir(parents=True, exist_ok=True)
    say = log or (lambda _msg: None)
    records: list[dict[str, Any]] = []
    for scenario in pipeline.scenarios:
        if only and scenario.name not in only:
            continue
        attempts: list[dict[str, Any]] = []
        for attempt in range(1, scenario.repeat + 1):
            say(f"scenario {scenario.name}" + (f" (attempt {attempt}/{scenario.repeat})" if scenario.repeat > 1 else ""))
            trace = run_scenario(
                pipeline,
                scenario,
                workdir=workdir,
                output_dir=out,
                patch_override=patch_override,
                commit_override=commit_override,
                log=say,
            )
            if scenario.repeat > 1:
                trace["attempt"] = attempt
            attempts.append(trace)
        final = dict(attempts[-1])
        if scenario.repeat > 1:
            verdicts = [a["verdict"] for a in attempts]
            final["repeats"] = {"count": scenario.repeat, "verdicts": verdicts}
            if len(set(verdicts)) > 1:
                final["verdict"] = "flaky"
                final["flaky"] = True
            for i, a in enumerate(attempts, 1):
                write_json(out / scenario.name / f"trace.attempt{i}.json", a)
        write_json(out / scenario.name / "trace.json", final)
        records.append(final)
    if not records:
        raise ValueError("no scenarios selected" + (f" (filter: {', '.join(only)})" if only else ""))

    verdicts = [r["verdict"] for r in records]
    if "fail" in verdicts:
        verdict = "fail"
    elif "flaky" in verdicts:
        verdict = "flaky"
    else:
        verdict = "pass"
    run = {
        "schema_version": SCHEMA_VERSION,
        "tool": {"name": "runtime-verify-harness", "version": __version__},
        "pipeline": pipeline.name,
        "config": pipeline.path.name,
        "scenarios": records,
        "summary": {
            "total": len(records),
            "passed": verdicts.count("pass"),
            "failed": verdicts.count("fail"),
            "flaky": verdicts.count("flaky"),
        },
        "verdict": verdict,
    }
    write_json(out / "run.json", run)
    return run


def write_json(path: Path, data: Any) -> None:
    import json

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=False, ensure_ascii=False) + "\n", encoding="utf-8")


def resolve_command(cmd: list[str] | str, base_dir: Path) -> list[str] | str:
    """Substitute portable placeholders in a configured command.

    ``{python}`` becomes the interpreter running the harness, so example configs
    work wherever ``python`` is not on PATH under that name. ``{base_dir}`` becomes
    the directory containing the pipeline config.
    """
    mapping = {"{python}": sys.executable, "{base_dir}": str(base_dir)}
    if isinstance(cmd, str):
        for key, value in mapping.items():
            cmd = cmd.replace(key, value)
        return cmd
    out = []
    for part in cmd:
        for key, value in mapping.items():
            part = part.replace(key, value)
        out.append(part)
    return out
