"""Low-overhead process metrics used by the pytest plugin."""

from __future__ import annotations

import ctypes
import errno
import os
import platform
import struct
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

try:
    import resource
except ImportError:  # pragma: no cover - Windows
    resource = None  # type: ignore[assignment]


_PERF_TYPE_HARDWARE = 0
_PERF_COUNT_HW_INSTRUCTIONS = 1
_PERF_EVENT_IOC_ENABLE = 0x2400
_PERF_EVENT_IOC_DISABLE = 0x2401
_PERF_EVENT_IOC_RESET = 0x2403
_PERF_FLAG_FD_CLOEXEC = 1 << 3
_COUNTER_VALUE_SIZE = struct.calcsize("=Q")

_ATTR_DISABLED = 1 << 0
_ATTR_EXCLUDE_KERNEL = 1 << 5
_ATTR_EXCLUDE_HYPERVISOR = 1 << 6


class _PerfEventAttr(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("size", ctypes.c_uint32),
        ("config", ctypes.c_uint64),
        ("sample_period", ctypes.c_uint64),
        ("sample_type", ctypes.c_uint64),
        ("read_format", ctypes.c_uint64),
        ("flags", ctypes.c_uint64),
        ("wakeup_events", ctypes.c_uint32),
        ("bp_type", ctypes.c_uint32),
        ("bp_addr", ctypes.c_uint64),
        ("bp_len", ctypes.c_uint64),
    ]


def _perf_event_syscall_number() -> int | None:
    if sys.platform != "linux":
        return None
    return {
        "aarch64": 241,
        "arm64": 241,
        "amd64": 298,
        "x86_64": 298,
    }.get(platform.machine().lower())


class _InstructionCounter:
    """A Linux perf-event counter attached to the current test thread."""

    def __init__(self, file_descriptor: int) -> None:
        self._file_descriptor = file_descriptor

    @classmethod
    def open(cls) -> tuple[_InstructionCounter | None, str | None]:
        syscall_number = _perf_event_syscall_number()
        if syscall_number is None or fcntl is None:
            return None, "perf_event_open is unsupported on this platform"

        attributes = _PerfEventAttr()
        attributes.type = _PERF_TYPE_HARDWARE
        attributes.size = ctypes.sizeof(_PerfEventAttr)
        attributes.config = _PERF_COUNT_HW_INSTRUCTIONS
        attributes.flags = _ATTR_DISABLED | _ATTR_EXCLUDE_KERNEL | _ATTR_EXCLUDE_HYPERVISOR

        libc = ctypes.CDLL(None, use_errno=True)
        libc.syscall.restype = ctypes.c_long
        file_descriptor = libc.syscall(
            ctypes.c_long(syscall_number),
            ctypes.byref(attributes),
            ctypes.c_int(0),
            ctypes.c_int(-1),
            ctypes.c_int(-1),
            ctypes.c_ulong(_PERF_FLAG_FD_CLOEXEC),
        )
        if file_descriptor < 0:
            error_number = ctypes.get_errno()
            if error_number in {errno.EACCES, errno.EPERM}:
                return None, "perf_event_open is not permitted by this runner"
            return None, f"perf_event_open failed with errno {error_number}"
        return cls(int(file_descriptor)), None

    def start(self) -> None:
        if fcntl is None:  # pragma: no cover - guarded by open()
            raise OSError("fcntl is unavailable")
        fcntl.ioctl(self._file_descriptor, _PERF_EVENT_IOC_RESET, 0)
        fcntl.ioctl(self._file_descriptor, _PERF_EVENT_IOC_ENABLE, 0)

    def stop(self) -> int:
        if fcntl is None:  # pragma: no cover - guarded by open()
            raise OSError("fcntl is unavailable")
        fcntl.ioctl(self._file_descriptor, _PERF_EVENT_IOC_DISABLE, 0)
        raw_value = os.read(self._file_descriptor, _COUNTER_VALUE_SIZE)
        if len(raw_value) != _COUNTER_VALUE_SIZE:
            raise OSError("perf event returned an incomplete counter value")
        return int(struct.unpack("=Q", raw_value)[0])

    def close(self) -> None:
        os.close(self._file_descriptor)


@dataclass(frozen=True)
class CpuToken:
    cpu_time_ns: int
    instructions_active: bool


@dataclass(frozen=True)
class CpuMeasurement:
    cpu_time_ns: int
    cpu_instructions: int | None


class CpuCounter:
    """Collect process CPU time and hardware instructions when available."""

    def __init__(self) -> None:
        self._instructions, self.unavailable_reason = _InstructionCounter.open()

    @property
    def backend(self) -> str:
        return "perf_event_open" if self._instructions is not None else "process_time"

    def start(self) -> CpuToken:
        instructions_active = False
        if self._instructions is not None:
            try:
                self._instructions.start()
                instructions_active = True
            except OSError as error:
                self._disable_instructions(str(error))
        return CpuToken(cpu_time_ns=time.process_time_ns(), instructions_active=instructions_active)

    def stop(self, token: CpuToken) -> CpuMeasurement:
        elapsed_cpu_time = max(0, time.process_time_ns() - token.cpu_time_ns)
        instructions: int | None = None
        if token.instructions_active and self._instructions is not None:
            try:
                instructions = self._instructions.stop()
            except OSError as error:
                self._disable_instructions(str(error))
        return CpuMeasurement(cpu_time_ns=elapsed_cpu_time, cpu_instructions=instructions)

    def _disable_instructions(self, reason: str) -> None:
        if self._instructions is not None:
            self._instructions.close()
            self._instructions = None
        self.unavailable_reason = reason

    def close(self) -> None:
        if self._instructions is not None:
            self._instructions.close()
            self._instructions = None


def current_rss_bytes() -> int:
    """Return current RSS where possible, falling back to process peak RSS."""
    statm_path = Path("/proc/self/statm")
    if statm_path.exists():
        try:
            resident_pages = int(statm_path.read_text(encoding="ascii").split()[1])
            return resident_pages * int(os.sysconf("SC_PAGE_SIZE"))
        except (IndexError, OSError, ValueError):
            pass

    if sys.platform == "win32":  # pragma: no cover - exercised by Windows CI
        return _windows_rss_bytes(peak=False)

    return peak_rss_bytes()


def memory_backend() -> str:
    """Describe the backend used by :func:`current_rss_bytes`."""
    if Path("/proc/self/statm").exists():
        return "proc_rss"
    if sys.platform == "win32":
        return "windows_working_set"
    return "peak_rss_fallback"


def peak_rss_bytes() -> int:
    """Return the operating system's peak RSS for the current process."""
    if resource is None:  # pragma: no cover - Windows
        return _windows_rss_bytes(peak=True)
    peak = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    return peak if sys.platform == "darwin" else peak * 1024


def _windows_rss_bytes(*, peak: bool) -> int:
    class ProcessMemoryCounters(ctypes.Structure):
        _fields_ = [
            ("cb", ctypes.c_ulong),
            ("PageFaultCount", ctypes.c_ulong),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    counters = ProcessMemoryCounters()
    counters.cb = ctypes.sizeof(counters)
    kernel32: Any = ctypes.windll.kernel32  # type: ignore[attr-defined]
    psapi: Any = ctypes.windll.psapi  # type: ignore[attr-defined]
    get_current_process: Any = kernel32.GetCurrentProcess
    get_current_process.restype = ctypes.c_void_p
    get_process_memory_info: Any = psapi.GetProcessMemoryInfo
    get_process_memory_info.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ProcessMemoryCounters),
        ctypes.c_ulong,
    ]
    get_process_memory_info.restype = ctypes.c_int
    process = get_current_process()
    if not get_process_memory_info(process, ctypes.byref(counters), counters.cb):
        return 0
    return int(counters.PeakWorkingSetSize if peak else counters.WorkingSetSize)


def cpu_model() -> str:
    """Return a stable-enough CPU model for compatibility bucketing."""
    cpuinfo_path = Path("/proc/cpuinfo")
    if cpuinfo_path.exists():
        try:
            for line in cpuinfo_path.read_text(encoding="utf-8", errors="replace").splitlines():
                key, separator, value = line.partition(":")
                if separator and key.strip() in {"model name", "Hardware"}:
                    return value.strip()
        except OSError:
            pass
    return platform.processor() or platform.machine() or "unknown"
