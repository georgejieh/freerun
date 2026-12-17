"""Windows job objects, which let a child process and every process it starts be stopped at once.

A process that cannot be put in a job is stopped with the processes found under it by parent
process id instead.
"""

import ctypes
import logging
import subprocess
import threading
from collections import defaultdict
from ctypes import wintypes

logger = logging.getLogger(__name__)

CREATE_SUSPENDED = 0x00000004
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
EXTENDED_LIMIT_INFORMATION = 9
PROCESS_TERMINATE = 0x0001
PROCESS_SET_QUOTA = 0x0100
PROCESS_SUSPEND_RESUME = 0x0800
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SNAPSHOT_PROCESSES = 0x00000002
MAX_PATH = 260
IS_HANDLE_INHERITED = False
KILLED_EXIT_CODE = 1
OUTSIDE_JOB_WARNING = (
    "%s runs outside a job object (%s); the processes it starts are found by parent process id"
)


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


class _ProcessEntry(ctypes.Structure):
    _fields_ = (
        ("size", wintypes.DWORD),
        ("usage", wintypes.DWORD),
        ("process_id", wintypes.DWORD),
        ("default_heap_id", ctypes.c_size_t),
        ("module_id", wintypes.DWORD),
        ("thread_count", wintypes.DWORD),
        ("parent_process_id", wintypes.DWORD),
        ("base_priority", ctypes.c_long),
        ("flags", wintypes.DWORD),
        ("exe_file", ctypes.c_wchar * MAX_PATH),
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
_terminate_process = _function(_kernel32, "TerminateProcess", BOOL, HANDLE, wintypes.UINT)
_process_times = _function(
    _kernel32, "GetProcessTimes", BOOL, HANDLE, *(ctypes.POINTER(wintypes.FILETIME),) * 4
)
_system_time = _function(
    _kernel32, "GetSystemTimePreciseAsFileTime", None, ctypes.POINTER(wintypes.FILETIME)
)
_snapshot = _function(_kernel32, "CreateToolhelp32Snapshot", HANDLE, DWORD, DWORD)
_first_process = _function(
    _kernel32, "Process32FirstW", BOOL, HANDLE, ctypes.POINTER(_ProcessEntry)
)
_next_process = _function(_kernel32, "Process32NextW", BOOL, HANDLE, ctypes.POINTER(_ProcessEntry))
INVALID_HANDLE = ctypes.c_void_p(-1).value
# NtResumeProcess resumes the threads of a process in one call. Microsoft's API reference does
# not document it. It is used because the documented route, finding a suspended process's first
# thread through a snapshot of every thread on the system and calling ResumeThread, took 90 ms
# with 6,800 threads running.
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


class ProcessTree:
    """The processes started by a root process that runs outside a job object.

    A process belongs to the tree when its parent is the root or a live process of the tree, and
    it was created after that parent, since Windows gives the id of an exited process to new
    ones. The root's id stays reserved while its `subprocess.Popen` holds its handle. A process
    whose parent has exited is found only when that parent is the root.
    """

    def __init__(self, root_pid: int, root_created: int) -> None:
        self._root_pid = root_pid
        self._root_created = root_created

    def terminate(self) -> None:
        """Kill every live process of the tree apart from the root; never raises."""
        taken = _filetime_value(_now())
        children = _children_by_parent()
        pending = [(self._root_pid, self._root_created)]
        seen = {self._root_pid}
        while pending:
            parent_pid, parent_created = pending.pop()
            for pid in children.get(parent_pid, ()):
                if pid in seen:
                    continue
                seen.add(pid)
                created = _kill_if_created_between(pid, parent_created, taken)
                if created is not None:
                    pending.append((pid, created))

    def close(self) -> None:
        """Release nothing: the tree holds no handle."""


def start_in_job(
    command: list[str], **options: object
) -> tuple[subprocess.Popen[bytes], Job | ProcessTree]:
    """Start `command` in a new job and return the process and the job.

    The process is created suspended and resumed once it is in the job, so every process it
    starts belongs to the job too. When no job can be set up, the reason is logged and the
    process runs with a `ProcessTree` in place of the job.
    """
    process = subprocess.Popen(command, creationflags=CREATE_SUSPENDED, **options)
    job = None
    try:
        access = (
            PROCESS_SET_QUOTA
            | PROCESS_TERMINATE
            | PROCESS_SUSPEND_RESUME
            | PROCESS_QUERY_LIMITED_INFORMATION
        )
        handle = _open_process(access, IS_HANDLE_INHERITED, process.pid)
        if not handle:
            raise _last_error()
        try:
            job = _job_holding(handle, command[0]) or ProcessTree(
                process.pid, _creation_time(handle) or 0
            )
            status = _resume_process(handle)
            if status < 0:
                raise OSError(f"NtResumeProcess failed with status {status & 0xFFFFFFFF:#010x}")
        finally:
            _close_handle(handle)
    except OSError:
        _discard(process)
        if job is not None:
            job.close()
        raise
    return process, job


def _job_holding(process: int, program: str) -> Job | None:
    """A new job holding the process with handle `process`, or None when that fails."""
    try:
        job = Job()
    except OSError as error:
        logger.warning(OUTSIDE_JOB_WARNING, program, error)
        return None
    try:
        job.assign(process)
    except OSError as error:
        logger.warning(OUTSIDE_JOB_WARNING, program, error)
        job.close()
        return None
    return job


def _children_by_parent() -> dict[int, list[int]]:
    """The ids of the live processes on the system, grouped by their parent's id."""
    children: dict[int, list[int]] = defaultdict(list)
    snapshot = _snapshot(SNAPSHOT_PROCESSES, 0)
    if snapshot in {None, INVALID_HANDLE}:
        return children
    try:
        entry = _ProcessEntry()
        entry.size = ctypes.sizeof(entry)
        has_entry = _first_process(snapshot, ctypes.byref(entry))
        while has_entry:
            children[entry.parent_process_id].append(entry.process_id)
            has_entry = _next_process(snapshot, ctypes.byref(entry))
    finally:
        _close_handle(snapshot)
    return children


def _kill_if_created_between(pid: int, earliest: int, latest: int) -> int | None:
    """Kill process `pid` when it was created between two times; return its creation time.

    Times are FILETIME values. Returns None when the process is gone or was created outside the
    times, which means its id now belongs to another process.
    """
    handle = _open_process(
        PROCESS_TERMINATE | PROCESS_QUERY_LIMITED_INFORMATION, IS_HANDLE_INHERITED, pid
    )
    if not handle:
        return None
    try:
        created = _creation_time(handle)
        if created is None or not earliest <= created <= latest:
            return None
        _terminate_process(handle, KILLED_EXIT_CODE)
        return created
    finally:
        _close_handle(handle)


def _creation_time(process: int) -> int | None:
    """When the process with handle `process` was created, as a FILETIME value; None on failure."""
    times = [wintypes.FILETIME() for _ in range(4)]
    if not _process_times(process, *(ctypes.byref(time) for time in times)):
        return None
    return _filetime_value(times[0])


def _now() -> wintypes.FILETIME:
    """The system time."""
    now = wintypes.FILETIME()
    _system_time(ctypes.byref(now))
    return now


def _filetime_value(filetime: wintypes.FILETIME) -> int:
    """A FILETIME as one integer of 100 ns intervals."""
    return filetime.dwHighDateTime << 32 | filetime.dwLowDateTime


def _discard(process: subprocess.Popen[bytes]) -> None:
    """Kill a process that never ran, and close its pipes."""
    process.kill()
    process.wait()
    for pipe in (process.stdin, process.stdout, process.stderr):
        if pipe is not None:
            pipe.close()
