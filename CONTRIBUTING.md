# Contributing

Thanks for taking an interest in `runtime-verify-harness`.

## Development setup

The harness uses only the Python standard library (3.10+). No install step is needed to work on it:

```bash
git clone https://github.com/syxss13-studio/runtime-verify-harness.git
cd runtime-verify-harness
python3 -m unittest discover -s tests -t tests -v
python3 -m runtime_verify run examples/pipeline.json   # exits 1: the example injects failures on purpose
```

## Ground rules

- **No runtime dependencies.** New features should stay within the standard library.
- **Every behaviour change needs a test.** Process handling (timeouts, shutdown, child cleanup) is easy to break; add a case under `tests/`.
- **Trace format is a contract.** If you add or change a field in `trace.json`, update `schema/trace.schema.json` and the *Trace format* section of the README. Removing or renaming a field requires bumping `schema_version`.
- **Diagnostics are heuristics.** When adding a pattern to `diagnostics.py`, include a real (or realistic, anonymised) log excerpt in the test so the match is reproducible.

## Reporting a bug

Open an issue with the bug template and attach the smallest `pipeline.json` and the `trace.json` / log that show the problem. Strip anything private from logs first.

## Pull requests

1. Fork and branch from `main`.
2. Keep each PR focused on one change.
3. Make sure the test suite passes on Python 3.10–3.12 (CI runs all three).
4. Describe what changed and why in the PR description.

By contributing you agree that your contributions are licensed under the MIT License.
