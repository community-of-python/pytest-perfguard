"""Human-readable and JUnit reporting for comparison results."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any
from xml.etree import ElementTree as ET

if TYPE_CHECKING:
    from pathlib import Path

_NANOSECONDS_PER_SECOND = 1_000_000_000
_NANOSECONDS_PER_MILLISECOND = 1_000_000
_BYTES_PER_KIBIBYTE = 1024


def regression_lines(results: Mapping[str, Any], *, limit: int = 10) -> list[str]:
    """Return the most severe metric regressions as concise terminal lines."""
    return _signal_lines(results, status="regression", field="violations", limit=limit)


def drift_lines(results: Mapping[str, Any], *, limit: int = 10) -> list[str]:
    """Return the most severe persistent drifts as concise terminal lines."""
    return _signal_lines(results, status=None, field="drifts", limit=limit)


def _signal_lines(
    results: Mapping[str, Any],
    *,
    status: str | None,
    field: str,
    limit: int,
) -> list[str]:
    signals: list[tuple[Mapping[str, Any], Mapping[str, Any]]] = []
    for comparison in _comparisons(results):
        if status is not None and comparison.get("status") != status:
            continue
        metrics = comparison.get(field, [])
        if not isinstance(metrics, list):
            continue
        signals.extend((comparison, metric) for metric in metrics if isinstance(metric, Mapping))

    signals.sort(key=lambda pair: _severity(pair[1]), reverse=True)
    return [_format_violation(*pair) for pair in signals[:limit]]


def write_junit(path: Path, results: Mapping[str, Any]) -> None:
    """Write comparisons as a GitLab-compatible JUnit report."""
    comparisons = list(_comparisons(results))
    regressions = [comparison for comparison in comparisons if comparison.get("status") == "regression"]
    drifts = [comparison for comparison in comparisons if comparison.get("status") == "drift"]
    signals = [*regressions, *drifts]
    suite = ET.Element(
        "testsuite",
        {
            "failures": str(len(regressions)),
            "name": "pytest-perfguard",
            "skipped": str(len(drifts)),
            "tests": str(len(signals) or 1),
            "time": "0",
        },
    )
    for comparison in signals:
        _add_testcase(suite, comparison)
    if not signals:
        _add_success_testcase(suite, results)
    _write_xml(path, suite)


def write_error_junit(path: Path, message: str) -> None:
    """Write a single failing testcase when comparison itself cannot run."""
    suite = ET.Element(
        "testsuite",
        {
            "errors": "1",
            "failures": "0",
            "name": "pytest-perfguard",
            "tests": "1",
            "time": "0",
        },
    )
    testcase = ET.SubElement(
        suite,
        "testcase",
        {
            "classname": "pytest-perfguard",
            "name": "artifact comparison",
            "time": "0",
        },
    )
    error = ET.SubElement(testcase, "error", {"message": message, "type": "comparison-error"})
    error.text = message
    _write_xml(path, suite)


def _comparisons(results: Mapping[str, Any]) -> Iterable[Mapping[str, Any]]:
    for field in ("job_comparisons", "comparisons"):
        values = results.get(field, [])
        if isinstance(values, list):
            yield from (value for value in values if isinstance(value, Mapping))


def _add_testcase(suite: ET.Element, comparison: Mapping[str, Any]) -> None:
    job_key = str(comparison.get("job_key", "unknown"))
    scope = str(comparison.get("scope", "test"))
    nodeid = str(comparison.get("nodeid", "unknown"))
    name = "job aggregate" if scope == "job" else nodeid
    attributes = {
        "classname": f"pytest-perfguard.{job_key}",
        "name": name,
        "time": "0",
    }
    if scope == "test":
        attributes["file"] = nodeid.partition("::")[0]
    testcase = ET.SubElement(suite, "testcase", attributes)
    properties = ET.SubElement(testcase, "properties")
    ET.SubElement(properties, "property", {"name": "scope", "value": scope})
    status = str(comparison.get("status", "unknown"))
    ET.SubElement(properties, "property", {"name": "status", "value": status})

    if status == "regression":
        lines = [
            _format_violation(comparison, violation)
            for violation in comparison.get("violations", [])
            if isinstance(violation, Mapping)
        ]
        message = "\n".join(lines) or f"{name} has a performance regression"
        failure = ET.SubElement(
            testcase,
            "failure",
            {"message": message.splitlines()[0], "type": "performance-regression"},
        )
        failure.text = message
        drift_details = [
            _format_violation(comparison, drift) for drift in comparison.get("drifts", []) if isinstance(drift, Mapping)
        ]
        if drift_details:
            output = ET.SubElement(testcase, "system-out")
            output.text = "Persistent drift:\n" + "\n".join(drift_details)
    elif status == "drift":
        lines = [
            _format_violation(comparison, drift) for drift in comparison.get("drifts", []) if isinstance(drift, Mapping)
        ]
        message = "\n".join(lines) or f"{name} has persistent performance drift"
        skipped = ET.SubElement(testcase, "skipped", {"message": message.splitlines()[0]})
        skipped.text = message
    elif status != "ok":
        ET.SubElement(testcase, "skipped", {"message": status})


def _add_success_testcase(suite: ET.Element, results: Mapping[str, Any]) -> None:
    testcase = ET.SubElement(
        suite,
        "testcase",
        {
            "classname": "pytest-perfguard",
            "name": "performance summary",
            "time": "0",
        },
    )
    summary = results.get("summary", {})
    compared = summary.get("compared", 0) if isinstance(summary, Mapping) else 0
    output = ET.SubElement(testcase, "system-out")
    output.text = f"No regressions in {compared} comparison(s)."


def _format_violation(
    comparison: Mapping[str, Any],
    violation: Mapping[str, Any],
) -> str:
    scope = str(comparison.get("scope", "test"))
    target = (
        f"job {comparison.get('job_key', 'unknown')} aggregate"
        if scope == "job"
        else str(comparison.get("nodeid", "unknown"))
    )
    metric = str(violation.get("metric", "metric"))
    current = _number(violation.get("current"))
    baseline = _number(violation.get("baseline"))
    limit = _number(violation.get("limit"))
    delta = _percentage_delta(current, baseline)
    baseline_kind = str(violation.get("baseline_kind", "baseline"))
    return (
        f"{target}: {metric} {_format_value(metric, current)} > "
        f"{_format_value(metric, limit)} ({baseline_kind} "
        f"{_format_value(metric, baseline)}, {delta})"
    )


def _severity(violation: Mapping[str, Any]) -> float:
    current = _number(violation.get("current"))
    limit = _number(violation.get("limit"))
    return current / max(abs(limit), 1.0)


def _number(value: object) -> float:
    return float(value) if isinstance(value, (int, float)) else 0.0


def _percentage_delta(current: float, baseline: float) -> str:
    if baseline == 0:
        return f"+{_format_plain(current)}"
    return f"{(current - baseline) / abs(baseline):+.1%}"


def _format_value(metric: str, value: float) -> str:
    if metric.endswith("_ns"):
        if abs(value) >= _NANOSECONDS_PER_SECOND:
            return f"{value / _NANOSECONDS_PER_SECOND:.3f} s"
        if abs(value) >= _NANOSECONDS_PER_MILLISECOND:
            return f"{value / _NANOSECONDS_PER_MILLISECOND:.3f} ms"
        return f"{value / 1_000:.3f} us"
    if metric.endswith("_bytes"):
        if abs(value) >= _BYTES_PER_KIBIBYTE**3:
            return f"{value / _BYTES_PER_KIBIBYTE**3:.3f} GiB"
        if abs(value) >= _BYTES_PER_KIBIBYTE**2:
            return f"{value / _BYTES_PER_KIBIBYTE**2:.3f} MiB"
        if abs(value) >= _BYTES_PER_KIBIBYTE:
            return f"{value / _BYTES_PER_KIBIBYTE:.3f} KiB"
        return f"{value:.0f} B"
    if metric.endswith("instructions"):
        return f"{value:,.0f}"
    return _format_plain(value)


def _format_plain(value: float) -> str:
    return f"{value:,.3f}".rstrip("0").rstrip(".")


def _write_xml(path: Path, suite: ET.Element) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tree = ET.ElementTree(suite)
    ET.indent(tree)
    temporary_path = path.with_suffix(f"{path.suffix}.tmp")
    tree.write(temporary_path, encoding="utf-8", xml_declaration=True)
    temporary_path.replace(path)
