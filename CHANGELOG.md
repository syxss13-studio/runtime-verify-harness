# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [0.1.0] - 2026-12-23

### Added
- Ordered, fail-fast stages: `build_gate`, `headless_boot`, `invariant_checks`.
- Invariant types: `log_contains`, `log_absent`, `log_count`, `log_order`, `exit_code`, `state_equals`, `state_sync` (with first divergent tick).
- Diagnostic classification for mixin injection errors, loader API mismatches, mod loading errors, JVM crashes, Lua runtime/hook errors, state desync and build errors.
- Structured per-scenario traces (`schema_version: "1.0"`) and per-run records.
- `runtime-verify diff` for baseline vs candidate regression/fix detection.
- `repeat` option that reports self-disagreeing scenarios as `flaky`.
- Mock-runtime example pipelines with injected faults.
- JSON Schema for traces in `schema/trace.schema.json`, checked by the test suite.
- Contributing guide, issue and pull request templates.

[0.1.0]: https://github.com/syxss13-studio/runtime-verify-harness/releases/tag/v0.1.0
