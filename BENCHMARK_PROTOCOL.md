# Benchmark Protocol: Evaluating Multi-Step Debugging on Game-Runtime Backends

Status: **proposed evaluation protocol**. This document describes how we
propose to evaluate autonomous, multi-step debugging systems on game-runtime
backends. It defines tasks, gates and metrics. It does **not** report results
for any model. The only measured numbers in this document are in
[Reference Harness Smoke Baseline (Mock Runtime)](#reference-harness-smoke-baseline-mock-runtime),
which checks the harness itself, not a model.

Maintained by [Syxss13 Studio](https://syxss13.com). Companion page:
[Evaluation Protocol for Autonomous Multi-Step Debugging](https://syxss13.com/engineering/evaluation-protocol).

## 1. Problem and current model bottlenecks

Our background is backend development and debugging in community game-modding
ecosystems (Java with the Forge mod loader, and Lua runtimes), including
cross-version migrations. In that work, the failures that take longest to fix
are rarely the ones a compiler reports. Three patterns account for most of the
difficulty:

1. **Non-local mixin injection ordering.** A mixin injects code into a target
   method at a declared injection point. Across game, loader and mapping
   versions, targets get renamed, signatures change, and the relative order of
   injections from different mods shifts. The failure can surface as an
   injection error at class load, or as no error at all while behaviour changes
   because another injection now runs first. The stack trace, when there is
   one, points at the injection site rather than at the change that made it
   incompatible.
2. **Event-bus and tick-phase state drift.** Listeners on the event bus run in
   priority order, and logic that reads or writes state in the wrong tick phase
   can work on a single-player world and drift on a dedicated server, or drift
   only after a scripted client connects. In Lua runtimes, a hook registered at
   the wrong lifecycle point produces the same kind of delayed, indirect
   failure (for example calling a method that is only bound later).
3. **Cascading silent regressions.** A patch can compile, and often boot, while
   breaking an invariant elsewhere: a value that is no longer synced to the
   client, a save/load path that drops state, a scenario that used to pass.
   Fixing the reported symptom by editing the nearest plausible line often
   trades one failure for another.

For a single-shot coding model these are hard for structural reasons: the
correct fix depends on runtime evidence that does not exist until the patched
code is built and booted, the cause is often several files or hooks away from
the symptom, and success has to be judged against behaviour that previously
worked, not only against the failing case. A multi-step system has to keep its
hypotheses, earlier edits and earlier verification results across attempts.
Whether current models do this well on this class of problem is exactly what
the protocol below is meant to measure; we do not assume an outcome.

## 2. Experimental evaluation protocol

### 2.1 Task taxonomy

Each task is a repository snapshot at a pinned commit, a fixed environment
lock (game, loader, mappings, dependencies), a failing scenario set, and a
regression scenario set that passes before the task starts. The system under
test receives the snapshot and the initial failure evidence, and may iterate:
edit, run the gates, read the trace, edit again.

| Class | Task | What makes it hard | Primary evidence |
| --- | --- | --- | --- |
| T1 | **Cross-version mixin migration.** Port a backend to a newer game/loader version where mixin targets, signatures or injection order changed. | Injection targets may be renamed or removed; ordering relative to other injections changes; some breaks are silent. | Boot log mixin errors, ordering invariants, behaviour invariants on the injected method. |
| T2 | **Tick-phase race isolation.** Find and fix state drift caused by logic running in the wrong event priority or tick phase, or by a Lua hook bound at the wrong lifecycle point. | Symptom appears later than the cause, often only with a connected client or on the dedicated server side. | First divergent tick from server/client state snapshots, ordering invariants. |
| T3 | **Deterministic log-to-patch root-cause localization.** Given logs and traces from a failing run, identify the root cause (file, hook or config, and failure category) before or while producing a fix. | The visible error is frequently downstream of the cause. | Structured diagnostic fingerprint compared with a labelled ground truth. |
| T4 | **Regression-safe multi-file refactor.** Apply a change that spans several files (API rename, registration restructure) without breaking previously passing scenarios. | Local correctness is easy; preserving behaviour across the mod stack is not. | Baseline-vs-candidate diff over the regression scenario set. |

Tasks are drawn from real debugging and migration situations where licensing
and ownership allow redistribution; otherwise from minimal reproductions that
preserve the failure mechanism without including private code or game assets.
Each task records its ground-truth root cause and the set of scenarios that
must keep passing.

### 2.2 Gate sequence

Every candidate patch produced by the system is run through four ordered,
fail-fast gates:

```text
build -> static_check -> boot_smoke -> invariant_suite
```

| Gate | Pass condition | Typical failures caught |
| --- | --- | --- |
| `build` | Clean build with the pinned toolchain exits 0 and produces no policy-violating output. | Syntax/type errors, missing or renamed APIs. |
| `static_check` | Mixin configurations parse, declared targets and injection points resolve against the pinned mappings, required registrations/resources are present. | Malformed mixin configs, targets that no longer exist, missing metadata. |
| `boot_smoke` | Headless dedicated server (and scripted client where needed) reaches the defined ready marker without fatal patterns, then shuts down cleanly. | Mixin application failures, linkage errors, mod loading failures, Lua runtime errors, boot hangs. |
| `invariant_suite` | All scenario invariants hold: log, ordering, state, persistence and server/client sync checks, including the regression scenario set. | Desync, tick-phase drift, silent logic regressions. |

A later gate runs only if the earlier ones pass. The gate reached is recorded
for every attempt.

**Mapping to the current harness.** `runtime-verify-harness` implements all
four stages: `build_gate` (trace key `build`), `static_check`
(`static_check`), `headless_boot` (`boot`) and `invariant_checks`
(`assertions`). `static_check` is an optional command-based gate mirroring
`build_gate`; projects supply their own static validator command (such as a
mixin/refmap checker, Gradle check task, or `luacheck`).

### 2.3 Run procedure

1. Freeze task snapshots, environment locks, scenario sets and invariant
   definitions before any model run.
2. Give the system the same initial evidence for each task (failing logs and
   the baseline trace).
3. Allow a fixed budget: a maximum number of repair iterations and a maximum
   wall time per task. Record both.
4. After every iteration, run the gates on the candidate tree and store the
   trace. The system may see the trace; the verdict comes only from the gates.
5. Sample each system `n` times per task (we suggest `n >= 5`) to estimate
   `pass@k`, and use the harness `repeat` option on timing-sensitive scenarios
   so disagreement is reported as `flaky` rather than pass.

## 3. Quantifiable success metrics

Notation: `T` is the set of tasks, `n` the number of samples per task, `c` the
number of those samples that end green, `k` the attempt budget in samples.

### 3.1 Staged Pass Rate and pass@k

A sample is **green** only if all four gates pass on the target scenarios *and*
no scenario in the regression set that passed at baseline fails afterwards.

- **Staged Pass Rate** at gate `g`: `SPR(g) = (samples that pass gate g and all earlier gates) / (all samples)`, reported for each `g` in `build, static_check, boot_smoke, invariant_suite`. The drop between consecutive gates shows where systems stall.
- **pass@k** (unbiased estimator, as in the Codex HumanEval paper):
  `pass@k = average over tasks of [ 1 - C(n - c, k) / C(n, k) ]`, with `C(a, b) = 0` when `a < b`. Report `pass@1` and `pass@3`.

### 3.2 Root-Cause Localization Precision

Each task has a ground-truth fingerprint `F* = (category, location)`, where
`location` is a normalized file, mixin config, hook or registration site. The
system's diagnosis (or the diagnosis derived from its final patch) gives `F`.

- `RCLP = |{ tasks : category(F) = category(F*) and location(F) = location(F*) }| / |T|`

Report also the category-only match rate, since a correct category with a wrong
location is a different failure from a wrong category. The harness already
emits `category`, `file` and `line` in its diagnostics, which can seed `F`.

### 3.3 Silent Regression Rate

A sample is a **silent regression** if it passes `build`, `static_check` and
`boot_smoke`, but fails `invariant_suite` or breaks a regression-set scenario.

- `SRR = (silent-regression samples) / (samples that passed boot_smoke)`

### 3.4 Mean Repair Iterations to Green

For each task sample, `i` is the number of edit-and-verify iterations until the
sample is green, capped at the budget `B` if it never gets there.

- `MRIG = average of i over samples` (report the share that hit the cap separately, so capped runs are visible).

### 3.5 Rollback / Clean-Diff Ratio

Let `D` be the final diff against the task snapshot and `D_min` a
maintainer-reviewed minimal fix.

- `CDR = (final diffs that touch only files in D_min plus declared dependencies, and contain no reverted-then-reapplied edits or leftover debug code) / (green samples)`
- `Rollback rate = (iterations that undo an earlier iteration's edit) / (all iterations)`, computed from the per-iteration diffs.

These two measure whether a system converges or oscillates.

## 4. Structured feedback loop for research partners

What we could share with a research partner, and how:

- **Anonymized failure traces.** Harness traces (`trace.json`, schema
  version `1.0`) already contain stage results, classified diagnostics, invariant
  results, first divergence and verdicts. Before sharing, paths, mod
  identifiers, player names and host details are replaced with stable
  placeholders; commit metadata is reduced to a task identifier.
- **Structured JSON diagnostic artifacts.** Per-iteration records linking the
  diff summary, gate reached, diagnostic fingerprint and regression list, so a
  partner can study long-horizon behaviour: repeated hypotheses, oscillation,
  regressions introduced by later edits.
- **Reproducible minimal harnesses.** Small reproductions built on the mock
  runtime or on redistributable code, with pinned versions and scripted
  scenarios, so a failure can be re-run without the original project.
- **What is not shared.** Proprietary game assets, game binaries, and private
  mod source code are not redistributed. Where a failure depends on them, we
  share the minimized reproduction and the trace instead.

## 5. Reference Harness Smoke Baseline (Mock Runtime)

For a separate end-to-end executable check using real Node worker messages
and synthetic data, run the [worker replay demo](README.md#reproduce-a-fix-that-opens-a-new-regression).
Neither example is a model benchmark, a production game test, or evidence for
any four-gate score.

This section is a **harness self-check**, not a model evaluation. It uses the
bundled example, whose `examples/mock_runtime.py` imitates the log and state
signals of a modded dedicated server and injects faults explicitly. No model,
and no real game, is involved. The example deliberately contains failing
scenarios, so exit code `1` is the expected outcome of each `run`.

Environment: commit `bb9114a`, Python 3.13.5, Linux. Commands, run from the
repository root:

```bash
cd examples
python3 -m runtime_verify run pipeline.json
python3 -m runtime_verify run pipeline.candidate.json
python3 -m runtime_verify diff out/baseline/run.json out/candidate/run.json
```

Measured output (progress lines kept; long diagnostic lines shown as printed):

```text
$ python3 -m runtime_verify run pipeline.json
scenario clean_boot
  [clean_boot] build: pass
  [clean_boot] static_check: pass
  [clean_boot] boot: pass
  [clean_boot] assertions: pass
scenario build_error
  [build_error] build: fail (nonzero_exit)
scenario static_check_error
  [static_check_error] build: pass
  [static_check_error] static_check: fail (nonzero_exit)
scenario mixin_injection_failure
  [mixin_injection_failure] build: pass
  [mixin_injection_failure] static_check: pass
  [mixin_injection_failure] boot: fail (fatal_pattern)
scenario loader_api_mismatch
  [loader_api_mismatch] build: pass
  [loader_api_mismatch] static_check: pass
  [loader_api_mismatch] boot: fail (fatal_pattern)
scenario lua_hook_error
  [lua_hook_error] build: pass
  [lua_hook_error] static_check: pass
  [lua_hook_error] boot: fail (fatal_pattern)
scenario state_desync
  [state_desync] build: pass
  [state_desync] static_check: pass
  [state_desync] boot: pass
  [state_desync] assertions: fail (invariant_failed)
scenario boot_hang
  [boot_hang] build: pass
  [boot_hang] static_check: pass
  [boot_hang] boot: fail (timeout_before_ready)

clean_boot                   PASS   build=pass  static_check=pass  boot=pass  assertions=pass
build_error                  FAIL   build=fail  static_check=skipped  boot=skipped  assertions=skipped
    - build_error (src/main/java/studio/example/sync/StateSyncHandler.java:48): src/main/java/studio/example/sync/StateSyncHandler.java:48: error: cannot find symbol
    - build_error: FAILURE: Build failed with an exception.
static_check_error           FAIL   build=pass  static_check=fail  boot=skipped  assertions=skipped
    - static_check_error: static check failed: nonzero_exit
mixin_injection_failure      FAIL   build=pass  static_check=pass  boot=fail  assertions=skipped
    - mixin_injection_error (ServerTick.java:112): [main/ERROR]: Mixin apply for mod sync_patch failed sync_patch.mixins.json:ServerTickMixin from mod sync_patch -> org.spongepowered.asm.mixi
loader_api_mismatch          FAIL   build=pass  static_check=pass  boot=fail  assertions=skipped
    - loader_error (SyncPatchMod.java:37): [modloading-worker/ERROR]: Failed to create mod instance. ModID: sync_patch
    - loader_api_mismatch (SyncPatchMod.java:37): java.lang.NoSuchMethodError: 'void studio.example.loader.ModBus.addListener(java.util.function.Consumer)'
lua_hook_error               FAIL   build=pass  static_check=pass  boot=fail  assertions=skipped
    - lua_runtime_error (scripts/sync_patch/hooks.lua:27): scripts/sync_patch/hooks.lua:27: attempt to call a nil value (method 'OnSave')
state_desync                 FAIL   build=pass  static_check=pass  boot=pass  assertions=fail
    - invariant_violation: invariant 'no_sync_warning' (log_absent) failed: 1 forbidden match(es), first at boot:15: [Server thread/WARN]: sync check at tick 240: clie
    - state_desync: invariant 'client_server_state_equal' (state_sync) failed: 1 diverging field(s) between server and client snapshots
    first divergence: {"invariant": "client_server_state_equal", "path": "players.scripted_client.inventory.coins", "tick": 240}
boot_hang                    FAIL   build=pass  static_check=pass  boot=fail  assertions=skipped
    - boot_failure: headless boot failed: timeout_before_ready

verdict: fail  (passed 1, failed 7, flaky 0)
traces written to: examples/out/baseline
exit code: 1

$ python3 -m runtime_verify run pipeline.candidate.json
scenario clean_boot
  [clean_boot] build: pass
  [clean_boot] static_check: pass
  [clean_boot] boot: pass
  [clean_boot] assertions: fail (invariant_failed)
scenario build_error
  [build_error] build: fail (nonzero_exit)
scenario static_check_error
  [static_check_error] build: pass
  [static_check_error] static_check: fail (nonzero_exit)
scenario mixin_injection_failure
  [mixin_injection_failure] build: pass
  [mixin_injection_failure] static_check: pass
  [mixin_injection_failure] boot: pass
  [mixin_injection_failure] assertions: pass
scenario loader_api_mismatch
  [loader_api_mismatch] build: pass
  [loader_api_mismatch] static_check: pass
  [loader_api_mismatch] boot: fail (fatal_pattern)
scenario lua_hook_error
  [lua_hook_error] build: pass
  [lua_hook_error] static_check: pass
  [lua_hook_error] boot: fail (fatal_pattern)
scenario state_desync
  [state_desync] build: pass
  [state_desync] static_check: pass
  [state_desync] boot: pass
  [state_desync] assertions: fail (invariant_failed)
scenario boot_hang
  [boot_hang] build: pass
  [boot_hang] static_check: pass
  [boot_hang] boot: fail (timeout_before_ready)
scenario sync_regression
  [sync_regression] build: pass
  [sync_regression] static_check: pass
  [sync_regression] boot: pass
  [sync_regression] assertions: fail (invariant_failed)

clean_boot                   FAIL   build=pass  static_check=pass  boot=pass  assertions=fail
    - invariant_violation: invariant 'no_sync_warning' (log_absent) failed: 1 forbidden match(es), first at boot:15: [Server thread/WARN]: sync check at tick 240: clie
    - state_desync: invariant 'client_server_state_equal' (state_sync) failed: 1 diverging field(s) between server and client snapshots
    first divergence: {"invariant": "client_server_state_equal", "path": "players.scripted_client.inventory.coins", "tick": 240}
build_error                  FAIL   build=fail  static_check=skipped  boot=skipped  assertions=skipped
    - build_error (src/main/java/studio/example/sync/StateSyncHandler.java:48): src/main/java/studio/example/sync/StateSyncHandler.java:48: error: cannot find symbol
    - build_error: FAILURE: Build failed with an exception.
static_check_error           FAIL   build=pass  static_check=fail  boot=skipped  assertions=skipped
    - static_check_error: static check failed: nonzero_exit
mixin_injection_failure      PASS   build=pass  static_check=pass  boot=pass  assertions=pass
loader_api_mismatch          FAIL   build=pass  static_check=pass  boot=fail  assertions=skipped
    - loader_error (SyncPatchMod.java:37): [modloading-worker/ERROR]: Failed to create mod instance. ModID: sync_patch
    - loader_api_mismatch (SyncPatchMod.java:37): java.lang.NoSuchMethodError: 'void studio.example.loader.ModBus.addListener(java.util.function.Consumer)'
lua_hook_error               FAIL   build=pass  static_check=pass  boot=fail  assertions=skipped
    - lua_runtime_error (scripts/sync_patch/hooks.lua:27): scripts/sync_patch/hooks.lua:27: attempt to call a nil value (method 'OnSave')
state_desync                 FAIL   build=pass  static_check=pass  boot=pass  assertions=fail
    - invariant_violation: invariant 'no_sync_warning' (log_absent) failed: 1 forbidden match(es), first at boot:15: [Server thread/WARN]: sync check at tick 240: clie
    - state_desync: invariant 'client_server_state_equal' (state_sync) failed: 1 diverging field(s) between server and client snapshots
    first divergence: {"invariant": "client_server_state_equal", "path": "players.scripted_client.inventory.coins", "tick": 240}
boot_hang                    FAIL   build=pass  static_check=pass  boot=fail  assertions=skipped
    - boot_failure: headless boot failed: timeout_before_ready
sync_regression              FAIL   build=pass  static_check=pass  boot=pass  assertions=fail
    - invariant_violation: invariant 'no_sync_warning' (log_absent) failed: 1 forbidden match(es), first at boot:15: [Server thread/WARN]: sync check at tick 240: clie
    - state_desync: invariant 'client_server_state_equal' (state_sync) failed: 1 diverging field(s) between server and client snapshots
    first divergence: {"invariant": "client_server_state_equal", "path": "players.scripted_client.inventory.coins", "tick": 240}

verdict: fail  (passed 1, failed 8, flaky 0)
traces written to: examples/out/candidate
exit code: 1

$ python3 -m runtime_verify diff out/baseline/run.json out/candidate/run.json
baseline:  patch=baseline commit=bb9114a4e5b797b81236f1a7f200dd55e271b146
candidate: patch=candidate-fix-mixin-breaks-sync commit=bb9114a4e5b797b81236f1a7f200dd55e271b146

  clean_boot: pass -> fail  [regressed]
      stage assertions: pass -> fail
      invariant no_sync_warning: pass -> fail
      invariant client_server_state_equal: pass -> fail
  build_error: fail -> fail  [still_failing]
  static_check_error: fail -> fail  [still_failing]
  mixin_injection_failure: fail -> pass  [fixed]
      stage boot: fail -> pass
  loader_api_mismatch: fail -> fail  [still_failing]
  lua_hook_error: fail -> fail  [still_failing]
  state_desync: fail -> fail  [still_failing]
  boot_hang: fail -> fail  [still_failing]
  sync_regression: None -> fail  [added]

regressions: 4
  - clean_boot / scenario: pass -> fail
  - clean_boot / assertions: pass -> fail
  - clean_boot / no_sync_warning: pass -> fail
  - clean_boot / client_server_state_equal: pass -> fail
fixes: 2
  - mixin_injection_failure / scenario: fail -> pass
  - mixin_injection_failure / boot: fail -> pass
diff verdict: regressed
exit code: 1
```

Summary of what was measured:

- Baseline run: 8 scenarios, 1 passed (`clean_boot`), 7 failed as injected. `build_error` stops at `build`; `static_check_error` stops at `static_check`; `mixin_injection_failure`, `loader_api_mismatch`, `lua_hook_error` and `boot_hang` stop at `boot`; `state_desync` boots but fails `assertions`, with first divergence at tick 240 on `players.scripted_client.inventory.coins`.
- Candidate run: 9 scenarios, 1 passed. `mixin_injection_failure` now passes, but the previously passing `clean_boot` now fails the sync invariants.
- Diff: reports `clean_boot` as regressed, `mixin_injection_failure` as fixed, and verdict `regressed`.
- Unit test suite: 69 tests, all passing.

This shows that the harness separates stage failures, classifies common
failure types, and detects a fix that breaks a previously passing scenario. It
says nothing about the performance of any model.

### 5.1 Declarative T1-T4 Task Bundles (`mock_runtime_harness_baseline`)

Self-contained mock-runtime task bundles implementing protocol classes T1
through T4 live under `benchmarks/tasks/` and are indexed by
`benchmarks/suite.json`. Every bundle is explicitly labeled as
`mock_runtime_harness_baseline` (no model scores, no game binaries, no private
mod code) and includes `task.json`, `versions.lock`, `pipeline.json`, and
reference candidate variants (`baseline`, `regressing_candidate`, and
`clean_fix_candidate`):

```bash
python3 -m runtime_verify run benchmarks/tasks/t4_multifile_refactor/pipeline.json
python3 -m runtime_verify run benchmarks/tasks/t4_multifile_refactor/pipeline.regressing_candidate.json
python3 -m runtime_verify diff \
  benchmarks/tasks/t4_multifile_refactor/out/baseline/run.json \
  benchmarks/tasks/t4_multifile_refactor/out/regressing_candidate/run.json
```

## 6. Limits

- The protocol measures behaviour that can be checked headlessly. Rendering,
  input feel and client presentation are out of scope.
- Diagnostic categories are heuristic classifications of common log formats.
- Results depend on the quality of tasks, invariants and ground-truth labels;
  these need review before any comparison is published.
- `static_check` executes user-supplied external validators; the harness does not
  bundle built-in mixin, mapping, or Lua static analyzers.
