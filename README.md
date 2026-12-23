# runtime-verify-harness

[![CI](https://github.com/syxss13-studio/runtime-verify-harness/actions/workflows/ci.yml/badge.svg)](https://github.com/syxss13-studio/runtime-verify-harness/actions/workflows/ci.yml) ![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue) ![License: MIT](https://img.shields.io/badge/license-MIT-green)

Deterministic, staged verification for patches to JVM / Forge-mod-loader and Lua
game-runtime backends, with structured regression traces.

Maintained by [Syxss13 Studio](https://syxss13.com). The design follows our
engineering note
[Designing Deterministic Headless Verification Loops for Game Runtime Patches](https://syxss13.com/engineering/deterministic-runtime-verification);
the failure categories follow
[Debugging Indirect Failures in Cross-Version Game-Mod Migrations](https://syxss13.com/engineering/mixin-ordering-migrations).

Evaluation protocol: [BENCHMARK_PROTOCOL.md](BENCHMARK_PROTOCOL.md) describes a
proposed protocol for evaluating autonomous multi-step debugging on game-runtime
backends (task classes, gate sequence, metric definitions). It reports no model
results; its only measured numbers come from the bundled mock-runtime example.

## The problem

In mod backends, the obvious success signals are weak. A patch can compile and
still fail when mixins are applied, boot and still break when a scripted client
connects, or fix the scenario that failed while breaking one that used to pass.
Reviewing a diff by eye does not catch this reliably, and raw logs are long and
noisy.

`runtime-verify` runs a patch through ordered, fail-fast gates, judges it with
explicit invariants, and writes one structured JSON trace per scenario. Two
traces (or two runs) can be compared to list what regressed and what was fixed.

## Reproduce a fix that opens a new regression

A real Node.js worker replays synthetic inventory events. A periodic reconciliation
makes the final totals match even when the client was wrong at tick 2. The harness
checks the history, so a final-state-only check cannot hide the bug.

```bash
python tools/worker_replay_demo.py --output-dir replay-evidence
```

Run from the repository root after installing the package (`python -m pip install .`).
Requires Python 3.10+ and Node.js 22+; CI uses Node 24.24.0. Use a fresh output
directory. No API key, game server or third-party assets required.

| Implementation | Retried event | Two legitimate events in one tick | vs. baseline |
|---|---|---|---|
| Baseline | Fails at tick 2 | Passes | Reference |
| Tick-based quick fix | Passes | Fails at tick 2 | Regressed |
| Event-ID fix | Passes | Passes | Improved |

Each cell is checked over three runs (18 total). This validates the harness and
fixture only: no game engine or model was evaluated. See the
[Voyager research proposal](docs/voyager-proposal.md) and
[benchmark protocol](BENCHMARK_PROTOCOL.md) for the proposed next experiment.

## Architecture

```mermaid
flowchart LR
    P[Patch / working tree] --> B
    subgraph Pipeline [runtime-verify run pipeline.json]
        B[1. build_gate<br/>build command, exit code,<br/>timeout, failure patterns]
        H[2. headless_boot<br/>dedicated server / runtime,<br/>ready marker vs fatal patterns,<br/>controlled shutdown]
        I[3. invariant_checks<br/>log invariants, ordering,<br/>exit codes, JSON state<br/>and server/client sync diffs]
        B -- pass --> H
        H -- ready --> I
        B -- fail --> S[later stages: skipped]
        H -- fail --> S
    end
    B -. logs .-> D[diagnostics.py<br/>classify mixin / loader API /<br/>Lua / desync / build failures]
    H -. logs .-> D
    I --> T[trace.py<br/>trace.json per scenario<br/>run.json per run]
    D --> T
    T --> X[runtime-verify diff<br/>baseline vs candidate:<br/>regressions and fixes]
```

Stages map to the note's vocabulary in the trace: `build_gate` → `build`,
`static_check` → `static_check`, `headless_boot` → `boot`,
`invariant_checks` → `assertions`.

## Features

- **Build gate**: runs the build command, captures merged stdout/stderr, exit
  code and wall time, enforces a timeout, and can fail on output patterns
  (for example warnings treated as errors).
- **Static check** (optional): runs a project-supplied static validator command
  (such as a mixin/refmap checker, Gradle check task, or `luacheck`) after
  `build_gate` and fails fast before `headless_boot` on nonzero exit, timeout,
  spawn error, or `failure_patterns`.
- **Headless boot**: launches the runtime, streams its log line by line, and
  decides by log conditions: a configurable *ready* marker is necessary but not sufficient; default
  fatal patterns (mixin application failures, linkage errors, mod loading
  failures, JVM fatal errors, Lua runtime errors) abort early instead of waiting
  for the timeout. On ready, the process is stopped through a configurable
  console command (default `stop`), falling back to SIGTERM and then SIGKILL for
  the process group on POSIX (only the direct child on Windows). Fatal logs
  still fail the gate after readiness, including during shutdown. If console
  shutdown is configured, forced termination or a nonzero exit fails the gate.
  If explicitly disabled (`stop_input: null`), harness-initiated SIGTERM is
  permitted, but SIGKILL and a natural nonzero exit are not.
- **Invariant checks**: `log_contains`, `log_absent`, `log_count`,
  `log_order` (ordering invariants), `exit_code`, `state_equals` (JSON
  snapshot fields) and `state_sync` (server vs client snapshot diff, with the
  first divergent tick when snapshots include per-tick history). Selected tick
  histories must have non-empty records with unique integer ticks; divergence
  fails independently of final state. `log_order` checks its named stream only.
- **Diagnostics**: classifies mixin injection errors, loader API mismatches
  (e.g. `NoSuchMethodError`), mod loading errors, JVM crashes, Lua runtime and
  hook errors, state desync markers and build errors, with source file/line
  hints, exception type, caused-by chain, stack excerpt and surrounding context.
- **Structured traces** (`schema_version: "1.0"`) with patch/commit metadata,
  per-stage status and duration, classified diagnostics, invariant results and
  diffs, first divergence, and a pass/fail verdict.
- **Diff**: `runtime-verify diff baseline.json candidate.json` compares two
  scenario traces or two runs and reports regressions (passed before, not
  passing now, including a removed passing scenario) and fixes.
- **Repeats**: a scenario with `"repeat": N` that disagrees with itself is
  reported as `flaky` rather than pass.
- **Clean state**: `clean_paths` removes listed directories/files inside the
  workdir before each scenario.
- Pure Python standard library, Python 3.10+.

## Quickstart

No installation is required:

```bash
git clone https://github.com/syxss13-studio/runtime-verify-harness.git
cd runtime-verify-harness
python3 -m runtime_verify run examples/pipeline.json
```

Or install the `runtime-verify` command:

```bash
python3 -m pip install .
runtime-verify run examples/pipeline.json
```

The example uses a small mock runtime (`examples/mock_runtime.py`) that imitates
the log and state signals of a modded dedicated server without depending on any
game. `examples/pipeline.json` runs one clean scenario and six scenarios with
explicitly injected faults (build error, mixin injection failure, loader API
mismatch, Lua hook error, server/client desync, boot hang), so you can see both
passing and failing traces from one command. Because injected failures are
expected, the command exits with `1`.

To see regression detection, compare the baseline run with a candidate run in
which the mixin failure is fixed but the previously passing `clean_boot`
scenario now desyncs:

```bash
python3 -m runtime_verify run examples/pipeline.candidate.json
python3 -m runtime_verify diff examples/out/baseline/run.json examples/out/candidate/run.json
```

## CLI

```text
runtime-verify run CONFIG [-o OUTPUT_DIR] [-s SCENARIO] [--patch ID] [--commit SHA] [--json] [-q]
runtime-verify diff BASELINE CANDIDATE [-o DIFF.json] [--json]
runtime-verify diagnose LOGFILE
runtime-verify score MANIFEST [-o SCORECARD.json] [--json] [--baseline-kind KIND]
runtime-verify --version
```

Exit codes: `0` success (run verdict pass / no regressions), `1` verification
failed, flaky, or regressions found, `2` usage or configuration error.

`diff` accepts either a scenario `trace.json` or a whole-run `run.json`.

## Configuration

Configs are JSON, or TOML on Python 3.11+ (via `tomllib`). Paths are resolved
relative to the config file's directory (`workdir` defaults to that directory).
Commands can be a list of arguments (no shell) or a string (run through the
shell). The placeholder `{python}` expands to the interpreter running the
harness.

```json
{
  "name": "my-pipeline",
  "patch": "candidate-id",
  "environment": { "versions": "versions.lock", "side": "dedicated_server" },
  "clean_paths": ["run/world"],
  "stages": {
    "build_gate": {
      "command": ["./gradlew", "build", "--no-daemon"],
      "timeout_seconds": 900
    },
    "headless_boot": {
      "command": ["./gradlew", "runServer", "--no-daemon"],
      "ready_patterns": ["Done \\(.*?\\)! For help, type"],
      "fatal_patterns": ["WATCHDOG"],
      "use_default_fatal_patterns": true,
      "timeout_seconds": 300,
      "stop_input": "stop\n",
      "shutdown_grace_seconds": 20
    },
    "invariant_checks": {
      "invariants": [
        { "name": "server_ready", "type": "log_contains", "pattern": "Done \\(" },
        { "name": "no_desync_log", "type": "log_absent", "pattern": "(?i)desync" },
        { "name": "load_order", "type": "log_order", "patterns": ["Applying mixin", "Constructing mods", "Done \\("] },
        { "name": "coins_saved", "type": "state_equals", "file": "run/server_state.json", "expected": { "players.a.coins": 15 } },
        { "name": "client_server_state_equal", "type": "state_sync", "server": "run/server_state.json", "client": "run/client_state.json", "paths": ["players"] }
      ]
    }
  },
  "scenarios": [
    { "name": "default" },
    { "name": "with_extra_mods", "env": { "MOD_SET": "extended" }, "stages": { "headless_boot": { "timeout_seconds": 420 } } }
  ]
}
```

The build and boot commands above are placeholders: point them at your own
build and dedicated-server launch commands. Stages are optional, but at least
one is required. Multiple scenarios share the top-level `stages` and may
override individual stage keys and environment variables. The harness does not
run scenario actions itself; write snapshots or emit log markers from your
runtime, a server-side test mod/script, or a wrapper command, then assert on
them.

## Trace format

Each scenario writes `<output_dir>/<scenario>/trace.json` plus captured
`build.log` / `static_check.log` / `boot.log`; each run writes `<output_dir>/run.json`.

```json
{
  "schema_version": "1.0",
  "scenario": "state_desync",
  "patch": "baseline",
  "commit": "<git HEAD of the workdir, or null>",
  "environment": { "versions": "versions.lock", "side": "dedicated_server" },
  "stages": {
    "build": { "result": "pass" },
    "boot": { "result": "pass" },
    "assertions": { "result": "fail", "reason": "invariant_failed" }
  },
  "failed_stage": "assertions",
  "first_divergence": { "invariant": "client_server_state_equal", "path": "players.scripted_client.inventory.coins", "tick": 240 },
  "diagnostics": [ { "category": "state_desync", "message": "...", "file": null, "line": null } ],
  "invariants": [ { "name": "client_server_state_equal", "type": "state_sync", "result": "fail", "diffs": [] } ],
  "evidence": { "log_excerpt": ["..."], "state_diff": [] },
  "regressions": [],
  "verdict": "fail"
}
```

A JSON Schema for the scenario trace lives in [`schema/trace.schema.json`](schema/trace.schema.json); the test suite validates every trace the example pipelines write against it.

(The snippet is abbreviated; real traces also include durations, exit codes and
details.) `regressions` is an empty list in a single run because a single run
has no baseline; the regression list is produced by `runtime-verify diff`.
Stage durations are measured wall-clock times and naturally vary between runs;
verdicts and classifications do not depend on them.

## Development

```bash
python3 -m unittest discover -s tests -t tests -v
```

The test suite uses only `unittest` and covers the build gate (pass, failure,
timeout, spawn error, failure patterns), headless boot (ready marker, clean
stop, fatal early abort, exit before ready, timeout, forced kill, child
cleanup), diagnostic classification, every invariant type, trace schema,
repeat/flaky handling, config validation, the CLI exit codes and diff
regression/fix detection, including the bundled example pipelines.

## Scope and limits

- The harness orchestrates commands and interprets their logs and snapshots. It
  does not ship a game, a mod loader, or scenario drivers.
- Diagnostic patterns target common JVM, mixin, mod-loader and Lua log formats.
  They are heuristics; unknown formats fall back to generic stage failure
  categories (`boot_failure`, `build_error`, `static_check_error`, `invariant_violation`).
- Headless checks cannot cover rendering, input feel or client presentation.
- Some timing-sensitive multiplayer behaviour needs repeated runs; use
  `repeat` to surface disagreement as `flaky`.
- Invariants are only as good as the behaviours they describe.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Changes are listed in [CHANGELOG.md](CHANGELOG.md).

## License

MIT © 2026 Syxss13 Studio. See [LICENSE](LICENSE).


## Trust boundary

Run only configurations and child commands you trust, under a least-privilege
account. The harness is not a sandbox: it executes configured commands, inherits
the environment and writes traces that can include raw logs, commands and state.
Review and redact artifacts before sharing. A trace's labels are not independent
attestation. For repeats, the top-level stage logs describe the last attempt;
individual verdicts and diagnostic excerpts are in the corresponding attempt traces.
