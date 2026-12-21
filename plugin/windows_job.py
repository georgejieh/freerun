"""Windows job objects, which let a child process and every process it starts be stopped at once."""

import ctypes
import subprocess
import threading
from ctypes import wintypes
from pathlib import Path

CREATE_SUSPENDED = 0x00000004
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
EXTENDED_LIMIT_INFORMATION = 9
PROCESS_TERMINATE = 0x0001
PROCESS_SET_QUOTA = 0x0100
PROCESS_SUSPEND_RESUME = 0x0800
IS_HANDLE_INHERITED = False
KILLED_EXIT_CODE = 1


class _BasicLimits(ctypes.Structure):
    _fields_ = (
        ("per_process_user_time_limit", ctypes.c_int64),
        ("per_job_user_time_limit", ctypes.c_int64),
        ("limit_flags", wintypes.DWORD),
        ("minimum_working_set_size", ctypes.c_size_t),
        ("maximum_working_set_size", ctypes.c_size_t),
        ("active_process_limit", wintypes.DWORD),
        ("affinity", ctypes.c_size_t),
        ("priority_class", wintypes.DWORD),
        ("scheduling_class", wintypes.DWORD),
    )


class _IoCounters(ctypes.Structure):
    _fields_ = tuple(
        (name, ctypes.c_uint64)
        for name in ("reads", "writes", "others", "read_bytes", "write_bytes", "other_bytes")
    )


class _ExtendedLimits(ctypes.Structure):
    _fields_ = (
        ("basic", _BasicLimits),
        ("io", _IoCounters),
        ("process_memory_limit", ctypes.c_size_t),
        ("job_memory_limit", ctypes.c_size_t),
        ("peak_process_memory_used", ctypes.c_size_t),
        ("peak_job_memory_used", ctypes.c_size_t),
    )


_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_ntdll = ctypes.WinDLL("ntdll")


def _function(library: ctypes.WinDLL, name: str, result: type, *arguments: type) -> object:
    """The function `name` of `library`, with its result and argument types set."""
    function = getattr(library, name)
    function.restype = result
    function.argtypes = arguments
    return function


HANDLE, DWORD, BOOL = wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL
_create_job = _function(_kernel32, "CreateJobObjectW", HANDLE, wintypes.LPVOID, wintypes.LPCWSTR)
_set_job_limits = _function(
    _kernel32, "SetInformationJobObject", BOOL, HANDLE, ctypes.c_int, wintypes.LPVOID, DWORD
)
_assign_process = _function(_kernel32, "AssignProcessToJobObject", BOOL, HANDLE, HANDLE)
_terminate_job = _function(_kernel32, "TerminateJobObject", BOOL, HANDLE, wintypes.UINT)
_open_process = _function(_kernel32, "OpenProcess", HANDLE, DWORD, BOOL, DWORD)
_close_handle = _function(_kernel32, "CloseHandle", BOOL, HANDLE)
# NtResumeProcess resumes the threads of a process in one call. Microsoft's API reference does
# not document it. The documented route calls ResumeThread on the process's first thread, but
# `subprocess.Popen` closes the handle to that thread, so the thread would have to be found in a
# snapshot of every thread on the system, which takes about 90 ms with 6,800 threads running.
_resume_process = _function(_ntdll, "NtResumeProcess", ctypes.c_long, HANDLE)


def _last_error() -> OSError:
    return ctypes.WinError(ctypes.get_last_error())


class Job:
    """A job object whose processes are killed when it is terminated or its handle is closed.

    A lock guards the handle across each call that uses it, so a handle closed on one thread is
    never passed on another thread, where Windows may already have given its value to a new job.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        handle = _create_job(None, None)
        if not handle:
            raise _last_error()
        self._handle: int | None = handle
        limits = _ExtendedLimits()
        limits.basic.limit_flags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not _set_job_limits(
            handle, EXTENDED_LIMIT_INFORMATION, ctypes.byref(limits), ctypes.sizeof(limits)
        ):
            error = _last_error()
            self.close()
            raise error

    def assign(self, process: int) -> None:
        """Put the process with handle `process` in the job, with the processes it starts later."""
        with self._lock:
            if self._handle is None:
                raise OSError("the job is closed")
            if not _assign_process(self._handle, process):
                raise _last_error()

    def terminate(self) -> None:
        """Kill every process in the job."""
        with self._lock:
            if self._handle is not None and not _terminate_job(self._handle, KILLED_EXIT_CODE):
                raise _last_error()

    def close(self) -> None:
        """Close the job, which kills any process still in it."""
        with self._lock:
            if self._handle is not None:
                _close_handle(self._handle)
                self._handle = None


def start_in_job(command: list[str], **options: object) -> tuple[subprocess.Popen[bytes], Job]:
    """Start `command` in a new job and return the process and the job.

    The process is created suspended and resumed once it is in the job, so every process it
    starts with CreateProcess belongs to the job too. A process that cannot be put in a job is
    killed before it runs, and ValueError says why; one that cannot be resumed is killed, with
    OSError.
    """
    process = subprocess.Popen(command, creationflags=CREATE_SUSPENDED, **options)
    job = None
    try:
        handle = _open_process(
            PROCESS_SET_QUOTA | PROCESS_TERMINATE | PROCESS_SUSPEND_RESUME,
            IS_HANDLE_INHERITED,
            process.pid,
        )
        if not handle:
            raise _containment_error(command[0], _last_error())
        try:
            job = _job_holding(handle, command[0])
            status = _resume_process(handle)
            if status < 0:
                raise OSError(f"NtResumeProcess failed with status {status & 0xFFFFFFFF:#010x}")
        finally:
            _close_handle(handle)
    except (OSError, ValueError):
        _discard(process)
        if job is not None:
            job.close()
        raise
    return process, job


def _job_holding(process: int, program: str) -> Job:
    """A new job holding the process with handle `process`; ValueError when none can be set up."""
    job = None
    try:
        job = Job()
        job.assign(process)
    except OSError as error:
        if job is not None:
            job.close()
        raise _containment_error(program, error) from error
    return job


def _containment_error(program: str, error: OSError) -> ValueError:
    """The error for a process of `program` that could not be put in a job, for `error`."""
    return ValueError(f"could not contain {Path(program).stem} in a Windows job: {error}")


def _discard(process: subprocess.Popen[bytes]) -> None:
    """Kill a process that never ran, and close its pipes."""
    process.kill()
    process.wait()
    for pipe in (process.stdin, process.stdout, process.stderr):
        if pipe is not None:
            pipe.close()
