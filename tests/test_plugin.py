from __future__ import annotations

import ctypes
import errno
import json
import os
import struct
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


@pytest.mark.parametrize(
    ("value", "time_enabled", "time_running", "expected"),
    [
        (123, 1_000, 1_000, 123),
        (900, 1_000, 900, 1_000),
    ],
)
def test_instruction_count_normalizes_scheduled_time(
    value: int,
    time_enabled: int,
    time_running: int,
    expected: int,
) -> None:
    assert metrics_module._normalize_instruction_count(value, time_enabled, time_running) == expected  # noqa: SLF001


@pytest.mark.parametrize(
    ("value", "time_enabled", "time_running", "message"),
    [
        (100, 1_000, 899, "heavily multiplexed"),
        (100, 1_000, 0, "not scheduled"),
        (0, 1_000, 1_000, "returned zero"),
        (100, 999, 1_000, "inconsistent timing"),
    ],
)
def test_instruction_count_rejects_unreliable_readings(
    value: int,
    time_enabled: int,
    time_running: int,
    message: str,
) -> None:
    with pytest.raises(OSError, match=message):
        metrics_module._normalize_instruction_count(value, time_enabled, time_running)  # noqa: SLF001


def test_instruction_counter_uses_per_measurement_scheduling_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(metrics_module, "fcntl", SimpleNamespace(ioctl=mock.Mock()))
    monkeypatch.setattr(
        os,
        "read",
        mock.Mock(
            side_effect=[
                struct.pack("=QQQ", 100, 1_000, 1_000),
                struct.pack("=QQQ", 90, 2_000, 1_900),
            ]
        ),
    )
    counter = metrics_module._InstructionCounter(42)  # noqa: SLF001

    assert counter.stop() == 100
    assert counter.stop() == 100


def test_instruction_calibration_failure_falls_back_to_process_time() -> None:
    instruction_counter = mock.Mock(spec=metrics_module._InstructionCounter)  # noqa: SLF001
    instruction_counter.stop.side_effect = OSError("perf hardware instruction counter returned zero")

    with mock.patch.object(
        metrics_module._InstructionCounter,  # noqa: SLF001
        "open",
        return_value=(instruction_counter, None),
    ):
        counter = CpuCounter()

    assert counter.backend == "process_time"
    assert counter.unavailable_reason == (
        "perf hardware counter calibration failed: perf hardware instruction counter returned zero"
    )
    instruction_counter.start.assert_called_once_with()
    instruction_counter.stop.assert_called_once_with()
    instruction_counter.close.assert_called_once_with()


@pytest.mark.parametrize(
    ("error_number", "error_name"),
    [
        (errno.EPERM, "EPERM"),
        (errno.EACCES, "EACCES"),
    ],
)
def test_perf_event_open_reason_preserves_errno(
    monkeypatch: pytest.MonkeyPatch,
    error_number: int,
    error_name: str,
) -> None:
    syscall = mock.Mock(return_value=-1)
    libc = SimpleNamespace(syscall=syscall)
    monkeypatch.setattr(metrics_module, "_perf_event_syscall_number", lambda: 298)
    monkeypatch.setattr(metrics_module, "fcntl", SimpleNamespace())
    monkeypatch.setattr(ctypes, "CDLL", lambda *_args, **_kwargs: libc)
    monkeypatch.setattr(ctypes, "get_errno", lambda: error_number)

    counter, reason = metrics_module._InstructionCounter.open()  # noqa: SLF001

    assert counter is None
    assert reason is not None
    assert f"errno={error_number} {error_name}" in reason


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
    unavailable_reason = payload["environment"]["cpu_instructions_unavailable_reason"]
    if payload["environment"]["counter_backend"] == "process_time":
        assert isinstance(unavailable_reason, str)
        assert unavailable_reason
    else:
        assert unavailable_reason is None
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


def test_xdist_environment_merges_counter_backends_and_reasons() -> None:
    environment = plugin_module._merge_environments(  # noqa: SLF001
        [
            {
                "counter_backend": "perf_event_open",
                "cpu_instructions_scope": "current_thread",
                "cpu_instructions_unavailable_reason": None,
            },
            {
                "counter_backend": "process_time",
                "cpu_instructions_scope": "unavailable",
                "cpu_instructions_unavailable_reason": "errno=1 EPERM",
            },
            {
                "counter_backend": "process_time",
                "cpu_instructions_scope": "unavailable",
                "cpu_instructions_unavailable_reason": "counter returned zero",
            },
        ]
    )

    assert environment["counter_backend"] == "mixed"
    assert environment["cpu_instructions_scope"] == "mixed"
    assert environment["cpu_instructions_unavailable_reason"] == "counter returned zero | errno=1 EPERM"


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
