import unittest

from helpers import EXAMPLES  # noqa: F401  (puts the repo root on sys.path)

from runtime_verify.diagnostics import DEFAULT_FATAL_PATTERNS, classify_lines, summarize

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
        self.assertEqual((d.file, d.line), ("sync_patch.mixins.json:ServerTickMixin", None))
        self.assertEqual(len(d.stack), 4)
        self.assertEqual(d.source, "boot")
        self.assertIn("[main/INFO]: afterwards", d.context)

    def test_mixin_injection_error_falls_back_to_java_frame_without_config_token(self):
        log = """[main/ERROR]: org.spongepowered.asm.mixin.injection.throwables.InvalidInjectionException: Critical injection failure: @Inject could not find any targets
\tat org.spongepowered.asm.mixin.injection.struct.InjectionInfo.postInject(InjectionInfo.java:468)
\tat studio.example.ServerTick.tick(ServerTick.java:112)
\tat studio.example.ServerTick.run(ServerTick.java:80)"""
        diags = classify_lines(log.splitlines(), "boot")
        self.assertEqual([d.category for d in diags], ["mixin_injection_error"])
        d = diags[0]
        self.assertEqual((d.file, d.line), ("ServerTick.java", 112))
        self.assertEqual(len(d.stack), 3)

    def test_mixin_injection_error_extracts_from_continuation_and_strips_punctuation(self):
        log = """[main/ERROR]: org.spongepowered.asm.mixin.transformer.MixinTransformerError: An unexpected critical error was encountered
Caused by: org.spongepowered.asm.mixin.injection.throwables.InvalidInjectionException: Critical injection failure [sync_patch.mixins.json:ServerTickMixin]:
\tat org.spongepowered.asm.mixin.injection.struct.InjectionInfo.postInject(InjectionInfo.java:468)
\tat studio.example.ServerTick.tick(ServerTick.java:112)"""
        diags = classify_lines(log.splitlines(), "boot")
        self.assertEqual([d.category for d in diags], ["mixin_injection_error"])
        d = diags[0]
        self.assertEqual((d.file, d.line), ("sync_patch.mixins.json:ServerTickMixin", None))
        self.assertEqual(len(d.caused_by), 1)
        self.assertEqual(len(d.stack), 3)

        quoted_log = """[main/ERROR]: Mixin apply failed for ('config/sync_patch.mixins.json:ServerTickMixin'.)
\tat studio.example.ServerTick.tick(ServerTick.java:112)"""
        quoted_diags = classify_lines(quoted_log.splitlines(), "boot")
        self.assertEqual(
            (quoted_diags[0].file, quoted_diags[0].line),
            ("config/sync_patch.mixins.json:ServerTickMixin", None),
        )

    def test_static_check_mixin_config_error(self):
        mock_runtime_line = "FAILURE: mixin configuration is malformed"
        diags = classify_lines([mock_runtime_line], "build")
        self.assertEqual([d.category for d in diags], ["mixin_config_error"])
        self.assertEqual((diags[0].file, diags[0].line), (None, None))
        self.assertEqual(diags[0].stack, [])

        with_path = [
            "FAILURE: Build failed with an exception: Malformed mixin config 'src/main/resources/sync_patch.mixins.json'",
            "\tat studio.example.StaticCheck.verify(StaticCheck.java:19)",
        ]
        diags2 = classify_lines(with_path, "build")
        self.assertEqual([d.category for d in diags2], ["mixin_config_error"])
        self.assertEqual((diags2[0].file, diags2[0].line), ("src/main/resources/sync_patch.mixins.json", None))
        self.assertEqual(diags2[0].stack, [], "static_check branch should not collect Java stack frames")

    def test_static_check_unresolved_mapping_target(self):
        lines = [
            "[main/ERROR]: Unresolved mapping target 'Lstudio/example/ServerTick;syncPlayers()V' in sync_patch.mixins.json:ServerTickMixin",
            "[main/ERROR]: Could not resolve mapping target studio/example/ServerTick#tick()V",
        ]
        diags = classify_lines(lines, "build")
        self.assertEqual([d.category for d in diags], ["unresolved_mapping_target", "unresolved_mapping_target"])
        self.assertEqual((diags[0].file, diags[0].line), ("Lstudio/example/ServerTick;syncPlayers()V", None))
        self.assertEqual((diags[1].file, diags[1].line), ("studio/example/ServerTick#tick()V", None))
        self.assertEqual(diags[0].stack, [])

    def test_static_check_missing_registration(self):
        lines = [
            "[main/ERROR]: Missing mod metadata file META-INF/mods.toml",
            "[main/ERROR]: Missing required resource assets/sync_patch/lang/en_us.json",
            "[main/ERROR]: Missing required registration 'sync_patch:coin_item'",
        ]
        diags = classify_lines(lines, "build")
        self.assertEqual([d.category for d in diags], ["missing_registration"] * 3)
        self.assertEqual((diags[0].file, diags[0].line), ("META-INF/mods.toml", None))
        self.assertEqual((diags[1].file, diags[1].line), ("assets/sync_patch/lang/en_us.json", None))
        self.assertEqual((diags[2].file, diags[2].line), ("sync_patch:coin_item", None))
        self.assertTrue(all(d.stack == [] for d in diags))

    def test_default_fatal_patterns_excludes_static_check_rules(self):
        static_lines = [
            "FAILURE: mixin configuration is malformed",
            "Unresolved mapping target Lstudio/example/ServerTick;syncPlayers()V",
            "Missing mod metadata file META-INF/mods.toml",
        ]
        for line in static_lines:
            self.assertFalse(
                any(pat.search(line) for pat in DEFAULT_FATAL_PATTERNS),
                f"DEFAULT_FATAL_PATTERNS should not match static_check line: {line!r}",
            )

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

    def test_summary_counts_include_static_check_categories_in_deterministic_order(self):
        static_log = "\n".join(
            [
                "FAILURE: Build failed with an exception.",
                "Missing required registration sync_patch:coin_item",
                "Unresolved mapping target studio/example/ServerTick#tick()V",
                "FAILURE: mixin configuration is malformed",
                "Missing mod metadata file META-INF/mods.toml",
            ]
        )
        diags = classify_lines(static_log.splitlines(), "build")
        summary = summarize(diags)
        self.assertEqual(
            list(summary.items()),
            [
                ("mixin_config_error", 1),
                ("unresolved_mapping_target", 1),
                ("missing_registration", 2),
                ("build_error", 1),
            ],
        )

    def test_classification_is_deterministic(self):
        lines = (MIXIN_LOG + "\n" + LOADER_LOG + "\n" + LUA_LOG).splitlines()
        a = [d.to_dict() for d in classify_lines(lines)]
        b = [d.to_dict() for d in classify_lines(lines)]
        self.assertEqual(a, b)


if __name__ == "__main__":
    unittest.main()
