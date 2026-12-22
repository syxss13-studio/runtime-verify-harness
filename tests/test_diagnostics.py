import unittest

from helpers import EXAMPLES  # noqa: F401  (puts the repo root on sys.path)

from runtime_verify.diagnostics import classify_lines, summarize

MIXIN_LOG = '''[main/INFO]: Applying mixin configurations
[main/ERROR]: Mixin apply for mod sync_patch failed sync_patch.mixins.json:ServerTickMixin
org.spongepowered.asm.mixin.injection.throwables.InvalidInjectionException: Critical injection failure: @Inject could not find any targets
\tat org.spongepowered.asm.mixin.injection.struct.InjectionInfo.postInject(InjectionInfo.java:468)
\tat org.spongepowered.asm.mixin.transformer.MixinTargetContext.applyInjections(MixinTargetContext.java:1384)
\tat studio.example.ServerTick.tick(ServerTick.java:112)
\tat studio.example.ServerTick.run(ServerTick.java:80)
[main/INFO]: afterwards'''

LOADER_LOG = '''[modloading-worker/ERROR]: Failed to create mod instance. ModID: sync_patch
java.lang.NoSuchMethodError: 'void studio.example.loader.ModBus.addListener(java.util.function.Consumer)'
\tat studio.example.sync.SyncPatchMod.<init>(SyncPatchMod.java:37)
\tat java.base/jdk.internal.reflect.DirectConstructorHandleAccessor.newInstance(DirectConstructorHandleAccessor.java:62)
Caused by: java.lang.NoClassDefFoundError: studio/example/loader/OldApi
\tat studio.example.sync.SyncPatchMod.<init>(SyncPatchMod.java:20)'''

LUA_LOG = "[scripting/INFO]: loading mods\n[scripting/ERROR]: LUA ERROR stack traceback:\nscripts/sync_patch/hooks.lua:27: attempt to call a nil value (method 'OnSave')\nstack traceback:\n\\tscripts/sync_patch/hooks.lua:27: in function 'OnSave'\n\\tscripts/core/hook_chain.lua:14: in function 'RunHookChain'\n\\t[C]: in function 'xpcall'"

LUA_STRING_CHUNK = '''./scripts/main.lua:8: attempt to index a nil value (global 'SaveState')
stack traceback:
\t./scripts/main.lua:8: in main chunk'''

DESYNC_LOG = '''[Server thread/INFO]: tick ok
[Server thread/WARN]: client state desync detected at tick 240 for field inventory.coins
[Server thread/INFO]: continuing'''

BUILD_LOG = '''> Task :compileJava
src/main/java/studio/example/sync/StateSyncHandler.java:48: error: cannot find symbol
1 error
FAILURE: Build failed with an exception.'''

CLEAN_LOG = '''[main/INFO]: Loading
[main/INFO]: Mixin configurations applied
[Server thread/INFO]: Done (1.0s)!'''


class DiagnosticsTests(unittest.TestCase):
    def test_mixin_injection_error(self):
        diags = classify_lines(MIXIN_LOG.splitlines(), "boot")
        self.assertEqual([d.category for d in diags], ["mixin_injection_error"])
        d = diags[0]
        self.assertEqual(d.line_number, 2)
        self.assertEqual((d.file, d.line), ("ServerTick.java", 112), "hint should skip mixin framework frames")
        self.assertEqual(len(d.stack), 4)
        self.assertEqual(d.source, "boot")
        self.assertIn("[main/INFO]: afterwards", d.context)

    def test_loader_api_mismatch_with_caused_by(self):
        diags = classify_lines(LOADER_LOG.splitlines())
        cats = [d.category for d in diags]
        self.assertIn("loader_api_mismatch", cats)
        mismatch = next(d for d in diags if d.category == "loader_api_mismatch")
        self.assertEqual(mismatch.exception, "java.lang.NoSuchMethodError")
        self.assertEqual((mismatch.file, mismatch.line), ("SyncPatchMod.java", 37))
        self.assertEqual(mismatch.caused_by, ["java.lang.NoClassDefFoundError: studio/example/loader/OldApi"])

    def test_loader_error_reported_separately(self):
        diags = classify_lines(LOADER_LOG.splitlines())
        self.assertEqual(diags[0].category, "loader_error")

    def test_lua_runtime_error(self):
        diags = classify_lines(LUA_LOG.splitlines())
        self.assertEqual([d.category for d in diags], ["lua_runtime_error"])
        self.assertEqual((diags[0].file, diags[0].line), ("scripts/sync_patch/hooks.lua", 27))
        self.assertTrue(any("hook_chain.lua:14" in s for s in diags[0].stack))

    def test_lua_error_without_lua_error_header(self):
        diags = classify_lines(LUA_STRING_CHUNK.splitlines())
        self.assertEqual([d.category for d in diags], ["lua_runtime_error"])
        self.assertEqual((diags[0].file, diags[0].line), ("./scripts/main.lua", 8))

    def test_state_desync_marker_with_tick(self):
        diags = classify_lines(DESYNC_LOG.splitlines())
        self.assertEqual([d.category for d in diags], ["state_desync"])
        self.assertEqual(diags[0].tick, 240)
        self.assertEqual(diags[0].line_number, 2)

    def test_build_error_location(self):
        diags = classify_lines(BUILD_LOG.splitlines(), "build")
        cats = [d.category for d in diags]
        self.assertTrue(cats and all(c == "build_error" for c in cats))
        located = [d for d in diags if d.file]
        self.assertEqual((located[0].file, located[0].line), ("src/main/java/studio/example/sync/StateSyncHandler.java", 48))

    def test_clean_log_has_no_diagnostics(self):
        self.assertEqual(classify_lines(CLEAN_LOG.splitlines()), [])

    def test_summary_counts(self):
        diags = classify_lines((MIXIN_LOG + "\n" + DESYNC_LOG).splitlines())
        self.assertEqual(summarize(diags), {"mixin_injection_error": 1, "state_desync": 1})

    def test_classification_is_deterministic(self):
        lines = (MIXIN_LOG + "\n" + LOADER_LOG + "\n" + LUA_LOG).splitlines()
        a = [d.to_dict() for d in classify_lines(lines)]
        b = [d.to_dict() for d in classify_lines(lines)]
        self.assertEqual(a, b)


if __name__ == "__main__":
    unittest.main()
