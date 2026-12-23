"""Where the worker finds its bundled files and the downloaded models."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent


def frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def bundle_dir() -> Path:
    if frozen():
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    return PACKAGE_DIR.parent


def data_root() -> Path:
    if override := os.environ.get("SPLIT_HOME"):
        return Path(override)
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "Split"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Split"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "split"


def models_dir() -> Path:
    folder = data_root() / "models"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def ffmpeg_bin() -> str:
    name = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
    for candidate in (bundle_dir() / name, bundle_dir() / "tools" / name):
        if candidate.is_file():
            return str(candidate)
    if found := shutil.which("ffmpeg"):
        return found
    raise FileNotFoundError("ffmpeg was not found. Install it and make sure it is on PATH.")


def expose_ffmpeg() -> None:
    # audio-separator and pydub shell out to whatever ffmpeg PATH resolves first
    try:
        folder = str(Path(ffmpeg_bin()).parent)
    except FileNotFoundError:
        return
    if folder not in os.environ.get("PATH", "").split(os.pathsep):
        os.environ["PATH"] = folder + os.pathsep + os.environ.get("PATH", "")


class NoSpace(OSError):
    pass


class NoMemory(MemoryError):
    pass


def readable_size(size: float) -> str:
    return f"{size / 1e9:.1f} GB" if size >= 1e9 else f"{max(1, round(size / 1e6))} MB"


def require_space(folder: Path, needed: int, purpose: str) -> None:
    free = shutil.disk_usage(folder).free
    if free < needed:
        raise NoSpace(
            f"{purpose} needs about {readable_size(needed)} free on {folder.anchor or folder}, "
            f"and only {readable_size(free)} is left"
        )


def free_memory() -> int | None:
    """Physical memory Windows can hand out without paging other programs out."""
    if sys.platform != "win32":
        return None
    import ctypes

    # MEMORYSTATUSEX: two 32-bit fields, then seven 64-bit ones with the available memory second
    status = (ctypes.c_uint64 * 8)()
    ctypes.cast(status, ctypes.POINTER(ctypes.c_uint32))[0] = ctypes.sizeof(status)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(status):
        return None
    return status[2]


def require_memory(needed: int, purpose: str) -> None:
    free = free_memory()
    if free is not None and free < needed:
        raise NoMemory(
            f"{purpose} needs about {readable_size(needed)} of free memory, "
            f"and only {readable_size(free)} is left"
        )
