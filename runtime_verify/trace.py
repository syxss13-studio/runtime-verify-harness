"""Structured trace loading and baseline/candidate comparison (`runtime-verify diff`)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import SCHEMA_VERSION


class TraceError(ValueError):
    """Raised when a trace file cannot be read or is not a recognised trace."""


def load_trace_file(path: str | Path) -> dict[str, dict[str, Any]]:
    """Load a scenario trace or a run record; return {scenario_name: trace}."""
    p = Path(path)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise TraceError(f"trace not found: {p}") from exc
    except json.JSONDecodeError as exc:
        raise TraceError(f"{p}: invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise TraceError(f"{p}: expected a JSON object")
    if "scenarios" in data and isinstance(data["scenarios"], list):
        out: dict[str, dict[str, Any]] = {}
        for rec in data["scenarios"]:
            if not isinstance(rec, dict) or "scenario" not in rec:
                raise TraceError(f"{p}: malformed scenario record")
            out[str(rec["scenario"])] = rec
        return out
    if "stages" in data and "verdict" in data:
        return {str(data.get("scenario", "default")): data}
    raise TraceError(f"{p}: not a runtime-verify trace or run record")


def _stage_results(trace: dict[str, Any]) -> dict[str, str]:
    return {name: str(s.get("result")) for name, s in (trace.get("stages") or {}).items()}


def _invariant_results(trace: dict[str, Any]) -> dict[str, str]:
    return {str(i.get("name")): str(i.get("result")) for i in (trace.get("invariants") or [])}


def _categories(trace: dict[str, Any]) -> list[str]:
    seen: list[str] = []
    for d in trace.get("diagnostics") or []:
        c = str(d.get("category"))
        if c not in seen:
            seen.append(c)
    return seen


def _compare_checks(
    base: dict[str, str], cand: dict[str, str], label: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    regressions, fixes, changes = [], [], []
    for name in list(base) + [n for n in cand if n not in base]:
        b, c = base.get(name), cand.get(name)
        if b == c:
            continue
        entry = {label: name, "baseline": b, "candidate": c}
        if b == "pass" and c != "pass":
            regressions.append(entry)
        elif b == "fail" and c == "pass":
            fixes.append(entry)
        else:
            changes.append(entry)
    return regressions, fixes, changes


def diff_runs(baseline: dict[str, dict[str, Any]], candidate: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Compare two runs scenario by scenario and classify regressions and fixes."""
    scenarios: list[dict[str, Any]] = []
    regressions: list[dict[str, Any]] = []
    fixes: list[dict[str, Any]] = []
    names = list(baseline) + [n for n in candidate if n not in baseline]
    for name in names:
        b, c = baseline.get(name), candidate.get(name)
        entry: dict[str, Any] = {"scenario": name}
        if b is None or c is None:
            entry["status"] = "added" if b is None else "removed"
            entry["baseline_verdict"] = None if b is None else b.get("verdict")
            entry["candidate_verdict"] = None if c is None else c.get("verdict")
            if b is not None and b.get("verdict") == "pass":
                regressions.append({"scenario": name, "kind": "scenario_removed", "baseline": "pass", "candidate": None})
            scenarios.append(entry)
            continue
        bv, cv = str(b.get("verdict")), str(c.get("verdict"))
        entry["baseline_verdict"] = bv
        entry["candidate_verdict"] = cv
        entry["baseline_failed_stage"] = b.get("failed_stage")
        entry["candidate_failed_stage"] = c.get("failed_stage")

        s_reg, s_fix, s_chg = _compare_checks(_stage_results(b), _stage_results(c), "stage")
        i_reg, i_fix, i_chg = _compare_checks(_invariant_results(b), _invariant_results(c), "invariant")
        entry["stage_changes"] = s_reg + s_fix + s_chg
        entry["invariant_changes"] = i_reg + i_fix + i_chg
        entry["baseline_diagnostics"] = _categories(b)
        entry["candidate_diagnostics"] = _categories(c)

        if bv == "pass" and cv != "pass":
            status = "regressed"
            regressions.append({"scenario": name, "kind": "scenario", "baseline": bv, "candidate": cv})
        elif bv != "pass" and cv == "pass":
            status = "fixed"
            fixes.append({"scenario": name, "kind": "scenario", "baseline": bv, "candidate": cv})
        elif bv == cv == "pass":
            status = "still_passing"
        elif bv == cv:
            status = "still_failing"
        else:
            status = "changed_failure"
        # A scenario that failed on both sides can still regress internally, e.g. it
        # now fails at an earlier stage or breaks an invariant that used to hold.
        for item in s_reg:
            regressions.append({"scenario": name, "kind": "stage", **item})
        for item in i_reg:
            regressions.append({"scenario": name, "kind": "invariant", **item})
        for item in s_fix:
            fixes.append({"scenario": name, "kind": "stage", **item})
        for item in i_fix:
            fixes.append({"scenario": name, "kind": "invariant", **item})
        if status == "still_failing" and (s_reg or i_reg):
            status = "still_failing_with_regressions"
        entry["status"] = status
        scenarios.append(entry)

    if regressions:
        verdict = "regressed"
    elif fixes:
        verdict = "improved"
    else:
        verdict = "unchanged"
    return {
        "schema_version": SCHEMA_VERSION,
        "baseline": {
            "patch": _first(baseline, "patch"),
            "commit": _first(baseline, "commit"),
        },
        "candidate": {
            "patch": _first(candidate, "patch"),
            "commit": _first(candidate, "commit"),
        },
        "scenarios": scenarios,
        "regressions": regressions,
        "fixes": fixes,
        "verdict": verdict,
    }


def _first(runs: dict[str, dict[str, Any]], key: str) -> Any:
    for rec in runs.values():
        if rec.get(key) is not None:
            return rec.get(key)
    return None


def format_diff(diff: dict[str, Any]) -> str:
    lines = [
        f"baseline:  patch={diff['baseline']['patch']} commit={diff['baseline']['commit']}",
        f"candidate: patch={diff['candidate']['patch']} commit={diff['candidate']['commit']}",
        "",
    ]
    for s in diff["scenarios"]:
        lines.append(
            f"  {s['scenario']}: {s.get('baseline_verdict')} -> {s.get('candidate_verdict')}  [{s['status']}]"
        )
        for ch in s.get("stage_changes", []):
            if ch["baseline"] == "skipped" or ch["candidate"] == "skipped":
                continue
            lines.append(f"      stage {ch['stage']}: {ch['baseline']} -> {ch['candidate']}")
        for ch in s.get("invariant_changes", []):
            if ch["baseline"] is None or ch["candidate"] is None:
                continue
            lines.append(f"      invariant {ch['invariant']}: {ch['baseline']} -> {ch['candidate']}")
    lines.append("")
    lines.append(f"regressions: {len(diff['regressions'])}")
    for r in diff["regressions"]:
        what = r.get("invariant") or r.get("stage") or "scenario"
        lines.append(f"  - {r['scenario']} / {what}: {r['baseline']} -> {r['candidate']}")
    lines.append(f"fixes: {len(diff['fixes'])}")
    for f in diff["fixes"]:
        what = f.get("invariant") or f.get("stage") or "scenario"
        lines.append(f"  - {f['scenario']} / {what}: {f['baseline']} -> {f['candidate']}")
    lines.append(f"diff verdict: {diff['verdict']}")
    return "\n".join(lines)
