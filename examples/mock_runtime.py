#!/usr/bin/env python3
"""Mock game runtime used by the example pipelines.

This is a small, self-contained stand-in for a modded dedicated server. It does
not emulate any specific game. It reproduces the *shape* of the signals that a
verification harness has to interpret:

* build step: parses the patch manifest and "compiles" it, failing the way a
  Java compiler fails on a missing symbol;
* static_check step: validates mixin configurations and resource manifests
  before booting the server;
* boot step: prints loader-style startup logs, applies mixin-style injections,
  loads Lua-style hooks, then either prints a ready marker or a fatal error;
* scenario step: simulates a fixed number of ticks with a scripted client,
  writes authoritative server and client JSON state snapshots (including
  per-tick history), and reacts to a console `stop` command.

Faults are injected explicitly with `--inject` so the example can show both
passing runs and realistic failures:

  none          everything works
  build         compile error (missing/renamed API after a migration)
  static_check  static mixin configuration / refmap validation error
  mixin         mixin injection target cannot be resolved at class load
  loader_api    linkage error from a loader API change (NoSuchMethodError)
  lua           Lua hook wrapper calls a nil value
  desync        boot succeeds, but client state diverges from the server
  hang          boot never reaches the ready marker
  nondeterministic  scenario outcome alternates between runs
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
TICKS = 300
FAULTS = ("none", "build", "static_check", "mixin", "loader_api", "lua", "desync", "hang", "nondeterministic")


def log(msg: str) -> None:
    print(msg, flush=True)


def load_manifest(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def resolve_profile(manifest: dict, scenario: str | None) -> dict:
    """Merge top-level fault_profile with any per-scenario profile override."""
    profile: dict = {}
    base = manifest.get("fault_profile")
    if isinstance(base, dict):
        profile.update(base)
    scenarios = manifest.get("scenarios")
    if scenario and isinstance(scenarios, dict):
        sc = scenarios.get(scenario)
        if isinstance(sc, dict):
            profile.update(sc)
    return profile


def do_build(manifest: dict, inject: str, profile: dict | None = None) -> int:
    profile = profile or {}
    log("> Task :compileJava")
    sources = manifest.get("sources", [])
    for src in sources:
        log(f"  compiling {src}")
    if inject == "build" or profile.get("build_error"):
        err_file = profile.get("build_error_file", "src/main/java/studio/example/sync/StateSyncHandler.java")
        err_line = profile.get("build_error_line", 48)
        err_symbol = profile.get("build_error_symbol", "method registerSyncedField(Channel,String)")
        log(f"{err_file}:{err_line}: error: cannot find symbol")
        log("        NetworkHooks.registerSyncedField(channel, FIELD_COINS);")
        log("                     ^")
        log(f"  symbol:   {err_symbol}")
        log("  location: class NetworkHooks")
        log("1 error")
        log("")
        log("FAILURE: Build failed with an exception.")
        log("> Task :compileJava FAILED")
        return 1
    log(f"  compiled {len(sources)} source file(s)")
    log("BUILD SUCCESSFUL")
    return 0


def do_static_check(manifest: dict, inject: str) -> int:
    log("> Task :staticCheck")
    log("  validating mixin configurations and resource manifests")
    if inject == "static_check" or manifest.get("mixin_config_valid", True) is not True:
        log("ERROR: sync_patch.mixins.json: target class 'studio.example.ServerTick' missing refmap entry")
        log("STATIC CHECK FAILED: mixin configuration validation error")
        return 1
    log("  validated mixin configurations against pinned mappings")
    log("STATIC CHECK PASSED")
    return 0


def _apply_mixin_profile(profile: dict) -> tuple[bool, list[str]]:
    """Simulate structured T1 mixin target resolution and priority ordering.

    Returns (ok, ordered_mixin_names).
    """
    mixin_cfg = profile.get("mixin_migration")
    if not isinstance(mixin_cfg, dict):
        return True, []
    target_desc = mixin_cfg.get("target_descriptor")
    expected_desc = mixin_cfg.get("expected_descriptor")
    if target_desc and expected_desc and target_desc != expected_desc:
        mixin_class = mixin_cfg.get("mixin_class", "sync_patch.mixins.json:ServerTickMixin")
        mixin_file = mixin_cfg.get("mixin_file", "ServerTickMixin.java")
        mixin_line = mixin_cfg.get("mixin_line", 42)
        mixin_fqcn = mixin_cfg.get("mixin_fqcn", "studio.example.mixin.ServerTickMixin.onSyncPlayers")
        log(
            f"[main/ERROR]: Mixin apply for mod sync_patch failed {mixin_class} from mod sync_patch -> "
            f"org.spongepowered.asm.mixin.injection.throwables.InvalidInjectionException: Critical injection failure: "
            f"@Inject annotation on tick could not find any targets matching '{target_desc}' in studio/example/ServerTick "
            f"(expected '{expected_desc}')."
        )
        log(
            f"org.spongepowered.asm.mixin.injection.throwables.InvalidInjectionException: Critical injection failure: "
            f"@Inject annotation on tick could not find any targets matching '{target_desc}' in studio/example/ServerTick."
        )
        log("\tat org.spongepowered.asm.mixin.injection.struct.InjectionInfo.postInject(InjectionInfo.java:468)")
        log("\tat org.spongepowered.asm.mixin.transformer.MixinTargetContext.applyInjections(MixinTargetContext.java:1384)")
        log(f"\tat {mixin_fqcn}({mixin_file}:{mixin_line})")
        return False, []

    mixins = mixin_cfg.get("mixins")
    ordered_names: list[str] = []
    if isinstance(mixins, list) and mixins:
        ordered = sorted(mixins, key=lambda m: (int(m.get("priority", 1000)), str(m.get("name", ""))))
        for item in ordered:
            name = str(item.get("name", "UnknownMixin"))
            prio = int(item.get("priority", 1000))
            ordered_names.append(name)
            log(f"[main/INFO]: [mixin:order] {name} applied (priority={prio})")
    return True, ordered_names


def _apply_api_refactor_profile(profile: dict) -> bool:
    """Simulate structured T4 multi-file API rename linkage check."""
    api_cfg = profile.get("api_refactor")
    if not isinstance(api_cfg, dict):
        return True
    if api_cfg.get("linkage_failure"):
        symbol = api_cfg.get("api_symbol", "void studio.example.loader.ModBus.registerChannel(java.lang.String)")
        caller_fqcn = api_cfg.get("caller_fqcn", "studio.example.sync.InventorySyncAdapter.bind")
        caller_file = api_cfg.get("caller_file", "InventorySyncAdapter.java")
        caller_line = api_cfg.get("caller_line", 51)
        log(f"[modloading-worker/ERROR]: Failed to bind sync channel for mod sync_patch")
        log(f"java.lang.NoSuchMethodError: '{symbol}'")
        log(f"\tat {caller_fqcn}({caller_file}:{caller_line})")
        log("\tat studio.example.sync.SyncPatchMod.<init>(SyncPatchMod.java:37)")
        return False
    return True


def _apply_root_cause_profile(profile: dict) -> bool:
    """Simulate structured T3 downstream symptom with upstream hook/config root cause."""
    rc_cfg = profile.get("root_cause")
    if not isinstance(rc_cfg, dict):
        return True
    if rc_cfg.get("upstream_warning"):
        log(str(rc_cfg["upstream_warning"]))
    if not rc_cfg.get("trigger_failure", False):
        return True
    category = rc_cfg.get("symptom_category", "lua_runtime_error")
    if category == "lua_runtime_error":
        sym_file = rc_cfg.get("symptom_file", "scripts/core/hook_dispatcher.lua")
        sym_line = rc_cfg.get("symptom_line", 58)
        sym_msg = rc_cfg.get("symptom_message", "attempt to call a nil value (method 'OnWorldSync')")
        frames = rc_cfg.get(
            "stack_frames",
            [
                f"{sym_file}:{sym_line}: in function 'DispatchWorldSync'",
                "scripts/sync_patch/bootstrap_registry.lua:19: in function 'InitHookChain'",
                "[C]: in function 'xpcall'",
            ],
        )
        log("[scripting/ERROR]: LUA ERROR stack traceback:")
        log(f"{sym_file}:{sym_line}: {sym_msg}")
        log("stack traceback:")
        for frame in frames:
            log(f"\t{frame}")
        return False
    return True


def do_boot(manifest: dict, inject: str, state_dir: Path, profile: dict | None = None) -> int:
    profile = profile or {}
    log("[main/INFO]: Loading runtime bootstrap")
    if manifest.get("baseline_label"):
        log(f"[main/INFO]: Runtime profile: {manifest['baseline_label']}")
    log("[main/INFO]: Found mod loader  (pinned versions from versions.lock)")
    log("[main/INFO]: Discovering mods")
    for mod in manifest.get("mods", []):
        log(f"[main/INFO]:   - {mod}")
    log("[main/INFO]: Applying mixin configurations")
    if inject == "mixin":
        log("[main/ERROR]: Mixin apply for mod sync_patch failed sync_patch.mixins.json:ServerTickMixin from mod sync_patch -> org.spongepowered.asm.mixin.injection.throwables.InvalidInjectionException: Critical injection failure: @Inject annotation on tick could not find any targets matching 'Lstudio/example/ServerTick;syncPlayers()V' in studio/example/ServerTick. [INJECT_PREPARE Applicator Phase -> sync_patch.mixins.json:ServerTickMixin from mod sync_patch -> Prepare Injections -> handler$zzc$syncPlayers(Lorg/spongepowered/asm/mixin/injection/callback/CallbackInfo;)V -> Parse]")
        log("org.spongepowered.asm.mixin.injection.throwables.InvalidInjectionException: Critical injection failure: @Inject annotation on tick could not find any targets matching 'Lstudio/example/ServerTick;syncPlayers()V' in studio/example/ServerTick.")
        log("\tat org.spongepowered.asm.mixin.injection.struct.InjectionInfo.postInject(InjectionInfo.java:468)")
        log("\tat org.spongepowered.asm.mixin.transformer.MixinTargetContext.applyInjections(MixinTargetContext.java:1384)")
        log("\tat studio.example.ServerTick.tick(ServerTick.java:112)")
        return 1
    mixin_ok, ordered_mixins = _apply_mixin_profile(profile)
    if not mixin_ok:
        return 1
    log("[main/INFO]: Mixin configurations applied")
    log("[main/INFO]: Constructing mods")
    if inject == "loader_api":
        log("[modloading-worker/ERROR]: Failed to create mod instance. ModID: sync_patch")
        log("java.lang.NoSuchMethodError: 'void studio.example.loader.ModBus.addListener(java.util.function.Consumer)'")
        log("\tat studio.example.sync.SyncPatchMod.<init>(SyncPatchMod.java:37)")
        log("\tat java.base/jdk.internal.reflect.DirectConstructorHandleAccessor.newInstance(DirectConstructorHandleAccessor.java:62)")
        return 1
    if not _apply_api_refactor_profile(profile):
        return 1
    log("[main/INFO]: Registering event listeners")
    tick_cfg = profile.get("tick_phase") if isinstance(profile.get("tick_phase"), dict) else {}
    if tick_cfg:
        phase = tick_cfg.get("tick_phase", "POST")
        prio = tick_cfg.get("listener_priority", "NORMAL")
        log(f"[main/INFO]: Registered TickSyncListener phase={phase} priority={prio}")
    log("[main/INFO]: Loading script hooks")
    if inject == "lua":
        log("[scripting/ERROR]: LUA ERROR stack traceback:")
        log("scripts/sync_patch/hooks.lua:27: attempt to call a nil value (method 'OnSave')")
        log("stack traceback:")
        log("\tscripts/sync_patch/hooks.lua:27: in function 'OnSave'")
        log("\tscripts/core/hook_chain.lua:14: in function 'RunHookChain'")
        log("\t[C]: in function 'xpcall'")
        return 1
    if not _apply_root_cause_profile(profile):
        return 1
    if tick_cfg and tick_cfg.get("lua_hook_binding"):
        log(f"[main/INFO]: Bound Lua sync hook at lifecycle={tick_cfg['lua_hook_binding']}")
    log("[main/INFO]: Starting dedicated server")
    log("[Server thread/INFO]: Preparing world with fixed seed")
    if inject == "hang":
        # Never reports ready; the harness must time out and terminate the process group.
        while True:
            time.sleep(0.2)
            log("[Server thread/INFO]: Still preparing spawn area")
    do_scenario(inject, state_dir, profile=profile, ordered_mixins=ordered_mixins, manifest=manifest)
    log('[Server thread/INFO]: Done (1.000s)! For help, type "help"')
    # Wait for the controlled stop sequence from the harness.
    for line in sys.stdin:
        if line.strip() == "stop":
            log("[Server thread/INFO]: Stopping server")
            log("[Server thread/INFO]: Saving worlds")
            return 0
    return 0


def do_scenario(
    inject: str,
    state_dir: Path,
    *,
    profile: dict | None = None,
    ordered_mixins: list[str] | None = None,
    manifest: dict | None = None,
) -> None:
    """Simulate scripted ticks and write server/client snapshots."""
    profile = profile or {}
    manifest = manifest or {}
    state_dir.mkdir(parents=True, exist_ok=True)
    desync = inject == "desync"
    desync_tick = 240
    if inject == "nondeterministic":
        counter = state_dir / ".attempt"
        n = int(counter.read_text()) if counter.exists() else 0
        counter.write_text(str(n + 1))
        desync = n % 2 == 1

    tick_cfg = profile.get("tick_phase") if isinstance(profile.get("tick_phase"), dict) else {}
    if tick_cfg:
        phase = tick_cfg.get("tick_phase", "POST")
        prio = tick_cfg.get("listener_priority", "NORMAL")
        lua_binding = tick_cfg.get("lua_hook_binding", "SERVER_STARTED")
        if phase != "POST" or prio != "NORMAL":
            desync = True
            desync_tick = int(tick_cfg.get("divergence_tick", 180))
        elif lua_binding != "SERVER_STARTED":
            desync = True
            desync_tick = int(tick_cfg.get("lua_divergence_tick", 120))

    api_cfg = profile.get("api_refactor") if isinstance(profile.get("api_refactor"), dict) else {}
    if api_cfg.get("silent_desync"):
        desync = True
        desync_tick = int(api_cfg.get("divergence_tick", 200))

    if profile.get("desync"):
        desync = True
        desync_tick = int(profile.get("divergence_tick", desync_tick))

    server_hist, client_hist = [], []
    coins_server = 0
    coins_client = 0
    log("[Server thread/INFO]: Scripted client connected")

    # Emit tick-phase ordering logs when tick_phase profile is active.
    if tick_cfg:
        phase = tick_cfg.get("tick_phase", "POST")
        if phase == "POST":
            log("[Server thread/INFO]: [tick:phase] Server tick mutation committed")
            log("[Server thread/INFO]: [tick:phase] Client sync snapshot dispatched")
        else:
            log("[Server thread/INFO]: [tick:phase] Client sync snapshot dispatched")
            log("[Server thread/INFO]: [tick:phase] Server tick mutation committed")

    for extra_line in profile.get("extra_logs", []):
        log(str(extra_line))

    for tick in range(1, TICKS + 1):
        if tick % 20 == 0:
            coins_server += 1
            # The client learns about the change one sync packet later, except
            # when the injected fault drops the update at desync_tick.
            if not (desync and tick >= desync_tick):
                coins_client = coins_server
        server_hist.append({"tick": tick, "coins": coins_server})
        client_hist.append({"tick": tick, "coins": coins_client})
        if tick == 120:
            log("[Server thread/INFO]: Scripted event: save and reload at tick 120")
        if desync and tick == desync_tick:
            log(f"[Server thread/WARN]: sync check at tick {desync_tick}: client value differs from server value")

    # Apply mixin-ordering bonus calculation if two-mixin ordering is configured.
    mixin_cfg = profile.get("mixin_migration") if isinstance(profile.get("mixin_migration"), dict) else {}
    if ordered_mixins and mixin_cfg.get("expected_order"):
        expected_order = list(mixin_cfg["expected_order"])
        if ordered_mixins == expected_order:
            coins_server += int(mixin_cfg.get("bonus_coins", 5))
            coins_client = coins_server if not desync else coins_client

    server: dict = {
        "side": "dedicated_server",
        "players": {"scripted_client": {"inventory": {"coins": coins_server}, "flags": {"saved": True}}},
        "world": {"reloads": 1},
        "ticks": server_hist,
    }
    client: dict = {
        "side": "client",
        "players": {"scripted_client": {"inventory": {"coins": coins_client}, "flags": {"saved": True}}},
        "world": {"reloads": 1},
        "ticks": client_hist,
    }
    if manifest.get("baseline_label"):
        server["baseline_label"] = manifest["baseline_label"]
        client["baseline_label"] = manifest["baseline_label"]
    if ordered_mixins:
        server["mixin_order"] = {"applied": ordered_mixins}
        client["mixin_order"] = {"applied": ordered_mixins}
    if isinstance(profile.get("server_state_extra"), dict):
        server.update(profile["server_state_extra"])
    if isinstance(profile.get("client_state_extra"), dict):
        client.update(profile["client_state_extra"])

    (state_dir / "server_state.json").write_text(json.dumps(server, indent=2) + "\n", encoding="utf-8")
    (state_dir / "client_state.json").write_text(json.dumps(client, indent=2) + "\n", encoding="utf-8")
    log("[Server thread/INFO]: Scripted scenario finished at tick 300")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("step", choices=("build", "static_check", "boot"))
    parser.add_argument("--manifest", default=os.environ.get("MOCK_MANIFEST", str(HERE / "patch_manifest.json")))
    parser.add_argument("--inject", choices=FAULTS, default=os.environ.get("MOCK_INJECT", "none"))
    parser.add_argument("--state-dir", default=str(HERE / "state"))
    parser.add_argument("--scenario", default=os.environ.get("MOCK_SCENARIO"))
    args = parser.parse_args(argv)
    manifest = load_manifest(Path(args.manifest))
    profile = resolve_profile(manifest, args.scenario)
    inject = args.inject
    if inject == "none":
        inject = profile.get("inject", manifest.get("inject", "none"))
    if args.step == "build":
        return do_build(manifest, inject, profile=profile)
    if args.step == "static_check":
        return do_static_check(manifest, inject)
    return do_boot(manifest, inject, Path(args.state_dir), profile=profile)


if __name__ == "__main__":
    raise SystemExit(main())
