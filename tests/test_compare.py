from __future__ import annotations

from typing import Any

import pytest

from pytest_perfguard.compare import Thresholds, compare_runs, environment_fingerprint

MIB = 1024 * 1024


def _current(
    *,
    cpu_time_ns: int = 10_000_000,
    cpu_instructions: int | None = None,
    job_cpu_time_ns: int | None = None,
    rss_delta_bytes: int = 0,
    job_rss_positive_bytes: int | None = None,
    source_fingerprint: str = "source-a",
    cpu_name: str = "stable-cpu",
    runner_key: str = "runner-a",
    python_version: str = "3.13.0",
    test_count: int = 1,
    test_set_fingerprint: str | None = None,
    job_outcome: str = "passed",
) -> dict[str, Any]:
    tests = [
        {
            "nodeid": f"tests/test_example.py::test_example_{index}",
            "outcome": "passed",
            "source_fingerprint": f"{source_fingerprint}-{index}",
            "metrics": {
                "cpu_instructions": cpu_instructions,
                "cpu_time_ns": cpu_time_ns,
                "rss_boundary_peak_bytes": 50_000_000 + max(0, rss_delta_bytes),
                "rss_delta_bytes": rss_delta_bytes,
                "rss_end_bytes": 50_000_000 + rss_delta_bytes,
                "rss_start_bytes": 50_000_000,
            },
        }
        for index in range(test_count)
    ]
    total_cpu_time_ns = job_cpu_time_ns if job_cpu_time_ns is not None else cpu_time_ns * test_count
    positive_rss = (
        job_rss_positive_bytes if job_rss_positive_bytes is not None else max(0, rss_delta_bytes) * test_count
    )
    return {
        "schema_version": 2,
        "kind": "current",
        "generated_at": "2026-07-28T00:00:00+00:00",
        "job_key": "test",
        "environment": {
            "architecture": "x86_64",
            "counter_backend": "perf_event_open" if cpu_instructions is not None else "process_time",
            "cpu_instructions_scope": "current_thread" if cpu_instructions is not None else "unavailable",
            "cpu_model": cpu_name,
            "cpu_time_scope": "pytest_call_process",
            "memory_backend": "proc_rss",
            "memory_scope": "process_rss_boundaries",
            "runner_key": runner_key,
            "xdist_workers": "0",
        },
        "context": {
            "commit_sha": "abc",
            "lock_hash": "lock",
            "python_version": python_version,
        },
        "job_outcome": job_outcome,
        "job_metrics": {
            "cpu_instructions": cpu_instructions * test_count if cpu_instructions is not None else None,
            "cpu_time_ns": total_cpu_time_ns,
            "process_count": 1,
            "process_peak_rss_bytes": 60_000_000,
            "process_rss_end_bytes": 50_000_000,
            "process_rss_start_bytes": 50_000_000,
            "rss_positive_delta_bytes": positive_rss,
            "session_cpu_time_ns": total_cpu_time_ns + 2_000_000,
            "test_set_fingerprint": test_set_fingerprint or f"set-{test_count}",
            "tests_measured": test_count,
        },
        "tests": tests,
    }


def _parametrized_rss_current(
    rss_deltas_bytes: tuple[int, int],
    *,
    job_rss_positive_bytes: int,
) -> dict[str, Any]:
    current = _current(
        job_rss_positive_bytes=job_rss_positive_bytes,
        test_count=2,
        test_set_fingerprint="parametrized-set",
    )
    current["environment"]["xdist_workers"] = "4"
    for test, parameter, rss_delta_bytes in zip(
        current["tests"],
        ("False", "True"),
        rss_deltas_bytes,
        strict=True,
    ):
        test["nodeid"] = f"tests/test_example.py::test_parametrized[{parameter}]"
        test["source_fingerprint"] = "parametrized-source"
        test["metrics"].update(
            {
                "rss_boundary_peak_bytes": 50_000_000 + max(0, rss_delta_bytes),
                "rss_delta_bytes": rss_delta_bytes,
                "rss_end_bytes": 50_000_000 + rss_delta_bytes,
                "rss_start_bytes": 50_000_000,
            },
        )
    return current


def _baseline(samples: int = 3, *, current: dict[str, Any] | None = None) -> dict[str, Any]:
    baseline = None
    for _ in range(samples):
        baseline = compare_runs(
            [current or _current()],
            baseline,
            mode="record",
            thresholds=Thresholds(),
            min_samples=3,
            history_size=20,
        )
    assert baseline is not None
    return baseline


def test_detects_cpu_time_regression_across_python_upgrade() -> None:
    results = compare_runs(
        [
            _current(
                cpu_time_ns=20_000_001,
                job_cpu_time_ns=20_000_001,
                python_version="3.14.0",
            ),
        ],
        _baseline(),
        mode="compare",
        thresholds=Thresholds(),
        min_samples=3,
        history_size=20,
    )

    assert results["summary"]["test_regressions"] == 1
    assert results["summary"]["job_regressions"] == 1
    comparison = results["comparisons"][0]
    assert comparison["status"] == "regression"
    assert comparison["violations"][0]["metric"] == "cpu_time_ns"


def test_per_test_cpu_time_requires_job_corroboration() -> None:
    results = compare_runs(
        [
            _current(
                cpu_time_ns=100_000_000,
                job_cpu_time_ns=10_000_000,
            ),
        ],
        _baseline(),
        mode="compare",
        thresholds=Thresholds(),
        min_samples=3,
        history_size=20,
    )

    assert results["summary"]["regressions"] == 0
    assert results["comparisons"][0]["status"] == "ok"
    assert results["comparisons"][0]["metrics_compared"] == []


def test_uncorroborated_test_metrics_remain_warming_up_until_minimum_samples() -> None:
    results = compare_runs(
        [_current()],
        _baseline(samples=1),
        mode="compare",
        thresholds=Thresholds(),
        min_samples=3,
        history_size=20,
    )

    assert results["comparisons"][0]["status"] == "warming_up"
    assert results["comparisons"][0]["samples"] == 1


def test_xdist_rss_redistribution_requires_job_corroboration() -> None:
    baseline = None
    for rss_deltas_bytes, job_rss_positive_bytes in (
        ((0, 0), 344 * MIB),
        ((29 * MIB, 16 * MIB), 310 * MIB),
        ((2 * MIB, 32 * MIB), 328 * MIB),
    ):
        baseline = compare_runs(
            [
                _parametrized_rss_current(
                    rss_deltas_bytes,
                    job_rss_positive_bytes=job_rss_positive_bytes,
                ),
            ],
            baseline,
            mode="record",
            thresholds=Thresholds(),
            min_samples=3,
            history_size=20,
        )

    results = compare_runs(
        [_parametrized_rss_current((54 * MIB, 0), job_rss_positive_bytes=212 * MIB)],
        baseline,
        mode="compare",
        thresholds=Thresholds(),
        min_samples=3,
        history_size=20,
    )

    assert results["summary"]["regressions"] == 0
    assert results["job_comparisons"][0]["status"] == "ok"
    assert all(comparison["status"] == "ok" for comparison in results["comparisons"])
    assert all(comparison["metrics_compared"] == [] for comparison in results["comparisons"])


def test_per_test_rss_is_attributed_when_job_positive_rss_regresses() -> None:
    results = compare_runs(
        [_current(rss_delta_bytes=20 * MIB)],
        _baseline(),
        mode="compare",
        thresholds=Thresholds(),
        min_samples=3,
        history_size=20,
    )

    assert results["summary"]["test_regressions"] == 1
    assert results["summary"]["job_regressions"] == 1
    assert [violation["metric"] for violation in results["comparisons"][0]["violations"]] == [
        "rss_delta_bytes",
    ]
    assert [violation["metric"] for violation in results["job_comparisons"][0]["violations"]] == [
        "rss_positive_delta_bytes",
    ]


@pytest.mark.parametrize(
    ("metric_name", "current_value"),
    [
        ("process_rss_end_bytes", 70 * MIB),
        ("process_peak_rss_bytes", 80 * MIB),
    ],
)
def test_job_process_rss_regression_does_not_require_per_test_attribution(
    metric_name: str,
    current_value: int,
) -> None:
    current = _current()
    current["job_metrics"][metric_name] = current_value

    results = compare_runs(
        [current],
        _baseline(),
        mode="compare",
        thresholds=Thresholds(),
        min_samples=3,
        history_size=20,
    )

    assert results["summary"]["test_regressions"] == 0
    assert results["summary"]["job_regressions"] == 1
    assert results["comparisons"][0]["status"] == "ok"
    assert [violation["metric"] for violation in results["job_comparisons"][0]["violations"]] == [metric_name]


def test_cpu_time_remains_guarded_when_instruction_counting_is_available() -> None:
    baseline_current = _current(cpu_instructions=5_000_000)
    current = _current(
        cpu_time_ns=20_000_001,
        cpu_instructions=5_000_000,
        job_cpu_time_ns=20_000_001,
    )
    results = compare_runs(
        [current],
        _baseline(current=baseline_current),
        mode="compare",
        thresholds=Thresholds(),
        min_samples=3,
        history_size=20,
    )

    assert results["comparisons"][0]["status"] == "regression"
    assert [violation["metric"] for violation in results["comparisons"][0]["violations"]] == ["cpu_time_ns"]
    assert results["job_comparisons"][0]["status"] == "regression"


def test_changed_test_source_is_not_compared() -> None:
    results = compare_runs(
        [_current(source_fingerprint="source-b", cpu_time_ns=100_000_000, job_cpu_time_ns=10_000_000)],
        _baseline(),
        mode="compare",
        thresholds=Thresholds(),
        min_samples=3,
        history_size=20,
    )

    assert results["comparisons"][0]["status"] == "source_changed"
    assert results["summary"]["regressions"] == 0


def test_incompatible_cpu_uses_a_separate_bucket() -> None:
    baseline = _baseline()
    current = _current(cpu_name="different-cpu", cpu_time_ns=100_000_000)
    results = compare_runs(
        [current],
        baseline,
        mode="compare",
        thresholds=Thresholds(),
        min_samples=3,
        history_size=20,
    )

    assert results["comparisons"][0]["status"] == "no_compatible_environment"
    assert environment_fingerprint(current["environment"]) not in baseline["jobs"]["test"]["buckets"]


def test_incompatible_runner_uses_a_separate_bucket() -> None:
    baseline = _baseline()
    current = _current(runner_key="runner-b", cpu_time_ns=100_000_000)
    results = compare_runs(
        [current],
        baseline,
        mode="compare",
        thresholds=Thresholds(),
        min_samples=3,
        history_size=20,
    )

    assert results["comparisons"][0]["status"] == "no_compatible_environment"
    assert environment_fingerprint(current["environment"]) not in baseline["jobs"]["test"]["buckets"]


def test_instruction_unavailable_reason_does_not_split_environment_bucket() -> None:
    current = _current()
    fingerprint = environment_fingerprint(current["environment"])
    current["environment"]["cpu_instructions_unavailable_reason"] = "errno=1 EPERM"

    assert environment_fingerprint(current["environment"]) == fingerprint


def test_record_mode_keeps_rolling_history_but_not_a_moving_anchor() -> None:
    baseline = None
    for index in range(25):
        baseline = compare_runs(
            [_current(cpu_time_ns=10_000_000 + index)],
            baseline,
            mode="record",
            thresholds=Thresholds(),
            min_samples=3,
            history_size=20,
        )

    assert baseline is not None
    buckets = baseline["jobs"]["test"]["buckets"]
    test_series = next(iter(buckets.values()))["tests"]["tests/test_example.py::test_example_0"]
    assert test_series["sample_count"] == 20
    assert len(test_series["history"]["cpu_time_ns"]) == 20
    assert test_series["history"]["cpu_time_ns"][0] == 10_000_005
    assert test_series["anchor"]["metrics"]["cpu_time_ns"] == 10_000_001
    assert len(next(iter(buckets.values()))["runs"]) == 20
    assert "context" not in test_series["anchor"]


def test_failed_functional_job_is_never_compared_or_recorded() -> None:
    current = _current(cpu_time_ns=100_000_000, job_outcome="failed")
    current["tests"][0]["outcome"] = "failed"
    baseline = _baseline()
    results = compare_runs(
        [current],
        baseline,
        mode="record",
        thresholds=Thresholds(),
        min_samples=3,
        history_size=20,
    )

    assert results["comparisons"][0]["status"] == "not_passed"
    assert results["job_comparisons"][0]["status"] == "not_passed"
    assert results["summary"]["regressions"] == 0
    bucket = next(iter(results["jobs"]["test"]["buckets"].values()))
    assert next(iter(bucket["job_aggregates"].values()))["sample_count"] == 3
    assert bucket["tests"]["tests/test_example.py::test_example_0"]["sample_count"] == 3


def test_fixed_anchor_reports_gradual_drift_without_a_false_regression() -> None:
    baseline = _baseline()
    current_cpu = 10_000_000.0
    first_drift = None

    for run_number in range(1, 101):
        current_cpu *= 1.01
        baseline = compare_runs(
            [_current(cpu_time_ns=int(current_cpu))],
            baseline,
            mode="record",
            thresholds=Thresholds(),
            min_samples=3,
            history_size=20,
        )
        if baseline["summary"]["drifts"]:
            first_drift = run_number
            break

    assert first_drift == 41
    assert baseline["summary"]["regressions"] == 0
    comparison = baseline["job_comparisons"][0]
    assert comparison["status"] == "drift"
    assert comparison["violations"] == []
    assert comparison["drifts"][0]["baseline_kind"] == "anchor"


def test_anchor_only_excess_is_drift_once_the_rolling_window_is_stable() -> None:
    baseline = _baseline(current=_current(cpu_time_ns=100_000_000))
    stable_current = _current(cpu_time_ns=120_000_000)
    for _ in range(20):
        baseline = compare_runs(
            [stable_current],
            baseline,
            mode="record",
            thresholds=Thresholds(),
            min_samples=3,
            history_size=20,
        )

    results = compare_runs(
        [stable_current],
        baseline,
        mode="compare",
        thresholds=Thresholds(),
        min_samples=3,
        history_size=20,
    )

    comparison = results["job_comparisons"][0]
    assert comparison["status"] == "drift"
    assert comparison["violations"] == []
    assert comparison["drifts"][0]["anchor_limit"] == 115_000_000
    assert comparison["drifts"][0]["rolling_limit"] == 138_000_000
    assert results["summary"]["job_drifts"] == 1
    assert results["summary"]["regressions"] == 0


def test_regression_and_anchor_drift_are_preserved_for_different_metrics() -> None:
    baseline = _baseline(current=_current(cpu_time_ns=100_000_000))
    stable_current = _current(cpu_time_ns=120_000_000)
    for _ in range(20):
        baseline = compare_runs(
            [stable_current],
            baseline,
            mode="record",
            thresholds=Thresholds(),
            min_samples=3,
            history_size=20,
        )

    results = compare_runs(
        [_current(cpu_time_ns=120_000_000, rss_delta_bytes=20 * MIB)],
        baseline,
        mode="compare",
        thresholds=Thresholds(),
        min_samples=3,
        history_size=20,
    )

    comparison = results["comparisons"][0]
    assert comparison["status"] == "regression"
    assert [violation["metric"] for violation in comparison["violations"]] == ["rss_delta_bytes"]
    assert comparison["drifts"] == []
    assert [drift["metric"] for drift in results["job_comparisons"][0]["drifts"]] == [
        "cpu_time_ns",
        "session_cpu_time_ns",
    ]
    assert results["summary"]["test_regressions"] == 1
    assert results["summary"]["job_drifts"] == 1


def test_job_aggregate_detects_many_small_cpu_regressions() -> None:
    baseline_current = _current(cpu_time_ns=1_000_000, test_count=1_000)
    current = _current(cpu_time_ns=3_000_000, test_count=1_000)
    results = compare_runs(
        [current],
        _baseline(current=baseline_current),
        mode="compare",
        thresholds=Thresholds(),
        min_samples=3,
        history_size=20,
    )

    assert results["summary"]["test_regressions"] == 0
    assert results["summary"]["job_regressions"] == 1
    assert results["job_comparisons"][0]["status"] == "regression"
    assert any(violation["metric"] == "cpu_time_ns" for violation in results["job_comparisons"][0]["violations"])


def test_job_aggregate_detects_cumulative_small_rss_growth() -> None:
    baseline_current = _current(test_count=5)
    current = _current(cpu_time_ns=10_000_000, rss_delta_bytes=8 * MIB, test_count=5)
    results = compare_runs(
        [current],
        _baseline(current=baseline_current),
        mode="compare",
        thresholds=Thresholds(),
        min_samples=3,
        history_size=20,
    )

    assert results["summary"]["test_regressions"] == 0
    assert results["summary"]["job_regressions"] == 1
    assert any(
        violation["metric"] == "rss_positive_delta_bytes" for violation in results["job_comparisons"][0]["violations"]
    )


def test_changed_test_set_warms_a_separate_job_aggregate() -> None:
    results = compare_runs(
        [_current(test_count=2)],
        _baseline(),
        mode="compare",
        thresholds=Thresholds(),
        min_samples=3,
        history_size=20,
    )

    assert results["job_comparisons"][0]["status"] == "test_set_changed"


def test_explicit_acceptance_replaces_anchor() -> None:
    baseline = _baseline()
    regressed = _current(cpu_time_ns=30_000_000)
    accepted = compare_runs(
        [regressed],
        baseline,
        mode="record",
        thresholds=Thresholds(),
        min_samples=3,
        history_size=20,
        accept_baseline=True,
    )

    assert accepted["summary"]["regressions"] == 0
    assert accepted["comparisons"][0]["status"] == "baseline_accepted"
    bucket = next(iter(accepted["jobs"]["test"]["buckets"].values()))
    test_series = bucket["tests"]["tests/test_example.py::test_example_0"]
    assert test_series["anchor"]["metrics"]["cpu_time_ns"] == 30_000_000
    assert test_series["sample_count"] == 1
    assert test_series["history"]["cpu_time_ns"] == [30_000_000]

    checked = compare_runs(
        [regressed],
        accepted,
        mode="compare",
        thresholds=Thresholds(),
        min_samples=3,
        history_size=20,
    )
    assert checked["summary"]["regressions"] == 0
    assert checked["comparisons"][0]["status"] == "ok"


def test_explicit_acceptance_keeps_all_shards_in_one_bucket() -> None:
    first_shard = _current(test_set_fingerprint="shard-a")
    first_shard["tests"][0]["nodeid"] = "tests/test_shards.py::test_a"
    second_shard = _current(test_set_fingerprint="shard-b")
    second_shard["tests"][0]["nodeid"] = "tests/test_shards.py::test_b"

    accepted = compare_runs(
        [first_shard, second_shard],
        _baseline(),
        mode="record",
        thresholds=Thresholds(),
        min_samples=3,
        history_size=20,
        accept_baseline=True,
    )

    bucket = next(iter(accepted["jobs"]["test"]["buckets"].values()))
    assert set(bucket["tests"]) == {
        "tests/test_shards.py::test_a",
        "tests/test_shards.py::test_b",
    }
    assert set(bucket["job_aggregates"]) == {"shard-a", "shard-b"}


def test_explicit_acceptance_is_rejected_in_compare_mode() -> None:
    with pytest.raises(ValueError, match="only valid while recording"):
        compare_runs(
            [_current()],
            _baseline(),
            mode="compare",
            thresholds=Thresholds(),
            min_samples=3,
            history_size=20,
            accept_baseline=True,
        )
