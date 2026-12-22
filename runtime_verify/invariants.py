"""Deterministic invariant checks over logs, exit codes and JSON state snapshots.

JSON paths use a dotted syntax: ``players.alice.inventory.coins`` for object keys and
``players[0].x`` or ``players.0.x`` for list indices.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import Invariant

_MISSING = object()
_TOKEN = re.compile(r"([^.\[\]]+)|\[(\d+)\]")


@dataclass
class InvariantResult:
    name: str
    type: str
    result: str  # pass | fail
    detail: str = ""
    diffs: list[dict[str, Any]] = field(default_factory=list)
    first_divergence: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"name": self.name, "type": self.type, "result": self.result}
        if self.detail:
            out["detail"] = self.detail
        if self.diffs:
            out["diffs"] = self.diffs
        if self.first_divergence:
            out["first_divergence"] = self.first_divergence
        return out


def split_path(path: str) -> list[str]:
    parts: list[str] = []
    for m in _TOKEN.finditer(path):
        parts.append(m.group(1) if m.group(1) is not None else m.group(2))
    return parts


def get_path(data: Any, path: str) -> Any:
    cur = data
    for part in split_path(path):
        if isinstance(cur, dict):
            if part not in cur:
                return _MISSING
            cur = cur[part]
        elif isinstance(cur, list):
            if not part.isdigit() or int(part) >= len(cur):
                return _MISSING
            cur = cur[int(part)]
        else:
            return _MISSING
    return cur


def _json_equal(left: Any, right: Any) -> bool:
    if isinstance(left, bool) != isinstance(right, bool):
        return False
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_json_equal(v, right[k]) for k, v in left.items())
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(_json_equal(a, b) for a, b in zip(left, right))
    return left == right


def _show(value: Any) -> Any:
    return "<missing>" if value is _MISSING else value


def flatten(data: Any, prefix: str = "") -> dict[str, Any]:
    """Flatten nested JSON into path -> leaf value, preserving document order."""
    out: dict[str, Any] = {}
    if isinstance(data, dict) and data:
        for key, value in data.items():
            child = f"{prefix}.{key}" if prefix else str(key)
            out.update(flatten(value, child))
    elif isinstance(data, list) and data:
        for i, value in enumerate(data):
            out.update(flatten(value, f"{prefix}[{i}]"))
    else:
        out[prefix] = data
    return out


def _load_json(path: Path) -> tuple[Any, str | None]:
    if not path.is_file():
        return None, f"snapshot not found: {path.name}"
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        return None, f"snapshot {path.name} is not valid JSON: {exc}"


def _paths_under(flat: dict[str, Any], prefixes: list[str] | None) -> list[str]:
    if not prefixes:
        return list(flat)
    keep: list[str] = []
    for key in flat:
        for p in prefixes:
            if key == p or key.startswith(p + ".") or key.startswith(p + "["):
                keep.append(key)
                break
    return keep


def json_diff(left: Any, right: Any, paths: list[str] | None = None) -> list[dict[str, Any]]:
    """Return leaf-level differences between two JSON documents, in left-then-right order."""
    lf, rf = flatten(left), flatten(right)
    order = dict.fromkeys(_paths_under(lf, paths) + _paths_under(rf, paths))
    if paths:
        # Include explicitly requested paths even when both sides lack them as leaves.
        for p in paths:
            if not any(k == p or k.startswith(p + ".") or k.startswith(p + "[") for k in order):
                order[p] = None
    diffs = []
    for key in order:
        lv, rv = lf.get(key, _MISSING), rf.get(key, _MISSING)
        if lv is _MISSING and rv is _MISSING and paths and key in paths:
            lv, rv = get_path(left, key), get_path(right, key)
        if not _json_equal(lv, rv) or (lv is _MISSING and paths and key in paths):
            diffs.append({"path": key, "left": _show(lv), "right": _show(rv)})
    return diffs


def _matching_lines(pattern: re.Pattern[str], logs: dict[str, list[str]]) -> list[tuple[str, int, str]]:
    hits = []
    for source, lines in logs.items():
        for i, line in enumerate(lines):
            if pattern.search(line):
                hits.append((source, i + 1, line))
    return hits


def evaluate(
    invariants: list[Invariant],
    *,
    logs: dict[str, list[str]],
    exit_codes: dict[str, int | None],
    base_dir: Path,
) -> list[InvariantResult]:
    results: list[InvariantResult] = []
    for inv in invariants:
        spec = inv.spec
        kind = inv.type
        if kind == "log_contains":
            hits = _matching_lines(spec["_pattern"], logs)
            need = int(spec.get("min_count", 1))
            ok = len(hits) >= need
            detail = (
                f"matched {len(hits)} line(s), first at {hits[0][0]}:{hits[0][1]}"
                if hits
                else f"pattern {spec['pattern']!r} not found"
            )
            results.append(InvariantResult(inv.name, kind, "pass" if ok else "fail", detail))
        elif kind == "log_absent":
            hits = _matching_lines(spec["_pattern"], logs)
            ok = not hits
            detail = (
                "no matching lines"
                if ok
                else f"{len(hits)} forbidden match(es), first at {hits[0][0]}:{hits[0][1]}: {hits[0][2].strip()[:200]}"
            )
            res = InvariantResult(inv.name, kind, "pass" if ok else "fail", detail)
            if hits and spec.get("tick") is not None:
                res.first_divergence = {"tick": spec["tick"], "invariant": inv.name}
            results.append(res)
        elif kind == "log_count":
            count = len(_matching_lines(spec["_pattern"], logs))
            problems = []
            if "equals" in spec and count != spec["equals"]:
                problems.append(f"expected exactly {spec['equals']}")
            if "min" in spec and count < spec["min"]:
                problems.append(f"expected at least {spec['min']}")
            if "max" in spec and count > spec["max"]:
                problems.append(f"expected at most {spec['max']}")
            detail = f"count={count}" + ("; " + ", ".join(problems) if problems else "")
            results.append(InvariantResult(inv.name, kind, "fail" if problems else "pass", detail))
        elif kind == "log_order":
            stream = spec.get("stream", "boot")
            lines = logs.get(stream)
            if lines is None:
                results.append(InvariantResult(inv.name, kind, "fail", f"log stream {stream!r} did not run"))
                continue
            patterns: list[re.Pattern[str]] = spec["_patterns"]
            pos = 0
            matched: list[int] = []
            failed_at: int | None = None
            for pi, pat in enumerate(patterns):
                found = None
                for i in range(pos, len(lines)):
                    if pat.search(lines[i]):
                        found = i
                        break
                if found is None:
                    failed_at = pi
                    break
                matched.append(found + 1)
                pos = found + 1
            if failed_at is None:
                detail = "observed in order at lines " + ", ".join(map(str, matched))
                results.append(InvariantResult(inv.name, kind, "pass", detail))
            else:
                detail = (
                    f"pattern #{failed_at + 1} {spec['patterns'][failed_at]!r} not observed after "
                    + (f"line {matched[-1]}" if matched else "start of log")
                )
                res = InvariantResult(inv.name, kind, "fail", detail)
                res.first_divergence = {"event_index": failed_at, "invariant": inv.name}
                results.append(res)
        elif kind == "exit_code":
            stage = spec.get("stage", "boot")
            actual = exit_codes.get(stage, _MISSING)
            if actual is _MISSING:
                results.append(InvariantResult(inv.name, kind, "fail", f"stage {stage!r} did not run"))
                continue
            ok = actual == spec["equals"]
            results.append(
                InvariantResult(
                    inv.name, kind, "pass" if ok else "fail", f"{stage} exit code {actual}, expected {spec['equals']}"
                )
            )
        elif kind == "state_equals":
            data, err = _load_json(base_dir / spec["file"])
            if err:
                results.append(InvariantResult(inv.name, kind, "fail", err))
                continue
            diffs = []
            for path, expected in spec["expected"].items():
                actual = get_path(data, path)
                if not _json_equal(actual, expected) or (actual is _MISSING):
                    diffs.append({"path": path, "expected": expected, "actual": _show(actual)})
            res = InvariantResult(
                inv.name,
                kind,
                "fail" if diffs else "pass",
                f"{len(diffs)} of {len(spec['expected'])} expected value(s) differ" if diffs else "all expected values match",
                diffs=diffs,
            )
            if diffs:
                res.first_divergence = {"path": diffs[0]["path"], "invariant": inv.name}
            results.append(res)
        elif kind == "state_sync":
            server, err_s = _load_json(base_dir / spec["server"])
            client, err_c = _load_json(base_dir / spec["client"])
            if err_s or err_c:
                results.append(InvariantResult(inv.name, kind, "fail", "; ".join(e for e in (err_s, err_c) if e)))
                continue
            paths = spec.get("paths")
            diffs = json_diff(server, client, paths)
            diffs = [{"path": d["path"], "server": d["left"], "client": d["right"]} for d in diffs]
            tick, history_error = _first_divergent_tick(server, client, spec.get("tick_paths"))
            detail = f"{len(diffs)} diverging field(s)" if diffs else "selected snapshot fields agree"
            if history_error:
                detail += f"; {history_error}"
            if tick is not None:
                detail += f"; first history divergence at tick {tick}"
            res = InvariantResult(
                inv.name, kind, "fail" if diffs or history_error or tick is not None else "pass",
                detail, diffs=diffs,
            )
            if diffs or tick is not None:
                fd: dict[str, Any] = {"invariant": inv.name}
                if diffs:
                    fd["path"] = diffs[0]["path"]
                if tick is not None:
                    fd["tick"] = tick
                res.first_divergence = fd
            results.append(res)
        else:  # pragma: no cover - config validation prevents this
            results.append(InvariantResult(inv.name, kind, "fail", f"unsupported invariant type {kind}"))
    return results


def _first_divergent_tick(
    server: Any, client: Any, tick_paths: list[str] | None
) -> tuple[int | None, str | None]:
    """Compare complete integer-keyed histories, including transient divergence."""
    candidates = ["ticks"] if tick_paths is None else tick_paths
    best: int | None = None

    def index(records: Any) -> dict[int, Any] | None:
        if not isinstance(records, list):
            return None
        by_tick = {}
        for record in records:
            tick = record.get("tick") if isinstance(record, dict) else None
            if type(tick) is not int or tick in by_tick:
                return None
            by_tick[tick] = record
        return by_tick

    for path in candidates:
        left, right = get_path(server, path), get_path(client, path)
        if tick_paths is None and left is _MISSING and right is _MISSING:
            continue
        s_by, c_by = index(left), index(right)
        if not s_by or not c_by:
            return best, f"history {path!r} must contain non-empty arrays with unique integer ticks"
        for tick in sorted(s_by.keys() | c_by.keys()):
            if not _json_equal(s_by.get(tick, _MISSING), c_by.get(tick, _MISSING)):
                best = tick if best is None else min(best, tick)
                break
    return best, None
