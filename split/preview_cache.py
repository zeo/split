"""Private, revalidated caches for completed preview assets."""

import hashlib
import os
import re
from functools import lru_cache

# An opaque quoted tag may itself contain a comma. Split only outside quotes.
_TAG = re.compile(r'(?:W/)?("[\x21\x23-\x7e\x80-\xff]*")[ \t]*(?:,|$)')


def matches(header: str, tag: str) -> bool:
    """Compare an If-None-Match list using HTTP's weak comparison."""
    if header.strip(" \t") == "*":
        return True
    found = False
    i = 0
    while i < len(header):
        if header[i] in " \t,":
            i += 1
            continue
        token = _TAG.match(header, i)
        if token is None:
            return False
        found = found or token[1] == tag
        i = token.end()
    return found


@lru_cache(maxsize=1)
def _windows_basic_info():
    import ctypes as c
    from ctypes import wintypes as w

    class FileBasicInfo(c.Structure):
        _fields_ = [
            ("created", c.c_longlong),
            ("accessed", c.c_longlong),
            ("written", c.c_longlong),
            ("changed", c.c_longlong),
            ("attributes", w.DWORD),
        ]

    kernel = c.WinDLL("kernel32", use_last_error=True)
    query = kernel.GetFileInformationByHandleEx
    query.argtypes = (w.HANDLE, c.c_int, c.c_void_p, w.DWORD)
    query.restype = w.BOOL
    return FileBasicInfo, query


def _change_time(file, info: os.stat_result) -> int | None:
    if os.name != "nt":
        return info.st_ctime_ns
    # Python 3.13 still exposes the Windows creation time as st_ctime.
    # An edit that restores LastWriteTime must still invalidate the cache.
    import ctypes as c
    import msvcrt

    try:
        cls, query = _windows_basic_info()
        result = cls()
        if query(msvcrt.get_osfhandle(file.fileno()), 0, c.byref(result), c.sizeof(result)):
            return result.changed or None
    except (OSError, AttributeError):
        pass
    return None


def file_tag(file, info: os.stat_result) -> str | None:
    change = _change_time(file, info)
    if change is None:
        return None
    revision = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, change)
    digest = hashlib.blake2s(str(revision).encode("ascii"), digest_size=16).hexdigest()
    return f'"{digest}"'
