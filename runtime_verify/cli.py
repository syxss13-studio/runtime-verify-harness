"""Command-line interface for runtime-verify."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from . import __version__
from .config import ConfigError, load_pipeline
from .runner import run_pipeline, write_json
from .scoring import ScoringError, format_scorecard, score_manifest
from .trace import TraceError, diff_runs, format_diff, load_trace_file

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="runtime-verify",
        description="Deterministic staged verification (build gate, static check, headless boot, invariant checks) "
        "for JVM/Lua game-runtime patches, with structured regression traces.",
    )
    parser.add_argument("--version", action="version", version=f"runtime-verify {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="run a verification pipeline")
    run.add_argument("config", help="pipeline config (.json, or .toml on Python 3.11+)")
    run.add_argument("-o", "--output-dir", help="where traces and logs are written (default: config output_dir)")
    run.add_argument("-s", "--scenario", action="append", help="run only this scenario (repeatable)")
    run.add_argument("--patch", help="patch identifier recorded in the trace")
    run.add_argument("--commit", help="commit identifier recorded in the trace (default: git HEAD of workdir)")
    run.add_argument("--json", action="store_true", help="print the run record as JSON instead of a summary")
    run.add_argument("-q", "--quiet", action="store_true", help="suppress progress output")

    diff = sub.add_parser("diff", help="compare a baseline trace/run with a candidate and report regressions")
    diff.add_argument("baseline", help="baseline trace.json or run.json")
    diff.add_argument("candidate", help="candidate trace.json or run.json")
    diff.add_argument("-o", "--output", help="write the diff record to this JSON file")
    diff.add_argument("--json", action="store_true", help="print the diff record as JSON")

    diag = sub.add_parser("diagnose", help="classify failures in a captured log file")
    diag.add_argument("logfile", help="log file to classify ('-' for stdin)")

    score = sub.add_parser("score", help="score multi-sample traces against an evaluation manifest")
    score.add_argument("manifest", help="evaluation manifest (.json)")
    score.add_argument("-o", "--output", help="write the scorecard to this JSON file")
    score.add_argument("--json", action="store_true", help="print the scorecard as JSON")
    score.add_argument(
        "--baseline-kind",
        help="override provenance baseline_kind (e.g. mock_runtime_harness_baseline)",
    )
    return parser


def _print_run_summary(run: dict, out_dir: Path) -> None:
    print()
    for rec in run["scenarios"]:
        stages = "  ".join(f"{name}={s['result']}" for name, s in rec["stages"].items())
        print(f"{rec['scenario']:<28} {rec['verdict'].upper():<6} {stages}")
        for d in rec.get("diagnostics", []):
            loc = ""
            if d.get("file"):
                loc = f" ({d['file']}:{d['line']})" if d.get("line") else f" ({d['file']})"
            print(f"    - {d['category']}{loc}: {d['message'][:140]}")
        fd = rec.get("first_divergence")
        if fd:
            print(f"    first divergence: {json.dumps(fd, sort_keys=True)}")
    s = run["summary"]
    print()
    print(f"verdict: {run['verdict']}  (passed {s['passed']}, failed {s['failed']}, flaky {s['flaky']})")
    print(f"traces written to: {out_dir}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "run":
        try:
            pipeline = load_pipeline(args.config)
        except ConfigError as exc:
            print(f"runtime-verify: config error: {exc}", file=sys.stderr)
            return EXIT_USAGE
        out_dir = Path(args.output_dir).resolve() if args.output_dir else (pipeline.base_dir / pipeline.output_dir).resolve()
        log = None if args.quiet or args.json else (lambda msg: print(msg, file=sys.stderr))
        try:
            run = run_pipeline(
                pipeline,
                output_dir=out_dir,
                only=args.scenario,
                patch_override=args.patch,
                commit_override=args.commit,
                log=log,
            )
        except ValueError as exc:
            print(f"runtime-verify: {exc}", file=sys.stderr)
            return EXIT_USAGE
        if args.json:
            print(json.dumps(run, indent=2, ensure_ascii=False))
        elif not args.quiet:
            _print_run_summary(run, out_dir)
        return EXIT_OK if run["verdict"] == "pass" else EXIT_FAILED

    if args.command == "diff":
        try:
            base = load_trace_file(args.baseline)
            cand = load_trace_file(args.candidate)
        except TraceError as exc:
            print(f"runtime-verify: {exc}", file=sys.stderr)
            return EXIT_USAGE
        diff = diff_runs(base, cand)
        if args.output:
            write_json(Path(args.output), diff)
        if args.json:
            print(json.dumps(diff, indent=2, ensure_ascii=False))
        else:
            print(format_diff(diff))
        return EXIT_FAILED if diff["regressions"] else EXIT_OK

    if args.command == "diagnose":
        from .diagnostics import classify_lines, summarize

        if args.logfile == "-":
            text = sys.stdin.read()
        else:
            try:
                text = Path(args.logfile).read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                print(f"runtime-verify: {exc}", file=sys.stderr)
                return EXIT_USAGE
        diags = classify_lines(text.splitlines(), source=args.logfile)
        print(json.dumps({"diagnostics": [d.to_dict() for d in diags], "summary": summarize(diags)}, indent=2))
        return EXIT_OK

    if args.command == "score":
        try:
            scorecard = score_manifest(args.manifest, baseline_kind_override=args.baseline_kind)
        except (ScoringError, TraceError, OSError) as exc:
            print(f"runtime-verify: score error: {exc}", file=sys.stderr)
            return EXIT_USAGE
        if args.output:
            try:
                write_json(Path(args.output), scorecard)
            except OSError as exc:
                print(f"runtime-verify: score error: {exc}", file=sys.stderr)
                return EXIT_USAGE
        if args.json:
            print(json.dumps(scorecard, indent=2, ensure_ascii=False))
        else:
            print(format_scorecard(scorecard))
        return EXIT_OK

    parser.error("unknown command")  # pragma: no cover
    return EXIT_USAGE  # pragma: no cover
