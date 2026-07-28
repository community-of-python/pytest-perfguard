from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pytest

import pytest_perfguard.metrics as metrics_module
import pytest_perfguard.plugin as plugin_module
from pytest_perfguard.metrics import CpuCounter, current_rss_bytes, memory_backend, peak_rss_bytes

PROJECT_ROOT = Path(__file__).parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"


def test_process_metrics_are_available() -> None:
    counter = CpuCounter()
    token = counter.start()
    sum(range(5_000_000))
    measurement = counter.stop(token)
    counter.close()

    assert measurement.cpu_time_ns > 0
    assert measurement.cpu_instructions is None or measurement.cpu_instructions > 0
    assert current_rss_bytes() > 0
    assert peak_rss_bytes() > 0
    assert memory_backend() in {"peak_rss_fallback", "proc_rss", "windows_working_set"}


def test_runner_key_prefers_override_then_gitlab_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI_RUNNER_ID", "runner-123")
    monkeypatch.setenv("CI_RUNNER_DESCRIPTION", "shared-medium-host")

    assert plugin_module._runner_key() == "shared-medium-host"  # noqa: SLF001

    monkeypatch.setenv("PERFGUARD_RUNNER_KEY", "known-equivalent-pool")
    assert plugin_module._runner_key() == "known-equivalent-pool"  # noqa: SLF001

    monkeypatch.delenv("PERFGUARD_RUNNER_KEY")
    monkeypatch.delenv("CI_RUNNER_DESCRIPTION")
    monkeypatch.delenv("CI_RUNNER_ID")
    assert plugin_module._runner_key() == "local"  # noqa: SLF001


def test_windows_current_and_peak_rss_select_the_matching_working_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def populate_counters(process: int, counters_pointer: Any, size: int) -> int:
        assert process == 42
        assert size > 0
        counters_pointer._obj.WorkingSetSize = 111  # noqa: SLF001
        counters_pointer._obj.PeakWorkingSetSize = 222  # noqa: SLF001
        return 1

    get_current_process = mock.Mock(return_value=42)
    get_process_memory_info = mock.Mock(side_effect=populate_counters)

    monkeypatch.setattr(
        ctypes,
        "windll",
        SimpleNamespace(
            kernel32=SimpleNamespace(GetCurrentProcess=get_current_process),
            psapi=SimpleNamespace(GetProcessMemoryInfo=get_process_memory_info),
        ),
        raising=False,
    )
    monkeypatch.setattr(Path, "exists", lambda _self: False)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(metrics_module, "resource", None)

    assert current_rss_bytes() == 111
    assert peak_rss_bytes() == 222
    assert get_current_process.restype is ctypes.c_void_p
    assert get_process_memory_info.restype is ctypes.c_int


def test_plugin_writes_one_current_artifact(tmp_path: Path) -> None:
    artifact = tmp_path / "current.json"
    completed = _run_pytest(
        tmp_path,
        artifact,
        {
            "test_example.py": ("def test_example():\n    assert sum(range(5_000_000)) == 12_499_997_500_000\n"),
        },
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
    payload = json.loads(artifact.read_text(encoding="utf-8"))
    assert payload["schema_version"] == 2
    assert payload["kind"] == "current"
    assert payload["job_key"] == "test-compose"
    assert payload["job_outcome"] == "passed"
    assert len(payload["tests"]) == 1
    record = payload["tests"][0]
    assert record["outcome"] == "passed"
    assert record["metrics"]["cpu_time_ns"] > 0
    assert payload["environment"]["counter_backend"] in {"perf_event_open", "process_time"}
    assert payload["environment"]["cpu_time_scope"] == "pytest_call_process"
    assert payload["environment"]["memory_scope"] == "process_rss_boundaries"
    assert payload["environment"]["runner_key"] == "runner-123"
    assert payload["context"]["runner_id"] == "runner-123"
    assert payload["job_metrics"]["cpu_time_ns"] == record["metrics"]["cpu_time_ns"]
    assert payload["job_metrics"]["process_count"] == 1
    assert payload["job_metrics"]["test_set_fingerprint"]


def test_xdist_workers_are_merged_into_one_artifact(tmp_path: Path) -> None:
    pytest.importorskip("xdist")
    artifact = tmp_path / "current.json"
    completed = _run_pytest(
        tmp_path,
        artifact,
        {
            "test_one.py": "def test_one():\n    assert True\n",
            "test_two.py": "def test_two():\n    assert True\n",
        },
        extra_arguments=("-p", "xdist.plugin", "-n", "2"),
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
    payload = json.loads(artifact.read_text(encoding="utf-8"))
    assert len(payload["tests"]) == 2
    assert payload["environment"]["xdist_workers"] == "2"
    assert payload["job_metrics"]["tests_measured"] == 2
    assert payload["job_metrics"]["process_count"] >= 2
    assert payload["job_metrics"]["cpu_time_ns"] == sum(test["metrics"]["cpu_time_ns"] for test in payload["tests"])


def test_source_fingerprint_is_scoped_to_the_test_function(tmp_path: Path) -> None:
    first_artifact = tmp_path / "first.json"
    second_artifact = tmp_path / "second.json"
    first_source = (
        "def test_unchanged():\n    assert sum(range(10)) == 45\n\ndef test_changed():\n    assert 1 + 1 == 2\n"
    )
    second_source = first_source.replace("assert 1 + 1 == 2", "assert 2 + 2 == 4")

    first = _run_pytest(tmp_path, first_artifact, {"test_source.py": first_source})
    second = _run_pytest(tmp_path, second_artifact, {"test_source.py": second_source})

    assert first.returncode == 0, first.stdout + first.stderr
    assert second.returncode == 0, second.stdout + second.stderr
    first_records = {
        record["nodeid"]: record["source_fingerprint"]
        for record in json.loads(first_artifact.read_text(encoding="utf-8"))["tests"]
    }
    second_records = {
        record["nodeid"]: record["source_fingerprint"]
        for record in json.loads(second_artifact.read_text(encoding="utf-8"))["tests"]
    }
    assert first_records["test_source.py::test_unchanged"] == second_records["test_source.py::test_unchanged"]
    assert first_records["test_source.py::test_changed"] != second_records["test_source.py::test_changed"]


def _run_pytest(
    directory: Path,
    artifact: Path,
    test_files: dict[str, str],
    *,
    extra_arguments: tuple[str, ...] = (),
) -> subprocess.CompletedProcess[str]:
    for filename, content in test_files.items():
        (directory / filename).write_text(content, encoding="utf-8")
    environment = os.environ.copy()
    environment.update(
        {
            "CI_JOB_NAME": "test-compose",
            "CI_RUNNER_ID": "runner-123",
            "PERFGUARD": "1",
            "PERFGUARD_OUTPUT": str(artifact),
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "PYTHONPATH": os.pathsep.join(
                filter(
                    None,
                    (str(SOURCE_ROOT), environment.get("PYTHONPATH")),
                ),
            ),
        },
    )
    command = (
        sys.executable,
        "-m",
        "pytest",
        "-p",
        "pytest_perfguard.plugin",
        "-q",
        *extra_arguments,
        *test_files,
    )
    return subprocess.run(  # noqa: S603
        command,
        cwd=directory,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )
