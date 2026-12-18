"""A Windows worker's private process tree, closed with its supervisor."""

# JobObjectExtendedLimitInformation, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
_EXTENDED_LIMITS = 9
_KILL_ON_CLOSE = 0x2000
_BASIC_ACCOUNTING = 1


class WindowsWorkerJob:
    def __init__(self, process_handle: int) -> None:
        import ctypes as c
        from ctypes import wintypes as w

        class BasicLimitInformation(c.Structure):
            _fields_ = [
                ("process_user_time", c.c_longlong),
                ("job_user_time", c.c_longlong),
                ("flags", w.DWORD),
                ("min_working_set", c.c_size_t),
                ("max_working_set", c.c_size_t),
                ("active_process_limit", w.DWORD),
                ("affinity", c.c_size_t),
                ("priority", w.DWORD),
                ("scheduling", w.DWORD),
            ]

        class ExtendedLimitInformation(c.Structure):
            _fields_ = [
                ("basic", BasicLimitInformation),
                ("io_counters", c.c_ulonglong * 6),
                ("memory_sizes", c.c_size_t * 4),
            ]

        class BasicAccountingInformation(c.Structure):
            _fields_ = [
                ("times", c.c_longlong * 4),
                ("page_faults", w.DWORD),
                ("total_processes", w.DWORD),
                ("active_processes", w.DWORD),
                ("terminated_processes", w.DWORD),
            ]

        kernel = c.WinDLL("kernel32", use_last_error=True)

        def bind(name, result, *arguments):
            method = getattr(kernel, name)
            method.restype = result
            method.argtypes = arguments
            return method

        create = bind("CreateJobObjectW", w.HANDLE, c.c_void_p, w.LPCWSTR)
        assign = bind("AssignProcessToJobObject", w.BOOL, w.HANDLE, w.HANDLE)
        set_info = bind("SetInformationJobObject", w.BOOL, w.HANDLE, c.c_int, c.c_void_p, w.DWORD)
        self._query = bind(
            "QueryInformationJobObject", w.BOOL, w.HANDLE, c.c_int, c.c_void_p, w.DWORD, c.c_void_p
        )
        self._terminate = bind("TerminateJobObject", w.BOOL, w.HANDLE, w.UINT)
        self._close = bind("CloseHandle", w.BOOL, w.HANDLE)
        self._accounting = BasicAccountingInformation()
        self._byref, self._sizeof, self._error = c.byref, c.sizeof, c.WinError
        handle = create(None, None)
        if not handle:
            raise c.WinError()
        self._handle = handle
        limits = ExtendedLimitInformation()
        limits.basic.flags = _KILL_ON_CLOSE
        try:
            if not set_info(handle, _EXTENDED_LIMITS, c.byref(limits), c.sizeof(limits)):
                raise c.WinError()
            if not assign(handle, process_handle):
                raise c.WinError()
        except BaseException:
            self.close()
            raise

    def stop(self, timeout: float = 2.0) -> None:
        """Wait briefly for descendants to close staged files before returning."""
        import time

        try:
            if not self._terminate(self._handle, 1):
                raise self._error()
            info = self._accounting
            deadline = time.monotonic() + timeout
            while (
                self._query(self._handle, _BASIC_ACCOUNTING, self._byref(info), self._sizeof(info), None)
                and info.active_processes
            ):
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.01)
        finally:
            self.close()

    def close(self) -> None:
        if self._handle:
            self._close(self._handle)
            self._handle = None
