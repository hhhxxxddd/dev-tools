"""A native worker owns its descendants even after an npm/cargo wrapper exits.

The unnamed, non-inheritable handle lives until process teardown. Windows closes
it when the worker exits, terminating this job's remaining descendants. Services
each have a separate worker/job; closing a client cannot stop shared services.
See https://learn.microsoft.com/windows/win32/procthread/job-objects.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from pathlib import Path

from ...i18n import message
from ...projects.models import ProjectError

_job = None


def close_window(artifact: Path) -> bool:
    """Post WM_CLOSE only to one unambiguous main window of this job's staged image."""
    if not _job:
        return False
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    user = ctypes.WinDLL("user32", use_last_error=True)
    handle, hwnd, word = wintypes.HANDLE, wintypes.HWND, wintypes.DWORD
    callback = ctypes.WINFUNCTYPE(wintypes.BOOL, hwnd, wintypes.LPARAM)
    user.EnumWindows.argtypes = [callback, wintypes.LPARAM]
    user.GetWindowThreadProcessId.argtypes = [hwnd, ctypes.POINTER(word)]
    user.IsWindowVisible.argtypes = [hwnd]
    user.IsWindowEnabled.argtypes = [hwnd]
    user.GetWindow.argtypes = [hwnd, wintypes.UINT]
    user.GetWindow.restype = hwnd
    user.PostMessageW.argtypes = [hwnd, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    kernel.OpenProcess.argtypes = [word, wintypes.BOOL, word]
    kernel.OpenProcess.restype = handle
    kernel.CloseHandle.argtypes = [handle]
    kernel.IsProcessInJob.argtypes = [handle, handle, ctypes.POINTER(wintypes.BOOL)]
    kernel.QueryFullProcessImageNameW.argtypes = [
        handle,
        word,
        wintypes.LPWSTR,
        ctypes.POINTER(word),
    ]

    def matches(window):
        if not user.IsWindowVisible(window) or user.GetWindow(window, 4):  # GW_OWNER
            return False
        pid = word()
        user.GetWindowThreadProcessId(window, ctypes.byref(pid))
        process = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not process:
            return False
        try:
            member = wintypes.BOOL()
            if not kernel.IsProcessInJob(process, _job, ctypes.byref(member)) or not member:
                return False
            size = word(32768)
            path = ctypes.create_unicode_buffer(size.value)
            return (
                kernel.QueryFullProcessImageNameW(process, 0, path, ctypes.byref(size))
                and Path(path.value) == artifact
            )
        finally:
            kernel.CloseHandle(process)

    windows = []

    @callback
    def collect(window, _):
        if matches(window):
            windows.append(window)
        return True

    if not user.EnumWindows(collect, 0) or len(windows) != 1:
        return False
    window = windows[0]
    return bool(
        user.IsWindowEnabled(window) and matches(window) and user.PostMessageW(window, 0x0010, 0, 0)
    )


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("process_time", ctypes.c_longlong),
        ("job_time", ctypes.c_longlong),
        ("flags", wintypes.DWORD),
        ("min_working_set", ctypes.c_size_t),
        ("max_working_set", ctypes.c_size_t),
        ("active_processes", wintypes.DWORD),
        ("affinity", ctypes.c_size_t),
        ("priority", wintypes.DWORD),
        ("scheduling", wintypes.DWORD),
    ]


class _Counters(ctypes.Structure):
    _fields_ = [
        (name, ctypes.c_ulonglong)
        for name in (
            "read_ops",
            "write_ops",
            "other_ops",
            "read_bytes",
            "write_bytes",
            "other_bytes",
        )
    ]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("basic", _BasicLimits),
        ("io", _Counters),
        ("process_memory", ctypes.c_size_t),
        ("job_memory", ctypes.c_size_t),
        ("peak_process_memory", ctypes.c_size_t),
        ("peak_job_memory", ctypes.c_size_t),
    ]


def worker_activity(identities: dict[str, dict]) -> dict[str, bool]:
    """Match .NET UTC ticks exactly, holding one process handle for both checks."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE, *([ctypes.POINTER(ctypes.c_ulonglong)] * 4)]
    kernel.GetProcessTimes.restype = wintypes.BOOL
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    activity = {}
    for name, identity in identities.items():
        activity[name] = False
        pid = identity.get("pid")
        if type(pid) is not int or not 0 < pid <= 0xFFFFFFFF:
            continue
        handle = kernel.OpenProcess(0x1000 | 0x100000, False, pid)  # QUERY_LIMITED | SYNCHRONIZE
        if not handle:
            if ctypes.get_last_error() == 87:  # ERROR_INVALID_PARAMETER: PID no longer exists
                continue
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            timestamps = [ctypes.c_ulonglong() for _ in range(4)]
            if not kernel.GetProcessTimes(handle, *map(ctypes.byref, timestamps)):
                raise ctypes.WinError(ctypes.get_last_error())
            ticks = timestamps[0].value + 504911232000000000
            activity[name] = (
                ticks == identity.get("start_ticks")
                and kernel.WaitForSingleObject(handle, 0) == 258
            )
        finally:
            kernel.CloseHandle(handle)
    return activity


def guard_worker() -> None:
    global _job
    if _job is not None:
        return
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    kernel.SetInformationJobObject.restype = wintypes.BOOL
    kernel.GetCurrentProcess.argtypes = []
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.CreateJobObjectW(None, None)
    if not handle:
        raise ProjectError(
            message(
                "cannot create Windows worker process group: {code}", code=ctypes.get_last_error()
            )
        )
    limits = _ExtendedLimits()
    limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not kernel.SetInformationJobObject(
        handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)
    ) or not kernel.AssignProcessToJobObject(handle, kernel.GetCurrentProcess()):
        code = ctypes.get_last_error()
        kernel.CloseHandle(handle)
        raise ProjectError(
            message("cannot protect Windows worker process group: {code}", code=code)
        )
    _job = handle
