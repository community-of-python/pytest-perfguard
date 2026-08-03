"""Comparison, fixed-anchor, and rolling-baseline logic."""

from __future__ import annotations

import copy
import hashlib
import json
import statistics
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pathlib import Path

SCHEMA_VERSION = 2
SUPPORTED_RESULT_SCHEMA_VERSIONS = frozenset({1, SCHEMA_VERSION})
History = Mapping[str, Any] | Sequence[Mapping[str, Any]]

_HARD_ENVIRONMENT_FIELDS = (
    "architecture",
    "counter_backend",
    "cpu_model",
    "cpu_time_scope",
    "cpu_instructions_scope",
    "memory_backend",
    "memory_scope",
    "runner_key",
    "xdist_workers",
)
_TEST_HISTORY_METRICS = (
    "cpu_instructions",
    "cpu_time_ns",
    "rss_delta_bytes",
)
_JOB_HISTORY_METRICS = (
    "cpu_instructions",
    "cpu_time_ns",
    "process_peak_rss_bytes",
    "process_rss_end_bytes",
    "rss_positive_delta_bytes",
    "session_cpu_time_ns",
)
_PROCESS_CPU_METRICS = frozenset({"cpu_time_ns", "session_cpu_time_ns"})
_POSITIVE_RSS_METRICS = frozenset({"rss_positive_delta_bytes"})


@dataclass(frozen=True)
class Thresholds:
    cpu_relative: float = 0.15
    instruction_absolute: int = 1_000_000
    cpu_time_absolute_ns: int = 5_000_000
    rss_relative: float = 0.20
    rss_absolute_bytes: int = 16 * 1024 * 1024
    robust_mad_multiplier: float = 6.0


def compare_runs(
    currents: Sequence[Mapping[str, Any]],
    baseline: Mapping[str, Any] | None,
    *,
    mode: str,
    thresholds: Thresholds,
    min_samples: int,
    history_size: int,
    accept_baseline: bool = False,
) -> dict[str, Any]:
    """Compare current artifacts and optionally record them into the baseline."""
    _validate_options(
        mode=mode,
        thresholds=thresholds,
        min_samples=min_samples,
        history_size=history_size,
        accept_baseline=accept_baseline,
    )

    baseline_jobs = baseline.get("jobs", {}) if baseline else {}
    jobs: dict[str, Any] = copy.deepcopy(baseline_jobs) if isinstance(baseline_jobs, dict) else {}
    comparisons: list[dict[str, Any]] = []
    job_comparisons: list[dict[str, Any]] = []
    current_jobs: list[dict[str, Any]] = []
    accepted_buckets: set[tuple[str, str]] = set()

    for current in currents:
        _validate_current(current)
        if accept_baseline and current.get("job_outcome") != "passed":
            raise ValueError("a failed test job cannot be accepted as a baseline")

        job_key = str(current["job_key"])
        environment = dict(current["environment"])
        context = dict(current["context"])
        fingerprint = environment_fingerprint(environment)
        job = jobs.setdefault(job_key, {"buckets": {}})
        buckets = job.setdefault("buckets", {})

        accepted_bucket_key = (job_key, fingerprint)
        if accept_baseline and accepted_bucket_key not in accepted_buckets:
            bucket: dict[str, Any] | None = {
                "environment": environment,
                "job_aggregates": {},
                "tests": {},
            }
            buckets[fingerprint] = bucket
            accepted_buckets.add(accepted_bucket_key)
        else:
            existing_bucket = buckets.get(fingerprint)
            bucket = existing_bucket if isinstance(existing_bucket, dict) else None

        if accept_baseline:
            job_comparison = _accepted_job_comparison(
                job_key=job_key,
                environment_fingerprint_value=fingerprint,
                current=current,
            )
        else:
            job_comparison = _compare_job(
                job_key=job_key,
                environment_fingerprint_value=fingerprint,
                current=current,
                bucket=bucket,
                thresholds=thresholds,
                min_samples=min_samples,
            )
        job_comparisons.append(job_comparison)

        corroborate_test_cpu_time, corroborate_test_rss_delta = _test_metric_corroboration(job_comparison)
        for test in current["tests"]:
            if accept_baseline:
                comparison = _accepted_test_comparison(
                    job_key=job_key,
                    environment_fingerprint_value=fingerprint,
                    test=test,
                )
            else:
                comparison = _compare_test(
                    job_key=job_key,
                    environment_fingerprint_value=fingerprint,
                    test=test,
                    bucket=bucket,
                    thresholds=thresholds,
                    min_samples=min_samples,
                    corroborate_cpu_time=corroborate_test_cpu_time,
                    corroborate_rss_delta=corroborate_test_rss_delta,
                )
            comparisons.append(comparison)

        if mode == "record" and current.get("job_outcome") == "passed":
            if bucket is None:
                bucket = {
                    "environment": environment,
                    "job_aggregates": {},
                    "tests": {},
                }
                buckets[fingerprint] = bucket
            recorded_at = str(current.get("generated_at") or _now())
            _record_run(
                bucket,
                context=context,
                recorded_at=recorded_at,
                history_size=history_size,
            )
            _record_tests(
                bucket=bucket,
                tests=current["tests"],
                recorded_at=recorded_at,
                history_size=history_size,
                min_samples=min_samples,
                force_anchor=accept_baseline,
            )
            _record_job(
                bucket=bucket,
                current=current,
                recorded_at=recorded_at,
                history_size=history_size,
                min_samples=min_samples,
                force_anchor=accept_baseline,
            )

        current_jobs.append(
            {
                "context": context,
                "environment": environment,
                "environment_fingerprint": fingerprint,
                "job_key": job_key,
            },
        )

    test_regressions = _count_status(comparisons, "regression")
    job_regressions = _count_status(job_comparisons, "regression")
    test_drifts = _count_signals(comparisons, "drifts")
    job_drifts = _count_signals(job_comparisons, "drifts")
    all_comparisons = [*comparisons, *job_comparisons]
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "results",
        "generated_at": _now(),
        "mode": mode,
        "baseline_accepted": accept_baseline,
        "summary": {
            "compared": sum(comparison["status"] in {"drift", "ok", "regression"} for comparison in all_comparisons),
            "drifts": test_drifts + job_drifts,
            "job_drifts": job_drifts,
            "job_regressions": job_regressions,
            "jobs_seen": len(job_comparisons),
            "regressions": test_regressions + job_regressions,
            "test_drifts": test_drifts,
            "test_regressions": test_regressions,
            "tests_seen": len(comparisons),
        },
        "current_jobs": current_jobs,
        "comparisons": comparisons,
        "job_comparisons": job_comparisons,
        # Compare-only artifacts contain decisions, not a second copy of the
        # downloaded baseline database. Record-mode artifacts remain reusable.
        "jobs": jobs if mode == "record" else {},
    }


def environment_fingerprint(environment: Mapping[str, Any]) -> str:
    compatible_environment = {field: environment.get(field) for field in _HARD_ENVIRONMENT_FIELDS}
    serialized = json.dumps(compatible_environment, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode()).hexdigest()[:16]


def has_regressions(results: Mapping[str, Any]) -> bool:
    summary = results.get("summary", {})
    return bool(isinstance(summary, Mapping) and int(summary.get("regressions", 0)) > 0)


def load_current_files(paths: Iterable[Path]) -> list[dict[str, Any]]:
    currents = []
    for path in sorted(set(paths)):
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError(f"{path} does not contain a JSON object")
        currents.append(payload)
    if not currents:
        raise ValueError("no current perfguard artifacts were found")
    return currents


def load_results(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    return validate_results(payload, source=str(path))


def validate_results(payload: object, *, source: str) -> dict[str, Any]:
    """Validate and return a reusable perfguard results document."""
    if not isinstance(payload, dict) or payload.get("kind") != "results":
        raise ValueError(f"{source} is not a perfguard results artifact")
    if payload.get("schema_version") not in SUPPORTED_RESULT_SCHEMA_VERSIONS:
        raise ValueError(f"{source} uses an unsupported perfguard schema")
    return payload


def write_results(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_suffix(f"{path.suffix}.tmp")
    temporary_path.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary_path.replace(path)


def _validate_options(
    *,
    mode: str,
    thresholds: Thresholds,
    min_samples: int,
    history_size: int,
    accept_baseline: bool,
) -> None:
    if mode not in {"compare", "record"}:
        raise ValueError(f"unsupported mode: {mode}")
    if accept_baseline and mode != "record":
        raise ValueError("--accept-baseline is only valid while recording")
    if min_samples < 1:
        raise ValueError("min_samples must be at least 1")
    if history_size < min_samples:
        raise ValueError("history_size must be greater than or equal to min_samples")
    if any(
        value < 0
        for value in (
            thresholds.cpu_relative,
            thresholds.instruction_absolute,
            thresholds.cpu_time_absolute_ns,
            thresholds.rss_relative,
            thresholds.rss_absolute_bytes,
            thresholds.robust_mad_multiplier,
        )
    ):
        raise ValueError("thresholds must not be negative")


def _validate_current(current: Mapping[str, Any]) -> None:
    if current.get("schema_version") != SCHEMA_VERSION or current.get("kind") != "current":
        raise ValueError("unsupported current artifact schema")
    for field, expected_type in (
        ("job_key", str),
        ("environment", dict),
        ("context", dict),
        ("job_metrics", dict),
        ("tests", list),
    ):
        if not isinstance(current.get(field), expected_type):
            raise ValueError(f"current artifact field {field!r} has the wrong type")
    if current.get("job_outcome") not in {"passed", "failed"}:
        raise ValueError("current artifact field 'job_outcome' has the wrong value")


def _base_comparison(
    *,
    scope: str,
    job_key: str,
    environment_fingerprint_value: str,
    nodeid: str,
) -> dict[str, Any]:
    return {
        "environment_fingerprint": environment_fingerprint_value,
        "job_key": job_key,
        "nodeid": nodeid,
        "scope": scope,
        "status": "warming_up",
        "violations": [],
    }


def _accepted_test_comparison(
    *,
    job_key: str,
    environment_fingerprint_value: str,
    test: Mapping[str, Any],
) -> dict[str, Any]:
    result = _base_comparison(
        scope="test",
        job_key=job_key,
        environment_fingerprint_value=environment_fingerprint_value,
        nodeid=str(test.get("nodeid")),
    )
    result["status"] = "baseline_accepted" if test.get("outcome") == "passed" else "not_passed"
    return result


def _accepted_job_comparison(
    *,
    job_key: str,
    environment_fingerprint_value: str,
    current: Mapping[str, Any],
) -> dict[str, Any]:
    result = _base_comparison(
        scope="job",
        job_key=job_key,
        environment_fingerprint_value=environment_fingerprint_value,
        nodeid="<job aggregate>",
    )
    result["status"] = "baseline_accepted" if current.get("job_outcome") == "passed" else "not_passed"
    return result


def _compare_test(
    *,
    job_key: str,
    environment_fingerprint_value: str,
    test: Mapping[str, Any],
    bucket: Mapping[str, Any] | None,
    thresholds: Thresholds,
    min_samples: int,
    corroborate_cpu_time: bool,
    corroborate_rss_delta: bool,
) -> dict[str, Any]:
    result = _base_comparison(
        scope="test",
        job_key=job_key,
        environment_fingerprint_value=environment_fingerprint_value,
        nodeid=str(test.get("nodeid")),
    )
    if test.get("outcome") != "passed":
        result["status"] = "not_passed"
        return result
    if bucket is None:
        result["status"] = "no_compatible_environment"
        return result

    baseline_tests = bucket.get("tests", {})
    if not isinstance(baseline_tests, Mapping):
        return result
    baseline_test = baseline_tests.get(result["nodeid"])
    if not isinstance(baseline_test, Mapping):
        return result
    if baseline_test.get("source_fingerprint") != test.get("source_fingerprint"):
        result["status"] = "source_changed"
        return result

    history = _coerce_history(baseline_test.get("history"))
    anchor = baseline_test.get("anchor")
    anchor = anchor if isinstance(anchor, Mapping) else None
    current_metrics = test.get("metrics", {})
    if not isinstance(current_metrics, Mapping):
        return result

    specs = _test_metric_specs(
        current_metrics,
        history,
        anchor,
        thresholds,
        min_samples,
        corroborate_cpu_time=corroborate_cpu_time,
        corroborate_rss_delta=corroborate_rss_delta,
    )
    _apply_metric_comparison(
        result=result,
        current_metrics=current_metrics,
        history=history,
        anchor=anchor,
        specs=specs,
        thresholds=thresholds,
        min_samples=min_samples,
    )
    sample_count = _sample_count(baseline_test, history)
    if not specs and (sample_count >= min_samples or anchor is not None):
        result["status"] = "ok"
    result["samples"] = sample_count
    return result


def _compare_job(
    *,
    job_key: str,
    environment_fingerprint_value: str,
    current: Mapping[str, Any],
    bucket: Mapping[str, Any] | None,
    thresholds: Thresholds,
    min_samples: int,
) -> dict[str, Any]:
    result = _base_comparison(
        scope="job",
        job_key=job_key,
        environment_fingerprint_value=environment_fingerprint_value,
        nodeid="<job aggregate>",
    )
    if current.get("job_outcome") != "passed":
        result["status"] = "not_passed"
        return result
    if bucket is None:
        result["status"] = "no_compatible_environment"
        return result

    current_metrics = current.get("job_metrics", {})
    if not isinstance(current_metrics, Mapping):
        return result
    test_set_fingerprint = current_metrics.get("test_set_fingerprint")
    if not isinstance(test_set_fingerprint, str):
        return result

    aggregates = bucket.get("job_aggregates", {})
    if not isinstance(aggregates, Mapping):
        return result
    series = aggregates.get(test_set_fingerprint)
    if not isinstance(series, Mapping):
        result["status"] = "test_set_changed" if aggregates else "warming_up"
        return result

    history = _coerce_history(series.get("history"))
    anchor = series.get("anchor")
    anchor = anchor if isinstance(anchor, Mapping) else None
    specs = _job_metric_specs(current_metrics, history, anchor, thresholds, min_samples)
    _apply_metric_comparison(
        result=result,
        current_metrics=current_metrics,
        history=history,
        anchor=anchor,
        specs=specs,
        thresholds=thresholds,
        min_samples=min_samples,
    )
    result["samples"] = _sample_count(series, history)
    result["test_set_fingerprint"] = test_set_fingerprint
    return result


def _apply_metric_comparison(
    *,
    result: dict[str, Any],
    current_metrics: Mapping[str, Any],
    history: History,
    anchor: Mapping[str, Any] | None,
    specs: Sequence[tuple[str, float, int]],
    thresholds: Thresholds,
    min_samples: int,
) -> None:
    metric_results = []
    violations = []
    drifts = []
    for metric_name, relative_threshold, absolute_floor in specs:
        current_value = current_metrics.get(metric_name)
        if not isinstance(current_value, int):
            continue
        estimates = _baseline_estimates(
            history=history,
            anchor=anchor,
            metric_name=metric_name,
            relative_threshold=relative_threshold,
            absolute_floor=absolute_floor,
            mad_multiplier=thresholds.robust_mad_multiplier,
            min_samples=min_samples,
        )
        if not estimates:
            continue
        estimates_by_kind = {str(estimate["kind"]): estimate for estimate in estimates}
        rolling = estimates_by_kind.get("rolling")
        fixed_anchor = estimates_by_kind.get("anchor")
        rolling_violation = False
        anchor_drift = False
        if rolling is not None and current_value > float(rolling["limit"]):
            selected = rolling
            rolling_violation = True
        elif fixed_anchor is not None and current_value > float(fixed_anchor["limit"]):
            selected = fixed_anchor
            anchor_drift = True
        else:
            selected = min(estimates, key=lambda estimate: float(estimate["limit"]))
        metric_result = {
            "absolute_floor": absolute_floor,
            "baseline": selected["median"],
            "baseline_kind": selected["kind"],
            "current": current_value,
            "limit": selected["limit"],
            "mad": selected["mad"],
            "median": selected["median"],
            "metric": metric_name,
            "relative_threshold": relative_threshold,
            "samples": selected["samples"],
        }
        for estimate in estimates:
            metric_result[f"{estimate['kind']}_limit"] = estimate["limit"]
        metric_results.append(metric_result)
        if rolling_violation:
            violations.append(metric_result)
        elif anchor_drift:
            drifts.append(metric_result)

    result["metrics_compared"] = [metric["metric"] for metric in metric_results]
    result["violations"] = violations
    result["drifts"] = drifts
    if metric_results:
        result["status"] = "regression" if violations else "drift" if drifts else "ok"
    if violations or drifts:
        result["metrics"] = metric_results


def _baseline_estimates(
    *,
    history: History,
    anchor: Mapping[str, Any] | None,
    metric_name: str,
    relative_threshold: float,
    absolute_floor: int,
    mad_multiplier: float,
    min_samples: int,
) -> list[dict[str, float | int | str]]:
    estimates: list[dict[str, float | int | str]] = []
    historical_values = _historical_metric_values(history, metric_name)
    if len(historical_values) >= min_samples:
        median = float(statistics.median(historical_values))
        mad = float(statistics.median(abs(value - median) for value in historical_values))
        estimates.append(
            _estimate(
                kind="rolling",
                median=median,
                mad=mad,
                samples=len(historical_values),
                relative_threshold=relative_threshold,
                absolute_floor=absolute_floor,
                mad_multiplier=mad_multiplier,
            ),
        )

    if anchor is not None:
        anchor_metrics = anchor.get("metrics", {})
        anchor_mads = anchor.get("mads", {})
        anchor_value = anchor_metrics.get(metric_name) if isinstance(anchor_metrics, Mapping) else None
        anchor_mad = anchor_mads.get(metric_name, 0) if isinstance(anchor_mads, Mapping) else 0
        if isinstance(anchor_value, (int, float)) and isinstance(anchor_mad, (int, float)):
            estimates.append(
                _estimate(
                    kind="anchor",
                    median=float(anchor_value),
                    mad=float(anchor_mad),
                    samples=int(anchor.get("samples", 1)),
                    relative_threshold=relative_threshold,
                    absolute_floor=absolute_floor,
                    mad_multiplier=mad_multiplier,
                ),
            )
    return estimates


def _estimate(
    *,
    kind: str,
    median: float,
    mad: float,
    samples: int,
    relative_threshold: float,
    absolute_floor: int,
    mad_multiplier: float,
) -> dict[str, float | int | str]:
    return {
        "kind": kind,
        "limit": max(
            median + abs(median) * relative_threshold,
            median + absolute_floor,
            median + mad_multiplier * mad,
        ),
        "mad": mad,
        "median": median,
        "samples": samples,
    }


def _test_metric_specs(
    current_metrics: Mapping[str, Any],
    history: History,
    anchor: Mapping[str, Any] | None,
    thresholds: Thresholds,
    min_samples: int,
    *,
    corroborate_cpu_time: bool,
    corroborate_rss_delta: bool,
) -> list[tuple[str, float, int]]:
    specs = _cpu_metric_specs(current_metrics, history, anchor, thresholds, min_samples)
    if not corroborate_cpu_time:
        specs = [spec for spec in specs if spec[0] != "cpu_time_ns"]
    if corroborate_rss_delta:
        specs.append(("rss_delta_bytes", thresholds.rss_relative, thresholds.rss_absolute_bytes))
    return specs


def _job_metric_specs(
    current_metrics: Mapping[str, Any],
    history: History,
    anchor: Mapping[str, Any] | None,
    thresholds: Thresholds,
    min_samples: int,
) -> list[tuple[str, float, int]]:
    return [
        *_cpu_metric_specs(current_metrics, history, anchor, thresholds, min_samples),
        ("session_cpu_time_ns", thresholds.cpu_relative, thresholds.cpu_time_absolute_ns),
        ("rss_positive_delta_bytes", thresholds.rss_relative, thresholds.rss_absolute_bytes),
        ("process_rss_end_bytes", thresholds.rss_relative, thresholds.rss_absolute_bytes),
        ("process_peak_rss_bytes", thresholds.rss_relative, thresholds.rss_absolute_bytes),
    ]


def _cpu_metric_specs(
    current_metrics: Mapping[str, Any],
    history: History,
    anchor: Mapping[str, Any] | None,
    thresholds: Thresholds,
    min_samples: int,
) -> list[tuple[str, float, int]]:
    specs = [
        (
            "cpu_time_ns",
            thresholds.cpu_relative,
            thresholds.cpu_time_absolute_ns,
        ),
    ]
    instruction_history = _historical_metric_values(history, "cpu_instructions")
    anchor_metrics = anchor.get("metrics", {}) if anchor else {}
    anchor_has_instructions = isinstance(anchor_metrics, Mapping) and isinstance(
        anchor_metrics.get("cpu_instructions"), (int, float)
    )
    if isinstance(current_metrics.get("cpu_instructions"), int) and (
        len(instruction_history) >= min_samples or anchor_has_instructions
    ):
        specs.insert(
            0,
            (
                "cpu_instructions",
                thresholds.cpu_relative,
                thresholds.instruction_absolute,
            ),
        )
    return specs


def _historical_metric_values(history: History, metric_name: str) -> list[int]:
    if isinstance(history, Mapping):
        raw_values = history.get(metric_name, [])
        if not isinstance(raw_values, list):
            return []
        return [value for value in raw_values if isinstance(value, int)]

    values = []
    for sample in history:
        metrics = sample.get("metrics", {})
        if not isinstance(metrics, Mapping):
            continue
        value = metrics.get(metric_name)
        if isinstance(value, int):
            values.append(value)
    return values


def _coerce_history(value: object) -> History:
    if isinstance(value, Mapping):
        return value
    if isinstance(value, list):
        return [sample for sample in value if isinstance(sample, Mapping)]
    return {}


def _sample_count(series: Mapping[str, Any], history: History) -> int:
    stored_count = series.get("sample_count")
    if isinstance(stored_count, int):
        return stored_count
    if isinstance(history, Mapping):
        lengths = [len(values) for values in history.values() if isinstance(values, list)]
        return max(lengths, default=0)
    return len(history)


def _record_run(
    bucket: dict[str, Any],
    *,
    context: Mapping[str, Any],
    recorded_at: str,
    history_size: int,
) -> None:
    runs = bucket.setdefault("runs", [])
    if not isinstance(runs, list):
        runs = []
        bucket["runs"] = runs
    runs.append({"context": dict(context), "recorded_at": recorded_at})
    del runs[:-history_size]


def _record_tests(
    *,
    bucket: dict[str, Any],
    tests: Sequence[Mapping[str, Any]],
    recorded_at: str,
    history_size: int,
    min_samples: int,
    force_anchor: bool,
) -> None:
    baseline_tests = bucket.setdefault("tests", {})
    for test in tests:
        if test.get("outcome") != "passed":
            continue
        nodeid = str(test.get("nodeid"))
        source_fingerprint = str(test.get("source_fingerprint"))
        existing = baseline_tests.get(nodeid)
        if not isinstance(existing, dict) or existing.get("source_fingerprint") != source_fingerprint:
            existing = {
                "history": {},
                "sample_count": 0,
                "source_fingerprint": source_fingerprint,
            }
            baseline_tests[nodeid] = existing
        metrics = test.get("metrics", {})
        history, sample_count = _append_history(
            existing,
            metrics if isinstance(metrics, Mapping) else {},
            metric_names=_TEST_HISTORY_METRICS,
            history_size=history_size,
        )
        _establish_anchor(
            existing,
            history,
            sample_count=sample_count,
            recorded_at=recorded_at,
            min_samples=min_samples,
            force=force_anchor,
        )


def _record_job(
    *,
    bucket: dict[str, Any],
    current: Mapping[str, Any],
    recorded_at: str,
    history_size: int,
    min_samples: int,
    force_anchor: bool,
) -> None:
    if current.get("job_outcome") != "passed":
        return
    metrics = current.get("job_metrics", {})
    if not isinstance(metrics, Mapping):
        return
    test_set_fingerprint = metrics.get("test_set_fingerprint")
    if not isinstance(test_set_fingerprint, str):
        return

    aggregates = bucket.setdefault("job_aggregates", {})
    series = aggregates.setdefault(test_set_fingerprint, {"history": {}, "sample_count": 0})
    history, sample_count = _append_history(
        series,
        metrics,
        metric_names=_JOB_HISTORY_METRICS,
        history_size=history_size,
    )
    _establish_anchor(
        series,
        history,
        sample_count=sample_count,
        recorded_at=recorded_at,
        min_samples=min_samples,
        force=force_anchor,
    )


def _append_history(
    series: dict[str, Any],
    metrics: Mapping[str, Any],
    *,
    metric_names: Sequence[str],
    history_size: int,
) -> tuple[dict[str, list[int]], int]:
    previous_history = _coerce_history(series.get("history"))
    sample_count = _sample_count(series, previous_history)
    history = {metric_name: _historical_metric_values(previous_history, metric_name) for metric_name in metric_names}
    for metric_name in metric_names:
        value = metrics.get(metric_name)
        if isinstance(value, int):
            history[metric_name].append(value)
            del history[metric_name][:-history_size]
    history = {metric_name: values for metric_name, values in history.items() if values}
    sample_count = min(sample_count + 1, history_size)
    series["history"] = history
    series["sample_count"] = sample_count
    return history, sample_count


def _establish_anchor(
    series: dict[str, Any],
    history: History,
    *,
    sample_count: int,
    recorded_at: str,
    min_samples: int,
    force: bool,
) -> None:
    if not force and isinstance(series.get("anchor"), Mapping):
        return
    required_samples = 1 if force else min_samples
    if sample_count < required_samples:
        return

    if isinstance(history, Mapping):
        metric_names = {str(metric_name) for metric_name in history}
    else:
        metric_names = {
            str(metric_name)
            for sample in history
            if isinstance((metrics := sample.get("metrics")), Mapping)
            for metric_name, value in metrics.items()
            if isinstance(value, int)
        }
    anchor_metrics: dict[str, float] = {}
    anchor_mads: dict[str, float] = {}
    for metric_name in metric_names:
        values = _historical_metric_values(history, metric_name)
        if len(values) < required_samples:
            continue
        median = float(statistics.median(values))
        anchor_metrics[metric_name] = median
        anchor_mads[metric_name] = float(statistics.median(abs(value - median) for value in values))
    series["anchor"] = {
        "established_at": recorded_at,
        "mads": anchor_mads,
        "metrics": anchor_metrics,
        "samples": sample_count,
    }


def _count_status(comparisons: Sequence[Mapping[str, Any]], status: str) -> int:
    return sum(comparison.get("status") == status for comparison in comparisons)


def _count_signals(comparisons: Sequence[Mapping[str, Any]], field: str) -> int:
    return sum(isinstance(comparison.get(field), list) and bool(comparison[field]) for comparison in comparisons)


def _has_violation_for_metrics(
    comparison: Mapping[str, Any],
    metric_names: frozenset[str],
) -> bool:
    violations = comparison.get("violations", [])
    return isinstance(violations, list) and any(
        isinstance(violation, Mapping) and violation.get("metric") in metric_names for violation in violations
    )


def _test_metric_corroboration(comparison: Mapping[str, Any]) -> tuple[bool, bool]:
    return (
        _has_violation_for_metrics(comparison, _PROCESS_CPU_METRICS),
        _has_violation_for_metrics(comparison, _POSITIVE_RSS_METRICS),
    )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()
