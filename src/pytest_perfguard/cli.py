"""Command-line entry point for local and GitLab artifact comparison."""

from __future__ import annotations

import argparse
import glob
import os
import sys
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING

from pytest_perfguard.compare import (
    Thresholds,
    compare_runs,
    has_regressions,
    load_current_files,
    load_results,
    write_results,
)
from pytest_perfguard.gitlab import (
    GitLabArtifactError,
    context_from_environment,
    fetch_previous_results,
)
from pytest_perfguard.report import drift_lines, regression_lines, write_error_junit, write_junit

if TYPE_CHECKING:
    from collections.abc import Sequence


def main() -> None:
    raise SystemExit(run())


def run(arguments: Sequence[str] | None = None) -> int:
    parser = _parser()
    options = parser.parse_args(arguments)
    try:
        current_paths = _expand_current_patterns(options.current)
        currents = load_current_files(current_paths)
        if options.command == "gitlab":
            context = context_from_environment()
            baseline = fetch_previous_results(
                context,
                baseline_job=options.baseline_job,
                artifact_path=options.baseline_artifact,
                timeout_seconds=options.timeout,
            )
            mode = context.mode
        else:
            baseline = load_results(options.baseline) if options.baseline else None
            mode = options.mode

        results = compare_runs(
            currents,
            baseline,
            mode=mode,
            thresholds=_thresholds(options),
            min_samples=options.min_samples,
            history_size=options.history_size,
            accept_baseline=options.accept_baseline,
        )
        write_results(options.output, results)
        write_junit(options.junit, results)
    except (GitLabArtifactError, OSError, ValueError) as error:
        with suppress(OSError):
            write_error_junit(options.junit, str(error))
        sys.stderr.write(f"pytest-perfguard: {error}\n")
        return 2

    summary = results["summary"]
    sys.stdout.write(
        "pytest-perfguard: "
        f"{summary['regressions']} regression(s), "
        f"{summary['drifts']} persistent drift(s), "
        f"{summary['compared']} comparison(s), "
        f"{summary['tests_seen']} test(s) and {summary['jobs_seen']} job(s) seen; "
        f"wrote {options.output} and {options.junit}\n",
    )
    for line in regression_lines(results):
        sys.stdout.write(f"  - regression: {line}\n")
    for line in drift_lines(results):
        sys.stdout.write(f"  - persistent drift: {line}\n")
    return 1 if has_regressions(results) else 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pytest-perfguard")
    subparsers = parser.add_subparsers(dest="command", required=True)

    compare_parser = subparsers.add_parser(
        "compare",
        help="Compare local current-run artifacts with an optional baseline.",
    )
    _add_common_options(compare_parser)
    compare_parser.add_argument("--baseline", type=Path)
    compare_parser.add_argument("--mode", choices=("compare", "record"), default="compare")

    gitlab_parser = subparsers.add_parser(
        "gitlab",
        help="Fetch the target-branch baseline from GitLab and compare artifacts.",
    )
    _add_common_options(gitlab_parser)
    gitlab_parser.add_argument("--baseline-job", default="perfguard")
    gitlab_parser.add_argument(
        "--baseline-artifact",
        default=".perfguard/results.json",
    )
    gitlab_parser.add_argument("--timeout", type=float, default=15.0)
    return parser


def _add_common_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--current",
        action="append",
        default=[],
        help="Glob for current-run JSON artifacts; may be repeated.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path(".perfguard/results.json"),
    )
    parser.add_argument(
        "--junit",
        type=Path,
        default=Path(".perfguard/junit.xml"),
    )
    parser.add_argument("--min-samples", type=int, default=3)
    parser.add_argument("--history-size", type=int, default=20)
    parser.add_argument(
        "--accept-baseline",
        action="store_true",
        default=_environment_flag("PERFGUARD_ACCEPT_BASELINE"),
        help="Intentionally replace this environment's fixed baseline (record mode only).",
    )
    parser.add_argument("--cpu-relative", type=float, default=0.15)
    parser.add_argument("--instruction-absolute", type=int, default=1_000_000)
    parser.add_argument("--cpu-time-absolute-ns", type=int, default=5_000_000)
    parser.add_argument("--rss-relative", type=float, default=0.20)
    parser.add_argument("--rss-absolute-bytes", type=int, default=16 * 1024 * 1024)
    parser.add_argument("--mad-multiplier", type=float, default=6.0)


def _thresholds(options: argparse.Namespace) -> Thresholds:
    return Thresholds(
        cpu_relative=options.cpu_relative,
        instruction_absolute=options.instruction_absolute,
        cpu_time_absolute_ns=options.cpu_time_absolute_ns,
        rss_relative=options.rss_relative,
        rss_absolute_bytes=options.rss_absolute_bytes,
        robust_mad_multiplier=options.mad_multiplier,
    )


def _expand_current_patterns(patterns: Sequence[str]) -> list[Path]:
    effective_patterns = list(patterns) or [".perfguard/current/*.json"]
    paths = {Path(match) for pattern in effective_patterns for match in glob.glob(pattern, recursive=True)}
    return sorted(paths)


def _environment_flag(name: str) -> bool:
    return os.environ.get(name, "").lower() in {"1", "on", "true", "yes"}


if __name__ == "__main__":
    main()
