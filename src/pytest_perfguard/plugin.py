"""Pytest hooks for collecting per-test performance metrics."""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import platform
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from pytest_perfguard.metrics import (
    CpuCounter,
    cpu_model,
    current_rss_bytes,
    memory_backend,
    peak_rss_bytes,
)

SCHEMA_VERSION = 2
_PLUGIN_NAME = "pytest-perfguard-runtime"


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("perfguard")
    group.addoption(
        "--perfguard",
        action="store_true",
        default=False,
        help="Collect CPU and RSS metrics for ordinary test calls.",
    )
    group.addoption(
        "--perfguard-output",
        default=None,
        help="Write the current-run JSON artifact to this path.",
    )


def pytest_configure(config: pytest.Config) -> None:
    if not _is_enabled(config) or config.pluginmanager.hasplugin(_PLUGIN_NAME):
        return
    config.pluginmanager.register(PerfguardPlugin(config), _PLUGIN_NAME)


def _is_enabled(config: pytest.Config) -> bool:
    if bool(config.getoption("perfguard")):
        return True
    value = os.environ.get("PERFGUARD", "")
    return value.lower() in {"1", "on", "true", "yes"}


class PerfguardPlugin:
    def __init__(self, config: pytest.Config) -> None:
        self._config = config
        self._cpu_counter = CpuCounter()
        self._records: dict[str, dict[str, Any]] = {}
        self._source_fingerprints: dict[tuple[Path, int, str], str] = {}
        self._file_fingerprints: dict[Path, str] = {}
        self._worker_fragments: list[dict[str, Any]] = []
        self._session_cpu_start_ns = time.process_time_ns()
        self._process_rss_start_bytes = current_rss_bytes()

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_call(self, item: pytest.Item) -> Any:
        rss_start = current_rss_bytes()
        cpu_token = self._cpu_counter.start()
        try:
            yield
        finally:
            cpu = self._cpu_counter.stop(cpu_token)
            rss_end = current_rss_bytes()
            self._records[item.nodeid] = {
                "nodeid": item.nodeid,
                "outcome": "unknown",
                "source_fingerprint": self._source_fingerprint(item),
                "metrics": {
                    "cpu_instructions": cpu.cpu_instructions,
                    "cpu_time_ns": cpu.cpu_time_ns,
                    "rss_delta_bytes": rss_end - rss_start,
                    "rss_end_bytes": rss_end,
                    "rss_boundary_peak_bytes": max(rss_start, rss_end),
                    "rss_start_bytes": rss_start,
                },
            }

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_makereport(self, item: pytest.Item, call: pytest.CallInfo[Any]) -> Any:
        outcome = yield
        report = outcome.get_result()
        if report.when == "call" and item.nodeid in self._records:
            self._records[item.nodeid]["outcome"] = report.outcome

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node: Any, error: object | None) -> None:
        fragment = getattr(node, "workeroutput", {}).get("perfguard")
        if isinstance(fragment, dict):
            self._worker_fragments.append(fragment)

    def pytest_report_header(self) -> str:
        backend = self._cpu_counter.backend
        if self._cpu_counter.unavailable_reason:
            return f"perfguard: enabled ({backend}, {memory_backend()}; {self._cpu_counter.unavailable_reason})"
        return f"perfguard: enabled ({backend}, {memory_backend()})"

    def pytest_sessionfinish(self, session: pytest.Session, exitstatus: int | pytest.ExitCode) -> None:
        fragment = self._fragment()
        if hasattr(self._config, "workeroutput"):
            self._config.workeroutput["perfguard"] = fragment
            self._cpu_counter.close()
            return

        fragments = [fragment, *self._worker_fragments]
        tests = [
            record
            for worker_fragment in fragments
            for record in worker_fragment.get("tests", [])
            if isinstance(record, dict)
        ]
        environments: list[dict[str, object]] = []
        for worker_fragment in fragments:
            worker_environment = worker_fragment.get("environment")
            if isinstance(worker_environment, dict):
                environments.append(worker_environment)
        environment = _merge_environments(environments or [self._environment()])

        payload = {
            "schema_version": SCHEMA_VERSION,
            "kind": "current",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "job_key": _job_key(),
            "environment": environment,
            "context": _run_context(),
            "job_outcome": "passed" if int(exitstatus) == 0 else "failed",
            "job_metrics": _aggregate_job_metrics(fragments, tests),
            "tests": sorted(tests, key=lambda record: str(record["nodeid"])),
        }
        _write_json(_output_path(self._config), payload)
        self._cpu_counter.close()

    def _source_fingerprint(self, item: pytest.Item) -> str:
        path = Path(str(item.path))
        location = item.location
        key = (path, int(location[1] or 0), str(getattr(item, "originalname", item.name)))
        cached = self._source_fingerprints.get(key)
        if cached is not None:
            return cached

        test_object = getattr(item, "obj", None)
        content = _function_source(test_object)
        if content is None:
            content = b"file\0" + self._file_content(path, location)

        fingerprint = hashlib.sha256(content).hexdigest()
        self._source_fingerprints[key] = fingerprint
        return fingerprint

    def _file_content(self, path: Path, location: tuple[str, int | None, str]) -> bytes:
        cached = self._file_fingerprints.get(path)
        if cached is not None:
            return cached.encode("ascii")
        try:
            content = path.read_bytes()
        except OSError:
            content = str(location).encode()
        fingerprint = hashlib.sha256(content).hexdigest()
        self._file_fingerprints[path] = fingerprint
        return fingerprint.encode("ascii")

    def _fragment(self) -> dict[str, Any]:
        return {
            "environment": self._environment(),
            "process_metrics": {
                "process_peak_rss_bytes": peak_rss_bytes(),
                "process_rss_end_bytes": current_rss_bytes(),
                "process_rss_start_bytes": self._process_rss_start_bytes,
                "session_cpu_time_ns": max(0, time.process_time_ns() - self._session_cpu_start_ns),
            },
            "tests": sorted(self._records.values(), key=lambda record: str(record["nodeid"])),
        }

    def _environment(self) -> dict[str, object]:
        worker_input = getattr(self._config, "workerinput", {})
        workers = worker_input.get("workercount") if isinstance(worker_input, dict) else None
        workers = workers or getattr(self._config.option, "numprocesses", 0) or 0
        instruction_scope = "current_thread" if self._cpu_counter.backend == "perf_event_open" else "unavailable"
        return {
            "architecture": platform.machine() or "unknown",
            "counter_backend": self._cpu_counter.backend,
            "cpu_instructions_unavailable_reason": self._cpu_counter.unavailable_reason,
            "cpu_instructions_scope": instruction_scope,
            "cpu_model": cpu_model(),
            "cpu_time_scope": "pytest_call_process",
            "memory_backend": memory_backend(),
            "memory_scope": "process_rss_boundaries",
            "runner_key": _runner_key(),
            "xdist_workers": str(workers),
        }


def _merge_environments(environments: list[dict[str, object]]) -> dict[str, object]:
    environment = dict(environments[0])
    backends = {str(worker_environment.get("counter_backend")) for worker_environment in environments}
    scopes = {str(worker_environment.get("cpu_instructions_scope")) for worker_environment in environments}
    reasons = sorted(
        {
            reason
            for worker_environment in environments
            if isinstance((reason := worker_environment.get("cpu_instructions_unavailable_reason")), str) and reason
        }
    )
    environment["cpu_instructions_unavailable_reason"] = " | ".join(reasons) if reasons else None
    if len(backends) > 1:
        environment["counter_backend"] = "mixed"
    if len(scopes) > 1:
        environment["cpu_instructions_scope"] = "mixed"
    return environment


def _aggregate_job_metrics(
    fragments: list[dict[str, Any]],
    tests: list[dict[str, Any]],
) -> dict[str, object]:
    passed_tests = [test for test in tests if test.get("outcome") == "passed"]
    metrics = [test_metrics for test in passed_tests if isinstance((test_metrics := test.get("metrics")), dict)]
    instructions = [
        value for test_metrics in metrics if isinstance((value := test_metrics.get("cpu_instructions")), int)
    ]
    process_metrics = [
        fragment_metrics
        for fragment in fragments
        if isinstance((fragment_metrics := fragment.get("process_metrics")), dict)
    ]
    return {
        "cpu_instructions": (sum(instructions) if metrics and len(instructions) == len(metrics) else None),
        "cpu_time_ns": sum(
            value for test_metrics in metrics if isinstance((value := test_metrics.get("cpu_time_ns")), int)
        ),
        "process_count": len(process_metrics),
        "process_peak_rss_bytes": _sum_metric(process_metrics, "process_peak_rss_bytes"),
        "process_rss_end_bytes": _sum_metric(process_metrics, "process_rss_end_bytes"),
        "process_rss_start_bytes": _sum_metric(process_metrics, "process_rss_start_bytes"),
        "rss_positive_delta_bytes": sum(
            max(0, value) for test_metrics in metrics if isinstance((value := test_metrics.get("rss_delta_bytes")), int)
        ),
        "session_cpu_time_ns": _sum_metric(process_metrics, "session_cpu_time_ns"),
        "test_set_fingerprint": _test_set_fingerprint(passed_tests),
        "tests_measured": len(passed_tests),
    }


def _function_source(test_object: object) -> bytes | None:
    if not callable(test_object):
        return None
    try:
        source = inspect.getsource(inspect.unwrap(test_object))
    except (OSError, TypeError, ValueError):
        return None
    return b"function\0" + source.encode("utf-8")


def _sum_metric(metrics: list[dict[str, Any]], name: str) -> int:
    return sum(value for values in metrics if isinstance((value := values.get(name)), int))


def _test_set_fingerprint(tests: list[dict[str, Any]]) -> str:
    nodeids = sorted(str(test.get("nodeid")) for test in tests)
    return hashlib.sha256("\0".join(nodeids).encode()).hexdigest()


def _job_key() -> str:
    return os.environ.get("CI_JOB_NAME") or os.environ.get("PERFGUARD_JOB_KEY") or "local"


def _output_path(config: pytest.Config) -> Path:
    configured = config.getoption("perfguard_output") or os.environ.get("PERFGUARD_OUTPUT")
    if configured:
        return Path(str(configured))
    job_slug = os.environ.get("CI_JOB_NAME_SLUG")
    if not job_slug:
        job_slug = re.sub(r"[^a-zA-Z0-9_.-]+", "-", _job_key()).strip("-").lower() or "local"
    job_id = os.environ.get("CI_JOB_ID")
    if job_id:
        job_slug = f"{job_slug}-{job_id}"
    return Path(".perfguard") / "current" / f"{job_slug}.json"


def _run_context() -> dict[str, object]:
    return {
        "commit_sha": os.environ.get("CI_COMMIT_SHA") or os.environ.get("GITHUB_SHA"),
        "lock_hash": _lock_hash(),
        "pipeline_id": os.environ.get("CI_PIPELINE_ID"),
        "python_implementation": platform.python_implementation(),
        "python_version": platform.python_version(),
        "pytest_version": pytest.__version__,
        "runner_description": os.environ.get("CI_RUNNER_DESCRIPTION"),
        "runner_id": os.environ.get("CI_RUNNER_ID"),
    }


def _runner_key() -> str:
    return (
        os.environ.get("PERFGUARD_RUNNER_KEY")
        or os.environ.get("CI_RUNNER_DESCRIPTION")
        or os.environ.get("CI_RUNNER_ID")
        or "local"
    )


def _lock_hash() -> str | None:
    configured = os.environ.get("PERFGUARD_LOCKFILE")
    candidates = [Path(configured)] if configured else [Path("uv.lock"), Path("poetry.lock")]
    for candidate in candidates:
        try:
            if candidate.is_file():
                return hashlib.sha256(candidate.read_bytes()).hexdigest()
        except OSError:
            continue
    return None


def _write_json(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_suffix(f"{path.suffix}.tmp")
    temporary_path.write_text(
        json.dumps(payload, separators=(",", ":"), sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary_path.replace(path)
