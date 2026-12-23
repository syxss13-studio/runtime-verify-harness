"""Pipeline configuration loading (JSON, or TOML on Python 3.11+)."""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

STAGE_ORDER = ("build_gate", "static_check", "headless_boot", "invariant_checks")

# Trace stage keys follow the names used in Engineering Note 02.
TRACE_STAGE_NAMES = {
    "build_gate": "build",
    "static_check": "static_check",
    "headless_boot": "boot",
    "invariant_checks": "assertions",
}

INVARIANT_TYPES = (
    "log_contains",
    "log_absent",
    "log_count",
    "log_order",
    "exit_code",
    "state_equals",
    "state_sync",
)


class ConfigError(ValueError):
    """Raised when a pipeline configuration is invalid."""


def _compile(pattern: Any, where: str) -> re.Pattern[str]:
    if not isinstance(pattern, str):
        raise ConfigError(f"{where}: pattern must be a string")
    try:
        return re.compile(pattern)
    except re.error as exc:
        raise ConfigError(f"{where}: invalid regex {pattern!r}: {exc}") from exc


def _number(value: Any, where: str, default: float) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{where}: expected a number")
    if value <= 0:
        raise ConfigError(f"{where}: must be > 0")
    return float(value)


def _command(value: Any, where: str) -> list[str] | str:
    if isinstance(value, str) and value.strip():
        return value
    if isinstance(value, list) and value and all(isinstance(v, str) for v in value):
        return list(value)
    raise ConfigError(f"{where}: 'command' must be a non-empty string or list of strings")


def _str_list(value: Any, where: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ConfigError(f"{where}: expected a list of strings")
    return list(value)


def _env(value: Any, where: str) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: expected a table/object of strings")
    return {str(k): str(v) for k, v in value.items()}


@dataclass
class BuildGateConfig:
    command: list[str] | str
    timeout_seconds: float = 600.0
    env: dict[str, str] = field(default_factory=dict)
    failure_patterns: list[re.Pattern[str]] = field(default_factory=list)


@dataclass
class StaticCheckConfig:
    command: list[str] | str
    timeout_seconds: float = 120.0
    env: dict[str, str] = field(default_factory=dict)
    failure_patterns: list[re.Pattern[str]] = field(default_factory=list)


@dataclass
class HeadlessBootConfig:
    command: list[str] | str
    ready_patterns: list[re.Pattern[str]]
    timeout_seconds: float = 300.0
    fatal_patterns: list[re.Pattern[str]] = field(default_factory=list)
    use_default_fatal_patterns: bool = True
    stop_input: str | None = "stop\n"
    shutdown_grace_seconds: float = 15.0
    post_ready_seconds: float = 0.0
    env: dict[str, str] = field(default_factory=dict)


@dataclass
class Invariant:
    name: str
    type: str
    spec: dict[str, Any]


@dataclass
class ScenarioConfig:
    name: str
    stages: dict[str, Any]
    patch: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    clean_paths: list[str] = field(default_factory=list)
    repeat: int = 1


@dataclass
class PipelineConfig:
    path: Path
    base_dir: Path
    name: str
    scenarios: list[ScenarioConfig]
    environment: dict[str, Any] = field(default_factory=dict)
    patch: str | None = None
    workdir: str = "."
    output_dir: str = "runtime-verify-out"
    raw: dict[str, Any] = field(default_factory=dict)


def _parse_build(raw: Any, where: str) -> BuildGateConfig:
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: must be a table/object")
    failures = _str_list(raw.get("failure_patterns"), f"{where}.failure_patterns")
    return BuildGateConfig(
        command=_command(raw.get("command"), where),
        timeout_seconds=_number(raw.get("timeout_seconds"), f"{where}.timeout_seconds", 600.0),
        env=_env(raw.get("env"), f"{where}.env"),
        failure_patterns=[_compile(p, f"{where}.failure_patterns") for p in failures],
    )


def _parse_static_check(raw: Any, where: str) -> StaticCheckConfig:
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: must be a table/object")
    failures = _str_list(raw.get("failure_patterns"), f"{where}.failure_patterns")
    return StaticCheckConfig(
        command=_command(raw.get("command"), where),
        timeout_seconds=_number(raw.get("timeout_seconds"), f"{where}.timeout_seconds", 120.0),
        env=_env(raw.get("env"), f"{where}.env"),
        failure_patterns=[_compile(p, f"{where}.failure_patterns") for p in failures],
    )


def _parse_boot(raw: Any, where: str) -> HeadlessBootConfig:
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: must be a table/object")
    ready = _str_list(raw.get("ready_patterns"), f"{where}.ready_patterns")
    if not ready:
        raise ConfigError(
            f"{where}: 'ready_patterns' must list at least one pattern; boot success is "
            "defined by reaching a log condition, not by staying alive"
        )
    fatal = _str_list(raw.get("fatal_patterns"), f"{where}.fatal_patterns")
    stop_input = raw.get("stop_input", "stop\n")
    if stop_input is not None and not isinstance(stop_input, str):
        raise ConfigError(f"{where}.stop_input: must be a string or null")
    post_ready = raw.get("post_ready_seconds", 0.0)
    if isinstance(post_ready, bool) or not isinstance(post_ready, (int, float)) or post_ready < 0:
        raise ConfigError(f"{where}.post_ready_seconds: must be a non-negative number")
    return HeadlessBootConfig(
        command=_command(raw.get("command"), where),
        ready_patterns=[_compile(p, f"{where}.ready_patterns") for p in ready],
        timeout_seconds=_number(raw.get("timeout_seconds"), f"{where}.timeout_seconds", 300.0),
        fatal_patterns=[_compile(p, f"{where}.fatal_patterns") for p in fatal],
        use_default_fatal_patterns=bool(raw.get("use_default_fatal_patterns", True)),
        stop_input=stop_input,
        shutdown_grace_seconds=_number(
            raw.get("shutdown_grace_seconds"), f"{where}.shutdown_grace_seconds", 15.0
        ),
        post_ready_seconds=float(post_ready),
        env=_env(raw.get("env"), f"{where}.env"),
    )


def _parse_invariants(raw: Any, where: str) -> list[Invariant]:
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: must be a table/object")
    items = raw.get("invariants")
    if not isinstance(items, list) or not items:
        raise ConfigError(f"{where}: 'invariants' must be a non-empty list")
    out: list[Invariant] = []
    seen: set[str] = set()
    for idx, item in enumerate(items):
        loc = f"{where}.invariants[{idx}]"
        if not isinstance(item, dict):
            raise ConfigError(f"{loc}: must be a table/object")
        name = item.get("name")
        if not isinstance(name, str) or not name:
            raise ConfigError(f"{loc}: 'name' is required")
        if name in seen:
            raise ConfigError(f"{loc}: duplicate invariant name {name!r}")
        seen.add(name)
        kind = item.get("type")
        if kind not in INVARIANT_TYPES:
            raise ConfigError(
                f"{loc}: unknown type {kind!r}; expected one of {', '.join(INVARIANT_TYPES)}"
            )
        spec = dict(item)
        if kind in ("log_contains", "log_absent"):
            spec["_pattern"] = _compile(item.get("pattern"), f"{loc}.pattern")
        elif kind == "log_count":
            spec["_pattern"] = _compile(item.get("pattern"), f"{loc}.pattern")
            for key in ("min", "max", "equals"):
                if key in item and (isinstance(item[key], bool) or not isinstance(item[key], int)):
                    raise ConfigError(f"{loc}.{key}: must be an integer")
            if not any(k in item for k in ("min", "max", "equals")):
                raise ConfigError(f"{loc}: log_count needs at least one of min, max, equals")
        elif kind == "log_order":
            pats = _str_list(item.get("patterns"), f"{loc}.patterns")
            if len(pats) < 2:
                raise ConfigError(f"{loc}: log_order needs at least two patterns")
            spec["_patterns"] = [_compile(p, f"{loc}.patterns") for p in pats]
        elif kind == "exit_code":
            exp = item.get("equals", 0)
            if isinstance(exp, bool) or not isinstance(exp, int):
                raise ConfigError(f"{loc}.equals: must be an integer")
            spec["equals"] = exp
        elif kind == "state_equals":
            if not isinstance(item.get("file"), str):
                raise ConfigError(f"{loc}: 'file' is required")
            expected = item.get("expected")
            if not isinstance(expected, dict) or not expected:
                raise ConfigError(f"{loc}: 'expected' must be a non-empty object of path -> value")
        elif kind == "state_sync":
            for key in ("server", "client"):
                if not isinstance(item.get(key), str):
                    raise ConfigError(f"{loc}: '{key}' file path is required")
            paths = item.get("paths")
            if paths is not None and (
                not isinstance(paths, list) or not all(isinstance(p, str) for p in paths)
            ):
                raise ConfigError(f"{loc}.paths: must be a list of dotted paths")
            tick_paths = item.get("tick_paths")
            if tick_paths is not None and (
                not isinstance(tick_paths, list) or not all(isinstance(p, str) for p in tick_paths)
            ):
                raise ConfigError(f"{loc}.tick_paths: must be a list of dotted paths")
        out.append(Invariant(name=name, type=kind, spec=spec))
    return out


_PARSERS = {
    "build_gate": _parse_build,
    "static_check": _parse_static_check,
    "headless_boot": _parse_boot,
    "invariant_checks": _parse_invariants,
}


def _parse_stages(raw: Any, where: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or not raw:
        raise ConfigError(f"{where}: 'stages' must be a non-empty table/object")
    unknown = sorted(set(raw) - set(STAGE_ORDER))
    if unknown:
        raise ConfigError(f"{where}: unknown stage(s): {', '.join(unknown)}")
    return {name: _PARSERS[name](raw[name], f"{where}.{name}") for name in STAGE_ORDER if name in raw}


def _merge_stages(defaults: Any, override: Any) -> dict[str, Any]:
    merged = dict(defaults or {})
    for key, value in dict(override or {}).items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = {**merged[key], **value}
        else:
            merged[key] = value
    return merged


def load_raw(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    suffix = path.suffix.lower()
    if suffix == ".json":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ConfigError(f"{path}: invalid JSON: {exc}") from exc
    elif suffix == ".toml":
        if sys.version_info < (3, 11):
            raise ConfigError(
                f"{path}: TOML configs need Python 3.11+ (tomllib); use a JSON config on Python 3.10"
            )
        import tomllib

        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"{path}: invalid TOML: {exc}") from exc
    else:
        raise ConfigError(f"{path}: unsupported config extension {suffix!r} (use .json or .toml)")
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: top level must be an object/table")
    return data


def load_pipeline(path: str | os.PathLike[str]) -> PipelineConfig:
    cfg_path = Path(path).resolve()
    if not cfg_path.is_file():
        raise ConfigError(f"config not found: {cfg_path}")
    raw = load_raw(cfg_path)
    default_stages = raw.get("stages")
    scenarios_raw = raw.get("scenarios")
    scenarios: list[ScenarioConfig] = []
    if scenarios_raw is None:
        scenarios.append(
            ScenarioConfig(
                name=str(raw.get("name", "default")),
                stages=_parse_stages(default_stages, "stages"),
                clean_paths=_str_list(raw.get("clean_paths"), "clean_paths"),
            )
        )
    else:
        if not isinstance(scenarios_raw, list) or not scenarios_raw:
            raise ConfigError("'scenarios' must be a non-empty list")
        names: set[str] = set()
        for idx, sc in enumerate(scenarios_raw):
            loc = f"scenarios[{idx}]"
            if not isinstance(sc, dict):
                raise ConfigError(f"{loc}: must be a table/object")
            name = sc.get("name")
            if not isinstance(name, str) or not name:
                raise ConfigError(f"{loc}: 'name' is required")
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
                raise ConfigError(f"{loc}: name may only contain letters, digits, '_', '.', '-'")
            if name in names:
                raise ConfigError(f"{loc}: duplicate scenario name {name!r}")
            names.add(name)
            stages = _parse_stages(_merge_stages(default_stages, sc.get("stages")), f"{loc}.stages")
            repeat = sc.get("repeat", 1)
            if isinstance(repeat, bool) or not isinstance(repeat, int) or repeat < 1:
                raise ConfigError(f"{loc}.repeat: must be an integer >= 1")
            scenarios.append(
                ScenarioConfig(
                    name=name,
                    stages=stages,
                    patch=sc.get("patch"),
                    env=_env(sc.get("env"), f"{loc}.env"),
                    clean_paths=_str_list(sc.get("clean_paths", raw.get("clean_paths")), f"{loc}.clean_paths"),
                    repeat=repeat,
                )
            )
    env_meta = raw.get("environment") or {}
    if not isinstance(env_meta, dict):
        raise ConfigError("'environment' must be a table/object")
    return PipelineConfig(
        path=cfg_path,
        base_dir=cfg_path.parent,
        name=str(raw.get("name", cfg_path.stem)),
        scenarios=scenarios,
        environment=dict(env_meta),
        patch=raw.get("patch"),
        workdir=str(raw.get("workdir", ".")),
        output_dir=str(raw.get("output_dir", "runtime-verify-out")),
        raw=raw,
    )
