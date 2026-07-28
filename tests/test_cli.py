from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from pytest_perfguard.cli import run
from pytest_perfguard.compare import Thresholds, compare_runs

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


def test_cli_records_history_then_reports_actionable_regression(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    current_path = tmp_path / "current.json"
    baseline_path = tmp_path / "results.json"
    junit_path = tmp_path / "junit.xml"
    current = _current(cpu_time_ns=10_000_000)
    current_path.write_text(json.dumps(current), encoding="utf-8")

    for index in range(3):
        arguments = [
            "compare",
            "--current",
            str(current_path),
            "--output",
            str(baseline_path),
            "--junit",
            str(junit_path),
            "--mode",
            "record",
        ]
        if index:
            arguments.extend(("--baseline", str(baseline_path)))
        assert run(arguments) == 0

    current["tests"][0]["metrics"]["cpu_time_ns"] = 20_000_001
    current["job_metrics"]["cpu_time_ns"] = 20_000_001
    current["job_metrics"]["session_cpu_time_ns"] = 22_000_001
    current["context"]["python_version"] = "3.14.0"
    current_path.write_text(json.dumps(current), encoding="utf-8")

    exit_code = run(
        [
            "compare",
            "--current",
            str(current_path),
            "--baseline",
            str(baseline_path),
            "--output",
            str(tmp_path / "comparison.json"),
            "--junit",
            str(junit_path),
        ],
    )

    assert exit_code == 1
    output = capsys.readouterr().out
    assert "tests/test_example.py::test_example" in output
    assert "cpu_time_ns" in output
    junit = junit_path.read_text(encoding="utf-8")
    assert 'failures="2"' in junit
    assert "<failure " in junit


def test_cli_can_explicitly_accept_a_new_baseline(tmp_path: Path) -> None:
    current_path = tmp_path / "current.json"
    results_path = tmp_path / "results.json"
    junit_path = tmp_path / "junit.xml"
    current_path.write_text(json.dumps(_current(cpu_time_ns=30_000_000)), encoding="utf-8")

    exit_code = run(
        [
            "compare",
            "--current",
            str(current_path),
            "--output",
            str(results_path),
            "--junit",
            str(junit_path),
            "--mode",
            "record",
            "--accept-baseline",
        ],
    )

    assert exit_code == 0
    results = json.loads(results_path.read_text(encoding="utf-8"))
    assert results["baseline_accepted"] is True
    bucket = next(iter(results["jobs"]["test"]["buckets"].values()))
    test_series = bucket["tests"]["tests/test_example.py::test_example"]
    assert test_series["anchor"]["metrics"]["cpu_time_ns"] == 30_000_000


def test_cli_reports_persistent_drift_without_failing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    baseline = None
    for _ in range(3):
        baseline = compare_runs(
            [_current(cpu_time_ns=100_000_000)],
            baseline,
            mode="record",
            thresholds=Thresholds(),
            min_samples=3,
            history_size=20,
        )
    for _ in range(20):
        baseline = compare_runs(
            [_current(cpu_time_ns=120_000_000)],
            baseline,
            mode="record",
            thresholds=Thresholds(),
            min_samples=3,
            history_size=20,
        )

    current_path = tmp_path / "current.json"
    baseline_path = tmp_path / "baseline.json"
    junit_path = tmp_path / "junit.xml"
    current_path.write_text(json.dumps(_current(cpu_time_ns=120_000_000)), encoding="utf-8")
    baseline_path.write_text(json.dumps(baseline), encoding="utf-8")

    exit_code = run(
        [
            "compare",
            "--current",
            str(current_path),
            "--baseline",
            str(baseline_path),
            "--output",
            str(tmp_path / "comparison.json"),
            "--junit",
            str(junit_path),
        ],
    )

    assert exit_code == 0
    assert "1 persistent drift(s)" in capsys.readouterr().out
    junit = junit_path.read_text(encoding="utf-8")
    assert 'failures="0"' in junit
    assert 'skipped="1"' in junit
    assert "cpu_time_ns" in junit
    assert "<skipped " in junit


def _current(*, cpu_time_ns: int) -> dict[str, Any]:
    return {
        "schema_version": 2,
        "kind": "current",
        "generated_at": "2026-07-28T00:00:00+00:00",
        "job_key": "test",
        "environment": {
            "architecture": "x86_64",
            "counter_backend": "process_time",
            "cpu_instructions_scope": "unavailable",
            "cpu_model": "stable-cpu",
            "cpu_time_scope": "pytest_call_process",
            "memory_backend": "proc_rss",
            "memory_scope": "process_rss_boundaries",
            "xdist_workers": "0",
        },
        "context": {
            "commit_sha": "abc",
            "lock_hash": "lock",
            "python_version": "3.13.0",
        },
        "job_outcome": "passed",
        "job_metrics": {
            "cpu_instructions": None,
            "cpu_time_ns": cpu_time_ns,
            "process_count": 1,
            "process_peak_rss_bytes": 60_000_000,
            "process_rss_end_bytes": 50_000_000,
            "process_rss_start_bytes": 50_000_000,
            "rss_positive_delta_bytes": 0,
            "session_cpu_time_ns": cpu_time_ns + 2_000_000,
            "test_set_fingerprint": "set-a",
            "tests_measured": 1,
        },
        "tests": [
            {
                "nodeid": "tests/test_example.py::test_example",
                "outcome": "passed",
                "source_fingerprint": "source-a",
                "metrics": {
                    "cpu_instructions": None,
                    "cpu_time_ns": cpu_time_ns,
                    "rss_delta_bytes": 0,
                    "rss_end_bytes": 50_000_000,
                    "rss_boundary_peak_bytes": 60_000_000,
                    "rss_start_bytes": 50_000_000,
                },
            },
        ],
    }
