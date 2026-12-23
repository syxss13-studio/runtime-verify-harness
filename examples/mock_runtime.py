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


def do_build(manifest: dict, inject: str) -> int:
    log("> Task :compileJava")
    sources = manifest.get("sources", [])
    for src in sources:
        log(f"  compiling {src}")
    if inject == "build":
        log("src/main/java/studio/example/sync/StateSyncHandler.java:48: error: cannot find symbol")
        log("        NetworkHooks.registerSyncedField(channel, FIELD_COINS);")
        log("                     ^")
        log("  symbol:   method registerSyncedField(Channel,String)")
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


def do_boot(manifest: dict, inject: str, state_dir: Path) -> int:
    log("[main/INFO]: Loading runtime bootstrap")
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
    log("[main/INFO]: Mixin configurations applied")
    log("[main/INFO]: Constructing mods")
    if inject == "loader_api":
        log("[modloading-worker/ERROR]: Failed to create mod instance. ModID: sync_patch")
        log("java.lang.NoSuchMethodError: 'void studio.example.loader.ModBus.addListener(java.util.function.Consumer)'")
        log("\tat studio.example.sync.SyncPatchMod.<init>(SyncPatchMod.java:37)")
        log("\tat java.base/jdk.internal.reflect.DirectConstructorHandleAccessor.newInstance(DirectConstructorHandleAccessor.java:62)")
        return 1
    log("[main/INFO]: Registering event listeners")
    log("[main/INFO]: Loading script hooks")
    if inject == "lua":
        log("[scripting/ERROR]: LUA ERROR stack traceback:")
        log("scripts/sync_patch/hooks.lua:27: attempt to call a nil value (method 'OnSave')")
        log("stack traceback:")
        log("\tscripts/sync_patch/hooks.lua:27: in function 'OnSave'")
        log("\tscripts/core/hook_chain.lua:14: in function 'RunHookChain'")
        log("\t[C]: in function 'xpcall'")
        return 1
    log("[main/INFO]: Starting dedicated server")
    log("[Server thread/INFO]: Preparing world with fixed seed")
    if inject == "hang":
        # Never reports ready; the harness must time out and terminate the process group.
        while True:
            time.sleep(0.2)
            log("[Server thread/INFO]: Still preparing spawn area")
    do_scenario(inject, state_dir)
    log('[Server thread/INFO]: Done (1.000s)! For help, type "help"')
    # Wait for the controlled stop sequence from the harness.
    for line in sys.stdin:
        if line.strip() == "stop":
            log("[Server thread/INFO]: Stopping server")
            log("[Server thread/INFO]: Saving worlds")
            return 0
    return 0


def do_scenario(inject: str, state_dir: Path) -> None:
    """Simulate scripted ticks and write server/client snapshots."""
    state_dir.mkdir(parents=True, exist_ok=True)
    desync = inject == "desync"
    if inject == "nondeterministic":
        counter = state_dir / ".attempt"
        n = int(counter.read_text()) if counter.exists() else 0
        counter.write_text(str(n + 1))
        desync = n % 2 == 1

    server_hist, client_hist = [], []
    coins_server = 0
    coins_client = 0
    log("[Server thread/INFO]: Scripted client connected")
    for tick in range(1, TICKS + 1):
        if tick % 20 == 0:
            coins_server += 1
            # The client learns about the change one sync packet later, except
            # when the injected fault drops the update at tick 240.
            if not (desync and tick >= 240):
                coins_client = coins_server
        server_hist.append({"tick": tick, "coins": coins_server})
        client_hist.append({"tick": tick, "coins": coins_client})
        if tick == 120:
            log("[Server thread/INFO]: Scripted event: save and reload at tick 120")
        if desync and tick == 240:
            log("[Server thread/WARN]: sync check at tick 240: client value differs from server value")
    server = {
        "side": "dedicated_server",
        "players": {"scripted_client": {"inventory": {"coins": coins_server}, "flags": {"saved": True}}},
        "world": {"reloads": 1},
        "ticks": server_hist,
    }
    client = {
        "side": "client",
        "players": {"scripted_client": {"inventory": {"coins": coins_client}, "flags": {"saved": True}}},
        "world": {"reloads": 1},
        "ticks": client_hist,
    }
    (state_dir / "server_state.json").write_text(json.dumps(server, indent=2) + "\n", encoding="utf-8")
    (state_dir / "client_state.json").write_text(json.dumps(client, indent=2) + "\n", encoding="utf-8")
    log("[Server thread/INFO]: Scripted scenario finished at tick 300")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("step", choices=("build", "static_check", "boot"))
    parser.add_argument("--manifest", default=str(HERE / "patch_manifest.json"))
    parser.add_argument("--inject", choices=FAULTS, default=os.environ.get("MOCK_INJECT", "none"))
    parser.add_argument("--state-dir", default=str(HERE / "state"))
    args = parser.parse_args(argv)
    manifest = load_manifest(Path(args.manifest))
    inject = args.inject
    if inject == "none":
        inject = manifest.get("inject", "none")
    if args.step == "build":
        return do_build(manifest, inject)
    if args.step == "static_check":
        return do_static_check(manifest, inject)
    return do_boot(manifest, inject, Path(args.state_dir))


if __name__ == "__main__":
    raise SystemExit(main())
